import asyncio
import multiprocessing
import os
import threading
import time
from types import SimpleNamespace

import pytest

from cynthia.daemons.daemon import Daemon
from cynthia.daemons.dman import DMan
from cynthia.daemons.service import ServiceDaemon
from cynthia.utils.config import Config
from cynthia.utils.ipc import (
    Client,
    DaemonOperationError,
    DaemonTimeout,
    DaemonUnavailable,
)
from cynthia.utils.namespace import Namespace


class EchoDaemon(ServiceDaemon):
    CONFIG_SECTION = "echo"

    @property
    def operations(self):
        return {"echo": self.echo, "setting": self.setting}

    async def setting(self, key):
        return self.context.config.get(key)

    async def echo(self, value):
        return {"value": value, "pid": os.getpid()}


class RelayDaemon(ServiceDaemon):
    CONFIG_SECTION = "relay"
    REQUIRES = ("EchoDaemon",)

    @property
    def operations(self):
        return {"relay": self.relay}

    async def relay(self, value):
        return await self.context.request("EchoDaemon", "echo", value=value)


class WorkerEchoDaemon(Daemon):
    IPC_SERVICE = WORKER_IPC = True
    CONFIG_SECTION = "uvc"

    def __init__(self, dman, lock=None):
        super().__init__(dman, lock)
        self.start()

    def loop(self, ns, uns, lock):
        ns.worker_thread = threading.get_ident()
        ns.generation = getattr(ns, "generation", 0) + 1
        if lock is not None:
            lock.acquire()
            lock.release()
        while ns.run:
            time.sleep(0.01)

    @property
    def operations(self):
        return {
            "echo": self.echo,
            "relay": self.relay,
            "notify": self.notify,
            "setting": self.setting,
        }

    async def setting(self, key):
        return self.context.config.get(key)

    async def echo(self, value):
        return {"value": value, "pid": os.getpid(), "thread": threading.get_ident()}

    async def relay(self, value):
        return await self.context.request("EchoDaemon", "echo", value=value)

    async def notify(self, text):
        await self.context.notify(text, alert=True)
        return {"accepted": True}


class ResourceWorker(Daemon):
    IPC_SERVICE = WORKER_IPC = True

    def __init__(self, dman):
        super().__init__(dman, "argument", resources=("second", "absent", "first"))
        self.start()

    def loop(self, ns, uns, second, absent, first, argument):
        ns.received = (second, absent, first, argument)
        while ns.run:
            time.sleep(0.01)

    @property
    def operations(self):
        return {"resources": self.read_resources}

    async def read_resources(self):
        return {"worker": self.ns.received, "context": self.context.resources}


class SuspendableWorker(WorkerEchoDaemon):
    SUSPENDABLE_WORKER = True
    WORKLOAD_NAME = "example"


def test_suspended_worker_keeps_ipc_alive_and_resumes(tmp_path):
    async def run():
        with multiprocessing.Manager() as manager:
            dman = _worker_manager(manager, tmp_path)
            dman.process_state = SimpleNamespace(stopped={"example"})
            dman.endpoints["SuspendableWorker"] = str(tmp_path / "suspend.sock")
            daemon = SuspendableWorker(dman)
            client = Client(dman.endpoints)
            try:
                await _wait_worker(client, "SuspendableWorker")
                assert await client.request("SuspendableWorker", "workload_status") == {
                    "suspended": True,
                    "running": False,
                }
                assert await client.request("SuspendableWorker", "resume_workload") == {
                    "suspended": False
                }
                async with asyncio.timeout(5):
                    while getattr(daemon.ns, "generation", 0) < 1:
                        await asyncio.sleep(0.01)
                assert (await client.request("SuspendableWorker", "echo", value=7))[
                    "value"
                ] == 7
                assert await client.request(
                    "SuspendableWorker", "suspend_workload"
                ) == {"suspended": True}
                assert daemon.process.is_alive()
                assert await client.request(
                    "SuspendableWorker", "suspend_workload"
                ) == {"suspended": True}
            finally:
                daemon.ns.run = False
                daemon.process.join(5)
                if daemon.process.is_alive():
                    daemon.process.terminate()
                    daemon.process.join(5)
                daemon.close()

    asyncio.run(run())


