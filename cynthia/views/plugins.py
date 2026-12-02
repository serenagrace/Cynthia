"""Owner-only approval of plugin updates, staged until the next process start."""

import asyncio
import logging

import discord

from cynthia.plugins import PluginError
from cynthia.utils.embeds import error_embed, make_embed

logger = logging.getLogger(__name__)


class PluginUpdates(discord.ui.View):
    """Offer bounded, nonpersistent buttons that never install code in-process."""

    def __init__(self, manager, owner, offers):
        super().__init__(timeout=900)
        self.manager = manager
        self.owner = str(owner)
        self.busy = set()
        for name, commit in offers:
            button = discord.ui.Button(label=f"Stage {name}"[:80])

            async def clicked(interaction, name=name, commit=commit, button=button):
                await self.stage(interaction, name, commit, button)

            button.callback = clicked
            self.add_item(button)

    async def interaction_check(self, interaction):
        if str(interaction.user.id) == self.owner:
            return True
        await interaction.response.send_message(
            "Only the bot owner can update plugins.", ephemeral=True
        )
        return False

    async def stage(self, interaction, name, commit, button):
        """Acknowledge first, then fetch and save approval off the event loop."""
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if name in self.busy or button.disabled:
            await interaction.followup.send(
                "This update is already being staged.", ephemeral=True
            )
            return
        self.busy.add(name)
        try:
            await asyncio.to_thread(self.manager.stage_update, name, commit)
        except PluginError as error:
            await interaction.followup.send(embed=error_embed(error), ephemeral=True)
        except Exception:
            logger.exception("Could not stage plugin %s.", name)
            await interaction.followup.send(
                embed=error_embed("Could not stage the update. Check the bot logs."),
                ephemeral=True,
            )
        else:
            button.disabled = True
            await interaction.followup.send(
                f"Update for {name} staged. Restart Cynthia to install and activate it.",
                ephemeral=True,
            )
            if interaction.message is not None:
                try:
                    await interaction.message.edit(view=self)
                except discord.HTTPException:
                    logger.warning("Could not refresh plugin update buttons.")
        finally:
            self.busy.discard(name)


async def report_plugins(bot):
    """DM plugin errors and update offers once after Discord becomes ready."""
    manager = bot.plugins
    if not manager.errors and not manager.updates:
        return
    try:
        owner = await bot.fetch_user(int(bot.owner))
        if manager.errors:
            lines = [f"**{name}**: {reason}" for name, reason in manager.errors.items()]
            for offset in range(0, len(lines), 10):
                await owner.send(
                    embed=error_embed(
                        "\n".join(lines[offset : offset + 10])[:4000],
                        title="Plugin loading errors",
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        offers = [
            (name, commit)
            for name, commit in manager.updates.items()
            if name in manager.active
        ]
        for offset in range(0, len(offers), 20):
            batch = offers[offset : offset + 20]
            description = "\n".join(
                f"**{name}**: `{commit[:12]}`" for name, commit in batch
            )
            await owner.send(
                embed=make_embed(
                    "Plugin updates available",
                    description
                    + "\n\nApproval stages the update only. Restart to install it.",
                ),
                view=PluginUpdates(manager, bot.owner, batch),
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except Exception:
        logger.exception("Could not deliver the plugin startup report.")
