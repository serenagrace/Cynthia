"""Owner-only DM commands to control and test the local chat model."""

import asyncio
import io
import json
import os
import time
from contextlib import suppress
from pathlib import Path

import discord
from discord import app_commands

from cynthia.daemons.llm.artifacts import FOLDER as AUDIO_FOLDER
from cynthia.daemons.llm.artifacts import TOKEN as AUDIO_TOKEN
from cynthia.daemons.llm.client import DEFAULT_PROMPT
from cynthia.daemons.llm.memory import beliefs
from cynthia.daemons.llm.moderation import explain
from cynthia.daemons.llm.prompt import estimate_tokens, limit
from cynthia.daemons.llm.pronouns import describe
from cynthia.daemons.llm.state import render
from cynthia.daemons.llm.teach import SECTIONS
from cynthia.daemons.llm.triggers import (
    EVENT_CHANCES,
    chance,
)
from cynthia.utils.auth import OwnerGroup
from cynthia.utils.embeds import BRAND, make_embed
from cynthia.utils.ipc import IPCError

# Discord's limit for a modal text field
FIELD_LIMIT = 4000
NONE = discord.AllowedMentions.none()
EVENT_KINDS = [app_commands.Choice(name=kind, value=kind) for kind in EVENT_CHANCES]

llm = OwnerGroup(name="llm", description="Control and test the local chat model.")


async def request(interaction, operation, *, timeout=None, **arguments):
    """Only transport plain command data; model work belongs to the child."""
    slow = {"say", "remark", "learn", "teach", "tts", "setvoice", "say_aloud"}
    budget = timeout if timeout is not None else (300 if operation in slow else 30)
    return await interaction.client.dman.request(
        "LLMDaemon", operation, timeout=budget, **arguments
    )


async def database(interaction, action, *args):
    return await request(interaction, "database", action=action, args=list(args))


def audio_file(artifact, filename, *, extension="wav"):
    token = artifact["id"]
    if not isinstance(token, str) or not AUDIO_TOKEN.fullmatch(token):
        raise ValueError("Invalid speech attachment identifier.")
    base = Path.cwd() / AUDIO_FOLDER
    path = Path(artifact["path"])
    resolved = path.resolve(strict=True)
    if base.is_symlink() or path.absolute() != resolved:
        raise ValueError("Invalid speech attachment path.")
    relative = resolved.relative_to(base.resolve(strict=True))
    if (
        len(relative.parts) != 2
        or not AUDIO_TOKEN.fullmatch(relative.parts[0])
        or extension not in {"wav", "json"}
        or relative.name != f"{token}.{extension}"
    ):
        raise ValueError("Invalid speech attachment path.")
    descriptor = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW)
    return discord.File(os.fdopen(descriptor, "rb"), filename=filename)


async def send_audio(interaction, text, result, filename):
    artifact = result.get("artifact")
    attachment = None
    try:
        attachment = (
            audio_file(artifact, filename)
            if artifact
            else discord.File(io.BytesIO(result["audio"]), filename=filename)
        )
        await interaction.followup.send(text, file=attachment)
    finally:
        if attachment:
            attachment.close()
        if artifact:
            with suppress(IPCError):
                await request(
                    interaction, "release_audio", artifact_id=artifact["id"], timeout=5
                )


def shorten(text, size):
    """Trim `text` to `size` characters for an embed."""
    return text if len(text) <= size else text[: size - 1] + "…"


def prompt_file(messages, name="prompt.txt"):
    """The full prompt as a text attachment."""
    text = "\n\n".join(f"### {m['role']}\n{m['content']}" for m in messages)
    return discord.File(io.BytesIO(text.encode()), filename=name)


def timing(data):
    """How long the model took, from Ollama's response metadata."""
    seconds = data.get("total_duration", 0) / 1e9
    return f"{seconds:.1f}s" if seconds else "?"


def login_of(name):
    """A Twitch login from a typed name."""
    return name.strip().lstrip("@").lower()


class TextModal(discord.ui.Modal):
    """Edit one long config value, such as the persona or notes."""

    def __init__(self, title, key, label, value, placeholder):
        """Prefill the field with the current value of config `key`."""
        super().__init__(title=title)
        self.key = key
        self.field = discord.ui.TextInput(
            label=label,
            style=discord.TextStyle.paragraph,
            default=value[:FIELD_LIMIT],
            placeholder=placeholder,
            max_length=FIELD_LIMIT,
            required=False,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction):
        """Save the new value; it's written to the config file at shutdown."""
        interaction.client.config.set(self.key, self.field.value.strip())
        await interaction.response.send_message(
            f"✅ Saved `{self.key}` ({len(self.field.value.strip())} characters)."
        )