def test_worker_receives_selected_resources_and_context_snapshot(tmp_path):
    async def run():
        with multiprocessing.Manager() as manager:
            dman = _worker_manager(manager, tmp_path)
            dman.resources = {"first": 1, "second": 2, "other": 3}
            dman.endpoints["ResourceWorker"] = str(tmp_path / "resource.sock")
            daemon = ResourceWorker(dman)
            client = Client(dman.endpoints)
            try:
                await _wait_worker(client, "ResourceWorker")
                result = await client.request("ResourceWorker", "resources")
                assert result == {
                    "worker": [2, None, 1, "argument"],
                    "context": {"first": 1, "second": 2, "other": 3},
                }
            finally:
                daemon.ns.run = False
                daemon.process.join(5)
                if daemon.process.is_alive():
                    daemon.process.terminate()
                    daemon.process.join(5)
                daemon.close()

    asyncio.run(run())


async def _wait_worker(client, name="WorkerEchoDaemon"):
    async with asyncio.timeout(5):
        while True:
            try:
                if (await client.request(name, "ready", timeout=0.2))["ready"]:
                    return
            except (DaemonUnavailable, TimeoutError):
                pass
            await asyncio.sleep(0.02)


def _worker_manager(manager, tmp_path):
    return SimpleNamespace(
        context=SimpleNamespace(
            config=Config(
                {"uvc": {"unused": 1}},
                registry={"prefixes": {"sample_": "uvc."}, "sections": ["uvc"]},
            ),
            env=Namespace({}),
            args=Namespace({}),
            drive_path=None,
        ),
        uns=manager.Namespace(),
        namespaces=manager.dict(),
        pending_state={},
        resources={},
        endpoints={
            "WorkerEchoDaemon": str(tmp_path / "worker.sock"),
            "EchoDaemon": str(tmp_path / "echo.sock"),
            "Bot": str(tmp_path / "bot.sock"),
        },
    )


def _close_workers(daemons):
    for daemon in daemons:
        daemon.ns.run = False
        daemon.process.join(2)
        if daemon.process.is_alive():
            daemon.process.kill()
            daemon.process.join(2)
        daemon.close()


def test_worker_ipc_is_child_owned_direct_and_configuration_is_truthful(tmp_path):
    with multiprocessing.Manager() as manager:
        dman = _worker_manager(manager, tmp_path)
        echo, worker = EchoDaemon(dman), WorkerEchoDaemon(dman)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await _wait_worker(client)
            for peer in ("EchoDaemon", "WorkerEchoDaemon"):
                await _wait_worker(client, peer)
                assert await client.request(peer, "setting", key="sample_unused") == 1
            result = await client.request("WorkerEchoDaemon", "echo", value="local")
            assert result["pid"] == worker.process.pid != os.getpid()
            assert result["thread"] != worker.ns.worker_thread
            assert await client.request("WorkerEchoDaemon", "relay", value="peer") == {
                "value": "peer",
                "pid": echo.process.pid,
            }
            settings = {"uvc": {"unused": 2}}
            for revision in (1, 2):
                result = await client.request(
                    "WorkerEchoDaemon",
                    "configure",
                    settings=settings,
                    revision=revision,
                )
                assert result["restart_required"]
            generation = worker.ns.generation
            assert await client.request("WorkerEchoDaemon", "restart") == {
                "restarted": True
            }
            async with asyncio.timeout(1):
                while worker.ns.generation == generation:
                    await asyncio.sleep(0.01)
            assert worker.ns.run
            assert (await client.request("WorkerEchoDaemon", "status"))[
                "configuration_pending"
            ]
            await client.request("WorkerEchoDaemon", "shutdown")

        try:
            asyncio.run(run())
            worker.process.join(2)
            assert not worker.process.is_alive()
        finally:
            _close_workers([worker, echo])


def test_worker_hang_does_not_block_ipc_and_cancelled_recovery_fails_closed(tmp_path):
    lock = multiprocessing.Lock()
    lock.acquire()
    with multiprocessing.Manager() as manager:
        dman = _worker_manager(manager, tmp_path)
        worker = WorkerEchoDaemon(dman, lock)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await _wait_worker(client)
            assert (
                await client.request("WorkerEchoDaemon", "echo", value="responsive")
            )["value"] == "responsive"
            with pytest.raises(DaemonTimeout):
                await client.request("WorkerEchoDaemon", "restart", timeout=0.02)
            async with asyncio.timeout(1):
                while (
                    not getattr(worker.ns, "restart_required", False) or worker.ns.run
                ):
                    await asyncio.sleep(0.01)
            assert not worker.ns.run
            assert worker.ns.generation == 1
            watchdog = DMan.__new__(DMan)
            watchdog._DMan__running_daemons = {"WorkerEchoDaemon": worker}
            assert watchdog.stalled_daemons() == ["WorkerEchoDaemon"]

        try:
            before = time.monotonic()
            asyncio.run(run())
            assert time.monotonic() - before < 2
        finally:
            lock.release()
            _close_workers([worker])


