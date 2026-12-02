import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from cynthia.bot.applications import config as config_app
from cynthia.context.config import ConfigLoader as CoreConfigLoader
from cynthia.context.context import Context
from cynthia.context.defaults import Defaults
from cynthia.plugins import Plugin, PluginManager, read_manifest
from cynthia.utils.config import Config as CoreConfig
from cynthia.utils.config import normalize_config as core_normalize_config
from cynthia.utils.namespace import Namespace

REGISTRY = {
    "defaults": {
        "widget": {"model": "default-model", "voice": {"loudness": -20}},
        "relay": {},
        "display": {},
        "stream": {},
        "controller": {},
        "capture": {},
        "transport": {},
    },
    "sections": [
        "widget",
        "relay",
        "display",
        "stream",
        "controller",
        "capture",
        "transport",
    ],
    "aliases": {
        "voice_voice": "widget.voice.name",
        "widget_voice": "widget.voice.enabled",
        "voice_stream_volume": "widget.voice.stream_volume",
        "stream_restart_hours": "display.restart_hours",
        "stream_no_signal_stop_minutes": "display.no_signal_stop_minutes",
        "capture_freeze_seconds": "capture.freeze_seconds",
        "encounter_reset": "controller.encounter_reset",
        "failsafe_macros": "controller.failsafe_macros",
        "transport": "transport.enabled",
    },
    "prefixes": {
        "widget_": "widget.",
        "voice_": "widget.voice.",
        "relay_legacy_": "relay.",
        "display_": "display.",
        "stream_": "stream.",
        "capture_": "capture.",
        "controller_": "controller.",
        "transport_": "transport.",
    },
}


def Config(values=None):
    return CoreConfig(values, registry=REGISTRY)


def ConfigLoader(path):
    return CoreConfigLoader(path, registry=REGISTRY)


def normalize_config(values):
    return core_normalize_config(values, REGISTRY)


def test_no_plugins_preserves_unknown_settings_without_normalizing_them(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("widget_value: 1\nwidget:\n  value: 2\n")
    loader = CoreConfigLoader(path)
    config = CoreConfig(loader())
    assert set(Defaults.config.dict()) == {"main", "bot"}
    assert config["widget_value"] == 1
    assert config["widget.value"] == 2
    loader.save(config)
    assert yaml.safe_load(path.read_text())["widget_value"] == 1


def test_static_plugin_settings_load_before_normalization_and_survive_removal(
    tmp_path, monkeypatch
):
    metadata = tmp_path / "pyproject.toml"
    defaults = json.dumps({"widget": {"value": "default", "other": 4}})
    metadata.write_text(
        '[project]\nname = "sample"\nversion = "1.0"\n'
        'requires-python = ">=3.11"\n'
        '[tool.cynthia.plugin]\napi = 1\nname = "sample"\n'
        f"config_defaults = {json.dumps(defaults)}\n"
        'config_aliases = { old_value = "widget.value" }\n'
        'config_prefixes = { widget_ = "widget." }\n'
        'permissions = ["widget"]\nenvironment = ["WIDGET_SECRET"]\n'
    )
    plugin = read_manifest(tmp_path, Plugin("sample", ""))
    manager = PluginManager(tmp_path / "plugins.toml")
    manager.active["sample"] = plugin
    registry = manager.settings_registry()
    manager2 = PluginManager(tmp_path / "plugins.toml")
    manager2._restore(manager._snapshot())
    assert manager2.settings_registry() == registry
    path = tmp_path / "config.yaml"
    path.write_text("old_value: old\nwidget:\n  value: explicit\n")
    (tmp_path / "perms.yaml").write_text("{}")
    (tmp_path / ".env").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("cynthia.context.context.get_app_info", lambda: {})
    context = Context(
        SimpleNamespace(config=str(path), perms=str(tmp_path / "perms.yaml")),
        plugins=manager,
    )
    assert context.config["widget.value"] == "explicit"
    assert context.config.widget_other == 4
    assert context.env.get("WIDGET_SECRET") is None
    assert "widget" in context.permsloader.default(registry["permissions"])
    callback = Mock()
    context.config.set_change_callback(callback)
    context.config.set("old_value", "changed")
    callback.assert_called_once_with("widget.value", "changed")
    child_config = CoreConfig(context.config.dict(), registry=context.config.registry)
    assert child_config.old_value == "changed"
    context.configloader.save(context.config)
    without_plugin = CoreConfigLoader(path)()
    assert without_plugin["widget"] == {"value": "changed", "other": 4}
    assert "widget" not in manager2.disabled
    manager2.active.clear()
    assert manager2.settings_registry()["defaults"] == {}


def test_plugin_installer_does_not_inherit_secret_environment(monkeypatch, tmp_path):
    import cynthia.plugins as plugin_module

    monkeypatch.setenv("EXAMPLE_SECRET", "private")
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="ok"))
    monkeypatch.setattr(plugin_module.subprocess, "run", run)
    manager = PluginManager(tmp_path / "plugins.toml")
    assert manager._run("pip", "install", "example") == "ok"
    assert "EXAMPLE_SECRET" not in run.call_args.kwargs["env"]


