"""Administrative test command for verification."""

import discord
from discord import app_commands

from cynthia.utils.auth import is_owner, nonglobal_command


@app_commands.command()
@app_commands.default_permissions(administrator=True)
@is_owner()
@nonglobal_command()
async def verify(interaction: discord.Interaction, code: app_commands.Range[str, 6, 6]):
    """Check an OTP code and return whether verification succeeded."""
    await interaction.response.send_message(
        interaction.client.verify(code), ephemeral=True
    )


__application__ = []