def test_worker_notice_waits_for_bot_endpoint_without_shared_mailbox(tmp_path):
    from cynthia.utils.ipc import Server

    with multiprocessing.Manager() as manager:
        dman = _worker_manager(manager, tmp_path)
        worker = WorkerEchoDaemon(dman)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await _wait_worker(client)
            await client.request("WorkerEchoDaemon", "notify", text="before Bot")
            received = asyncio.Queue()

            async def notify(**event):
                received.put_nowait(event)
                return {"accepted": True}

            server = Server(dman.endpoints["Bot"], {"notify": notify})
            await server.start()
            try:
                event = await asyncio.wait_for(received.get(), 4)
                assert event == {
                    "source": "WorkerEchoDaemon",
                    "text": "before Bot",
                    "alert": True,
                }
            finally:
                await server.close()

        try:
            asyncio.run(run())
        finally:
            _close_workers([worker])


def test_dependency_order_rejects_missing_and_cycles():
    dman = DMan.__new__(DMan)
    dman._DMan__loaded_daemons = Namespace(
        {"RelayDaemon": RelayDaemon, "EchoDaemon": EchoDaemon}
    )
    assert dman._dependency_order() == ["EchoDaemon", "RelayDaemon"]
    dman._DMan__loaded_daemons.pop("EchoDaemon", None)
    with pytest.raises(ValueError, match="not loaded"):
        dman._dependency_order()

    class Circular(ServiceDaemon):
        REQUIRES = ("Circular",)

    dman._DMan__loaded_daemons = Namespace({"Circular": Circular})
    with pytest.raises(ValueError, match="cycle"):
        dman._dependency_order()


def test_service_readiness_checks_do_not_serialize_independent_peers(tmp_path):
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        dman._DMan__loaded_daemons = Namespace(
            {"EchoDaemon": EchoDaemon, "RelayDaemon": RelayDaemon}
        )
        dman.endpoints = {
            "Bot": str(tmp_path / "bot.sock"),
            "EchoDaemon": "unused",
            "RelayDaemon": "unused",
        }
        dman.context = SimpleNamespace(config=Namespace({}))
        entered, release = asyncio.Queue(), asyncio.Event()

        async def request(name, operation, **kwargs):
            entered.put_nowait(name)
            await release.wait()
            return {"ready": True}

        dman.request = request
        dman.configure = AsyncMock()
        task = asyncio.create_task(dman.start_services())
        try:
            assert {await asyncio.wait_for(entered.get(), 1) for _ in range(2)} == {
                "EchoDaemon",
                "RelayDaemon",
            }
            release.set()
            await asyncio.wait_for(task, 1)
            dman.configure.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if dman._event_server is not None:
                await dman._event_server.close()

    asyncio.run(run())


def test_unready_service_with_startup_report_notifies_owner(tmp_path):
    from unittest.mock import AsyncMock

    class ReportingDaemon(ServiceDaemon):
        STARTUP_REPORT_OPERATION = "startup_report"

    async def run():
        dman = DMan.__new__(DMan)
        dman.SERVICE_READY_TIMEOUT = 0.01
        dman._DMan__loaded_daemons = Namespace({"ReportingDaemon": ReportingDaemon})
        dman.endpoints = {
            "Bot": str(tmp_path / "bot.sock"),
            "ReportingDaemon": "unused",
        }
        dman.context = SimpleNamespace(config=Namespace({}))
        dman.request = AsyncMock(side_effect=DaemonUnavailable("unavailable"))
        dman.configure = AsyncMock()
        try:
            await dman.start_services()
            event = dman._events.get_nowait()
            assert event["source"] == "ReportingDaemon"
            assert "services are unavailable" in event["text"]
        finally:
            await dman._event_server.close()

    asyncio.run(run())


