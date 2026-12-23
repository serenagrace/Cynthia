# Daemon manager

`cynthia/daemons/dman.py` provides `DMan`, the host for plugin workers and resources.

## Discovery and lifecycle

The manager validates dependencies, enters resource providers, creates private
IPC endpoints, and starts workers in order. Plugin exports identify their classes
explicitly. Missing dependencies/cycles block affected plugins.

Shutdown stops dependents before dependencies, requests cooperative cleanup,
then uses bounded termination/reaping when needed. Resource providers exit after
workers; an old hardware owner must exit before replacement.

## Monitoring and restart boundaries

Daemons declare capabilities such as `AUTO_RESTART`, `RELOADABLE`,
`MONITOR_HEARTBEAT`, and `DISPLAY_NAME`.
Plugin manager policies own subsystem health/recovery decisions; core owns
process budgets and dependency ordering. Persisted state is explicit, not a
general snapshot of clients or threads.

`/daemon status` and dependency listings report process/IPC state.
IPC availability alone does not prove working hardware or healthy external services.
Independent [Rowan](../../operations/rowan.md) is a separate recovery layer.

See [IPC](ipc.md), [base classes](daemon-base.md), and
[plugin development](../../plugin-development.md). Core manager tests and each
plugin's lifecycle tests cover their respective boundaries.
