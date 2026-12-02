"""Owner commands for bot lifecycle and message-log channel management."""

import asyncio
import logging

import discord
from discord import app_commands

from cynthia.exceptions import ExitCynthia
from cynthia.utils.auth import is_owner
from cynthia.utils.guardian import GuardianBusyError, GuardianError
from cynthia.utils.ipc import IPCError
from cynthia.utils.onmessage import OnMessage

logger = logging.getLogger(__name__)


# Time for the goodbye to show in the stream's chat pane before it ends
GOODBYE_SECONDS = 5
GUARDIAN_BUSY = object()


async def request(client, peer, operation, timeout=30, **kwargs):
    return await client.dman.request(peer, operation, timeout=timeout, **kwargs)


async def announce(client, key):
    """Post a fixed Twitch chat message; returns whether it went out.

    Never raises or blocks the exit for long.
    """
    try:
        return await request(client, "TwitchDaemon", "announce", timeout=5, key=key)
    except Exception:
        logger.warning("Couldn't post %s to Twitch.", key, exc_info=True)
        return False


async def announce_reboot(client):
    """Tell Twitch chat Cynthia will be right back."""
    await announce(client, "twitch_reboot_message")


async def end_stream(client):
    """Say goodbye in Twitch chat, let it show on stream, then end the stream."""
    if await announce(client, "twitch_goodbye_message"):
        await asyncio.sleep(GOODBYE_SECONDS)
    daemons = getattr(getattr(client, "dman", None), "loaded_daemons", None)
    if daemons is not None and "OBSDaemon" not in daemons:
        return
    await request(client, "OBSDaemon", "end_stream")


async def guardian_intent(interaction, action, force=False):
    """Return None if disabled, True if acknowledged, False if uncertain, or busy."""
    guardian = getattr(interaction.client, "guardian", None)
    if guardian is None:
        return None
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        await guardian.intent(action, force=force)
    except GuardianBusyError:
        message = (
            f"Guardian is busy and refused {action} without committing it. "
            "No local action was initiated; you may retry."
        )
        acknowledged = GUARDIAN_BUSY
    except GuardianError:
        logger.warning(
            "Guardian %s intent was not acknowledged.", action, exc_info=True
        )
        message = (
            f"Guardian did not acknowledge {action}; its outcome is unknown. "
            "Do not retry until the guardian's state has been checked."
            + (
                " Stream shutdown will still be attempted; independent safety is not confirmed."
                if action == "shutdown"
                else " No local restart or reboot will be initiated."
            )
        )
        acknowledged = False
    else:
        interaction.client.guardian_checkpoint_allowed = True
        if action == "reboot":
            interaction.client.guardian_reboot_supervised = True
        message = f"Guardian acknowledged {action}; " + (
            "ending the stream and shutting down."
            if action == "shutdown"
            else "proceeding."
        )
        acknowledged = True
    try:
        async with asyncio.timeout(2):
            await interaction.followup.send(message)
    except Exception:
        logger.warning("Could not report guardian intent result.", exc_info=True)
    return acknowledged


@app_commands.command()
@is_owner()
@app_commands.dm_only()
async def shutdown(interaction: discord.Interaction):
    """End the Twitch stream with a goodbye, then shut down the bot cleanly."""
    status = await guardian_intent(interaction, "shutdown")
    if status is GUARDIAN_BUSY:
        return
    if status is None:
        await interaction.response.send_message("Shutting down...")
    try:
        await end_stream(interaction.client)
    except IPCError:
        if status is not True:
            raise
        logger.warning(
            "OBS stream stop was not confirmed; guardian fallback remains active.",
            exc_info=True,
        )
        try:
            async with asyncio.timeout(2):
                await interaction.followup.send(
                    "OBS stream stop was not confirmed. The guardian will attempt "
                    "its independent fallback; continuing bot cleanup."
                )
        except Exception:
            logger.warning("Could not report the uncertain stream stop.", exc_info=True)
    try:
        raise ExitCynthia("Shutdown")
    except ExitCynthia as e:
        await interaction.client.__aexit__(type(e), e, e.__traceback__)


@app_commands.command()
@is_owner()
@app_commands.dm_only()
async def restart(interaction: discord.Interaction):
    """Shut down the bot and request a process restart."""
    status = await guardian_intent(interaction, "restart")
    if status is False or status is GUARDIAN_BUSY:
        return
    if status is None:
        await interaction.response.send_message("Restarting...")
    await announce_reboot(interaction.client)
    try:
        raise ExitCynthia("Restart")
    except ExitCynthia as e:
        await interaction.client.__aexit__(type(e), e, e.__traceback__)


