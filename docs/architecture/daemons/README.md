# Daemons

Core owns process hosting; [plugins](../../plugins/README.md) own controller,
capture, CV, OBS, Twitch, streaming, and model workers.

## What belongs here

Workers own their clients and subsystem state. `DMan` supplies lifecycle,
dependencies, private endpoints, and declared shared resources.
Use control IPC for requests and media rings for bulk data.

## Shared infrastructure pages

- [Process/service bases](daemon-base.md).
- [Manager and recovery boundaries](manager.md).
- [Control IPC](ipc.md).
- [Frame/audio buffers](frame-buffers.md).

## Plugin workers

[CyNX](../../plugins/cynx.md), [CyCapture](../../plugins/cycapture.md),
[CyCV](../../plugins/cycv.md), [CyStream](../../plugins/cystream.md),
[OBS](../../plugins/cynthia-obs.md), [Twitch](../../plugins/cynthia-twitch.md),
and [CyLLM](../../plugins/cyllm.md) describe their own setup and behavior.
Media-specific reference pages document implementations, not core-owned features.

## Extending a daemon

Follow [plugin development](../../plugin-development.md). Initialize heavy clients
in the child, declare `REQUIRES`, expose explicit bounded operations, and release
tasks/resources on shutdown. Readiness is not external connectivity.
Capabilities and manager policies declare recovery/reload behavior; avoid
unmanaged replacement workers or duplicate hardware ownership.
