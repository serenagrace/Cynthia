import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from discord import app_commands

from cynthia.bot.applications import apps as apps_app
from cynthia.bot.applications import auth as auth_app
from cynthia.bot.applications import cogs as cogs_app
from cynthia.bot.applications import config as config_app
from cynthia.bot.applications import control
from cynthia.bot.applications import nxbt as nxbt_app
from cynthia.bot.applications import twitch as twitch_app
from cynthia.context.config import ConfigLoader
from cynthia.context.perms import PermsLoader
from cynthia.utils.config import Config
from cynthia.utils.ipc import DaemonUnavailable
from cynthia.utils.namespace import Namespace


def make_interaction(tmp_path, *, user_id=10, guild_id=20):
    perms_file = tmp_path / "perms.yaml"
    perms_file.write_text("{}")
    loader = PermsLoader(perms_file)
    bot = SimpleNamespace(owner="10", guilds=[SimpleNamespace(id=guild_id)])
    permissions = loader(bot)
    loader._perms = permissions
    tree = SimpleNamespace(get_command=lambda name: SimpleNamespace(name=name))
    client = SimpleNamespace(
        owner="10",
        permsloader=loader,
        perms=Namespace(permissions),
        perms_check=loader.check,
        tree=tree,
    )
    user = SimpleNamespace(id=user_id, roles=[])
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    return (
        SimpleNamespace(
            client=client,
            user=user,
            guild_id=guild_id,
            guild=SimpleNamespace(name="Test Guild", id=guild_id),
            response=response,
            followup=SimpleNamespace(send=AsyncMock()),
        ),
        perms_file,
    )


def test_twitch_chat_toggle_is_owner_only_and_persists(tmp_path):
    async def run():
        interaction, _ = make_interaction(tmp_path)
        config_path = tmp_path / "config.yaml"
        config_path.write_text("owner: '10'\n")
        loader = ConfigLoader(config_path)
        interaction.client.config = Config(loader())
        interaction.client.env = {"TWITCH_CHANNEL": "streamer"}
        interaction.client.dman = SimpleNamespace(request=AsyncMock())
        for on in (False, True):
            await twitch_app.notifychat.callback(interaction, on)
            assert interaction.client.config["twitch_forward_chat"] is on
            loader.save(interaction.client.config.dict())
            assert Config(ConfigLoader(config_path)())["twitch_forward_chat"] is on
        calls = interaction.client.dman.request.await_args_list
        assert [call.args for call in calls] == [
            ("TwitchDaemon", "sync_forwarding"),
            ("TwitchDaemon", "sync_forwarding"),
        ]
        assert [call.kwargs for call in calls] == [
            {"timeout": 30, "on": False},
            {"timeout": 30, "on": True},
        ]
        assert await twitch_app.twitch.interaction_check(interaction)
        interaction.user.id = 99
        with pytest.raises(app_commands.CheckFailure, match="Only the bot owner"):
            await twitch_app.twitch.interaction_check(interaction)
        assert not twitch_app.twitch.allowed_contexts.guild
        assert twitch_app.twitch.allowed_contexts.dm_channel

    asyncio.run(run())


def test_twitch_chat_toggle_requires_a_channel_and_available_daemon(tmp_path):
    async def run():
        interaction, _ = make_interaction(tmp_path)
        interaction.client.config = Namespace({})
        interaction.client.env = {}
        interaction.client.dman = SimpleNamespace(request=AsyncMock())
        with pytest.raises(app_commands.CheckFailure, match="TWITCH_CHANNEL"):
            await twitch_app.notifychat.callback(interaction, True)
        assert "twitch_forward_chat" not in interaction.client.config
        interaction.client.dman.request.assert_not_awaited()
        await twitch_app.notifychat.callback(interaction, False)
        interaction.client.dman.request.assert_awaited_once_with(
            "TwitchDaemon", "sync_forwarding", timeout=30, on=False
        )
        interaction.client.env = {"TWITCH_CHANNEL": "streamer"}
        interaction.client.dman.request.side_effect = DaemonUnavailable(
            "Daemon TwitchDaemon is unavailable."
        )
        with pytest.raises(DaemonUnavailable, match="TwitchDaemon"):
            await twitch_app.notifychat.callback(interaction, True)

    asyncio.run(run())


