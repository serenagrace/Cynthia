"""Owner-only commands for reading and editing runtime configuration."""

import asyncio
from collections.abc import Mapping

import discord
import yaml
from discord import app_commands

from cynthia.utils.auth import is_owner
from cynthia.utils.config import Config, canonical_key

config = app_commands.Group(
    name="config",
    description="Manage runtime configuration.",
    default_permissions=discord.Permissions(administrator=True),
)


def _redact(value, key="", sensitive=()):
    name = key.lower().split(".")[-1]
    if (
        key in sensitive
        or name
        in (
            "token",
            "tokens",
            "password",
            "secret",
            "passphrase",
            "credentials",
            "credential",
        )
        or name.endswith(
            ("_token", "_password", "_secret", "_passphrase", "_stream_key", "_api_key")
        )
        or name in ("stream_key", "api_key")
    ):
        return "[redacted]"
    if isinstance(value, dict):
        return {
            k: _redact(v, f"{key}.{k}" if key else str(k), sensitive)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v, key, sensitive) for v in value]
    return value


def _parse_value(value):
    """Accept YAML scalar, list and mapping values without object construction."""
    return yaml.safe_load(value)


async def _confirm_update(interaction):
    message = "Desired configuration updated (saved at shutdown)."
    reporter = getattr(interaction.client, "config_update_result", None)
    if not callable(reporter):
        await interaction.response.send_message(
            message
            + " Runtime application unavailable; restart for startup-only settings.",
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        async with asyncio.timeout(12):
            failures = await reporter()
    except Exception:
        failures = None
    if not isinstance(failures, Mapping):
        message += " Runtime application unavailable or timed out."
    elif failures:
        # Failure details may include credentials; only identify the affected workers.
        restart, unavailable = [], []
        for name, reason in failures.items():
            needs_restart = (
                str(reason)
                .lower()
                .startswith(
                    (
                        "restart required",
                        "restart needed",
                        "restart-needed",
                        "restart_required",
                    )
                )
            )
            (restart if needs_restart else unavailable).append(str(name))
        if restart:
            message += " Restart needed for: " + ", ".join(restart) + "."
        if unavailable:
            message += " Runtime application unavailable/rejected for: " + ", ".join(
                unavailable
            )
    else:
        message += " Daemon configuration acknowledged."
    message += " Startup-only settings require a restart."
    await interaction.followup.send(
        message[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
    )


@config.command(name="get")
@is_owner()
async def cget(interaction: discord.Interaction, key: str):
    """Show the current value for a configuration key."""
    value = interaction.client.config.get(key, discord.utils.MISSING)
    if value is discord.utils.MISSING:
        await interaction.response.send_message(
            f"Invalid key `{key}` not found in config.", ephemeral=True
        )
    else:
        config = interaction.client.config
        registry = config.registry if issubclass(type(config), Config) else {}
        path = canonical_key(key, registry)
        text = yaml.safe_dump(
            _redact(value, path, registry.get("sensitive_fields", ())), sort_keys=False
        ).strip()
        await interaction.response.send_message(
            text[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


@config.command(name="set")
@app_commands.rename(val="value")
@is_owner()
async def cset(
    interaction: discord.Interaction,
    key: str,
    val: str,
    force: bool = False,
):
    """Set a configuration value, optionally creating a missing key."""
    value = interaction.client.config.get(key, discord.utils.MISSING)
    if value is discord.utils.MISSING and not force:
        await interaction.response.send_message(
            f"Invalid key `{key}` not found in config.", ephemeral=True
        )
        return
    try:
        interaction.client.config.set(key, _parse_value(val))
    except (yaml.YAMLError, ValueError, TypeError):
        await interaction.response.send_message(
            "Invalid YAML configuration value.", ephemeral=True
        )
        return
    await _confirm_update(interaction)


@config.command(name="append")
@is_owner()
async def cappend(interaction: discord.Interaction, key: str, val: str):
    """Append a value to a configuration list."""
    value = interaction.client.config.get(key, discord.utils.MISSING)
    if value is discord.utils.MISSING:
        await interaction.response.send_message(
            f"Invalid key `{key}` not found in config.", ephemeral=True
        )
    elif not isinstance(value, list):
        await interaction.response.send_message(
            f"Config key `{key}` is not a list and cannot be appended to.",
            ephemeral=True,
        )
    else:
        try:
            interaction.client.config.append(key, _parse_value(val))
        except (yaml.YAMLError, ValueError, TypeError):
            await interaction.response.send_message(
                "Invalid YAML configuration value.", ephemeral=True
            )
            return
        await _confirm_update(interaction)


__application__ = [config]
