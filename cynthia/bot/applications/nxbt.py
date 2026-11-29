"""Discord commands for Nintendo Switch control and macro playback."""

import logging
from contextlib import AsyncExitStack

import discord
import nxbt
from discord import app_commands

from cynthia.daemons.dman import daemon_running
from cynthia.daemons.nxbt import cynx_request
from cynthia.utils.auth import (
    is_owner,
    nonglobal_command,
    nxbt_permission,
    privileged_only,
)
from cynthia.utils.cynx import CyNXError
from cynthia.utils.embeds import error_embed, make_embed
from cynthia.utils.encounters import encounter_log_name
from cynthia.utils.ipc import IPCError
from cynthia.utils.nxbt_utils import Input, Macro, submit_macro
from cynthia.utils.onmessage import OnMessage
from cynthia.utils.preview import preview_file

logger = logging.getLogger(__name__)


async def connect_controller(interaction, backend=None):
    """Connect a requested transport without replacing an already selected one."""
    await interaction.response.defer()
    nxbt_daemon = interaction.client.dman.running_daemons["NXBTDaemon"]
    if nxbt_daemon.connected and (
        backend is None or getattr(nxbt_daemon, "backend", None) == backend
    ):
        await interaction.followup.send("Already connected to Nintendo Switch!")
        return

    success = await interaction.client.dman.request(
        "NXBTDaemon", "connect", backend=backend, timeout=40
    )
    if not success:
        name = "CyNX" if backend == "cynx" else "controller"
        await interaction.followup.send(
            f"Could not connect the {name} to Nintendo Switch."
        )
        return
    name = getattr(nxbt_daemon, "backend", "")
    via = {"cynx": " via CyNX USB", "nxbt": " via Bluetooth"}.get(name, "")
    await interaction.followup.send(f"Connected to Nintendo Switch{via}!")


