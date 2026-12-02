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

from cynthia.plugins import Plugin, PluginError, PluginManager, read_manifest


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


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(path, contents):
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


def test_unconnected_web_exports_fail_closed(monkeypatch, tmp_path):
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
    assert errors and not plugins.active
    assert set(plugins.disabled) == {"web", "dependent"}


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


def test_plugin_frame_provider_owns_parent_rings(monkeypatch, tmp_path):
    from cynthia.daemons.dman import DMan

    expected = (object(), object(), object())
    module = ModuleType("test_frame_provider")
    module.create = lambda: expected
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["capture"] = Plugin(
        "capture", "", frame_provider=f"{module.__name__}:create"
    )
    manager = DMan.__new__(DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    assert manager._create_frame_rings() == expected


def test_failed_frame_provider_disables_plugin_without_allocating_rings(
    monkeypatch, tmp_path
):
    from cynthia.daemons import dman as dman_module

    module = ModuleType("test_failed_frame_provider")
    module.create = Mock(side_effect=RuntimeError("cannot allocate"))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active["capture"] = Plugin(
        "capture", "", frame_provider=f"{module.__name__}:create"
    )
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.load_daemons = Mock()

    assert manager._create_frame_rings() == (None, None, None)
    assert "capture" in plugins.disabled
    manager.load_daemons.assert_called_once()


def test_competing_frame_providers_are_disabled(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module

    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "first": Plugin("first", "", frame_provider="first:create"),
        "second": Plugin("second", "", frame_provider="second:create"),
    }
    manager = dman_module.DMan.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=plugins)
    manager.load_daemons = Mock()

    assert manager._create_frame_rings() == (None, None, None)
    assert set(plugins.disabled) == {"first", "second"}
    manager.load_daemons.assert_called_once()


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
