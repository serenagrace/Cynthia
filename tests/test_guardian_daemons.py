import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from cynthia.daemons.dman import DMan


def manager():
    dman = DMan.__new__(DMan)
    dman._DMan__running_daemons = {}
    dman._needs_restart = set()
    dman._last_restart = {}
    dman._recovery_attempts = {}
    dman._healthy_since = {}
    dman._guardian_incidents = {}
    dman._guardian_snapshot = ()
    dman._guardian_health = {}
    dman._contained = set()
    dman._intentional_stops = set()
    dman._shutting_down = False
    dman._DMan__loaded_daemons = {
        "Worker": type("Worker", (), {"AUTO_RESTART": True, "REQUIRES": ()})
    }
    dman.reap_exited_daemons = Mock(return_value=[])
    dman.stalled_daemons = Mock(return_value=[])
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
    dman.running_daemons["Worker"] = daemon
    dman.stalled_daemons.return_value = ["Worker"]
    dman.restart_daemon = AsyncMock(return_value=True)

    async def run():
        for clock.now in (0, 10, 20):
            await dman._monitor_daemons_once()
            assert dman.guardian_failures == []
        clock.now = 30
        await dman._monitor_daemons_once()
        assert dman.restart_daemon.await_count == 3
        incident = dman.guardian_failures
        assert incident[0]["daemon"] == "Worker"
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
    dman.running_daemons["Worker"] = worker()
    dman.restart_daemon = AsyncMock(return_value=True)

    async def run():
        dman.stalled_daemons.return_value = ["Worker"]
        await dman._monitor_daemons_once()
        dman.stalled_daemons.return_value = []
        clock.now = 1
        await dman._monitor_daemons_once()
        clock.now = 301
        await dman._monitor_daemons_once()
        assert "Worker" not in dman._recovery_attempts
        dman._recovery_attempts["Worker"] = [301, 302, 303]
        clock.now = 304
        await dman._exhaust_daemon("Worker", "daemon failure")
        assert dman.guardian_failures
        dman.reset_daemon_failure("Worker")
        assert not dman.guardian_failures
        assert "Worker" not in dman._contained

    asyncio.run(run())


