"""Commands and helpers for viewing and editing permission rules."""

import re
from typing import Union

import discord
from discord import app_commands

# Lists editable inside a guild, and which guild-level lists may edit them
GUILD_EDITORS = {
    "privileged": ("privileged", "admins", "owners"),
    "admins": ("admins", "owners"),
    "owners": ("owners",),
}

SCOPE_CHOICES = [
    app_commands.Choice(name="guild", value="guild"),
    app_commands.Choice(name="global", value="global"),
]

NO_PINGS = discord.AllowedMentions.none()

perms = app_commands.Group(name="perms", description="View and edit permission rules.")


async def reply(interaction: discord.Interaction, content=None, **kwargs):
    """Send an ephemeral reply without allowing mention notifications."""
    await interaction.response.send_message(
        content, ephemeral=True, allowed_mentions=NO_PINGS, **kwargs
    )


def can_edit(interaction: discord.Interaction, scope: str, perm: str) -> bool:
    """Return whether the user may edit the selected permission scope."""
    client = interaction.client
    if scope == "global":
        return str(interaction.user.id) == client.owner
    if perm in GUILD_EDITORS:
        return any(client.perms_check(interaction, perm=p) for p in GUILD_EDITORS[perm])
    # Other permissions and allowed_commands need a global owner.
    return client.permsloader.is_global(interaction.user.id, "owners")


def required_text(scope: str, perm: str) -> str:
    """Describe which permission is required to edit the selected scope."""
    if scope == "global":
        return "the bot owner"
    if perm in GUILD_EDITORS:
        return " or ".join(f"`{p}`" for p in GUILD_EDITORS[perm]) + " in this server"
    return "a global `owners`"


def resolve_context(interaction: discord.Interaction, scope: str):
    """Return the permissions context key to edit, or None if unavailable."""
    client = interaction.client
    if scope == "global":
        return "global"
    if interaction.guild_id is None:
        return None
    key, ctx = client.permsloader.ensure_guild(interaction.guild_id)
    # bot.perms is what gets written at shutdown, so keep it in step
    client.perms[key] = ctx
    return key


def persist(interaction: discord.Interaction):
    """Save the current permission mapping to its configured file."""
    interaction.client.permsloader.save(interaction.client.perms.dict())


def describe_entry(entry) -> str:
    """Format a permission entry as a user, role, guild, or denied target."""
    match = re.fullmatch(r"([+-]?)([urg]):(\w+)", str(entry))
    if match is None:
        return f"`{entry}`"
    sign, kind, uid = match.groups()
    if kind == "u":
        who = f"<@{uid}>"
    elif kind == "r":
        who = f"<@&{uid}>"
    else:
        who = "Entire server"
    return f"🚫 {who} (denied)" if sign == "-" else who


def field_text(lines: list[str]) -> str:
    """Join embed field lines within Discord's field-length limit."""
    if not lines:
        return "—"
    text = ""
    for idx, line in enumerate(lines):
        if len(text) + len(line) + 30 > 1024:
            return text + f"…and {len(lines) - idx} more"
        text += line + "\n"
    return text.strip()


def target_parts(target):
    """Return the permission kind and ID for a role or user target."""
    if isinstance(target, discord.Role):
        return "r", target.id
    return "u", target.id


@perms.command(name="view")
@app_commands.describe(scope="Which permissions to show (global is bot owner only)")
@app_commands.choices(scope=SCOPE_CHOICES)
async def perms_view(
    interaction: discord.Interaction, scope: app_commands.Choice[str] = None
):
    """Show global or current-server permission rules."""
    scope = scope.value if scope else "guild"
    client = interaction.client
    if scope == "global":
        if str(interaction.user.id) != client.owner:
            return await reply(
                interaction, "Only the bot owner can view global permissions."
            )
        title = "Global permissions"
    else:
        if interaction.guild is None:
            return await reply(
                interaction, "Use this in a server, or choose scope `global`."
            )
        title = f"Permissions for {interaction.guild.name}"
    context = resolve_context(interaction, scope)
    perms = client.perms[context]

    embed = discord.Embed(title=title, color=0xD700FF)
    for perm in perms:
        if perm == "allowed_commands":
            continue
        embed.add_field(
            name=perm,
            value=field_text([describe_entry(e) for e in perms[perm]]),
            inline=False,
        )
    embed.add_field(
        name="allowed commands",
        value=field_text([f"`/{c}`" for c in perms["allowed_commands"]]),
        inline=False,
    )
    if scope == "guild":
        embed.set_footer(text="Global permissions also apply in every server.")
    await reply(interaction, embed=embed)


