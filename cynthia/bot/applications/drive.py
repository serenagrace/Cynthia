"""Commands for uploading and downloading files through the configured drive."""

from typing import Optional

import discord
from discord import app_commands

from cynthia.utils.auth import drive_permission

drive = app_commands.Group(
    name="drive",
    description="Upload and download drive files.",
    default_permissions=discord.Permissions(administrator=True),
)


@drive.command(name="upload")
@drive_permission()
async def upload(
    interaction: discord.Interaction,
    filename: Optional[str],
    attachment: discord.Attachment,
) -> None:
    """Save an attachment to the configured drive."""
    await interaction.response.defer(ephemeral=True)
    if not interaction.client.drive.enabled:
        await interaction.followup.send("Drive path not configured.")
        return
    if filename is None:
        filename = attachment.filename
    save_path = interaction.client.drive.path(filename)
    try:
        await attachment.save(save_path)
        await interaction.followup.send(f"File uploaded to {save_path}.")
    except Exception as e:
        await interaction.followup.send(f"Failed to upload file: {e}")
    return


@app_commands.context_menu(name="Upload to Drive")
@drive_permission()
@app_commands.default_permissions(administrator=True)
async def upload_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    """Save a message's first attachment or text content to the drive."""
    await interaction.response.defer(ephemeral=True)
    if not interaction.client.drive.enabled:
        await interaction.followup.send("Drive path not configured.")
        return
    if not message.attachments:
        content = message.content
        save_path = f"message_{message.id}.txt"
        try:
            with interaction.client.drive.open(save_path, "w") as f:
                f.write(content)
            await interaction.followup.send(
                f"Message id {message.id} content saved to `{save_path}`."
            )
        except Exception as e:
            await interaction.followup.send(f"Failed to save message content: {e}")
        return
    attachment = message.attachments[0]
    save_path = interaction.client.drive.path(attachment.filename)
    await attachment.save(save_path)
    await interaction.followup.send(f"Attachment saved to {save_path.name}.")


@drive.command(name="download")
@drive_permission()
async def download(interaction: discord.Interaction, filename: str):
    """Send a file from the configured drive to the interaction."""
    await interaction.response.defer()
    if not interaction.client.drive.enabled:
        await interaction.followup.send("Drive path not configured.")
        return
    file_path = interaction.client.drive.path(filename)
    if not interaction.client.drive.exists(filename, is_file=True):
        await interaction.followup.send("Specified path is not a file.")
        return
    try:
        await interaction.followup.send(file=discord.File(file_path))
    except Exception as e:
        await interaction.followup.send(f"Failed to download file: {e}")


__application__ = [drive, upload_context_menu]