def test_exhausted_incident_clears_only_after_sustained_observed_recovery(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman.running_daemons["Worker"] = worker()
    dman._recovery_attempts["Worker"] = [0, 10, 20]

    async def run():
        await dman._exhaust_daemon("Worker", "daemon failure")
        original = dman.guardian_failures[0]["incident_id"]
        dman.running_daemons["Worker"] = worker()
        dman._contained.discard("Worker")
        clock.now = 30
        await dman._monitor_daemons_once()
        clock.now = 329
        await dman._monitor_daemons_once()
        assert dman.guardian_failures[0]["incident_id"] == original
        clock.now = 330
        await dman._monitor_daemons_once()
        assert not dman.guardian_failures
        assert "Worker" not in dman._recovery_attempts

    asyncio.run(run())


def test_non_allowlisted_failure_incident_survives_failed_containment():
    dman = manager()
    dman.stalled_daemons.return_value = ["PassiveWorker"]
    dman._contain_daemon = AsyncMock(side_effect=RuntimeError("cleanup failed"))
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        assert dman.guardian_failures[0]["daemon"] == "PassiveWorker"
        assert dman.guardian_failures[0]["exhausted"]
        await dman._monitor_daemons_once()
        dman._contain_daemon.assert_awaited_once_with("PassiveWorker")
        dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


def test_non_allowlisted_repeated_failure_keeps_same_incident():
    dman = manager()
    dman.stalled_daemons.return_value = ["PassiveWorker"]
    dman._contain_daemon = AsyncMock()
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        incident = dman.guardian_failures
        dman._contained.discard("PassiveWorker")
        await dman._monitor_daemons_once()
        assert dman.guardian_failures == incident
        assert dman._contain_daemon.await_count == 2
        dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


def test_non_allowlisted_failure_clears_after_observed_recovery(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman.running_daemons["PassiveWorker"] = worker()
    dman.stalled_daemons.return_value = ["PassiveWorker"]

    async def run():
        await dman._monitor_daemons_once()
        assert dman.guardian_failures
        dman.stalled_daemons.return_value = []
        dman.running_daemons["PassiveWorker"] = worker()
        dman._contained.discard("PassiveWorker")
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
        "Dependent": type("Controller", (), {"REQUIRES": ("Dependency",)})
    }
    dman.running_daemons["Dependent"] = worker(alive=False)
    del dman.reap_exited_daemons
    dman.request = AsyncMock(side_effect=TimeoutError())
    dman.restart_daemon = AsyncMock()

    async def run():
        await dman._monitor_daemons_once()
        assert not dman.guardian_failures
        assert "Dependent" in dman._contained
        dman.restart_daemon.assert_not_awaited()

    asyncio.run(run())


def test_non_allowlisted_intentional_stop_does_not_create_incident():
    dman = manager()
    dman.running_daemons["Dependent"] = worker(alive=False)
    dman._intentional_stops.add("Dependent")
    del dman.reap_exited_daemons
    dman.request = AsyncMock()
    asyncio.run(dman._monitor_daemons_once())
    assert not dman.guardian_failures
    dman.request.assert_not_awaited()


def test_shutdown_during_non_allowlisted_containment_does_not_raise_incident():
    dman = manager()
    dman.stalled_daemons.return_value = ["Dependent"]

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def contain(name):
            entered.set()
            await release.wait()

        dman._contain_daemon = AsyncMock(side_effect=contain)
        task = asyncio.create_task(dman._monitor_daemons_once())
        await entered.wait()
        dman._intentional_stops.add("Dependent")
        release.set()
        await task
        assert not dman.guardian_failures

    asyncio.run(run())


def test_worker_exiting_during_terminate_is_not_restarted_twice():
    dman = manager()
    daemon = worker()
    daemon.snapshot_state = Mock(return_value={})

    def exit_during_terminate():
        daemon.process.is_alive.return_value = False
        raise ProcessLookupError()

    daemon.process.terminate.side_effect = exit_during_terminate
    dman.running_daemons["Worker"] = daemon
    dman.pending_state = {}
    dman.run_daemons = Mock()
    assert asyncio.run(dman.restart_daemon("Worker"))
    dman.run_daemons.assert_called_once_with(daemons=["Worker"])


def test_restart_refuses_to_overlap_a_worker_that_will_not_exit():
    dman = manager()
    daemon = worker()
    daemon.snapshot_state = Mock(return_value={})
    daemon.process.terminate.side_effect = None
    daemon.process.is_alive.return_value = True
    dman.running_daemons["Worker"] = daemon
    dman.pending_state = {}
    dman.run_daemons = Mock()
    assert not asyncio.run(dman.restart_daemon("Worker"))
    dman.run_daemons.assert_not_called()
    assert dman.running_daemons["Worker"] is daemon


def test_failed_recreation_remains_bounded(monkeypatch):
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("cynthia.daemons.dman.time", clock)
    dman = manager()
    dman._DMan__loaded_daemons = {
        "Worker": type("Worker", (), {"REQUIRES": (), "AUTO_RESTART": True})
    }
    dman._needs_restart.add("Worker")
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
    dman._DMan__loaded_daemons = {
        "Worker": type("Worker", (), {"REQUIRES": (), "AUTO_RESTART": True})
    }
    dman._needs_restart.add("Worker")
    dman.run_daemons = Mock(side_effect=ImportError("optional package missing"))

    async def run():
        for clock.now in (0, 10, 20, 30):
            await dman._monitor_daemons_once()
        assert dman.run_daemons.call_count == 1
        assert dman.guardian_failures == []
        assert "Worker" in dman._contained

    asyncio.run(run())


def test_missing_daemon_dependency_does_not_get_automatically_started():
    dman = manager()
    dependency = type("Dependency", (), {"REQUIRES": ()})
    dependent = type("Dependent", (), {"REQUIRES": ("Dependency",)})
    dman._DMan__loaded_daemons = {
        "Dependency": dependency,
        "Dependent": dependent,
    }
    dman._needs_restart.add("Dependent")
    dman.run_daemons = Mock()
    asyncio.run(dman._monitor_daemons_once())
    dman.run_daemons.assert_not_called()
    assert not dman.guardian_failures
    assert "Dependent" in dman._contained


def test_intentional_shutdown_and_monitor_errors_are_not_failures():
    dman = manager()
    dman._intentional_stops.add("Worker")
    dman.reap_exited_daemons.return_value = ["Worker"]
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
    dman.running_daemons["Worker"] = daemon
    dman.pending_state = {}
    dman.run_daemons = Mock()

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def join(*args):
            entered.set()
            await release.wait()

        monkeypatch.setattr("cynthia.daemons.dman.asyncio.to_thread", join)
        task = asyncio.create_task(dman.restart_daemon("Worker"))
        await entered.wait()
        dman._intentional_stops.add("Worker")
        release.set()
        assert not await task
        dman.run_daemons.assert_not_called()

    asyncio.run(run())
