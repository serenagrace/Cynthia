import asyncio
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cynthia.context import Context
from cynthia.context.env import EnvLoader
from cynthia.utils.db import DB_PATH, Database
from cynthia.utils.drive import Drive
from cynthia.utils.onmessage import OnMessage


def test_context_uses_isolated_config_permissions_and_env_files(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    perms_path = tmp_path / "perms.yaml"
    env_path = tmp_path / ".env"
    config_path.write_text("owner: '123'\nsilent: true\n")
    perms_path.write_text("{}\n")
    env_path.write_text("DISCORD_BOT_TOKEN=file-token\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.setattr(
        "cynthia.context.context.get_app_info",
        lambda: {
            "version": "1.6.0",
            "git_hash": "test",
            "git_timestamp": "test",
            "run_timestamp": "test",
        },
    )

    context = Context(
        SimpleNamespace(
            config=str(config_path),
            perms=str(perms_path),
            hunt="Uxie",
        )
    )

    assert context.config.owner == "123"
    assert context.config.silent is True
    assert context.config.debug is False
    assert context.args.hunt == "Uxie"
    assert context.env.DISCORD_BOT_TOKEN == "test-token"

    context.config.silent = False
    context.perms["global"] = {"owners": ["+u:123"]}
    context.update_config(context.config.dict(), context.perms.dict())

    assert "silent: false" in config_path.read_text()
    assert "global:" in perms_path.read_text()


def test_timed_out_checkpoint_cannot_overtake_final_save():
    context = Context.__new__(Context)
    context._save_lock = threading.Lock()
    entered, release, second_started = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    saves = []

    def save_config(value):
        if value == "old":
            entered.set()
            assert release.wait(5)
        else:
            second_started.set()
        saves.append(("config", value))

    context.configloader = SimpleNamespace(save=save_config)
    context.permsloader = SimpleNamespace(
        save=lambda value: saves.append(("perms", value))
    )
    first = threading.Thread(target=context.update_config, args=("old", "old"))
    second = threading.Thread(target=context.update_config, args=("new", "new"))
    first.start()
    assert entered.wait(5)
    second.start()
    try:
        assert not second_started.wait(0.1)
    finally:
        release.set()
        first.join(5)
        second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert saves == [
        ("config", "old"),
        ("perms", "old"),
        ("config", "new"),
        ("perms", "new"),
    ]


def test_drive_path_env_overrides_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    perms_path = tmp_path / "perms.yaml"
    config_path.write_text("owner: '123'\ndrive_path: /from/config\n")
    perms_path.write_text("{}\n")
    (tmp_path / ".env").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DRIVE_PATH", raising=False)
    monkeypatch.setattr(
        "cynthia.context.context.get_app_info",
        lambda: {
            "version": "1.6.0",
            "git_hash": "t",
            "git_timestamp": "t",
            "run_timestamp": "t",
        },
    )
    args = SimpleNamespace(config=str(config_path), perms=str(perms_path), hunt=None)

    assert Context(args).drive_path == "/from/config"

    monkeypatch.setenv("DRIVE_PATH", "/from/env")
    context = Context(args)
    assert context.drive_path == "/from/env"
    assert context.config.drive_path == "/from/config"


def test_env_loader_file_values_are_overridden_by_process_environment(
    tmp_path, monkeypatch
):
    env_path = tmp_path / ".env"
    env_path.write_text("CYNTHIA_TEST_SETTING=file\n")
    monkeypatch.setenv("CYNTHIA_TEST_SETTING", "process")

    assert EnvLoader(env_path)()["CYNTHIA_TEST_SETTING"] == "process"


def test_database_uses_drive_path_and_persists_onmessage(tmp_path):
    drive = Drive(tmp_path)
    database = Database(drive)
    guild = SimpleNamespace(id=20, name="Test Guild")
    channel = SimpleNamespace(id=30, name="test-channel")
    unit = OnMessage(channel=channel, guild=guild)

    database.insert_onmessage(unit)
    database.insert_onmessage(unit)

    assert database.database_connected
    assert database.get_onmessage() == [("log", 20, 30, "default", "default")]
    assert (tmp_path / DB_PATH).is_file()
    with sqlite3.connect(tmp_path / DB_PATH) as connection:
        rows = connection.execute("SELECT COUNT(*) FROM onmessage").fetchone()[0]
    assert rows == 1


def test_database_disables_storage_without_drive():
    database = Database(Drive(None))

    assert not database.database_connected
    assert database.get_onmessage() == []


def test_onmessage_filters_channel_and_dispatches_matching_message():
    guild = SimpleNamespace(id=20)
    channel = SimpleNamespace(id=30)
    other_channel = SimpleNamespace(id=31)
    logger = Mock()
    unit = OnMessage(logger=logger, channel=channel, guild=guild)
    message = SimpleNamespace(channel=channel, guild=guild)
    other_message = SimpleNamespace(channel=other_channel, guild=guild)

    assert asyncio.run(unit.call(SimpleNamespace(), other_message)) is False
    logger.log_message.assert_not_called()
    assert asyncio.run(unit.call(SimpleNamespace(), message)) is True
    logger.log_message.assert_called_once_with(message)


def test_legacy_controller_message_rule_is_inert_without_plugin(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.delitem(OnMessage.action_handlers, "nxbt", raising=False)
    dman = SimpleNamespace(
        running_daemons={"NXBTDaemon": SimpleNamespace(connected=True)},
        request=AsyncMock(),
    )
    asyncio.run(
        OnMessage(action_type="nxbt").registered_action(
            SimpleNamespace(dman=dman), SimpleNamespace(content="A")
        )
    )
    dman.request.assert_not_awaited()


def test_registered_message_action_resolves_provider_at_call_time(monkeypatch):
    from unittest.mock import AsyncMock

    handler = AsyncMock()
    unit = OnMessage(action_type="example")
    client = SimpleNamespace(logger=None)
    message = SimpleNamespace()
    asyncio.run(unit.call(client, message))
    monkeypatch.setitem(OnMessage.action_handlers, "example", handler)
    asyncio.run(unit.call(client, message))
    handler.assert_awaited_once_with(client, message)
    monkeypatch.delitem(OnMessage.action_handlers, "example")
    asyncio.run(unit.call(client, message))
    assert handler.await_count == 1
    assert unit.action_type == "example"


def test_plugin_config_migration_preserves_unknown_data_and_is_idempotent(
    tmp_path, monkeypatch
):
    import sys
    from types import ModuleType

    import yaml

    from cynthia.context.config import ConfigLoader

    module = ModuleType("test_plugin_migration")
    calls = []

    def migrate(sections):
        calls.append(True)
        return {"sample": {"new": sections["sample"]["old"]}}

    module.migrate = migrate
    monkeypatch.setitem(sys.modules, module.__name__, module)
    config = tmp_path / "config.yaml"
    config.write_text("sample:\n  old: value\n  unknown: kept\nother: retained\n")
    registry = {
        "sections": ["sample"],
        "migrations": {
            "sample": {
                "version": 1,
                "steps": ["test_plugin_migration:migrate"],
                "sections": ["sample"],
            }
        },
        "schemas": {"sample.new": "string"},
    }
    loader = ConfigLoader(config, registry)
    values = loader()
    assert values["sample"] == {"old": "value", "new": "value", "unknown": "kept"}
    assert values["other"] == "retained"
    loader.save(values)
    assert yaml.safe_load(config.read_text())["_plugin_config_versions"] == {
        "sample": 1
    }
    assert ConfigLoader(config, registry)() == values
    assert calls == [True]
