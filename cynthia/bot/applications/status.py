"""Commands and helpers for checking service and host status."""

import asyncio
import logging

import discord
from discord import app_commands

from cynthia.plugins import PluginError
from cynthia.utils.about import build_about_embed
from cynthia.utils.auth import OwnerGroup, is_owner, nonglobal_command
from cynthia.utils.embeds import error_embed, make_embed
from cynthia.views.plugins import clear_plugin_notices, report_plugins

# Pinged when STATUS_HOSTS is not set in .env
DEFAULT_HOSTS = ["discord.com", "github.com", "google.com"]
logger = logging.getLogger(__name__)
plugin = OwnerGroup(name="plugin", description="Manage plugins for the next restart.")
status_group = OwnerGroup(name="status", description="View and set bot status.")
loaded = app_commands.Group(name="loaded", description="List loaded components.")


@app_commands.command()
async def about(interaction: discord.Interaction):
    """Show the bot's version and startup information."""
    await interaction.response.send_message(embed=build_about_embed(interaction.client))


def _plugin_commit(repository, commit):
    if not commit:
        return "unavailable"
    short = f"`{commit[:12]}`"
    return f"[{short}]({repository}/commit/{commit})" if repository else short


def _plugin_release_age(timestamp):
    return f"<t:{int(timestamp)}:R>" if timestamp else "unavailable"


def _plugin_details(manager, name):
    configured = manager.configured.get(name)
    active = manager.active.get(name)
    receipt = getattr(manager, "_state", {}).get(name, {})
    pending = receipt.get("pending")
    candidate = manager.updates.get(name)
    repository = (
        (getattr(configured, "repository", "") or getattr(active, "repository", ""))
        .rstrip("/")
        .removesuffix(".git")
    )
    if repository and "://" not in repository:
        repository = f"https://github.com/{repository}"
    lines = [
        f"**{name}**",
        f"Configured version: {getattr(configured, 'version', '') or 'unknown'}",
        f"Active version: {active.version if active else 'not loaded'}",
        f"Setting: {'enabled' if manager.is_enabled(name) else 'disabled'} "
        "(applied on restart)",
        f"Staged: {'yes' if pending else 'no'}",
        f"Installed commit: {_plugin_commit(repository, receipt.get('commit'))}",
        "Installed release published: "
        + _plugin_release_age(receipt.get("released_at")),
    ]
    if candidate:
        lines.extend(
            [
                f"Available release: {getattr(manager, 'releases', {}).get(name) or 'unknown'}",
                f"Available commit: {_plugin_commit(repository, candidate)}",
                "Available release published: "
                + _plugin_release_age(getattr(manager, "release_times", {}).get(name)),
            ]
        )
    else:
        lines.append("Available release: none")
    if repository:
        lines.append(f"Repository: [{repository}]({repository})")
    return "\n".join(lines)