def test_unready_service_without_startup_report_notifies_owner(tmp_path):
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        dman.SERVICE_READY_TIMEOUT = 0.01
        dman._DMan__loaded_daemons = Namespace({"EchoDaemon": EchoDaemon})
        dman.endpoints = {"Bot": str(tmp_path / "bot.sock"), "EchoDaemon": "unused"}
        dman.context = SimpleNamespace(config=Namespace({}))
        dman.request = AsyncMock(side_effect=DaemonUnavailable("unavailable"))
        dman.configure = AsyncMock(return_value={"EchoDaemon": "sensitive details"})
        try:
            await dman.start_services()
            event = dman._events.get_nowait()
            assert event["source"] == "EchoDaemon"
            assert "services are unavailable" in event["text"]
            assert dman._startup_configuration_failures == {
                "EchoDaemon": "sensitive details"
            }
        finally:
            await dman._event_server.close()

    asyncio.run(run())


def test_service_configuration_serializes_revisions():
    from cynthia.daemons.service import ServiceDaemon
    from cynthia.utils.config import Config

    async def run():
        daemon = ServiceDaemon.__new__(ServiceDaemon)
        daemon.ns = SimpleNamespace(config_revision=0)
        daemon.context = SimpleNamespace(config=Config({"worker": {"value": 0}}))
        entered, release = asyncio.Event(), asyncio.Event()
        observed = []

        async def configured():
            if daemon.context.config.get("worker.value") == 1:
                entered.set()
                await release.wait()
            observed.append(daemon.context.config.get("worker.value"))

        daemon.configured = configured
        first = asyncio.create_task(daemon.configure({"worker": {"value": 1}}, 1))
        await entered.wait()
        second = asyncio.create_task(daemon.configure({"worker": {"value": 2}}, 2))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        assert observed == [1, 2]
        assert daemon.context.config.get("worker.value") == 2
        assert daemon.ns.config_revision == 2

    asyncio.run(run())


def test_daemon_submits_resolved_status_through_bot_ipc(tmp_path):
    import discord

    from cynthia.daemons.service import ServiceContext
    from cynthia.utils.drive import Drive
    from cynthia.utils.ipc import Client, Server
    from cynthia.utils.status import StatusAuthority

    async def run():
        path = str(tmp_path / "bot.sock")
        dman = DMan.__new__(DMan)
        dman.endpoints = {"Bot": path, "ExampleDaemon": "unused"}
        dman.plugin_daemons = {"example": ["ExampleDaemon"]}
        dman.status_authority = StatusAuthority(Drive(tmp_path))
        server = Server(
            path,
            {
                "status.update": dman._status_event,
                "status.declare": dman._status_declare,
                "status.activities": dman._status_activities,
                "status.persist": dman._status_persist,
                "status.restore": dman._status_restore,
            },
        )
        await server.start()
        client = Client({"Bot": path})
        context = SimpleNamespace(name="ExampleDaemon", request=client.request)
        try:
            await ServiceContext.declare_status(
                context, {"game": {"description": "Detected game"}}
            )
            result = await ServiceContext.update_status(context, {"game": "Example"})
            assert result == {"applied": True}
            assert await dman.status_authority.snapshot() == {"game": "Example"}
            assert dman.status_authority.fields() == {
                "game": {"description": "Detected game"}
            }
            await ServiceContext.set_status_activities(
                context, ["Hunting", lambda: discord.Game(name="Example")]
            )
            activities = await dman.status_authority.activities()
            assert activities[0] == "Hunting"
            assert isinstance(activities[1], discord.Game)
            assert activities[1].name == "Example"
            assert await ServiceContext.persist_status(context) == {"saved": True}
            dman.status_authority.remove("example")
            assert await ServiceContext.restore_status(context) == {"restored": True}
            assert await dman.status_authority.snapshot() == {"game": "Example"}
            with pytest.raises(ValueError, match="JSON-compatible"):
                await dman._status_event("ExampleDaemon", {"game": object()})
            with pytest.raises(ValueError, match="Invalid daemon"):
                await dman._status_event("unknown", {"game": "Example"})
        finally:
            await server.close()

    asyncio.run(run())


