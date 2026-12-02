"""Tagged Cynthia upgrades, staged without changing the running installation."""

import importlib.metadata
import json
import os
import stat
import sys
import tomllib
import uuid
from pathlib import Path
from urllib.parse import quote

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from cynthia.plugins import COMMIT, Plugin, PluginError

CORE_REPOSITORY = "https://github.com/serenagrace/cynthia"
_STATE_FILENAME = ".core-update.json"
_FIELDS = {"commit", "version", "tag", "released_at", "url"}


def _version(tag):
    try:
        version = Version(tag.removeprefix("v"))
    except (InvalidVersion, AttributeError):
        return None
    return None if version.is_prerelease or version.is_devrelease else version


def _release_url(tag):
    return f"{CORE_REPOSITORY}/releases/tag/{quote(tag, safe='')}"


def _validate_release(release):
    if not isinstance(release, dict) or set(release) != _FIELDS:
        raise PluginError("Invalid core update release state.")
    commit, version, tag = (release[key] for key in ("commit", "version", "tag"))
    released_at = release["released_at"]
    if (
        not isinstance(commit, str)
        or not COMMIT.fullmatch(commit)
        or not isinstance(version, str)
        or not isinstance(tag, str)
        or not tag
        or len(tag) > 256
        or _version(tag) is None
        or _version(version) is None
        or _version(tag) != _version(version)
        or release["url"] != _release_url(tag)
        or (
            released_at is not None
            and (type(released_at) is not int or released_at < 0)
        )
    ):
        raise PluginError("Invalid core update release state.")


def _validate_state(state):
    if (
        not isinstance(state, dict)
        or set(state) - {"schema", "offer", "pending", "releases"}
        or type(state.get("schema")) is not int
        or state["schema"] != 1
        or not isinstance(state.get("releases"), dict)
    ):
        raise PluginError("Invalid core update state.")
    for key in ("offer", "pending"):
        if key in state:
            _validate_release(state[key])
    for tag, release in state["releases"].items():
        _validate_release(release)
        if tag != release["tag"]:
            raise PluginError("Invalid core release cache.")
    for key in ("offer", "pending"):
        if key in state:
            release = state[key]
            if state["releases"].get(release["tag"]) != release:
                raise PluginError("Core update does not match its immutable release.")


def _state_path(manager):
    root = Path(manager.root)
    if root.is_symlink():
        raise PluginError("Core update directory must not be a symlink.")
    root.mkdir(parents=True, exist_ok=True)
    path = root / _STATE_FILENAME
    if path.is_symlink():
        raise PluginError("Core update state must not be a symlink.")
    return path


def _sync(manager, state):
    for key in ("offer", "pending"):
        manager.core.pop(key, None)
        if key in state:
            manager.core[key] = dict(state[key])


def _load(manager):
    path = _state_path(manager)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        state = {"schema": 1, "releases": {}}
    except OSError as error:
        raise PluginError("Cannot read core update state.") from error
    else:
        try:
            with os.fdopen(descriptor) as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                    raise PluginError("Invalid core update state file.")
                state = json.load(file)
        except (OSError, ValueError, UnicodeError) as error:
            raise PluginError("Cannot read core update state.") from error
    _validate_state(state)
    _sync(manager, state)
    return state


