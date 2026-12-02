import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import cynthia.__main__ as entry
from cynthia.plugins import PluginError


@pytest.fixture
def startup(monkeypatch):
    manager = SimpleNamespace(
        prepare_core=Mock(return_value=False),
        prepare=Mock(),
        cleanup=Mock(),
        active={},
    )
    context = SimpleNamespace(
        drive_path=None,
        env=SimpleNamespace(DISCORD_BOT_TOKEN="test-token", OTP_SECRET=None),
        update_config=Mock(),
    )
    bot = Mock(kill_reason=None)
    monkeypatch.setattr("cynthia.plugins.PluginManager", Mock(return_value=manager))
    monkeypatch.setattr(entry, "Context", Mock(return_value=context))
    monkeypatch.setattr(entry, "Bot", Mock(return_value=bot))
    monkeypatch.setattr(entry, "log_to_file", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["cynthia"])
    return manager, context, bot


def test_staged_core_is_applied_and_reexecuted_before_plugins(startup, monkeypatch):
    manager, _, _ = startup
    manager.prepare_core.return_value = True

    class Reexecuted(BaseException):
        pass

    execute = Mock(side_effect=Reexecuted)
    monkeypatch.setattr(entry.os, "execv", execute)
    with pytest.raises(Reexecuted):
        entry.main()
    execute.assert_called_once_with(
        sys.executable, [sys.executable, "-I", "-m", "cynthia"]
    )
    manager.prepare.assert_not_called()
    entry.Context.assert_not_called()
    entry.Bot.assert_not_called()


def test_failed_core_upgrade_stops_startup(startup):
    manager, _, _ = startup
    manager.prepare_core.side_effect = PluginError("Installation failed")
    assert entry.main() == 1
    manager.prepare.assert_not_called()
    entry.Bot.assert_not_called()


@pytest.mark.parametrize("crash", [False, True])
def test_repository_cleanup_runs_only_after_bot_exits(startup, crash):
    manager, context, bot = startup
    events = []
    manager.cleanup.side_effect = lambda: events.append("cleanup")

    def run(*args, **kwargs):
        events.append("run")
        manager.cleanup.assert_not_called()
        if crash:
            raise RuntimeError("Stopped")

    bot.run.side_effect = run
    with pytest.raises(RuntimeError if crash else SystemExit):
        entry.main()
    assert events == ["run", "cleanup"]
    manager.cleanup.assert_called_once()
    if not crash:
        context.update_config.assert_called_once()
