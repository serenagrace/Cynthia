"""Owner commands for bot lifecycle and message-log channel management."""

import asyncio
import logging

import discord
from discord import app_commands

from cynthia.exceptions import ExitCynthia
from cynthia.plugins import run_plugin_hooks
from cynthia.utils.auth import is_owner
from cynthia.utils.embeds import error_embed, make_embed
from cynthia.utils.onmessage import OnMessage
from cynthia.utils.rowan import RowanBusyError, RowanError

logger = logging.getLogger(__name__)

logchannel = app_commands.Group(
    name="logchannel",
    description="Manage message-log channels.",
    default_permissions=discord.Permissions(administrator=True),
)
process = app_commands.Group(
    name="process",
    description="Manage plugin workloads.",
    default_permissions=discord.Permissions(administrator=True),
)

ROWAN_BUSY = object()


async def request(client, peer, operation, timeout=30, **kwargs):
    return await client.dman.request(peer, operation, timeout=timeout, **kwargs)


async def prepare_restart(client):
    """Run plugin hooks before restart or host reboot."""
    await run_plugin_hooks(client, "on_restart")


async def prepare_shutdown(client):
    """Run plugin shutdown hooks before cleanup."""
    await run_plugin_hooks(client, "on_shutdown", propagate=True)


async def prepare_process_state(client, fresh):
    """Clear intentional suspensions only when a fresh startup was requested."""
    state = getattr(getattr(client, "dman", None), "process_state", None)
    if fresh and state is not None:
        controller = getattr(client.dman, "process_control", None)
        if controller is None:
            await asyncio.to_thread(state.reset)
        else:
            async with controller.lock:
                await asyncio.to_thread(state.reset)


def process_target(interaction, target):
    controller = getattr(interaction.client.dman, "process_control", None)
    if controller is None:
        raise app_commands.CheckFailure("Process controls are unavailable.")
    provider = controller.providers().get(target)
    if provider is None or getattr(provider, "PROCESS_HIDDEN", False):
        raise app_commands.CheckFailure("That process is unavailable.")
    if getattr(provider, "PROCESS_DM_ONLY", False) and interaction.guild is not None:
        raise app_commands.CheckFailure("Use this process control in a direct message.")
    return controller


async def process_choices(interaction: discord.Interaction, current: str):
    if str(interaction.user.id) != interaction.client.owner:
        return []
    controller = getattr(interaction.client.dman, "process_control", None)
    if controller is None:
        return []
    return [
        app_commands.Choice(name=name, value=name)
        for name, provider in sorted(controller.providers().items())
        if not getattr(provider, "PROCESS_HIDDEN", False)
        and (
            interaction.guild is None or not getattr(provider, "PROCESS_DM_ONLY", False)
        )
        and current.lower() in name.lower()
    ][:25]


def process_result(result):
    if "stopped" in result:
        dependents = result["dependents"]
        message = f"Stopped {result['stopped']}." + (
            f" Also stopped: {', '.join(dependents)}." if dependents else ""
        )
    else:
        restored = result["restored"]
        message = f"Started {result['started']}." + (
            f" Also restored: {', '.join(restored)}." if restored else ""
        )
    if result.get("warnings"):
        message += " " + " ".join(result["warnings"])
    return message


