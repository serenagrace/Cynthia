# Discord cogs

Cogs are event-driven Discord extensions in `cynthia/bot/cogs/`. `Bot` walks
this tree recursively, imports each module except package/underscore files,
and calls its `async def setup(bot)` function. A cog's `cog_load`/`cog_unload`
hooks own its background tasks and listeners; unload should cancel and await
tasks so reload and bot shutdown do not leave duplicate workers.

The three discovered cog modules are listed below. Command registration is
separate: slash-command modules live in
[`applications/`](../applications/README.md). Shared command and cog
conventions are in the [development guide](../../development.md).

| Module / cog | Responsibility |
| --- | --- |
| [`bouncer.py` — `BouncerCog`](bouncer.md) | Member screening and moderation decisions. |
| [`music.py` — `MusicCog`](music.md) | Discord voice-player housekeeping. |
| [`status.py` — `StatusCog`](status.md) | Presence, drive status files, and owner alerts. |

OBS, Twitch and LLM work is owned by [daemon packages](../daemons/README.md).
The bot retains Discord authorization, interaction formatting, owner-message
delivery and a bounded owner-conversation adapter. It does not execute those
subsystems or sample the capture ring in bot-owned workers.

When adding a cog, keep one owner for each long-running task, cancel it during
unload, and use `interaction.client`/`bot` services instead of constructing
parallel database, stream, or controller clients. Add behavior-level tests in
`tests/` rather than importing a cog solely to assert its class exists.
