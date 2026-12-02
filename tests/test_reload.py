import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.ext import commands

from cynthia.bot.applications.tree import CommandTree
from cynthia.bot.bot import Bot
from cynthia.daemons import dman as dman_module
from cynthia.daemons.dman import DMan
from cynthia.plugins import Plugin, PluginManager
from cynthia.utils.namespace import Namespace
from cynthia.utils.onmessage import OnMessage
from cynthia.utils.plugin_events import NoticeHandlers


def test_command_tree_loads_all_application_modules():
    async def run():
        client = discord.Client(intents=discord.Intents.none())
        tree = CommandTree(client)

        count, errors = await tree.load_commands()

        assert errors == []
        assert count > 0
        assert set(tree.loaded_modules) == set(tree.modules)
        assert len(tree.loaded_commands) == count
        await client.close()

    asyncio.run(run())


def test_disabled_plugin_removes_all_commands_and_owned_handlers(monkeypatch, tmp_path):
    async def run():
        client = discord.Client(intents=discord.Intents.none())
        client.daemon_notice_handlers = NoticeHandlers()
        client.plugins = PluginManager(tmp_path / "plugins.toml")
        plugin = Plugin("sample", "", applications=("sample.one", "sample.two"))
        client.plugins.active["sample"] = plugin
        tree = CommandTree(client)
        original = tree._load_module

        async def load(module, *, qualified=False):
            if not qualified:
                return await original(module)
            name = module.replace(".", "_")

            async def callback(interaction):
                pass

            command = discord.app_commands.Command(
                name=name, description="test", callback=callback
            )
            tree.add_command(command)
            tree._CommandTree__loaded_commands.append(f"{module}.{name}")
            tree._CommandTree__module_commands[module] = [name]
            tree._CommandTree__loaded_modules.append(module)
            OnMessage.action_handlers[name] = callback
            client.daemon_notice_handlers.register(name, callback)
            return None

        monkeypatch.setattr(tree, "_load_module", load)
        try:
            await tree.load_commands()
            client.plugins.block("sample", "failed")
            tree.remove_plugin("sample")
            for name in ("sample_one", "sample_two"):
                assert tree.get_command(name) is None
                assert name not in OnMessage.action_handlers
                assert name not in client.daemon_notice_handlers
        finally:
            await client.close()

    asyncio.run(run())


def test_failing_plugin_application_rolls_back_handlers(monkeypatch, tmp_path):
    async def run():
        client = discord.Client(intents=discord.Intents.none())
        client.daemon_notice_handlers = NoticeHandlers()
        client.plugins = PluginManager(tmp_path / "plugins.toml")
        client.plugins.active["sample"] = Plugin(
            "sample", "", applications=("sample.broken",)
        )
        tree = CommandTree(client)
        original = tree._load_module

        async def load(module, *, qualified=False):
            if not qualified:
                return await original(module)
            OnMessage.action_handlers["sample_broken"] = object()
            client.daemon_notice_handlers.register("sample_broken", object())
            raise RuntimeError("load failed")

        monkeypatch.setattr(tree, "_load_module", load)
        try:
            _, errors = await tree.load_commands()
            assert errors and "sample" in client.plugins.disabled
            assert "sample_broken" not in OnMessage.action_handlers
            assert "sample_broken" not in client.daemon_notice_handlers
        finally:
            await client.close()

    asyncio.run(run())


def test_test_mode_requires_a_guild_scope():
    with pytest.raises(ValueError, match="requires an explicit test guild ID"):
        Bot(SimpleNamespace(), test_mode=True)


def test_test_mode_syncs_only_the_designated_guild():
    tree = SimpleNamespace(
        copy_global_to=Mock(),
        sync=AsyncMock(return_value=[]),
    )
    bot = SimpleNamespace(
        test_mode=True,
        command_guild_id=123,
        tree=tree,
    )

    asyncio.run(Bot._sync_command_tree(bot))

    tree.copy_global_to.assert_called_once()
    tree.copy_global_to.assert_called_once_with(guild=discord.Object(id=123))
    tree.sync.assert_awaited_once_with(guild=discord.Object(id=123))


def test_setup_validates_services_before_commands_and_starts_monitor():
    async def run():
        bot = object.__new__(Bot)
        calls = []
        bot.test_mode = False
        bot.get_all_guilds = AsyncMock(return_value=[])
        bot.permsloader = Mock(return_value={})
        bot.load_cogs = AsyncMock(side_effect=lambda: calls.append("cogs"))
        bot.reload_tree = AsyncMock(side_effect=lambda: calls.append("tree"))
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())
        monitor = asyncio.Event()

        async def monitor_daemons():
            calls.append("monitor")
            monitor.set()

        bot.dman = SimpleNamespace(
            monitor_daemons=monitor_daemons,
            start_services=AsyncMock(side_effect=lambda: calls.append("services")),
        )
        bot.deliver_daemon_events = AsyncMock()
        bot.publish_bot_state = AsyncMock()

        await Bot.setup_hook(bot)
        await asyncio.wait_for(monitor.wait(), 1)

        assert calls == ["services", "cogs", "tree", "monitor"]
        await bot.dman.notify("frozen", alert=True)
        bot.messenger.msg_owner.assert_awaited_once_with("frozen", alert=True)

    asyncio.run(run())


