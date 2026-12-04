"""Publish manual Discord activity and shared status data."""

import asyncio
import itertools
import logging

import discord
from discord.ext import commands, tasks

logger = logging.getLogger(__name__)


class StatusCog(commands.Cog):
    """Publish manual presence when no plugin owns automatic status."""

    def __init__(self, bot):
        self.bot = bot
        self.status_cycle = None
        self.bot_activity = None
        self.user_activity = None

    async def cog_load(self):
        self.set_status.start()
        self.update_status.start()

    async def cog_unload(self):
        loops = (self.set_status, self.update_status)
        pending = [loop.get_task() for loop in loops if loop.get_task() is not None]
        for loop in loops:
            loop.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    @tasks.loop(seconds=3.0)
    async def update_status(self):
        bot_activity, self.user_activity = await self.get_status()
        snapshot = await self.bot.status_authority.snapshot()
        self.user_activity = snapshot.get("user_status")
        self._activity_stats = snapshot.get("activity_stats", {})
        snapshot["user_status"] = self.user_activity or {}
        snapshot["activity_stats"] = self.get_activity_stats()
        uns = getattr(self.bot.dman, "uns", None)
        if uns is not None:
            uns.status_snapshot = snapshot
            uns.status_fields = self.bot.status_authority.fields()
        if bot_activity != self.bot_activity:
            self.bot_activity = bot_activity
            if isinstance(self.bot_activity, list):
                self.status_cycle = itertools.cycle(self.bot_activity)
            else:
                self.status_cycle = None

    def get_activity_stats(self):
        stats = {"bot_started": self.bot.started_at_ms}
        stats.update(getattr(self, "_activity_stats", {}))
        manual = self.bot.status_authority.manual()
        if manual["text"] is not None:
            stats["status"] = manual["text"]
        return stats

    @tasks.loop(seconds=15.0)
    async def set_status(self):
        activity = self.bot_activity
        if self.status_cycle is not None:
            activity = next(self.status_cycle)
        await self.bot.change_presence(activity=activity)

    async def get_status(self):
        entries = await self.bot.status_authority.activities()
        activities = []
        for entry in entries:
            if isinstance(entry, str):
                entry = discord.CustomActivity(name=entry)
            if isinstance(entry, discord.BaseActivity):
                fields = entry.to_dict()
                if any(
                    isinstance(fields.get(name), str) and len(fields[name]) > 128
                    for name in ("name", "state", "details")
                ):
                    logger.warning("Ignoring an overlong Discord activity.")
                else:
                    activities.append(entry)
            else:
                logger.warning("Ignoring an invalid Discord activity.")
        if activities:
            return activities, None
        text = self.bot.status_authority.manual()["text"]
        if text is not None and len(text) > 128:
            logger.warning("Ignoring an overlong Discord activity.")
            return None, None
        return (discord.CustomActivity(name=text) if text is not None else None), None

    @set_status.before_loop
    async def before_status(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(StatusCog(bot))