def _save(manager, state):
    _validate_state(state)
    path = _state_path(manager)
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}")
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as file:
            json.dump(state, file, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        raise PluginError("Cannot persist core update state.") from error
    finally:
        temporary.unlink(missing_ok=True)
    _sync(manager, state)


def _source(manager):
    source = Path(manager.root) / ".core"
    if source.is_symlink():
        raise PluginError("Core source cache must not be a symlink.")
    if not source.exists():
        source.mkdir()
        manager._run("git", "-c", "core.hooksPath=/dev/null", "init", str(source))
        manager._git(source, "remote", "add", "origin", CORE_REPOSITORY)
    if (
        (source / ".git").is_symlink()
        or not (source / ".git").is_dir()
        or manager._git(source, "rev-parse", "--show-toplevel") != str(source.resolve())
        or manager._git(source, "remote", "get-url", "origin") != CORE_REPOSITORY
    ):
        raise PluginError("Core source cache has an unexpected repository origin.")
    if manager._git(source, "status", "--porcelain", "--untracked-files=all"):
        raise PluginError("Core source cache has local changes; refusing to overwrite.")
    return source


def _metadata(manager, source, commit, tag):
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise PluginError("Invalid core release commit.")
    entry = manager._git(source, "ls-tree", commit, "--", "pyproject.toml")
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise PluginError("Core release must contain a regular pyproject.toml.")
    try:
        project = tomllib.loads(
            manager._git(source, "show", f"{commit}:pyproject.toml")
        )["project"]
        version = project["version"]
        if (
            project["name"] != "cynthia"
            or not isinstance(version, str)
            or _version(version) is None
            or _version(version) != _version(tag)
            or {"version", "requires-python"} & set(project.get("dynamic", []))
            or not isinstance(project["requires-python"], str)
            or not project["requires-python"]
            or not SpecifierSet(project["requires-python"]).contains(
                ".".join(map(str, sys.version_info[:3])), prereleases=True
            )
        ):
            raise PluginError(
                "Core release metadata or Python version is incompatible."
            )
    except (KeyError, TypeError, ValueError, InvalidSpecifier) as error:
        raise PluginError("Invalid core release project metadata.") from error
    return version


def _seed_release(manager, release):
    manager.releases["_core"] = release["tag"]
    manager.release_times["_core"] = release["released_at"]
    manager._release_commits["_core"] = release["commit"]


def _has_commit(manager, source, commit):
    try:
        return (
            manager._git(source, "rev-parse", "--verify", f"{commit}^{{commit}}")
            == commit
        )
    except PluginError:
        return False


def _tags(manager, source):
    tags, peeled = {}, {}
    for line in manager._git(source, "ls-remote", "--tags", "origin").splitlines():
        commit, separator, ref = line.partition("\t")
        if not separator or not COMMIT.fullmatch(commit):
            continue
        if ref.startswith("refs/tags/"):
            tag = ref.removeprefix("refs/tags/")
            if tag.endswith("^{}"):
                peeled[tag[:-3]] = commit
            else:
                tags[tag] = commit
    tags.update({tag: commit for tag, commit in peeled.items() if tag in tags})
    return tags


def poll_core(manager):
    """Offer only a newer, compatible stable tag; never install or check out."""
    state = _load(manager)
    source = _source(manager)
    manager._progress("_core", "Checking tagged Cynthia releases")
    try:
        installed = Version(importlib.metadata.version("cynthia"))
        candidates = sorted(
            (
                (version, tag, commit)
                for tag, commit in _tags(manager, source).items()
                if (version := _version(tag)) is not None and version > installed
            ),
            reverse=True,
        )
        offer = None
        for _, tag, remote_commit in candidates:
            cached = state["releases"].get(tag)
            if cached and cached["commit"] != remote_commit:
                continue  # Previously observed release tags are immutable.
            if cached:
                _seed_release(manager, cached)
            commit = (
                remote_commit
                if cached and _has_commit(manager, source, remote_commit)
                else manager._fetch(Plugin("_core", CORE_REPOSITORY, ref=tag), source)
            )
            if commit != remote_commit:
                continue  # A tag changed during this check.
            release = cached or {
                "commit": commit,
                "version": str(_version(tag)),
                "tag": tag,
                "released_at": manager.release_times.get("_core"),
                "url": _release_url(tag),
            }
            state["releases"][tag] = release
            try:
                version = _metadata(manager, source, commit, tag)
            except PluginError:
                continue
            # Keep the distribution's exact version string for installation checks.
            if Version(release["version"]) != Version(version):
                continue
            if cached is None:
                release["version"] = version
            offer = release
            break
    except (PluginError, importlib.metadata.PackageNotFoundError, InvalidVersion):
        manager.core["error"] = "Cynthia release check unavailable."
        return manager.core.get("offer")
    if offer is None or (
        state.get("pending") and state["pending"]["commit"] == offer["commit"]
    ):
        state.pop("offer", None)
    else:
        state["offer"] = dict(offer)
    _save(manager, state)
    manager.core.pop("error", None)
    return manager.core.get("offer")


def stage_core(manager, expected_commit):
    """Revalidate an offered immutable tag and durably queue its exact commit."""
    state = _load(manager)
    offer = state.get("offer")
    if (
        not isinstance(expected_commit, str)
        or not COMMIT.fullmatch(expected_commit)
        or not offer
        or offer["commit"] != expected_commit
    ):
        raise PluginError("Core update offer is stale; check for releases again.")
    source = _source(manager)
    manager._progress("_core", "Validating Cynthia update for next restart")
    _seed_release(manager, offer)
    commit = manager._fetch(Plugin("_core", CORE_REPOSITORY, ref=offer["tag"]), source)
    if commit != expected_commit:
        raise PluginError("Core release tag changed; refusing a mutable release.")
    version = _metadata(manager, source, commit, offer["tag"])
    if Version(version) != Version(offer["version"]) or Version(version) <= Version(
        importlib.metadata.version("cynthia")
    ):
        raise PluginError("Core update offer is no longer a newer release.")
    state["pending"] = dict(offer)
    state.pop("offer", None)
    _save(manager, state)
    manager._progress("_core", "Cynthia update staged; restart required")


def apply_core(manager):
    """Apply a queued exact commit at startup; caller must immediately re-exec."""
    state = _load(manager)
    pending = state.get("pending")
    if pending is None:
        return False
    source = _source(manager)
    manager._progress("_core", "Applying staged Cynthia release before startup")
    try:
        commit = pending["commit"]
        if not _has_commit(manager, source, commit):
            fetched = manager._fetch(
                Plugin("_core", CORE_REPOSITORY, ref=commit), source
            )
            if fetched != commit:
                raise PluginError(
                    "Fetched core commit does not match the staged update."
                )
        version = _metadata(manager, source, commit, pending["tag"])
        if Version(version) != Version(pending["version"]):
            raise PluginError("Staged core release version changed.")
        manager._git(source, "checkout", "--detach", commit)
        if manager._git(source, "rev-parse", "HEAD") != commit:
            raise PluginError("Core source checkout does not match the staged update.")
        manager._install(
            Plugin("_core", CORE_REPOSITORY, project="cynthia", version=version),
            source,
        )
        manager._check_environment()
        if Version(importlib.metadata.version("cynthia")) != Version(version):
            raise PluginError("Installed Cynthia version does not match the update.")
    except PluginError:
        raise
    except Exception as error:
        raise PluginError(
            "Staged Cynthia installation failed; restart is unsafe."
        ) from error
    state.pop("pending")
    _save(manager, state)
    manager.core["reexec"] = True
    manager._progress("_core", "Cynthia updated; starting a fresh interpreter")
    return True