def test_simulated_command_allow_disallow_and_persistence(tmp_path):
    async def run():
        interaction, perms_file = make_interaction(tmp_path)

        await auth_app.command_allow.callback(interaction, "/status")
        interaction.response.send_message.assert_awaited_once()
        assert "now allowed" in interaction.response.send_message.await_args.args[0]
        assert (
            "status"
            in yaml.safe_load(perms_file.read_text())["g:20"]["allowed_commands"]
        )

        interaction.response.send_message.reset_mock()
        await auth_app.command_disallow.callback(interaction, "status")
        assert (
            "no longer allowed" in interaction.response.send_message.await_args.args[0]
        )
        assert (
            "status"
            not in yaml.safe_load(perms_file.read_text())["g:20"]["allowed_commands"]
        )

    asyncio.run(run())


def test_simulated_command_denies_non_owner_allowlist_edit(tmp_path):
    async def run():
        interaction, perms_file = make_interaction(tmp_path, user_id=99)

        await auth_app.command_allow.callback(interaction, "status")

        message = interaction.response.send_message.await_args.args[0]
        assert "global `owners`" in message
        assert "g:20" not in yaml.safe_load(perms_file.read_text())

    asyncio.run(run())


def test_simulated_grant_deny_revoke_and_permission_view(tmp_path):
    async def run():
        interaction, perms_file = make_interaction(tmp_path)
        target = SimpleNamespace(id=42)

        await auth_app.perms_grant.callback(
            interaction,
            app_commands.Choice(name="privileged", value="privileged"),
            target,
            deny=True,
        )
        assert "-u:42" in interaction.client.perms["g:20"]["privileged"]
        assert "Denied" in interaction.response.send_message.await_args.args[0]

        interaction.response.send_message.reset_mock()
        await auth_app.perms_revoke.callback(
            interaction,
            app_commands.Choice(name="privileged", value="privileged"),
            target,
        )
        assert "-u:42" not in interaction.client.perms["g:20"]["privileged"]
        assert "Removed" in interaction.response.send_message.await_args.args[0]

        interaction.response.send_message.reset_mock()
        await auth_app.perms_view.callback(interaction)
        embed = interaction.response.send_message.await_args.kwargs["embed"]
        assert embed.title == "Permissions for Test Guild"
        assert any(field.name == "allowed commands" for field in embed.fields)
        assert yaml.safe_load(perms_file.read_text())["g:20"]["privileged"]

    asyncio.run(run())


def test_simulated_autocomplete_filters_registered_and_allowed_commands(tmp_path):
    async def run():
        interaction, _ = make_interaction(tmp_path)
        interaction.client.tree.get_commands = lambda: [
            SimpleNamespace(name="status"),
            SimpleNamespace(name="shutdown"),
        ]
        interaction.namespace = SimpleNamespace(scope=None)

        options = await auth_app.allow_autocomplete(interaction, "stat")
        assert [option.value for option in options] == ["status"]

        auth_app.resolve_context(interaction, "guild")
        interaction.client.perms["g:20"]["allowed_commands"].append("status")
        options = await auth_app.allow_autocomplete(interaction, "")
        assert [option.value for option in options] == ["shutdown"]
        options = await auth_app.disallow_autocomplete(interaction, "")
        assert [option.value for option in options] == ["status"]

    asyncio.run(run())


def test_simulated_guild_check_enforces_allowlist(tmp_path):
    interaction, _ = make_interaction(tmp_path)
    interaction.command = SimpleNamespace(name="status")
    interaction.client.permsloader.allow_command("g:20", "status")
    from cynthia.utils.auth import nonglobal_command

    @nonglobal_command()
    async def checked_command():
        return None

    check = checked_command.__discord_app_commands_checks__[0]
    assert asyncio.run(check(interaction))

    interaction.client.permsloader.disallow_command("g:20", "status")
    with pytest.raises(app_commands.CheckFailure, match="not allowed"):
        asyncio.run(check(interaction))