async def disconnect_controller(interaction, backend=None):
    """Disconnect the selected transport, or an explicitly named backend."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    success = await interaction.client.dman.request(
        "NXBTDaemon", "disconnect", backend=backend, timeout=70
    )
    if not success:
        await interaction.followup.send("Controller disconnect failed.")
        return
    await interaction.followup.send("Disconnected from Nintendo Switch.")


@app_commands.command()
@daemon_running("NXBTDaemon")
@privileged_only()
@app_commands.default_permissions(administrator=True)
async def connect(interaction: discord.Interaction):
    """Connect using CyNX when available, retaining an active Bluetooth controller."""
    await connect_controller(interaction)


@app_commands.command()
@daemon_running("NXBTDaemon")
@nxbt_permission()
@app_commands.default_permissions(administrator=True)
async def disconnect(interaction: discord.Interaction):
    """Disconnect the active Nintendo Switch controller."""
    await disconnect_controller(interaction)


nxbt_group = app_commands.Group(
    name="nxbt", description="Bluetooth controller control."
)
cynx_group = app_commands.Group(
    name="cynx", description="CyNX wired controller control."
)


@nxbt_group.command(name="connect")
@daemon_running("NXBTDaemon")
@privileged_only()
async def nxbt_connect_command(interaction: discord.Interaction):
    """Connect explicitly using Bluetooth."""
    await connect_controller(interaction, "nxbt")


@nxbt_group.command(name="disconnect")
@daemon_running("NXBTDaemon")
@nxbt_permission()
async def nxbt_disconnect_command(interaction: discord.Interaction):
    """Disconnect only the Bluetooth controller."""
    await disconnect_controller(interaction, "nxbt")


@cynx_group.command(name="connect")
@daemon_running("NXBTDaemon")
@privileged_only()
async def cynx_connect_command(interaction: discord.Interaction):
    """Connect explicitly using the discovered CyNX USB controller."""
    await connect_controller(interaction, "cynx")


@cynx_group.command(name="disconnect")
@daemon_running("NXBTDaemon")
@nxbt_permission()
async def cynx_disconnect_command(interaction: discord.Interaction):
    """Return to Change Grip/Order and disconnect CyNX USB."""
    await disconnect_controller(interaction, "cynx")


@cynx_group.command(name="status")
@daemon_running("CyNXDaemon")
@nxbt_permission()
async def cynx_status_command(interaction: discord.Interaction):
    """Show CyNX version, uptime, network, and wired-controller state."""
    await interaction.response.defer()
    daemon = interaction.client.dman.running_daemons["CyNXDaemon"]
    if daemon.ns.available:
        try:
            state = await cynx_request(interaction.client.dman, "status", timeout=30)
        except (OSError, CyNXError) as error:
            raise app_commands.CheckFailure(f"CyNX status failed: {error}") from error
    else:
        state = getattr(interaction.client.dman.uns, "cynx_status", {})
    embed = make_embed(
        "CyNX status",
        fields=[
            ("Network", "Connected" if daemon.ns.available else "Disconnected"),
            ("Version", state.get("version", "Unknown")),
            ("Pi uptime", f"{state.get('uptime', 0):.0f} seconds"),
            ("USB detected", str(bool(state.get("usb_detected")))),
            ("Controller spoofing", str(bool(state.get("spoofing")))),
            ("Switch connected", str(bool(state.get("switch_connected")))),
        ],
    )
    await interaction.followup.send(embed=embed)


async def cynx_lifecycle(interaction, command):
    await interaction.response.defer(ephemeral=True)
    try:
        await cynx_request(interaction.client.dman, command, timeout=30)
    except (OSError, CyNXError) as error:
        raise app_commands.CheckFailure(f"CyNX {command} failed: {error}") from error
    await interaction.followup.send(f"CyNX {command} requested.", ephemeral=True)


@cynx_group.command(name="reboot")
@daemon_running("CyNXDaemon")
@is_owner()
async def cynx_reboot_command(interaction: discord.Interaction):
    """Reboot the Pi."""
    await cynx_lifecycle(interaction, "reboot")


@cynx_group.command(name="restart")
@daemon_running("CyNXDaemon")
@is_owner()
async def cynx_restart_command(interaction: discord.Interaction):
    """Restart the cynx service on the Pi."""
    await cynx_lifecycle(interaction, "restart")


@app_commands.command()
@nxbt_permission()
@daemon_running("NXBTDaemon")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(
    action=[
        app_commands.Choice(name="A", value="A"),
        app_commands.Choice(name="B", value="B"),
        app_commands.Choice(name="X", value="X"),
        app_commands.Choice(name="Y", value="Y"),
        app_commands.Choice(name="L", value="L"),
        app_commands.Choice(name="R", value="R"),
        app_commands.Choice(name="ZL", value="ZL"),
        app_commands.Choice(name="ZR", value="ZR"),
        app_commands.Choice(name="LS", value="L_STICK_PRESS"),
        app_commands.Choice(name="RS", value="R_STICK_PRESS"),
        app_commands.Choice(name="Up", value="DPAD_UP"),
        app_commands.Choice(name="Down", value="DPAD_DOWN"),
        app_commands.Choice(name="Left", value="DPAD_LEFT"),
        app_commands.Choice(name="Right", value="DPAD_RIGHT"),
        app_commands.Choice(name="+", value="PLUS"),
        app_commands.Choice(name="-", value="MINUS"),
        app_commands.Choice(name="Home", value="HOME"),
        app_commands.Choice(name="Capture", value="CAPTURE"),
    ]
)
async def switch(interaction: discord.Interaction, action: app_commands.Choice[str]):
    """Queue a single controller-button press."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    nxbt_daemon = interaction.client.dman.running_daemons["NXBTDaemon"]
    if not nxbt_daemon.connected:
        await interaction.followup.send(
            "Not connected to Nintendo Switch. Use /connect to connect."
        )
        return
    macro = Macro(Input([getattr(nxbt.Buttons, action.value, None)]))
    await interaction.client.dman.request("NXBTDaemon", "queue", macro=str(macro))
    await interaction.client.dman.request("NXBTDaemon", "unpause")
    await interaction.followup.send("Input received.")


