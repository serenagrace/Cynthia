"""Cog that updates Discord activity and publishes user status."""

import asyncio
import itertools
import json
import re
import time
import unicodedata

import discord
from discord.ext import commands, tasks

from cynthia.utils.encounters import (
    average_interval_ms,
    encounter_log_name,
    parse_encounter_log,
)

GAME_IMAGE_ASSETS = {
    "pokemon home": "pokemon_home_icon",
    "pokemon let s go pikachu": "pokemon_lets_go_pikachu_icon",
    "pokemon let s go eevee": "pokemon_lets_go_eevee_icon",
    "pokemon legends arceus": "pokemon_legends_arceus_icon",
    "pokemon legends z a": "pokemon_legends_za_icon",
    "pokemon scarlet": "pokemon_scarlet_icon",
    "pokemon violet": "pokemon_violet_icon",
    "pokemon sword": "pokemon_sword_icon",
    "pokemon shield": "pokemon_shield_icon",
    "pokemon brilliant diamond": "pokemon_brilliant_diamond_icon",
    "pokemon shining pearl": "pokemon_shining_pearl_icon",
    "pokemon firered version": "pokemon_firered_icon",
    "pokemon leafgreen version": "pokemon_leafgreen_icon",
}


def game_image_asset(game):
    """Return the Rich Presence image asset key for a detected game title."""
    normalized_game = unicodedata.normalize("NFKD", game.casefold())
    normalized_game = "".join(
        char for char in normalized_game if not unicodedata.combining(char)
    )
    normalized_game = re.sub(r"[^a-z0-9]+", " ", normalized_game).strip()
    for title, asset in GAME_IMAGE_ASSETS.items():
        if title in normalized_game:
            return asset
    return "nintendo_switch"


HOME_HOLD_SECONDS = 5


class StatusCog(commands.Cog):
    """Derive bot and rich-presence status from daemon state."""

    def __init__(self, bot):
        """Initialize status state and the rotating hunt activity cycle."""
        self.bot = bot
        self.status_cycle = None
        self.bot_activity = None
        self.user_activity = None
        self.home_since = None

    async def cog_load(self):
        """Start the periodic presence and user-status update tasks."""
        self.set_status.start()
        self.update_status.start()

    async def cog_unload(self):
        """Stop status readers before the daemon manager is shut down."""
        loops = (self.set_status, self.update_status)
        pending = [loop.get_task() for loop in loops if loop.get_task() is not None]
        for loop in loops:
            loop.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    @tasks.loop(seconds=3.0)
    async def update_status(self):
        """Refresh status data and write the user-facing status file."""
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
        """Return raw timestamps (epoch ms) for the site to turn into durations.

        Active hunt time is (hunt_stopped_at or now) - (hunt_started + hunt_correction_ms),
        where the correction is time spent not hunting in completed stop/start pauses.
        Also carries the hunt and the custom status for the StreamElements commands.
        """
        stats = {"bot_started": self.bot.started_at_ms}
        if self.bot.args.hunt:
            stats["hunt"] = self.bot.args.hunt
            stats["self_encounter"] = self.self_encounter()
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

    def self_encounter(self):
        """Whether the hunt is a self encounter (soft resets), from the CV daemon."""
        cv = self.bot.dman.running_daemons.get("CVDaemon", None)
        try:
            return bool(getattr(getattr(cv, "ns", None), "self_encounter", False))
        except (EOFError, OSError):
            return False

    @tasks.loop(seconds=15.0)
    async def set_status(self):
        """Update Discord presence, rotating through hunt activity values."""
        activity = self.bot_activity
        if self.status_cycle is not None:
            activity = next(self.status_cycle)
        await self.bot.change_presence(activity=activity)

    async def get_status(self):
        """Build Discord and rich-presence status from computer-vision state."""
        bot_activity = None
        user_activity = None

        def tryload(bot):
            """Return the computer-vision daemon namespace when available."""
            ns = None
            cv = bot.dman.running_daemons.get("CVDaemon", None)
            if cv is not None:
                ns = getattr(cv, "ns", None)
            return ns

        ns = tryload(self.bot)
        if ns is None:
            return bot_activity, user_activity

        detected_game = (ns.game or "").strip()
        if detected_game:
            self.remembered_game = detected_game
        game = getattr(self, "remembered_game", None) or "Nintendo Switch"

        # A passing HOME screen (menu transitions, quick checks) keeps the game
        # as the activity; it only shows once HOME has been up for a while
        if not ns.home:
            self.home_since = None
        elif self.home_since is None:
            self.home_since = time.monotonic()
        home_shown = (
            self.home_since is not None
            and time.monotonic() - self.home_since > HOME_HOLD_SECONDS
        )

        if home_shown:
            bot_activity = discord.Game(name="on the Home Screen")
            user_activity = {
                "type": "playing",
                "name": "Nintendo Switch",
                "details": "on the Home Screen",
                "assets": {"large_image": "nintendo_switch"},
            }

        elif ns.playing or ns.home:
            encounter_str = "No encounters yet"
            if game is not None:
                large_image = game_image_asset(game)
                if self.bot.args.hunt:
                    if ns.self_encounter:
                        hunting_str = "Looking for "
                        encounter_str = "No attempts yet"
                    else:
                        hunting_str = "Hunting "
                    hunting_str += f"shiny {self.bot.args.hunt.title()}"
                    log = parse_encounter_log([])
                    if self.bot.drive.enabled:
                        with self.bot.drive.open(
                            encounter_log_name(self.bot.args.hunt), "r", touch=True
                        ) as f:
                            log = parse_encounter_log(f.readlines())
                    count = len(log.encounters)

                    if count:
                        if ns.self_encounter:
                            encounter_str = f"{count} resets"
                        else:
                            encounter_str = f"{count} encounters"

                    bot_activity = [
                        discord.Game(name=game),
                        discord.CustomActivity(name=hunting_str),
                        discord.CustomActivity(name=encounter_str),
                    ]
                    user_activity = {
                        "type": "playing",
                        "name": game,
                        "details": hunting_str,
                        "state": encounter_str,
                        "timestamps": {
                            "start": log.first,
                            "correction": log.paused_ms,
                        },
                        "assets": {"large_image": large_image},
                    }
                elif self.bot.vars.status.text is not None:
                    bot_activity = [
                        discord.Game(name=game),
                        discord.CustomActivity(name=self.bot.vars.status.text),
                    ]
                    user_activity = {
                        "type": "playing",
                        "name": game,
                        "details": self.bot.vars.status.text,
                        "assets": {"large_image": large_image},
                    }
                    if self.bot.vars.status.start is not None:
                        user_activity["timestamps"] = {
                            "start": int(self.bot.vars.status.start.timestamp() * 1000)
                        }
                else:
                    bot_activity = discord.Game(name=game)
                    user_activity = {
                        "type": "playing",
                        "name": game,
                        "assets": {"large_image": large_image},
                    }
        elif self.bot.vars.status.text is not None:
            bot_activity = discord.CustomActivity(name=self.bot.vars.status.text)
        else:
            bot_activity = None
        return bot_activity, user_activity

    @set_status.before_loop
    async def before_status(self):
        """Wait for the bot connection before starting the status loop."""
        # Essential: Wait until bot is connected
        await self.bot.wait_until_ready()


async def setup(bot):
    """Register the status cog with the bot."""
    await bot.add_cog(StatusCog(bot))