@perms.command(name="grant")
@app_commands.describe(
    perm="Permission to grant",
    target="User or role to grant it to",
    deny="Explicitly deny instead of allow (deny overrides allow)",
    scope="Server (default) or global (bot owner only, users only)",
)
@app_commands.choices(scope=SCOPE_CHOICES)
async def perms_grant(
    interaction: discord.Interaction,
    perm: str,
    target: Union[discord.User, discord.Member, discord.Role],
    deny: bool = False,
    scope: app_commands.Choice[str] = None,
):
    """Grant or explicitly deny a permission for a user or role."""
    await edit_perm(
        interaction, getattr(perm, "value", perm), target, scope, grant=True, deny=deny
    )


@perms.command(name="revoke")
@app_commands.describe(
    perm="Permission to remove",
    target="User or role to remove it from",
    scope="Server (default) or global (bot owner only, users only)",
)
@app_commands.choices(scope=SCOPE_CHOICES)
async def perms_revoke(
    interaction: discord.Interaction,
    perm: str,
    target: Union[discord.User, discord.Member, discord.Role],
    scope: app_commands.Choice[str] = None,
):
    """Remove a user's or role's permission entry."""
    await edit_perm(
        interaction, getattr(perm, "value", perm), target, scope, grant=False
    )


async def edit_perm(interaction, perm, target, scope, *, grant, deny=False):
    """Validate and apply a permission edit, then persist the change."""
    scope = scope.value if scope else "guild"
    client = interaction.client
    kind, uid = target_parts(target)

    if not can_edit(interaction, scope, perm):
        return await reply(
            interaction,
            f"You need {required_text(scope, perm)} to edit `{perm}` permissions.",
        )
    if scope == "global" and kind == "r":
        return await reply(interaction, "Roles can't be used for global permissions.")
    if kind == "u" and str(uid) == client.owner:
        return await reply(interaction, "The bot owner's permissions can't be changed.")
    context = resolve_context(interaction, scope)
    if context is None:
        return await reply(
            interaction, "Use this in a server, or choose scope `global`."
        )

    loader = client.permsloader
    if perm == "allowed_commands" or perm not in client.perms[context]:
        return await reply(interaction, f"Unknown permission `{perm}`.")
    name = f"<@&{uid}>" if kind == "r" else f"<@{uid}>"
    where = "globally" if scope == "global" else "in this server"
    if grant:
        result = loader.grant(context, perm, kind, uid, allow=not deny)
        verb = "Denied" if deny else "Granted"
        message = (
            f"{name} already has that entry for `{perm}`."
            if result == "unchanged"
            else f"{verb} `{perm}` {'to' if not deny else 'for'} {name} {where}."
        )
    else:
        removed = loader.revoke(context, perm, kind, uid)
        message = (
            f"Removed {name} from `{perm}` {where}."
            if removed
            else f"{name} has no `{perm}` entry {where}."
        )
    try:
        persist(interaction)
    except OSError as e:
        message += f"\n⚠️ Applied, but saving perms.yaml failed: {e}"
    await reply(interaction, message)


async def permission_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest permissions available in the global context."""
    permissions = interaction.client.perms["global"]
    return [
        app_commands.Choice(name=name, value=name)
        for name in permissions
        if name != "allowed_commands" and current.lower() in name.lower()
    ][:25]


perms_grant.autocomplete("perm")(permission_autocomplete)
perms_revoke.autocomplete("perm")(permission_autocomplete)


def command_names(interaction: discord.Interaction) -> list[str]:
    """Return sorted names of commands registered in the bot's tree."""
    names = []

    def collect(command):
        names.append(getattr(command, "qualified_name", command.name))
        if isinstance(command, app_commands.Group):
            for child in command.commands:
                collect(child)

    for command in interaction.client.tree.get_commands():
        collect(command)
    return sorted(names)


