"""Local owner command bridge, separate from plugin daemon IPC."""

import argparse
import asyncio
import fcntl
import json
import os
import stat
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import discord
from discord import app_commands

from cynthia.utils.ipc import Client, DaemonOperationError, IPCError, Server

DIRECTORY = ".cynthia-owner"
SOCKET = "commands.sock"


class Responses:
    def __init__(self, interaction):
        self.interaction = interaction
        self.done = False

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        if self.done:
            raise RuntimeError("The response has already been sent.")
        self.done = True

    async def send_message(self, content=None, **kwargs):
        if self.done:
            raise RuntimeError("The response has already been sent.")
        self.done = True
        return await self.interaction._send(content, **kwargs)

    async def send_modal(self, modal):
        if self.done:
            raise RuntimeError("The response has already been sent.")
        self.done = True
        owner_id = self.interaction.user.id

        class OpenModal(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=300)

            @discord.ui.button(label="Open form", style=discord.ButtonStyle.primary)
            async def open(self, interaction, button):
                if interaction.user.id != owner_id:
                    await interaction.response.send_message(
                        "Only the owner can open this form.", ephemeral=True
                    )
                    return
                await interaction.response.send_modal(modal)
                self.stop()

        await self.interaction._send("Open the form to continue.", view=OpenModal())


class Followup:
    def __init__(self, interaction):
        self.interaction = interaction

    async def send(self, content=None, **kwargs):
        return await self.interaction._send(content, **kwargs)


class OwnerInteraction:
    """Provide command responses as ordinary messages in the owner's DM."""

    def __init__(
        self, client, owner, dm, command, guild=None, channel=None, member=None
    ):
        self.client = client
        self.id = uuid.uuid4().int & ((1 << 63) - 1)
        self.type = discord.InteractionType.application_command
        self.message = None
        self.user = member or owner
        self.guild = guild
        self.guild_id = guild.id if guild else None
        self.channel = channel or dm
        self.channel_id = self.channel.id
        self.command = command
        self.namespace = SimpleNamespace()
        self.response = Responses(self)
        self.followup = Followup(self)
        self.permissions = (
            channel.permissions_for(member) if guild else discord.Permissions.none()
        )
        self.app_permissions = (
            channel.permissions_for(guild.me) if guild else discord.Permissions.none()
        )
        self.command_failed = False
        self.extras = {}
        self._dm = dm
        self._original = None

    async def _send(self, content=None, **kwargs):
        kwargs.pop("ephemeral", None)
        kwargs.pop("wait", None)
        message = await self._dm.send(content, **kwargs)
        if self._original is None:
            self._original = message
        return message

    async def original_response(self):
        if self._original is None:
            raise RuntimeError("No response has been sent yet.")
        return self._original

    async def edit_original_response(self, **kwargs):
        if self._original is None:
            content = kwargs.pop("content", None)
            return await self._send(content, **kwargs)
        self._original = await self._original.edit(**kwargs)
        return self._original

    async def delete_original_response(self):
        message = await self.original_response()
        await message.delete()
        self._original = None


def _snowflake(value):
    if isinstance(value, bool):
        raise ValueError("An ID must be a positive integer.")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("An ID must be a positive integer.") from exc
    if result <= 0 or str(result) != str(value):
        raise ValueError("An ID must be a positive integer.")
    return result