async def _plugin_pages(interaction, title, text):
    pages, page = [], ""
    for block in text.split("\n\n"):
        if page and len(page) + len(block) + 2 > 4000:
            pages.append(page)
            page = ""
        page = f"{page}\n\n{block}" if page else block
    if page:
        pages.append(page)
    for page in pages:
        for offset in range(0, len(page), 4000):
            await interaction.followup.send(
                embed=make_embed(title, page[offset : offset + 4000]),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


@plugin.command(name="list")
@is_owner()
async def plugin_list(interaction: discord.Interaction):
    """List plugin versions, settings, and staged changes."""
    await interaction.response.defer(ephemeral=True)
    manager = getattr(interaction.client, "plugins", None)
    if manager is None:
        await _plugin_pages(interaction, "Plugins", "No plugins configured.")
        return
    names = sorted(set(manager.configured) | set(manager.active) | set(manager.updates))
    await _plugin_pages(
        interaction,
        "Plugins",
        "\n\n".join(_plugin_details(manager, name) for name in names)
        or "No plugins configured.",
    )


@plugin.command(name="info")
@is_owner()
async def plugin_info(interaction: discord.Interaction, plugin: str):
    """Show one plugin's versions, repository, settings, and pending changes."""
    await interaction.response.defer(ephemeral=True)
    manager = interaction.client.plugins
    if plugin not in set(manager.configured) | set(manager.active) | set(
        manager.updates
    ):
        await _plugin_pages(interaction, "Plugin", f"Unknown plugin: {plugin}")
        return
    await _plugin_pages(interaction, "Plugin", _plugin_details(manager, plugin))


async def _plugin_action(interaction, action, *args):
    """Defer before running blocking manager operations."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await asyncio.to_thread(action, *args)
    except PluginError as error:
        await interaction.followup.send(
            embed=error_embed(error),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception:
        logger.exception("Could not manage plugins.")
        await interaction.followup.send(
            embed=error_embed("Plugin operation failed. Check the bot logs."),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        return result if result is not None else True
    return False


@plugin.command(name="add")
@is_owner()
async def plugin_add(interaction: discord.Interaction, repository: str):
    """Validate and configure a GitHub plugin without installing or loading it."""
    manager = interaction.client.plugins
    added = await _plugin_action(interaction, manager.add, repository)
    if not added:
        return
    await _plugin_pages(
        interaction,
        "Plugin added",
        f"Added **{added.name}** to the plugin configuration. "
        "No code was installed or activated.\n\n"
        + _plugin_details(manager, added.name)
        + "\n\nTrust warning: plugins execute arbitrary code. "
        "Static validation is NOT a security audit. "
        "Only stage plugins from repositories you trust.",
    )
    await report_plugins(
        interaction.client, startup=False, force=True, interaction=interaction
    )


@plugin.command(name="updates")
@is_owner()
async def plugin_refresh(interaction: discord.Interaction):
    """Check release candidates and offer staging controls without installing."""
    if await _plugin_action(interaction, interaction.client.plugins.poll):
        await report_plugins(
            interaction.client,
            startup=False,
            force=True,
            interaction=interaction,
            include_update_errors=True,
        )


@plugin.command(name="clean")
@is_owner()
async def plugin_clean(interaction: discord.Interaction):
    """Queue managed repository cleanup at exit and pinned reinstalls next start."""
    queued = await _plugin_action(interaction, interaction.client.plugins.clean)
    if queued is False:
        return
    await interaction.followup.send(
        f"Queued {queued} managed plugin repositories for cleanup at exit. "
        "Configuration, secrets, data, and deployed files are untouched. "
        "On the next start or restart, Cynthia reinstalls the same pinned commits, "
        "unless you explicitly staged an update. Nothing is removed while live.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@plugin.command(name="update")
@is_owner()
async def plugin_update(interaction: discord.Interaction, plugin: str):
    """Stage an available plugin release for installation at restart."""
    manager = interaction.client.plugins

    def stage():
        commit = manager.updates.get(plugin)
        if commit is None:
            if plugin in getattr(manager, "_poll_errors", {}):
                raise PluginError(
                    "The update check failed for this plugin. "
                    "Running plugins are unchanged. Retry /plugin updates."
                )
            raise PluginError("No available release. Run /plugin updates first.")
        manager.stage_update(plugin, commit)
        return commit

    commit = await _plugin_action(interaction, stage)
    if commit:
        await clear_plugin_notices(
            getattr(interaction.client, "_update_notice_views", ()), [(plugin, commit)]
        )
        await interaction.followup.send(
            f"{plugin} staged. Restart Cynthia to install and activate it.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def _plugin_enabled(interaction, name, enabled):
    if await _plugin_action(
        interaction, interaction.client.plugins.set_enabled, name, enabled
    ):
        await interaction.followup.send(
            f"{name} {'enabled' if enabled else 'disabled'} for the next restart. "
            "The running plugin set is unchanged.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


@plugin.command(name="enable")
@is_owner()
async def plugin_enable(interaction: discord.Interaction, plugin: str):
    """Enable a plugin at the next restart; do not load it now."""
    await _plugin_enabled(interaction, plugin, True)


@plugin.command(name="disable")
@is_owner()
async def plugin_disable(interaction: discord.Interaction, plugin: str):
    """Disable a plugin at the next restart; do not unload it now."""
    await _plugin_enabled(interaction, plugin, False)


@plugin.command(name="unstage")
@is_owner()
async def plugin_unstage(interaction: discord.Interaction, name: str):
    """Cancel a staged plugin update."""
    if await _plugin_action(
        interaction, interaction.client.plugins.unstage_update, name
    ):
        await interaction.followup.send(
            f"Update for {name} unstaged.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def ping_status(host: str) -> list:
    """Ping a host and return a status record for the result."""
    # Adding a timeout here is the best way to prevent 'hanging'
    proc = await asyncio.create_subprocess_exec(
        "ping",
        "-c",
        "4",
        "-W",
        "0.33",
        host,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    status_code = proc.returncode
    return {
        "service": f"ping {host}",
        "color": "green" if status_code == 0 else "red",
        "code": status_code,
        "msg": "reachable" if status_code == 0 else "unreachable",
    }


async def systemctl_status(service: str) -> list:
    """Check whether a systemd service is active and return its status."""
    proc = await asyncio.create_subprocess_exec(
        "systemctl",
        "is-active",
        service,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    status_code = proc.returncode
    msg = "active" if status_code == 0 else "inactive"
    return {
        "service": service,
        "color": "green" if status_code == 0 else "red",
        "code": status_code,
        "msg": msg,
    }


async def bool_status(name: str, value: bool):
    """Convert a boolean value into a standard status record."""
    return {
        "service": name,
        "color": "green" if value else "red",
        "code": 0 if value else 1,
        "msg": "True" if value else "False",
    }


async def gather_results(client):
    """Collect configured service, host, and drive status records."""
    tasks = [
        *(systemctl_status(service) for service in client.config.status_services),
        *(ping_status(host) for host in client.status_hosts or DEFAULT_HOSTS),
        bool_status("Drive Available", client.logging_enabled),
    ]

    results = []
    # Process results as soon as they finish
    for task in asyncio.as_completed(tasks):
        result = await task
        results.append(result)

    return results


@status_group.command(name="show")
@is_owner()
async def status(interaction: discord.Interaction):
    """Show service health results to the bot owner."""
    await interaction.response.defer()
    final_statuses = await gather_results(interaction.client)
    description = "\n".join(
        [f":{status['color']}_circle: {status['service']}" for status in final_statuses]
    )
    embed = discord.Embed(
        title="Service Status",
        description=description,
        color=0xD700FF,
    )
    await interaction.followup.send(embed=embed)


@loaded.command(name="modules")
@nonglobal_command("loaded_modules")
@app_commands.checks.has_permissions(administrator=True)
async def loaded_modules(interaction: discord.Interaction):
    """List application modules loaded by the command tree."""
    await interaction.client.messenger.send_list(
        interaction,
        f"Loaded ({len(interaction.client.tree.loaded_modules)}/{len(interaction.client.tree.modules)}) Modules:",
        interaction.client.tree.loaded_modules,
    )


@loaded.command(name="commands")
@nonglobal_command("loaded_commands")
@app_commands.checks.has_permissions(administrator=True)
async def loaded_commands(interaction: discord.Interaction):
    """List application commands loaded by the command tree."""
    await interaction.client.messenger.send_list(
        interaction,
        f"Loaded {len(interaction.client.tree.loaded_commands)} Commands:",
        interaction.client.tree.loaded_commands,
    )


@status_group.command(name="set")
@is_owner()
async def set_status(
    interaction: discord.Interaction,
    description: app_commands.Range[str, 1, 128],
    time: bool = True,
):
    """Set the bot's Discord status."""
    start = discord.utils.utcnow() if time else None
    interaction.client.status_authority.set_manual(description, start)
    await interaction.response.send_message("Bot status updated.", ephemeral=True)


@status_group.command(name="clear")
@is_owner()
async def clear_status(interaction: discord.Interaction):
    """Clear the bot's Discord status."""
    interaction.client.status_authority.set_manual(None)
    await interaction.response.send_message("Bot status cleared.", ephemeral=True)


@loaded.command(name="plugins")
@is_owner()
async def loaded_plugins(interaction: discord.Interaction):
    """List active plugins."""
    names = sorted(getattr(interaction.client.plugins, "active", {}))
    await interaction.client.messenger.send_list(
        interaction, f"Loaded {len(names)} Plugins:", names
    )


@loaded.command(name="cogs")
@is_owner()
async def loaded_cogs(interaction: discord.Interaction):
    """List loaded cogs."""
    names = sorted(interaction.client.cogs)
    await interaction.client.messenger.send_list(
        interaction, f"Loaded {len(names)} Cogs:", names
    )


@loaded.command(name="daemons")
@is_owner()
async def loaded_daemons(interaction: discord.Interaction):
    """Show loaded daemons and their dependency tree."""
    from .daemons import loaded_daemons as daemon_command

    await daemon_command.callback(interaction)


__application__ = [
    about,
    plugin,
    status_group,
    loaded,
]
