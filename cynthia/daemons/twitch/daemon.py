"""Own Twitch networking, channel automation and the shared chat reception."""

import asyncio
import contextlib
import inspect
import json
import logging
import time
import uuid
from collections import deque

import aiohttp

from cynthia.daemons.obs.layout import overlay_delay_ms
from cynthia.daemons.service import ServiceDaemon

from .api import MAX_CHAT, TwitchAPI, TwitchAPIError, TwitchAuthError
from .chat import MAX_MESSAGES, TwitchChat, clear_pane, pane_messages

logger = logging.getLogger(__name__)
CHECK_SECONDS = 5.0
RETRY_SECONDS = 300
STATE_FILE = "twitch_channel.json"
DEFAULT_CLIP_DELAY_SECONDS = 10
MAX_EVENTS = 500


def hunt_title(hunt, self_encounter=False):
    """Build the automatic channel title for the current hunt."""
    verb = "Looking for" if self_encounter else "Hunting"
    return f"{verb} shiny {hunt.title()}"


class ChannelInfoTracker:
    """Apply only a steady new game or a new nonempty hunt."""

    def __init__(self, confirm_seconds, applied=None):
        self.confirm_seconds = confirm_seconds
        self.applied = dict(applied or {"game": None, "hunt": None})
        self.candidate = None
        self.since = None

    def observe(self, game, hunt, now):
        """Return a change only after a stable detection needs applying."""
        if game is None:
            self.candidate = self.since = None
            return None
        key = (game, hunt)
        if key != self.candidate:
            self.candidate, self.since = key, now
            return None
        if now - self.since < self.confirm_seconds:
            return None
        if game != self.applied.get("game"):
            return {"game": game, "hunt": hunt}
        if hunt is not None and hunt != self.applied.get("hunt"):
            return {"game": game, "hunt": hunt}
        return None

    def mark_applied(self, change):
        """Record a successfully applied channel update."""
        self.applied = dict(change)