def test_simulated_config_get_and_set_commands():
    async def run():
        config = Namespace({"silent": False})
        interaction = SimpleNamespace(
            client=SimpleNamespace(config=config),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        await config_app.cget.callback(interaction, "silent")
        assert interaction.response.send_message.await_args.args[0].startswith("false")
        assert interaction.response.send_message.await_args.kwargs["ephemeral"]

        interaction.response.send_message.reset_mock()
        await config_app.cset.callback(interaction, "silent", "true")
        assert config.silent is True
        assert (
            "Desired configuration updated"
            in interaction.response.send_message.await_args.args[0]
        )
        assert interaction.response.send_message.await_args.kwargs["ephemeral"]

        interaction.response.send_message.reset_mock()
        await config_app.cset.callback(interaction, "unknown", "value")
        assert "not found" in interaction.response.send_message.await_args.args[0]
        assert "unknown" not in config

    asyncio.run(run())


def test_reload_autocomplete_lists_discovered_apps_and_cogs():
    async def run():
        interaction = SimpleNamespace(
            client=SimpleNamespace(
                tree=SimpleNamespace(modules=["auth", "control", "web"]),
                discovered_cogs=[
                    "cynthia.bot.cogs.bouncer",
                    "cynthia.bot.cogs.status",
                ],
            )
        )

        modules = await apps_app.application_autocomplete(interaction, "au")
        cogs = await cogs_app.cog_autocomplete(interaction, "status")

        assert [option.value for option in modules] == ["auth"]
        assert [option.name for option in cogs] == ["status"]
        assert cogs[0].value == "cynthia.bot.cogs.status"

    asyncio.run(run())


def test_nxbt_macro_autocomplete_is_bounded_and_case_insensitive(monkeypatch):
    async def run():
        from cynthia.utils.nxbt_utils import Macro

        old_tree = Macro._macro_tree
        Macro._macro_tree = {"zoom": "A", "cleanup": "B", "uxie": "X"}
        try:
            choices = await nxbt_app.macro_autocomplete(SimpleNamespace(), "O")
        finally:
            Macro._macro_tree = old_tree

        assert [choice.value for choice in choices] == ["zoom"]

    asyncio.run(run())


def test_simulated_forced_reboot_never_calls_host_command(monkeypatch):
    async def run():
        events = []

        async def send_message(message):
            events.append(("reply", message))

        async def sleep(_):
            events.append(("delay", None))

        async def subprocess(*args):
            events.append(("subprocess", args))
            return SimpleNamespace(wait=AsyncMock(return_value=0))

        monkeypatch.setattr(control.asyncio, "sleep", sleep)
        monkeypatch.setattr(control.asyncio, "create_subprocess_exec", subprocess)
        interaction = SimpleNamespace(
            response=SimpleNamespace(send_message=send_message), client=None
        )

        await control.reboot.callback(interaction, graceful=False)

        assert [event[0] for event in events] == ["reply", "delay", "subprocess"]
        assert events[-1][1] == ("sudo", "-n", "systemctl", "--no-block", "reboot")

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["exit", "launch", "timeout"])
def test_non_graceful_reboot_reports_request_failure(monkeypatch, failure):
    async def run():
        process = SimpleNamespace(wait=AsyncMock(return_value=1))
        spawn = AsyncMock(return_value=process)
        if failure == "launch":
            spawn.side_effect = OSError("unavailable")
        elif failure == "timeout":
            process.wait.side_effect = TimeoutError()
        monkeypatch.setattr(control.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(control, "announce_reboot", AsyncMock())
        monkeypatch.setattr(control.asyncio, "sleep", AsyncMock())
        interaction = SimpleNamespace(
            response=SimpleNamespace(send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            client=None,
        )

        await control.reboot.callback(interaction, graceful=False)

        message = interaction.followup.send.await_args.args[0]
        expected = {
            "timeout": "outcome is unknown",
            "exit": "failed",
            "launch": "Could not start",
        }
        assert expected[failure] in message

    asyncio.run(run())


def test_simulated_switch_connect_and_disconnect_only_call_daemon():
    async def run():
        daemon = SimpleNamespace(
            connected=False,
            connect=AsyncMock(return_value=True),
            disconnect=AsyncMock(return_value=True),
        )
        interaction = SimpleNamespace(
            client=SimpleNamespace(
                dman=SimpleNamespace(
                    running_daemons={"NXBTDaemon": daemon},
                    request=AsyncMock(return_value=True),
                )
            ),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        await nxbt_app.connect.callback(interaction)
        interaction.client.dman.request.assert_awaited_once_with(
            "NXBTDaemon", "connect", backend=None, timeout=40
        )
        assert "Connected" in interaction.followup.send.await_args.args[0]

        interaction.response.defer.reset_mock()
        interaction.followup.send.reset_mock()
        daemon.connected = True
        await nxbt_app.disconnect.callback(interaction)
        interaction.client.dman.request.assert_awaited_with(
            "NXBTDaemon", "disconnect", backend=None, timeout=70
        )
        assert "Disconnected" in interaction.followup.send.await_args.args[0]

    asyncio.run(run())


def test_simulated_switch_and_queue_macro_only_queue_mocked_daemon():
    async def run():
        from cynthia.utils.nxbt_utils import Macro

        old_tree = Macro._macro_tree
        Macro._macro_tree = {"zoom": "A"}
        try:
            daemon = SimpleNamespace(
                connected=True,
                queue=Mock(),
                unpause=Mock(),
            )
            interaction = SimpleNamespace(
                client=SimpleNamespace(
                    dman=SimpleNamespace(
                        running_daemons={"NXBTDaemon": daemon}, request=AsyncMock()
                    )
                ),
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )

            await nxbt_app.switch.callback(
                interaction,
                app_commands.Choice(name="A", value="A"),
            )
            request = interaction.client.dman.request
            assert request.await_args_list[0].args == ("NXBTDaemon", "queue")
            assert request.await_args_list[1].args == ("NXBTDaemon", "unpause")

            request.reset_mock()
            interaction.followup.send.reset_mock()
            await nxbt_app.queue_macro.callback(interaction, "zoom")
            request.assert_awaited_once_with("NXBTDaemon", "queue", macro="A")
            assert "Queued" in interaction.followup.send.await_args.args[0]
        finally:
            Macro._macro_tree = old_tree

    asyncio.run(run())


@pytest.mark.parametrize(
    "name,arguments,operation,fields",
    [
        ("pause", (), "pause", {}),
        ("unpause", (), "unpause", {}),
        ("loop", (True,), "set_loop", {"loop": True}),
        ("stop", (), "stop", {"timeout": 15}),
    ],
)
def test_controller_commands_defer_before_ipc(name, arguments, operation, fields):
    async def run():
        events = []

        async def defer(**kwargs):
            assert kwargs == {"thinking": False, "ephemeral": True}
            events.append("defer")

        async def request(peer, op, **kwargs):
            assert (peer, op, kwargs) == ("NXBTDaemon", operation, fields)
            events.append("ipc")

        async def send(*args, **kwargs):
            events.append("followup")

        interaction = SimpleNamespace(
            client=SimpleNamespace(dman=SimpleNamespace(request=request)),
            response=SimpleNamespace(defer=defer),
            followup=SimpleNamespace(send=send),
        )
        await getattr(nxbt_app, name).callback(interaction, *arguments)
        assert events == ["defer", "ipc", "followup"]

    asyncio.run(run())


def test_simulated_shutdown_says_goodbye_then_ends_the_stream(monkeypatch):
    async def run():
        events = []

        async def request(peer, operation, *, timeout, **kwargs):
            events.append((peer, operation, timeout, kwargs))
            return True

        async def sleep(seconds):
            events.append(("delay", seconds))

        client = SimpleNamespace(
            dman=SimpleNamespace(request=AsyncMock(side_effect=request))
        )
        monkeypatch.setattr(control.asyncio, "sleep", sleep)

        await control.end_stream(client)
        await control.announce_reboot(client)

        assert events == [
            ("TwitchDaemon", "announce", 5, {"key": "twitch_goodbye_message"}),
            ("delay", control.GOODBYE_SECONDS),
            ("OBSDaemon", "end_stream", 30, {}),
            ("TwitchDaemon", "announce", 5, {"key": "twitch_reboot_message"}),
        ]

    asyncio.run(run())