class NotesModal(discord.ui.Modal):
    """Edit the remembered notes about one chatter."""

    def __init__(self, login, notes, max_chars, view=None):
        """Prefill the chatter's current notes."""
        super().__init__(title=f"Notes on {login}"[:45])
        self.login = login
        self.view = view
        self.field = discord.ui.TextInput(
            label="Notes",
            style=discord.TextStyle.paragraph,
            default=notes[:max_chars],
            max_length=max_chars,
            required=False,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction):
        """Store the edited notes in the database."""
        await interaction.response.defer(thinking=True)
        await database(
            interaction,
            "set_chatter_notes",
            self.login,
            self.field.value.strip(),
        )
        if self.view is not None:
            self.view.notes = self.field.value.strip()
        await interaction.followup.send(f"✅ Saved notes on `{self.login}`.")


# -- trying it out -------------------------------------------------------------


@llm.command(name="say", description="Send a test chat message through the pipeline.")
@app_commands.describe(
    message="What the chatter says",
    user="Chatter the model sees; a real login uses their memory and history",
    show_prompt="Attach the full prompt the model got",
    real_chat="Use the real recent chat instead of the test conversation",
    send="Also send the reply to Twitch chat / voice if they're switched on",
)
async def say(
    interaction: discord.Interaction,
    message: str,
    user: str = None,
    show_prompt: bool = False,
    real_chat: bool = False,
    send: bool = False,
):
    """Answer `message` as if `user` typed it, without storing anything."""
    name = (user or interaction.user.display_name).strip().lstrip("@")[:25]
    await interaction.response.defer(thinking=True)
    result = await request(
        interaction, "say", name=name, message=message, real_chat=real_chat
    )
    reason = result.get("incoming")
    if reason:
        await interaction.followup.send(
            f"🚫 Incoming moderation would flag this ({reason}); it wouldn't be "
            "answered or learned from."
        )
        return
    lines = [f"**{discord.utils.escape_markdown(name)}:** {message}"]
    if result["reply"]:
        lines.append(f"**Cynthia:** {result['reply']}")
    else:
        lines.append(f"🚫 No reply ({result['dropped']}).")
    parts = result["context"]
    used = [
        f"{len(parts['recent'])} recent",
        f"{len(parts['history'])} earlier from them",
        f"{len(parts['memories'])} memories",
    ]
    if parts["mentioned"]:
        used.append("mentioned " + ", ".join(parts["mentioned"]))
    lines.append(f"-# {timing(result['data'])} · " + " · ".join(used))
    files = [prompt_file(result["messages"])] if show_prompt else []
    await interaction.followup.send(
        "\n".join(lines), files=files, allowed_mentions=NONE
    )
    if send and result["reply"]:
        await request(interaction, "deliver", text=result["reply"], login=name.lower())


@llm.command(name="event", description="Have the model remark on a stream event.")
@app_commands.describe(
    kind="Which event to pretend happened",
    show_prompt="Attach the full prompt the model got",
    send="Also send it to Twitch chat / voice if they're switched on",
)
@app_commands.choices(kind=EVENT_KINDS)
async def event(
    interaction: discord.Interaction,
    kind: app_commands.Choice[str],
    show_prompt: bool = False,
    send: bool = False,
):
    """Generate the remark the bot would make for an event."""
    await interaction.response.defer(thinking=True)
    result = await request(interaction, "remark", kind=kind.value, test=True)
    odds = chance(
        interaction.client.config,
        f"llm_event_{kind.value}_chance",
        EVENT_CHANCES[kind.value],
    )
    text = (
        f"**Cynthia:** {result['reply']}"
        if result["reply"]
        else f"🚫 No remark ({result['dropped']})."
    )
    files = [prompt_file(result["messages"])] if show_prompt else []
    await interaction.followup.send(
        f"{text}\n-# {timing(result['data'])} · live chance {odds:.0%}",
        files=files,
        allowed_mentions=NONE,
    )
    if send and result["reply"]:
        await request(interaction, "deliver", text=result["reply"], event=True)


@llm.command(name="state", description="Show the live state the model is told about.")
async def state(interaction: discord.Interaction):
    """Show the rendered state and the raw snapshot."""
    await interaction.response.defer(thinking=True)
    snapshot = await request(interaction, "state", max_age=0)
    raw = json.dumps(snapshot, indent=2, default=str)
    await interaction.followup.send(
        embed=make_embed(
            "Right now", shorten("\n".join(render(snapshot)), 4000), color=BRAND
        ),
        file=discord.File(io.BytesIO(raw.encode()), filename="state.json"),
    )


@llm.command(name="moderate", description="Check text against the chat filter.")
@app_commands.describe(text="Text to check")
async def moderate(interaction: discord.Interaction, text: str):
    """Show how the filter treats `text` as incoming chat and as a reply."""
    await interaction.response.defer(thinking=True)
    result = await request(interaction, "moderate", text=text)
    incoming, outgoing = result["incoming"], result["outgoing"]
    await interaction.followup.send(
        f"Incoming chat: {'🚫 ' + incoming if incoming else '✅ clean'}\n"
        f"Model reply: {'🚫 ' + outgoing if outgoing else '✅ clean'}"
    )