async def _option_value(parameter, value, bot, guild, dm):
    kind = parameter.type
    if kind is discord.AppCommandOptionType.string:
        if not isinstance(value, str):
            raise ValueError("Expected text.")
        measured = len(value)
    elif kind is discord.AppCommandOptionType.boolean:
        if type(value) is not bool:
            raise ValueError("Expected true or false.")
        measured = None
    elif kind in (
        discord.AppCommandOptionType.integer,
        discord.AppCommandOptionType.number,
    ):
        if type(value) not in (
            (int,) if kind is discord.AppCommandOptionType.integer else (int, float)
        ):
            raise ValueError("Expected a number.")
        measured = value
    elif kind is discord.AppCommandOptionType.attachment:
        if (
            not isinstance(value, dict)
            or set(value) != {"file"}
            or not isinstance(value["file"], str)
        ):
            raise ValueError("An attachment must be an object with a file path.")
        with open(value["file"], "rb") as source:
            message = await dm.send(
                file=discord.File(source, filename=Path(value["file"]).name)
            )
        if not message.attachments:
            raise ValueError("The attachment could not be uploaded.")
        return message.attachments[0]
    else:
        item_id = _snowflake(value)
        if kind is discord.AppCommandOptionType.user:
            item = guild.get_member(item_id) if guild else bot.get_user(item_id)
            if item is None:
                if guild:
                    try:
                        item = await guild.fetch_member(item_id)
                    except discord.NotFound:
                        item = await bot.fetch_user(item_id)
                else:
                    item = await bot.fetch_user(item_id)
        elif kind is discord.AppCommandOptionType.role:
            item = guild.get_role(item_id) if guild else None
        elif kind is discord.AppCommandOptionType.channel:
            item = guild.get_channel_or_thread(item_id) if guild else None
            if (
                item
                and parameter.channel_types
                and item.type not in parameter.channel_types
            ):
                item = None
        elif kind is discord.AppCommandOptionType.mentionable:
            item = (
                (guild.get_role(item_id) or guild.get_member(item_id))
                if guild
                else bot.get_user(item_id)
            )
            if item is None:
                item = await (
                    guild.fetch_member(item_id) if guild else bot.fetch_user(item_id)
                )
        else:
            raise ValueError("Unsupported command option type.")
        if item is None:
            raise ValueError("The requested Discord object was not found.")
        return item
    if measured is not None and (
        (parameter.min_value is not None and measured < parameter.min_value)
        or (parameter.max_value is not None and measured > parameter.max_value)
    ):
        raise ValueError("The option is outside its allowed range.")
    if parameter.choices and value not in [
        choice.value for choice in parameter.choices
    ]:
        raise ValueError("The option is not an allowed choice.")
    return value


async def dispatch(bot, command, arguments, guild_id=None, channel_id=None):
    """Resolve and invoke a registered command using the owner's permissions."""
    if not isinstance(command, str) or not isinstance(arguments, dict):
        raise ValueError("Provide a command and an arguments object.")
    parts = command.removeprefix("/").split()
    if not parts:
        raise ValueError("A command is required.")
    owner = await bot.fetch_user(_snowflake(bot.owner))
    dm = await owner.create_dm()
    guild = channel = member = None
    if guild_id is not None:
        guild = bot.get_guild(_snowflake(guild_id))
        if guild is None or channel_id is None:
            raise ValueError("A known guild and channel are required together.")
        channel = guild.get_channel_or_thread(_snowflake(channel_id))
        member = guild.get_member(owner.id) or await guild.fetch_member(owner.id)
        if channel is None or member is None or not hasattr(channel, "permissions_for"):
            raise ValueError("The owner or channel is unavailable in that guild.")
    elif channel_id is not None:
        raise ValueError("A channel requires a guild.")
    root = bot.tree.get_command(parts[0], guild=guild) if guild else None
    root = root or bot.tree.get_command(parts[0])
    target = root
    for part in parts[1:]:
        if not isinstance(target, app_commands.Group):
            raise ValueError("Unknown command.")
        target = target.get_command(part)
    if not isinstance(target, app_commands.Command):
        raise ValueError("Unknown or incomplete slash command.")
    metadata = root.to_dict(bot.tree)
    contexts = metadata.get("contexts")
    if (
        guild is None
        and (
            metadata.get("dm_permission") is False
            or contexts is not None
            and 1 not in contexts
        )
    ) or (guild is not None and contexts is not None and 0 not in contexts):
        raise ValueError("This command is not available in that context.")
    interaction = OwnerInteraction(bot, owner, dm, target, guild, channel, member)
    if guild is not None:
        required = root.default_permissions
        if (
            required is not None
            and interaction.permissions.value & required.value != required.value
        ):
            raise ValueError(
                "The owner lacks the command's default channel permissions."
            )
        if root.nsfw and not getattr(channel, "is_nsfw", lambda: False)():
            raise ValueError("This command requires an NSFW channel.")
    params = {param.display_name: param for param in target._params.values()}
    if set(arguments) - set(params):
        raise ValueError("Unknown command option.")
    if any(param.required and name not in arguments for name, param in params.items()):
        raise ValueError("A required command option is missing.")
    resolved = {}
    attachments = {}
    for name, value in arguments.items():
        if params[name].type is discord.AppCommandOptionType.attachment:
            if (
                not isinstance(value, dict)
                or set(value) != {"file"}
                or not isinstance(value["file"], str)
            ):
                raise ValueError(f"Invalid option: {name}.")
            attachments[name] = value
            resolved[name] = None
            continue
        try:
            resolved[name] = await _option_value(params[name], value, bot, guild, dm)
        except (ValueError, OSError, discord.DiscordException) as exc:
            raise ValueError(f"Invalid option: {name}.") from exc
    interaction.namespace = SimpleNamespace(**resolved)
    try:
        if not await bot.tree.interaction_check(interaction):
            raise app_commands.CheckFailure("The command tree rejected this request.")
        if not await target._check_can_run(interaction):
            raise app_commands.CheckFailure(
                "The command's checks rejected this request."
            )
        for name, value in attachments.items():
            try:
                resolved[name] = await _option_value(
                    params[name], value, bot, guild, dm
                )
            except (ValueError, OSError, discord.DiscordException) as exc:
                raise ValueError(f"Invalid option: {name}.") from exc
        interaction.namespace = SimpleNamespace(**resolved)
        transformed = await target._transform_arguments(
            interaction, interaction.namespace
        )
        await target._do_call(interaction, transformed)
    except app_commands.AppCommandError as error:
        interaction.command_failed = True
        await target._invoke_error_handlers(interaction, error)
        await bot.tree.on_error(interaction, error)
    else:
        if not interaction.command_failed:
            bot.dispatch("app_command_completion", interaction, target)
    return {"ok": not interaction.command_failed}


