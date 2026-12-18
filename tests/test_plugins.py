import asyncio
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord import app_commands

from cynthia.plugins import (
    Plugin,
    PluginError,
    PluginManager,
    read_manifest,
    run_plugin_hooks,
)


def manifest(
    name="sample", requires=(), applications=(), daemons=(), cogs=(), files=()
):
    return (
        "[project]\n"
        f'name = "cynthia-test-{name}"\n'
        'version = "1.0"\nrequires-python = ">=3.11,<3.12"\n'
        "dependencies = []\n"
        "[tool.cynthia.plugin]\napi = 1\n"
        f'name = "{name}"\nrequires = {json.dumps(list(requires))}\n'
        f"applications = {json.dumps(list(applications))}\n"
        f"daemons = {json.dumps(list(daemons))}\n"
        f"cogs = {json.dumps(list(cogs))}\n"
        f"files = {json.dumps(list(files))}\n"
    )


def test_api_requirement_is_checked_without_importing_plugin(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(manifest() + 'api_requires = ">=1.2,<2"\n')
    with pytest.raises(PluginError, match="host provides"):
        read_manifest(tmp_path, Plugin("sample", ""))
    path.write_text(manifest() + 'api_requires = ">=1,<2"\n')
    assert read_manifest(tmp_path, Plugin("sample", "")).api_requires == ">=1,<2"


def test_optional_manifest_contracts_are_validated_and_survive_owner_handoff(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        manifest()
        + 'config_defaults = "{\\"sample\\": {}}"\n'
        + 'config_schema = "{\\"sample.count\\": \\"integer\\"}"\n'
        + 'config_version = 1\nconfig_migrations = ["sample.migrate:to_one"]\n'
        + 'environment = ["SAMPLE_TOKEN"]\n'
        + 'sensitive_environment = ["SAMPLE_TOKEN"]\n'
        + 'sensitive_fields = ["sample.private"]\n'
    )
    plugin = read_manifest(tmp_path, Plugin("sample", ""))
    manager = PluginManager(tmp_path / "plugins.toml")
    manager.active["sample"] = plugin
    before = manager.settings_registry()
    manager._restore(manager._snapshot())
    assert manager.settings_registry() == before
    assert before["schemas"] == {"sample.count": "integer"}
    assert before["migrations"]["sample"]["steps"] == ("sample.migrate:to_one",)
    assert before["sensitive_environment"] == ["SAMPLE_TOKEN"]
    path.write_text(
        path.read_text().replace(
            '["SAMPLE_TOKEN"]\nsensitive_fields', '["NOT_DECLARED"]\nsensitive_fields'
        )
    )
    with pytest.raises(PluginError, match="must be declared"):
        read_manifest(tmp_path, Plugin("sample", ""))


def git(path, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "tag.gpgSign=false",
            "-c",
            "commit.gpgSign=false",
            "-C",
            str(path),
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(path, contents, *, release=True):
    (path / "pyproject.toml").write_text(contents)
    git(path, "add", "pyproject.toml")
    git(
        path,
        "-c",
        "user.name=Plugin Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    if release:
        number = len(git(path, "tag", "--list").splitlines())
        git(path, "tag", f"v1.0.{number}")
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def repositories(tmp_path, monkeypatch):
    remotes = {}
    installed = {}
    installs = []
    real_version = importlib.metadata.version

    def version(name):
        if name.startswith("cynthia-test-"):
            if name in installed:
                return installed[name]
            raise importlib.metadata.PackageNotFoundError(name)
        return real_version(name)

    monkeypatch.setattr("cynthia.plugins.importlib.metadata.version", version)
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 1000)
    monkeypatch.setattr(
        PluginManager, "_release_time", staticmethod(lambda *_: 1700000000)
    )
    monkeypatch.setattr("cynthia.core_updates.poll_core", lambda manager: None)

    def create(name, **kwargs):
        path = tmp_path / f"remote-{name}"
        path.mkdir()
        git(path, "init", "-b", "main")
        commit(path, manifest(name, **kwargs))
        remotes[f"https://github.com/example/{name}"] = path
        return path

    def manager(entries):
        config = tmp_path / "plugins.toml"
        config.write_text(
            "\n".join(
                f'[[plugins]]\nname = "{name}"\nrepository = "https://github.com/example/{name}"\n'
                + (f'ref = "{ref}"\n' if ref else "")
                for name, ref in entries
            )
        )
        result = PluginManager(config)
        run = result._run

        def local(*args, **kwargs):
            if args[0] == "git":
                if args[-3:] == ("remote", "get-url", "origin"):
                    name = Path(args[args.index("-C") + 1]).name
                    return f"https://github.com/example/{name}"
                configs = [
                    item
                    for url, path in remotes.items()
                    for item in ("-c", f"url.{path}.insteadOf={url}")
                ]
                args = (args[0], *configs, *args[1:])
            return run(*args, **kwargs)

        def install(plugin, source):
            installs.append(plugin.name)
            installed[plugin.project] = plugin.version

        result._run = local
        result._install = install
        result._check_environment = Mock()
        return result

    return SimpleNamespace(
        create=create,
        manager=manager,
        installed=installed,
        installs=installs,
    )


def test_missing_config_is_noop(tmp_path):
    manager = PluginManager(tmp_path / "missing.toml")
    manager.prepare()
    assert not manager.active and not manager.errors
    assert not manager.root.exists()


@pytest.mark.parametrize(
    "entry, name, ref",
    [
        ('"example/sample"', "sample", None),
        ('"https://github.com/example/sample.git"', "sample", None),
        ('{repository = "example/sample.git", ref = "v1"}', "sample", "v1"),
        ('{name = "custom", repository = "example/sample"}', "custom", None),
        (
            '{name = "custom", repository = "https://github.com/example/sample.git"}',
            "custom",
            None,
        ),
    ],
)
def test_repository_shorthand_and_explicit_names(tmp_path, entry, name, ref):
    config = tmp_path / "plugins.toml"
    config.write_text(f"plugins = [{entry}]\n")
    manager = PluginManager(config)
    manager._read_config()
    assert manager.configured == {
        name: Plugin(name, "https://github.com/example/sample", ref)
    }


@pytest.mark.parametrize(
    "entry",
    [
        '"example/../sample"',
        '"https://evil.invalid/example/sample"',
        '"https://user:secret@github.com/example/sample"',
        '"example/.."',
        '"../sample"',
        '"example/sample?ref=main"',
        '"example/sample#main"',
        '"/example/sample"',
        '""',
        "42",
        "{}",
        "{repository = false}",
        '{name = "../escape", repository = "example/sample"}',
        '{repository = "example/sample", ref = "--upload-pack=bad"}',
        '"example/sample", {name = "sample", repository = "example/other"}',
    ],
)
def test_invalid_shorthand_is_rejected(tmp_path, entry):
    config = tmp_path / "plugins.toml"
    config.write_text(f"plugins = [{entry}]\n")
    manager = PluginManager(config)
    with pytest.raises(PluginError):
        manager._read_config()


def test_mixed_shorthand_installs_dependencies_before_dependents(repositories):
    repositories.create("sample")
    repositories.create("other", requires=("sample",))
    manager = repositories.manager([])
    manager.filename.write_text(
        'plugins = ["example/other", '
        '{name = "sample", repository = "https://github.com/example/sample.git", ref = "v1.0.0"}]\n'
    )
    manager.prepare()
    assert not manager.errors
    assert set(manager.active) == {"sample", "other"}
    assert repositories.installs == ["sample", "other"]


@pytest.mark.parametrize(
    "contents",
    [
        '# Plugins\nexample/sample\n\n"example/other" # Another plugin\n',
        "\"example/sample\"\n'https://github.com/example/other.git'\n",
        "https://github.com/example/sample.git\nexample/other # Comment\n",
    ],
)
def test_plain_repository_lists_and_rereading(tmp_path, contents):
    config = tmp_path / "plugins.toml"
    config.write_text(contents)
    manager = PluginManager(config)
    manager._read_config()
    assert set(manager.configured) == {"sample", "other"}
    config.write_text("example/other\n")
    manager._read_config()
    assert list(manager.configured) == ["other"]


@pytest.mark.parametrize(
    "repository",
    [
        "serenagrace/cynthia-plugin",
        "https://github.com/serenagrace/cynthia-plugin.git",
        "https://github.com/SerenaGrace/Cynthia-Plugin",
    ],
)
def test_specific_template_repository_is_never_fetched(tmp_path, repository):
    config = tmp_path / "plugins.toml"
    config.write_text(f'plugins = [{{name = "sample", repository = "{repository}"}}]')
    manager = PluginManager(config)
    manager._run = Mock()
    manager.prepare()
    assert "template" in manager.errors["plugins"]
    manager._run.assert_not_called()


def test_recursive_repository_dependencies_install_in_order(repositories):
    repositories.create("base")
    repositories.create("middle", requires=("example/base",))
    repositories.create("top", requires=("https://github.com/example/middle.git",))
    manager = repositories.manager([])
    manager.filename.write_text('"example/top"\n')
    manager.prepare()
    assert not manager.errors
    assert repositories.installs == ["base", "middle", "top"]
    assert manager.installed == ["base", "middle", "top"]
    assert manager.filename.read_text() == '"example/top"\n'
    assert manager.active["top"].requires == ("middle",)
    restored = PluginManager(manager.filename)
    restored._restore(manager._snapshot())
    assert restored.active["middle"].dependency_repositories == {
        "base": "https://github.com/example/base"
    }


def test_legacy_manifest_can_declare_dependency_repositories(repositories):
    repositories.create("base")
    remote = repositories.create("sample", requires=("base",))
    commit(
        remote,
        manifest(requires=("base",))
        + 'dependency_repositories = {base = "example/base"}\n',
    )
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert not manager.errors
    assert repositories.installs == ["base", "sample"]


def test_dependency_owner_is_not_guessed(repositories):
    repositories.create("sample", requires=("missing",))
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "explicit repository" in manager.errors["sample"]
    assert "missing" not in manager.configured
    assert not repositories.installs


def test_template_dependency_is_rejected_without_fetching_it(repositories):
    repositories.create("sample", requires=("serenagrace/cynthia-plugin",))
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "template" in manager.errors["sample"]
    assert not (manager.root / "cynthia-plugin").exists()
    assert not repositories.installs


@pytest.mark.parametrize("annotated", [False, True])
def test_release_poll_fetches_only_missing_advertised_objects(repositories, annotated):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    original = manager._state["sample"]["commit"]
    calls = []
    run = manager._run

    def record(*args, **kwargs):
        calls.append(args)
        return run(*args, **kwargs)

    manager._run = record
    manager.poll()
    assert not manager.errors
    assert not any("fetch" in args for args in calls)

    candidate = commit(remote, manifest() + "# New release\n", release=False)
    tag_args = ("-a", "v1.1.0", "-m", "fixture") if annotated else ("v1.1.0",)
    git(
        remote,
        "-c",
        "user.name=Plugin Test",
        "-c",
        "user.email=test@example.invalid",
        "tag",
        *tag_args,
    )
    manager.poll()
    manager.poll()
    assert not manager.errors
    assert manager.updates == {"sample": candidate}
    assert sum("fetch" in args for args in calls) == 1
    assert sum("ls-remote" in args for args in calls) == 3
    assert git(manager.root / "sample", "rev-parse", "HEAD") == original
    assert repositories.installs == ["sample"]

    replacement = commit(remote, manifest() + "# Replaced tag\n", release=False)
    git(remote, "tag", "-f", "v1.1.0", replacement)
    manager.poll()
    assert not manager.errors
    assert manager.updates == {"sample": replacement}
    assert sum("fetch" in args for args in calls) == 2


def test_commit_pin_fetches_once_when_missing(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    candidate = commit(remote, manifest() + "# Pinned revision\n", release=False)
    manager.filename.write_text(manager.filename.read_text() + f'ref = "{candidate}"\n')
    calls = []
    run = manager._run

    def record(*args, **kwargs):
        calls.append(args)
        return run(*args, **kwargs)

    manager._run = record
    manager.poll()
    manager.poll()
    assert not manager.errors
    assert manager.updates == {"sample": candidate}
    assert sum("fetch" in args for args in calls) == 1
    assert not any("ls-remote" in args for args in calls)
    assert repositories.installs == ["sample"]


def test_release_poll_ignores_branch_commits_and_prereleases(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    original = manager._state["sample"]["commit"]
    candidate = commit(remote, manifest() + "# Unreleased work\n", release=False)
    git(remote, "tag", "v2.0.0-rc.1")
    manager.poll()
    assert not manager.updates
    git(remote, "tag", "v1.1.0")
    manager.poll()
    assert manager.updates == {"sample": candidate}
    assert manager.releases["sample"] == "v1.1.0"
    assert git(manager.root / "sample", "rev-parse", "HEAD") == original
    assert repositories.installs == ["sample"]
    assert manager.active["sample"].version == "1.0"


def test_live_new_install_and_dependencies_are_only_installed_after_restart(
    repositories,
):
    repositories.create("base")
    repositories.create("sample", requires=("example/base",))
    manager = repositories.manager([])
    manager.prepare()
    manager.filename.write_text("example/sample\n")
    manager.poll()
    assert set(manager.updates) == {"sample", "base"}
    assert not manager.active
    assert not repositories.installs
    expected = manager.updates["sample"]
    manager.stage_update("sample", expected)
    assert manager._state["sample"]["pending"] == expected
    assert not repositories.installs
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert not restarted.errors
    assert repositories.installs == ["base", "sample"]
    assert restarted._state["sample"]["commit"] == expected
    assert set(restarted.installed) == {"base", "sample"}
    assert restarted._state["sample"]["released_at"] == 1700000000


def test_unstage_new_install_keeps_environment_unchanged(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.poll()
    expected = manager.updates["sample"]
    manager.stage_update("sample", expected)
    manager.unstage_update("sample")
    assert "pending" not in manager._state["sample"]
    assert manager.updates["sample"] == expected
    assert not manager.active and not repositories.installs


def test_disable_is_persistent_and_only_takes_effect_on_restart(repositories):
    repositories.create("base")
    repositories.create("sample", requires=("example/base",))
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.set_enabled("base", False)
    assert set(manager.active) == {"sample", "base"}
    assert not manager.is_enabled("base")
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert not restarted.active
    assert "base" in restarted.disabled
    assert "disabled" in restarted.errors["sample"]
    restarted.set_enabled("base", True)
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert not restarted.errors
    assert set(restarted.active) == {"sample", "base"}
    assert repositories.installs == ["base", "sample"]
    assert not restarted.installed


def test_poll_refuses_dependency_repository_conflicts(repositories):
    repositories.create("base")
    repositories.create("sample", requires=("other-owner/base",))
    manager = repositories.manager([("sample", None), ("base", None)])
    manager.poll()
    assert "Conflicting repositories" in manager._poll_errors["base"]
    assert not manager.errors
    assert not manager.updates
    assert not repositories.installs


def test_live_poll_preserves_active_code_when_candidate_manifest_fails(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    current = manager._state["sample"]["commit"]
    commit(remote, manifest().replace("api = 1", "api = 9"))
    manager.poll()
    assert "sample" in manager.active
    assert "sample" in manager._poll_errors
    assert not manager.errors
    assert not manager.updates
    assert git(manager.root / "sample", "rev-parse", "HEAD") == current
    commit(remote, manifest() + "# repaired\n")
    manager.poll()
    assert not manager.errors
    assert not manager._poll_errors
    assert "sample" in manager.updates


def test_failed_fetch_preserves_load_errors_and_recovers(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    active = dict(manager.active)
    manager.errors["broken"] = "Could not load plugin."
    run = manager._run

    def failed_fetch(*args, **kwargs):
        if "ls-remote" in args:
            raise PluginError("git failed (exit status 128).")
        return run(*args, **kwargs)

    manager._run = failed_fetch
    manager.poll()
    assert manager.active == active
    assert manager.errors == {"broken": "Could not load plugin."}
    assert manager._poll_errors == {"sample": "git failed (exit status 128)."}
    snapshot = manager._snapshot()
    restored = PluginManager(manager.filename)
    restored._restore(snapshot)
    assert restored.errors == manager.errors
    assert restored._poll_errors == manager._poll_errors
    manager._run = run
    manager.poll()
    assert not manager._poll_errors
    assert manager.errors == {"broken": "Could not load plugin."}
    assert manager.active == active


def test_initial_install_requires_a_tagged_release(repositories):
    remote = repositories.create("sample")
    git(remote, "tag", "--delete", "v1.0.0")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "release tags" in manager.errors["sample"]
    assert not repositories.installs


def test_branch_refs_cannot_bypass_release_only_updates(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", "main")])
    manager.prepare()
    assert "release tag or full commit" in manager.errors["sample"]
    assert not repositories.installs


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "# My plugins\n",
        "example/base # Keep this comment\n",
        'plugins = ["example/base" # Keep this comment\n]\n',
        'plugins = [{repository="example/base", ref="v1.0.0"}]\n',
        '[[plugins]]\nrepository = "example/base"\nref = "v1.0.0"\n',
    ],
)
def test_add_validates_before_appending_without_live_install(repositories, contents):
    repositories.create("base")
    repositories.create("sample", requires=("example/base",))
    manager = repositories.manager([])
    manager.filename.write_text(contents)
    added = manager.add("https://github.com/example/sample.git")
    assert added.name == "sample"
    assert set(manager.updates) == {"base", "sample"}
    assert not repositories.installs
    assert not manager.active
    if "Keep this comment" in contents:
        assert "Keep this comment" in manager.filename.read_text()
    manager._read_config()
    assert "sample" in manager.configured
    if "ref=" in contents or "ref =" in contents:
        assert manager.configured["base"].ref == "v1.0.0"


def test_add_rejects_incompatible_release_without_editing_config(repositories):
    remote = repositories.create("sample")
    commit(
        remote,
        manifest().replace("dependencies = []", 'dependencies = ["cynthia>=99"]'),
    )
    manager = repositories.manager([])
    contents = manager.filename.read_text()
    with pytest.raises(PluginError, match="requires cynthia>=99"):
        manager.add("example/sample")
    assert manager.filename.read_text() == contents
    assert not repositories.installs and not manager.active


def test_incompatible_updates_are_not_offered_or_reported_as_errors(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    original = manager._state["sample"]["commit"]
    commit(
        remote,
        manifest().replace("dependencies = []", 'dependencies = ["cynthia>=99"]'),
    )
    manager.poll()
    assert not manager.updates and not manager.errors
    assert "requires cynthia>=99" in manager.incompatible["sample"]
    assert git(manager.root / "sample", "rev-parse", "HEAD") == original
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert not restarted.updates and not restarted.errors
    assert "sample" in restarted.incompatible


def test_staging_preserves_other_plugins_changed_on_disk(repositories):
    remote = repositories.create("sample")
    repositories.create("other")
    manager = repositories.manager([("sample", None), ("other", None)])
    manager.prepare()
    updated = commit(remote, manifest() + "# Release\n")
    manager.poll()
    state_file = manager.root / "state.json"
    saved = json.loads(state_file.read_text())
    saved["other"]["enabled"] = False
    state_file.write_text(json.dumps(saved))
    manager.stage_update("sample", updated)
    assert not json.loads(state_file.read_text())["other"]["enabled"]


def test_failed_dependency_discovery_preserves_deployed_files(repositories, tmp_path):
    remote = repositories.create("base")
    (remote / "bin").mkdir()
    (remote / "bin/base.sh").write_text("keep")
    git(remote, "add", "bin")
    commit(remote, manifest("base", files=["bin/base.sh"]))
    repositories.create("sample", requires=["example/base"])
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert (tmp_path / "bin/base.sh").read_text() == "keep"
    (manager.root / "sample/pyproject.toml").write_text("local edits")
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert "sample" in restarted.errors
    assert (tmp_path / "bin/base.sh").read_text() == "keep"


def test_clean_removes_repos_at_exit_and_reinstalls_same_commit(repositories, tmp_path):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    original = manager._state["sample"]["commit"]
    commit(remote, manifest() + "# New release not staged\n")
    preserved = [
        manager.filename,
        tmp_path / ".env",
        tmp_path / "data.bin",
        tmp_path / "bin" / "edited.sh",
    ]
    for path in preserved[1:]:
        path.parent.mkdir(exist_ok=True)
        path.write_text("untouched")
    before = {path: path.read_bytes() for path in preserved}
    assert manager.clean() == 1
    assert (manager.root / "sample").exists()
    assert manager._state["sample"]["commit"] == original
    assert "pending" not in manager._state["sample"]
    manager.cleanup()
    assert not (manager.root / "sample").exists()
    assert all(path.read_bytes() == contents for path, contents in before.items())
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert not restarted.errors
    assert restarted._state["sample"]["commit"] == original
    assert repositories.installs == ["sample", "sample"]
    assert not restarted.installed


def test_clean_preserves_explicitly_staged_update(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    updated = commit(remote, manifest() + "# Approved release\n")
    manager.poll()
    manager.stage_update("sample", updated)
    manager.clean()
    manager.cleanup()
    restarted = repositories.manager([("sample", None)])
    restarted.prepare()
    assert not restarted.errors
    assert restarted._state["sample"]["commit"] == updated
    assert "pending" not in restarted._state["sample"]


def test_clean_does_not_follow_replaced_repository_symlinks(repositories, tmp_path):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    source = manager.root / "sample"
    external = tmp_path / "keep"
    source.rename(external)
    source.symlink_to(external, target_is_directory=True)
    manager.clean()
    manager.cleanup()
    assert (external / "pyproject.toml").is_file()
    assert "symlinked" in manager.errors["sample"]
    assert manager._state["sample"]["clean"]


def test_add_rejects_template_before_running_git(repositories):
    manager = repositories.manager([])
    manager._run = Mock()
    before = manager.filename.read_text()
    with pytest.raises(PluginError, match="template"):
        manager.add("serenagrace/cynthia-plugin")
    manager._run.assert_not_called()
    assert manager.filename.read_text() == before


def test_plugin_progress_is_visible_without_subprocess_output(repositories, capsys):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    captured = capsys.readouterr()
    assert not captured.out
    assert "[plugins] sample: Installing 1.0" in captured.err
    assert "Checking installed package dependencies" in captured.err


def test_shorthand_preserves_cached_git_suffix_installation(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    state_file = manager.root / "state.json"
    state = json.loads(state_file.read_text())
    state["sample"]["repository"] += ".git"
    state_file.write_text(json.dumps(state))

    manager = repositories.manager([("sample", None)])
    manager.filename.write_text('plugins = ["example/sample"]\n')
    run = manager._run

    def legacy_origin(*args, **kwargs):
        if args[-3:] == ("remote", "get-url", "origin"):
            return "https://github.com/example/sample.git"
        return run(*args, **kwargs)

    manager._run = legacy_origin
    manager.prepare()
    assert not manager.errors
    assert "sample" in manager.active
    assert repositories.installs == ["sample"]


@pytest.mark.parametrize(
    "event", ["cli", "state", "on_ready", "on_restart", "on_shutdown"]
)
def test_lifecycle_hook_manifest_and_owner_snapshot(tmp_path, event):
    (tmp_path / "pyproject.toml").write_text(
        manifest() + f'\n{event} = ["sample.lifecycle:notify"]\n'
    )
    plugin = read_manifest(
        tmp_path, Plugin("sample", "https://github.com/example/sample")
    )
    manager = PluginManager(tmp_path / "plugins.toml")
    manager.active["sample"] = plugin
    manager._restore(manager._snapshot())
    assert getattr(manager.active["sample"], event) == ("sample.lifecycle:notify",)
    (tmp_path / "pyproject.toml").write_text(
        manifest() + f'\n{event} = ["sample.lifecycle"]\n'
    )
    with pytest.raises(PluginError, match=f"Invalid {event} export"):
        read_manifest(tmp_path, Plugin("sample", "https://github.com/example/sample"))


@pytest.mark.parametrize("event", ["on_ready", "on_restart", "on_shutdown"])
@pytest.mark.parametrize("failure", [RuntimeError("failed"), TimeoutError()])
def test_lifecycle_hooks_contain_failures_and_skip_disabled_plugins(
    monkeypatch, event, failure
):
    module = ModuleType("sample_lifecycle")
    module.failed = AsyncMock(side_effect=failure)
    module.next = AsyncMock()
    module.disabled = AsyncMock()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    first = Plugin(
        "first", "", **{event: ("sample_lifecycle:failed", "sample_lifecycle:next")}
    )
    disabled = Plugin("disabled", "", **{event: ("sample_lifecycle:disabled",)})
    client = SimpleNamespace(
        plugins=SimpleNamespace(
            active={"first": first}, disabled={"disabled": disabled}
        )
    )
    asyncio.run(run_plugin_hooks(client, event))
    module.failed.assert_awaited_once_with(client)
    module.next.assert_awaited_once_with(client)
    module.disabled.assert_not_awaited()


def test_missing_plugins_make_restart_notifications_a_quiet_noop(caplog):
    from cynthia.bot.applications.control import prepare_restart

    client = SimpleNamespace(dman=SimpleNamespace(request=AsyncMock()))
    asyncio.run(prepare_restart(client))
    client.dman.request.assert_not_awaited()
    assert not caplog.records


def test_shutdown_hooks_reverse_dependency_order_and_propagate(monkeypatch):
    module = ModuleType("test_shutdown_lifecycle")
    calls = []

    async def hook(client):
        calls.append("dependent")

    async def fail(client):
        calls.append("dependency")
        raise RuntimeError("stop failed")

    module.hook, module.fail = hook, fail
    monkeypatch.setitem(sys.modules, module.__name__, module)
    dependency = Plugin("dependency", "", on_shutdown=("test_shutdown_lifecycle:fail",))
    dependent = Plugin("dependent", "", on_shutdown=("test_shutdown_lifecycle:hook",))
    client = SimpleNamespace(
        plugins=SimpleNamespace(
            active={"dependency": dependency, "dependent": dependent}
        )
    )
    with pytest.raises(RuntimeError, match="stop failed"):
        asyncio.run(run_plugin_hooks(client, "on_shutdown", propagate=True))
    assert calls == ["dependent", "dependency"]
    asyncio.run(run_plugin_hooks(SimpleNamespace(), "on_shutdown", propagate=True))


def test_timed_out_lifecycle_hook_does_not_block_later_hooks(monkeypatch):
    module = ModuleType("sample_lifecycle")
    cancelled = []

    async def hang(client):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    module.hang = hang
    module.next = AsyncMock()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    timeout = asyncio.timeout
    monkeypatch.setattr(
        "cynthia.plugins.asyncio.timeout", lambda seconds: timeout(0.01)
    )
    plugin = Plugin(
        "sample", "", on_restart=("sample_lifecycle:hang", "sample_lifecycle:next")
    )
    client = SimpleNamespace(plugins=SimpleNamespace(active={"sample": plugin}))
    asyncio.run(run_plugin_hooks(client, "on_restart"))
    assert cancelled == [True]
    module.next.assert_awaited_once_with(client)


def test_ready_dispatches_plugin_hooks_after_discord_presence(monkeypatch):
    import cynthia.bot.bot as bot_module

    events = []

    async def presence(**kwargs):
        events.append("presence")

    async def hooks(client, event):
        events.append(event)

    monkeypatch.setattr(bot_module, "load_onmessage", AsyncMock())
    monkeypatch.setattr(bot_module, "run_plugin_hooks", hooks)
    client = SimpleNamespace(change_presence=presence)
    asyncio.run(bot_module.Bot.on_ready(client))
    assert events == ["presence", "on_ready"]


def test_root_prepare_delegates_to_non_root_owner(tmp_path, monkeypatch):
    config = tmp_path / "plugins.toml"
    config.write_text("plugins = []\n")
    manager = PluginManager(config)
    real_run = subprocess.run
    calls = []

    def run(*args, **kwargs):
        calls.append(kwargs.copy())
        kwargs.pop("user")
        kwargs.pop("group")
        kwargs.pop("extra_groups")
        return real_run(*args, **kwargs)

    monkeypatch.setenv("TEST_PLUGIN_SECRET", "must-not-be-inherited")
    monkeypatch.setattr("cynthia.plugins.sys.prefix", str(tmp_path))
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 0)
    monkeypatch.setattr("cynthia.plugins.subprocess.run", run)
    manager.prepare()
    assert not manager.errors
    assert manager.configured == {}
    assert calls[0]["user"] != 0 and calls[0]["group"] != 0
    assert 0 not in calls[0]["extra_groups"]
    assert "TEST_PLUGIN_SECRET" not in calls[0]["env"]


def test_root_helper_failure_does_not_abort_prepare(tmp_path, monkeypatch):
    config = tmp_path / "plugins.toml"
    config.write_text("plugins = []\n")
    manager = PluginManager(config)
    monkeypatch.setattr("cynthia.plugins.sys.prefix", str(tmp_path))
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "cynthia.plugins.subprocess.run",
        Mock(return_value=SimpleNamespace(returncode=1, stdout="", stderr="failure")),
    )
    manager.prepare()
    assert "Plugin helper failed" in manager.errors["plugins"]
    assert not manager.active


def test_plugin_files_follow_install_update_and_removal(repositories, tmp_path):
    repo = repositories
    names = ["bin/obs.sh", "deploy/obs/Cynthia.json"]
    remote = repo.create("sample", files=names)
    for name in names:
        path = remote / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"initial {name}")
    (remote / names[0]).chmod(0o755)
    git(remote, "add", *names)
    commit(remote, manifest(files=names))

    manager = repo.manager([("sample", None)])
    manager.prepare()
    assert not manager.errors
    assert (tmp_path / names[0]).read_text() == "initial bin/obs.sh"
    assert (tmp_path / names[0]).stat().st_mode & 0o777 == 0o755

    (remote / names[0]).write_text("updated launcher")
    git(remote, "add", names[0])
    updated = commit(remote, manifest(files=[names[0]]))
    manager = repo.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)
    manager = repo.manager([("sample", None)])
    manager.prepare()
    assert not manager.errors
    assert (tmp_path / names[0]).read_text() == "updated launcher"
    assert not (tmp_path / names[1]).exists()

    (tmp_path / names[0]).write_text("user customization")
    manager = repo.manager([])
    manager.prepare()
    assert (tmp_path / names[0]).read_text() == "user customization"
    assert not manager._state["sample"]["files"]
    manager = repo.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert (tmp_path / names[0]).read_text() == "user customization"


def test_plugin_removal_deletes_only_unchanged_owned_files(repositories, tmp_path):
    names = ["bin/obs.sh", "deploy/example"]
    remote = repositories.create("sample", files=names)
    for name in names:
        path = remote / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    git(remote, "add", *names)
    commit(remote, manifest(files=names))
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    (tmp_path / names[1]).chmod(0o600)
    manager = repositories.manager([])
    manager.prepare()
    assert not (tmp_path / names[0]).exists()
    assert (tmp_path / names[1]).read_text() == names[1]


def test_plugin_files_do_not_overwrite_existing_files(repositories, tmp_path):
    remote = repositories.create("sample", files=["bin/obs.sh"])
    (remote / "bin").mkdir()
    (remote / "bin/obs.sh").write_text("plugin")
    git(remote, "add", "bin/obs.sh")
    commit(remote, manifest(files=["bin/obs.sh"]))
    (tmp_path / "bin").mkdir()
    target = tmp_path / "bin/obs.sh"
    target.write_text("existing")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert target.read_text() == "existing"
    repositories.manager([]).prepare()
    assert target.read_text() == "existing"


def test_plugin_update_preserves_edited_managed_file(repositories, tmp_path):
    remote = repositories.create("sample", files=["bin/obs.sh"])
    (remote / "bin").mkdir()
    (remote / "bin/obs.sh").write_text("initial")
    git(remote, "add", "bin/obs.sh")
    commit(remote, manifest(files=["bin/obs.sh"]))
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    target = tmp_path / "bin/obs.sh"
    target.write_text("customized")
    (remote / "bin/obs.sh").write_text("upstream update")
    git(remote, "add", "bin/obs.sh")
    updated = commit(remote, manifest(files=["bin/obs.sh"]))
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert target.read_text() == "customized"
    repositories.manager([]).prepare()
    assert target.read_text() == "customized"


def test_interrupted_plugin_file_install_can_be_retried(
    repositories, tmp_path, monkeypatch
):
    remote = repositories.create("sample", files=["bin/obs.sh"])
    (remote / "bin").mkdir()
    (remote / "bin/obs.sh").write_text("plugin")
    git(remote, "add", "bin/obs.sh")
    commit(remote, manifest(files=["bin/obs.sh"]))
    manager = repositories.manager([("sample", None)])
    real_link = os.link
    monkeypatch.setattr("cynthia.plugins.os.link", Mock(side_effect=OSError("failure")))
    manager.prepare()
    assert "sample" in manager.errors
    assert not (tmp_path / "bin/obs.sh").exists()
    monkeypatch.setattr("cynthia.plugins.os.link", real_link)
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert (tmp_path / "bin/obs.sh").read_text() == "plugin"
    repositories.manager([]).prepare()
    assert not (tmp_path / "bin/obs.sh").exists()


def test_concurrent_file_creation_is_not_adopted(repositories, tmp_path, monkeypatch):
    remote = repositories.create("sample", files=["bin/obs.sh"])
    (remote / "bin").mkdir()
    (remote / "bin/obs.sh").write_text("plugin")
    git(remote, "add", "bin/obs.sh")
    commit(remote, manifest(files=["bin/obs.sh"]))
    real_link = os.link

    def create_before_link(source, destination):
        Path(destination).write_text("plugin")
        real_link(source, destination)

    monkeypatch.setattr("cynthia.plugins.os.link", create_before_link)
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "appeared during installation" in manager.errors["sample"]
    assert not manager._state["sample"]["files"]
    repositories.manager([]).prepare()
    assert (tmp_path / "bin/obs.sh").read_text() == "plugin"


@pytest.mark.parametrize(
    "name", ["../outside", "bin/../outside", "/bin/obs.sh", "other/file", "bin//x"]
)
def test_plugin_manifest_rejects_unsafe_file_paths(tmp_path, name):
    (tmp_path / "pyproject.toml").write_text(manifest(files=[name]))
    with pytest.raises(PluginError, match="Invalid plugin file path"):
        read_manifest(tmp_path, Plugin("sample", "https://github.com/example/sample"))


def test_plugin_files_reject_symlink_destination(repositories, tmp_path):
    remote = repositories.create("sample", files=["bin/obs.sh"])
    (remote / "bin").mkdir()
    (remote / "bin/obs.sh").write_text("plugin")
    git(remote, "add", "bin/obs.sh")
    commit(remote, manifest(files=["bin/obs.sh"]))
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "bin").symlink_to(outside, target_is_directory=True)
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "symlink" in manager.errors["sample"]
    assert not (outside / "obs.sh").exists()


def test_dependency_order_and_missing_plugin(repositories):
    repo = repositories
    repo.create("dependent", requires=["base"])
    repo.create("base")
    repo.create("broken", requires=["missing"])
    repo.create("blocked", requires=["broken"])
    manager = repo.manager(
        [("dependent", None), ("base", None), ("broken", None), ("blocked", None)]
    )
    manager.prepare()
    assert list(manager.active) == ["base", "dependent"]
    assert repo.installs == ["base", "dependent"]
    assert {"broken", "blocked"} <= manager.errors.keys()


def test_dependency_check_runs_after_all_plugin_installations(repositories):
    repositories.create("first")
    repositories.create("second")
    manager = repositories.manager([("first", None), ("second", None)])

    def check():
        assert repositories.installs == ["first", "second"]

    manager._check_environment.side_effect = check
    manager.prepare()
    assert set(manager.active) == {"first", "second"}
    manager._check_environment.assert_called_once()
    assert all(not receipt.get("needs_check") for receipt in manager._state.values())


def test_failed_dependency_check_is_retryable_without_reinstall(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager._check_environment.side_effect = PluginError("pip failed")
    manager.prepare()
    assert "dependency check failed" in manager.errors["sample"]
    assert not manager.active
    assert manager._state["sample"]["needs_check"]
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert repositories.installs == ["sample"]
    manager._check_environment.assert_called_once()
    assert not manager._state["sample"].get("needs_check")


def test_dependency_cycles_fail_without_installation(repositories):
    repositories.create("first", requires=["second"])
    repositories.create("second", requires=["first"])
    manager = repositories.manager([("first", None), ("second", None)])
    manager.prepare()
    assert not manager.active
    assert not repositories.installs
    assert set(manager.errors) == {"first", "second"}


def test_update_is_staged_then_installed_only_on_restart(repositories):
    repo = repositories
    remote = repo.create("sample")
    manager = repo.manager([("sample", None)])
    manager.prepare()
    initial = manager._state["sample"]["commit"]
    updated = commit(remote, manifest() + "\n# updated\n")

    manager = repo.manager([("sample", None)])
    manager.prepare()
    assert manager.updates == {"sample": updated}
    assert git(manager.root / "sample", "rev-parse", "HEAD") == initial
    assert repo.installs == ["sample"]
    manager.stage_update("sample", updated)
    assert git(manager.root / "sample", "rev-parse", "HEAD") == initial
    assert repo.installs == ["sample"]

    manager = repo.manager([("sample", None)])
    manager.prepare()
    assert manager.active.keys() == {"sample"}
    assert manager._state["sample"]["commit"] == updated
    assert "pending" not in manager._state["sample"]
    assert repo.installs == ["sample", "sample"]


def test_unstage_cancels_update_without_changing_installed_code(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    initial = manager._state["sample"]["commit"]
    updated = commit(remote, manifest() + "\n# updated\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)
    manager.unstage_update("sample")
    assert "pending" not in manager._state["sample"]
    assert manager.updates["sample"] == updated
    assert git(manager.root / "sample", "rev-parse", "HEAD") == initial
    assert repositories.installs == ["sample"]
    with pytest.raises(PluginError, match="No staged update"):
        manager.unstage_update("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert manager._state["sample"]["commit"] == initial
    assert repositories.installs == ["sample"]


def test_unstage_refuses_changed_receipt(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    updated = commit(remote, manifest() + "\n# updated\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)
    state_file = manager.root / "state.json"
    state = json.loads(state_file.read_text())
    state["sample"]["pending"] = "b" * 40
    state_file.write_text(json.dumps(state))
    with pytest.raises(PluginError, match="state changed"):
        manager.unstage_update("sample")
    assert json.loads(state_file.read_text())["sample"]["pending"] == "b" * 40


def test_unstage_recovers_from_failed_update_installation(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    initial = manager._state["sample"]["commit"]
    updated = commit(remote, manifest() + "\n# updated\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)
    manager = repositories.manager([("sample", None)])
    manager._install = Mock(side_effect=PluginError("installation failed"))
    manager.prepare()
    assert manager.errors["sample"] == "installation failed"
    manager.unstage_update("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert manager._state["sample"]["commit"] == initial


def test_unstage_update_after_failed_dependency_check_reinstalls_previous_commit(
    repositories,
):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    initial = manager._state["sample"]["commit"]
    updated = commit(remote, manifest() + "\n# updated\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)

    manager = repositories.manager([("sample", None)])
    manager._check_environment.side_effect = PluginError("pip failed")
    manager.prepare()
    assert "dependency check failed" in manager.errors["sample"]
    assert manager._state["sample"]["pending"] == updated
    manager.unstage_update("sample")

    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert manager._state["sample"]["commit"] == initial
    assert "pending" not in manager._state["sample"]
    assert repositories.installs == ["sample", "sample", "sample"]
    assert git(manager.root / "sample", "rev-parse", "HEAD") == initial


def test_update_after_failed_dependency_check_can_be_retried(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    updated = commit(remote, manifest() + "\n# updated\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    manager.stage_update("sample", updated)

    manager = repositories.manager([("sample", None)])
    manager._check_environment.side_effect = PluginError("pip failed")
    manager.prepare()
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert manager._state["sample"]["commit"] == updated
    assert "pending" not in manager._state["sample"]
    assert "previous_commit" not in manager._state["sample"]
    assert repositories.installs == ["sample", "sample"]


def test_pinned_commit_stays_pinned(repositories):
    remote = repositories.create("sample")
    pinned = git(remote, "rev-parse", "HEAD")
    commit(remote, manifest() + "\n# later\n")
    manager = repositories.manager([("sample", pinned)])
    manager.prepare()
    assert manager._state["sample"]["commit"] == pinned
    assert not manager.updates


def test_install_failure_blocks_dependents_but_not_independent_plugins(repositories):
    repo = repositories
    repo.create("base")
    repo.create("dependent", requires=["base"])
    repo.create("other")
    manager = repo.manager([("dependent", None), ("base", None), ("other", None)])
    original = manager._install

    def install(plugin, source):
        if plugin.name == "base":
            raise PluginError("installation failed")
        original(plugin, source)

    manager._install = install
    manager.prepare()
    assert set(manager.active) == {"other"}
    assert {"base", "dependent"} <= manager.errors.keys()


def test_dirty_plugin_is_not_overwritten(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    source = manager.root / "sample" / "pyproject.toml"
    source.write_text("local edits")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert source.read_text() == "local edits"
    assert "sample" in manager.errors


def test_changed_update_offer_requires_new_approval(repositories):
    remote = repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    offered = commit(remote, manifest() + "\n# offered\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    commit(remote, manifest() + "\n# changed\n")
    with pytest.raises(PluginError, match="remote changed"):
        manager.stage_update("sample", offered)
    assert "pending" not in manager._state["sample"]


def test_non_fast_forward_update_is_not_offered(repositories):
    remote = repositories.create("sample")
    first = git(remote, "rev-parse", "HEAD")
    commit(remote, manifest() + "\n# installed\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    git(remote, "checkout", "--detach", first)
    commit(remote, manifest() + "\n# different history\n")
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.active
    assert not manager.updates


def test_existing_unrelated_distribution_is_not_replaced(repositories):
    repositories.create("sample")
    repositories.installed["cynthia-test-sample"] = "0.5"
    manager = repositories.manager([("sample", None)])
    manager.prepare()
    assert "sample" in manager.errors
    assert not repositories.installs


def test_missing_installation_receipt_distribution_blocks_activation(repositories):
    repositories.create("sample")
    manager = repositories.manager([("sample", None)])
    manager._install = Mock()
    manager.prepare()
    assert not manager.active
    assert "declared Python project" in manager.errors["sample"]


@pytest.mark.parametrize(
    "contents",
    [
        '[[plugins]]\nname="../escape"\nrepository="https://github.com/example/sample"',
        '[[plugins]]\nname="sample"\nrepository="https://evil.invalid/example/sample"',
        '[[plugins]]\nname="sample"\nrepository="https://github.com/example/sample"\nref="--upload-pack=bad"',
    ],
)
def test_invalid_config_executes_nothing(tmp_path, contents):
    config = tmp_path / "plugins.toml"
    config.write_text(contents)
    manager = PluginManager(config)
    manager._run = Mock()
    manager.prepare()
    assert manager.errors
    manager._run.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        lambda text: text.replace("api = 1", "api = 2"),
        lambda text: text.replace('name = "sample"', 'name = "other"'),
        lambda text: text.replace(
            "applications = []", 'applications = ["cynthia.bot.applications.nxbt"]'
        ),
        lambda text: text.replace("daemons = []", 'daemons = ["sample.worker"]'),
        lambda text: text.replace(">=3.11,<3.12", "<3"),
    ],
)
def test_invalid_manifest_is_rejected_without_import(tmp_path, change):
    (tmp_path / "pyproject.toml").write_text(change(manifest()))
    with pytest.raises(PluginError):
        read_manifest(tmp_path, Plugin("sample", "https://github.com/example/sample"))


@pytest.mark.parametrize("root", [False, True])
def test_pip_install_refuses_root_or_system_python(tmp_path, monkeypatch, root):
    manager = PluginManager(tmp_path / "plugins.toml")
    manager._run = Mock()
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 0 if root else 1000)
    if not root:
        monkeypatch.setattr("cynthia.plugins.sys.prefix", sys.base_prefix)
    with pytest.raises(PluginError, match="non-root"):
        manager._install(Plugin("sample", ""), tmp_path)
    manager._run.assert_not_called()


def test_install_constrains_shared_packages_and_checks_environment(
    tmp_path, monkeypatch
):
    manager = PluginManager(tmp_path / "plugins.toml")
    plugin = Plugin("sample", "", project="cynthia-test-sample", version="1.0")
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 1000)
    monkeypatch.setattr("cynthia.plugins.sys.prefix", str(tmp_path / "venv"))
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if "--report" in args:
            constraints = Path(args[args.index("--constraint") + 1]).read_text()
            assert "cynthia==" in constraints.lower()
            Path(args[args.index("--report") + 1]).write_text(
                json.dumps(
                    {
                        "install": [
                            {"metadata": {"name": plugin.project, "version": "1.0"}}
                        ],
                    }
                )
            )
        return ""

    manager._run = run
    manager._install(plugin, tmp_path)
    manager._check_environment()
    assert len(calls) == 3
    assert "--dry-run" in calls[0]
    assert "--constraint" in calls[1]
    assert calls[-1][-2:] == ("pip", "check")


def test_pip_plan_cannot_replace_shared_package(tmp_path, monkeypatch):
    manager = PluginManager(tmp_path / "plugins.toml")
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 1000)
    monkeypatch.setattr("cynthia.plugins.sys.prefix", str(tmp_path / "venv"))
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        Path(args[args.index("--report") + 1]).write_text(
            json.dumps(
                {
                    "install": [{"metadata": {"name": "pip", "version": "1.0"}}],
                }
            )
        )

    manager._run = run
    with pytest.raises(PluginError, match="replace shared package pip"):
        manager._install(Plugin("sample", "", project="cynthia-test-sample"), tmp_path)
    assert len(calls) == 1


def test_plugin_daemons_are_registered_without_starting_processes(
    monkeypatch, tmp_path
):
    from cynthia.daemons import dman as dman_module
    from cynthia.daemons.daemon import Daemon
    from cynthia.utils.namespace import Namespace

    module = ModuleType("test_plugin_worker")
    module.ExampleDaemon = type(
        "ExampleDaemon",
        (Daemon,),
        {"__module__": module.__name__},
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(dman_module, "_core_modules", lambda *a, **k: [])
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["sample"] = Plugin(
        "sample",
        "",
        daemons=(f"{module.__name__}:ExampleDaemon",),
    )
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager._DMan__loaded_daemons = Namespace()

    count, errors = manager.load_daemons()

    assert count == 1
    assert not errors
    assert manager.loaded_daemons["ExampleDaemon"] is module.ExampleDaemon


def test_manifest_rejects_replacement_without_matching_export(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        manifest() + '\nreplaces = ["UVCDaemon"]\n'
    )
    with pytest.raises(PluginError, match="must be exported"):
        read_manifest(tmp_path, Plugin("sample", "https://github.com/example/sample"))


def test_manifest_validates_web_route_factory(tmp_path):
    source = manifest() + '\nweb = ["sample.routes:create_router"]\n'
    (tmp_path / "pyproject.toml").write_text(source)
    plugin = read_manifest(
        tmp_path, Plugin("sample", "https://github.com/example/sample")
    )
    assert plugin.web == ("sample.routes:create_router",)

    (tmp_path / "pyproject.toml").write_text(
        source.replace("sample.routes:create_router", "cynthia.web:create_router")
    )
    with pytest.raises(PluginError, match="Invalid web export"):
        read_manifest(tmp_path, Plugin("sample", "https://github.com/example/sample"))


def test_unconnected_web_exports_do_not_disable_plugins(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module

    monkeypatch.setattr(dman_module, "_core_modules", lambda *a, **k: [])
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "web": Plugin("web", "", web=("sample.routes:create_router",)),
        "dependent": Plugin("dependent", "", requires=("web",)),
    }
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)

    _, errors = manager.load_daemons()
    assert not errors
    assert set(plugins.active) == {"web", "dependent"}
    assert not plugins.disabled


def test_plugin_replaces_only_declared_bundled_daemons(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module
    from cynthia.daemons.daemon import Daemon

    bundled = ModuleType("cynthia.daemons.legacy_capture")
    bundled.UVCDaemon = type("UVCDaemon", (Daemon,), {"__module__": bundled.__name__})
    plugin_module = ModuleType("test_capture_plugin")
    plugin_module.UVCDaemon = type(
        "UVCDaemon", (Daemon,), {"__module__": plugin_module.__name__}
    )
    monkeypatch.setitem(sys.modules, bundled.__name__, bundled)
    monkeypatch.setitem(sys.modules, plugin_module.__name__, plugin_module)
    monkeypatch.setattr(
        dman_module,
        "_core_modules",
        lambda *args, **kwargs: ["legacy_capture"],
    )
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["capture"] = Plugin(
        "capture",
        "",
        daemons=(f"{plugin_module.__name__}:UVCDaemon",),
        replaces=("UVCDaemon",),
    )
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager._policies = {}

    count, errors = manager.load_daemons()
    assert count == 1 and not errors
    assert manager.loaded_daemons["UVCDaemon"] is plugin_module.UVCDaemon


def test_failed_plugin_restores_replaced_bundled_daemon(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module
    from cynthia.daemons.daemon import Daemon

    bundled = ModuleType("cynthia.daemons.legacy_capture")
    bundled.UVCDaemon = type("UVCDaemon", (Daemon,), {"__module__": bundled.__name__})
    plugin_module = ModuleType("test_broken_capture_plugin")
    plugin_module.UVCDaemon = type(
        "UVCDaemon", (Daemon,), {"__module__": plugin_module.__name__}
    )
    monkeypatch.setitem(sys.modules, bundled.__name__, bundled)
    monkeypatch.setitem(sys.modules, plugin_module.__name__, plugin_module)
    monkeypatch.setattr(
        dman_module,
        "_core_modules",
        lambda *args, **kwargs: ["legacy_capture"],
    )
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["capture"] = Plugin(
        "capture",
        "",
        daemons=(
            f"{plugin_module.__name__}:UVCDaemon",
            f"{plugin_module.__name__}:MissingDaemon",
        ),
        replaces=("UVCDaemon",),
    )
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)

    count, errors = manager.load_daemons()
    assert count == 1 and errors
    assert manager.loaded_daemons["UVCDaemon"] is bundled.UVCDaemon
    assert "capture" in plugins.disabled


def test_resource_provider_manifest_validated_without_import(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        manifest() + '\nresource_provider = "sample.resources:provide"\n'
    )
    plugin = read_manifest(tmp_path, Plugin("sample", ""))
    assert plugin.resource_provider == "sample.resources:provide"
    manager = PluginManager(tmp_path / "plugins.toml")
    manager.active["sample"] = plugin
    manager._restore(manager._snapshot())
    assert manager.active["sample"].resource_provider == plugin.resource_provider
    (tmp_path / "pyproject.toml").write_text(
        manifest() + '\nresource_provider = "cynthia.forbidden:provide"\n'
    )
    with pytest.raises(PluginError, match="Invalid resource provider"):
        read_manifest(tmp_path, Plugin("sample", ""))


def test_multiple_resource_providers_own_independent_bundles(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from cynthia.daemons.dman import DMan

    expected = {"alpha": object(), "beta": object()}
    closed = []
    module = ModuleType("test_resource_provider")

    @contextmanager
    def provide(key):
        try:
            yield {key: expected[key]}
        finally:
            closed.append(key)

    module.first = lambda: provide("alpha")
    module.second = lambda: provide("beta")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["first"] = Plugin(
        "first", "", resource_provider=f"{module.__name__}:first"
    )
    plugins.active["second"] = Plugin(
        "second", "", resource_provider=f"{module.__name__}:second"
    )
    manager = DMan.__new__(DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.resources, manager._resource_owners = {}, {}
    manager._create_resources()
    assert manager.resources == expected
    manager._close_resources()
    manager._close_resources()
    assert manager.resources == {} and closed == ["beta", "alpha"]


def test_failed_resource_provider_disables_dependents(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module

    module = ModuleType("test_failed_resource_provider")
    module.create = Mock(side_effect=RuntimeError("cannot allocate"))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["provider"] = Plugin(
        "provider", "", resource_provider=f"{module.__name__}:create"
    )
    plugins.active["dependent"] = Plugin("dependent", "", requires=("provider",))
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.resources, manager._resource_owners = {}, {}
    manager.load_daemons = Mock()

    manager._create_resources()
    assert manager.resources == {}
    assert set(plugins.disabled) == {"provider", "dependent"}
    manager.load_daemons.assert_called_once()


def test_invalid_resource_bundle_is_closed(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from cynthia.daemons.dman import DMan

    closed = []
    module = ModuleType("test_invalid_resource_provider")

    @contextmanager
    def provide():
        try:
            yield {"": object()}
        finally:
            closed.append(True)

    module.provide = provide
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["provider"] = Plugin(
        "provider", "", resource_provider=f"{module.__name__}:provide"
    )
    manager = DMan.__new__(DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.resources, manager._resource_owners = {}, {}
    manager.load_daemons = Mock()
    manager._create_resources()
    assert manager.resources == {} and closed == [True]
    assert "provider" in plugins.disabled


def test_duplicate_resource_closes_only_rejected_provider(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from cynthia.daemons import dman as dman_module

    closed = []
    module = ModuleType("test_duplicate_resource_provider")

    @contextmanager
    def provide(owner):
        try:
            yield {"shared": owner}
        finally:
            closed.append(owner)

    module.first = lambda: provide("first")
    module.second = lambda: provide("second")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "first": Plugin("first", "", resource_provider=f"{module.__name__}:first"),
        "second": Plugin("second", "", resource_provider=f"{module.__name__}:second"),
    }
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.resources, manager._resource_owners = {}, {}
    manager.load_daemons = Mock()

    manager._create_resources()
    assert manager.resources == {"shared": "first"}
    assert set(plugins.disabled) == {"second"}
    assert closed == ["second"]
    manager.load_daemons.assert_called_once()
    manager._close_resources()
    assert closed == ["second", "first"]


def test_resource_cleanup_continues_after_provider_failure(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from cynthia.daemons.dman import DMan

    closed = []
    module = ModuleType("test_cleanup_resource_provider")

    @contextmanager
    def provide(owner):
        try:
            yield {owner: object()}
        finally:
            closed.append(owner)
            if owner == "second":
                raise RuntimeError("cleanup failed")

    module.first = lambda: provide("first")
    module.second = lambda: provide("second")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "first": Plugin("first", "", resource_provider=f"{module.__name__}:first"),
        "second": Plugin("second", "", resource_provider=f"{module.__name__}:second"),
    }
    manager = DMan.__new__(DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.resources, manager._resource_owners = {}, {}
    manager._create_resources()
    manager._close_resources()
    assert manager.resources == {} and closed == ["second", "first"]


def test_resource_bundle_is_closed_when_provider_becomes_inactive(
    monkeypatch, tmp_path
):
    from contextlib import contextmanager

    from cynthia.daemons.dman import DMan

    closed = []
    module = ModuleType("test_pruned_resource_provider")

    @contextmanager
    def provide():
        try:
            yield {"thing": object()}
        finally:
            closed.append(True)

    module.provide = provide
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["dependent"] = Plugin(
        "dependent",
        "",
        requires=("base",),
        resource_provider=f"{module.__name__}:provide",
    )
    manager = DMan.__new__(DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.resources, manager._resource_owners = {}, {}
    manager._create_resources()
    plugins.block("base", "failed")
    manager._prune_resources()
    assert manager.resources == {} and closed == [True]


def test_invalid_daemon_blocks_plugin_and_dependents(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module
    from cynthia.utils.namespace import Namespace

    module = ModuleType("test_invalid_plugin_worker")
    module.NotDaemon = str
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(dman_module, "_core_modules", lambda *a, **k: [])
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "base": Plugin("base", "", daemons=(f"{module.__name__}:NotDaemon",)),
        "dependent": Plugin("dependent", "", requires=("base",)),
    }
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    count, errors = manager.load_daemons()
    assert count == 0 and errors
    assert not plugins.active
    assert set(plugins.errors) == {"base", "dependent"}


@pytest.mark.parametrize("with_twitch", [False, True])
def test_plugin_daemon_requires_declared_twitch_worker(
    monkeypatch, tmp_path, with_twitch
):
    from cynthia.daemons import dman as dman_module
    from cynthia.daemons.daemon import Daemon

    module = ModuleType("test_optional_llm")
    module.LLMDaemon = type(
        "LLMDaemon",
        (Daemon,),
        {"__module__": module.__name__, "REQUIRES": ("TwitchDaemon",)},
    )
    twitch = ModuleType("test_optional_twitch")
    twitch.TwitchDaemon = type(
        "TwitchDaemon", (Daemon,), {"__module__": twitch.__name__}
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setitem(sys.modules, twitch.__name__, twitch)
    monkeypatch.setattr(
        dman_module,
        "_core_modules",
        lambda *args, **kwargs: [],
    )
    plugins = PluginManager(tmp_path / "plugins.toml")
    if with_twitch:
        plugins.active["twitch"] = Plugin(
            "twitch", "", daemons=("test_optional_twitch:TwitchDaemon",)
        )
    plugins.active["llm"] = Plugin("llm", "", daemons=("test_optional_llm:LLMDaemon",))
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager._policies = {}
    _, errors = manager.load_daemons()
    assert bool(errors) is not with_twitch
    assert ("LLMDaemon" in manager.loaded_daemons) is with_twitch


def test_plugin_applications_load_and_reload(monkeypatch):
    from cynthia.bot.applications.tree import CommandTree

    async def run():
        module = ModuleType("test_plugin_app")

        @app_commands.command(name="plugin_example")
        async def example(interaction: discord.Interaction):
            pass

        module.__application__ = example
        monkeypatch.setitem(sys.modules, module.__name__, module)
        import cynthia.bot.applications.tree as tree_module

        original = tree_module.importlib.reload
        monkeypatch.setattr(
            tree_module.importlib,
            "reload",
            lambda item: item if item is module else original(item),
        )
        client = discord.Client(intents=discord.Intents.none())
        client.plugins = SimpleNamespace(
            active={
                "sample": Plugin("sample", "", applications=(module.__name__,)),
            }
        )
        tree = CommandTree(client)
        try:
            _, errors = await tree.load_commands()
            assert not errors
            assert tree.get_command("plugin_example") is example
            assert not await tree.reload_module(module.__name__)
            assert tree.get_command("plugin_example") is example
        finally:
            await client.close()

    asyncio.run(run())


def test_plugin_cogs_join_normal_extension_loading():
    from cynthia.bot.bot import Bot

    async def run():
        bot = SimpleNamespace(
            _discover_cogs=Mock(return_value=[]),
            plugins=SimpleNamespace(
                active={"sample": Plugin("sample", "", cogs=("sample.extension",))},
                disabled={},
            ),
            load_extension=AsyncMock(),
        )
        await Bot.load_cogs(bot)
        bot.load_extension.assert_awaited_once_with("sample.extension")
        assert bot.loaded_cog_count == 1

    asyncio.run(run())


def test_failed_plugin_cog_blocks_dependents_and_stops_workers_in_order():
    from cynthia.bot.bot import Bot

    async def run():
        plugins = PluginManager()
        plugins.active = {
            "base": Plugin("base", "", cogs=("base.extension",)),
            "dependent": Plugin(
                "dependent",
                "",
                requires=("base",),
                cogs=("dependent.extension",),
            ),
        }
        bot = SimpleNamespace(
            _discover_cogs=Mock(return_value=[]),
            plugins=plugins,
            load_extension=AsyncMock(side_effect=RuntimeError("broken extension")),
            extensions={},
            dman=SimpleNamespace(
                plugin_daemons={
                    "base": ["BaseDaemon"],
                    "dependent": ["DependentDaemon"],
                },
                running_daemons={"BaseDaemon": object(), "DependentDaemon": object()},
                _dependency_order=Mock(return_value=["BaseDaemon", "DependentDaemon"]),
                stop_daemons=AsyncMock(),
            ),
        )
        await Bot.load_cogs(bot)
        bot.load_extension.assert_awaited_once_with("base.extension")
        assert not plugins.active
        assert [
            call.kwargs["daemons"] for call in bot.dman.stop_daemons.await_args_list
        ] == [
            ["DependentDaemon"],
            ["BaseDaemon"],
        ]

    asyncio.run(run())


def test_plugin_command_collision_preserves_core_and_rolls_back_plugin(monkeypatch):
    from cynthia.bot.applications.tree import CommandTree

    async def run():
        module = ModuleType("test_plugin_collision")

        @app_commands.command(name="plugin_before_collision")
        async def first(interaction: discord.Interaction):
            pass

        @app_commands.command(name="set_status")
        async def duplicate(interaction: discord.Interaction):
            pass

        module.__application__ = [first, duplicate]
        monkeypatch.setitem(sys.modules, module.__name__, module)
        import cynthia.bot.applications.tree as tree_module

        original = tree_module.importlib.reload
        monkeypatch.setattr(
            tree_module.importlib,
            "reload",
            lambda item: item if item is module else original(item),
        )
        client = discord.Client(intents=discord.Intents.none())
        client.plugins = PluginManager()
        client.plugins.active["sample"] = Plugin(
            "sample", "", applications=(module.__name__,)
        )
        tree = CommandTree(client)
        try:
            _, errors = await tree.load_commands()
            assert errors
            assert tree.get_command("set_status") is not duplicate
            assert tree.get_command("plugin_before_collision") is None
            assert not any(
                item.startswith(module.__name__) for item in tree.loaded_commands
            )
        finally:
            await client.close()

    asyncio.run(run())


def test_plugin_report_contains_owner_only_update_view():
    from cynthia.views.plugins import PluginUpdates, report_plugins

    async def run():
        owner = SimpleNamespace(send=AsyncMock())
        manager = SimpleNamespace(
            errors={"broken": "Missing dependency"},
            updates={"sample": "a" * 40},
            active={"sample": Plugin("sample", "")},
        )
        bot = SimpleNamespace(
            plugins=manager,
            owner="42",
            fetch_user=AsyncMock(return_value=owner),
        )
        await report_plugins(bot)
        assert owner.send.await_count == 2
        view = owner.send.await_args.kwargs["view"]
        assert isinstance(view, PluginUpdates)
        assert view.owner == "42"
        view.stop()

    asyncio.run(run())


def test_plugin_update_button_checks_owner_and_only_stages():
    from cynthia.views.plugins import PluginUpdates

    async def run():
        manager = SimpleNamespace(stage_update=Mock())
        view = PluginUpdates(manager, 42, [("sample", "a" * 40)])
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=1),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            message=None,
        )
        button = view.children[0]
        await button.callback(interaction)
        manager.stage_update.assert_not_called()
        interaction.user.id = 42
        await button.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        manager.stage_update.assert_called_once_with("sample", "a" * 40)
        assert button.disabled
        assert "Restart Cynthia" in interaction.followup.send.await_args.args[0]
        view.stop()

    asyncio.run(run())


def test_stage_all_is_owner_only_and_reports_partial_failure():
    from cynthia.views.plugins import PluginUpdates

    async def run():
        offers = [("first", "a" * 40), ("second", "b" * 40)]
        manager = SimpleNamespace(updates=dict(offers))

        def stage(name, commit):
            if name == "second":
                raise PluginError("remote changed")
            manager.updates.pop(name)

        manager.stage_update = Mock(side_effect=stage)
        view = PluginUpdates(manager, 42, offers, all_offers=offers)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=1),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            message=None,
        )
        button = view.children[-1]
        await button.callback(interaction)
        manager.stage_update.assert_not_called()
        interaction.user.id = 42
        await button.callback(interaction)
        assert manager.stage_update.call_count == 2
        assert view.buttons["first"].disabled
        assert not view.buttons["second"].disabled
        assert not button.disabled
        message = interaction.followup.send.await_args.args[0]
        assert "Staged: first" in message and "second: remote changed" in message
        assert manager.updates == {"second": "b" * 40}
        view.stop()

    asyncio.run(run())


def test_stage_all_covers_multiple_update_pages():
    from cynthia.views.plugins import report_plugins

    async def run():
        offers = {f"plugin-{i}": f"{i:040x}" for i in range(25)}
        manager = SimpleNamespace(
            errors={},
            updates=dict(offers),
            active={name: Plugin(name, "") for name in offers},
        )
        manager.stage_update = Mock(
            side_effect=lambda name, commit: manager.updates.pop(name)
        )
        owner = SimpleNamespace(send=AsyncMock(side_effect=[None, None]))
        bot = SimpleNamespace(
            plugins=manager, owner="42", fetch_user=AsyncMock(return_value=owner)
        )
        await report_plugins(bot)
        first = owner.send.await_args_list[0].kwargs["view"]
        second = owner.send.await_args_list[1].kwargs["view"]
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=42),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            message=None,
        )
        await first.children[-1].callback(interaction)
        assert manager.stage_update.call_count == 25
        assert not manager.updates
        assert all(button.disabled for button in second.children)
        first.stop()
        second.stop()

    asyncio.run(run())


def test_plugin_unstage_command_requires_owner_and_reports_result():
    from cynthia.bot.applications.status import plugin_unstage

    async def run():
        manager = SimpleNamespace(unstage_update=Mock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=7),
            client=SimpleNamespace(owner="42", plugins=manager),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with pytest.raises(app_commands.CheckFailure):
            await plugin_unstage.checks[0](interaction)
        interaction.user.id = 42
        assert await plugin_unstage.checks[0](interaction)
        await plugin_unstage.callback(interaction, "sample")
        manager.unstage_update.assert_called_once_with("sample")
        assert "unstaged" in interaction.followup.send.await_args.args[0]

    asyncio.run(run())