def test_real_daemons_communicate_without_bot_and_shutdown(tmp_path):
    with multiprocessing.Manager() as manager:
        dman = SimpleNamespace(
            context=SimpleNamespace(
                config=Namespace({}),
                env=Namespace({}),
                args=Namespace({}),
                drive_path=None,
            ),
            uns=manager.Namespace(),
            namespaces=manager.dict(),
            pending_state={},
            resources={},
            endpoints={
                "EchoDaemon": str(tmp_path / "echo.sock"),
                "RelayDaemon": str(tmp_path / "relay.sock"),
            },
        )
        echo = EchoDaemon(dman)
        relay = RelayDaemon(dman)
        daemons = [echo, relay]

        async def run():
            client = Client(dman.endpoints, backoff=0)
            async with asyncio.timeout(5):
                while True:
                    try:
                        await client.request("RelayDaemon", "ready", timeout=0.5)
                        break
                    except (DaemonUnavailable, TimeoutError):
                        await asyncio.sleep(0.05)
            result = await client.request("RelayDaemon", "relay", value="direct")
            assert result == {"value": "direct", "pid": echo.process.pid}
            assert echo.process.pid != os.getpid()

        try:
            asyncio.run(run())
            for daemon in reversed(daemons):
                daemon.ns.run = False
                daemon.process.join(3)
                assert not daemon.process.is_alive()
        finally:
            for daemon in daemons:
                if daemon.process.is_alive():
                    daemon.process.kill()
                    daemon.process.join(2)
                daemon.close()


def test_daemon_only_patches_its_own_config():
    from cynthia.utils.config import Config

    dman = DMan.__new__(DMan)
    dman._DMan__loaded_daemons = Namespace({"EchoDaemon": EchoDaemon})
    dman.context = SimpleNamespace(config=Config({"echo": {"value": 1}}))

    async def run():
        assert await dman._config_event("EchoDaemon", {"echo.value": 2}) == {
            "applied": True
        }
        assert dman.context.config.get("echo.value", None) == 2
        with pytest.raises(ValueError, match="own configuration"):
            await dman._config_event("EchoDaemon", {"owner": "changed"})

    asyncio.run(run())


def test_discovery_registers_package_and_nested_definition_once(monkeypatch):
    import sys
    from types import ModuleType

    import cynthia.daemons.dman as module

    package = ModuleType("cynthia.daemons.example")
    implementation = ModuleType("cynthia.daemons.example.worker")
    worker = type(
        "ExampleDaemon",
        (ServiceDaemon,),
        {"__module__": implementation.__name__},
    )
    package.ExampleDaemon = implementation.ExampleDaemon = worker
    monkeypatch.setitem(sys.modules, package.__name__, package)
    monkeypatch.setitem(sys.modules, implementation.__name__, implementation)
    monkeypatch.setattr(
        module,
        "_core_modules",
        lambda *a, **k: ["example", "example.worker"],
    )
    dman = DMan.__new__(DMan)
    count, errors = dman.load_daemons()
    assert errors == []
    assert count == 1
    assert dman.loaded_daemons["ExampleDaemon"] is worker


def test_failed_configuration_is_resynced_and_declared_boot_settings_reported():
    from unittest.mock import AsyncMock

    from cynthia.utils.config import Config

    async def run():
        old = Config({"worker": {"rate": 30, "delay": 1000}})
        new = Config({"worker": {"rate": 60, "delay": 2000}})
        dman = DMan.__new__(DMan)
        dman.CONFIG_RETRY_TIMEOUT = 0
        dman._config_revision = 0
        dman._pending_configuration = {}
        dman._applied_settings = {"Worker": old.dict(), "Consumer": old.dict()}
        dman._DMan__loaded_daemons = {
            "Worker": type(
                "Worker", (), {"CONFIG_SECTION": "worker", "HOT_CONFIG_KEYS": ("rate",)}
            ),
            "Consumer": type(
                "Consumer",
                (),
                {"CONFIG_SECTION": "consumer", "BOOT_CONFIG_PATHS": ("worker.delay",)},
            ),
        }
        dman.endpoints = {"Bot": "unused", "Service": "unused"}
        dman.request = AsyncMock(side_effect=DaemonUnavailable("not ready"))
        failures = await dman.configure(new.dict())
        assert "Service" in failures
        assert failures["Worker"].startswith("restart required")
        assert failures["Consumer"].startswith("restart required")
        dman.request.side_effect = None
        dman.request.return_value = {"revision": 1}
        await dman.retry_configuration()
        assert not dman._pending_configuration
        assert dman.request.await_args.kwargs["settings"] == new.dict()
        assert dman._applied_settings["Service"] == new.dict()

    asyncio.run(run())


