"""Owner-only approval of plugin updates, staged until the next process start."""

import asyncio
import logging
import weakref

import discord

from cynthia.plugins import PluginError
from cynthia.utils.embeds import error_embed, make_embed

logger = logging.getLogger(__name__)
PLUGIN_POLL_SECONDS = 15 * 60


class PluginUpdates(discord.ui.View):
    """Offer bounded, nonpersistent buttons that never install code in-process."""

    def __init__(
        self,
        manager,
        owner,
        offers,
        *,
        all_offers=(),
        busy=None,
        views=None,
        registry=None,
    ):
        super().__init__(timeout=900)
        self.manager = manager
        self.owner = str(owner)
        self.busy = busy if busy is not None else set()
        self.views = views if views is not None else [self]
        self.registry = registry
        self.offers = dict(offers)
        self.all_offers = dict(all_offers)
        self.message = None
        self.buttons = {}
        self.all_button = None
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
            self.all_button = button

    async def interaction_check(self, interaction):
        if str(interaction.user.id) == self.owner:
            return True
        await interaction.response.send_message(
            "Only the bot owner can update plugins.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def stage(self, interaction, name, commit, button):
        """Acknowledge first, then fetch and save approval off the event loop."""
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if name in self.busy or button.disabled:
            await interaction.followup.send(
                "This update is already being staged.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self.busy.add(name)
        try:
            await asyncio.to_thread(self.manager.stage_update, name, commit)
        except PluginError as error:
            await interaction.followup.send(
                embed=error_embed(error),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            logger.exception("Could not stage plugin %s.", name)
            await interaction.followup.send(
                embed=error_embed("Could not stage the update. Check the bot logs."),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await clear_plugin_notices(
                self.registry if self.registry is not None else self.views,
                [(name, commit)],
                interaction=interaction,
                source=self,
            )
            await interaction.followup.send(
                f"Update for {name} staged. Restart Cynthia to install and activate it.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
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
        finally:
            self.busy.difference_update(name for name, _ in available)
        await clear_plugin_notices(
            self.registry if self.registry is not None else self.views,
            [(name, commit) for name, commit in available if name in staged],
            interaction=interaction,
            source=self,
        )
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


async def clear_plugin_notices(views, staged, *, interaction=None, source=None):
    for view in list(views):
        if isinstance(view, CoreUpdate):
            continue
        changed = False
        for name, commit in staged:
            if view.offers.get(name) == commit:
                del view.offers[name]
                button = view.buttons[name]
                button.disabled = True
                view.remove_item(button)
                changed = True
            if view.all_offers.get(name) == commit:
                del view.all_offers[name]
                changed = True
        if not changed:
            continue
        if view.all_button is not None and not view.all_offers:
            view.all_button.disabled = True
            view.remove_item(view.all_button)
        message = view.message or (
            interaction.message if interaction is not None and view is source else None
        )
        if message is None:
            continue
        try:
            if not view.offers and not view.all_offers:
                await message.delete()
                view.stop()
            else:
                description = (
                    "\n".join(
                        f"**{name}**: `{commit[:12]}`"
                        for name, commit in view.offers.items()
                    )
                    or "Additional updates are listed in other notices."
                )
                await message.edit(
                    embed=make_embed(
                        "Plugin updates available",
                        description
                        + "\n\nApproval stages the update only. Restart to install it.",
                    ),
                    view=view,
                )
        except discord.NotFound:
            view.stop()
        except discord.HTTPException:
            logger.warning("Could not clear a plugin update notice.")


class CoreUpdate(PluginUpdates):
    """Stage core independently of the plugin Stage all action."""

    def __init__(self, manager, owner, commit, *, registry=None):
        super().__init__(manager, owner, (), registry=registry)
        self.commit = commit
        self.staging = False
        button = discord.ui.Button(
            label="Stage core", style=discord.ButtonStyle.primary
        )
        button.callback = self.stage_core
        self.add_item(button)

    async def stage_core(self, interaction):
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        button = self.children[0]
        if self.staging or button.disabled:
            await interaction.followup.send(
                "This core update is already being staged.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self.staging = True
        try:
            await asyncio.to_thread(self.manager.stage_core_update, self.commit)
        except PluginError as error:
            await interaction.followup.send(
                embed=error_embed(error),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            logger.exception("Could not stage the Cynthia core update.")
            await interaction.followup.send(
                embed=error_embed("Could not stage core. Check the bot logs."),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            button.disabled = True
            for view in list(
                self.registry if self.registry is not None else self.views
            ):
                if not isinstance(view, CoreUpdate) or view.commit != self.commit:
                    continue
                view.children[0].disabled = True
                message = view.message or (
                    interaction.message if view is self else None
                )
                if message is not None:
                    try:
                        await message.delete()
                        view.stop()
                    except discord.NotFound:
                        view.stop()
                    except discord.HTTPException:
                        logger.warning("Could not clear a core update notice.")
            await interaction.followup.send(
                "Cynthia core update staged. Restart Cynthia to install it. "
                "The running process is unchanged.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            self.staging = False


async def poll_plugins(bot):
    """Check release candidates without changing the running plugin set."""
    while True:
        await asyncio.sleep(PLUGIN_POLL_SECONDS)
        try:
            await asyncio.to_thread(bot.plugins.poll)
            await report_plugins(bot, startup=False)
        except Exception:
            logger.exception("Could not check for plugin updates.")


async def report_plugins(
    bot, *, startup=True, force=False, interaction=None, include_update_errors=False
):
    """Report startup results or current offers; automatic offers are session-unique."""
    manager = bot.plugins
    registry = getattr(bot, "_update_notice_views", None)
    if registry is None:
        registry = bot._update_notice_views = weakref.WeakSet()
    seen = getattr(bot, "_plugin_offers_reported", None)
    if seen is None:
        seen = bot._plugin_offers_reported = set()
    incompatible = getattr(manager, "incompatible", {})
    offers = [
        (name, commit)
        for name, commit in manager.updates.items()
        if name not in incompatible and (force or (name, commit) not in seen)
    ]
    seen_core = getattr(bot, "_core_offers_reported", None)
    if seen_core is None:
        seen_core = bot._core_offers_reported = set()
    core = getattr(manager, "core", {}) or {}
    core_offer = core.get("offer")
    if core_offer and (
        not core_offer.get("commit")
        or (not force and core_offer["commit"] in seen_core)
    ):
        core_offer = None
    warnings = incompatible if force else {}
    seen_errors = getattr(bot, "_plugin_errors_reported", None)
    if seen_errors is None:
        seen_errors = bot._plugin_errors_reported = set()
    errors = {
        name: reason
        for name, reason in manager.errors.items()
        if force or (name, reason) not in seen_errors
    }
    update_errors = (
        getattr(manager, "_poll_errors", {})
        if interaction is not None and include_update_errors
        else {}
    )
    seen_config = getattr(bot, "_startup_config_errors_reported", None)
    if seen_config is None:
        seen_config = bot._startup_config_errors_reported = set()
    startup_config = (
        getattr(getattr(bot, "dman", None), "_startup_configuration_failures", {}) or {}
    )
    config_errors = [
        name for name in startup_config if force or name not in seen_config
    ]
    installed = [
        (name, manager.active[name].version)
        for name in getattr(manager, "installed", ())
        if startup and name in manager.active
    ]
    if (
        not errors
        and not config_errors
        and not offers
        and not installed
        and not core_offer
        and not warnings
        and interaction is None
    ):
        return
    try:
        if interaction is None:
            owner = await bot.fetch_user(int(bot.owner))
            send = owner.send
        else:

            async def send(**kwargs):
                return await interaction.followup.send(
                    **kwargs, ephemeral=True, wait=True
                )

        if interaction is not None:
            pending = sum(
                bool(receipt.get("pending"))
                for receipt in getattr(manager, "_state", {}).values()
            )
            core_summary = ""
            if core_offer:
                core_summary += "\nA Cynthia core update is also available."
            if core.get("pending"):
                pending_core = core["pending"]
                version = pending_core.get("version") or pending_core.get("commit")
                core_summary += f"\nCore staged: {version or 'yes'}."
            await send(
                embed=make_embed(
                    "Plugin refresh",
                    f"{len(manager.configured)} configured; "
                    f"{len(offers)} available; {pending} staged; {len(errors)} errors."
                    + (
                        f"\n{len(update_errors)} update checks failed."
                        if update_errors
                        else ""
                    )
                    + "\nChecks only fetch candidates. Restart to apply staged changes."
                    + core_summary,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        if errors:
            lines = [
                f"**{name}**: Failed to load; check the bot logs." for name in errors
            ]
            for offset in range(0, len(lines), 10):
                await send(
                    embed=error_embed(
                        "\n".join(lines[offset : offset + 10])[:4000],
                        title="Plugin loading errors",
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                seen_errors.update(list(errors.items())[offset : offset + 10])
        if update_errors:
            lines = [
                f"**{name}**: Could not check for updates." for name in update_errors
            ]
            for offset in range(0, len(lines), 10):
                await send(
                    embed=error_embed(
                        "\n".join(lines[offset : offset + 10])[:3800]
                        + "\nRunning plugins are unchanged. Retry /plugin updates.",
                        title="Plugin update check failures",
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        for offset in range(0, len(config_errors), 20):
            batch = config_errors[offset : offset + 20]
            await send(
                embed=error_embed(
                    "Configuration failed to apply or requires a restart for: "
                    + ", ".join(batch)
                    + ". Check the bot logs for the current state.",
                    title="Configuration failures",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            seen_config.update(batch)
        if warnings:
            lines = [f"**{name}**: {reason}" for name, reason in warnings.items()]
            for offset in range(0, len(lines), 10):
                await send(
                    embed=error_embed(
                        "\n".join(lines[offset : offset + 10])[:4000],
                        title="Incompatible plugin releases",
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        for offset in range(0, len(installed), 20):
            await send(
                embed=make_embed(
                    "Plugins installed",
                    "\n".join(
                        f"**{name}**: {version}"
                        for name, version in installed[offset : offset + 20]
                    )[:4000],
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        if core_offer:
            commit = core_offer["commit"]
            version = core_offer.get("version") or "unknown"
            tag = core_offer.get("tag") or version
            url = core_offer.get("url")
            release = f"[{tag}]({url})" if url else tag
            released_at = core_offer.get("released_at")
            released = f"<t:{int(released_at)}:R>" if released_at else "unavailable"
            view = CoreUpdate(manager, bot.owner, commit, registry=registry)
            view.message = await send(
                embed=make_embed(
                    "Cynthia core update available",
                    f"Version: {version}\nRelease: {release}\n"
                    f"Commit: `{commit[:12]}`\nReleased: {released}\n\n"
                    "Approval stages core only. Restart to install it. "
                    "Stage all plugins does not stage core.",
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            registry.add(view)
            seen_core.add(commit)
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
                registry=registry,
            )
            views.append(view)
            view.message = await send(
                embed=make_embed(
                    "Plugin updates available",
                    description
                    + "\n\nApproval stages the update only. Restart to install it.",
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            registry.add(view)
            seen.update(batch)
    except Exception:
        logger.exception("Could not deliver the plugin report.")
