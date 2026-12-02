# Status cog

**Source:** `cynthia/bot/cogs/status.py` — `StatusCog`.

## Responsibility and state

Core `StatusCog` publishes manual status and writes status/activity files when
a drive is available. It refreshes the files about every three seconds and
Discord presence about every 15 seconds.

When CyCV is enabled, its status cog replaces the core writer and owns
CV-derived game and hunt presence; unloading it restores the core writer.
Daemon alerts are delivered separately by the bot.

## Extension and tests

Keep status output derived from shared service state rather than a second
mutable copy. Ensure periodic tasks are cancelled on cog unload and a missing
Drive or optional daemon degrades to absent status instead of preventing bot
startup. CyAPI consumes these files. Core behavior is tested in
`tests/test_status.py`; automatic status is tested in CyCV.
