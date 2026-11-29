import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from cynthia.bot.applications import config as config_app
from cynthia.context.config import ConfigLoader
from cynthia.context.defaults import Defaults
from cynthia.utils.config import Config, normalize_config
from cynthia.utils.namespace import Namespace


def test_migration_merges_nested_over_legacy_preserves_unknown_and_owner(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "owner: 123\nllm_model: old\nllm_max_tokens: 7\ntts_voice: old-voice\ntts_speed: 9\n"
        "llm:\n  model: new\n  voice:\n    speed: 1.5\n"
        "twitch_restart_hours: 12\ncapture_freeze_seconds: 3\n"
        "custom:\n  arbitrary: [1, 2]\n"
    )
    loader = ConfigLoader(path)
    config = Config(loader())
    assert config.owner == "123"
    assert config.llm_model == "new"
    assert config["llm.max_tokens"] == 7
    assert config["llm.voice.name"] == "old-voice"
    assert config["llm.voice.speed"] == 1.5
    assert config["llm.voice.loudness"] == -20
    assert config["obs.restart_hours"] == 12
    assert config["uvc.freeze_seconds"] == 3
    assert config["custom.arbitrary"] == [1, 2]
    loader.save(config)
    persisted = yaml.safe_load(path.read_text())
    assert "llm_model" not in persisted
    assert "owner" not in persisted
    assert persisted["bot"]["owner"] == "123"
    assert normalize_config(persisted) == persisted
    assert ConfigLoader(path)() == persisted


def test_daemon_aliases_migrate_partial_updates_without_adding_defaults():
    config = Config(
        {
            "obs_auto_sync": False,
            "obs_feed_delay_ms": 50,
            "twitch_forward_chat": False,
            "twitch_no_signal_stop_minutes": 0,
            "encounter_reset": False,
            "failsafe_macros": ["recovery"],
            "llm_voice": True,
            "tts_voice": "selected",
            "tts_speaker": 2,
            "tts_speed": 1.1,
            "tts_loudness": -18,
            "tts_stream_volume": 0.5,
        }
    )
    assert config.dict() == {
        "obs": {"auto_sync": False, "no_signal_stop_minutes": 0},
        "obsfeed": {"delay_ms": 50},
        "twitch": {"forward_chat": False},
        "nxbt": {"encounter_reset": False, "failsafe_macros": ["recovery"]},
        "llm": {
            "voice": {
                "enabled": True,
                "name": "selected",
                "speaker": 2,
                "speed": 1.1,
                "loudness": -18,
                "stream_volume": 0.5,
            }
        },
    }
    config.update({"llm_voice": False})
    assert config["llm.voice.name"] == "selected"
    assert config["llm.voice.enabled"] is False


def test_unknown_daemon_fields_migrate_without_losing_extension_values(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "tts_volume: 0.4\ntts_extension: {mode: custom}\n"
        "obs_feed_extension: [1, 2]\ncv_extension: {flag: true}\n"
        "plugin_setting: {enabled: false}\n"
        "llm:\n  voice:\n    volume: 0.8\n"
    )
    loader = ConfigLoader(path)
    config = Config(loader())
    assert config.get("tts_volume") == 0.8
    assert config["llm.voice.extension"] == {"mode": "custom"}
    assert config["obsfeed.extension"] == [1, 2]
    assert config["cv.extension"] == {"flag": True}
    assert config["plugin_setting"] == {"enabled": False}
    config.set("tts_volume", 0.6)
    loader.save(config)
    saved = yaml.safe_load(path.read_text())
    assert saved["llm"]["voice"]["volume"] == 0.6
    assert "tts_volume" not in saved
    assert "tts_extension" not in saved
    assert saved["plugin_setting"] == {"enabled": False}
    assert ConfigLoader(path)() == saved


def test_alias_mutations_notify_without_duplicate_keys_or_shared_snapshots():
    config = Config({"llm_model": "old", "webrtc": False, "items_list": []})
    assert isinstance(config, Namespace)
    callback = Mock()
    config.set_change_callback(callback)
    config.llm_model = "new"
    config["tts_speed"] = 1.2
    config.update({"llm": {"temperature": 0.2}, "llm_max_tokens": 30})
    config.append("items_list", {"enabled": False})
    assert config["llm.model"] == "new"
    assert config.get("webrtc") is False
    assert config["llm.voice.speed"] == 1.2
    assert config["llm.max_tokens"] == 30
    assert config.dict()["llm"]["temperature"] == 0.2
    assert "llm_model" not in config.keys()
    callback.assert_any_call("llm.model", "new")
    callback.assert_any_call("llm.voice.speed", 1.2)
    snapshot = config.dict()
    snapshot["llm"]["model"] = "not-persisted"
    assert config.llm_model == "new"
    assert Defaults.config.get("llm_model") == "llama3.2:3b"


