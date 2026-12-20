# Shared utilities

Core supplies configuration, authorization, storage, embeds, logging, status,
and [bounded IPC](../daemons/ipc.md). These are shared helpers, not discovered plugins.

## State and interfaces

Reuse client/context services instead of constructing parallel owners.
`Namespace` supports configuration/shared state; `Drive` and the database support
optional persistence. Status producers submit fields through the shared authority.
Keep secrets out of status and drive-backed data.

## Subsystem ownership

Controllers, capture, streaming, OBS, Twitch, and local models live in
[plugins](../../plugins/README.md). Their resources and policies are declared
through the host, not hardcoded into generic utilities.

The [static site](../../operations.md#publishing-the-documentation-site) is
independent of the bot's web APIs.

See [configuration](../../configuration.md), [core development](../../development.md),
and [plugin development](../../plugin-development.md).