@llm.command(name="trigger", description="Check whether a message would get a reply.")
@app_commands.describe(text="Chat message", user="Who sends it")
async def trigger(interaction: discord.Interaction, text: str, user: str = "viewer"):
    """Explain the trigger decision for `text` without rolling or replying."""
    login = login_of(user)
    await interaction.response.defer(thinking=True)
    result = await request(interaction, "trigger", text=text, login=login)
    kind = result["kind"]
    lines = [f"Kind: **{kind or 'never answered'}**"]
    if kind:
        odds = result["chance"]
        lines.append(f"Chance: {odds:.0%} (`llm_reply_{kind}_chance`)")
    if result["global_cooldown"]:
        lines.append("⏳ The global cooldown is running (mentions skip it).")
    if result["user_cooldown"]:
        lines.append(f"⏳ `{login}`'s cooldown is running.")
    if not result["may_talk"]:
        lines.append("🔇 Nothing would be sent: speak/voice are off or not live.")
    await interaction.followup.send("\n".join(lines))


# -- chatter memory ------------------------------------------------------------


async def chatter_names(interaction: discord.Interaction, current: str):
    """Autocomplete known Twitch chatters."""
    try:
        async with asyncio.timeout(2):
            rows, _ = await request(
                interaction,
                "database",
                action="list_chatters",
                args=[current.strip().lstrip("@"), 25],
                timeout=1.5,
            )
    except (IPCError, TimeoutError):
        return []
    return [
        app_commands.Choice(name=row["display"] or row["login"], value=row["login"])
        for row in rows
    ]


async def resolve(interaction, user):
    """The login for a login, display name or common nickname."""
    login = login_of(user)
    found = await database(interaction, "resolve_chatter", login)
    return found or login


def memory_embed(row, recent):
    """A chatter's notes, stats and latest messages."""
    said = "\n".join(f"> {m['text']}" for m in recent) or "—"
    learned = row["learned_until"] or 0
    return make_embed(
        row["display"] or row["login"],
        shorten(row["notes"] or "No notes yet.", 4000),
        color=BRAND,
        fields=[
            ("Login", f"`{row['login']}`"),
            ("Messages", row["message_count"] or 0),
            ("Streams", row["streams"] or 0),
            (
                "Pronouns",
                f"{describe(row.get('pronoun_evidence') or []) or 'unknown (they/them)'}"
                f" · {len(row.get('pronoun_evidence') or [])} clues",
            ),
            ("Nicknames", nickname_text(row) or "none"),
            (
                "Others say (unconfirmed)",
                shorten(
                    "\n".join(
                        f"~{round(sure * 100)}% {fact} (by {', '.join(by)})"
                        for fact, sure, by in beliefs(row.get("hearsay") or [])[:5]
                    )
                    or "nothing",
                    1000,
                ),
                False,
            ),
            (
                "Tone to Cynthia",
                f"{row.get('kind_count') or 0} kind · {row.get('rude_count') or 0} rude",
            ),
            ("First seen", f"<t:{int(row['first_seen'] or 0)}:R>"),
            ("Last seen", f"<t:{int(row['last_seen'] or 0)}:R>"),
            ("Learned up to", f"<t:{int(learned)}:R>" if learned else "never"),
            ("Recent messages", shorten(said, 1000), False),
        ],
    )


def nickname_text(row):
    """A chatter's nicknames with use counts; established ones first."""
    nicks = sorted(row.get("nicknames") or [], key=lambda n: -n["uses"])
    return ", ".join(f"{n['nickname']} ×{n['uses']}" for n in nicks[:10])


def memory_file(row, messages):
    """A chatter's notes and stored messages as a text attachment."""
    lines = [
        f"# {row['display'] or row['login']} ({row['login']})",
        "",
        "## Notes",
        row["notes"] or "(none)",
        "",
        f"## Pronoun clues ({len(row.get('pronoun_evidence') or [])})",
        *(
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(e['time']))} "
            f"{e['pronouns']} ({e['kind']}, by {e['by_login']}): {e['text']}"
            for e in row.get("pronoun_evidence") or []
        ),
        "",
        f"## Nicknames: {nickname_text(row) or 'none'}",
        "",
        f"## What others said, unconfirmed ({len(row.get('hearsay') or [])})",
        *(
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(h['time']))} "
            f"{h['fact']} (by {h['by_login']}: \"{h['quote']}\")"
            for h in row.get("hearsay") or []
        ),
        "",
        f"## Messages ({len(messages)})",
    ]
    lines += [
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(m['time']))} {m['text']}"
        for m in messages
    ]
    return discord.File(
        io.BytesIO("\n".join(lines).encode()), filename=f"{row['login']}.txt"
    )