def command_legacy_name(interaction, name):
    """Return a grouped command's previous permission name, when declared."""
    parts = name.split()
    if not parts:
        return None
    command = interaction.client.tree.get_command(parts[0])
    for part in parts[1:]:
        if not isinstance(command, app_commands.Group):
            return None
        command = command.get_command(part)
    return getattr(getattr(command, "callback", None), "__legacy_command_name__", None)


def command_legacy_names(interaction, name):
    legacy = command_legacy_name(interaction, name)
    if isinstance(legacy, str):
        return (legacy,)
    return legacy or ()


async def allow_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest commands not yet allowed in the selected scope."""
    scope = getattr(interaction.namespace, "scope", None) or "guild"
    if scope == "guild" and interaction.guild_id is None:
        return []
    key = "global" if scope == "global" else resolve_context(interaction, scope)
    current_list = interaction.client.perms[key]["allowed_commands"]
    return [
        app_commands.Choice(name=n, value=n)
        for n in command_names(interaction)
        if current.lower().lstrip("/") in n
        and n not in current_list
        and not any(
            legacy in current_list for legacy in command_legacy_names(interaction, n)
        )
    ][:25]


async def disallow_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest commands currently allowed in the selected scope."""
    scope = getattr(interaction.namespace, "scope", None) or "guild"
    if scope == "guild" and interaction.guild_id is None:
        return []
    key = "global" if scope == "global" else resolve_context(interaction, scope)
    current_list = interaction.client.perms[key]["allowed_commands"]
    names = set(current_list)
    names.update(
        name
        for name in command_names(interaction)
        if any(
            legacy in current_list for legacy in command_legacy_names(interaction, name)
        )
    )
    return [
        app_commands.Choice(name=n, value=n)
        for n in sorted(names)
        if current.lower().lstrip("/") in n
    ][:25]


@perms.command(name="allow")
@app_commands.describe(
    command="Command to allow",
    scope="Server (default) or global (bot owner only)",
)
@app_commands.choices(scope=SCOPE_CHOICES)
async def command_allow(
    interaction: discord.Interaction,
    command: str,
    scope: app_commands.Choice[str] = None,
):
    """Allow a registered command in the selected permission scope."""
    await edit_command(interaction, command, scope, allow=True)


@perms.command(name="disallow")
@app_commands.describe(
    command="Command to disallow",
    scope="Server (default) or global (bot owner only)",
)
@app_commands.choices(scope=SCOPE_CHOICES)
async def command_disallow(
    interaction: discord.Interaction,
    command: str,
    scope: app_commands.Choice[str] = None,
):
    """Remove a command allowance from the selected permission scope."""
    await edit_command(interaction, command, scope, allow=False)


command_allow.autocomplete("command")(allow_autocomplete)
command_disallow.autocomplete("command")(disallow_autocomplete)


async def edit_command(interaction, command, scope, *, allow):
    """Validate and apply a command allowance change, then persist it."""
    scope = scope.value if scope else "guild"
    command = command.strip().lstrip("/")

    if not can_edit(interaction, scope, "allowed_commands"):
        return await reply(
            interaction,
            f"You need {required_text(scope, 'allowed_commands')} to edit allowed commands.",
        )
    context = resolve_context(interaction, scope)
    if context is None:
        return await reply(
            interaction, "Use this in a server, or choose scope `global`."
        )
    parts = command.split()
    registered = interaction.client.tree.get_command(parts[0]) if parts else None
    for part in parts[1:]:
        registered = (
            registered.get_command(part)
            if isinstance(registered, app_commands.Group)
            else None
        )
    if allow and registered is None:
        return await reply(interaction, f"No command named `/{command}` exists.")

    loader = interaction.client.permsloader
    where = "globally" if scope == "global" else "in this server"
    if allow:
        changed = loader.allow_command(context, command)
        message = (
            f"`/{command}` is now allowed {where}."
            if changed
            else f"`/{command}` is already allowed {where}."
        )
    else:
        changed = loader.disallow_command(context, command)
        for legacy in command_legacy_names(interaction, command):
            changed = loader.disallow_command(context, legacy) or changed
        message = (
            f"`/{command}` is no longer allowed {where}."
            if changed
            else f"`/{command}` wasn't in the allowed list {where}."
        )
    try:
        persist(interaction)
    except OSError as e:
        message += f"\n⚠️ Applied, but saving perms.yaml failed: {e}"
    await reply(interaction, message)


__application__ = [perms]