@pytest.mark.parametrize("key", ["twitch.categories", "twitch_categories"])
def test_set_replaces_selected_mapping_while_update_merges_patches(key):
    config = Config(
        {
            "twitch_categories": {"Old game": "Old category"},
            "llm": {"model": "old", "voice": {"name": "old-voice"}},
        }
    )
    config.set(key, {})
    assert config.twitch_categories == {}
    config.update({"llm": {"model": "patched"}})
    assert config["llm.voice.name"] == "old-voice"
    config.set("llm", {"model": "replacement"})
    assert config["llm"] == {"model": "replacement"}


def test_replace_preserves_config_identity_removes_keys_and_prefers_nested():
    config = Config(
        {
            "llm_model": "old",
            "tts_voice": "old-voice",
            "tts_volume": 0.5,
            "custom": {"obsolete": True},
        }
    )
    model = SimpleNamespace(config=config)
    callback = Mock()
    config.set_change_callback(callback)
    config.replace(
        {
            "llm_model": "flat-model",
            "tts_voice": "flat-voice",
            "llm": {"model": "nested-model", "voice": {"name": "nested-voice"}},
        }
    )
    assert model.config is config
    assert model.config.llm_model == "nested-model"
    assert model.config.tts_voice == "nested-voice"
    assert "llm.voice.volume" not in config
    assert "custom" not in config
    callback.assert_any_call("custom", None)
    callback.assert_any_call(
        "llm", {"model": "nested-model", "voice": {"name": "nested-voice"}}
    )
    assert callback.call_count == 2
    config.replace(config.dict())
    assert callback.call_count == 2


@pytest.mark.parametrize(
    "section,value", [("obs", False), ("llm", None), ("twitch", [])]
)
def test_config_and_loader_reject_nonmapping_sections(tmp_path, section, value):
    with pytest.raises(ValueError, match="must be a mapping"):
        Config({section: value})
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({section: value}))
    with pytest.raises(ValueError, match="must be a mapping"):
        ConfigLoader(path)()


@pytest.mark.parametrize("operation", ["set", "update", "replace"])
def test_invalid_section_mutations_leave_previous_snapshot_and_callbacks(operation):
    config = Config({"obs": {"auto_sync": True}})
    callback = Mock()
    config.set_change_callback(callback)
    with pytest.raises(ValueError, match="must be a mapping"):
        if operation == "set":
            config.set("obs", False)
        else:
            getattr(config, operation)({"obs": False})
    assert config.dict() == {"obs": {"auto_sync": True}}
    callback.assert_not_called()


@pytest.mark.parametrize(
    "contents", ["[]", "true", "!!python/object:builtins.object {}"]
)
def test_loader_rejects_nonmapping_or_unsafe_yaml(tmp_path, contents):
    path = tmp_path / "config.yaml"
    path.write_text(contents)
    with pytest.raises((ValueError, yaml.YAMLError)):
        ConfigLoader(path)()


def test_commands_parse_types_append_the_argument_and_redact():
    config = Config(
        {"silent": False, "llm_bot_names": [], "custom": {"password": "private"}}
    )
    interaction = SimpleNamespace(
        client=SimpleNamespace(config=config),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    async def run():
        await config_app.cset.callback(interaction, "bot.silent", "true")
        assert config.silent is True
        await config_app.cappend.callback(interaction, "llm.bot_names", "cynthia")
        assert config.llm_bot_names == ["cynthia"]
        await config_app.cset.callback(interaction, "llm.max_tokens", "80", True)
        assert config.llm_max_tokens == 80
        await config_app.cget.callback(interaction, "llm")
        assert "max_tokens: 80" in interaction.response.send_message.await_args.args[0]
        await config_app.cset.callback(
            interaction, "bot.silent", "!!python/object:builtins.object {}"
        )
        assert config.silent is True
        await config_app.cset.callback(interaction, "obs", "false", True)
        assert "obs" not in config
        assert (
            "Invalid YAML configuration value."
            in interaction.response.send_message.await_args.args[0]
        )
        await config_app.cget.callback(interaction, "custom")
        response = interaction.response.send_message.await_args
        assert "private" not in response.args[0]
        assert "redacted" in response.args[0]
        assert response.kwargs["ephemeral"] is True

    asyncio.run(run())


@pytest.mark.parametrize(
    "failures",
    [
        {},
        {"LLMDaemon": "private rejection detail"},
        {"OBSFeedDaemon": "restart required for changed boot-only settings"},
        None,
    ],
)
def test_command_reports_runtime_acknowledgement_or_unavailability(failures):
    config = Config({"llm_model": "old"})
    interaction = SimpleNamespace(
        client=SimpleNamespace(
            config=config, config_update_result=AsyncMock(return_value=failures)
        ),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    asyncio.run(config_app.cset.callback(interaction, "llm.model", "new"))
    assert config.llm_model == "new"
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    text = interaction.followup.send.await_args.args[0]
    assert "saved at shutdown" in text
    assert "private rejection detail" not in text
    if failures is None:
        assert "unavailable" in text
    elif "OBSFeedDaemon" in failures:
        assert "Restart needed for: OBSFeedDaemon" in text
        assert "unavailable/rejected" not in text
    elif failures:
        assert "unavailable/rejected for: LLMDaemon" in text
    else:
        assert "acknowledged" in text