def test_shutdown_unloads_shared_state_readers_before_destroying_the_manager():
    async def run():
        events = []
        state = SimpleNamespace(alive=True)

        class Reader(commands.Cog):
            async def cog_unload(self):
                assert state.alive
                events.append("unload")

        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot._dman_monitor_task = None
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())

        async def cleanup(_):
            state.alive = False
            events.append("manager")

        bot.onexit = {"dman": cleanup}
        await bot.add_cog(Reader())
        await bot.close()
        assert events == ["unload", "manager"]
        assert bot.is_closed()

    asyncio.run(run())


def test_shutdown_keeps_cleanup_running_after_notice_and_task_failures(monkeypatch):
    async def run():
        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot._dman_monitor_task = None
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock(side_effect=RuntimeError()))
        events = []

        async def failed(_):
            raise RuntimeError("failed")

        async def dman(_):
            await asyncio.sleep(0.06)
            events.append("dman")

        bot.onexit = {"other": failed, "dman": dman}
        monkeypatch.setattr("cynthia.bot.bot.EXIT_TASK_SECONDS", 0.02)
        monkeypatch.setattr("cynthia.bot.bot.EXIT_CLEANUP_SECONDS", 0.5)
        await bot.close()
        assert events == ["dman"]
        assert bot.is_closed()

    asyncio.run(run())


def test_daemon_reload_replaces_class_and_restarts_one_daemon(monkeypatch):
    class OldDaemon:
        RELOADABLE = True

    class NewDaemon:
        pass

    module = ModuleType("test_reload_daemon_module")
    module.CYStream = NewDaemon
    monkeypatch.setitem(sys.modules, OldDaemon.__module__, sys.modules[__name__])
    monkeypatch.setattr(dman_module.importlib, "reload", Mock(return_value=module))

    manager = object.__new__(DMan)
    manager._DMan__loaded_daemons = Namespace({"CYStream": OldDaemon})
    manager._DMan__running_daemons = Namespace(
        {"CYStream": Mock(snapshot_state=Mock(return_value={}))}
    )
    manager.pending_state = {}
    manager.stop_daemons = AsyncMock()

    async def stop_one(*, daemons):
        manager._DMan__running_daemons.__delitem__(daemons[0])

    manager.stop_daemons.side_effect = stop_one
    manager.run_daemons = Mock()

    asyncio.run(DMan.reload_daemon(manager, "CYStream"))

    assert manager.loaded_daemons["CYStream"] is NewDaemon
    manager.stop_daemons.assert_awaited_once_with(daemons=["CYStream"])
    manager.run_daemons.assert_called_once_with(daemons=["CYStream"])


def test_daemon_reload_rejects_unsupported_name_without_side_effects():
    manager = object.__new__(DMan)
    manager._DMan__loaded_daemons = Namespace()
    manager._DMan__running_daemons = Namespace()
    manager.stop_daemons = AsyncMock()
    manager.run_daemons = Mock()

    with pytest.raises(ValueError, match="not reloadable"):
        asyncio.run(DMan.reload_daemon(manager, "NXBTDaemon"))

    manager.stop_daemons.assert_not_awaited()
    manager.run_daemons.assert_not_called()


def test_daemon_reload_import_failure_keeps_current_daemon_running(monkeypatch):
    class CurrentDaemon:
        RELOADABLE = True

    monkeypatch.setitem(sys.modules, CurrentDaemon.__module__, sys.modules[__name__])
    monkeypatch.setattr(
        dman_module.importlib,
        "reload",
        Mock(side_effect=SyntaxError("invalid daemon source")),
    )
    manager = object.__new__(DMan)
    manager._DMan__loaded_daemons = Namespace({"CYStream": CurrentDaemon})
    manager._DMan__running_daemons = Namespace(
        {"CYStream": Mock(snapshot_state=Mock(return_value={}))}
    )
    manager.stop_daemons = AsyncMock()
    manager.run_daemons = Mock()

    with pytest.raises(SyntaxError, match="invalid daemon source"):
        asyncio.run(DMan.reload_daemon(manager, "CYStream"))

    assert "CYStream" in manager.running_daemons
    manager.stop_daemons.assert_not_awaited()
    manager.run_daemons.assert_not_called()


def test_cog_reload_rejects_unknown_extension_without_loading():
    bot = SimpleNamespace(
        discovered_cogs=[],
        _discover_cogs=Mock(return_value=[]),
        load_extension=AsyncMock(),
        reload_extension=AsyncMock(),
        extensions={},
    )

    result = asyncio.run(Bot.reload_cog(bot, "cynthia.bot.cogs.missing"))

    assert result == "Unknown cog: cynthia.bot.cogs.missing"
    bot.load_extension.assert_not_awaited()
    bot.reload_extension.assert_not_awaited()
