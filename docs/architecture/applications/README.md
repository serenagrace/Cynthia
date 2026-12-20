# Slash-command applications

Core discovers modules in `cynthia/bot/applications/` and explicit application
exports from enabled plugins.

## Discovery contract

Modules export `__application__`: a command, iterable, or application class.
Classes receive the client and may implement `async __ainit__` and `apps()`.
Duplicate command names are rejected rather than replacing existing commands.

Use `interaction.client` for shared services and runtime permission checks.
Defer slow interactions; delegate subsystem work rather than duplicating state.

## Ownership

Core owns authorization, configuration, guild identity, drive, and lifecycle
tools. Controller, music, media, game lookup, archive, and LLM commands belong
to [plugins](../../plugins/README.md).
Cog/event discovery is [separate](../cogs/README.md).

See [plugin development](../../plugin-development.md) for manifests and
[core development](../../development.md) for tests and shared conventions.
