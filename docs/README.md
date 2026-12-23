# Cynthia documentation

Cynthia is a Discord/plugin host. Controllers, capture, streaming, and local AI
live in optional plugins; install only the pieces you need.

## Start here

- [Getting started](getting-started.md): host installation, runtime files, permissions.
- [Plugins](plugins/README.md): the full catalog, dependencies, and updates.
- [Shiny hunting](shiny-hunting.md): controller/capture setup and supported detection.
- [Configuration](configuration.md) and [operations](operations.md): settings, services, recovery, backups.

## Workflows

- [Switch control and macros](switch-control.md), including [wired control](cynx.md).
- [Video, OBS, and Twitch](streaming.md).
- [Discord features](discord-features.md) and [local chat/voice](local-chat.md).
- Canalave [archive](plugins/cylibrarian.md), [private portal](plugins/cylibrarian-portal.md), and [desktop worker](plugins/cylibrarian-worker.md).

## Development

- [Plugin development](plugin-development.md): manifests, ownership, IPC, tests, releases.
- [Core development](development.md).
- Code reference: [daemons](architecture/daemons/README.md), [applications](architecture/applications/README.md), [cogs](architecture/cogs/README.md), [utilities](architecture/utilities/README.md).

The [public site](https://serenegrace.io/docs/cynthia/) serves these guides
independently of the bot. Defaults belong to the core examples and each plugin's
manifest, not copied configuration tables.
