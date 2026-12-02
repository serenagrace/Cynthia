# Daemons

## What belongs here

Daemon subclasses are process workers. At bot startup, `DMan` discovers core
daemon modules and loads explicit exports from enabled plugins. Media workers
are supplied by their corresponding plugins.

Each daemon owns a process and namespace. The manager sets its `ns.run` flag
false during shutdown; workers must finish their own I/O cleanup and mark
`ns.done` where required. `Daemon` carries selected plugin resources into workers and
supports snapshots for restartable workers.

## Discovered daemon modules

| Module / class | Responsibility |
| --- | --- |
| [CyLLM — `LLMDaemon`](llm.md) | Own model execution, filtering, memory, teaching and speech synthesis; requires Twitch. |

CyNX supplies controller workers, macros, and commands. CyCapture supplies
video, audio and rings; CyCV supplies computer vision;
CyStream supplies browser streaming and WebRTC; cynthia-obs supplies OBS; and
cynthia-twitch supplies Twitch. See [Plugins](../../plugins.md); the
media-specific architecture pages describe those plugin implementations.

`dman.py`, `daemon.py`, and `service.py` are support modules rather than
discovered daemon subclasses. The shared web host is supervised separately.

## Shared infrastructure pages

Read about the [daemon process base](daemon-base.md),
[manager](manager.md), and [shared frame and audio buffers](frame-buffers.md)
before changing process lifecycle or shared data.

## Extending a daemon

Use the base class and manager conventions rather than creating unmanaged
processes. Pass only needed resources/arguments to `Daemon`, check the process
namespace's `run` flag in worker loops, close sockets/processes/threads on
shutdown. Use asynchronous operations for control requests and events; retain
shared rings for high-volume media and small shared snapshots for readers.
Avoid treating a daemon manager proxy as a substitute for thread-safe ownership
of sockets. See [daemon IPC](ipc.md).

`ServiceDaemon` provides a child-owned `ServiceContext`, an explicit operation
registry, readiness and configuration updates. Declare required daemon names
with `REQUIRES`; DMan rejects missing dependencies and cycles. Keep external
service availability separate from IPC readiness. A missing OBS application
must not prevent the Twitch service from receiving offline chat.

Creating a cog or daemon, or adding substantial bot-process functionality,
requires explicit user approval outside explicitly enabled autopilot mode.

Declare plugin configuration defaults in the plugin manifest, expose runtime
changes through the appropriate service/command, and document the setting in
the feature guide. Add a focused test in `tests/`; process discovery and
shutdown tests live in `tests/test_dman.py`, controller protocols in the
CyNX plugin's tests, frame synchronization in CyCapture's tests, and
capture/stream behavior in the CyCapture, CyCV, and CyStream test suites.
