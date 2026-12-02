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
    dman._DMan__running_daemons = {"UVCDaemon": daemon}

    assert dman.reap_exited_daemons() == ["UVCDaemon"]
    process.join.assert_called_once_with()


def test_shutdown_keeps_transport_alive_until_controller_disconnect_finishes():
    import asyncio

    events = []
    dman = DMan.__new__(DMan)
    nxbt = Mock(ns=SimpleNamespace(run=True, done=False))
    cynx = Mock(ns=SimpleNamespace(run=True, done=False))
    dman._DMan__running_daemons = {"CyNXDaemon": cynx, "NXBTDaemon": nxbt}
    dman.ring, dman.native_ring, dman.audio_ring = Mock(), Mock(), Mock()
    dman.manager = Mock()
    dman.manager.shutdown.side_effect = lambda: events.append("manager")
    nxbt.stop.side_effect = lambda: events.append("stop")

    def controller_alive():
        if not nxbt.ns.run and not nxbt.ns.done:
            assert cynx.ns.run
            events.append("disconnect")
            nxbt.ns.done = True
        return True

    def transport_alive():
        if not cynx.ns.run and not cynx.ns.done:
            assert "NXBTDaemon" not in dman.running_daemons
            events.append("release")
            cynx.ns.done = True
        return True

    nxbt.process.is_alive.side_effect = controller_alive
    cynx.process.is_alive.side_effect = transport_alive
    asyncio.run(dman.stop_daemons())

    assert events == ["stop", "disconnect", "release", "manager"]
    assert not dman.running_daemons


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
        dman.ring, dman.native_ring, dman.audio_ring = Mock(), Mock(), Mock()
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


def test_stalled_daemons_detects_stale_frames_and_heartbeat():
    dman = DMan.__new__(DMan)
    alive = Mock()
    alive.is_alive.return_value = True
    now = 1000.0
    dman.ring = SimpleNamespace(last_time_ns=int(900e9))
    dman._DMan__running_daemons = {
        "UVCDaemon": SimpleNamespace(
            process=alive, ns=SimpleNamespace(run=True), started_at=0.0
        ),
        "CVDaemon": SimpleNamespace(
            process=alive, ns=SimpleNamespace(run=True, heartbeat=now), started_at=0.0
        ),
    }
    assert dman.stalled_daemons(now) == ["UVCDaemon"]

    dman.ring.last_time_ns = int(999e9)
    dman._DMan__running_daemons["CVDaemon"].ns.heartbeat = 900.0
    assert dman.stalled_daemons(now) == ["CVDaemon"]


def test_stalled_daemons_monitors_opted_in_plugin_heartbeat():
    dman = DMan.__new__(DMan)
    dman.ring = None
    process = Mock()
    process.is_alive.return_value = True
    plugin = type("PluginWorker", (), {"MONITOR_HEARTBEAT": True})()
    plugin.process = process
    plugin.ns = SimpleNamespace(run=True, heartbeat=900.0)
    plugin.started_at = 0.0
    dman._DMan__running_daemons = {"PluginWorker": plugin}
    assert dman.stalled_daemons(1000.0) == ["PluginWorker"]


def test_restart_daemon_carries_state_and_closes_manager():
    import asyncio

    dman = DMan.__new__(DMan)
    dman.pending_state = {}
    process = Mock()
    process.is_alive.side_effect = [True, False, False]
    daemon = Mock(process=process, ns=SimpleNamespace(run=True))
    daemon.snapshot_state.return_value = {"self_encounter": True}
    dman._DMan__running_daemons = {"CVDaemon": daemon}
    dman.run_daemons = Mock()

    assert asyncio.run(dman.restart_daemon("CVDaemon"))

    process.terminate.assert_called_once()
    daemon.close.assert_called_once()
    assert dman.pending_state == {"CVDaemon": {"self_encounter": True}}
    dman.run_daemons.assert_called_once_with(daemons=["CVDaemon"])
    assert "CVDaemon" not in dman._DMan__running_daemons


def _freeze_dman(frame_hash=7, scores=None):
    """A manager with a live capture daemon whose ring publishes `frame_hash`."""
    import time
    from unittest.mock import AsyncMock

    from cynthia.daemons.dman import FreezeWatch

    dman = DMan.__new__(DMan)
    alive = Mock()
    alive.is_alive.return_value = True
    dman._DMan__running_daemons = {
        "UVCDaemon": SimpleNamespace(process=alive, ns=SimpleNamespace(run=True))
    }
    dman.ring = SimpleNamespace(last_hash=frame_hash, last_time_ns=time.time_ns())
    dman.uns = SimpleNamespace(ssim_scores=scores or [("home", 0.5)])
    dman.context = SimpleNamespace(config={"capture_freeze_seconds": 120})
    dman.freeze_watch = FreezeWatch()
    dman._last_restart = {}
    dman._recovery_attempts = {}
    dman._healthy_since = {}
    dman._guardian_incidents = {}
    dman._guardian_snapshot = ()
    dman._contained = set()
    dman._intentional_stops = set()
    dman._shutting_down = False
    dman._needs_restart = set()
    dman.restart_daemon = AsyncMock(return_value=True)
    dman.notify = AsyncMock()
    return dman


def test_frozen_picture_resets_capture_and_notifies_with_backoff(monkeypatch):
    import asyncio
    import time

    dman = _freeze_dman()
    now = time.time()
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=0)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)

    async def at(offset, frame_hash=None):
        clock.now = offset
        if frame_hash is not None:
            dman.ring.last_hash = frame_hash
        dman.ring.last_time_ns = int((now + offset) * 1e9)
        return await dman.watch_capture_freeze(now + offset)

    async def run():
        assert await at(0) is None
        assert await at(119) is None
        assert await at(121) == "frozen"
        dman.restart_daemon.assert_awaited_once_with("UVCDaemon")
        assert "frozen" in dman.notify.await_args.args[0]
        # A reset card shows a few new pictures before freezing again
        assert await at(125, 8) is None
        assert await at(126, 7) is None
        assert await at(300) is None  # the second wait is doubled
        assert await at(367) == "frozen"
        assert dman.notify.await_count == 1
        assert await at(367 + 481) == "frozen"
        assert "still frozen after 3" in dman.notify.await_args.args[0]
        for i in range(5):
            result = await at(900 + i, 100 + i)
        assert result == "recovered"
        assert "moving again" in dman.notify.await_args.args[0]

    asyncio.run(run())
    assert dman.restart_daemon.await_count == 3


def test_freeze_ignores_no_signal_stale_frames_and_disabled_setting():
    import asyncio
    import time

    now = time.time()
    no_signal = _freeze_dman(scores=[("elgato_no_signal", 0.99)])
    stale = _freeze_dman()
    stale.ring.last_time_ns = int((now - 60) * 1e9)
    disabled = _freeze_dman()
    disabled.context.config["capture_freeze_seconds"] = 0

    async def run():
        for dman in (no_signal, stale, disabled):
            for offset in (0, 200, 1000):
                if dman is not stale:
                    dman.ring.last_time_ns = int((now + offset) * 1e9)
                assert await dman.watch_capture_freeze(now + offset) is None
            dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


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
    dman.ring, dman.native_ring, dman.audio_ring = Mock(), Mock(), Mock()
    dman.manager = Mock()
    dman.request = request
    monkeypatch.setattr(dman_module.asyncio, "timeout", record)

    asyncio.run(dman.stop_daemons(daemons=["Worker"]))

    assert graces and graces[0] > Worker.WORKER_STOP_SECONDS
