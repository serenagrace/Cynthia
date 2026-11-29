"""Let the isolated chat model read Twitch chat, learn about chatters, and talk.

Listening stores every chat message and keeps the recent-chat buffer; learning
turns stored messages into per-chatter notes; speaking posts replies in chat
and the voice reads them on stream; owner DM talk is a plain conversation.
Each is switched with `/llm switch` and saved in the config (`llm_listen`,
`llm_learn`, `llm_speak`, `llm_events`, `llm_voice`, `llm_owner_talk`); `llm_enabled` turns
them all off at once.

Commands send plain data to ``operations``; no model or filter crosses IPC.
Twitch owns reception/posting, OBS owns playback, and this child owns inference,
moderation, memory, teaching, synthesis and the append-only chat journal.
Legacy llm_/tts_ configuration keys resolve through ServiceContext's Config.
Switches, allowed words and validated voice changes use patch_config for durable
Bot-side persistence; configured() rebuilds moderation after incoming updates.
"""

import asyncio
import json
import logging
import time
from collections import deque

from cynthia.daemons.service import ServiceDaemon

from .artifacts import AudioArtifacts
from .client import LLMClient, LLMError, clean_reply, flag, setting
from .journal import Journal
from .memory import Memory, tone
from .moderation import Moderator, culprits, explain
from .nicknames import MIN_USES as NICKNAME_USES
from .nicknames import candidates, garbled
from .pokedex import facts
from .prompt import (
    event_messages,
    fit,
    is_streamer,
    limit,
    memory_lines,
    mentioned,
    present_names,
    reply_messages,
    reply_problem,
)
from .pronouns import name_index, referenced, stated
from .repetition import loops, repeats, similar
from .state import StateReader, render, stream_start
from .teach import Teacher, lesson_lines
from .triggers import (
    Triggers,
    aside,
    bot_names,
    classify,
    heard,
    ignored,
    names_list,
)
from .voice import Speaker, Voice, VoiceError

MAX_CHAT = 500

logger = logging.getLogger(__name__)

EVENT_SECONDS = 2
MEMORY_SECONDS = 60
STATE_MAX_AGE = 5
# Without a known stream start, a chatter's "this stream" history goes back this far
HISTORY_FALLBACK_SECONDS = 6 * 3600
# Least time between two counted kind/rude messages from one chatter
TONE_GAP_SECONDS = 600
# Event priority when several happen between checks
EVENT_ORDER = ("shiny", "watchdog", "failsafe", "encounter")
COUNTERS = {
    "encounter": "encounter_count",
    "watchdog": "watchdog_count",
    "failsafe": "failsafe_count",
}
TOGGLES = {
    "all": ("llm_enabled", True),
    "listen": ("llm_listen", True),
    "learn": ("llm_learn", True),
    "speak": ("llm_speak", False),
    "events": ("llm_events", False),
    "voice": ("llm_voice", False),
    "talk": ("llm_owner_talk", False),
}
# Discord's message limit
DISCORD_LIMIT = 2000


def chat_message(user, text, login=None):
    """A chat message dict like the ones Twitch chat produces."""
    return {
        "id": None,
        "time": time.time(),
        "user": user,
        "login": (login or user).lower(),
        "user_id": None,
        "text": text,
        "color": None,
    }


# Tokens kept free beyond the reply for the chat template and estimate error
PROMPT_MARGIN = 64
# Tries at a reply before giving up when filters keep rejecting it
ATTEMPTS = 3
# Blocks that are about how she talks, not safety; logged without a DM
QUIET_REASONS = {"name", "third person", "made up", "doubt"}


def echo_key(text):
    """Text of a chat post as Twitch echoes it: cut to length, spacing collapsed."""
    return " ".join(text[:MAX_CHAT].split()).casefold()


