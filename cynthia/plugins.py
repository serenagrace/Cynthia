"""Install explicitly trusted plugins before any bot or daemon imports them."""

import asyncio
import fcntl
import hashlib
import importlib.metadata
import json
import logging
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from cynthia.utils.atomic import atomic_write

logger = logging.getLogger(__name__)
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")
REPOSITORY = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?"
)
MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
COMMIT = re.compile(r"[0-9a-f]{40,64}")
PLUGIN_API_VERSION = Version("1.1")


class PluginError(RuntimeError):
    """A plugin cannot be safely installed or activated."""


def _repository_url(value):
    match = REPOSITORY.fullmatch(value) if isinstance(value, str) else None
    if not match or any(part in {".", ".."} for part in match.groups()):
        raise PluginError(
            "Use a GitHub owner/repository or HTTPS github.com owner/repository URL."
        )
    return f"https://github.com/{match[1]}/{match[2]}"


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
            raise PluginError(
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
            raise PluginError("Plugin does not support this Python version.")
        for requirement in _strings(
            project.get("dependencies", []), "project.dependencies"
        ):
            parsed = Requirement(requirement)
            if canonicalize_name(parsed.name) == "cynthia" and parsed.url:
                raise PluginError(
                    "Plugins cannot replace Cynthia with a URL dependency."
                )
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
        requires = _strings(meta.get("requires", []), "requires")
        if any(not IDENTIFIER.fullmatch(name) for name in requires):
            raise PluginError("Invalid plugin dependency name.")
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
            requires=requires,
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
        self.configured = {}
        self._state = {}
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
            "state": self._state,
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
        self._state = snapshot["state"]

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
                    "-c",
                    "from cynthia.plugins import _owner_helper; _owner_helper()",
                ],
                input=json.dumps(request),
                cwd=self.filename.parent,
                env=environment,
                user=uid,
                group=owner.pw_gid,
                extra_groups=groups,
                capture_output=True,
                text=True,
            )
            if result.stderr:
                logger.warning("Plugin helper produced diagnostic output.")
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

    def _run(self, *args, cwd=None, timeout=120):
        try:
            result = subprocess.run(
                args,
                cwd=cwd,
                capture_output=True,
                text=True,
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

    def _git(self, source, *args):
        return self._run(
            "git", "-c", "core.hooksPath=/dev/null", "-C", str(source), *args
        )

    def _fetch(self, plugin, source):
        args = ["fetch", "--no-tags", "origin"]
        if plugin.ref:
            args.append(plugin.ref)
        else:
            args.append("HEAD")
        self._git(source, *args)
        commit = self._git(source, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        if not COMMIT.fullmatch(commit):
            raise PluginError("Git returned an invalid commit.")
        return commit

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
            data = tomllib.loads(self.filename.read_text())
            entries = data.get("plugins", [])
            if not isinstance(entries, list):
                raise PluginError("plugins must be an array of repositories or tables.")
            for entry in entries:
                if isinstance(entry, str):
                    entry = {"repository": entry}
                if not isinstance(entry, dict):
                    raise PluginError("Each plugin must be a repository or table.")
                url = entry["repository"]
                if isinstance(url, str) and not url.startswith("https://"):
                    url = f"https://github.com/{url}"
                url = _repository_url(url)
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
                if name in self.configured:
                    raise PluginError(f"Duplicate configured plugin: {name}")
                self.configured[name] = Plugin(name, url, ref)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise PluginError(f"Invalid plugins file: {error}") from error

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
            if name in visiting:
                raise PluginError("Plugin dependency cycle.")
            plugin = manifests.get(name)
            if plugin is None:
                raise PluginError(
                    f"Required plugin {name} is not installed/configured."
                )
            visiting.add(name)
            try:
                for dependency in plugin.requires:
                    visit(dependency)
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
        state_file = self.root / "state.json"
        self._state = json.loads(state_file.read_text()) if state_file.exists() else {}
        if not isinstance(self._state, dict):
            raise PluginError("Invalid plugin state file.")
        if any(not isinstance(value, dict) for value in self._state.values()):
            raise PluginError("Invalid plugin installation receipt.")
        for name in self._state.keys() - self.configured.keys():
            try:
                self._remove_files(name)
            except (PluginError, OSError, ValueError) as error:
                self.errors[name] = str(error)
        manifests, commits = {}, {}
        for name, plugin in self.configured.items():
            try:
                source = self.root / name
                if not source.exists():
                    if os.geteuid() == 0:
                        raise PluginError(
                            "Install new plugins as the non-root virtual-environment owner."
                        )
                    self._run(
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "clone",
                        "--",
                        plugin.repository,
                        str(source),
                    )
                if (
                    _repository_url(self._git(source, "remote", "get-url", "origin"))
                    != plugin.repository
                ):
                    raise PluginError(
                        "Cached repository origin does not match plugins.toml."
                    )
                if self._git(source, "status", "--porcelain", "--untracked-files=no"):
                    raise PluginError(
                        "Plugin has local modifications; refusing to overwrite them."
                    )
                receipt = self._state.get(name, {})
                if (
                    receipt
                    and _repository_url(receipt.get("repository")) != plugin.repository
                ):
                    raise PluginError(
                        "Installed plugin repository changed; review its cached state."
                    )
                current = receipt.get("commit")
                candidate = receipt.get("pending") or current
                if not candidate:
                    candidate = self._fetch(plugin, source)
                if not isinstance(candidate, str) or not COMMIT.fullmatch(candidate):
                    raise PluginError("Invalid saved plugin commit.")
                self._git(source, "checkout", "--detach", candidate)
                manifest = read_manifest(source, plugin)
                manifests[name], commits[name] = manifest, candidate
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
                if receipt and receipt.get("project") != plugin.project:
                    raise PluginError(
                        "Plugin Python project name changed; review the update."
                    )
                if exists and not receipt:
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
                    if receipt.get("pending") and "previous_commit" not in receipt:
                        receipt["previous_commit"] = receipt["commit"]
                        self._save()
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
                }
                for key in ("pending", "previous_commit"):
                    if key in receipt:
                        self._state[name][key] = receipt[key]
                self._save()
                self._sync_files(plugin, self.root / name)
                self.active[name] = plugin
                try:
                    latest = self._fetch(plugin, self.root / name)
                    if latest != commits[name]:
                        self._git(
                            self.root / name,
                            "merge-base",
                            "--is-ancestor",
                            commits[name],
                            latest,
                        )
                        self.updates[name] = latest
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
                self._save()

    def stage_update(self, name, expected):
        """Approve only the offered fast-forward commit; install on next startup."""
        if os.geteuid() == 0:
            with self._lock:
                self._run_as_owner("stage", name=name, expected=expected)
            return
        with self._exclusive():
            if name not in self.active or self.updates.get(name) != expected:
                raise PluginError("This update offer is no longer available.")
            source = self.root / name
            receipt = self._state[name]
            saved = json.loads((self.root / "state.json").read_text())
            if saved.get(name) != receipt:
                raise PluginError(
                    "Plugin state changed; restart Cynthia to refresh the offer."
                )
            current = receipt["commit"]
            if self._git(source, "status", "--porcelain", "--untracked-files=no"):
                raise PluginError("Plugin has local modifications.")
            if self._fetch(self.configured[name], source) != expected:
                raise PluginError(
                    "The remote changed; restart Cynthia to refresh the offer."
                )
            self._git(source, "merge-base", "--is-ancestor", current, expected)
            self._git(source, "show", f"{expected}:pyproject.toml")
            receipt["pending"] = expected
            self._save()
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
            saved = json.loads((self.root / "state.json").read_text())
            if saved.get(name) != receipt:
                raise PluginError(
                    "Plugin state changed; restart Cynthia to refresh the offer."
                )
            original = receipt.copy()
            pending = receipt.pop("pending")
            previous = receipt.pop("previous_commit", None)
            if previous is not None:
                receipt["commit"] = previous
                receipt["needs_install"] = True
            try:
                self._save()
            except Exception:
                receipt.clear()
                receipt.update(original)
                raise
            if name in self.active:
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
        elif action in {"stage", "unstage"}:
            manager._restore(request["snapshot"])
            operation = (
                manager.stage_update if action == "stage" else manager.unstage_update
            )
            operation(**request["arguments"])
        else:
            raise PluginError("Invalid plugin helper action.")
        response = {"snapshot": manager._snapshot()}
    except (PluginError, OSError, KeyError, TypeError, ValueError) as error:
        response = {"error": str(error)}
    json.dump(response, sys.stdout)