@app_commands.command()
@daemon_running("NXBTDaemon")
@app_commands.default_permissions(administrator=True)
@nonglobal_command()
@privileged_only()
async def use_channel_as_input(interaction: discord.Interaction):
    """Treat messages in the current channel as controller input."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    if interaction.channel_id is None or interaction.guild_id is None:
        await interaction.followup.send(
            "This command can only be used in a guild channel."
        )
        return

    OnMessage.units[f"nxbt_{interaction.guild_id}_{interaction.channel_id}"] = (
        OnMessage(
            _type="nxbt",
            action_type="nxbt",
            channel=interaction.channel,
            guild=interaction.guild,
            persist=False,
        )
    )
    await interaction.client.dman.request("NXBTDaemon", "unpause")

    await interaction.followup.send(
        "Now using this channel as input. Send button commands here."
    )


@app_commands.command()
@app_commands.default_permissions(administrator=True)
@nonglobal_command()
@is_owner()
@privileged_only()
async def stop_using_channel_as_input(interaction: discord.Interaction):
    """Stop treating messages in the current channel as controller input."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    onmessage_key = f"nxbt_{interaction.guild_id}_{interaction.channel_id}"
    if onmessage_key in OnMessage.units:
        del OnMessage.units[onmessage_key]
    await interaction.followup.send("Stopped accepting channel input.")


@app_commands.context_menu(name="Define Macro")
@app_commands.default_permissions(administrator=True)
@is_owner()
@nxbt_permission()
async def define_macro(interaction: discord.Interaction, message: discord.Message):
    """Define a macro from the selected message."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    content = message.content
    macro = await submit_macro(interaction.client.dman, content, force=True)
    if macro.name is None:
        await interaction.followup.send(
            "No macro name detected. Please include a name in the macro definition."
        )
        return
    await interaction.followup.send(f"Macro '{macro.name}' defined.")


@app_commands.context_menu(name="Queue Macro")
@nxbt_permission()
@daemon_running("NXBTDaemon")
@app_commands.default_permissions(administrator=True)
async def queue_macro_context(
    interaction: discord.Interaction, message: discord.Message
):
    """Queue a macro parsed from the selected message."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    nxbt_daemon = interaction.client.dman.running_daemons["NXBTDaemon"]
    content = message.content
    if not nxbt_daemon.connected:
        await interaction.followup.send(
            "Not connected to Nintendo Switch. Use /connect to connect."
        )
        return
    macro = await submit_macro(interaction.client.dman, content)
    await interaction.client.dman.request("NXBTDaemon", "queue", macro=str(macro))
    await interaction.followup.send("Macro Queued.")


@app_commands.command()
@nxbt_permission()
@daemon_running("NXBTDaemon")
@app_commands.default_permissions(administrator=True)
async def queue_macro(interaction: discord.Interaction, macro: str):
    """Queue a previously defined macro by name."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    nxbt_daemon = interaction.client.dman.running_daemons["NXBTDaemon"]
    if not nxbt_daemon.connected:
        await interaction.followup.send(
            "Not connected to Nintendo Switch. Use /connect to connect."
        )
        return
    macro_str = Macro._macro_tree.get(macro.lower(), None)
    if macro_str is None:
        await interaction.followup.send(f"No macro found with name '{macro}'.")
        return
    await interaction.client.dman.request("NXBTDaemon", "queue", macro=macro_str)
    await interaction.followup.send(f"Macro '{macro.lower()}' Queued.")


@app_commands.command()
@nxbt_permission()
async def get_macro(interaction: discord.Interaction, macro: str):
    """Display the stored definition for a named macro."""
    await interaction.response.defer()
    macro_str = Macro._macro_tree.get(macro.lower(), None)
    if macro_str is None:
        await interaction.followup.send(f"No macro found with name '{macro}'.")
        return
    embed = make_embed(f"Macro: {macro.lower()}", f"```\n{macro_str[:4080]}```")
    await interaction.followup.send(embed=embed)


@app_commands.command()
@app_commands.default_permissions(attach_files=True)
async def show(interaction: discord.Interaction):
    """Send the latest frame captured by the computer-vision daemon."""
    await interaction.response.defer()

    async with AsyncExitStack() as stack:
        try:
            preview = await interaction.client.dman.request(
                "CVDaemon", "preview", timeout=10
            )
            stream = await stack.enter_async_context(
                preview_file(interaction.client.dman, preview)
            )
            embed = discord.Embed.from_dict(preview["embed"])
        except (IPCError, OSError, ValueError, KeyError, TypeError):
            logger.exception("Could not retrieve the capture preview.")
            await interaction.followup.send(
                embed=error_embed("Capture preview is unavailable. Try again shortly."),
                ephemeral=True,
            )
            return
        png = discord.File(fp=stream, filename="frame.png")
        try:
            await interaction.followup.send(embed=embed, file=png)
        finally:
            png.close()


@app_commands.command()
@nxbt_permission()
@app_commands.default_permissions(administrator=True)
@daemon_running("NXBTDaemon")
async def pause(interaction: discord.Interaction):
    """Pause Nintendo Switch macro playback."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    await interaction.client.dman.request("NXBTDaemon", "pause")
    await interaction.followup.send("Macro Playback paused.")


