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


@pytest.mark.parametrize("forced", [False, True])
def test_named_macro_queue_preserves_or_persists_definition(
    monkeypatch, tmp_path, forced
):
    import json
    from unittest.mock import AsyncMock

    from cynthia.bot.applications.nxbt import queue_macro_context
    from cynthia.utils.nxbt_utils import Macro

    monkeypatch.setattr(Macro, "_macro_tree", {"custom": "A"})
    persisted = {"custom": "A"}

    async def request(peer, operation, **fields):
        if operation == "define_macro":
            persisted[fields["name"]] = fields["macro"]
            (tmp_path / "macros.json").write_text(json.dumps(persisted))

    interaction = SimpleNamespace(
        client=SimpleNamespace(
            dman=SimpleNamespace(
                request=AsyncMock(side_effect=request),
                running_daemons={"NXBTDaemon": SimpleNamespace(connected=True)},
            )
        ),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    text = ("$!custom" if forced else "$custom") + "\nB"
    asyncio.run(
        queue_macro_context.callback(interaction, SimpleNamespace(content=text))
    )
    assert Macro._macro_tree["custom"] == ("B" if forced else "A")
    assert persisted == Macro._macro_tree
    operations = [
        call.args[1] for call in interaction.client.dman.request.await_args_list
    ]
    assert operations == (["define_macro", "queue"] if forced else ["queue"])
    if forced:
        assert json.loads((tmp_path / "macros.json").read_text()) == {"custom": "B"}


def test_define_macro_ipc_failure_does_not_leave_local_phantom(monkeypatch):
    from unittest.mock import AsyncMock

    from cynthia.bot.applications.nxbt import define_macro
    from cynthia.utils.nxbt_utils import Macro

    monkeypatch.setattr(Macro, "_macro_tree", {"custom": "A"})
    interaction = SimpleNamespace(
        client=SimpleNamespace(
            dman=SimpleNamespace(
                request=AsyncMock(side_effect=RuntimeError("unavailable"))
            )
        ),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(
            define_macro.callback(interaction, SimpleNamespace(content="$custom\nB"))
        )
    assert Macro._macro_tree == {"custom": "A"}


def test_onmessage_named_definition_is_uploaded_before_queue(monkeypatch):
    from unittest.mock import AsyncMock

    from cynthia.utils.nxbt_utils import Macro

    monkeypatch.setattr(Macro, "_macro_tree", {})
    dman = SimpleNamespace(
        request=AsyncMock(),
        running_daemons={"NXBTDaemon": SimpleNamespace(connected=True)},
    )
    asyncio.run(
        OnMessage().nxbt_action(
            SimpleNamespace(dman=dman), SimpleNamespace(content="$custom\nB")
        )
    )
    assert Macro._macro_tree == {"custom": "B"}
    assert [call.args for call in dman.request.await_args_list] == [
        ("NXBTDaemon", "define_macro"),
        ("NXBTDaemon", "queue"),
    ]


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


def test_uvc_resets_usb_only_when_id_is_configured(monkeypatch):
    from unittest.mock import AsyncMock

    from cynthia.daemons import uvc

    run = Mock()
    monkeypatch.setattr(uvc.subprocess, "run", run)
    monkeypatch.setattr(uvc.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(
        uvc.cv2,
        "VideoCapture",
        Mock(
            return_value=Mock(
                get=Mock(return_value=0), read=Mock(return_value=(False, None))
            )
        ),
    )

    for usb_id, expected in (("0fd9:009b", 1), (None, 0)):
        run.reset_mock()
        asyncio.run(uvc.UVC(usb_id).setup())
        assert run.call_count == expected
        if expected:
            run.assert_called_once_with(
                ["usbreset", usb_id], capture_output=True, text=True
            )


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


def test_onmessage_controller_input_uses_ipc_only_when_connected(monkeypatch):
    from unittest.mock import AsyncMock

    from cynthia.utils.nxbt_utils import Macro

    monkeypatch.setattr(Macro, "_macro_tree", {})
    daemon = SimpleNamespace(connected=False)
    dman = SimpleNamespace(running_daemons={"NXBTDaemon": daemon}, request=AsyncMock())
    unit = OnMessage(action_type="nxbt")
    message = SimpleNamespace(content="A")
    asyncio.run(unit.nxbt_action(SimpleNamespace(dman=dman), message))
    dman.request.assert_not_awaited()
    daemon.connected = True
    asyncio.run(unit.nxbt_action(SimpleNamespace(dman=dman), message))
    dman.request.assert_awaited_once()
    assert dman.request.await_args.args == ("NXBTDaemon", "queue")
    assert isinstance(dman.request.await_args.kwargs["macro"], str)
