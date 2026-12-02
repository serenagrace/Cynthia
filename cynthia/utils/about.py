"""Build the bot's shared about and startup embed."""

import discord

GITHUB_URL = "https://github.com/serenagrace/cynthia"


def plugin_version_lines(client):
    """Describe configured plugins without presenting failed plugins as loaded."""
    manager = getattr(client, "plugins", None)
    if manager is None:
        return []
    active = manager.active
    disabled = manager.disabled
    names = sorted(set(manager.configured) | set(active) | set(disabled))
    lines = []
    for name in names:
        if name in active:
            lines.append(f"{name}: {active[name].version}")
        elif name in disabled and disabled[name].version:
            lines.append(f"{name}: {disabled[name].version} (disabled)")
        else:
            lines.append(f"{name}: not loaded")
    return lines


def build_about_embed(client, errors=None):
    """Return the shared about embed with startup metadata and load results."""
    errors = errors or []
    embed = discord.Embed(
        title=f"Cynthia ({client.app_meta.version})",
        description=f"View my [GitHub]({GITHUB_URL})",
        color=0xD700FF,
    )
    embed.set_author(
        name=client.user.name,
        icon_url=client.user.display_avatar.url,
    )
    embed.add_field(name="Launch Time:", value=f"{client.app_meta.run_timestamp}")
    embed.set_footer(
        text=f"#{client.app_meta.git_hash} {client.app_meta.git_timestamp}"
    )
    if client.loaded_command_count:
        embed.add_field(
            name="Loaded Commands:",
            value=f"{client.loaded_command_count} from {'⚠️' if len(client.tree.loaded_modules) != len(client.tree.modules) else ''}({len(client.tree.loaded_modules)}/{len(client.tree.modules)}) modules",
        )
    if client.loaded_cog_count:
        embed.add_field(
            name="Loaded Cogs:",
            value=f"{client.loaded_cog_count} from {'⚠️' if client.loaded_cog_count != len(client.discovered_cogs) else ''}({client.loaded_cog_count}/{len(client.discovered_cogs)}) modules",
        )
    plugins = "\n".join(plugin_version_lines(client))
    if plugins:
        if len(plugins) > 1024:
            plugins = plugins[:990] + "\n... see /plugin_versions"
        embed.add_field(name="Plugins:", value=plugins, inline=False)
    if errors:
        embed.add_field(
            name="Errors:",
            value="-" + "\n-".join(errors[:3]) + ("\n..." if len(errors) > 3 else ""),
        )
    return embed
