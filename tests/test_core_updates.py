import json
import subprocess
from unittest.mock import Mock

import pytest

from cynthia.core_updates import CORE_REPOSITORY, apply_core, poll_core, stage_core
from cynthia.plugins import PluginError, PluginManager


def git(path, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "tag.gpgSign=false",
            "-c",
            "commit.gpgSign=false",
            "-C",
            str(path),
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def core_repo(tmp_path, monkeypatch):
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-b", "master")
    installed = {"version": "1.0"}
    release_time = Mock(return_value=1700000000)
    monkeypatch.setattr(
        "cynthia.core_updates.importlib.metadata.version",
        lambda name: installed["version"],
    )
    monkeypatch.setattr(PluginManager, "_release_time", staticmethod(release_time))

    def release(version, *, tag=None, python=">=3.11,<3.12", name="cynthia"):
        (remote / "pyproject.toml").write_text(
            "[project]\n"
            f'name = "{name}"\n'
            f'version = "{version}"\n'
            f'requires-python = "{python}"\n'
        )
        git(remote, "add", ".")
        git(
            remote,
            "-c",
            "user.name=Core Test",
            "-c",
            "user.email=core@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            f"release {version}",
        )
        if tag:
            git(remote, "tag", tag)
        return git(remote, "rev-parse", "HEAD")

    def manager():
        result = PluginManager(tmp_path / "plugins.toml")
        result.core = {}
        run = result._run

        def local(*args, **kwargs):
            if args[0] == "git" and args[-3:] != (
                "remote",
                "get-url",
                "origin",
            ):
                args = (
                    "git",
                    "-c",
                    f"url.{remote}.insteadOf={CORE_REPOSITORY}",
                    *args[1:],
                )
            return run(*args, **kwargs)

        def install(plugin, source):
            assert plugin.name == "_core"
            assert plugin.project == "cynthia"
            installed["version"] = plugin.version

        result._run = local
        result._install = Mock(side_effect=install)
        result._check_environment = Mock()
        result._progress = Mock()
        return result

    return remote, release, manager, installed, release_time


def test_poll_offers_only_tags_never_master_and_caches_metadata(core_repo):
    remote, release, create_manager, _, release_time = core_repo
    tagged = release("2.0", tag="v2.0")
    head = release("3.0")
    manager = create_manager()
    assert poll_core(manager)["commit"] == tagged
    source = manager.root / ".core"
    assert git(source, "ls-files") == ""
    assert git(remote, "rev-parse", "HEAD") == head
    offer = poll_core(create_manager())
    assert offer["version"] == "2.0"
    assert offer["released_at"] == 1700000000
    release_time.assert_called_once_with(CORE_REPOSITORY, "v2.0")
    manager._install.assert_not_called()
    manager._check_environment.assert_not_called()


def test_annotated_tag_uses_peeled_commit(core_repo):
    remote, release, create_manager, _, _ = core_repo
    commit = release("2.0")
    git(
        remote,
        "-c",
        "user.name=Core Test",
        "-c",
        "user.email=core@example.invalid",
        "tag",
        "-a",
        "v2.0",
        "-m",
        "release",
    )
    manager = create_manager()
    assert poll_core(manager)["commit"] == commit
    stage_core(manager, commit)
    assert manager.core["pending"]["commit"] == commit


def test_tag_only_release_with_unavailable_github_metadata_is_cached(core_repo):
    _, release, create_manager, _, release_time = core_repo
    release_time.return_value = None
    release("2.0", tag="v2.0")
    manager = create_manager()
    assert poll_core(manager)["released_at"] is None
    assert poll_core(create_manager())["released_at"] is None
    release_time.assert_called_once()


def test_poll_chooses_newest_compatible_and_skips_mislabeled_prereleases(core_repo):
    _, release, create_manager, _, release_time = core_repo
    compatible = release("2.0", tag="v2.0")
    release("3.0", tag="v3.0", python=">=3.12")
    release("4.0", tag="v9.0")
    release("10.0rc1", tag="v10.0rc1")
    release("11.0", tag="v11.0", name="not-cynthia")
    manager = create_manager()
    assert poll_core(manager)["commit"] == compatible
    assert poll_core(manager)["commit"] == compatible
    assert release_time.call_count == 4
    manager._install.assert_not_called()


@pytest.mark.parametrize("running", ["1.0", "2.0", "3.0.dev1", "99.0"])
def test_poll_no_newer_compatible_release(core_repo, running):
    _, release, create_manager, installed, _ = core_repo
    installed["version"] = running
    release("1.0", tag="v1.0")
    release("100.0", tag="v100.0", python=">=3.12")
    manager = create_manager()
    assert poll_core(manager) is None
    assert "offer" not in manager.core


def test_stage_exact_offer_without_checkout_or_install_and_preserve_pending(core_repo):
    remote, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    assert manager.core["pending"]["commit"] == commit
    assert "offer" not in manager.core
    assert git(manager.root / ".core", "ls-files") == ""
    manager._install.assert_not_called()
    manager._check_environment.assert_not_called()
    release("3.0", tag="v3.0")
    assert poll_core(manager)["version"] == "3.0"
    assert manager.core["pending"]["commit"] == commit
    assert git(remote, "rev-parse", "HEAD") != commit


def test_stage_rejects_stale_offer_and_moved_tag(core_repo):
    remote, release, create_manager, _, _ = core_repo
    old = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    new = release("2.1")
    with pytest.raises(PluginError, match="stale"):
        stage_core(manager, new)
    git(remote, "tag", "-f", "v2.0", new)
    with pytest.raises(PluginError, match="mutable"):
        stage_core(manager, old)
    assert "pending" not in manager.core
    assert poll_core(manager) is None
    manager._install.assert_not_called()


def test_apply_exact_pending_offline_ignores_later_master_and_release(core_repo):
    remote, release, create_manager, installed, release_time = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    release("3.0", tag="v3.0")
    latest = release("4.0")
    fresh = create_manager()
    fresh._fetch = Mock(side_effect=PluginError("offline"))
    assert apply_core(fresh) is True
    assert fresh.core["reexec"] is True
    assert "pending" not in fresh.core
    assert installed["version"] == "2.0"
    assert git(fresh.root / ".core", "rev-parse", "HEAD") == commit
    assert git(remote, "rev-parse", "HEAD") == latest
    fresh._fetch.assert_not_called()
    fresh._install.assert_called_once()
    fresh._check_environment.assert_called_once()
    release_time.assert_called_once()
    assert apply_core(create_manager()) is False


def test_apply_can_refetch_missing_exact_commit_without_following_head(core_repo):
    _, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    release("3.0", tag="v3.0")
    source = manager.root / ".core"
    # A fresh empty object cache models restored pending state without source data.
    for path in (source / ".git" / "objects").rglob("*"):
        if path.is_file():
            path.unlink()
    fresh = create_manager()
    fetch = fresh._fetch
    fresh._fetch = Mock(wraps=fetch)
    assert apply_core(fresh) is True
    assert fresh._fetch.call_args.args[0].ref == commit
    assert git(source, "rev-parse", "HEAD") == commit


@pytest.mark.parametrize("failure", ["install", "environment", "version"])
def test_apply_partial_failure_keeps_durable_pending(core_repo, failure):
    _, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    if failure == "install":
        manager._install.side_effect = RuntimeError("pip failed")
    elif failure == "environment":
        manager._check_environment.side_effect = PluginError("broken dependencies")
    else:
        manager._install.side_effect = None
    with pytest.raises(PluginError):
        apply_core(manager)
    assert manager.core["pending"]["commit"] == commit
    assert "reexec" not in manager.core
    state = json.loads((manager.root / ".core-update.json").read_text())
    assert state["pending"]["commit"] == commit


def test_offline_poll_preserves_staged_intent(core_repo):
    _, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    fresh = create_manager()
    original_git = fresh._git

    def offline(source, *args):
        if args[0] == "ls-remote":
            raise PluginError("offline")
        return original_git(source, *args)

    fresh._git = offline
    assert poll_core(fresh) is None
    assert fresh.core["pending"]["commit"] == commit
    fresh._install.assert_not_called()


@pytest.mark.parametrize("action", [stage_core, apply_core])
@pytest.mark.parametrize("unsafe", ["origin", "dirty", "untracked"])
def test_stage_and_apply_refuse_unsafe_source_cache(core_repo, action, unsafe):
    _, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    if action is apply_core:
        stage_core(manager, commit)
    source = manager.root / ".core"
    git(source, "checkout", "--detach", commit)
    if unsafe == "origin":
        git(source, "remote", "set-url", "origin", "https://example.invalid/core")
    elif unsafe == "dirty":
        (source / "pyproject.toml").write_text("user work")
    else:
        (source / "setup.py").write_text("user work")
    with pytest.raises(PluginError, match="origin|local changes"):
        action(manager, commit) if action is stage_core else action(manager)
    manager._install.assert_not_called()


@pytest.mark.parametrize(
    "contents",
    [
        "not json",
        "[]",
        '{"schema": true, "releases": {}}',
        '{"schema": 1, "releases": {}, "pending": {"commit": "abc"}}',
        '{"schema": 999, "releases": {}}',
    ],
)
def test_invalid_persistent_state_rejected_without_install(core_repo, contents):
    _, _, create_manager, _, _ = core_repo
    manager = create_manager()
    manager.root.mkdir()
    (manager.root / ".core-update.json").write_text(contents)
    with pytest.raises(PluginError, match="state"):
        apply_core(manager)
    manager._install.assert_not_called()


def test_pending_state_must_match_immutable_release_receipt(core_repo):
    _, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    path = manager.root / ".core-update.json"
    state = json.loads(path.read_text())
    state["pending"]["commit"] = "a" * 40
    path.write_text(json.dumps(state))
    with pytest.raises(PluginError, match="immutable"):
        apply_core(manager)
    manager._install.assert_not_called()


def test_apply_rechecks_python_compatibility_and_preserves_pending(
    core_repo, monkeypatch
):
    _, release, create_manager, _, _ = core_repo
    commit = release("2.0", tag="v2.0")
    manager = create_manager()
    poll_core(manager)
    stage_core(manager, commit)
    monkeypatch.setattr("cynthia.core_updates.sys.version_info", (3, 12, 0))
    with pytest.raises(PluginError, match="incompatible"):
        apply_core(manager)
    assert manager.core["pending"]["commit"] == commit
    manager._install.assert_not_called()


def test_state_symlink_refused_without_modifying_target(core_repo):
    _, _, create_manager, _, _ = core_repo
    manager = create_manager()
    manager.root.mkdir()
    target = manager.root.parent / "user-file"
    target.write_text("user work")
    (manager.root / ".core-update.json").symlink_to(target)
    with pytest.raises(PluginError, match="symlink"):
        apply_core(manager)
    assert target.read_text() == "user work"
    manager._install.assert_not_called()


def test_no_pending_is_noop_without_source_or_metadata_requests(core_repo):
    _, _, create_manager, _, release_time = core_repo
    manager = create_manager()
    assert apply_core(manager) is False
    assert not (manager.root / ".core").exists()
    manager._install.assert_not_called()
    release_time.assert_not_called()