class MemoryView(discord.ui.View):
    """Buttons to edit, refresh, download or forget one chatter's memory."""

    def __init__(self, login, max_chars, notes=""):
        """Act on `login`; notes are capped at `max_chars`."""
        super().__init__(timeout=900)
        self.login = login
        self.max_chars = max_chars
        self.notes = notes
        self.confirming = False

    async def row(self, interaction):
        """The chatter's current memory row."""
        return await database(interaction, "chatter", self.login)

    @discord.ui.button(
        label="Edit notes", emoji="✏️", style=discord.ButtonStyle.primary
    )
    async def edit(self, interaction: discord.Interaction, _button):
        """Edit the displayed notes snapshot; Refresh updates it."""
        await interaction.response.send_modal(
            NotesModal(self.login, self.notes, self.max_chars, view=self)
        )

    @discord.ui.button(label="Refresh", emoji="🔄")
    async def refresh(self, interaction: discord.Interaction, _button):
        """Show the latest notes and messages."""
        await interaction.response.defer()
        row = await self.row(interaction)
        if row is None:
            await interaction.edit_original_response(
                content=f"`{self.login}` is forgotten.", embed=None, view=None
            )
            return
        recent = await database(interaction, "chat_messages", self.login, 0, 5)
        self.notes = row["notes"] or ""
        await interaction.edit_original_response(embed=memory_embed(row, recent))

    @discord.ui.button(label="Download", emoji="📄")
    async def download(self, interaction: discord.Interaction, _button):
        """Attach the notes and every stored message as a text file."""
        await interaction.response.defer(thinking=True)
        result = await request(interaction, "memory_download", login=self.login)
        if result.get("missing"):
            await interaction.followup.send(f"I don't know `{self.login}`.")
            return
        artifact = result["artifact"]
        source = None
        attachment = None
        try:
            source = audio_file(artifact, "memory.json", extension="json")
            data = await asyncio.to_thread(json.load, source.fp)
            attachment = memory_file(data["row"], data["messages"])
            await interaction.followup.send(file=attachment)
        finally:
            if source:
                source.close()
            if attachment:
                attachment.close()
            with suppress(IPCError):
                await request(
                    interaction, "release_audio", artifact_id=artifact["id"], timeout=5
                )

    @discord.ui.button(label="Forget", emoji="🧹", style=discord.ButtonStyle.danger)
    async def forget(self, interaction: discord.Interaction, button):
        """Delete the chatter's memory after a second click."""
        if not self.confirming:
            self.confirming = True
            button.label = "Click again to forget"
            await interaction.response.edit_message(view=self)
            return
        await interaction.response.defer()
        await database(interaction, "forget_chatter", self.login)
        await interaction.edit_original_response(
            content=f"🧹 Forgot `{self.login}`.", embed=None, view=None
        )


@llm.command(
    name="memory", description="View and edit what's remembered about a chatter."
)
@app_commands.describe(user="Twitch login")
@app_commands.autocomplete(user=chatter_names)
async def memory(interaction: discord.Interaction, user: str):
    """Show a chatter's notes with buttons to edit, download or forget them."""
    await interaction.response.defer(thinking=True)
    login = await resolve(interaction, user)
    row = await database(interaction, "chatter", login)
    info = await request(interaction, "show")
    view = MemoryView(login, info["memory_max_chars"], (row or {}).get("notes") or "")
    if row is None:
        await interaction.followup.send(
            f"I don't know `{login}` yet; add notes to start their memory.",
            view=view,
        )
        return
    recent = await database(interaction, "chat_messages", login, 0, 5)
    await interaction.followup.send(
        embed=memory_embed(row, recent), view=view, allowed_mentions=NONE
    )