class TwitchDaemon(ServiceDaemon):
    """Own Twitch authentication, chat forwarding, and channel automation."""

    CONFIG_SECTION = "twitch"
    REQUIRES = ("OBSDaemon",)

    async def initialize(self):
        self.api = TwitchAPI.from_env(self.context.env)
        self.bot_api = TwitchAPI.from_env(self.context.env, chat=True)
        self.tracker = ChannelInfoTracker(
            float(self.context.config.get("twitch_info_confirm_seconds", 60)),
            self._load_state(),
        )
        self.retry_at = 0.0
        self.warned_auth = False
        self.shiny_seen = None
        self.clip_task = None
        self.chat_task = None
        self.forward_task = None
        self.chat_queue = None
        self.chat = None
        self.messages = deque(maxlen=MAX_MESSAGES)
        self.events = deque(maxlen=MAX_EVENTS)
        self.cursor = 0
        self.generation = uuid.uuid4().hex
        self.flows = {}
        self.context.uns.twitch_chat_messages = []
        self.sync_forwarding()

    @property
    def operations(self):
        operations = {
            "status": self.status,
            "channel": self.channel_info,
            "live_stream": self.live_stream,
            "needs_authorization": self.needs_authorization,
            "auth_begin": self.auth_begin,
            "auth_finish": self.auth_finish,
            "auth_cancel": self.auth_cancel,
            "chat_since": self.chat_since,
            "chat_messages": self.chat_messages,
            "chat_clear": self.chat_clear,
            "post": self.post,
            "announce": self.announce,
            "sync_forwarding": self.sync_forwarding,
            "create_clip": self.create_clip,
            "update_channel": self.update_channel,
        }

        def asynchronous(callback):
            async def invoke(**arguments):
                return callback(**arguments)

            return invoke

        return {
            name: (
                callback
                if inspect.iscoroutinefunction(callback)
                else asynchronous(callback)
            )
            for name, callback in operations.items()
        }

    @property
    def channel(self):
        return (self.context.env.get("TWITCH_CHANNEL", None) or "").strip().lstrip("#")

    @property
    def chat_api(self):
        api = self.bot_api
        return api if api is not None and (api.authorized or api.login) else self.api

    def status(self):
        api, chat = self.api, self.chat_api
        return {
            "configured": api is not None,
            "authorized": bool(api and api.authorized),
            "login": api.login if api else None,
            "chat_login": chat.login if chat else None,
            "chat_authorized": bool(chat and chat.authorized),
            "broadcaster_id": api.tokens.get("user_id") if api else None,
            "channel": self.channel or None,
        }

    def channel_info(self):
        return {
            "channel": self.channel or None,
            "url": f"https://twitch.tv/{self.channel}",
        }

    def require_api(self, chat=False):
        api = self.bot_api if chat else self.api
        if api is None:
            raise TwitchAuthError("Set `TWITCH_CLIENT_ID` in `.env` and restart first.")
        return api

    async def needs_authorization(self):
        return self.api is not None and await self.api.needs_authorization()

    async def auth_begin(self, chat=False):
        """Start a bounded device-authorization flow for the selected account."""
        now = time.monotonic()
        self.expire_flows()
        if len(self.flows) >= 10:
            raise TwitchAPIError("Too many pending Twitch approvals.")
        api = self.require_api(chat)
        flow = await api.start_device_flow()
        flow_id = uuid.uuid4().hex
        self.flows[flow_id] = {
            "api": api,
            "flow": flow,
            "chat": chat,
            "deadline": now + int(flow.get("expires_in", 1800)),
        }
        return {
            key: flow[key]
            for key in ("verification_uri", "user_code", "expires_in", "interval")
            if key in flow
        } | {"flow_id": flow_id}

    async def auth_finish(self, flow_id):
        """Poll an authorization flow without starting duplicate token requests."""
        entry = self.flows.get(flow_id)
        if entry is None or entry["deadline"] <= time.monotonic():
            self.auth_cancel(flow_id)
            raise TwitchAPIError("The Twitch authorization code expired.")
        if entry.get("task") is None:
            entry["task"] = asyncio.create_task(
                entry["api"].finish_device_flow(entry["flow"])
            )
            entry["task"].add_done_callback(
                lambda task: task.exception() if not task.cancelled() else None
            )
        task = entry["task"]
        if not task.done():
            return {"pending": True, "chat": entry["chat"]}
        self.flows.pop(flow_id, None)
        return {"pending": False, "login": task.result(), "chat": entry["chat"]}

    def expire_flows(self):
        for flow_id, entry in list(self.flows.items()):
            if entry["deadline"] <= time.monotonic():
                self.auth_cancel(flow_id)

    def auth_cancel(self, flow_id):
        entry = self.flows.pop(flow_id, None)
        if entry and entry.get("task"):
            entry["task"].cancel()
        return bool(entry)

    async def live_stream(self, login=None):
        return await self.require_api().live_stream(login or self.channel)

    async def post(self, text, reply_to=None):
        api = self.chat_api
        if api is None or self.api is None or not self.api.tokens.get("user_id"):
            raise TwitchAuthError("Authorize the broadcaster with `/twitch auth`.")
        return await api.send_chat_message(
            text, reply_to=reply_to, broadcaster_id=self.api.tokens["user_id"]
        )

    async def announce(self, key):
        text = " ".join(str(self.context.config.get(key, "")).split())
        if not text or not self.channel:
            return False
        try:
            status = await self.context.request("OBSDaemon", "status", timeout=2)
            if not status.get("streaming"):
                return False
        except Exception:
            # An unavailable OBS status must not prevent a lifecycle announcement.
            pass
        try:
            await self.post(text[:MAX_CHAT])
            return True
        except Exception:
            logger.warning("Couldn't post %s to Twitch.", key, exc_info=True)
            return False

    def sync_forwarding(self, on=None):
        """Toggle DMs without stopping the shared reader needed by other consumers."""
        if on is not None:
            self.context.config.set("twitch_forward_chat", bool(on))
        if self.channel and (self.chat_task is None or self.chat_task.done()):
            self.chat = TwitchChat(self.channel, listener=self.queue_chat)
            self.chat_task = asyncio.create_task(self.chat.run())
        want = self.context.config.get("twitch_forward_chat", True) and bool(
            self.channel
        )
        running = self.forward_task is not None and not self.forward_task.done()
        if want and not running:
            self.chat_queue = asyncio.Queue(maxsize=500)
            self.forward_task = asyncio.create_task(self.forward_chat())
        elif not want:
            if self.forward_task is not None:
                self.forward_task.cancel()
            self.forward_task = None
            self.chat_queue = None
        return bool(want)

    def queue_chat(self, kind, message):
        """Publish every event once, before applying independent DM exclusions."""
        self.cursor += 1
        self.events.append({"cursor": self.cursor, "kind": kind, "data": dict(message)})
        if kind == "message":
            self.messages.append(dict(message))
        elif "id" in message:
            self.messages = deque(
                (
                    m
                    for m in self.messages
                    if not message["id"] or m["id"] != message["id"]
                ),
                maxlen=MAX_MESSAGES,
            )
        elif message.get("login"):
            self.messages = deque(
                (
                    m
                    for m in self.messages
                    if not (
                        m.get("user_id") == message["user_id"]
                        if message.get("user_id") and m.get("user_id")
                        else m["login"] == message["login"]
                    )
                ),
                maxlen=MAX_MESSAGES,
            )
        else:
            self.messages.clear()
        self.context.uns.twitch_chat_messages = list(self.messages)
        if kind != "message" or not self.context.config.get(
            "twitch_forward_chat", True
        ):
            return
        if self.chat_queue is None:
            return
        excluded = {self.channel.lower(), "streamelements"}
        for api in (self.api, self.bot_api):
            if api is not None and api.login:
                excluded.add(api.login.lower())
        if message["login"].lower() in excluded:
            return
        try:
            self.chat_queue.put_nowait(dict(message))
        except asyncio.QueueFull:
            logger.warning("Twitch forwarding is behind; dropped a chat message.")

    def chat_since(self, cursor=0, limit=MAX_EVENTS, generation=None, tail=False):
        """Return bounded chat events and indicate a cursor or generation gap."""
        cursor = max(0, int(cursor))
        limit = min(MAX_EVENTS, max(1, int(limit)))
        oldest = self.events[0]["cursor"] if self.events else self.cursor + 1
        changed = generation is not None and generation != self.generation
        reset = changed or cursor < oldest - 1 or cursor > self.cursor
        if changed or cursor > self.cursor:
            cursor = 0
        events = (
            []
            if tail
            else [dict(event) for event in self.events if event["cursor"] > cursor][
                :limit
            ]
        )
        return {
            "cursor": events[-1]["cursor"] if events else self.cursor,
            "events": events,
            "reset": reset,
            "generation": self.generation,
        }

    def chat_messages(self):
        return pane_messages(self.context.uns)

    def chat_clear(self, message_id=None, login=None):
        clear_pane(self.context.uns, message_id=message_id, login=login)
        return self.chat_messages()

    async def forward_chat(self):
        """Deliver queued viewer messages independently of stream live status."""
        queue = self.chat_queue
        while True:
            message = await queue.get()
            if self.context.config.get("twitch_forward_chat", True):
                await self.tell_owner(
                    {
                        "title": f"Twitch chat: {message['user']}"[:256],
                        "description": message["text"][:4096],
                        "color": 0x9146FF,
                        "url": f"https://twitch.tv/{self.channel}",
                        "footer": {"text": f"#{self.channel}"},
                    }
                )

    def _load_state(self):
        drive = self.context.drive
        if drive is None or not drive.exists(STATE_FILE, is_file=True):
            return None
        try:
            with drive.open(STATE_FILE, "r") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def _save_state(self):
        drive = self.context.drive
        if drive is not None and drive.enabled:
            with drive.open(STATE_FILE, "w") as f:
                json.dump(self.tracker.applied, f)

    def detected(self):
        from cynthia.daemons.cv import GAME_TITLES

        ns = self.context.namespaces.get("CVDaemon")
        if ns is None:
            return None, None, False
        try:
            playing, home = ns.playing, ns.home
            game, self_encounter = ns.game, bool(ns.self_encounter)
        except (AttributeError, EOFError, OSError):
            return None, None, False
        if not playing or home or game not in GAME_TITLES.values():
            return None, None, False
        return game, self.context.args.hunt or None, self_encounter

    async def category_id(self, game):
        override = (self.context.config.get("twitch_categories", None) or {}).get(game)
        if override and str(override).isdigit():
            return str(override)
        return await self.api.find_category(str(override or game))

    async def apply(self, change, self_encounter):
        game_id = await self.category_id(change["game"])
        if game_id is None:
            logger.warning(
                "No exact Twitch category for `%s`; leaving category.", change["game"]
            )
        title = hunt_title(change["hunt"], self_encounter) if change["hunt"] else None
        await self.api.update_channel(game_id, title)
        self.tracker.mark_applied(change)
        self._save_state()

    async def update_channel(self, game_id=None, title=None):
        return await self.require_api().update_channel(game_id, title)

    async def create_clip(self, title=None, duration=None):
        return await self.require_api().create_clip(title=title, duration=duration)

    async def check(self):
        self.watch_shiny()
        if self.api is None or not self.context.config.get("twitch_auto_info", True):
            return
        game, hunt, self_encounter = self.detected()
        now = time.monotonic()
        change = self.tracker.observe(game, hunt, now)
        if change is None or now < self.retry_at:
            return
        try:
            await self.apply(change, self_encounter)
        except TwitchAuthError as e:
            self.retry_at = now + RETRY_SECONDS
            if not self.warned_auth:
                self.warned_auth = True
                logger.warning("Not updating the Twitch channel: %s", e)
        except (TwitchAPIError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.retry_at = now + RETRY_SECONDS
            logger.warning("Couldn't update the Twitch channel: %s", e)
        except Exception:
            self.retry_at = now + RETRY_SECONDS
            logger.exception("Twitch channel update failed.")

    def watch_shiny(self):
        try:
            shiny = bool(getattr(self.context.uns, "nxbt_daemon_stop", False))
        except (EOFError, OSError):
            return
        new = shiny and self.shiny_seen is False
        self.shiny_seen = shiny
        if (
            not new
            or self.api is None
            or not self.context.config.get("twitch_auto_clip", True)
        ):
            return
        if self.clip_task is None or self.clip_task.done():
            self.clip_task = asyncio.create_task(
                self.clip_shiny(self.context.args.hunt)
            )

    async def stream_live(self):
        try:
            return bool(
                (await self.context.request("OBSDaemon", "status"))["streaming"]
            )
        except Exception:
            return False

    async def publish_live(self):
        channel = self.context.env.get("TWITCH_CHANNEL", None)
        state = {"channel": channel, "live": False, "checked_at": time.time()}
        self.context.uns.homepage_twitch = state
        if not channel or self.api is None or not self.api.authorized:
            return
        try:
            stream = await self.api.live_stream(channel)
            state["live"] = bool(stream and stream.get("type") == "live")
        except Exception:
            logger.debug("Homepage Twitch live check failed.", exc_info=True)
        state["checked_at"] = time.time()
        self.context.uns.homepage_twitch = state

    def clip_delay(self):
        config = self.context.config
        overlay_ms = float(config.get("obs_feed_delay_ms", 0)) + float(
            config.get("obs_overlay_lag_ms", 0)
        )
        overlay_ms = overlay_delay_ms(self.context.uns, overlay_ms)
        margin = float(
            config.get("twitch_clip_delay_seconds", DEFAULT_CLIP_DELAY_SECONDS)
        )
        return max(0.0, overlay_ms / 1000 + margin)

    async def clip_shiny(self, hunt):
        await asyncio.sleep(self.clip_delay())
        if not await self.stream_live():
            logger.info("Not clipping the shiny: the stream isn't live.")
            return
        title = f"Shiny {hunt.title()}!" if hunt else "Shiny found!"
        try:
            clip = await self.api.create_clip(title=title)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Couldn't clip the shiny: %s", e)
            await self.tell_owner(f"❌ Couldn't clip the shiny: {e}")
            return
        await self.tell_owner(f"🎬 Clipped the shiny: {clip['url']}")

    async def tell_owner(self, text):
        try:
            await self.context.notify(text)
        except Exception:
            logger.exception("Couldn't message the owner.")

    async def run(self):
        async def periodic(callback, seconds):
            while self.ns.run:
                await callback()
                await asyncio.sleep(seconds)

        self.check_task = asyncio.create_task(periodic(self.check, CHECK_SECONDS))
        self.live_task = asyncio.create_task(periodic(self.publish_live, 30))
        try:
            while self.ns.run:
                self.sync_forwarding()
                self.expire_flows()
                await asyncio.sleep(1)
        finally:
            await self.shutdown()

    async def configured(self):
        self.tracker.confirm_seconds = float(
            self.context.config.get("twitch_info_confirm_seconds", 60)
        )
        self.sync_forwarding()

    async def shutdown(self):
        with contextlib.suppress(OSError, EOFError):
            self.context.uns.homepage_twitch = {}
        tasks = [
            getattr(self, name, None)
            for name in (
                "check_task",
                "live_task",
                "clip_task",
                "chat_task",
                "forward_task",
            )
        ]
        tasks += [entry.get("task") for entry in getattr(self, "flows", {}).values()]
        tasks = [
            task
            for task in tasks
            if task is not None and task is not asyncio.current_task()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.flows = {}