@app_commands.command()
@is_owner()
@app_commands.dm_only()
@app_commands.describe(
    graceful="Wait for Cynthia cleanup before rebooting (default: true)"
)
async def reboot(interaction: discord.Interaction, graceful: bool = True):
    """Request a normal host reboot, optionally waiting for bot cleanup."""
    status = await guardian_intent(interaction, "reboot", force=not graceful)
    if status is False or status is GUARDIAN_BUSY:
        return
    if graceful:
        if status is None:
            await interaction.response.send_message(
                "Shutting down cleanly, then rebooting the host..."
            )
        await announce_reboot(interaction.client)
        try:
            raise ExitCynthia("Reboot")
        except ExitCynthia as e:
            await interaction.client.__aexit__(type(e), e, e.__traceback__)
        return
    if status is None:
        await interaction.response.send_message("Rebooting the host now...")
    await announce_reboot(interaction.client)
    if status:
        return
    # Let the reply go out before shutdown begins.
    await asyncio.sleep(1)
    try:
        process = await asyncio.create_subprocess_exec(
            "sudo", "-n", "systemctl", "--no-block", "reboot"
        )
        async with asyncio.timeout(10):
            result = await process.wait()
    except TimeoutError:
        logger.error("Host reboot request timed out; its outcome is unknown.")
        await interaction.followup.send(
            "Reboot request timed out; its outcome is unknown. Check the host before retrying.",
            ephemeral=True,
        )
    except OSError:
        logger.exception("Could not start the host reboot request.")
        await interaction.followup.send(
            "Could not start the host reboot request. Check the bot logs.",
            ephemeral=True,
        )
    else:
        if result:
            logger.error("Host reboot request failed with exit status %s.", result)
            await interaction.followup.send(
                f"Host reboot request failed (exit status {result}). Check the bot logs.",
                ephemeral=True,
            )


@app_commands.command()
@is_owner()
@app_commands.default_permissions(administrator=True)
async def log_channel(interaction: discord.Interaction):
    """Enable message logging for the current server channel."""
    await interaction.response.defer(thinking=True, ephemeral=True)
    if interaction.channel_id is None or interaction.guild_id is None:
        await interaction.followup.send(
            "This command can only be used in a guild channel."
        )
        return
    key = f"log_{interaction.guild_id}_{interaction.channel_id}"
    if key not in OnMessage.units:
        OnMessage.units[key] = OnMessage(
            logger=getattr(interaction.client, "logger", None),
            channel=interaction.channel,
            guild=interaction.guild,
        )
        await interaction.followup.send(
            "This channel is now set as a log channel. All messages sent here will be logged."
        )
    else:
        await interaction.followup.send(
            "This channel is already a log channel. Messages sent here are being logged."
        )


@app_commands.command()
@is_owner()
@app_commands.default_permissions(administrator=True)
async def stop_log_channel(interaction: discord.Interaction):
    """Disable message logging for the current channel."""
    await interaction.response.defer(thinking=True, ephemeral=True)
    key = f"log_{interaction.guild_id}_{interaction.channel_id}"
    if key in OnMessage.units:
        del OnMessage.units[key]
        await interaction.followup.send(
            "This channel is no longer a log channel. Messages sent here will not be logged."
        )
    else:
        await interaction.followup.send("This channel is not currently a log channel.")


@app_commands.command()
@is_owner()
@app_commands.default_permissions(administrator=True)
async def get_log_channels(interaction: discord.Interaction):
    """List configured message-log channels that remain accessible."""
    await interaction.response.defer(thinking=True, ephemeral=True)
    log_channels = {}
    logged_guilds = 0
    logged_channels = 0
    for key in OnMessage.units.keys():
        if key.startswith("log_"):
            guild_id, channel_id = key.split("_")[1:]
            if int(guild_id) in log_channels.keys():
                log_channels[int(guild_id)].append(int(channel_id))
                logged_channels += 1
            else:
                log_channels[int(guild_id)] = [int(channel_id)]
                logged_guilds += 1
                logged_channels += 1
    if logged_channels > 0:
        description = f"Currently logging {logged_channels} channel{'s' if logged_channels != 1 else ''} across {logged_guilds} guild{'s' if logged_guilds != 1 else ''}.\n\n"
    else:
        description = "No log channels currently set.\n\n"
    embed = discord.Embed(
        title="Log Channels",
        color=0xD700FF,
        description=description,
    )

    for guild_id, channel_ids in log_channels.items():
        guild = interaction.client.get_guild(guild_id)
        if guild is not None:
            channels = []
            for channel_id in channel_ids:
                channel = guild.get_channel(channel_id)
                if channel is not None:
                    channels.append(channel)
            if channels:
                embed.add_field(
                    name=f"{guild.name} ({guild_id}) - {len(channels)} channel{'s' if len(channels) != 1 else ''}",
                    value="\n".join(
                        [f"{channel.name} ({channel.id})" for channel in channels]
                    ),
                    inline=False,
                )

    await interaction.followup.send(embed=embed)


__application__ = [
    reboot,
    shutdown,
    restart,
    log_channel,
    stop_log_channel,
    get_log_channels,
]
