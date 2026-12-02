"""Install explicitly trusted plugins before any bot or daemon imports them."""

import asyncio
import fcntl
import hashlib
import importlib.metadata
import io
import json
import logging
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import tokenize
import tomllib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from cynthia.utils.atomic import atomic_write

logger = logging.getLogger(__name__)
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")
REPOSITORY = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?"
)
SAMPLE_REPOSITORY = "https://github.com/serenagrace/cynthia-plugin"
MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
COMMIT = re.compile(r"[0-9a-f]{40,64}")
PLUGIN_API_VERSION = Version("1.1")


class PluginError(RuntimeError):
    """A plugin cannot be safely installed or activated."""


class PluginCompatibilityError(PluginError):
    """A release cannot run on the currently installed host."""


def _repository_url(value):
    if isinstance(value, str) and not value.startswith("https://"):
        value = f"https://github.com/{value}"
    match = REPOSITORY.fullmatch(value) if isinstance(value, str) else None
    if not match or any(part in {".", ".."} for part in match.groups()):
        raise PluginError(
            "Use a GitHub owner/repository or HTTPS github.com owner/repository URL."
        )
    repository = f"https://github.com/{match[1]}/{match[2]}"
    if repository.lower() == SAMPLE_REPOSITORY:
        raise PluginError(
            "The serenagrace/cynthia-plugin repository is a template, not a loadable plugin."
        )
    return repository


@dataclass(frozen=True)
class Plugin:
    """Validated plugin configuration and explicitly exported Python objects."""

    name: str
    repository: str
    ref: str | None = None
    project: str = ""
    version: str = ""
    applications: tuple = ()
    daemons: tuple = ()
    cogs: tuple = ()
    requires: tuple = ()
    replaces: tuple = ()
    resource_provider: str = ""
    cli: tuple = ()
    state: tuple = ()
    web: tuple = ()
    files: tuple = ()
    on_ready: tuple = ()
    on_restart: tuple = ()
    on_shutdown: tuple = ()
    config_defaults: dict = field(default_factory=dict)
    config_aliases: dict = field(default_factory=dict)
    config_prefixes: dict = field(default_factory=dict)
    environment: tuple = ()
    permissions: tuple = ()
    api_requires: str = ">=1,<2"
    sensitive_environment: tuple = ()
    sensitive_fields: tuple = ()
    config_schema: dict = field(default_factory=dict)
    config_version: int = 0
    config_migrations: tuple = ()
    dependency_repositories: dict = field(default_factory=dict)


def _strings(value, label):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PluginError(f"{label} must be a list of strings.")
    if len(set(value)) != len(value):
        raise PluginError(f"Duplicate values in {label}.")
    return tuple(value)


def _file_path(value):
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or str(path) != value
        or len(path.parts) < 2
        or path.parts[0] not in {"bin", "deploy"}
        or any(part in {".", ".."} for part in path.parts)
    ):
        raise PluginError(f"Invalid plugin file path: {value}")
    return path


def _local_file(root, name):
    path = root
    for part in _file_path(name).parts:
        path = path / part
        if path.is_symlink():
            raise PluginError(f"Plugin file path contains a symlink: {path}")
    return path


def _file_identity(path):
    return {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "mode": stat.S_IMODE(path.stat().st_mode),
    }


