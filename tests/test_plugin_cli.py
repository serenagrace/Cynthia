import argparse
import asyncio
import sys
from types import ModuleType, SimpleNamespace

import pytest

from cynthia.__main__ import configure_plugin_parser
from cynthia.bot.bot import Bot
from cynthia.plugins import Plugin, PluginManager, collect_plugin_state


def test_only_active_plugins_register_command_line_options(monkeypatch, tmp_path):
    module = ModuleType("sample_plugin_cli")
    module.configure = lambda parser: parser.add_argument("--widget")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugin = Plugin("sample", "", cli=("sample_plugin_cli:configure",))
    plugins.active[plugin.name] = plugin
    parser = argparse.ArgumentParser()
    configure_plugin_parser(parser, plugins)
    assert parser.parse_args(["--widget", "value"]).widget == "value"
    plugins.active.clear()
    parser = argparse.ArgumentParser()
    configure_plugin_parser(parser, plugins)
    assert parser.parse_known_args(["--widget", "value"])[1] == ["--widget", "value"]


def test_failed_option_registration_blocks_owner_but_not_other_plugins(
    monkeypatch, tmp_path
):
    module = ModuleType("sample_plugin_cli")

    def fail(parser):
        raise ValueError("invalid option")

    module.fail = fail
    module.configure = lambda parser: parser.add_argument("--widget")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "failed": Plugin("failed", "", cli=("sample_plugin_cli:fail",)),
        "sample": Plugin("sample", "", cli=("sample_plugin_cli:configure",)),
    }
    parser = argparse.ArgumentParser()
    configure_plugin_parser(parser, plugins)
    assert "failed" not in plugins.active
    assert "failed" in plugins.errors
    assert parser.parse_args(["--widget", "value"]).widget == "value"


def test_state_callbacks_preserve_host_and_other_plugin_state(monkeypatch, tmp_path):
    module = ModuleType("sample_plugin_state")
    module.conflict = lambda client: {"status": "overwrite"}
    module.snapshot = lambda client: {"widget": "ready"}
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "failed": Plugin("failed", "", state=("sample_plugin_state:conflict",)),
        "sample": Plugin("sample", "", state=("sample_plugin_state:snapshot",)),
    }
    client = SimpleNamespace(plugins=plugins)
    original = {"status": "online"}
    assert collect_plugin_state(client, original) == {
        "status": "online",
        "widget": "ready",
    }
    assert original == {"status": "online"}
    plugins.active.clear()
    assert collect_plugin_state(client, original) == original


def test_bot_publishes_only_host_state_without_plugins(monkeypatch):
    from cynthia.utils.status import StatusAuthority

    authority = StatusAuthority()
    authority.set_manual("online")
    client = SimpleNamespace(
        started_at_ms=123,
        status_authority=authority,
        args={"hunt": "unused"},
        plugins=None,
        dman=SimpleNamespace(uns=SimpleNamespace()),
    )

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr("cynthia.bot.bot.asyncio.sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Bot.publish_bot_state(client))
    assert client.dman.uns.bot_state == {
        "started_at_ms": 123,
        "status": "online",
    }
