"""Owner-only approval of plugin updates, staged until the next process start."""

import asyncio
import logging

import discord

from cynthia.plugins import PluginError
from cynthia.utils.embeds import error_embed, make_embed

logger = logging.getLogger(__name__)


class PluginUpdates(discord.ui.View):
    """Offer bounded, nonpersistent buttons that never install code in-process."""

    def __init__(self, manager, owner, offers, *, all_offers=(), busy=None, views=None):
        super().__init__(timeout=900)
        self.manager = manager
        self.owner = str(owner)
        self.busy = busy if busy is not None else set()
        self.views = views if views is not None else [self]
        self.message = None
        self.buttons = {}
        for name, commit in offers:
            button = discord.ui.Button(label=f"Stage {name}"[:80])

            async def clicked(interaction, name=name, commit=commit, button=button):
                await self.stage(interaction, name, commit, button)

            button.callback = clicked
            self.add_item(button)
            self.buttons[name] = button
        if all_offers:
            button = discord.ui.Button(
                label="Stage all", style=discord.ButtonStyle.primary
            )

            async def clicked_all(interaction):
                await self.stage_all(interaction, all_offers, button)

            button.callback = clicked_all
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

    async def stage_all(self, interaction, offers, button):
        """Stage each still-current offer independently and report partial failures."""
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        current = [
            (name, commit)
            for name, commit in offers
            if self.manager.updates.get(name) == commit
        ]
        available = [
            (name, commit) for name, commit in current if name not in self.busy
        ]
        skipped = [name for name, _ in current if name in self.busy]
        self.busy.update(name for name, _ in available)
        staged, failed = [], []
        try:
            for name, commit in available:
                try:
                    await asyncio.to_thread(self.manager.stage_update, name, commit)
                except PluginError as error:
                    failed.append(f"{name}: {error}")
                except Exception:
                    logger.exception("Could not stage plugin %s.", name)
                    failed.append(f"{name}: unexpected error; check the bot logs")
                else:
                    staged.append(name)
                    for view in self.views:
                        if name in view.buttons:
                            view.buttons[name].disabled = True
        finally:
            self.busy.difference_update(name for name, _ in available)
        remaining = any(
            self.manager.updates.get(name) == commit for name, commit in offers
        )
        button.disabled = not remaining
        parts = []
        if staged:
            parts.append("Staged: " + ", ".join(staged) + ". Restart to install.")
        if failed:
            parts.append("Failed: " + "; ".join(failed))
        if skipped:
            parts.append("Already staging: " + ", ".join(skipped))
        await interaction.followup.send(
            ("\n".join(parts) or "No updates remain to stage.")[:1900],
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        for view in self.views:
            message = view.message or (interaction.message if view is self else None)
            if message is not None:
                try:
                    await message.edit(view=view)
                except discord.HTTPException:
                    logger.warning("Could not refresh plugin update buttons.")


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
        views, busy = [], set()
        for offset in range(0, len(offers), 20):
            batch = offers[offset : offset + 20]
            description = "\n".join(
                f"**{name}**: `{commit[:12]}`" for name, commit in batch
            )
            view = PluginUpdates(
                manager,
                bot.owner,
                batch,
                all_offers=offers if offset == 0 else (),
                busy=busy,
                views=views,
            )
            views.append(view)
            view.message = await owner.send(
                embed=make_embed(
                    "Plugin updates available",
                    description
                    + "\n\nApproval stages the update only. Restart to install it.",
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except Exception:
        logger.exception("Could not deliver the plugin startup report.")