def test_plugin_permissions_are_suggested_and_editable(tmp_path):
    from cynthia.bot.applications import auth as auth_app
    from cynthia.context.perms import PermsLoader

    path = tmp_path / "perms.yaml"
    path.write_text("{}")
    loader = PermsLoader(path, permissions=["widget"])
    bot = SimpleNamespace(owner="10", guilds=[])
    permissions = loader(bot)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=10),
        guild_id=None,
        client=SimpleNamespace(
            owner="10", permsloader=loader, perms=Namespace(permissions)
        ),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    async def run():
        choices = await auth_app.permission_autocomplete(interaction, "wid")
        assert [choice.value for choice in choices] == ["widget"]
        await auth_app.edit_perm(
            interaction,
            "widget",
            SimpleNamespace(id=42),
            SimpleNamespace(value="global"),
            grant=True,
        )
        assert "+u:42" in permissions["global"]["widget"]
        await auth_app.edit_perm(
            interaction,
            "missing",
            SimpleNamespace(id=42),
            SimpleNamespace(value="global"),
            grant=True,
        )
        assert (
            "Unknown permission" in interaction.response.send_message.await_args.args[0]
        )

    asyncio.run(run())


def test_migration_merges_nested_over_legacy_preserves_unknown_and_owner(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "owner: 123\nwidget_model: old\nwidget_max_tokens: 7\nvoice_voice: old-voice\nvoice_speed: 9\n"
        "widget:\n  model: new\n  voice:\n    speed: 1.5\n"
        "stream_restart_hours: 12\ncapture_freeze_seconds: 3\n"
        "custom:\n  arbitrary: [1, 2]\n"
    )
    loader = ConfigLoader(path)
    config = Config(loader())
    assert config.owner == "123"
    assert config.widget_model == "new"
    assert config["widget.max_tokens"] == 7
    assert config["widget.voice.name"] == "old-voice"
    assert config["widget.voice.speed"] == 1.5
    assert config["widget.voice.loudness"] == -20
    assert config["display.restart_hours"] == 12
    assert config["capture.freeze_seconds"] == 3
    assert config["custom.arbitrary"] == [1, 2]
    loader.save(config)
    persisted = yaml.safe_load(path.read_text())
    assert "widget_model" not in persisted
    assert "owner" not in persisted
    assert persisted["bot"]["owner"] == "123"
    assert normalize_config(persisted) == persisted
    assert ConfigLoader(path)() == persisted