class OwnerServer:
    """Own a private, independently locked socket for local owner commands."""

    def __init__(self, bot, directory=None):
        self.bot = bot
        self.directory = Path(directory or Path.cwd() / DIRECTORY)
        self.path = self.directory / SOCKET
        self.lock = None
        self.server = None

    async def start(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise OSError(
                "Owner command directory must be owned by this user and mode 0700."
            )
        fd = os.open(
            self.directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        self.lock = os.fdopen(fd, "r+")
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise OSError("Owner command lock must be private.")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                info = self.path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise OSError("Unexpected file at owner command socket.")
                self.path.unlink()
            self.server = Server(str(self.path), {"execute": self.execute})
            await self.server.start()
        except BaseException:
            self.lock.close()
            self.lock = None
            raise

    async def execute(self, command, arguments=None, guild_id=None, channel_id=None):
        try:
            return await dispatch(
                self.bot,
                command,
                {} if arguments is None else arguments,
                guild_id,
                channel_id,
            )
        except (ValueError, discord.DiscordException) as exc:
            raise DaemonOperationError(str(exc)) from exc

    async def close(self):
        # Do not cancel the caller: an owner command may itself be closing the bot.
        if self.server and self.server._server:
            self.server._server.close()
            await self.server._server.wait_closed()
            self.server = None
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        if self.lock:
            self.lock.close()
            self.lock = None


async def _run_cli(path, request):
    if not isinstance(request, dict) or set(request) - {
        "command",
        "arguments",
        "guild_id",
        "channel_id",
    }:
        raise ValueError("Expected a command request JSON object.")
    return await Client({"owner": str(path)}).request(
        "owner", "execute", timeout=300, **request
    )


def main():
    parser = argparse.ArgumentParser(
        description="Run an owner slash command from JSON on stdin."
    )
    parser.add_argument("--directory", default=".", help="Cynthia working directory")
    args = parser.parse_args()
    try:
        request = json.load(sys.stdin)
        result = asyncio.run(
            _run_cli(Path(args.directory) / DIRECTORY / SOCKET, request)
        )
        print(
            "Command completed."
            if result["ok"]
            else "Command failed; see the owner DM."
        )
        return 0 if result["ok"] else 1
    except (ValueError, TypeError, OSError, RuntimeError, IPCError) as exc:
        print(f"Owner command failed: {exc}", file=sys.stderr)
        return 1
