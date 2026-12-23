# Core development

Keep generic hosting in core and subsystem behavior in its owning plugin.
For new integrations, start with [plugin development](plugin-development.md).

## Architecture

`Context` owns configuration, permissions, and plugin metadata. `Bot` integrates
Discord, shared status, and the daemon manager. `DMan` owns process lifecycle,
dependencies, private IPC endpoints, and plugin resource providers.

## Extension conventions

### Slash commands

Application modules export `__application__`. Use `interaction.client` services,
runtime authorization, and existing embed helpers; defer before slow work.
See [applications](architecture/applications/README.md).

### Cogs

Extensions expose `async setup(bot)`. Keep Discord adaptation here and cancel
owned tasks on unload; avoid duplicate subsystem clients.
See [cogs](architecture/cogs/README.md).

### Daemons

Use `Daemon` or `ServiceDaemon`, initialize clients in the child, declare
dependencies, and close owned resources. Keep control requests in
[bounded IPC](architecture/daemons/ipc.md), media in shared rings.
Capabilities and manager policies belong to the owning plugin.

## Tests and formatting

Use the checkout's Python 3.11 environment:

```bash
env/bin/python -m pip install -e ".[dev]"
env/bin/python -m pytest -m "not discord_live"
PATH="$PWD/env/bin:$PATH" bin/black.sh
```

Keep hooks enabled and synchronize development with master before committing.
Tests must not mutate live Discord, hardware, or deployed configuration.

## HTTP API and StreamElements

[CyAPI](plugins/cyapi.md) hosts plugin routers on localhost. Inspect its local
OpenAPI schema; proxy only required endpoints. [CyStream](plugins/cystream.md)
owns the viewer and StreamElements routes, not core or the static site.
Never publish private status or controller controls accidentally.

## Home-screen game-title OCR

[CyCV](plugins/cycv.md) uses a maintained title catalog, not universal game
recognition. Compatible fragments remain stable; new recognized selections are
debounced. Unknown-title grace is bounded, while an armed FRLG encounter keeps
its verified game until its own boundary.

## Discord Rich Presence client

[CyAPI's client](plugins/cyapi.md#discord-rich-presence) runs beside Discord
desktop. It consumes status; it does not perform game recognition.

Documentation lives in `docs/`; [serenegrace.io](https://github.com/serenagrace/serenegrace.io)
builds and serves it separately.