@app_commands.command()
@nxbt_permission()
@app_commands.default_permissions(administrator=True)
@daemon_running("NXBTDaemon")
async def unpause(interaction: discord.Interaction):
    """Resume Nintendo Switch macro playback."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    await interaction.client.dman.request("NXBTDaemon", "unpause")
    await interaction.followup.send("Macro Playback resumed.")


@app_commands.command()
@nxbt_permission()
@app_commands.default_permissions(administrator=True)
@daemon_running("NXBTDaemon")
async def loop(interaction: discord.Interaction, value: bool):
    """Enable or disable repeating queued macro playback."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    await interaction.client.dman.request("NXBTDaemon", "set_loop", loop=value)
    await interaction.followup.send("Loop Behavior updated.")


@app_commands.command()
@nxbt_permission()
@app_commands.default_permissions(administrator=True)
@daemon_running("NXBTDaemon")
async def stop(interaction: discord.Interaction):
    """Stop macro playback and clear the playback queue."""
    await interaction.response.defer(thinking=False, ephemeral=True)
    await interaction.client.dman.request("NXBTDaemon", "stop", timeout=15)
    await interaction.followup.send("Macro Playback stopped, queue cleared.")


@app_commands.command()
@nxbt_permission()
@app_commands.default_permissions(administrator=True)
@daemon_running("NXBTDaemon")
async def macro_clear(interaction: discord.Interaction):
    """Clear the daemon's queued macros."""
    await interaction.response.defer()
    success = await interaction.client.dman.request(
        "NXBTDaemon", "clear_queue", timeout=45
    )
    if success:
        await interaction.followup.send("Macro queue cleared.")
    else:
        await interaction.followup.send("Error clearing queue.")


@get_macro.autocomplete("macro")
@queue_macro.autocomplete("macro")
async def macro_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest stored macro names matching the query."""
    choices = [
        app_commands.Choice(name=macro_name, value=macro_name)
        for macro_name in Macro._macro_tree.keys()
        if current.lower() in macro_name
    ]
    return choices[:10]


@app_commands.command()
@app_commands.default_permissions(administrator=True)
@is_owner()
async def set_hunt(
    interaction: discord.Interaction, hunt: str, self_encounter: bool = False
):
    """Set the active hunt and configure encounter logging and looping."""
    await interaction.response.defer()
    interaction.client.args.hunt = hunt
    await interaction.client.dman.request("CVDaemon", "set_hunt", hunt=hunt)
    if hunt:
        await interaction.client.dman.request("NXBTDaemon", "set_loop", loop=True)
        await interaction.client.dman.request(
            "CVDaemon", "set_self_encounter", self_encounter=self_encounter
        )
    await interaction.followup.send(
        f"Hunt set to '{hunt}'. Logging to `{encounter_log_name(hunt)}`."
    )


@app_commands.command()
@app_commands.default_permissions(administrator=True)
@is_owner()
async def clear_hunt(interaction: discord.Interaction):
    """Clear the active hunt from the bot and computer-vision daemon."""
    await interaction.response.defer()
    interaction.client.args.hunt = None
    await interaction.client.dman.request("CVDaemon", "set_hunt", hunt=None)
    await interaction.followup.send("Hunt cleared.")


__application__ = (
    connect,
    disconnect,
    nxbt_group,
    cynx_group,
    switch,
    use_channel_as_input,
    stop_using_channel_as_input,
    define_macro,
    get_macro,
    queue_macro,
    queue_macro_context,
    show,
    pause,
    unpause,
    stop,
    loop,
    macro_clear,
    set_hunt,
    clear_hunt,
)
