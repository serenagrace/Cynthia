"""Owner commands for daemon health, dependencies, and reloads."""

import asyncio

import discord
from discord import app_commands

from cynthia.utils.auth import is_owner
from cynthia.utils.embeds import make_embed

daemon = app_commands.Group(
    name="daemon", description="Inspect daemon health and dependencies."
)


def embed_pages(embeds):
    """Respect Discord's combined 6000-character and 10-embed message limits."""
    pages, page, size = [], [], 0
    for embed in embeds:
        if page and (len(page) == 10 or size + len(embed) > 6000):
            pages.append(page)
            page, size = [], 0
        page.append(embed)
        size += len(embed)
    if page:
        pages.append(page)
    return pages


def daemon_label(name, cls):
    """Use a plugin's display label without changing its daemon identifier."""
    label = getattr(cls, "DISPLAY_NAME", None)
    return label if isinstance(label, str) and label else name


def dependency_lines(loaded):
    """Show dependencies once, retaining shared edges and malformed-graph hints."""
    required = {
        dependency
        for cls in loaded.values()
        for dependency in getattr(cls, "REQUIRES", ())
    }
    roots = sorted(set(loaded) - required)
    lines, expanded = [], set()

    def visit(name, prefix="", branch="", ancestors=(), optional=False):
        label = daemon_label(name, loaded.get(name))
        if name not in loaded:
            lines.append(f"{prefix}{branch}{label} [missing]")
            return
        if name in ancestors:
            marker = "peer link" if optional else "cycle"
            lines.append(f"{prefix}{branch}{label} [{marker}]")
            return
        if name in expanded:
            lines.append(f"{prefix}{branch}{label} [shared]")
            return
        lines.append(f"{prefix}{branch}{label}")
        expanded.add(name)
        required_dependencies = set(getattr(loaded[name], "REQUIRES", ()))
        optional_dependencies = set(getattr(loaded[name], "OPTIONAL_PEERS", ()))
        dependencies = sorted(required_dependencies | optional_dependencies)
        child_prefix = prefix + ("   " if branch == "`- " else "|  " if branch else "")
        for index, dependency in enumerate(dependencies):
            optional = dependency not in required_dependencies
            start = len(lines)
            visit(
                dependency,
                child_prefix,
                "`- " if index == len(dependencies) - 1 else "|- ",
                (*ancestors, name),
                optional,
            )
            if optional:
                lines[start] += " [optional]"

    for root in roots:
        if root not in expanded:
            visit(root)
    for name in sorted(set(loaded) - expanded):
        if name not in expanded:
            visit(name)
    return lines


@daemon.command(name="loaded")
@is_owner()
async def loaded_daemons(interaction: discord.Interaction):
    """Show loaded daemons and their required-service dependency tree."""
    loaded = dict(interaction.client.dman.loaded_daemons.items())
    lines = dependency_lines(loaded)
    chunks, current = [], ""
    for line in lines:
        line = line[:300]
        if len(current) + len(line) + 1 > 3500:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current:
        chunks.append(current)
    embeds = [
        make_embed(
            "Loaded Daemons",
            f"**{len(loaded)} loaded** - peer services appear beneath their "
            f"dependent; optional links are labeled.\n```text\n{chunk.rstrip()}\n```",
        )
        for chunk in (chunks or ["No daemons are loaded.\n"])
    ]
    pages = embed_pages(embeds)
    await interaction.response.send_message(embeds=pages[0], ephemeral=True)
    for page in pages[1:]:
        await interaction.followup.send(embeds=page, ephemeral=True)


async def _daemon_health(dman, name, cls, instance):
    if instance is None or instance.process is None:
        return name, "Process: **Stopped**\nIPC: Not running"
    process = instance.process
    if not process.is_alive():
        return name, f"Process: **Exited** (code {process.exitcode})\nIPC: Not running"
    detail = f"Process: **Running** (PID {process.pid})"
    if not getattr(cls, "IPC_SERVICE", False):
        return name, f"{detail}\nIPC: Not supported"
    try:
        result = await dman.request(name, "status", timeout=2)
        if not isinstance(result, dict):
            result = {}
        states = []
        for key, value in result.items():
            if isinstance(value, bool):
                label = key.replace("_", " ").capitalize()
                states.append(f"{label}: {'Yes' if value else 'No'}")
        detail += "\nIPC: **Available**"
        for key in getattr(cls, "STATUS_FIELDS", ()):
            value = result.get(key)
            if isinstance(value, str):
                label = key.replace("_", " ").capitalize()
                states.append(f"{label}: {value[:100]}")
        if states:
            detail += "\n" + " | ".join(states)[:600]
    except Exception:
        detail += "\nIPC: **Unavailable** (probe failed or timed out)"
    return name, detail


@daemon.command(name="status")
@is_owner()
async def daemon_status(interaction: discord.Interaction):
    """Show process state and bounded IPC health checks for every daemon."""
    await interaction.response.defer(thinking=True, ephemeral=True)
    dman = interaction.client.dman
    loaded = dict(dman.loaded_daemons.items())
    running = dict(dman.running_daemons.items())
    names = sorted(set(loaded) | set(running))
    rows = await asyncio.gather(
        *(
            _daemon_health(
                dman, name, loaded.get(name, type(running.get(name))), running.get(name)
            )
            for name in names
        )
    )
    embeds = []
    for index in range(0, len(rows), 15):
        embed = make_embed(
            "Daemon Status",
            f"**{len(loaded)} loaded** - **{len(running)} managed**",
            fields=[
                (
                    daemon_label(name, loaded.get(name, type(running.get(name))))[:100],
                    detail,
                    False,
                )
                for name, detail in rows[index : index + 15]
            ],
        )
        embed.set_footer(
            text="IPC availability is separate from hardware and external-service health."
        )
        embeds.append(embed)
    if not embeds:
        embeds.append(make_embed("Daemon Status", "No daemons are loaded or running."))
    for page in embed_pages(embeds):
        await interaction.followup.send(embeds=page, ephemeral=True)


@daemon.command(name="reload")
@app_commands.describe(daemon="Daemon to reload")
@is_owner()
async def reload_daemon(interaction: discord.Interaction, daemon: str):
    """Reload a selected daemon and report errors to the owner."""
    if interaction.guild is not None:
        raise app_commands.CheckFailure("Use this command in a direct message.")
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        await interaction.client.dman.reload_daemon(daemon)
    except Exception as e:
        await interaction.followup.send(f"Failed to reload `{daemon}`: {e}")
        return
    await interaction.followup.send(f"Reloaded `{daemon}`.")


@reload_daemon.autocomplete("daemon")
async def reload_daemon_choices(interaction: discord.Interaction, current: str):
    return [
        app_commands.Choice(name=daemon_label(name, cls)[:100], value=name)
        for name, cls in interaction.client.dman.loaded_daemons.items()
        if getattr(cls, "RELOADABLE", False)
        and (
            current.casefold() in name.casefold()
            or current.casefold() in daemon_label(name, cls).casefold()
        )
    ][:25]


__application__ = [daemon]