class ProcessConfirmation(discord.ui.View):
    """Require one owner confirmation when stream status is unknown."""

    def __init__(self, user_id, target):
        super().__init__(timeout=60)
        self.user_id = user_id
        self.target = target
        self.used = False

    async def interaction_check(self, interaction):
        if (
            interaction.user.id == self.user_id
            and str(interaction.user.id) == interaction.client.owner
        ):
            return True
        await interaction.response.send_message(
            "Only the bot owner who requested this can confirm.", ephemeral=True
        )
        return False

    @discord.ui.button(label="Stop anyway", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.used:
            await interaction.response.send_message(
                "This confirmation has already been used.", ephemeral=True
            )
            return
        self.used = True
        self.stop()
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            controller = process_target(interaction, self.target)
            result = await controller.stop(self.target, confirm_unknown=True)
            await interaction.followup.send(process_result(result), ephemeral=True)
        except Exception as error:
            await interaction.followup.send(
                embed=error_embed(
                    f"{error} Process state may have changed; check status before retrying."
                ),
                ephemeral=True,
            )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if self.used:
            await interaction.response.send_message(
                "This confirmation has already been used.", ephemeral=True
            )
            return
        self.used = True
        self.stop()
        await interaction.response.edit_message(
            content="Process stop cancelled.", view=None
        )


@process.command(name="stop")
@app_commands.autocomplete(target=process_choices)
@is_owner()
async def process_stop(interaction: discord.Interaction, target: str):
    """Stop a workload and its running dependents."""
    controller = process_target(interaction, target)
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        result = await controller.stop(target)
        if result.get("confirmation_required"):
            await interaction.followup.send(
                embed=error_embed(
                    "Stream state or output-start coordination is unknown. "
                    "Confirm only after checking independently."
                ),
                view=ProcessConfirmation(interaction.user.id, target),
                ephemeral=True,
            )
        else:
            await interaction.followup.send(process_result(result), ephemeral=True)
    except Exception as error:
        await interaction.followup.send(
            embed=error_embed(
                f"{error} Process state may have changed; check status before retrying."
            ),
            ephemeral=True,
        )


@process.command(name="start")
@app_commands.autocomplete(target=process_choices)
@is_owner()
async def process_start(interaction: discord.Interaction, target: str):
    """Start a workload and restore its eligible dependents."""
    controller = process_target(interaction, target)
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        result = await controller.start(target)
        await interaction.followup.send(process_result(result), ephemeral=True)
    except Exception as error:
        await interaction.followup.send(
            embed=error_embed(
                f"{error} Process state may have changed; check status before retrying."
            ),
            ephemeral=True,
        )


@process.command(name="status")
@app_commands.autocomplete(target=process_choices)
@is_owner()
async def process_status(interaction: discord.Interaction, target: str = None):
    """Show whether a workload is running or intentionally stopped."""
    if target is not None:
        controller = process_target(interaction, target)
        targets = [target]
    else:
        controller = getattr(interaction.client.dman, "process_control", None)
        if controller is None:
            raise app_commands.CheckFailure("Process controls are unavailable.")
        targets = [
            name
            for name, provider in sorted(controller.providers().items())
            if not getattr(provider, "PROCESS_HIDDEN", False)
            and (
                interaction.guild is None
                or not getattr(provider, "PROCESS_DM_ONLY", False)
            )
        ]
    await interaction.response.defer(thinking=True, ephemeral=True)
    lines = []
    for name in targets:
        try:
            status = await controller.status(name)
            running = "running" if status["running"] else "not running"
            intent = (
                "intentionally stopped"
                if status["stopped"]
                else "not intentionally stopped"
            )
            details = status.get("details", "")
            lines.append(
                f"{name}: {running}; {intent}."
                + (
                    " Running despite stop intent; it may have started externally."
                    if status["running"] and status["stopped"]
                    else ""
                )
                + (f" {details}" if isinstance(details, str) and details else "")
            )
        except Exception:
            lines.append(f"{name}: state unavailable.")
    await interaction.followup.send(
        embed=make_embed(
            "Process status", "\n".join(lines) or "No processes available."
        ),
        ephemeral=True,
    )


async def rowan_intent(interaction, action, force=False):
    """Return None if disabled, True if acknowledged, False if uncertain, or busy."""
    rowan = getattr(interaction.client, "rowan", None)
    if rowan is None:
        return None
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        await rowan.intent(action, force=force)
    except RowanBusyError:
        message = (
            f"Rowan is busy and refused {action} without committing it. "
            "No local action was initiated; you may retry."
        )
        acknowledged = ROWAN_BUSY
    except RowanError:
        logger.warning("Rowan %s intent was not acknowledged.", action, exc_info=True)
        message = (
            f"Rowan did not acknowledge {action}; its outcome is unknown. "
            "Do not retry until Rowan's state has been checked."
            + (
                " Shutdown hooks will still be attempted; independent safety is not confirmed."
                if action == "shutdown"
                else " No local restart or reboot will be initiated."
            )
        )
        acknowledged = False
    else:
        interaction.client.rowan_checkpoint_allowed = True
        if action == "reboot":
            interaction.client.rowan_reboot_supervised = True
        message = f"Rowan acknowledged {action}; " + (
            "preparing shutdown." if action == "shutdown" else "proceeding."
        )
        acknowledged = True
    try:
        async with asyncio.timeout(2):
            await interaction.followup.send(message)
    except Exception:
        logger.warning("Could not report Rowan intent result.", exc_info=True)
    return acknowledged


@app_commands.command()
@is_owner()
@app_commands.dm_only()
@app_commands.describe(fresh="Start configured processes on the next startup")
async def shutdown(interaction: discord.Interaction, fresh: bool = True):
    """Run shutdown hooks, then shut down the bot cleanly."""
    status = await rowan_intent(interaction, "shutdown")
    if status is ROWAN_BUSY:
        return
    if status is None:
        await interaction.response.send_message("Shutting down...")
    try:
        await prepare_shutdown(interaction.client)
    except Exception:
        if status is not True:
            raise
        logger.warning(
            "Shutdown hooks failed; Rowan fallback remains active.",
            exc_info=True,
        )
        try:
            async with asyncio.timeout(2):
                await interaction.followup.send(
                    "Shutdown was not confirmed. Rowan will attempt "
                    "its independent fallback; continuing bot cleanup."
                )
        except Exception:
            logger.warning("Could not report the uncertain shutdown.", exc_info=True)
    await prepare_process_state(interaction.client, fresh)
    try:
        raise ExitCynthia("Shutdown")
    except ExitCynthia as e:
        await interaction.client.__aexit__(type(e), e, e.__traceback__)


@app_commands.command()
@is_owner()
@app_commands.dm_only()
@app_commands.describe(fresh="Start configured processes on the next startup")
async def restart(interaction: discord.Interaction, fresh: bool = False):
    """Shut down the bot and request a process restart."""
    status = await rowan_intent(interaction, "restart")
    if status is False or status is ROWAN_BUSY:
        return
    if status is None:
        await interaction.response.send_message("Restarting...")
    await prepare_restart(interaction.client)
    await prepare_process_state(interaction.client, fresh)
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
    status = await rowan_intent(interaction, "reboot", force=not graceful)
    if status is False or status is ROWAN_BUSY:
        return
    if graceful:
        if status is None:
            await interaction.response.send_message(
                "Shutting down cleanly, then rebooting the host..."
            )
        await prepare_restart(interaction.client)
        try:
            raise ExitCynthia("Reboot")
        except ExitCynthia as e:
            await interaction.client.__aexit__(type(e), e, e.__traceback__)
        return
    if status is None:
        await interaction.response.send_message("Rebooting the host now...")
    await prepare_restart(interaction.client)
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


@logchannel.command(name="start")
@is_owner()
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


@logchannel.command(name="stop")
@is_owner()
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


@logchannel.command(name="list")
@is_owner()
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
    logchannel,
    process,
]
