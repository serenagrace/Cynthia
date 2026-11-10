# Daemon process base

**Source:** `cynthia/daemons/daemon.py` — base class `Daemon`.

`Daemon` wraps a worker loop in a `multiprocessing.Process`, creates a
process-local manager namespace, forwards selected shared rings/arguments, and
restores any state snapshot supplied by `DMan`. The child ignores SIGINT
because Ctrl-C reaches the process group; the parent uses `ns.run = False` as
the shutdown signal. Worker exceptions are written through Python logging and
exit with code 1 so the manager can detect the failure.

Subclasses provide a `loop` callable and call `start()` after initializing
their namespace and shared state. `PERSISTED_STATE` lists namespace fields
that survive a manager-driven restart. If a worker needs resources beyond its
child loop, provide a `close()` method to release them after the child exits.
Do not set a daemon's completion marker before its resources are safe to reap.

Legacy worker daemons opt into the child-side listener with `IPC_SERVICE` and
`WORKER_IPC`. They expose async handlers through `operations`, initialize
child-owned control state in `initialize_control`, and can override
`configured` and `worker_arguments` for actual runtime settings. The worker
receives a namespace wrapper that honors both `ns.run` and the private worker
stop signal. `restart_worker` waits for the current worker to exit before
starting its replacement; an unresponsive worker fails closed and requires
process recovery. `ns.run` remains the out-of-band shutdown fallback.

The base class does not own general retry policy. `DMan` controls discovery,
monitoring, restarts, and final shared-memory cleanup; see the
[manager page](manager.md). Adding unmanaged multiprocessing here can bypass
that lifecycle and make bot shutdown hang or leak state.

`ServiceDaemon` in `cynthia/daemons/service.py` is the async service base.
It constructs a child-owned context, starts an operation listener, monitors
its subsystem task, and closes listeners/background work on shutdown.
Override `initialize`, `operations`, `run`, `configured` and `shutdown` as
needed. Its context supplies configuration, environment, optional storage,
daemon namespaces, rings and direct peer requests; it is not a Discord bot.
