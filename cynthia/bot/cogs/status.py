"""Publish manual Discord activity and shared status data."""

import asyncio
import itertools
import json

import discord
from discord.ext import commands, tasks

from cynthia.utils.encounters import (
    average_interval_ms,
    encounter_log_name,
    parse_encounter_log,
)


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
        if bot_activity != self.bot_activity:
            self.bot_activity = bot_activity
            if isinstance(self.bot_activity, list):
                self.status_cycle = itertools.cycle(self.bot_activity)
            else:
                self.status_cycle = None
        if self.bot.drive.enabled:
            with self.bot.drive.open("user_status.json", "w") as f:
                json.dump(self.user_activity, f, indent=4)
            with self.bot.drive.open("activity_stats.json", "w") as f:
                json.dump(self.get_activity_stats(), f, indent=4)

    def get_activity_stats(self):
        stats = {"bot_started": self.bot.started_at_ms}
        if self.bot.args.hunt:
            stats["hunt"] = self.bot.args.hunt
            stats["self_encounter"] = False
        if self.bot.vars.status.text is not None:
            stats["status"] = self.bot.vars.status.text
        if self.bot.args.hunt and self.bot.drive.enabled:
            with self.bot.drive.open(
                encounter_log_name(self.bot.args.hunt), "r", touch=True
            ) as f:
                lines = f.readlines()
            log = parse_encounter_log(lines)
            if log.first is not None:
                stats["hunt_started"] = log.first
                stats["hunt_correction_ms"] = log.paused_ms
            if log.stopped_at is not None:
                stats["hunt_stopped_at"] = log.stopped_at
            if log.encounters:
                stats["last_encounter"] = log.encounters[-1]
            average_ms = average_interval_ms(lines)
            if average_ms is not None:
                stats["average_interval_ms"] = round(average_ms)
        return stats

    @tasks.loop(seconds=15.0)
    async def set_status(self):
        activity = self.bot_activity
        if self.status_cycle is not None:
            activity = next(self.status_cycle)
        await self.bot.change_presence(activity=activity)

    async def get_status(self):
        text = self.bot.vars.status.text
        return (discord.CustomActivity(name=text) if text is not None else None), None

    @set_status.before_loop
    async def before_status(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(StatusCog(bot))
