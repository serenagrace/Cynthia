# Daemon manager

**Source:** `cynthia/daemons/dman.py` — `DMan`, `FreezeWatch`, and `FB0`.

## Discovery and lifecycle

`DMan` creates `Drive`, BGR/native video rings, an audio ring, manager-backed
shared snapshots and private socket endpoints before starting daemon processes. It scans
files and packages under `cynthia/daemons/`; support modules are excluded.
Each imported module contributes its own `Daemon` subclasses.
All discovered classes are instantiated during bot construction in dependency
order. Daemons expose stable private socket endpoints and report ready
before their dependents initialize. See [control IPC](ipc.md).

`stop_daemons()` stops independent services concurrently, while keeping
dependents ahead of dependencies and NXBT ahead of CyNX. It requests IPC
shutdown with `ns.run` as a fallback, waits up to 30 seconds for workers to
finish (10 seconds for async services), escalates bounded terminate/kill joins,
reaps them, closes per-daemon managers, then unlinks frame/audio rings
and shuts down the global manager. A worker should cooperate with this protocol
instead of relying on forced termination.
The bot gives its registered cleanup tasks a shared 300-second async budget.
That budget cannot interrupt a synchronous manager call that wedges the event
loop; an independent reboot fallback is a separate reliability stage.

## Monitoring and restart boundaries

The monitor reaps unexpected process exits and checks capture/CV production
for stalls. Capture/CV and the OBS/Twitch/LLM services are manager-restartable; only
`CYStream` and `UVCDaemon` are supported for module reload. A restart snapshots
the daemon's declared persisted state, stops the old process, and creates a
fresh instance. Extend these allowlists only when state/resource behavior has
been verified.

The owner can use `/daemon status` to see process and IPC availability and
`/daemon loaded` for the declared required dependencies and optional peer links.
IPC availability alone does not establish that hardware or external services
are healthy. Automatic process restart remains limited to the existing
capture/CV and OBS/Twitch/LLM allowlist; controller and other media worker
failures are not silently restarted without proven cleanup behavior.

`FreezeWatch` distinguishes a moving clock with a frozen frame hash from a
capture stall. It does not treat the no-signal screen or stale frame data as a
freeze. After `uvc.freeze_seconds`, the manager restarts the capture
daemon, backs off after repeated failures, and notifies the owner on recovery
escalation.

Tests for discovery, reload, restart, and freeze behavior are in
`tests/test_dman.py` and `tests/test_reload.py`.
