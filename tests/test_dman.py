import multiprocessing
from types import SimpleNamespace
from unittest.mock import Mock

from cynthia.daemons.dman import DMan
from cynthia.utils.namespace import Namespace


def _exit_worker():
    pass


def test_reap_exited_daemon_process():
    dman = DMan.__new__(DMan)
    process = Mock()
    process.is_alive.return_value = False
    process.exitcode = 1
    daemon = SimpleNamespace(process=process, ns=SimpleNamespace(run=True))
    dman._DMan__running_daemons = {"worker": daemon}

    dman.reap_exited_daemons()

    process.join.assert_called_once_with()
    assert daemon.ns.run is False


def test_reap_exited_real_process():
    dman = DMan.__new__(DMan)
    process = multiprocessing.Process(target=_exit_worker)
    process.start()
    daemon = SimpleNamespace(process=process, ns=SimpleNamespace(run=True))
    dman._DMan__running_daemons = {"worker": daemon}

    try:
        process.join(timeout=5)
        dman.reap_exited_daemons()
        assert process.exitcode == 0
        assert daemon.ns.run is False
    finally:
        process.join()


def test_reap_fails_closed_worker_with_restart_required():
    dman = DMan.__new__(DMan)
    process = Mock()
    process.is_alive.return_value = False
    process.exitcode = 1
    daemon = SimpleNamespace(
        process=process, ns=SimpleNamespace(run=False, restart_required=True)
    )
    dman._DMan__running_daemons = {"Worker": daemon}

    assert dman.reap_exited_daemons() == ["Worker"]
    process.join.assert_called_once_with()


def test_shutdown_parallelizes_independent_services_but_orders_dependencies():
    import asyncio

    class Service:
        IPC_SERVICE = True
        WORKER_IPC = False
        REQUIRES = ()

        def __init__(self):
            self.ns = SimpleNamespace(run=True, done=False)
            self.process = SimpleNamespace(is_alive=lambda: self.ns.run)

    class Dependent(Service):
        REQUIRES = ("Dependency",)

    async def run():
        dman = DMan.__new__(DMan)
        # Use the production container type: it differs from dict.
        dman._DMan__loaded_daemons = Namespace(
            {
                "Dependent": Dependent,
                "Dependency": Service,
                "Independent": Service,
            }
        )
        dman._DMan__running_daemons = Namespace(
            {name: cls() for name, cls in dman.loaded_daemons.items()}
        )
        dman.resources, dman._resource_owners = {}, {}
        dman.manager = Mock()
        entered, release = asyncio.Queue(), asyncio.Event()
        order = []

        async def request(name, operation, **kwargs):
            assert operation == "shutdown"
            order.append(name)
            if name in ("Dependent", "Independent"):
                entered.put_nowait(name)
                await release.wait()
            else:
                assert "Dependent" not in dman.running_daemons
            dman.running_daemons[name].ns.run = False
            return {"accepted": True}

        dman.request = request
        task = asyncio.create_task(dman.stop_daemons())
        try:
            assert {await asyncio.wait_for(entered.get(), 1) for _ in range(2)} == {
                "Dependent",
                "Independent",
            }
            assert "Dependency" not in order
            release.set()
            await asyncio.wait_for(task, 1)
            assert order[-1] == "Dependency"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_stalled_daemons_monitors_opted_in_plugin_heartbeat():
    dman = DMan.__new__(DMan)
    dman.resources = {}
    process = Mock()
    process.is_alive.return_value = True
    plugin = type("PluginWorker", (), {"MONITOR_HEARTBEAT": True})()
    plugin.process = process
    plugin.ns = SimpleNamespace(run=True, heartbeat=900.0)
    plugin.started_at = 0.0
    dman._DMan__running_daemons = {"PluginWorker": plugin}
    assert dman.stalled_daemons(1000.0) == ["PluginWorker"]


def test_suspended_worker_skips_worker_heartbeat_but_not_ipc_heartbeat():
    dman = DMan.__new__(DMan)
    dman.resources = {}
    process = Mock()
    process.is_alive.return_value = True
    plugin = type(
        "PluginWorker",
        (),
        {"MONITOR_HEARTBEAT": True, "WORKER_IPC": True, "SUSPENDABLE_WORKER": True},
    )()
    plugin.process = process
    plugin.ns = SimpleNamespace(
        run=True, heartbeat=900.0, ipc_heartbeat=1000.0, workload_suspended=True
    )
    plugin.started_at = 0.0
    dman._DMan__running_daemons = {"PluginWorker": plugin}
    assert dman.stalled_daemons(1000.0) == []
    plugin.ns.ipc_heartbeat = 900.0
    assert dman.stalled_daemons(1000.0) == ["PluginWorker"]


def test_initializing_worker_has_bounded_heartbeat_grace():
    dman = DMan.__new__(DMan)
    dman.resources = {}
    process = Mock()
    process.is_alive.return_value = True
    plugin = type(
        "PluginWorker", (), {"MONITOR_HEARTBEAT": True, "WORKER_STARTUP_SECONDS": 120}
    )()
    plugin.process = process
    plugin.ns = SimpleNamespace(
        run=True, heartbeat=900.0, worker_starting=True, worker_started_at=970.0
    )
    plugin.started_at = 0.0
    dman._DMan__running_daemons = {"PluginWorker": plugin}
    assert dman.stalled_daemons(1000.0) == []
    assert dman.stalled_daemons(1100.0) == ["PluginWorker"]
    plugin.ns.worker_starting = False
    assert dman.stalled_daemons(1000.0) == ["PluginWorker"]


def test_restart_daemon_carries_state_and_closes_manager():
    import asyncio

    dman = DMan.__new__(DMan)
    dman.pending_state = {}
    process = Mock()
    process.is_alive.side_effect = [True, False, False]
    daemon = Mock(process=process, ns=SimpleNamespace(run=True))
    daemon.snapshot_state.return_value = {"self_encounter": True}
    dman._DMan__running_daemons = {"Worker": daemon}
    dman.run_daemons = Mock()

    assert asyncio.run(dman.restart_daemon("Worker"))

    process.terminate.assert_called_once()
    daemon.close.assert_called_once()
    assert dman.pending_state == {"Worker": {"self_encounter": True}}
    dman.run_daemons.assert_called_once_with(daemons=["Worker"])
    assert "Worker" not in dman._DMan__running_daemons


def test_shutdown_grace_covers_worker_cleanup_limit(monkeypatch):
    import asyncio

    import cynthia.daemons.dman as dman_module

    class Worker:
        IPC_SERVICE = True
        WORKER_IPC = True
        WORKER_STOP_SECONDS = 40

        def __init__(self):
            self.ns = SimpleNamespace(run=True, done=False)
            self.process = SimpleNamespace(is_alive=lambda: self.ns.run)

    graces = []
    timeout = asyncio.timeout

    def record(delay):
        graces.append(delay)
        return timeout(delay)

    async def request(name, operation, **kwargs):
        dman.running_daemons[name].ns.run = False

    dman = DMan.__new__(DMan)
    dman._DMan__loaded_daemons = Namespace({"Worker": Worker})
    dman._DMan__running_daemons = Namespace({"Worker": Worker()})
    dman.resources, dman._resource_owners = {}, {}
    dman.manager = Mock()
    dman.request = request
    monkeypatch.setattr(dman_module.asyncio, "timeout", record)

    asyncio.run(dman.stop_daemons(daemons=["Worker"]))

    assert graces and graces[0] > Worker.WORKER_STOP_SECONDS