def read_manifest(source, plugin):
    """Validate metadata without importing or executing a plugin."""
    try:
        data = tomllib.loads((source / "pyproject.toml").read_text())
        project = data["project"]
        meta = data["tool"]["cynthia"]["plugin"]
        if (
            type(meta["api"]) is not int
            or meta["api"] != 1
            or meta["name"] != plugin.name
        ):
            raise PluginError("Plugin name or API version does not match.")
        api_requires = meta.get("api_requires", ">=1,<2")
        if not isinstance(api_requires, str) or not api_requires:
            raise PluginError("Plugin API requirement must be a version specifier.")
        if not SpecifierSet(api_requires).contains(PLUGIN_API_VERSION):
            raise PluginCompatibilityError(
                f"Plugin requires API {api_requires}; host provides {PLUGIN_API_VERSION}."
            )
        name, version = project["name"], project["version"]
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*", name
        ):
            raise PluginError("Invalid Python project name.")
        Version(version)
        if not SpecifierSet(project["requires-python"]).contains(
            ".".join(map(str, sys.version_info[:3])), prereleases=True
        ):
            raise PluginCompatibilityError(
                "Plugin does not support this Python version."
            )
        for requirement in _strings(
            project.get("dependencies", []), "project.dependencies"
        ):
            parsed = Requirement(requirement)
            if canonicalize_name(parsed.name) == "cynthia" and parsed.url:
                raise PluginError(
                    "Plugins cannot replace Cynthia with a URL dependency."
                )
            if (
                canonicalize_name(parsed.name) == "cynthia"
                and (parsed.marker is None or parsed.marker.evaluate())
                and not parsed.specifier.contains(
                    importlib.metadata.version("cynthia"), prereleases=True
                )
            ):
                raise PluginCompatibilityError(f"Plugin requires {parsed}.")
        exports = {}
        symbol_exports = {
            "cli",
            "state",
            "daemons",
            "web",
            "on_ready",
            "on_restart",
            "on_shutdown",
        }
        for field in ("applications", "cogs", *sorted(symbol_exports)):
            exports[field] = _strings(meta.get(field, []), field)
            for entry in exports[field]:
                module, separator, symbol = entry.partition(":")
                if (
                    not MODULE.fullmatch(module)
                    or module.split(".")[0] == "cynthia"
                    or (
                        field in symbol_exports
                        and (not separator or not symbol.isidentifier())
                    )
                    or (field not in symbol_exports and separator)
                ):
                    raise PluginError(f"Invalid {field} export: {entry}")
        requires = []
        dependency_repositories = meta.get("dependency_repositories", {})
        if not isinstance(dependency_repositories, dict):
            raise PluginError("Dependency repositories must be a mapping.")
        dependency_repositories = {
            dependency: _repository_url(repository)
            for dependency, repository in dependency_repositories.items()
        }
        for dependency in _strings(meta.get("requires", []), "requires"):
            if not IDENTIFIER.fullmatch(dependency):
                repository = _repository_url(dependency)
                dependency = repository.rsplit("/", 1)[1].lower()
                if dependency in dependency_repositories and (
                    dependency_repositories[dependency] != repository
                ):
                    raise PluginError("Conflicting dependency repositories.")
                dependency_repositories[dependency] = repository
            if not IDENTIFIER.fullmatch(dependency) or dependency == "lock":
                raise PluginError("Invalid plugin dependency name.")
            if dependency in requires:
                raise PluginError("Duplicate plugin dependency name.")
            requires.append(dependency)
        if not dependency_repositories.keys() <= set(requires):
            raise PluginError("Dependency repositories must name required plugins.")
        replaces = _strings(meta.get("replaces", []), "replaces")
        daemon_names = {entry.partition(":")[2] for entry in exports["daemons"]}
        if any(
            not name.isidentifier() or name not in daemon_names for name in replaces
        ):
            raise PluginError("Replaced daemons must be exported by the plugin.")
        resource_provider = meta.get("resource_provider", "")
        if resource_provider:
            if not isinstance(resource_provider, str):
                raise PluginError("Invalid resource provider.")
            module, separator, symbol = resource_provider.partition(":")
            if (
                not MODULE.fullmatch(module)
                or module.split(".")[0] == "cynthia"
                or not separator
                or not symbol.isidentifier()
            ):
                raise PluginError("Invalid resource provider.")
        elif not isinstance(resource_provider, str):
            raise PluginError("Invalid resource provider.")
        files = _strings(meta.get("files", []), "files")
        for relative in files:
            path = _local_file(source, relative)
            if not path.is_file():
                raise PluginError(f"Plugin file does not exist: {relative}")
        defaults = json.loads(meta.get("config_defaults", "{}"))
        schema = json.loads(meta.get("config_schema", "{}"))
        config_version = meta.get("config_version", 0)
        migrations = _strings(meta.get("config_migrations", []), "config_migrations")
        aliases = meta.get("config_aliases", {})
        prefixes = meta.get("config_prefixes", {})
        if not isinstance(defaults, dict) or any(
            not isinstance(key, str)
            or not key.isidentifier()
            or not isinstance(value, dict)
            for key, value in defaults.items()
        ):
            raise PluginError("Config defaults must contain named mapping sections.")
        if not isinstance(schema, dict) or any(
            not isinstance(path, str)
            or not MODULE.fullmatch(path)
            or path.split(".")[0] not in defaults
            or kind not in ("string", "integer", "number", "boolean", "object", "array")
            for path, kind in schema.items()
        ):
            raise PluginError("Invalid config schema.")
        if type(config_version) is not int or config_version < 0:
            raise PluginError("Config version must be a non-negative integer.")
        if len(migrations) != config_version:
            raise PluginError("Config migrations must cover every version from zero.")
        for entry in migrations:
            module, separator, symbol = entry.partition(":")
            if (
                not MODULE.fullmatch(module)
                or module.split(".")[0] == "cynthia"
                or not separator
                or not symbol.isidentifier()
            ):
                raise PluginError(f"Invalid config migration: {entry}")
        for label, mapping in (
            ("config_aliases", aliases),
            ("config_prefixes", prefixes),
        ):
            if not isinstance(mapping, dict) or any(
                not isinstance(key, str)
                or not key
                or not isinstance(value, str)
                or not value
                or value.split(".")[0] not in defaults
                for key, value in mapping.items()
            ):
                raise PluginError(f"Invalid {label}.")
        environment = _strings(meta.get("environment", []), "environment")
        permissions = _strings(meta.get("permissions", []), "permissions")
        sensitive_environment = _strings(
            meta.get("sensitive_environment", []), "sensitive_environment"
        )
        sensitive_fields = _strings(
            meta.get("sensitive_fields", []), "sensitive_fields"
        )
        if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) for name in environment):
            raise PluginError("Invalid environment name.")
        if any(not IDENTIFIER.fullmatch(name) for name in permissions):
            raise PluginError("Invalid permission name.")
        if not set(sensitive_environment) <= set(environment):
            raise PluginError(
                "Sensitive environment names must be declared in environment."
            )
        if any(not MODULE.fullmatch(name) for name in sensitive_fields):
            raise PluginError("Sensitive fields must be dotted identifiers.")
        return Plugin(
            plugin.name,
            plugin.repository,
            plugin.ref,
            name,
            version,
            requires=tuple(requires),
            dependency_repositories=dependency_repositories,
            replaces=replaces,
            resource_provider=resource_provider,
            files=files,
            config_defaults=defaults,
            config_aliases=aliases,
            config_prefixes=prefixes,
            environment=environment,
            permissions=permissions,
            api_requires=api_requires,
            sensitive_environment=sensitive_environment,
            sensitive_fields=sensitive_fields,
            config_schema=schema,
            config_version=config_version,
            config_migrations=migrations,
            **exports,
        )
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise PluginError(
            f"Invalid pyproject.toml for {plugin.name}: {error}"
        ) from error