class LLMDaemon(ServiceDaemon):
    """Read chat, keep context and memories, and reply when triggered."""

    CONFIG_SECTION = "llm"
    REQUIRES = ("TwitchDaemon",)

    async def initialize(self):
        """Build the model client, moderation, state reader and voice."""
        config = self.context.config
        self.client = LLMClient(config)
        self.moderator = Moderator(
            allow=names_list(config, "llm_allowed_words", []),
            block=names_list(config, "llm_blocked_words", []),
        )
        self.reader = StateReader(self.context)
        self.triggers = Triggers(config)
        self.memory = Memory(
            config, self.context.database, self.client, self.moderator, self.blocked
        )
        self.teacher = Teacher(config, self.context.database, self.client)
        self.voice = Voice(config)
        self.speaker = None
        self.recent = deque(maxlen=50)
        self.sandbox = deque(maxlen=30)
        self.decisions = deque(maxlen=30)
        # Our own posts, to recognize when chat echoes them back
        self.sent = deque(maxlen=20)
        self.sent_ids = deque(maxlen=50)
        self.toned = {}
        self.names_cached = (float("-inf"), {})
        self.journal = Journal(self.context.drive)
        self.speaking = set()
        self.queue = asyncio.Queue(maxsize=500)
        self.cached = (0.0, None)
        self.counters = None
        self.last_activity = time.monotonic()
        self.last_notice = 0.0
        self.unnoticed = 0
        # What the bot said lately, for the repetition filter
        self.said = deque(maxlen=50)
        self.cursor = 0
        self.chat_generation = None
        self.listening = self.enabled("listen") and bool(self.channel)
        self.tail_on_enable = False
        self.twitch_status = {}
        self.background = []
        self.preview_lock = asyncio.Lock()
        self.artifacts = AudioArtifacts()

    @property
    def operations(self):
        return {
            "say": self.test_say,
            "learn": self.memory.learn,
            "remark": self.remark,
            "state": self.state,
            "moderate": self.moderate,
            "trigger": self.trigger_status,
            "deliver": self.deliver,
            "teach": self.teach,
            "owner_conversation": self.teach,
            "lessons": self.teacher.lessons,
            "database": self.database_operation,
            "memory_download": self.memory_download,
            "switch": self.switch,
            "show": self.show,
            "model_status": self.model_status,
            "tts": self.preview,
            "release_audio": self.release_audio,
            "voices": self.voices,
            "setvoice": self.setvoice,
            "say_aloud": self.say_aloud,
            "log": self.decision_log,
            "chat": self.chat_snapshot,
            "event_prompt": self.event_prompt,
            "reset": self.reset,
            "allow_words": self.allow_words,
            "filtered_action": self.filtered_action,
            "announce": self.announce,
        }

    async def configured(self):
        await asyncio.to_thread(self.reload_moderator)
        self.sync_listening()

    def sync_listening(self):
        want = self.enabled("listen") and bool(self.channel)
        if want and not self.listening:
            self.tail_on_enable = True
        self.listening = want
        if not want:
            while not self.queue.empty():
                self.queue.get_nowait()

    async def database_operation(self, action, args=None):
        allowed = {
            "set_chatter_notes",
            "list_chatters",
            "resolve_chatter",
            "chatter",
            "chat_messages",
            "forget_chatter",
            "remove_lesson",
            "filtered",
            "lessons",
            "add_lesson",
            "clear_owner_chat",
        }
        if action not in allowed:
            raise ValueError("Unsupported memory action.")
        return await asyncio.to_thread(
            getattr(self.context.database, action), *(args or [])
        )

    async def memory_download(self, login):
        artifact = await asyncio.to_thread(self.artifacts.reserve, "json")

        def export():
            row = self.context.database.chatter(login)
            if row is None:
                return False
            messages = self.context.database.chat_messages(login, 0, 10000)
            with open(artifact["path"], "w", encoding="utf-8") as output:
                json.dump({"row": row, "messages": messages}, output)
            return True

        try:
            if not await asyncio.to_thread(export):
                await self.release_audio(artifact["id"])
                return {"missing": True}
            return {"artifact": artifact}
        except BaseException:
            await self.release_audio(artifact["id"])
            raise

    async def test_say(self, name, message, real_chat=False):
        reason = await asyncio.to_thread(self.moderator.check, message)
        if reason:
            return {"incoming": reason}
        test = chat_message(name, message)
        prior = list(self.recent if real_chat else self.sandbox)
        result = await self.reply_to(test, prior, test=True)
        if not real_chat:
            self.sandbox.append(test)
            if result["reply"]:
                self.sandbox.append(chat_message("Cynthia", result["reply"], "cynthia"))
        return result

    async def moderate(self, text):
        incoming, outgoing = await asyncio.to_thread(
            lambda: (self.moderator.check(text), self.moderator.check(text, True))
        )
        return {"incoming": incoming, "outgoing": outgoing}

    async def trigger_status(self, text, login):
        from .triggers import REPLY_CHANCES, chance

        config = self.context.config
        kind = classify(config, text, self.own_names())
        return {
            "kind": kind,
            "chance": (
                chance(config, f"llm_reply_{kind}_chance", REPLY_CHANCES[kind])
                if kind
                else None
            ),
            "global_cooldown": self.triggers.cooling(
                self.triggers.last_reply, "llm_reply_cooldown_seconds", 30
            ),
            "user_cooldown": self.triggers.cooling(
                self.triggers.last_user.get(login), "llm_user_cooldown_seconds", 20
            ),
            "may_talk": await self.may_talk(),
        }

    async def switch(self, name=None, enabled=None):
        if name is not None and enabled is not None:
            await self.set_enabled(name, enabled)
        result = await self.show()
        result["may_talk"] = await self.may_talk()
        return result

    async def show(self):
        return {
            "switches": {key: self.enabled(key) for key in TOGGLES},
            "prompt": self.client.prompt,
            "notes": self.client.notes,
            "model": self.client.model,
            "options": self.client.options(),
            "voice": self.voice.name,
            "memory_max_chars": self.memory.max_chars,
            "channel": self.channel,
            "twitch": dict(self.twitch_status),
        }

    async def model_status(self):
        try:
            return {"model": self.client.model, "loaded": await self.client.loaded()}
        except LLMError as exc:
            return {"error": str(exc)}

    async def preview(self, text, on_stream=False):
        async with self.preview_lock:
            started = time.monotonic()
            artifact = None
            try:
                artifact = await asyncio.to_thread(self.artifacts.reserve)
                _, seconds = await self.voice.speak_to_file(text, artifact["path"])
            except asyncio.CancelledError:
                if artifact:
                    await self.release_audio(artifact["id"])
                raise
            except Exception as exc:
                if artifact:
                    await self.release_audio(artifact["id"])
                return {"error": str(exc)}
            result = {
                "artifact": artifact,
                "seconds": seconds,
                "took": time.monotonic() - started,
                "voice": self.voice.name,
            }
            if on_stream:
                try:
                    await self.say_aloud(text)
                    result["played"] = True
                except Exception as exc:
                    result["play_error"] = str(exc)
            return result

    async def release_audio(self, artifact_id):
        return await asyncio.to_thread(self.artifacts.release, artifact_id)

    async def voices(self, fallback=False):
        try:
            catalog = await asyncio.to_thread(self.voice.catalog)
        except Exception as exc:
            if not fallback:
                raise VoiceError(f"Couldn't load the voice list: {exc}") from exc
            catalog = {}
        installed = await asyncio.to_thread(self.voice.installed)
        if not catalog and fallback:
            catalog = {name: {} for name in installed}
        return {"catalog": catalog, "installed": installed, "current": self.voice.name}

    async def setvoice(self, name, speaker=None, speed=None):
        keys = ("tts_voice", "tts_speaker", "tts_speed")
        old = {key: self.context.config.get(key, None) for key in keys}
        changes = {"tts_voice": name.strip(), "tts_speaker": speaker}
        if speed is not None:
            changes["tts_speed"] = speed
        async with self.preview_lock:
            # Validate and synthesize before publishing a durable configuration change.
            self.context.config.update(changes)
            artifact = None
            try:
                artifact = await asyncio.to_thread(self.artifacts.reserve)
                await self.voice.speak_to_file(
                    "Hi chat! This is how I sound now. Let's find that shiny!",
                    artifact["path"],
                )
                await self.context.patch_config(changes)
                return {"artifact": artifact}
            except asyncio.CancelledError:
                self.context.config.update(old)
                if artifact:
                    await self.release_audio(artifact["id"])
                raise
            except Exception as exc:
                self.context.config.update(old)
                if artifact:
                    await self.release_audio(artifact["id"])
                return {"error": str(exc)}

    async def decision_log(self):
        return list(self.decisions)

    async def chat_snapshot(self):
        return {
            "messages": list(self.recent),
            "listening": self.enabled("listen") and bool(self.channel),
        }

    async def reset(self, owner_chat=False):
        self.sandbox.clear()
        if owner_chat:
            await asyncio.to_thread(self.context.database.clear_owner_chat)
        return True

    async def allow_words(self, words):
        allowed = names_list(self.context.config, "llm_allowed_words", [])
        allowed += [word for word in words if word not in allowed]
        await self.context.patch_config({"llm_allowed_words": allowed})
        await self.configured()
        return allowed

    async def filtered_action(self, reason, text):
        from .moderation import LESSONS

        words = await asyncio.to_thread(culprits, self.moderator, text)
        return {
            "lesson": LESSONS.get(reason),
            "words": words if reason == "profanity" else [],
        }

    # -- toggles -------------------------------------------------------------

    def enabled(self, name):
        """Whether a switch (see `TOGGLES`) is on; `all` off turns every one off."""
        if name != "all" and not self.enabled("all"):
            return False
        key, default = TOGGLES[name]
        return flag(self.context.config, key, default)

    async def set_enabled(self, name, on):
        """Flip a switch and apply it now; each keeps its own setting under `all`."""
        await self.context.patch_config({TOGGLES[name][0]: bool(on)})
        self.sync_listening()

    @property
    def channel(self):
        """The Twitch channel to read."""
        return (self.context.env.get("TWITCH_CHANNEL", None) or "").strip().lstrip("#")

    def own_names(self):
        """Logins chat may use for the bot: the account it posts as.

        That is the channel itself only while the bot posts as the broadcaster;
        with a bot account, talking to the streamer isn't talking to the bot.
        """
        status = self.twitch_status
        return [
            (status.get("chat_login") or status.get("login") or self.channel).lower()
        ]

    def note(self, text):
        """Remember a decision for `/llm log`."""
        self.decisions.append((time.time(), text))
        logger.debug(text)

    # -- lifecycle -----------------------------------------------------------

    async def run(self):
        """Start reading chat and watching for events."""
        self.background = [
            asyncio.create_task(self.worker()),
            asyncio.create_task(self.poll_chat()),
            asyncio.create_task(self.periodic(self.watch_events, EVENT_SECONDS)),
            asyncio.create_task(self.periodic(self.learn_memories, MEMORY_SECONDS)),
            asyncio.create_task(self.periodic(self.prune_audio, 60)),
        ]
        while self.ns.run:
            self.ns.heartbeat = time.time()
            await asyncio.sleep(1)

    async def shutdown(self):
        """Stop every background task."""
        tasks = [*self.background, *self.speaking]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.speaker:
            self.speaker.close()
        await asyncio.to_thread(self.artifacts.close)

    async def prune_audio(self):
        await asyncio.to_thread(self.artifacts.prune)

    async def periodic(self, callback, seconds):
        while self.ns.run:
            try:
                await callback()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("LLM background operation failed.")
            await asyncio.sleep(seconds)

    async def poll_chat(self):
        while self.ns.run:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Twitch service unavailable.", exc_info=True)
            await asyncio.sleep(1)

    async def poll_once(self):
        self.sync_listening()
        tail = not self.listening or self.tail_on_enable
        self.twitch_status = (
            await self.context.request("TwitchDaemon", "status", timeout=5) or {}
        )
        batch = await self.context.request(
            "TwitchDaemon",
            "chat_since",
            cursor=self.cursor,
            generation=self.chat_generation,
            tail=tail,
            timeout=5,
        )
        if batch.get("reset"):
            self.recent.clear()
            while not self.queue.empty():
                self.queue.get_nowait()
        self.cursor = batch["cursor"]
        self.chat_generation = batch.get("generation")
        if tail:
            self.tail_on_enable = False
        elif self.enabled("listen") and self.channel and not self.tail_on_enable:
            for event in batch["events"]:
                self.heard(event["kind"], event["data"])

    def heard(self, kind, data):
        """Queue a chat event from the reader for the worker."""
        try:
            self.queue.put_nowait((kind, data))
        except asyncio.QueueFull:
            logger.warning("Chat model is behind; dropped a chat event.")

    async def worker(self):
        """Handle queued chat events one at a time."""
        while True:
            kind, data = await self.queue.get()
            try:
                if kind == "message":
                    if self.enabled("listen"):
                        await self.on_chat(data)
                else:
                    await self.on_delete(data)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Chat model failed to handle a chat %s.", kind)

    # -- state ---------------------------------------------------------------

    async def state(self, max_age=STATE_MAX_AGE):
        """A recent state snapshot, refreshed when older than `max_age` seconds."""
        at, snapshot = self.cached
        if snapshot is None or time.monotonic() - at > max_age:
            snapshot = await self.reader.snapshot()
            self.cached = (time.monotonic(), snapshot)
        return snapshot

    async def may_talk(self):
        """Whether replies go anywhere: an output is on and the stream is live."""
        if not (self.enabled("speak") or self.enabled("voice")):
            return False
        if flag(self.context.config, "llm_speak_offline", False):
            return True
        return bool((await self.state())["stream"]["live"])

    # -- chat ----------------------------------------------------------------

    def own_echo(self, message):
        """Whether `message` is one of the bot's own posts coming back from chat.

        Everything from a dedicated bot account is the bot's. When it posts as
        the broadcaster, who also chats, a post is recognized by its message ID
        or, if chat echoes it before Twitch confirms it, by its text.
        """
        posting = self.own_names()[0]
        if not posting or message["login"] != posting:
            return False
        if posting != self.channel.lower():
            return True
        by_id = bool(message.get("id")) and message["id"] in self.sent_ids
        text = echo_key(message["text"])
        by_text = text in self.sent
        if by_id:
            self.sent_ids.remove(message["id"])
        if by_text:
            self.sent.remove(text)
        return by_id or by_text

    async def on_chat(self, message):
        """Moderate, store and remember a message, then maybe answer it.

        Every message read, and what was done with it, goes in the journal.
        """
        entry = {
            "type": "chat",
            "time": message.get("time"),
            "id": message.get("id"),
            "user": message.get("user"),
            "login": message["login"],
            "text": message["text"],
            "reply_to": message.get("reply_to"),
        }
        try:
            await self.handle_chat(message, entry)
        finally:
            await asyncio.to_thread(self.journal.write, entry)

    async def handle_chat(self, message, entry):
        """`on_chat`'s work; notes the outcome in the journal `entry`."""
        login = message["login"]
        if ignored(self.context.config, login):
            entry["skip"] = "ignored chatter"
            return
        if self.own_echo(message):
            entry["type"] = "own post"
            return
        reason = await asyncio.to_thread(self.moderator.check, message["text"])
        message["flagged"] = entry["flagged"] = reason
        state = await self.state(60)
        await asyncio.to_thread(
            self.context.database.add_chat_message, message, stream_start(state)
        )
        self.last_activity = time.monotonic()
        if aside(message["text"]):
            # (Parenthesized) chat is between people; she doesn't hear it
            entry["skip"] = "aside"
            return
        said = message["text"]
        # She hears a message without its (parenthesized) parts
        message["text"] = heard(said)
        await self.count_tone(message)
        # The streamer is trusted; a flagged word shouldn't hide her from chat
        if reason and not is_streamer(message, self.channel):
            self.note(f"Flagged {message['user']} ({reason}).")
            entry["skip"] = "flagged"
            return
        # "ash (he/him)": pronouns are the one thing read from asides
        entry["pronouns"] = await self.note_pronouns({**message, "text": said})
        prior = list(self.recent)
        self.recent.append(message)
        threshold = float(setting(self.context.config, "llm_repeat_similarity", 0.8))
        # Only repeating what she already answered counts; asking again after
        # being ignored shouldn't make an answer less likely
        answered = [m["text"] for m in prior if m.get("answered")]
        echoes = repeats(message["text"], answered, threshold)
        kind = self.triggers.message(
            login,
            message["text"],
            echoes,
            self.own_names(),
            message.get("reply_to"),
            streamer=self.channel,
        )
        entry["decision"] = dict(self.triggers.decision, repeats=echoes)
        entry["nicknames"] = await self.note_nicknames(message)
        if echoes:
            self.note(f"{message['user']} repeated answered chat ({echoes}x).")
        if kind is None:
            return
        if not await self.may_talk():
            entry["decision"]["skip"] = "outputs off or not live"
            return
        self.note(f"Answering {message['user']} ({kind}).")
        result = await self.reply_to(message, prior)
        entry.update(
            prompt=result["messages"],
            drafts=(result["data"] or {}).get("drafts", []),
            reply=result["reply"],
            dropped=result["dropped"],
        )
        if result["reply"]:
            # A reply to someone talking to her waits out her pause, not skips
            await asyncio.sleep(self.triggers.wait())
            if not self.enabled("listen"):
                entry["decision"]["skip"] = "listening turned off"
                return
            entry["posted"] = await self.deliver(
                result["reply"], reply_to=message["id"], login=login
            )
            if entry["posted"] is not False:
                message["answered"] = True

    async def known_names(self):
        """Names chat uses for known chatters (see `name_index`), cached a minute."""
        if time.monotonic() - self.names_cached[0] > 60:
            names = await asyncio.to_thread(self.context.database.chatter_names)
            self.names_cached = (time.monotonic(), name_index(names))
        return self.names_cached[1]

    async def note_nicknames(self, message):
        """Count words in `message` that look like nicknames for present chatters."""
        login = message["login"]
        bots = {*bot_names(self.context.config), *self.own_names()}
        present = [n for n in self.triggers.seen if n != login and n not in bots]
        if not present:
            return []
        names = await self.known_names()
        found = candidates(message["text"], login, present, [*names, *names.values()])
        for nickname, who in found:
            uses = await asyncio.to_thread(
                self.context.database.add_nickname_use,
                who,
                nickname,
                message.get("time"),
            )
            if uses == NICKNAME_USES:
                self.note(f"New nickname: {nickname} for {who}.")
                self.names_cached = (float("-inf"), {})
        return [{"nickname": n, "login": who} for n, who in found]

    async def note_pronouns(self, message):
        """Keep a message that shows someone's pronouns; returns what it showed.

        Only fixed patterns count: a chatter stating their pronouns, or a
        message clearly about one other chatter (see `pronouns.referenced`).
        """
        login, text = message["login"], message["text"]
        own = stated(text)
        if own:
            found = (login, own, "self")
        else:
            names = await self.known_names()
            bots = [*bot_names(self.context.config), *self.own_names()]
            ref = referenced(text, login, names, bots)
            if ref is None:
                return None
            found = (*ref, "reference")
        await asyncio.to_thread(
            self.context.database.add_pronoun_evidence,
            found[0],
            found[1],
            found[2],
            login,
            text,
            message.get("time"),
        )
        self.note(f"Pronoun evidence: {found[0]} {found[1]} ({found[2]}).")
        return {"login": found[0], "pronouns": found[1], "kind": found[2]}

    async def count_tone(self, message):
        """Count a kind or rude message aimed at the bot, rarely enough to drift.

        Only mentions and replies to the bot count, and each chatter at most
        once per `TONE_GAP_SECONDS`, so one outburst barely moves it.
        """
        login = message["login"]
        aimed = classify(
            self.context.config,
            message["text"],
            self.own_names(),
            message.get("reply_to"),
        )
        found = tone(message["text"]) if aimed == "mention" else None
        now = time.monotonic()
        if found is None or now - self.toned.get(login, -TONE_GAP_SECONDS) < (
            TONE_GAP_SECONDS
        ):
            return
        self.toned[login] = now
        await asyncio.to_thread(self.context.database.count_tone, login, found)

    async def on_delete(self, data):
        """Forget messages a moderator deleted, in the buffer and the database."""
        if not data:
            self.recent.clear()
        elif data.get("id"):
            kept = [m for m in self.recent if m["id"] != data["id"]]
            self.recent = deque(kept, maxlen=self.recent.maxlen)
        else:
            kept = [m for m in self.recent if m["login"] != data.get("login")]
            self.recent = deque(kept, maxlen=self.recent.maxlen)
        if data:
            await asyncio.to_thread(
                self.context.database.delete_chat_messages,
                data.get("id"),
                data.get("login"),
                data.get("user_id"),
            )

    async def prompt_context(self, message, prior):
        """Everything the model sees to answer `message`, as prompt parts."""
        config = self.context.config
        database = self.context.database
        state = await self.state()
        recent = prior[-limit(config, "llm_context_messages", 8) :]
        login = message["login"]
        since = stream_start(state) or time.time() - HISTORY_FALLBACK_SECONDS
        history = await asyncio.to_thread(
            database.chat_messages,
            login,
            since,
            limit(config, "llm_user_history", 8) + 1,
        )
        history = [m for m in history if m["id"] != message["id"] or not m["id"]]
        history = [m for m in history if m["text"] != message["text"]]
        history = [{**m, "text": heard(m["text"])} for m in history]
        history = [m for m in history if m["text"]]
        names = await asyncio.to_thread(database.chatter_names)
        others = mentioned(
            message["text"],
            names,
            exclude=[login],
            count=limit(config, "llm_mentioned_memories", 3),
        )
        rows = await asyncio.to_thread(database.chatters, [login, *others])
        return {
            "lessons": await self.guidance(),
            "state": state,
            "lines": render(state),
            "recent": recent,
            "history": history[-limit(config, "llm_user_history", 8) :],
            "memories": memory_lines(rows, self.channel),
            "present": present_names(recent, login, config),
            "mentioned": others,
            "facts": self.pokedex(
                state, [m["text"] for m in recent[-3:]] + [message["text"]]
            ),
        }

    def pokedex(self, state, texts=()):
        """Pokémon facts for the game, hunt target and what chat just said."""
        return facts(
            texts,
            state["game"]["title"],
            state["hunt"]["target"],
            limit(self.context.config, "llm_pokedex_facts", 6),
        )

    async def guidance(self):
        """Lessons from the owner, plus recent mistakes the filters caught."""
        lines = lesson_lines(await self.teacher.lessons())
        hours = float(setting(self.context.config, "llm_mistake_hours", 24))
        rows = await asyncio.to_thread(
            self.context.database.filtered, time.time() - hours * 3600, 50
        )
        reasons = []
        for row in rows:
            if row["reason"] not in reasons:
                reasons.append(row["reason"])
        if reasons:
            lines.append("Mistakes you made recently that got blocked; avoid them:")
            lines += [
                f"- A message was blocked because {explain(reason)}."
                for reason in reasons[:3]
            ]
        return lines

    def repeated(self, reply):
        """Why `reply` repeats itself or something said lately, or None.

        Phrase loops are always rejected; a reply close to `n` recent ones is
        let through with chance `llm_repeat_allow_chance ** n`.
        """
        config = self.context.config
        if loops(reply):
            return "it kept repeating the same phrase", None
        threshold = float(setting(config, "llm_repeat_similarity", 0.8))
        count = repeats(reply, self.said, threshold)
        if not count:
            return None, None
        allow = float(setting(config, "llm_repeat_allow_chance", 0.2)) ** count
        if self.triggers.rng.random() < allow:
            return None, None
        earlier = similar(reply, self.said, threshold)
        return (
            f'it was nearly the same as something you said lately: "{earlier}"',
            earlier,
        )

    async def check_reply(self, reply, target=None, recent=()):
        """`(reason, explanation)` if a reply can't be sent, else `(None, None)`.

        With the `target` message being answered (and the `recent` chat before
        it), it also checks how the reply treats them and the streamer.
        """
        reason = await asyncio.to_thread(self.moderator.check, reply, True)
        if reason:
            return reason, explain(reason)
        why, _ = self.repeated(reply)
        if why:
            return "repetition", why
        names = await self.known_names()
        word = garbled(
            reply, [*names, *names.values(), self.channel, *self.own_names()]
        )
        if word:
            return "name", (
                f"\"{word}\" isn't anyone's name; write names exactly as they "
                "appear in chat"
            )
        if target is not None:
            problem = reply_problem(reply, target, recent, self.channel)
            if problem:
                return problem
        return None, None

    async def generate(
        self, messages, kind="reply", trigger="", test=False, target=None, recent=()
    ):
        """Ask the model, retrying twice if a filter rejects the reply.

        A blocked reply is logged, reported to the owner (except in tests), and
        the retry is told why it was blocked. Returns `(reply or None, reason
        it was dropped or None, metadata)`.
        """
        reason, data, drafts = None, {"drafts": []}, []
        messages = list(messages)
        for _ in range(ATTEMPTS):
            text, data = await self.client.chat(messages)
            data = {**(data or {}), "drafts": drafts}
            reply = clean_reply(text)
            if not reply:
                reason = "empty"
                drafts.append({"raw": text, "blocked": reason})
                continue
            reason, why = await self.check_reply(reply, target, recent)
            drafts.append({"raw": text, "blocked": reason})
            if reason is None:
                if not test:
                    self.said.append(reply)
                return reply, None, data
            await self.blocked(kind, reason, reply, trigger, notify=not test)
            messages += [
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": f"That message was blocked because {why}. Write a "
                    "different one that follows your rules.",
                },
            ]
        return None, reason, data

    async def blocked(self, kind, reason, text, trigger="", notify=True):
        """Log a blocked model output and tell the owner about it."""
        self.note(f"Blocked a {kind} ({reason}): {text[:80]}")
        entry_id = await asyncio.to_thread(
            self.context.database.add_filtered, kind, reason, text, trigger
        )
        config = self.context.config
        if reason in QUIET_REASONS:
            return
        if reason == "repetition" and not flag(config, "llm_notify_repetition", False):
            return
        if notify and flag(config, "llm_notify_filtered", True):
            await self.notify_blocked(entry_id, kind, reason, text, trigger)

    async def notify_blocked(self, entry_id, kind, reason, text, trigger):
        """DM the owner about a block, at most once per `llm_notify_seconds`."""
        gap = float(setting(self.context.config, "llm_notify_seconds", 60))
        if time.monotonic() - self.last_notice < gap:
            self.unnoticed += 1
            return
        self.last_notice = time.monotonic()
        skipped, self.unnoticed = self.unnoticed, 0
        entry = {
            "id": entry_id,
            "time": time.time(),
            "kind": kind,
            "reason": reason,
            "text": text,
            "trigger": trigger,
        }
        action = await self.filtered_action(reason, text)
        await self.context.notify(
            {"kind": "llm.filtered", "entry": entry, "skipped": skipped, **action}
        )

    def reload_moderator(self):
        """Rebuild the filter after the allowed or blocked words change."""
        config = self.context.config
        self.moderator = Moderator(
            allow=names_list(config, "llm_allowed_words", []),
            block=names_list(config, "llm_blocked_words", []),
        )
        self.memory.moderator = self.moderator

    def fitted(self, build, parts):
        """Messages from `build(parts)`, trimmed to leave room for the reply."""
        config = self.context.config
        budget = (
            int(setting(config, "llm_num_ctx", 4096))
            - int(setting(config, "llm_max_tokens", 80))
            - PROMPT_MARGIN
        )
        messages, used, trimmed = fit(build, parts, budget)
        if trimmed:
            dropped = ", ".join(f"{n} {key}" for key, n in trimmed.items())
            logger.info("Prompt trimmed to ~%d tokens (dropped %s).", used, dropped)
        return messages

    async def reply_to(self, message, prior, test=False):
        """Build context and generate an answer to `message`.

        Returns a dict with `reply`, `dropped`, `messages`, `context` and `data`.
        """
        parts = await self.prompt_context(message, prior)

        def build(p):
            return reply_messages(
                self.client.prompt,
                self.client.notes,
                p["lines"],
                p["memories"],
                p["recent"],
                message,
                p["history"],
                p["present"],
                p["lessons"],
                p["facts"],
                self.channel,
            )

        messages = self.fitted(build, parts)
        try:
            reply, dropped, data = await self.generate(
                messages,
                "reply",
                f"{message['user']}: {message['text']}",
                test,
                target=message,
                recent=parts["recent"],
            )
        except LLMError as e:
            self.note(f"Model error: {e}")
            reply, dropped, data = None, str(e), {}
        return {
            "reply": reply,
            "dropped": dropped,
            "messages": messages,
            "context": parts,
            "data": data,
        }

    async def event_prompt(self, kind="idle", detail="", recent=None):
        """Messages and context parts for a stream-event remark, fitted to the window.

        The system message is the same one replies get, minus per-chatter memories.
        """
        state = await self.state(0)
        recent = list(self.recent) if recent is None else recent
        recent = recent[-limit(self.context.config, "llm_context_messages", 8) :]
        parts = {
            "lines": render(state),
            "recent": recent,
            "lessons": await self.guidance(),
            "facts": self.pokedex(state, [m["text"] for m in recent[-3:]]),
        }

        def build(p):
            return event_messages(
                self.client.prompt,
                self.client.notes,
                p["lines"],
                [],
                p["recent"],
                kind,
                detail,
                p["lessons"],
                p["facts"],
                self.channel,
            )

        return self.fitted(build, parts), parts

    async def remark(self, kind, detail="", recent=None, test=False):
        """Generate a remark about a stream event; same result shape as replies."""
        messages, _ = await self.event_prompt(kind, detail, recent)
        try:
            reply, dropped, data = await self.generate(
                messages, "event", f"{kind} event", test
            )
        except LLMError as e:
            reply, dropped, data = None, str(e), {}
        return {"reply": reply, "dropped": dropped, "messages": messages, "data": data}

    async def deliver(self, text, reply_to=None, login=None, event=False):
        """Send `text` to chat and/or speak it, as switched on.

        Returns whether it was posted to chat, or None when posting is off.
        """
        self.triggers.spoke(login, event=event)
        self.last_activity = time.monotonic()
        self.recent.append(chat_message("Cynthia", text, login="cynthia"))
        posted = None
        if self.enabled("speak"):
            posted = await self.post(text, reply_to)
        if self.enabled("voice"):
            self.speaking.add(asyncio.create_task(self.speak_in_background(text)))
        return posted

    async def post(self, text, reply_to=None):
        """Post `text` to Twitch chat; returns whether it went out."""
        key = echo_key(text)
        self.sent.append(key)
        try:
            message_id = await self.context.request(
                "TwitchDaemon", "post", text=text, reply_to=reply_to
            )
        except Exception as e:
            if key in self.sent:
                self.sent.remove(key)
            self.note(f"Couldn't post to chat: {e}")
            return False
        if message_id:
            self.sent_ids.append(message_id)
        self.note(f"Said: {text}")
        return True

    async def announce(self, key):
        """Post the fixed config message `key` (not the model) while live.

        Used for `twitch_reboot_message` and `twitch_goodbye_message`; skipped
        when it's blank or OBS is known not to be streaming.
        """
        return await self.context.request("TwitchDaemon", "announce", key=key)

    async def speak_in_background(self, text):
        """Speak without raising; failures are already in `/llm log`."""
        try:
            await self.say_aloud(text)
        except Exception:
            pass
        finally:
            self.speaking.discard(asyncio.current_task())

    async def say_aloud(self, text):
        """Read `text` on stream; returns the speech length in seconds."""
        if self.speaker is None:
            self.speaker = Speaker(self.voice, self.context)
        try:
            return await self.speaker.say(text)
        except Exception as e:
            self.note(f"Couldn't speak: {e}")
            raise

    # -- owner conversation -------------------------------------------------

    async def teach(self, owner, text):
        """One owner conversation turn, as Discord text with any lesson changes."""
        try:
            reply, changes = await self.teacher.talk(owner, text)
        except LLMError as e:
            return f"❌ {e}"
        lines = [reply or "…"]
        if changes:
            lines.append("-# " + "\n-# ".join(changes))
        out = "\n".join(lines)
        return out if len(out) <= DISCORD_LIMIT else out[: DISCORD_LIMIT - 1] + "…"

    # -- events and memory ---------------------------------------------------

    def read_counters(self):
        """Current event counters from the shared daemon namespace."""
        uns = self.context.uns
        counts = {kind: getattr(uns, name, 0) or 0 for kind, name in COUNTERS.items()}
        counts["shiny"] = bool(getattr(uns, "nxbt_daemon_stop", False))
        return counts

    async def watch_events(self):
        """Notice hunt events and long silences, and maybe remark on them."""
        try:
            counts = await asyncio.to_thread(self.read_counters)
        except (AttributeError, EOFError, OSError):
            return
        previous, self.counters = self.counters, counts
        if previous is None:
            return
        happened = [
            kind
            for kind in EVENT_ORDER
            if (
                counts[kind] and not previous[kind]
                if kind == "shiny"
                else counts[kind] > previous[kind]
            )
        ]
        idle = time.monotonic() - self.last_activity > self.triggers.idle_seconds()
        if idle:
            happened.append("idle")
        if not self.enabled("events") or not happened or not await self.may_talk():
            return
        for kind in happened:
            if not self.triggers.event(kind):
                continue
            self.note(f"Remarking on {kind}.")
            result = await self.remark(kind)
            entry = {
                "type": "event",
                "event": kind,
                "prompt": result.get("messages"),
                "drafts": (result.get("data") or {}).get("drafts", []),
                "reply": result["reply"],
                "dropped": result.get("dropped"),
            }
            if result["reply"] and self.enabled("events"):
                entry["posted"] = await self.deliver(result["reply"], event=True)
            else:
                self.last_activity = time.monotonic()
            await asyncio.to_thread(self.journal.write, entry)
            return
        if idle:
            self.last_activity = time.monotonic()

    async def learn_memories(self):
        """Update notes for chatters with enough new messages."""
        if not self.enabled("learn") or not self.context.database.database_connected:
            return
        learned = await self.memory.learn_pending()
        if learned:
            self.note("Updated notes for " + ", ".join(learned) + ".")
