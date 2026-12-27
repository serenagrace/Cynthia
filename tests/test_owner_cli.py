import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord import app_commands

from cynthia.owner_cli import OwnerServer, _run_cli, dispatch


def bot_with_commands():
    bot = discord.Client(intents=discord.Intents.none())
    bot.owner = "10"
    bot.tree = app_commands.CommandTree(bot)
    bot.dispatch = Mock()
    message = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
    dm = SimpleNamespace(id=12, send=AsyncMock(return_value=message))
    owner = SimpleNamespace(id=10, create_dm=AsyncMock(return_value=dm))
    bot.fetch_user = AsyncMock(return_value=owner)
    return bot, dm


def test_dispatch_runs_checks_and_delivers_ephemeral_responses_to_owner():
    async def run():
        bot, dm = bot_with_commands()
        checks = []

        async def allowed(interaction):
            checks.append(interaction.user.id)
            return True

        @app_commands.command(name="echo", description="Echo a value")
        @app_commands.check(allowed)
        async def echo(interaction, count: app_commands.Range[int, 1, 3]):
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.send(str(count), ephemeral=True)

        bot.tree.add_command(echo)
        assert await dispatch(bot, "/echo", {"count": 2}) == {"ok": True}
        assert checks == [10]
        dm.send.assert_awaited_once_with("2")
        with pytest.raises(ValueError, match="Invalid option"):
            await dispatch(bot, "echo", {"count": 4})
        with pytest.raises(ValueError, match="required"):
            await dispatch(bot, "echo", {})
        with pytest.raises(ValueError, match="Unknown"):
            await dispatch(bot, "echo", {"count": 2, "extra": 1})

    asyncio.run(run())


def test_dm_and_guild_context_checks_are_preserved():
    async def run():
        bot, dm = bot_with_commands()
        permissions = discord.Permissions(send_messages=True)
        channel = SimpleNamespace(id=30, permissions_for=lambda member: permissions)
        member = SimpleNamespace(id=10, roles=[])
        guild = SimpleNamespace(
            id=20,
            me=SimpleNamespace(id=11),
            get_member=lambda uid: member,
            get_channel_or_thread=lambda uid: channel if uid == 30 else None,
        )
        bot.get_guild = lambda uid: guild if uid == 20 else None

        @app_commands.command(name="guild-action", description="Guild only")
        @app_commands.guild_only()
        async def action(interaction):
            assert interaction.user is member
            assert interaction.guild is guild
            assert interaction.channel is channel
            assert interaction.permissions.send_messages
            await interaction.response.send_message("done", ephemeral=True)

        bot.tree.add_command(action)
        with pytest.raises(ValueError, match="context"):
            await dispatch(bot, "guild-action", {})
        assert await dispatch(bot, "guild-action", {}, 20, 30) == {"ok": True}
        dm.send.assert_awaited_once_with("done")
        with pytest.raises(ValueError, match="guild"):
            await dispatch(bot, "guild-action", {}, None, 30)

    asyncio.run(run())


def test_attachment_is_not_sent_before_command_checks(tmp_path):
    async def run():
        bot, dm = bot_with_commands()
        bot.tree.on_error = AsyncMock()
        path = tmp_path / "input.txt"
        path.write_text("test data")

        async def denied(interaction):
            raise app_commands.CheckFailure("Denied")

        @app_commands.command(name="upload", description="Upload")
        @app_commands.check(denied)
        async def upload(interaction, attachment: discord.Attachment):
            raise AssertionError("Denied command ran")

        bot.tree.add_command(upload)
        assert await dispatch(bot, "upload", {"attachment": {"file": str(path)}}) == {
            "ok": False
        }
        dm.send.assert_not_awaited()
        bot.tree.on_error.assert_awaited_once()

    asyncio.run(run())


def test_group_choices_and_response_edit():
    async def run():
        bot, dm = bot_with_commands()
        message = await dm.send()
        message.edit.return_value = message
        dm.send.reset_mock()
        group = app_commands.Group(name="tools", description="Tools")

        @group.command(name="edit", description="Edit a response")
        @app_commands.choices(
            mode=[
                app_commands.Choice(name="First", value="first"),
                app_commands.Choice(name="Second", value="second"),
            ]
        )
        async def edit(interaction, mode: app_commands.Choice[str], enabled: bool):
            await interaction.response.send_message(mode.value, ephemeral=True)
            await interaction.edit_original_response(content=str(enabled))

        bot.tree.add_command(group)
        assert await dispatch(
            bot, "tools edit", {"mode": "first", "enabled": True}
        ) == {"ok": True}
        dm.send.assert_awaited_once_with("first")
        message.edit.assert_awaited_once_with(content="True")
        with pytest.raises(ValueError, match="Invalid option"):
            await dispatch(bot, "tools edit", {"mode": "missing", "enabled": True})

    asyncio.run(run())


def test_modal_opens_from_an_owner_dm_button():
    async def run():
        bot, dm = bot_with_commands()
        modal = discord.ui.Modal(title="Details")

        @app_commands.command(name="form", description="Open a form")
        async def form(interaction):
            await interaction.response.send_modal(modal)

        bot.tree.add_command(form)
        assert await dispatch(bot, "form", {}) == {"ok": True}
        view = dm.send.await_args.kwargs["view"]
        response = SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock())
        click = SimpleNamespace(user=SimpleNamespace(id=10), response=response)
        await view.children[0].callback(click)
        response.send_modal.assert_awaited_once_with(modal)

    asyncio.run(run())


def test_private_socket_executes_and_self_shutdown_does_not_deadlock():
    async def run():
        bot, dm = bot_with_commands()
        temp = tempfile.TemporaryDirectory(prefix="cynthia-owner-")
        server = OwnerServer(bot, Path(temp.name) / "private")

        @app_commands.command(name="stop", description="Stop the server")
        async def stop(interaction):
            await interaction.response.send_message("Stopping.")
            await server.close()

        bot.tree.add_command(stop)
        await server.start()
        assert (server.directory.stat().st_mode & 0o777) == 0o700
        assert (server.path.stat().st_mode & 0o777) == 0o600
        rival = OwnerServer(bot, server.directory)
        with pytest.raises(OSError):
            await rival.start()
        result = await asyncio.wait_for(
            _run_cli(server.path, {"command": "stop", "arguments": {}}), 5
        )
        assert result == {"ok": True}
        assert not server.path.exists()
        dm.send.assert_awaited_once_with("Stopping.")
        temp.cleanup()

    asyncio.run(run())


def test_private_socket_rejects_nonprivate_or_symlinked_directory(tmp_path):
    async def run():
        bot, _ = bot_with_commands()
        directory = tmp_path / "public"
        directory.mkdir(mode=0o755)
        with pytest.raises(OSError):
            await OwnerServer(bot, directory).start()
        link = tmp_path / "link"
        link.symlink_to(directory, target_is_directory=True)
        with pytest.raises(OSError):
            await OwnerServer(bot, link).start()

    asyncio.run(run())