@llm.command(name="memories", description="List the chatters the model remembers.")
@app_commands.describe(search="Filter by name or notes", page="Page number")
async def memories(
    interaction: discord.Interaction,
    search: str = "",
    page: app_commands.Range[int, 1, 1000] = 1,
):
    """List chatters, most recently seen first."""
    await interaction.response.defer(thinking=True)
    per_page = 15
    rows, total = await database(
        interaction,
        "list_chatters",
        search.strip(),
        per_page,
        (page - 1) * per_page,
    )
    lines = [
        f"**{discord.utils.escape_markdown(r['display'] or r['login'])}** · "
        f"{r['message_count'] or 0} msgs · <t:{int(r['last_seen'] or 0)}:R>\n"
        f"-# {shorten(r['notes'] or 'no notes yet', 150)}"
        for r in rows
    ]
    pages = max((total + per_page - 1) // per_page, 1)
    embed = make_embed(
        f"Chatters ({total})",
        shorten("\n".join(lines) or "Nobody yet.", 4000),
        color=BRAND,
    )
    embed.set_footer(text=f"Page {page}/{pages} · /llm memory <login> to edit")
    await interaction.followup.send(embed=embed, allowed_mentions=NONE)


@llm.command(
    name="learn", description="Update a chatter's notes from their new messages now."
)
@app_commands.describe(user="Twitch login")
@app_commands.autocomplete(user=chatter_names)
async def learn(interaction: discord.Interaction, user: str):
    """Run the memory update for one chatter immediately."""
    await interaction.response.defer(thinking=True)
    login = await resolve(interaction, user)
    try:
        notes = await request(interaction, "learn", login=login)
    except IPCError as e:
        await interaction.followup.send(f"❌ {e}")
        return
    if notes is None:
        await interaction.followup.send(f"Nothing new to learn about `{login}`.")
        return
    await interaction.followup.send(
        f"📝 Notes on `{login}`:\n{notes or '(none)'}", allowed_mentions=NONE
    )


# -- teaching ------------------------------------------------------------------


@llm.command(
    name="teach", description="Talk with Cynthia; she remembers what you teach her."
)
@app_commands.describe(message="What you want to tell her")
async def teach(interaction: discord.Interaction, message: str):
    """One owner conversation turn; lesson changes are listed under the reply."""
    await interaction.response.defer(thinking=True)
    text = await request(
        interaction, "teach", owner=interaction.user.display_name, text=message
    )
    await interaction.followup.send(
        f"> {shorten(message, 300)}\n{text}"[:2000], allowed_mentions=NONE
    )


@llm.command(name="lessons", description="List what you've taught Cynthia.")
async def lessons(interaction: discord.Interaction):
    """List lessons with their ids, grouped by section."""
    await interaction.response.defer(thinking=True)
    rows = await request(interaction, "lessons")
    lines = []
    for section, title in SECTIONS.items():
        texts = [f"`{r['id']}` {r['text']}" for r in rows if r["section"] == section]
        if texts:
            lines += [f"**{title}**", *texts, ""]
    embed = make_embed(
        f"Lessons ({len(rows)})",
        shorten("\n".join(lines) or "Nothing yet; try `/llm teach`.", 4000),
        color=BRAND,
    )
    embed.set_footer(text="/llm unlearn <id> removes one · /llm teach changes them")
    await interaction.followup.send(embed=embed, allowed_mentions=NONE)


@llm.command(name="unlearn", description="Remove one lesson by its id.")
@app_commands.describe(lesson="Lesson id from /llm lessons")
async def unlearn(interaction: discord.Interaction, lesson: int):
    """Delete a lesson."""
    await interaction.response.defer(thinking=True)
    gone = await database(interaction, "remove_lesson", lesson)
    await interaction.followup.send(
        f"➖ Removed lesson `{lesson}`." if gone else f"No lesson `{lesson}`."
    )


# -- filtered replies ----------------------------------------------------------


def filtered_embed(entry, skipped=0):
    """Describe a blocked model output for the owner."""
    embed = make_embed(
        f"🚫 Blocked a {entry['kind']} ({entry['reason']})",
        shorten(entry["text"], 1500),
        color=discord.Color.orange(),
        fields=[
            ("Why", f"Because {explain(entry['reason'])}.", False),
            ("Answering", shorten(entry.get("trigger") or "—", 1000), False),
        ],
    )
    footer = f"#{entry.get('id') or '?'} · it was told why and tried again"
    if skipped:
        footer += f" · {skipped} more since the last notice (/llm filtered)"
    embed.set_footer(text=footer)
    embed.timestamp = discord.utils.utcnow()
    return embed


def format_filtered_notice(event):
    """Convert child-produced notice data to Discord presentation kwargs."""
    entry = event["entry"]
    return {
        "embed": filtered_embed(entry, event.get("skipped", 0)),
        "view": FilteredView(
            entry["reason"],
            entry["text"],
            lesson=event.get("lesson"),
            words=event.get("words") or [],
        ),
    }


async def filtered_notification(bot, entry, skipped=0, lesson=None, words=()):
    """Present a child-produced moderation result without running its filter."""
    owner = await bot.fetch_user(int(bot.owner))
    await owner.send(
        **format_filtered_notice(
            {
                "entry": entry,
                "skipped": skipped,
                "lesson": lesson,
                "words": words,
            }
        )
    )
    return True


class FilteredView(discord.ui.View):
    """Turn a blocked reply into a lesson, or allow words the filter caught."""

    def __init__(self, reason, text, *, lesson=None, words=()):
        """Offer actions for one blocked `text`."""
        super().__init__(timeout=24 * 3600)
        self.lesson = lesson
        self.words = list(words)
        if not self.lesson:
            self.remove_item(self.teach)
        if not self.words:
            self.remove_item(self.allow)
        else:
            self.allow.label = shorten("Allow " + ", ".join(self.words), 80)

    @discord.ui.button(label="Make it a lesson", emoji="📚")
    async def teach(self, interaction: discord.Interaction, button):
        """Store the rule this reply broke as a behavior lesson."""
        await interaction.response.defer()
        existing = await database(interaction, "lessons")
        if any(row["text"] == self.lesson for row in existing):
            text = "Cynthia already has that lesson."
        else:
            lesson_id = await database(
                interaction, "add_lesson", "behavior", self.lesson
            )
            text = f"📚 Added lesson `{lesson_id}`: {self.lesson}"
        button.disabled = True
        await interaction.edit_original_response(view=self)
        await interaction.followup.send(text)

    @discord.ui.button(label="Allow", emoji="✅", style=discord.ButtonStyle.secondary)
    async def allow(self, interaction: discord.Interaction, button):
        """Let these words through the filter from now on (a false positive)."""
        await interaction.response.defer()
        await request(interaction, "allow_words", words=self.words)
        button.disabled = True
        await interaction.edit_original_response(view=self)
        await interaction.followup.send(
            "✅ Allowed " + ", ".join(f"`{w}`" for w in self.words) + "."
        )


@llm.command(name="filtered", description="Show replies the filters blocked lately.")
@app_commands.describe(hours="How far back to look")
async def filtered(
    interaction: discord.Interaction, hours: app_commands.Range[int, 1, 720] = 24
):
    """List recent blocked outputs with their reasons."""
    await interaction.response.defer(thinking=True)
    rows = await database(interaction, "filtered", time.time() - hours * 3600, 20)
    lines = [
        f"<t:{int(r['time'])}:R> **{r['reason']}** ({r['kind']}) "
        f"{shorten(r['text'], 150)}"
        for r in rows
    ]
    embed = make_embed(
        f"Blocked in the last {hours}h ({len(rows)})",
        shorten("\n".join(lines) or "Nothing was blocked.", 4000),
        color=BRAND,
    )
    await interaction.followup.send(embed=embed, allowed_mentions=NONE)


# -- switches ------------------------------------------------------------------

SWITCHES = {
    "all": "Everything at once (reading, learning, posting, events, voice, DMs)",
    "listen": "Reading Twitch chat",
    "learn": "Learning chatter memories",
    "speak": "Posting replies in Twitch chat",
    "events": "Spontaneous event and idle comments",
    "voice": "Speaking replies on stream",
    "talk": "Talking with you in plain DMs",
}


@llm.command(
    name="switch",
    description="Turn the chat model on/off, or switch reading, learning, replies, events, voice or DMs.",
)
@app_commands.describe(name="What to switch", enabled="On or off; leave empty to check")
@app_commands.choices(
    name=[app_commands.Choice(name=v, value=k) for k, v in SWITCHES.items()]
)
async def switch(
    interaction: discord.Interaction,
    name: app_commands.Choice[str] = None,
    enabled: bool = None,
):
    """Show every switch, or show/set one."""
    await interaction.response.defer(thinking=True)
    info = await request(
        interaction, "switch", name=name.value if name else None, enabled=enabled
    )
    switches = info["switches"]
    if name is None:
        await interaction.followup.send(
            "\n".join(
                f"{'✅' if switches[key] else '❌'} {label} (`{key}`)"
                for key, label in SWITCHES.items()
            )
        )
        return
    key = name.value
    on = switches[key]
    text = f"{SWITCHES[key]} is **{'on' if on else 'off'}**."
    if key != "all" and not switches["all"]:
        text += (
            "\n-# Everything is off with the `all` switch; this applies once it's on."
        )
    if key == "all" and on:
        text += "\n" + ", ".join(
            f"{k} {'✅' if switches[k] else '❌'}" for k in SWITCHES if k != "all"
        )
    twitch = info["twitch"]
    posting_authorized = (
        twitch.get("chat_authorized")
        if twitch.get("chat_login")
        else twitch.get("authorized")
    )
    if key == "speak" and on and not posting_authorized:
        auth_command = "/twitch botauth" if twitch.get("chat_login") else "/twitch auth"
        text += f"\n⚠️ Twitch isn't authorized for posting; run `{auth_command}`."
    if key == "listen" and on and not info["channel"]:
        text += "\n⚠️ `TWITCH_CHANNEL` isn't set in `.env`."
    if key in ("speak", "voice") and on and not info["may_talk"]:
        text += "\n-# Only while live (set `llm_speak_offline` to talk offline)."
    if key == "talk" and on:
        text += "\n-# Message me here without a `/` and I'll answer and learn."
    await interaction.followup.send(text)


# -- text to speech ------------------------------------------------------------


@llm.command(name="tts", description="Hear text in Cynthia's voice.")
@app_commands.describe(
    text="What to say",
    on_stream="Also play it on stream through OBS",
)
async def tts(interaction: discord.Interaction, text: str, on_stream: bool = False):
    """Synthesize `text` and attach it; optionally play it on stream."""
    await interaction.response.defer(thinking=True)
    try:
        result = await request(interaction, "tts", text=text, on_stream=on_stream)
    except IPCError as e:
        await interaction.followup.send(f"❌ {e}")
        return
    if result.get("error"):
        await interaction.followup.send(f"❌ {result['error']}")
        return
    note = f"-# `{result['voice']}` · {result['seconds']:.1f}s of speech in {result['took']:.1f}s"
    if on_stream:
        if result.get("played"):
            note += " · played on stream"
        else:
            note += f" · ❌ couldn't play on stream: {result.get('play_error')}"
    await send_audio(interaction, note, result, "preview.wav")


@llm.command(name="voices", description="List Piper voices you can pick.")
@app_commands.describe(language="Language code prefix, like en_US, en_GB or en")
async def voices(interaction: discord.Interaction, language: str = "en"):
    """List downloadable voices for a language."""
    await interaction.response.defer(thinking=True)
    try:
        info = await request(interaction, "voices")
        catalog = info["catalog"]
    except Exception as e:
        await interaction.followup.send(f"❌ Couldn't load the voice list: {e}")
        return
    installed = set(info["installed"])
    names = sorted(n for n in catalog if n.lower().startswith(language.lower()))
    lines = []
    for name in names:
        speakers = catalog[name].get("num_speakers", 1)
        extra = f" ({speakers} speakers)" if speakers > 1 else ""
        mark = "✅ " if name in installed else ""
        current = " ← current" if name == info["current"] else ""
        lines.append(f"{mark}`{name}`{extra}{current}")
    text = "\n".join(lines) or "No voices match."
    embed = make_embed(f"Voices ({len(names)})", shorten(text, 4000), color=BRAND)
    embed.set_footer(text="Previews: rhasspy.github.io/piper-samples · /llm setvoice")
    await interaction.followup.send(embed=embed)


async def voice_names(interaction: discord.Interaction, current: str):
    """Autocomplete Piper voice names."""
    try:
        async with asyncio.timeout(2):
            info = await request(interaction, "voices", fallback=True, timeout=1.5)
        catalog = info["catalog"]
    except Exception:
        return []
    current = current.lower()
    names = [n for n in sorted(catalog) if current in n.lower()]
    return [app_commands.Choice(name=n, value=n) for n in names[:25]]


@llm.command(
    name="setvoice", description="Pick Cynthia's voice (downloads it if needed)."
)
@app_commands.describe(
    name="Piper voice, like en_US-amy-medium",
    speaker="Speaker number for multi-speaker voices",
    speed="Speaking speed (1.0 is normal)",
)
@app_commands.autocomplete(name=voice_names)
async def setvoice(
    interaction: discord.Interaction,
    name: str,
    speaker: app_commands.Range[int, 0, 999] = None,
    speed: app_commands.Range[float, 0.5, 2.0] = None,
):
    """Switch voices and play a sample."""
    await interaction.response.defer(thinking=True)
    try:
        result = await request(
            interaction, "setvoice", name=name, speaker=speaker, speed=speed
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Kept the old voice: {e}")
        return
    if result.get("error"):
        await interaction.followup.send(f"❌ Kept the old voice: {result['error']}")
        return
    await send_audio(
        interaction,
        f"🗣️ Voice set to `{name}`" + (f" (speaker {speaker})" if speaker else ""),
        result,
        "sample.wav",
    )


# -- inspecting ----------------------------------------------------------------


@llm.command(name="log", description="Show the model's recent decisions.")
async def log(interaction: discord.Interaction):
    """List why recent messages were answered, skipped or dropped."""
    await interaction.response.defer(thinking=True)
    decisions = await request(interaction, "log")
    lines = [f"<t:{int(at)}:T> {text}" for at, text in decisions]
    await interaction.followup.send(
        embed=make_embed(
            "Recent decisions",
            shorten("\n".join(lines[-25:]) or "Nothing yet.", 4000),
            color=BRAND,
        ),
        allowed_mentions=NONE,
    )


@llm.command(name="chat", description="Show the recent Twitch chat the model sees.")
async def chat(interaction: discord.Interaction):
    """List the buffered clean chat messages."""
    await interaction.response.defer(thinking=True)
    info = await request(interaction, "chat")
    count = limit(interaction.client.config, "llm_context_messages", 8)
    lines = [
        f"**{discord.utils.escape_markdown(m['user'])}:** {m['text']}"
        for m in info["messages"][-max(count, 15) :]
    ]
    listening = "listening" if info["listening"] else "not listening"
    embed = make_embed(
        f"Recent chat ({listening})",
        shorten("\n".join(lines) or "Nothing yet.", 4000),
        color=BRAND,
    )
    embed.set_footer(text=f"The newest {count} are used as context")
    await interaction.followup.send(embed=embed, allowed_mentions=NONE)


@llm.command(name="prompt", description="Edit the model's persona (system prompt).")
@app_commands.describe(default="Restore the built-in persona instead of editing")
async def prompt(interaction: discord.Interaction, default: bool = False):
    """Open an editor for the system prompt, or restore the default."""
    if default:
        interaction.client.config.set("llm_system_prompt", "")
        await interaction.response.send_message("✅ Restored the default persona.")
        return
    await interaction.response.send_modal(
        TextModal(
            "Edit persona",
            "llm_system_prompt",
            "System prompt",
            str(interaction.client.config.get("llm_system_prompt", "") or "").strip()
            or DEFAULT_PROMPT,
            "Who the model is and how it talks",
        )
    )


@llm.command(
    name="sysprompt", description="Show the full system prompt the model gets now."
)
async def sysprompt(interaction: discord.Interaction):
    """Assemble the live system message without asking the model anything."""
    await interaction.response.defer(thinking=True)
    messages, parts = await request(interaction, "event_prompt")
    system = messages[0]["content"]
    counts = [
        f"{len(parts['lessons'])} lessons",
        f"{len(parts['lines'])} state lines",
        f"{len(parts['facts'])} Pokémon facts",
    ]
    await interaction.followup.send(
        f"{len(system):,} characters, ~{estimate_tokens(messages[:1]):,} tokens · "
        + " · ".join(counts)
        + "\n-# Replies also add memories of the chatter and anyone they name.",
        file=discord.File(io.BytesIO(system.encode()), filename="system_prompt.txt"),
        allowed_mentions=NONE,
    )


@llm.command(name="context", description="Edit notes about the stream and channel.")
async def context(interaction: discord.Interaction):
    """Open an editor for the notes added under the system prompt."""
    await interaction.response.send_modal(
        TextModal(
            "Edit notes",
            "llm_context",
            "Notes",
            str(interaction.client.config.get("llm_context", "") or "").strip(),
            "What the channel is about, running jokes, schedule…",
        )
    )


@llm.command(name="show", description="Show the persona, notes and switches.")
async def show(interaction: discord.Interaction):
    """Show what the model is given and how it's set up."""
    await interaction.response.defer(thinking=True)
    info = await request(interaction, "show")
    options = info["options"]
    switches = " · ".join(
        f"{name} {'✅' if info['switches'][name] else '❌'}" for name in SWITCHES
    )
    embeds = [
        make_embed(
            "Persona",
            shorten(info["prompt"], 4000),
            color=BRAND,
            fields=[
                ("Switches", switches),
                ("Model", info["model"]),
                ("Voice", info["voice"]),
                ("Temperature", options["temperature"]),
                ("Max tokens", options["num_predict"]),
                ("Context window", options["num_ctx"]),
            ],
        ),
        make_embed("Notes", shorten(info["notes"] or "—", 4000), color=BRAND),
    ]
    await interaction.followup.send(embeds=embeds, allowed_mentions=NONE)


@llm.command(name="reset", description="Clear the /llm say test conversation.")
@app_commands.describe(
    owner_chat="Also clear your teaching conversation (lessons stay)"
)
async def reset(interaction: discord.Interaction, owner_chat: bool = False):
    """Clear the test conversation so the next `/llm say` starts fresh."""
    await interaction.response.defer(thinking=True)
    await request(interaction, "reset", owner_chat=owner_chat)
    text = "🧹 Test conversation cleared."
    if owner_chat:
        text += " Our teaching conversation too; your lessons are kept."
    await interaction.followup.send(text)


@llm.command(name="status", description="Check the model server and GPU memory.")
async def status(interaction: discord.Interaction):
    """Report whether Ollama is reachable and how the model is loaded."""
    await interaction.response.defer(thinking=True)
    try:
        result = await request(interaction, "model_status")
    except IPCError as e:
        await interaction.followup.send(f"❌ {e}")
        return
    if result.get("error"):
        await interaction.followup.send(f"❌ {result['error']}")
        return
    entry, model = result["loaded"], result["model"]
    if entry is None:
        await interaction.followup.send(
            f"Ollama is running; `{model}` loads on the next message."
        )
        return
    size = entry.get("size", 0)
    vram = entry.get("size_vram", 0)
    share = f"{vram / size:.0%}" if size else "?"
    await interaction.followup.send(
        f"✅ `{model}` is loaded: {vram / 2**30:.2f} GB in VRAM "
        f"({share} on the GPU)."
    )


__application__ = llm
