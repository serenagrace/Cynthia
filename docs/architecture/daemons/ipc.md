# Daemon control IPC

`cynthia/utils/ipc.py` provides async Unix-socket requests and replies. DMan
allocates stable endpoints in a private runtime directory and supplies a
process-local endpoint directory to each service daemon. No broker process or
bot relay is required for daemon-to-daemon requests.

`ServiceDaemon` registers explicit operations and initializes subsystem clients
inside its child process. Its IPC service reports ready after initialization;
external authentication, OBS output and model-server availability are separate
states. Required services start first. Missing dependencies and cycles are
configuration errors.

The original capture, media, controller and CV daemons expose the same IPC
protocol through the `Daemon` worker host. Their existing hardware/media loops
run in a child-owned worker thread while the child's async listener handles
control requests. Worker state and queues used between those two threads are
private to that child. A hung worker cannot block the listener, but it can
still prevent the child process from exiting; DMan must then terminate it.
The listener heartbeat is separate from capture and CV production heartbeats.

Controller commands and CyNX requests, CV scene/quick-settings checks,
encounter events, WebRTC feed requests, and applicable configuration updates
use IPC. Frame/audio rings, read-only media/status snapshots, and the `ns.run`
emergency shutdown flag remain shared. CV preview images too large for IPC use
short-lived, private artifacts rather than sending media through the bus.
Worker recovery never overlaps a replacement hardware owner with a worker that
has not exited. Cancellation or timeout leaves the outcome uncertain and
requires reconciliation; it does not replay a controller command.

Each connection carries a versioned request ID, explicit operation and
plain-data arguments. Replies carry the request ID and service-instance ID.
Binary command results use bounded encoded payloads. Messages and outstanding
requests have limits. Failed peers enter a local backoff; after backoff one
caller probes recovery instead of every caller waiting a full timeout.

Requests yield the caller's event loop. A deadline ends the caller's wait,
not necessarily the underlying operation. Never blindly retry uncertain
stream-control actions. Reconcile status before acting again.

The bot exposes only notification and own-section configuration-update
endpoints. Discord objects never cross IPC. Notification acceptance means
queued for delivery, not guaranteed delivered to Discord. Queues are bounded;
unavailable/full delivery paths fail rather than growing without limit.

Frame/audio rings remain shared media transport. OBS overlay sampling occurs
in OBSDaemon, not a bot executor worker. Shared manager snapshots remain useful
for lightweight media/web state, but are not used as request/reply mailboxes
for the migrated services.

Tests in `tests/test_ipc.py`, `tests/test_service_daemons.py`,
`tests/test_media_ipc.py`, and `tests/test_vision_web_ipc.py` exercise peer
failure, bounded requests, replacement endpoints, direct child communication,
worker recovery, and parent shutdown while a child is blocked on a shared lock.
