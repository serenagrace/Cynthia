# Discord cogs

Cogs are event-driven extensions. Core discovers its cog modules recursively;
plugins declare their own extensions. Each exposes `async setup(bot)`.

## Lifecycle

Use `cog_load`/`cog_unload` to own listeners/tasks and cancel/await them on unload.
Keep Discord adaptation here and subsystem clients in their owning service.
Reuse bot configuration, permissions, storage, and status services.

## Related interfaces

[Applications](../applications/README.md) register slash commands separately.
[Daemons](../daemons/README.md) own heavy work.
[CyCV](../../plugins/cycv.md) supplies automatic hunt status;
core retains manual status and generic Discord hosting.

See [plugin development](../../plugin-development.md) and the
[status reference](status.md). Test behavior and cleanup, not class existence.