class PluginManager:
    """Own repository snapshots, installation receipts, and staged update intent."""

    def __init__(self, filename="plugins.toml"):
        self.filename = Path(filename).absolute()
        self.root = self.filename.parent / ".cynthia-plugins"
        self.active = {}
        self.disabled = {}
        self.errors = {}
        self.updates = {}
        self.releases = {}
        self.release_times = {}
        self._release_commits = {}
        self.installed = []
        self.incompatible = {}
        self.core = {}
        self.configured = {}
        self._state = {}
        self._poll_errors = {}
        self._lock = threading.Lock()

    def _snapshot(self):
        return {
            "active": {name: asdict(plugin) for name, plugin in self.active.items()},
            "disabled": {
                name: asdict(plugin) for name, plugin in self.disabled.items()
            },
            "configured": {
                name: asdict(plugin) for name, plugin in self.configured.items()
            },
            "errors": self.errors,
            "updates": self.updates,
            "releases": self.releases,
            "release_times": self.release_times,
            "release_commits": self._release_commits,
            "installed": self.installed,
            "incompatible": self.incompatible,
            "core": self.core,
            "state": self._state,
            "poll_errors": self._poll_errors,
        }

    def _restore(self, snapshot):
        def plugins(items):
            result = {}
            for name, fields in items.items():
                for field in (
                    "applications",
                    "daemons",
                    "cogs",
                    "requires",
                    "replaces",
                    "web",
                    "files",
                    "on_ready",
                    "on_restart",
                    "on_shutdown",
                    "cli",
                    "state",
                    "environment",
                    "permissions",
                    "sensitive_environment",
                    "sensitive_fields",
                    "config_migrations",
                ):
                    fields[field] = tuple(fields.get(field, ()))
                result[name] = Plugin(**fields)
            return result

        self.active = plugins(snapshot["active"])
        self.disabled = plugins(snapshot["disabled"])
        self.configured = plugins(snapshot["configured"])
        self.errors = snapshot["errors"]
        self.updates = snapshot["updates"]
        self.releases = snapshot.get("releases", {})
        self.release_times = snapshot.get("release_times", {})
        self._release_commits = snapshot.get("release_commits", {})
        self.installed = snapshot.get("installed", [])
        self.incompatible = snapshot.get("incompatible", {})
        self.core = snapshot.get("core", {})
        self._state = snapshot["state"]
        self._poll_errors = snapshot.get("poll_errors", {})

    def settings_registry(self):
        """Return serializable, static settings for successfully active plugins."""
        from cynthia.context.defaults import Defaults
        from cynthia.utils.config import CORE_ALIASES, CORE_SECTIONS

        result = {
            "defaults": {},
            "sections": [],
            "aliases": {},
            "prefixes": {},
            "environment": [],
            "permissions": [],
            "sensitive_environment": [],
            "sensitive_fields": [],
            "schemas": {},
            "migrations": {},
        }
        for plugin in self.active.values():
            result["sensitive_environment"].extend(plugin.sensitive_environment)
            result["sensitive_fields"].extend(plugin.sensitive_fields)
            result["schemas"].update(plugin.config_schema)
            if plugin.config_version:
                result["migrations"][plugin.name] = {
                    "version": plugin.config_version,
                    "steps": plugin.config_migrations,
                    "sections": tuple(plugin.config_defaults),
                }
            for section, value in plugin.config_defaults.items():
                if section in CORE_SECTIONS or section in result["defaults"]:
                    raise PluginError(f"Duplicate config section: {section}")
                result["defaults"][section] = value
                result["sections"].append(section)
            for name, value in plugin.config_aliases.items():
                if name in CORE_ALIASES or name in result["aliases"]:
                    raise PluginError(f"Duplicate config alias: {name}")
                result["aliases"][name] = value
            for name, value in plugin.config_prefixes.items():
                if name in ("main_", "bot_") or name in result["prefixes"]:
                    raise PluginError(f"Duplicate config prefix: {name}")
                result["prefixes"][name] = value
            for name in plugin.environment:
                if name not in result["environment"]:
                    result["environment"].append(name)
            for name in plugin.permissions:
                if name in Defaults.perms or name in result["permissions"]:
                    raise PluginError(f"Duplicate permission: {name}")
                result["permissions"].append(name)
        return result

    def _run_as_owner(self, action, **arguments):
        if sys.prefix == sys.base_prefix:
            raise PluginError(
                "Plugin management requires a Python virtual environment."
            )
        try:
            uid = Path(sys.prefix).resolve().stat().st_uid
            owner = pwd.getpwuid(uid)
            if uid == 0 or owner.pw_gid == 0:
                raise PluginError(
                    "The Python virtual environment must have a non-root owner."
                )
            groups = [
                group
                for group in os.getgrouplist(owner.pw_name, owner.pw_gid)
                if group != 0
            ]
            request = {
                "filename": str(self.filename),
                "action": action,
                "arguments": arguments,
                "snapshot": self._snapshot(),
            }
            environment = {
                "HOME": owner.pw_dir,
                "USER": owner.pw_name,
                "LOGNAME": owner.pw_name,
                "PATH": f"{sys.prefix}/bin:{os.defpath}",
                "VIRTUAL_ENV": sys.prefix,
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "from cynthia.plugins import _owner_helper; _owner_helper()",
                ],
                input=json.dumps(request),
                cwd=self.filename.parent,
                env=environment,
                user=uid,
                group=owner.pw_gid,
                extra_groups=groups,
                stdout=subprocess.PIPE,
                text=True,
            )
            if result.returncode:
                raise PluginError(
                    f"Plugin helper failed (exit status {result.returncode})."
                )
            response = json.loads(result.stdout)
            if "error" in response:
                raise PluginError(response["error"])
            self._restore(response["snapshot"])
        except PluginError:
            raise
        except Exception as error:
            raise PluginError(
                f"Could not run plugin helper ({type(error).__name__})."
            ) from error

    @contextmanager
    def _exclusive(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._lock, (self.root / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise PluginError("Another process is managing plugins.") from error
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _save(self):
        state = self.root / "state.json"
        if state.exists():
            atomic_write(state, lambda stream: json.dump(self._state, stream, indent=2))
            return
        descriptor, name = tempfile.mkstemp(dir=self.root, prefix=".state-")
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(self._state, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, state)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _run(self, *args, cwd=None, timeout=120, input=None):
        try:
            result = subprocess.run(
                args,
                cwd=cwd,
                capture_output=True,
                text=True,
                input=input,
                timeout=timeout,
                env={
                    **{
                        key: os.environ[key]
                        for key in (
                            "HOME",
                            "USER",
                            "LOGNAME",
                            "PATH",
                            "VIRTUAL_ENV",
                            "LANG",
                        )
                        if key in os.environ
                    },
                    "GIT_TERMINAL_PROMPT": "0",
                    "PIP_NO_INPUT": "1",
                },
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PluginError(f"Plugin command failed: {args[0]}") from error
        if result.returncode:
            # Build output can contain private package-index credentials.
            logger.error(
                "Plugin command %s failed with status %s.", args[0], result.returncode
            )
            raise PluginError(f"{args[0]} failed (exit status {result.returncode}).")
        return result.stdout.strip()

    def _git(self, source, *args, input=None):
        return self._run(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(source),
            *args,
            input=input,
        )

    def _fetch(self, plugin, source):
        tag = None
        if plugin.ref and COMMIT.fullmatch(plugin.ref):
            ref = object_id = plugin.ref
        else:
            tags = {}
            for line in self._git(
                source, "ls-remote", "--tags", "--refs", "origin"
            ).splitlines():
                commit, separator, ref = line.partition("\t")
                if (
                    separator
                    and COMMIT.fullmatch(commit)
                    and ref.startswith("refs/tags/")
                ):
                    tags[ref.removeprefix("refs/tags/")] = (ref, commit)
            if plugin.ref:
                tag = plugin.ref.removeprefix("refs/tags/")
                if tag not in tags:
                    raise PluginError(
                        "Plugin ref must name a release tag or full commit."
                    )
            else:
                versions = []
                for tag in tags:
                    try:
                        version = Version(tag.removeprefix("v"))
                    except InvalidVersion:
                        continue
                    if not version.is_prerelease and not version.is_devrelease:
                        versions.append((version, tag))
                if not versions:
                    raise PluginError("No stable versioned release tags are available.")
                _, tag = max(versions)
            ref, object_id = tags[tag]
        cached = self._git(
            source, "cat-file", "--batch-check", input=f"{object_id}^{{commit}}\n"
        ).split()
        if len(cached) == 3 and cached[1] == "commit":
            commit = cached[0]
        else:
            self._progress(plugin.name, "Fetching release")
            self._git(source, "fetch", "--no-tags", "origin", ref)
            commit = self._git(source, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        if not COMMIT.fullmatch(commit):
            raise PluginError("Git returned an invalid commit.")
        if tag is not None:
            if (
                self.releases.get(plugin.name) != tag
                or self._release_commits.get(plugin.name) != commit
                or plugin.name not in self.release_times
            ):
                receipt = self._state.get(plugin.name, {})
                if (
                    receipt.get("commit") == commit
                    and receipt.get("released_at") is not None
                ):
                    released_at = receipt["released_at"]
                else:
                    released_at = self._release_time(plugin.repository, tag)
                self.release_times[plugin.name] = released_at
            self.releases[plugin.name] = tag
            self._release_commits[plugin.name] = commit
        return commit

    @staticmethod
    def _release_time(repository, tag):
        repository = _repository_url(repository).removeprefix("https://github.com/")
        request = Request(
            f"https://api.github.com/repos/{repository}/releases/tags/{quote(tag, safe='')}",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "Cynthia"},
        )
        try:
            with urlopen(request, timeout=10) as response:
                release = json.loads(response.read(65536))
            if (
                not isinstance(release, dict)
                or release.get("tag_name") != tag
                or release.get("draft")
            ):
                return None
            return int(datetime.fromisoformat(release["published_at"]).timestamp())
        except (URLError, OSError, ValueError, KeyError, TypeError):
            return None

    @staticmethod
    def _progress(name, message):
        print(f"[plugins] {name}: {message}", file=sys.stderr, flush=True)

    def _install(self, plugin, source):
        if os.geteuid() == 0 or sys.prefix == sys.base_prefix:
            raise PluginError(
                "Plugin installation requires a non-root Python virtual environment."
            )
        with tempfile.TemporaryDirectory(prefix="cynthia-pip-") as directory:
            report = Path(directory) / "report.json"
            constraints = Path(directory) / "constraints.txt"
            constraints.write_text(
                "\n".join(
                    f"{dist.metadata['Name']}=={dist.version}"
                    for dist in importlib.metadata.distributions()
                    if dist.metadata.get("Name")
                    and canonicalize_name(dist.metadata["Name"])
                    != canonicalize_name(plugin.project)
                )
            )
            command = (
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-input",
                "--disable-pip-version-check",
                "--constraint",
                str(constraints),
            )
            self._progress(plugin.name, f"Resolving packages for {plugin.version}")
            self._run(
                *command, "--dry-run", "--report", str(report), str(source), timeout=600
            )
            plan = json.loads(report.read_text())
            for item in plan["install"]:
                metadata = item["metadata"]
                name = canonicalize_name(metadata["name"])
                if name == canonicalize_name(plugin.project):
                    continue
                try:
                    installed = importlib.metadata.version(name)
                except importlib.metadata.PackageNotFoundError:
                    continue
                if Version(installed) != Version(metadata["version"]) or item.get(
                    "is_direct"
                ):
                    raise PluginError(
                        f"Installation would replace shared package {name}."
                    )
            self._progress(plugin.name, f"Installing {plugin.version}; please wait")
            self._run(*command, str(source), timeout=600)

    def _check_environment(self):
        self._run(sys.executable, "-m", "pip", "check")

    def _remove_files(self, name, keep=()):
        receipt = self._state[name]
        files = receipt.get("files", {})
        if not isinstance(files, dict):
            raise PluginError(f"Invalid file receipt for {name}.")
        for relative, recorded in list(files.items()):
            if relative in keep:
                continue
            if not isinstance(relative, str) or not isinstance(recorded, dict):
                raise PluginError(f"Invalid file receipt for {name}.")
            try:
                target = _local_file(self.filename.parent, relative)
                if target.exists():
                    if target.is_file() and _file_identity(target) in (
                        recorded.get("current"),
                        recorded.get("pending"),
                    ):
                        target.unlink()
                    else:
                        logger.warning("Preserving modified plugin file %s.", target)
            except PluginError as error:
                logger.warning("Preserving plugin file: %s", error)
            del files[relative]
            self._save()

    def _sync_files(self, plugin, source):
        receipt = self._state[plugin.name]
        files = receipt.setdefault("files", {})
        if not isinstance(files, dict):
            raise PluginError(f"Invalid file receipt for {plugin.name}.")
        self._remove_files(plugin.name, plugin.files)
        for relative in plugin.files:
            target = _local_file(self.filename.parent, relative)
            asset = _local_file(source, relative)
            identity = _file_identity(asset)
            recorded = files.get(relative)
            current = None
            if recorded is not None and not isinstance(recorded, dict):
                raise PluginError(f"Invalid file receipt for {plugin.name}.")
            if target.exists():
                if not target.is_file() or recorded is None:
                    logger.warning("Preserving existing plugin file %s.", target)
                    continue
                current = _file_identity(target)
                if current not in (recorded.get("current"), recorded.get("pending")):
                    logger.warning("Preserving modified plugin file %s.", target)
                    continue
                if current == identity:
                    if recorded != {"current": identity}:
                        files[relative] = {"current": identity}
                        self._save()
                    continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # Record both identities before replacing a file so interrupted updates
            # can be retried or uninstalled without losing ownership information.
            files[relative] = {
                "current": current,
                "pending": identity,
            }
            self._save()
            descriptor, temporary = tempfile.mkstemp(
                dir=target.parent, prefix=f".{target.name}."
            )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(asset.read_bytes())
                    stream.flush()
                    os.fchmod(stream.fileno(), identity["mode"])
                    os.fsync(stream.fileno())
                if current is not None:
                    os.replace(temporary, target)
                else:
                    try:
                        os.link(temporary, target)
                    except FileExistsError:
                        del files[relative]
                        self._save()
                        raise PluginError(
                            f"Plugin file appeared during installation: {target}"
                        )
                    os.unlink(temporary)
                files[relative] = {"current": identity}
                self._save()
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

    def _read_config(self):
        try:
            contents = self.filename.read_text()
            try:
                data = tomllib.loads(contents)
            except tomllib.TOMLDecodeError:
                entries = []
                for line in contents.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith(('"', "'")):
                        entries.append(
                            tomllib.loads(f"repository = {line}")["repository"]
                        )
                    else:
                        entries.append(re.split(r"\s+#", line, maxsplit=1)[0].strip())
            else:
                entries = data.get("plugins", [])
            if not isinstance(entries, list):
                raise PluginError("plugins must be an array of repositories or tables.")
            configured = {}
            for entry in entries:
                if isinstance(entry, str):
                    entry = {"repository": entry}
                if not isinstance(entry, dict):
                    raise PluginError("Each plugin must be a repository or table.")
                url = _repository_url(entry["repository"])
                name = entry.get("name", url.rsplit("/", 1)[1].lower())
                ref = entry.get("ref")
                if (
                    not isinstance(name, str)
                    or not IDENTIFIER.fullmatch(name)
                    or name == "lock"
                ):
                    raise PluginError("Invalid plugin name.")
                if ref is not None and (
                    not isinstance(ref, str)
                    or not ref
                    or ref.startswith("-")
                    or any(c.isspace() for c in ref)
                ):
                    raise PluginError("Invalid plugin ref.")
                if name in configured:
                    raise PluginError(f"Duplicate configured plugin: {name}")
                configured[name] = Plugin(name, url, ref)
            self.configured = configured
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise PluginError(f"Invalid plugins file: {error}") from error

    def _load_state(self):
        state_file = self.root / "state.json"
        state = json.loads(state_file.read_text()) if state_file.exists() else {}
        if not isinstance(state, dict) or any(
            not isinstance(name, str)
            or not IDENTIFIER.fullmatch(name)
            or name == "lock"
            or not isinstance(receipt, dict)
            or type(receipt.get("enabled", True)) is not bool
            for name, receipt in state.items()
        ):
            raise PluginError("Invalid plugin state file or installation receipt.")
        return state

    def is_enabled(self, name):
        """Return the persisted intent, which takes effect at the next startup."""
        return self._state.get(name, {}).get("enabled", True)

    def set_enabled(self, name, enabled):
        """Persist activation intent without changing running plugin code."""
        if name not in self.configured or type(enabled) is not bool:
            raise PluginError("Unknown plugin or invalid enabled setting.")
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("enable", name=name, enabled=enabled)
            return
        with self._exclusive():
            self._state = self._load_state()
            original = self._state.get(name, {}).copy()
            receipt = self._state.setdefault(
                name, {"repository": self.configured[name].repository}
            )
            receipt["enabled"] = enabled
            try:
                self._save()
            except Exception:
                if original:
                    self._state[name] = original
                else:
                    self._state.pop(name)
                raise
            if not enabled:
                self.updates.pop(name, None)

    def clean(self):
        """Queue managed repository cleanup at exit and pinned reinstalls at startup."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("clean")
            return sum(bool(receipt.get("clean")) for receipt in self._state.values())
        with self._exclusive():
            self._state = self._load_state()
            names = set(self._state) | set(self.configured)
            for name in names:
                if name not in self._state:
                    self._state[name] = {"repository": self.configured[name].repository}
                self._state[name]["clean"] = True
                self._state[name]["needs_install"] = True
            self._save()
            return len(names)

    def _cleanup(self):
        for name, receipt in self._state.items():
            if not receipt.get("clean"):
                continue
            try:
                source = self.root / name
                if source.is_symlink():
                    raise PluginError("Refusing to clean a symlinked repository.")
                if source.exists():
                    if (
                        not source.is_dir()
                        or not (source / ".git").is_dir()
                        or (source / ".git").is_symlink()
                        or source.resolve().parent != self.root.resolve()
                    ):
                        raise PluginError(
                            "Refusing to clean an unrecognized repository."
                        )
                    origin = _repository_url(
                        self._git(source, "remote", "get-url", "origin")
                    )
                    if origin != _repository_url(receipt.get("repository")):
                        raise PluginError("Refusing to clean a different repository.")
                    self._progress(name, "Removing managed repository cache")
                    shutil.rmtree(source)
                receipt.pop("clean", None)
                self._save()
            except (PluginError, OSError, ValueError) as error:
                self.errors[name] = str(error)
                logger.error("Could not clean plugin %s: %s", name, error)

    def cleanup(self):
        """Remove only explicitly queued repository caches after running code exits."""
        if not (self.root / "state.json").exists():
            return
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("cleanup")
            return
        with self._exclusive():
            self._state = self._load_state()
            self._cleanup()

    def check_core(self):
        """Check for a compatible core release without installing it."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("core_poll")
            return
        from cynthia.core_updates import poll_core

        with self._exclusive():
            poll_core(self)

    def stage_core_update(self, expected):
        """Approve the exact core release offered to the owner."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("core_stage", expected=expected)
            return
        from cynthia.core_updates import stage_core

        with self._exclusive():
            stage_core(self, expected)

    def prepare_core(self):
        """Apply a staged core release before plugin preparation; require re-exec."""
        if not (self.root / ".core-update.json").exists():
            return False
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("core_apply")
            return bool(self.core.get("reexec"))
        from cynthia.core_updates import apply_core

        with self._exclusive():
            applied = apply_core(self)
            self.core["reexec"] = bool(applied)
            return applied

    def _cache(self, plugin):
        source = self.root / plugin.name
        if not source.exists():
            if os.geteuid() == 0:
                raise PluginError(
                    "New plugins must be fetched as the environment owner."
                )
            self._progress(plugin.name, "Cloning repository")
            try:
                self._run(
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "clone",
                    "--",
                    plugin.repository,
                    str(source),
                )
            except PluginError as error:
                raise PluginError(
                    "Repository is not accessible; check its URL and GitHub access."
                ) from error
        if (
            _repository_url(self._git(source, "remote", "get-url", "origin"))
            != plugin.repository
        ):
            raise PluginError("Cached repository origin does not match plugins.toml.")
        if self._git(source, "status", "--porcelain", "--untracked-files=no"):
            raise PluginError(
                "Plugin has local modifications; refusing to overwrite them."
            )
        receipt = self._state.get(plugin.name, {})
        if receipt and _repository_url(receipt.get("repository")) != plugin.repository:
            raise PluginError(
                "Installed plugin repository changed; review its cached state."
            )
        return source

    def _candidate_manifest(self, source, plugin, commit):
        with tempfile.TemporaryDirectory(
            prefix=".manifest-", dir=self.root
        ) as directory:
            self._git(source, "worktree", "add", "--detach", directory, commit)
            try:
                return read_manifest(Path(directory), plugin)
            finally:
                self._git(source, "worktree", "remove", "--force", directory)

    def _discover(self, *, polling=False):
        manifests, commits = {}, {}
        pending = list(self.configured)
        for name in pending:
            if name in self.errors:
                continue
            plugin = self.configured[name]
            if not self.is_enabled(name):
                if not polling:
                    self.disabled[name] = plugin
                continue
            try:
                source = self._cache(plugin)
                receipt = self._state.get(name, {})
                current = receipt.get("commit")
                candidate = receipt.get("pending") or current
                if polling or not candidate:
                    latest = self._fetch(plugin, source)
                    candidate = receipt.get("pending") or latest
                if not isinstance(candidate, str) or not COMMIT.fullmatch(candidate):
                    raise PluginError("Invalid saved plugin commit.")
                if polling:
                    manifest = self._candidate_manifest(source, plugin, candidate)
                else:
                    try:
                        self._git(source, "cat-file", "-e", f"{candidate}^{{commit}}")
                    except PluginError:
                        self._git(source, "fetch", "--no-tags", "origin", candidate)
                    self._git(source, "checkout", "--detach", candidate)
                    manifest = read_manifest(source, plugin)
                manifests[name], commits[name] = manifest, candidate
                self.configured[name] = manifest
                for dependency in manifest.requires:
                    repository = manifest.dependency_repositories.get(dependency)
                    configured = self.configured.get(dependency)
                    if configured is not None:
                        if repository and repository != configured.repository:
                            reason = (
                                f"Conflicting repositories for dependency {dependency}."
                            )
                            self.errors[dependency] = reason
                            raise PluginError(reason)
                    elif repository:
                        self.configured[dependency] = Plugin(dependency, repository)
                        pending.append(dependency)
                    else:
                        raise PluginError(
                            f"Required plugin {dependency} needs an explicit repository "
                            "in the manifest or plugins.toml."
                        )
                if polling and not receipt.get("pending") and candidate != current:
                    if current:
                        self._git(
                            source, "merge-base", "--is-ancestor", current, candidate
                        )
                    self.updates[name] = candidate
            except PluginCompatibilityError as error:
                if polling:
                    self.incompatible[name] = str(error)
                else:
                    self.errors[name] = str(error)
            except (PluginError, OSError, ValueError) as error:
                self.errors[name] = str(error)
        projects = {}
        for name, plugin in manifests.items():
            project = canonicalize_name(plugin.project)
            if project == "cynthia" or project in projects:
                self.errors[name] = (
                    "Plugin Python project name conflicts with another project."
                )
                if project in projects:
                    self.errors[projects[project]] = self.errors[name]
            projects[project] = name
        return manifests, commits

    def poll(self):
        """Refresh release/install offers without checking out or installing code."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("poll")
            return
        with self._exclusive():
            scan = PluginManager(self.filename)
            if self.filename.exists():
                scan._read_config()
            scan._state = self._load_state()
            scan._run = self._run
            scan.releases = self.releases.copy()
            scan.release_times = self.release_times.copy()
            scan._release_commits = self._release_commits.copy()
            manifests, _ = scan._discover(polling=True)
            ordered = scan._ordered(manifests)
            self.configured = scan.configured
            self._state = scan._state
            self.updates = {
                name: commit
                for name, commit in scan.updates.items()
                if name in ordered and name not in scan.errors
            }
            self.releases = scan.releases
            self.release_times = scan.release_times
            self._release_commits = scan._release_commits
            self.errors = {
                name: reason
                for name, reason in self.errors.items()
                if self._poll_errors.get(name) != reason
            }
            self.errors.update(scan.errors)
            self._poll_errors = scan.errors
            self.incompatible = scan.incompatible
            from cynthia.core_updates import poll_core

            try:
                poll_core(self)
                self.core.pop("error", None)
            except PluginError as error:
                self.core["error"] = str(error)
                logger.warning("Could not check Cynthia releases: %s", error)

    @staticmethod
    def _append_repository(contents, repository):
        entry = json.dumps(repository.removeprefix("https://github.com/"))
        try:
            data = tomllib.loads(contents)
        except tomllib.TOMLDecodeError:
            return contents.rstrip() + "\n" + entry + "\n"
        if not data:
            return contents.rstrip() + "\n" + entry + "\n"
        tokens = [
            token
            for token in tokenize.generate_tokens(io.StringIO(contents).readline)
            if token.type
            not in {
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
            }
        ]
        lines = contents.splitlines(keepends=True)

        def offset(position):
            line, column = position
            return sum(map(len, lines[: line - 1])) + column

        for index, token in enumerate(tokens[:-2]):
            if (
                token.string in {"plugins", '"plugins"', "'plugins'"}
                and tokens[index + 1].string == "="
                and tokens[index + 2].string == "["
            ):
                depth = 1
                for position in range(index + 3, len(tokens)):
                    current = tokens[position]
                    if current.type != tokenize.OP:
                        continue
                    if current.string == "[":
                        depth += 1
                    elif current.string == "]":
                        depth -= 1
                    if depth == 0:
                        closing = offset(current.start)
                        previous = tokens[position - 1]
                        if previous.string not in {"[", ","}:
                            end = offset(previous.end)
                            contents = contents[:end] + "," + contents[end:]
                            closing += 1
                        return (
                            contents[:closing].rstrip()
                            + f"\n    {entry},\n"
                            + contents[closing:]
                        )
        if isinstance(data.get("plugins"), list):
            return contents.rstrip() + f"\n\n[[plugins]]\nrepository = {entry}\n"
        raise PluginError("The plugin file needs a top-level plugins list.")

    def add(self, repository):
        """Validate a release and its dependencies, then add its trusted repository."""
        repository = _repository_url(repository)
        name = repository.rsplit("/", 1)[1].lower()
        if not IDENTIFIER.fullmatch(name) or name == "lock":
            raise PluginError("Invalid plugin name.")
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("add", repository=repository)
            return self.configured[name]
        with self._exclusive():
            contents = self.filename.read_text() if self.filename.exists() else ""
            scan = PluginManager(self.filename)
            if self.filename.exists():
                scan._read_config()
            if name in scan.configured:
                raise PluginError(f"Plugin {name} is already configured.")
            scan.configured[name] = Plugin(name, repository)
            scan._state = self._load_state()
            scan._run = self._run
            manifests, _ = scan._discover(polling=True)
            ordered = scan._ordered(manifests)
            if name not in ordered or name in scan.errors:
                raise PluginError(
                    f"Cannot add {name}: {scan.errors.get(name) or scan.incompatible.get(name, 'release validation failed')}."
                )
            validation = PluginManager(self.filename)
            validation.active = {**self.active, **manifests}
            validation.settings_registry()
            updated = self._append_repository(contents, repository)
            if self.filename.exists():
                if self.filename.read_text() != contents:
                    raise PluginError(
                        "Plugin file changed during validation; try again."
                    )
                atomic_write(self.filename, lambda stream: stream.write(updated))
            else:
                with self.filename.open("x") as stream:
                    stream.write(updated)
                    stream.flush()
                    os.fsync(stream.fileno())
            self.configured = scan.configured
            self._state = scan._state
            self.updates = {
                candidate: commit
                for candidate, commit in scan.updates.items()
                if candidate in ordered and candidate not in scan.errors
            }
            self.releases = scan.releases
            self.release_times = scan.release_times
            self._release_commits = scan._release_commits
            return manifests[name]

    def block(self, name, reason):
        """Deactivate a plugin and recursively block its declared dependents."""
        self.errors[name] = reason
        plugin = self.active.pop(name, None)
        if plugin is not None:
            self.disabled[name] = plugin
        for other, plugin in list(self.active.items()):
            if name in plugin.requires:
                self.block(other, f"Required plugin {name} failed to load.")

    def _ordered(self, manifests):
        ordered, visiting = [], set()

        def visit(name):
            if name in self.errors or name in ordered:
                return
            if name in self.incompatible:
                return
            if name in visiting:
                raise PluginError("Plugin dependency cycle.")
            plugin = manifests.get(name)
            if plugin is None:
                if not self.is_enabled(name):
                    raise PluginError(f"Required plugin {name} is disabled.")
                raise PluginError(
                    f"Required plugin {name} is not installed/configured."
                )
            visiting.add(name)
            try:
                for dependency in plugin.requires:
                    visit(dependency)
                    if dependency in self.incompatible:
                        self.incompatible[name] = (
                            f"Required plugin {dependency} is incompatible."
                        )
                        return
                    if dependency in self.errors:
                        raise PluginError(
                            f"Required plugin {dependency} failed to load."
                        )
                ordered.append(name)
            finally:
                visiting.remove(name)

        for name in manifests:
            try:
                visit(name)
            except PluginError as error:
                self.errors[name] = str(error)
        return ordered

    def prepare(self):
        """Install at startup; fetch update offers without modifying active code."""
        if not self.filename.exists():
            return
        try:
            if os.geteuid() == 0:
                self._run_as_owner("prepare")
                return
            self._read_config()
            with self._exclusive():
                self._prepare()
        except (PluginError, OSError, ValueError) as error:
            self.errors["plugins"] = str(error)
            logger.error("Plugin preparation failed: %s", error)

    def _prepare(self):
        self._state = self._load_state()
        self._cleanup()
        self._progress("startup", "Preparing plugins")
        manifests, commits = self._discover()
        discovery_failed = bool(self.errors)
        for name in self._state.keys():
            if name in self.configured and self.is_enabled(name):
                continue
            if name not in self.configured and discovery_failed:
                continue
            try:
                self._remove_files(name)
            except (PluginError, OSError, ValueError) as error:
                self.errors[name] = str(error)
        for name in self._ordered(manifests):
            plugin = manifests[name]
            if name in self.errors or any(
                dep not in self.active for dep in plugin.requires
            ):
                self.errors.setdefault(name, "A required plugin did not install.")
                continue
            try:
                receipt = self._state.get(name, {})
                installed = False
                exists = False
                try:
                    exists = True
                    installed = Version(
                        importlib.metadata.version(plugin.project)
                    ) == Version(plugin.version)
                except importlib.metadata.PackageNotFoundError:
                    exists = False
                if receipt.get("project") and receipt["project"] != plugin.project:
                    raise PluginError(
                        "Plugin Python project name changed; review the update."
                    )
                if exists and not receipt.get("commit"):
                    raise PluginError(
                        "Python project is already installed outside this plugin manager."
                    )
                needs_check = receipt.get("needs_check", False)
                if (
                    receipt.get("commit") != commits[name]
                    or receipt.get("environment") != str(Path(sys.prefix).resolve())
                    or not installed
                    or receipt.get("needs_install")
                ):
                    if (
                        receipt.get("pending")
                        and receipt.get("commit")
                        and "previous_commit" not in receipt
                    ):
                        receipt["previous_commit"] = receipt["commit"]
                        receipt["previous_release"] = receipt.get("release")
                        receipt["previous_released_at"] = receipt.get("released_at")
                        self._save()
                    self._progress(
                        name,
                        f"{'Updating' if receipt.get('commit') else 'Installing'} {plugin.version}",
                    )
                    self._install(plugin, self.root / name)
                    needs_check = True
                    try:
                        installed_version = importlib.metadata.version(plugin.project)
                    except importlib.metadata.PackageNotFoundError as error:
                        raise PluginError(
                            "Installer did not provide the declared Python project."
                        ) from error
                    if Version(installed_version) != Version(plugin.version):
                        raise PluginError(
                            "Installed plugin version does not match its manifest."
                        )
                self._state[name] = {
                    "repository": plugin.repository,
                    "commit": commits[name],
                    "environment": str(Path(sys.prefix).resolve()),
                    "project": plugin.project,
                    "files": receipt.get("files", {}),
                    "needs_check": needs_check,
                    "enabled": receipt.get("enabled", True),
                    "new_install": receipt.get(
                        "new_install", not receipt.get("commit")
                    ),
                }
                if commits[name] == self._release_commits.get(name):
                    self._state[name]["released_at"] = self.release_times.get(name)
                    self._state[name]["release"] = self.releases[name]
                else:
                    self._state[name]["released_at"] = receipt.get(
                        "pending_released_at", receipt.get("released_at")
                    )
                    self._state[name]["release"] = receipt.get(
                        "pending_release", receipt.get("release")
                    )
                for key in (
                    "pending",
                    "previous_commit",
                    "pending_release",
                    "pending_released_at",
                    "previous_release",
                    "previous_released_at",
                ):
                    if key in receipt:
                        self._state[name][key] = receipt[key]
                self._save()
                self._sync_files(plugin, self.root / name)
                self.active[name] = plugin
                try:
                    latest = self._fetch(plugin, self.root / name)
                    if latest == commits[name]:
                        self._state[name]["released_at"] = self.release_times.get(name)
                        self._state[name]["release"] = self.releases.get(name)
                    if latest != commits[name]:
                        self._git(
                            self.root / name,
                            "merge-base",
                            "--is-ancestor",
                            commits[name],
                            latest,
                        )
                        self._candidate_manifest(self.root / name, plugin, latest)
                        self.updates[name] = latest
                except PluginCompatibilityError as error:
                    self.incompatible[name] = str(error)
                except PluginError:
                    logger.warning(
                        "Could not check updates for plugin %s; using installed code.",
                        name,
                    )
            except (PluginError, OSError, ValueError) as error:
                self.errors[name] = str(error)
        unchecked = [
            name for name in self.active if self._state[name].get("needs_check")
        ]
        if unchecked:
            self._progress("startup", "Checking installed package dependencies")
            try:
                self._check_environment()
            except PluginError:
                for name in unchecked:
                    self.block(
                        name,
                        "Plugin dependency check failed; run pip check and repair "
                        "the environment.",
                    )
            else:
                for name in unchecked:
                    self._state[name].pop("needs_check", None)
                    self._state[name].pop("pending", None)
                    self._state[name].pop("previous_commit", None)
                    self._state[name].pop("pending_release", None)
                    self._state[name].pop("pending_released_at", None)
                    self._state[name].pop("previous_release", None)
                    self._state[name].pop("previous_released_at", None)
                self._save()
        for name in self.active:
            if not self._state[name].get("needs_check") and self._state[name].pop(
                "new_install", False
            ):
                self.installed.append(name)
        if self.active:
            self._save()
        self._progress("startup", f"Ready: {len(self.active)} active plugin(s)")

    def stage_update(self, name, expected):
        """Approve only the offered fast-forward commit; install on next startup."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("stage", name=name, expected=expected)
            return
        with self._exclusive():
            if (
                name not in self.configured
                or not self.is_enabled(name)
                or self.updates.get(name) != expected
            ):
                raise PluginError("This update offer is no longer available.")
            source = self.root / name
            receipt = self._state.get(name, {})
            saved = self._load_state()
            if saved.get(name, {}) != receipt:
                raise PluginError(
                    "Plugin state changed; use /plugin updates to refresh the offer."
                )
            current = receipt.get("commit")
            if self._git(source, "status", "--porcelain", "--untracked-files=no"):
                raise PluginError("Plugin has local modifications.")
            if self._fetch(self.configured[name], source) != expected:
                raise PluginError(
                    "The remote changed; use /plugin updates to refresh the offer."
                )
            if current:
                self._git(source, "merge-base", "--is-ancestor", current, expected)
            self._candidate_manifest(source, self.configured[name], expected)
            receipt = {**receipt, "repository": self.configured[name].repository}
            receipt["pending"] = expected
            if name in self.releases:
                receipt["pending_release"] = self.releases[name]
                receipt["pending_released_at"] = self.release_times.get(name)
            self._state = saved
            original = self._state.get(name)
            self._state[name] = receipt
            try:
                self._save()
            except Exception:
                if original is None:
                    self._state.pop(name)
                else:
                    self._state[name] = original
                raise
            self.updates.pop(name, None)

    def unstage_update(self, name):
        """Cancel a staged update without changing the installed checkout."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("unstage", name=name)
            return
        with self._exclusive():
            receipt = self._state.get(name)
            if not isinstance(receipt, dict) or not receipt.get("pending"):
                raise PluginError(f"No staged update for {name}.")
            saved = self._load_state()
            if saved.get(name) != receipt:
                raise PluginError(
                    "Plugin state changed; use /plugin updates to refresh the offer."
                )
            self._state = saved
            receipt = self._state[name]
            original = receipt.copy()
            pending = receipt.pop("pending")
            receipt.pop("pending_release", None)
            receipt.pop("pending_released_at", None)
            previous = receipt.pop("previous_commit", None)
            if previous is not None:
                receipt["commit"] = previous
                receipt["release"] = receipt.pop("previous_release", None)
                receipt["released_at"] = receipt.pop("previous_released_at", None)
                receipt["needs_install"] = True
            try:
                self._save()
            except Exception:
                receipt.clear()
                receipt.update(original)
                raise
            if name in self.configured and self.is_enabled(name):
                self.updates[name] = pending


async def run_plugin_hooks(client, event, *, propagate=False):
    """Run lifecycle hooks, optionally propagating the first failure."""
    if event not in {"on_ready", "on_restart", "on_shutdown"}:
        raise ValueError(f"Unknown plugin lifecycle event: {event}")
    manager = getattr(client, "plugins", None)
    if manager is None:
        return
    plugins = list(manager.active.values())
    if event == "on_shutdown":
        plugins.reverse()
    for plugin in plugins:
        for entry in getattr(plugin, event):
            if plugin.name not in manager.active:
                break
            try:
                module, _, symbol = entry.partition(":")
                hook = getattr(importlib.import_module(module), symbol)
                async with asyncio.timeout(15):
                    await hook(client)
            except Exception:
                logger.exception(
                    "Plugin %s %s hook %s failed.", plugin.name, event, entry
                )
                if propagate:
                    raise


def collect_plugin_state(client, state):
    """Add active plugins' synchronous, side-effect-free state snapshots."""
    state = dict(state)
    manager = getattr(client, "plugins", None)
    if manager is None:
        return state
    for plugin in list(manager.active.values()):
        for entry in plugin.state:
            if plugin.name not in manager.active:
                break
            try:
                module, _, symbol = entry.partition(":")
                values = getattr(importlib.import_module(module), symbol)(client)
                if not isinstance(values, dict):
                    raise TypeError("Plugin state must be a dictionary.")
                if state.keys() & values.keys():
                    raise ValueError(
                        "Plugin state keys must not overwrite existing keys."
                    )
                state.update(values)
            except Exception:
                logger.exception(
                    "Plugin %s state callback %s failed.", plugin.name, entry
                )
    return state


def _owner_helper():
    """Run plugin management after the parent has dropped root privileges."""
    try:
        if os.geteuid() == 0 or os.getegid() == 0 or 0 in os.getgroups():
            raise PluginError("Plugin helper must not retain root privileges.")
        request = json.load(sys.stdin)
        manager = PluginManager(request["filename"])
        action = request["action"]
        if action == "prepare":
            manager.prepare()
        elif action in {
            "stage",
            "unstage",
            "poll",
            "enable",
            "add",
            "clean",
            "cleanup",
            "core_poll",
            "core_stage",
            "core_apply",
        }:
            manager._restore(request["snapshot"])
            operation = {
                "stage": manager.stage_update,
                "unstage": manager.unstage_update,
                "poll": manager.poll,
                "enable": manager.set_enabled,
                "add": manager.add,
                "clean": manager.clean,
                "cleanup": manager.cleanup,
                "core_poll": manager.check_core,
                "core_stage": manager.stage_core_update,
                "core_apply": manager.prepare_core,
            }[action]
            operation(**request["arguments"])
        else:
            raise PluginError("Invalid plugin helper action.")
        response = {"snapshot": manager._snapshot()}
    except (PluginError, OSError, KeyError, TypeError, ValueError) as error:
        response = {"error": str(error)}
    json.dump(response, sys.stdout)
