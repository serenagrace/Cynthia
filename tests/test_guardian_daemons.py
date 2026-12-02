import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from cynthia.daemons.dman import DMan, FreezeWatch


def manager():
    dman = DMan.__new__(DMan)
    dman._DMan__running_daemons = {}
    dman._needs_restart = set()
    dman._last_restart = {}
    dman._recovery_attempts = {}
    dman._healthy_since = {}
    dman._guardian_incidents = {}
    dman._guardian_snapshot = ()
    dman._guardian_capture_no_signal = None
    dman._contained = set()
    dman._intentional_stops = set()
    dman._shutting_down = False
    dman.freeze_watch = FreezeWatch()
    dman.uns = SimpleNamespace(ssim_scores=[])
    dman.reap_exited_daemons = Mock(return_value=[])
    dman.stalled_daemons = Mock(return_value=[])
    dman.watch_capture_freeze = AsyncMock()
    return dman


def worker(alive=True):
    process = Mock()
    process.is_alive.return_value = alive
    process.exitcode = 1
    process.terminate.side_effect = lambda: setattr(
        process.is_alive, "return_value", False
    )
    return SimpleNamespace(process=process, ns=SimpleNamespace(run=True))


def test_repeated_failures_exhaust_once_and_remain_contained(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    daemon = worker()
    dman.running_daemons["CVDaemon"] = daemon
    dman.stalled_daemons.return_value = ["CVDaemon"]
    dman.restart_daemon = AsyncMock(return_value=True)

    async def run():
        for clock.now in (0, 10, 20):
            await dman._monitor_daemons_once()
            assert dman.guardian_failures == []
        clock.now = 30
        await dman._monitor_daemons_once()
        assert dman.restart_daemon.await_count == 3
        incident = dman.guardian_failures
        assert incident[0]["daemon"] == "CVDaemon"
        assert incident[0]["exhausted"] is True
        assert json.loads(json.dumps(incident)) == incident
        incident[0]["incident_id"] = "mutated copy"
        original = dman.guardian_failures[0]["incident_id"]
        for clock.now in (40, 100, 4000):
            await dman._monitor_daemons_once()
            assert dman.guardian_failures[0]["incident_id"] == original
        assert dman.restart_daemon.await_count == 3
        daemon.process.terminate.assert_called_once()

    asyncio.run(run())


def test_plugin_worker_can_opt_into_restart():
    dman = manager()
    dman._DMan__loaded_daemons = {
        "PluginWorker": type("PluginWorker", (), {"AUTO_RESTART": True})
    }
    dman.running_daemons["PluginWorker"] = worker()
    dman.stalled_daemons.return_value = ["PluginWorker"]
    dman._attempt_recovery = AsyncMock(return_value=True)

    asyncio.run(dman._monitor_daemons_once())
    dman._attempt_recovery.assert_awaited_once_with("PluginWorker")


def test_health_resets_retry_history_and_explicit_reset_clears_incident(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman.running_daemons["CVDaemon"] = worker()
    dman.restart_daemon = AsyncMock(return_value=True)

    async def run():
        dman.stalled_daemons.return_value = ["CVDaemon"]
        await dman._monitor_daemons_once()
        dman.stalled_daemons.return_value = []
        clock.now = 1
        await dman._monitor_daemons_once()
        clock.now = 301
        await dman._monitor_daemons_once()
        assert "CVDaemon" not in dman._recovery_attempts
        dman._recovery_attempts["CVDaemon"] = [301, 302, 303]
        clock.now = 304
        await dman._exhaust_daemon("CVDaemon", "daemon failure")
        assert dman.guardian_failures
        dman.reset_daemon_failure("CVDaemon")
        assert not dman.guardian_failures
        assert "CVDaemon" not in dman._contained

    asyncio.run(run())


def test_exhausted_incident_clears_only_after_sustained_observed_recovery(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman.running_daemons["CVDaemon"] = worker()
    dman._recovery_attempts["CVDaemon"] = [0, 10, 20]

    async def run():
        await dman._exhaust_daemon("CVDaemon", "daemon failure")
        original = dman.guardian_failures[0]["incident_id"]
        dman.running_daemons["CVDaemon"] = worker()
        dman._contained.discard("CVDaemon")
        clock.now = 30
        await dman._monitor_daemons_once()
        clock.now = 329
        await dman._monitor_daemons_once()
        assert dman.guardian_failures[0]["incident_id"] == original
        clock.now = 330
        await dman._monitor_daemons_once()
        assert not dman.guardian_failures
        assert "CVDaemon" not in dman._recovery_attempts

    asyncio.run(run())


def test_non_allowlisted_controller_failure_stops_cynx_and_never_restarts(caplog):
    dman = manager()
    daemon = worker(alive=False)
    dman.running_daemons["NXBTDaemon"] = daemon
    del dman.reap_exited_daemons

    async def timeout(*args, **kwargs):
        assert daemon.ns.run is False
        assert not dman.guardian_failures
        raise TimeoutError()

    dman.request = AsyncMock(side_effect=timeout)
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        incident = dman.guardian_failures
        assert len(incident) == 1
        assert incident[0]["daemon"] == "NXBTDaemon"
        assert incident[0]["exhausted"] is True
        assert incident[0]["incident_id"]
        dman._needs_restart.add("NXBTDaemon")
        await dman._monitor_daemons_once()
        assert dman.guardian_failures == incident
        dman.request.assert_awaited_once_with(
            "CyNXDaemon", "command", command="stop", timeout=10
        )
        dman.restart_daemon.assert_not_awaited()
        assert "NXBTDaemon" not in dman.running_daemons
        assert "CyNX stop was not confirmed" in caplog.text

    asyncio.run(run())


def test_non_allowlisted_failure_incident_survives_failed_containment():
    dman = manager()
    dman.stalled_daemons.return_value = ["AudioDaemon"]
    dman._contain_daemon = AsyncMock(side_effect=RuntimeError("cleanup failed"))
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        assert dman.guardian_failures[0]["daemon"] == "AudioDaemon"
        assert dman.guardian_failures[0]["exhausted"]
        await dman._monitor_daemons_once()
        dman._contain_daemon.assert_awaited_once_with("AudioDaemon")
        dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


def test_non_allowlisted_repeated_failure_keeps_same_incident():
    dman = manager()
    dman.stalled_daemons.return_value = ["AudioDaemon"]
    dman._contain_daemon = AsyncMock()
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        incident = dman.guardian_failures
        dman._contained.discard("AudioDaemon")
        await dman._monitor_daemons_once()
        assert dman.guardian_failures == incident
        assert dman._contain_daemon.await_count == 2
        dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


def test_non_allowlisted_failure_clears_after_observed_recovery(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman.running_daemons["AudioDaemon"] = worker()
    dman.stalled_daemons.return_value = ["AudioDaemon"]

    async def run():
        await dman._monitor_daemons_once()
        assert dman.guardian_failures
        dman.stalled_daemons.return_value = []
        dman.running_daemons["AudioDaemon"] = worker()
        dman._contained.discard("AudioDaemon")
        clock.now = 1
        await dman._monitor_daemons_once()
        clock.now = 300
        await dman._monitor_daemons_once()
        assert dman.guardian_failures
        clock.now = 301
        await dman._monitor_daemons_once()
        assert not dman.guardian_failures

    asyncio.run(run())


def test_non_allowlisted_missing_dependency_does_not_create_incident():
    dman = manager()
    dman._DMan__loaded_daemons = {
        "NXBTDaemon": type("Controller", (), {"REQUIRES": ("CyNXDaemon",)})
    }
    dman.running_daemons["NXBTDaemon"] = worker(alive=False)
    del dman.reap_exited_daemons
    dman.request = AsyncMock(side_effect=TimeoutError())
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        assert not dman.guardian_failures
        assert "NXBTDaemon" in dman._contained
        dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


def test_non_allowlisted_intentional_stop_does_not_create_incident():
    dman = manager()
    dman.running_daemons["NXBTDaemon"] = worker(alive=False)
    dman._intentional_stops.add("NXBTDaemon")
    del dman.reap_exited_daemons
    dman.request = AsyncMock()
    asyncio.run(dman._monitor_daemons_once())
    assert not dman.guardian_failures
    dman.request.assert_not_awaited()


def test_shutdown_during_non_allowlisted_containment_does_not_raise_incident():
    dman = manager()
    dman.stalled_daemons.return_value = ["NXBTDaemon"]

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def contain(name):
            entered.set()
            await release.wait()

        dman._contain_daemon = AsyncMock(side_effect=contain)
        task = asyncio.create_task(dman._monitor_daemons_once())
        await entered.wait()
        dman._intentional_stops.add("NXBTDaemon")
        release.set()
        await task
        assert not dman.guardian_failures

    asyncio.run(run())


def test_frozen_capture_stops_after_bounded_repairs(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    daemon = worker()
    dman.running_daemons["UVCDaemon"] = daemon
    dman.ring = SimpleNamespace(last_hash=1, last_time_ns=0)
    dman.uns = SimpleNamespace(ssim_scores=[("home", 0.5)])
    dman.context = SimpleNamespace(config={"capture_freeze_seconds": 120})
    dman.restart_daemon = AsyncMock(return_value=True)
    dman.notify = AsyncMock()
    # Use the real freeze detector, rather than the monitor fixture's stub.
    del dman.watch_capture_freeze

    async def run():
        for clock.now in (1, 122, 363, 844, 1805):
            dman.ring.last_time_ns = int(clock.now * 1e9)
            await dman.watch_capture_freeze(clock.now)
        assert dman.restart_daemon.await_count == 3
        assert dman.guardian_failures[0]["reason"] == "capture frozen"
        assert "UVCDaemon" not in dman.running_daemons
        assert "UVCDaemon" in dman._contained

    asyncio.run(run())


def test_worker_exiting_during_terminate_is_not_restarted_twice():
    dman = manager()
    daemon = worker()
    daemon.snapshot_state = Mock(return_value={})

    def exit_during_terminate():
        daemon.process.is_alive.return_value = False
        raise ProcessLookupError()

    daemon.process.terminate.side_effect = exit_during_terminate
    dman.running_daemons["CVDaemon"] = daemon
    dman.pending_state = {}
    dman.run_daemons = Mock()
    assert asyncio.run(dman.restart_daemon("CVDaemon"))
    dman.run_daemons.assert_called_once_with(daemons=["CVDaemon"])


def test_restart_refuses_to_overlap_a_worker_that_will_not_exit():
    dman = manager()
    daemon = worker()
    daemon.snapshot_state = Mock(return_value={})
    daemon.process.terminate.side_effect = None
    daemon.process.is_alive.return_value = True
    dman.running_daemons["CVDaemon"] = daemon
    dman.pending_state = {}
    dman.run_daemons = Mock()
    assert not asyncio.run(dman.restart_daemon("CVDaemon"))
    dman.run_daemons.assert_not_called()
    assert dman.running_daemons["CVDaemon"] is daemon


def test_failed_recreation_remains_bounded(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman._DMan__loaded_daemons = {"CVDaemon": type("CV", (), {"REQUIRES": ()})}
    dman._needs_restart.add("CVDaemon")
    dman.run_daemons = Mock(side_effect=RuntimeError("startup failed"))

    async def run():
        for clock.now in (0, 10, 20, 30, 40):
            await dman._monitor_daemons_once()
        assert dman.run_daemons.call_count == 3
        assert len(dman.guardian_failures) == 1

    asyncio.run(run())


def test_missing_dependency_is_contained_without_reboot_incident(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman._DMan__loaded_daemons = {"CVDaemon": type("CV", (), {"REQUIRES": ()})}
    dman._needs_restart.add("CVDaemon")
    dman.run_daemons = Mock(side_effect=ImportError("optional package missing"))

    async def run():
        for clock.now in (0, 10, 20, 30):
            await dman._monitor_daemons_once()
        assert dman.run_daemons.call_count == 1
        assert dman.guardian_failures == []
        assert "CVDaemon" in dman._contained

    asyncio.run(run())


def test_missing_daemon_dependency_does_not_get_automatically_started():
    dman = manager()
    dependency = type("Dependency", (), {"REQUIRES": ()})
    dependent = type("Dependent", (), {"REQUIRES": ("OBSDaemon",)})
    dman._DMan__loaded_daemons = {
        "OBSDaemon": dependency,
        "TwitchDaemon": dependent,
    }
    dman._needs_restart.add("TwitchDaemon")
    dman.run_daemons = Mock()
    asyncio.run(dman._monitor_daemons_once())
    dman.run_daemons.assert_not_called()
    assert not dman.guardian_failures
    assert "TwitchDaemon" in dman._contained


def test_capture_no_signal_snapshot_uses_existing_threshold_and_unknown_state():
    dman = manager()
    cv = worker()
    dman.running_daemons["CVDaemon"] = cv
    dman.uns.ssim_scores = [("elgato_no_signal", 0.91)]
    dman._update_capture_health(set())
    assert dman.guardian_capture_no_signal is True
    dman.uns.ssim_scores = [("elgato_no_signal", 0.9)]
    dman._update_capture_health(set())
    assert dman.guardian_capture_no_signal is False
    dman.uns.ssim_scores = [("elgato_no_signal", 0.99)]
    dman._update_capture_health({"CVDaemon"})
    assert dman.guardian_capture_no_signal is None

    class BrokenProxy:
        def __getattribute__(self, name):
            raise RuntimeError("proxy unavailable")

    dman.uns = BrokenProxy()
    assert dman.guardian_capture_no_signal is None
    dman._update_capture_health(set())
    assert dman.guardian_capture_no_signal is None


def test_intentional_shutdown_and_monitor_errors_are_not_failures():
    dman = manager()
    dman._intentional_stops.add("CVDaemon")
    dman.reap_exited_daemons.return_value = ["CVDaemon"]
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        dman.restart_daemon.assert_not_awaited()
        dman.reap_exited_daemons.side_effect = RuntimeError("monitor broken")
        try:
            await dman._monitor_daemons_once()
        except RuntimeError:
            pass
        else:
            assert False, "monitor error did not propagate"
        assert dman.guardian_failures == []

    asyncio.run(run())


def test_restart_does_not_replace_worker_during_intentional_shutdown(monkeypatch):
    dman = manager()
    daemon = worker()
    daemon.snapshot_state = Mock(return_value={})
    dman.running_daemons["CVDaemon"] = daemon
    dman.pending_state = {}
    dman.run_daemons = Mock()

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def join(*args):
            entered.set()
            await release.wait()

        monkeypatch.setattr("cynthia.daemons.dman.asyncio.to_thread", join)
        task = asyncio.create_task(dman.restart_daemon("CVDaemon"))
        await entered.wait()
        dman._intentional_stops.add("CVDaemon")
        release.set()
        assert not await task
        dman.run_daemons.assert_not_called()

    asyncio.run(run())