def test_manager_does_not_record_an_older_configuration_after_a_newer_one():
    async def run():
        dman = DMan.__new__(DMan)
        dman._config_revision = 0
        dman._pending_configuration = {}
        dman._applied_settings = {}
        dman.endpoints = {"Bot": "unused", "Service": "unused"}
        first_entered, release = asyncio.Event(), asyncio.Event()

        async def request(name, operation, *, revision, **kwargs):
            if revision == 1:
                first_entered.set()
                await release.wait()
            return {"revision": 2}

        dman.request = request
        first = asyncio.create_task(dman.configure({"worker": {"value": 1}}))
        await first_entered.wait()
        await dman.configure({"worker": {"value": 2}})
        release.set()
        await first
        assert dman._applied_settings["Service"]["worker"]["value"] == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "error",
    [
        DaemonUnavailable("not ready"),
        DaemonOperationError("not ready", code="unavailable"),
    ],
)
def test_configuration_waits_for_temporarily_unavailable_daemon(error):
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        dman.CONFIG_RETRY_TIMEOUT = 1
        dman.CONFIG_RETRY_INTERVAL = 0.001
        dman._config_revision = 0
        dman._pending_configuration = {}
        dman._applied_settings = {}
        dman.endpoints = {"Bot": "unused", "Service": "unused"}
        dman.request = AsyncMock(side_effect=[error, {"revision": 1}])
        settings = {"worker": {"value": 2}}
        assert await dman.configure(settings) == {}
        assert dman._applied_settings["Service"] == settings
        assert not dman._pending_configuration
        assert dman.request.await_count == 2

    asyncio.run(run())


def test_retry_retains_unacknowledged_configuration_and_clears_resolved_failure():
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        settings = {"worker": {"value": 2}}
        dman._pending_configuration = {"Service": (settings, 2)}
        dman._startup_configuration_failures = {"Service": "unavailable"}
        dman._applied_settings = {}
        dman.request = AsyncMock(return_value={"revision": 1})
        await dman.retry_configuration()
        assert "Service" in dman._pending_configuration
        assert "Service" in dman._startup_configuration_failures
        dman.request.return_value = {"revision": 2}
        await dman.retry_configuration()
        assert not dman._pending_configuration
        assert not dman._startup_configuration_failures
        assert dman._applied_settings["Service"] == settings

    asyncio.run(run())


def test_configuration_rejects_unacknowledged_revision():
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        dman._config_revision = 0
        dman._pending_configuration = {}
        dman._applied_settings = {}
        dman.endpoints = {"Bot": "unused", "Service": "unused"}
        dman.request = AsyncMock(return_value={"revision": 0})
        settings = {"worker": {"value": 2}}
        failures = await dman.configure(settings)
        assert "Service" in failures
        assert dman._pending_configuration["Service"] == (settings, 1)
        assert "Service" not in dman._applied_settings

    asyncio.run(run())


def test_unavailable_configuration_is_reported_and_remains_pending():
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        dman.CONFIG_RETRY_TIMEOUT = 0
        dman._config_revision = 0
        dman._pending_configuration = {}
        dman._applied_settings = {}
        dman.endpoints = {"Bot": "unused", "Service": "unused"}
        dman.request = AsyncMock(side_effect=DaemonUnavailable("not ready"))
        settings = {"worker": {"value": 2}}
        failures = await dman.configure(settings)
        assert failures == {"Service": "not ready"}
        assert dman._pending_configuration["Service"] == (settings, 1)

    asyncio.run(run())


def test_manager_does_not_write_owned_media_controls_before_ipc():
    from unittest.mock import AsyncMock

    async def run():
        dman = DMan.__new__(DMan)
        dman.CONFIG_RETRY_TIMEOUT = 0
        dman.uns = SimpleNamespace(
            web_fps=20, web_height=480, obs_fps=30, obs_height=720
        )
        dman._config_revision = 0
        dman._pending_configuration = {}
        dman._applied_settings = {}
        dman.endpoints = {"CYStream": "unused", "OBSFeedDaemon": "unused"}
        dman.request = AsyncMock(side_effect=DaemonUnavailable("offline"))
        await dman.configure(
            {
                "cystream": {"fps": 60, "height": 1080},
                "obsfeed": {"fps": 60, "height": 1080},
            }
        )
        assert (dman.uns.web_fps, dman.uns.web_height) == (20, 480)
        assert (dman.uns.obs_fps, dman.uns.obs_height) == (30, 720)

    asyncio.run(run())


def test_default_health_does_not_claim_connectivity_or_feature_health():
    from cynthia.daemons.service import ServiceDaemon

    daemon = ServiceDaemon.__new__(ServiceDaemon)
    assert asyncio.run(daemon.health()) == {
        "liveness": "alive",
        "readiness": "ready",
        "connectivity": "unknown",
        "condition": "unknown",
    }
