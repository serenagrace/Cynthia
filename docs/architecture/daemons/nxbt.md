# Controller and macro daemon

**Source:** CyNX plugin `cynx/nxbt.py` — `NXBTDaemon`; macro parsing and
Bluetooth setup are in `cynx/macros.py`.

## Responsibility

`NXBTDaemon` is the single controller/playback worker. It owns controller
connection state, parses queued macro strings into input steps, executes
through Bluetooth NXBT or a `CyNXController`, and tracks loop, pause, stop,
watchdog, encounter-reset, and hunt-log state. It runs above capture/stream
workers in process priority because input timing is latency-sensitive.

## Queue and transport invariants

Each queue entry is `(epoch, serialized_macro)`. `stop()` increments the epoch,
sets stop/pause, and sends a best-effort CyNX stop; entries from older epochs
are discarded instead of starting after a stop. `pause()` only stops future
macro progress and preserves the queue. This is separate from controller
disconnect. The current input generator is retained across asynchronous
playback, and `unpause()` clears pending stop signals.

Automatic connection prefers a discovered CyNX when available. Explicit
`nxbt` and `cynx` backends select one transport, and changing transports stops
playback first. Bluetooth connection uses the setup sequence in
`nxbt_utils.nxbt_connect`; Bluetooth disconnect uses its `cleanup` macro.
For CyNX, this worker sends commands through the CyNX daemon and delays
Bluetooth fallback until the Pi has completed its recovery/detach window.
For each new wired connection, `cynx_connect_setup` waits for fresh CV data and
plays `A`, wait, `A`, wait, `B`, wait, `HOME` only on a confident
`change_grip_order` or dimmed `afk_change_grip_order` match. Setup completes
before playback resumes and does
not block the separate transport's heartbeats. Missing or stale CV skips the
setup inputs. `cynx.auto_connect: false` disables unsolicited startup connection,
without disabling manual connect or discovery.
Both wired and Bluetooth disconnect also check fresh CV before menu cleanup:
when Change Grip/Order is already open, navigation is skipped but the
controller is still detached.

CyNX steps have accepted/completed acknowledgments. After a lost connection,
the worker reconnects to the same playback session, advances past a confirmed
step, and retries only the last uncompleted step after Bluetooth takeover. A
retried incomplete step may repeat partial game effects; the protocol does not
provide exactly-once gameplay. Active Bluetooth hunts are not automatically
switched to CyNX.

The looping watchdog derives a timeout from encounter intervals, with a
10-minute minimum and at least twice the measured average. Encounter-reset
logic can restart a loop five seconds after an encounter. Possible shiny
detection pauses the macro through a CV-to-NXBT IPC event; the CV daemon sends
the owner's preview notice through the bot's bounded event endpoint.

## Safe changes and tests

Preserve epoch invalidation, one active controller owner, step acknowledgment
ordering, and playback resumption. Do not add a second macro queue in a command
or cog. Controller and macro regression tests are in
CyNX plugin `tests/test_nxbt_macros.py`, `tests/test_cynx.py`, and
`tests/test_simulated_commands.py`.