def test_daemon_aliases_migrate_partial_updates_without_adding_defaults():
    config = Config(
        {
            "display_auto_sync": False,
            "relay_legacy_delay_ms": 50,
            "stream_forward_chat": False,
            "stream_no_signal_stop_minutes": 0,
            "encounter_reset": False,
            "failsafe_macros": ["recovery"],
            "widget_voice": True,
            "voice_voice": "selected",
            "voice_speaker": 2,
            "voice_speed": 1.1,
            "voice_loudness": -18,
            "voice_stream_volume": 0.5,
        }
    )
    assert config.dict() == {
        "display": {"auto_sync": False, "no_signal_stop_minutes": 0},
        "relay": {"delay_ms": 50},
        "stream": {"forward_chat": False},
        "controller": {"encounter_reset": False, "failsafe_macros": ["recovery"]},
        "widget": {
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
    config.update({"widget_voice": False})
    assert config["widget.voice.name"] == "selected"
    assert config["widget.voice.enabled"] is False


def test_unknown_daemon_fields_migrate_without_losing_extension_values(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "voice_volume: 0.4\nvoice_extension: {mode: custom}\n"
        "relay_legacy_extension: [1, 2]\ncapture_extension: {flag: true}\n"
        "plugin_setting: {enabled: false}\n"
        "widget:\n  voice:\n    volume: 0.8\n"
    )
    loader = ConfigLoader(path)
    config = Config(loader())
    assert config.get("voice_volume") == 0.8
    assert config["widget.voice.extension"] == {"mode": "custom"}
    assert config["relay.extension"] == [1, 2]
    assert config["capture.extension"] == {"flag": True}
    assert config["plugin_setting"] == {"enabled": False}
    config.set("voice_volume", 0.6)
    loader.save(config)
    saved = yaml.safe_load(path.read_text())
    assert saved["widget"]["voice"]["volume"] == 0.6
    assert "voice_volume" not in saved
    assert "voice_extension" not in saved
    assert saved["plugin_setting"] == {"enabled": False}
    assert ConfigLoader(path)() == saved


def test_alias_mutations_notify_without_duplicate_keys_or_shared_snapshots():
    config = Config({"widget_model": "old", "transport": False, "items_list": []})
    assert isinstance(config, Namespace)
    callback = Mock()
    config.set_change_callback(callback)
    config.widget_model = "new"
    config["voice_speed"] = 1.2
    config.update({"widget": {"temperature": 0.2}, "widget_max_tokens": 30})
    config.append("items_list", {"enabled": False})
    assert config["widget.model"] == "new"
    assert config.get("transport") is False
    assert config["widget.voice.speed"] == 1.2
    assert config["widget.max_tokens"] == 30
    assert config.dict()["widget"]["temperature"] == 0.2
    assert "widget_model" not in config.keys()
    callback.assert_any_call("widget.model", "new")
    callback.assert_any_call("widget.voice.speed", 1.2)
    snapshot = config.dict()
    snapshot["widget"]["model"] = "not-persisted"
    assert config.widget_model == "new"
    assert Defaults.config.get("widget_model") is None


@pytest.mark.parametrize("key", ["stream.categories", "stream_categories"])
def test_set_replaces_selected_mapping_while_update_merges_patches(key):
    config = Config(
        {
            "stream_categories": {"Old game": "Old category"},
            "widget": {"model": "old", "voice": {"name": "old-voice"}},
        }
    )
    config.set(key, {})
    assert config.stream_categories == {}
    config.update({"widget": {"model": "patched"}})
    assert config["widget.voice.name"] == "old-voice"
    config.set("widget", {"model": "replacement"})
    assert config["widget"] == {"model": "replacement"}


def test_replace_preserves_config_identity_removes_keys_and_prefers_nested():
    config = Config(
        {
            "widget_model": "old",
            "voice_voice": "old-voice",
            "voice_volume": 0.5,
            "custom": {"displayolete": True},
        }
    )
    model = SimpleNamespace(config=config)
    callback = Mock()
    config.set_change_callback(callback)
    config.replace(
        {
            "widget_model": "flat-model",
            "voice_voice": "flat-voice",
            "widget": {"model": "nested-model", "voice": {"name": "nested-voice"}},
        }
    )
    assert model.config is config
    assert model.config.widget_model == "nested-model"
    assert model.config.voice_voice == "nested-voice"
    assert "widget.voice.volume" not in config
    assert "custom" not in config
    callback.assert_any_call("custom", None)
    callback.assert_any_call(
        "widget", {"model": "nested-model", "voice": {"name": "nested-voice"}}
    )
    assert callback.call_count == 2
    config.replace(config.dict())
    assert callback.call_count == 2


@pytest.mark.parametrize(
    "section,value", [("display", False), ("widget", None), ("stream", [])]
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
    config = Config({"display": {"auto_sync": True}})
    callback = Mock()
    config.set_change_callback(callback)
    with pytest.raises(ValueError, match="must be a mapping"):
        if operation == "set":
            config.set("display", False)
        else:
            getattr(config, operation)({"display": False})
    assert config.dict() == {"display": {"auto_sync": True}}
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
        {"silent": False, "widget_bot_names": [], "custom": {"password": "private"}}
    )
    interaction = SimpleNamespace(
        client=SimpleNamespace(config=config),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    async def run():
        await config_app.cset.callback(interaction, "bot.silent", "true")
        assert config.silent is True
        await config_app.cappend.callback(interaction, "widget.bot_names", "cynthia")
        assert config.widget_bot_names == ["cynthia"]
        await config_app.cset.callback(interaction, "widget.max_tokens", "80", True)
        assert config.widget_max_tokens == 80
        await config_app.cget.callback(interaction, "widget")
        assert "max_tokens: 80" in interaction.response.send_message.await_args.args[0]
        await config_app.cset.callback(
            interaction, "bot.silent", "!!python/object:builtins.object {}"
        )
        assert config.silent is True
        await config_app.cset.callback(interaction, "display", "false", True)
        assert "display" not in config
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
        {"WidgetDaemon": "private rejection detail"},
        {"RelayDaemon": "restart required for changed boot-only settings"},
        None,
    ],
)
def test_command_reports_runtime_acknowledgement_or_unavailability(failures):
    config = Config({"widget_model": "old"})
    interaction = SimpleNamespace(
        client=SimpleNamespace(
            config=config, config_update_result=AsyncMock(return_value=failures)
        ),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    asyncio.run(config_app.cset.callback(interaction, "widget.model", "new"))
    assert config.widget_model == "new"
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    text = interaction.followup.send.await_args.args[0]
    assert "saved at shutdown" in text
    assert "private rejection detail" not in text
    if failures is None:
        assert "unavailable" in text
    elif "RelayDaemon" in failures:
        assert "Restart needed for: RelayDaemon" in text
        assert "unavailable/rejected" not in text
    elif failures:
        assert "unavailable/rejected for: WidgetDaemon" in text
    else:
        assert "acknowledged" in text


def test_plugin_schema_validation_preserves_unknown_values_and_is_atomic():
    from cynthia.utils.config import Config

    registry = {"sections": ["sample"], "schemas": {"sample.count": "integer"}}
    config = Config({"sample": {"count": 2, "unknown": "kept"}}, registry=registry)
    with pytest.raises(ValueError, match="sample.count"):
        config.set("sample.count", True)
    assert config.dict() == {"sample": {"count": 2, "unknown": "kept"}}
    with pytest.raises(ValueError, match="sample.count"):
        config.update({"sample": {"count": "bad"}})
    assert config.get("sample.unknown") == "kept"


def test_declared_sensitive_fields_are_redacted_for_sections_and_exact_keys():
    assert config_app._redact(
        {"opaque": "hidden", "visible": "shown"}, "sample", ("sample.opaque",)
    ) == {"opaque": "[redacted]", "visible": "shown"}
    assert (
        config_app._redact("hidden", "sample.opaque", ("sample.opaque",))
        == "[redacted]"
    )
