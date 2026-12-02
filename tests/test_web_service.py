import asyncio
import gzip
import socket
import sys
from multiprocessing import Manager
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter

from cynthia.plugins import Plugin, PluginManager
from cynthia.utils.config import Config
from cynthia.utils.drive import Drive
from cynthia.utils.ipc import Client, DaemonUnavailable
from cynthia.utils.namespace import Namespace
from cynthia.web import WebHost
from cynthia.web_service import WebHostDaemon


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_web_service_isolates_failed_and_conflicting_plugins(monkeypatch):
    module = ModuleType("test_web_service_exports")

    def router(path, value):
        result = APIRouter()
        result.add_api_route(path, lambda: value)
        return result

    module.first = lambda context: router("/first", "first")
    module.conflict = lambda context: router("/first", "conflict")
    module.other = lambda context: router("/other", "other")
    monkeypatch.setitem(sys.modules, module.__name__, module)

    async def run():
        port = available_port()
        service = object.__new__(WebHostDaemon)
        service.context = SimpleNamespace(config=Config({"web": {"port": port}}))
        service.ns = SimpleNamespace()
        service._web_plugins = (
            ("first", ("test_web_service_exports:first",), ()),
            ("bad", ("test_web_service_exports:conflict",), ()),
            ("dependent", ("test_web_service_exports:other",), ("bad",)),
            ("other", ("test_web_service_exports:other",), ()),
        )
        service._all_plugins = {name for name, _, _ in service._web_plugins}
        await service.initialize()
        try:
            status = await service.status()
            assert status["ports"] == [port]
            assert set(status["errors"]) == {"bad", "dependent"}
            async with httpx.AsyncClient() as client:
                base = f"http://127.0.0.1:{port}"
                assert (await client.get(base + "/first")).json() == "first"
                assert (await client.get(base + "/other")).json() == "other"
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_web_host_reports_unexpected_listener_exit():
    async def run():
        host = WebHost(available_port())
        router = APIRouter()
        router.add_api_route("/status", lambda: None)
        host.register("plugin", router)
        await host.start()
        try:
            host._servers[host.default_port].should_exit = True
            with pytest.raises(RuntimeError, match="exited unexpectedly"):
                async with asyncio.timeout(5):
                    await host.wait()
        finally:
            await host.close()

    asyncio.run(run())


def test_stream_access_log_survives_host_restart(tmp_path, monkeypatch):
    module = ModuleType("test_stream_access_log_exports")
    router = APIRouter()
    router.add_api_route("/status", lambda: "ok")
    module.create = lambda context: router
    monkeypatch.setitem(sys.modules, module.__name__, module)

    async def run():
        port = available_port()
        service = object.__new__(WebHostDaemon)
        service.context = SimpleNamespace(
            config=Config({"web": {"port": port}}), drive=Drive(tmp_path)
        )
        service.ns = SimpleNamespace()
        service._web_plugins = (
            ("cystream", ("test_stream_access_log_exports:create",), ()),
        )
        service._all_plugins = {"cystream"}
        await service.initialize()
        try:
            async with httpx.AsyncClient() as client:
                await client.get(f"http://127.0.0.1:{port}/status")
                await service.restart()
                await client.get(f"http://127.0.0.1:{port}/status")
        finally:
            await service.shutdown()

    asyncio.run(run())
    with gzip.open(tmp_path / "uvicorn_access.log.gz", "rt") as log:
        assert log.read().count('"GET /status HTTP/1.1" 200') == 2


def test_web_daemon_serves_and_shuts_down_in_child_process(tmp_path, monkeypatch):
    module = ModuleType("test_web_process_exports")

    def create_router(context):
        router = APIRouter()
        router.add_api_route("/status", lambda: {"name": context.name})
        return router

    module.create_router = create_router
    monkeypatch.setitem(sys.modules, module.__name__, module)
    port = available_port()
    manager = Manager()
    context = SimpleNamespace(
        config=Config({"web": {"port": port}}),
        env=Namespace(),
        args=Namespace(),
        drive_path=None,
        plugins=SimpleNamespace(
            active={
                "example": Plugin(
                    "example",
                    "",
                    web=("test_web_process_exports:create_router",),
                )
            }
        ),
    )
    dman = SimpleNamespace(
        context=context,
        uns=manager.Namespace(),
        namespaces=manager.dict(),
        ring=None,
        native_ring=None,
        audio_ring=None,
        endpoints={"WebHostDaemon": str(tmp_path / "web.sock")},
    )
    daemon = WebHostDaemon(dman)
    dman.namespaces["WebHostDaemon"] = daemon.ns

    async def run():
        client = Client(dman.endpoints)
        async with asyncio.timeout(10):
            while True:
                try:
                    await client.request("WebHostDaemon", "ready", timeout=1)
                    break
                except (DaemonUnavailable, TimeoutError):
                    await asyncio.sleep(0.05)
        assert daemon.process.is_alive()
        async with httpx.AsyncClient() as http:
            response = await http.get(f"http://127.0.0.1:{port}/status")
            assert response.json() == {"name": "WebHostDaemon"}
        assert await client.request("WebHostDaemon", "status") == {
            "ports": [port],
            "errors": {},
            "plugins": ["example"],
            "serving": True,
        }
        restarted = await client.request("WebHostDaemon", "restart", timeout=10)
        assert restarted["serving"] is True
        async with httpx.AsyncClient() as http:
            response = await http.get(f"http://127.0.0.1:{port}/status")
            assert response.json() == {"name": "WebHostDaemon"}
        await client.request("WebHostDaemon", "shutdown")

    try:
        asyncio.run(run())
    finally:
        daemon.ns.run = False
        daemon.process.join(10)
        if daemon.process.is_alive():
            daemon.process.terminate()
            daemon.process.join(5)
        daemon._manager.shutdown()
        manager.shutdown()
    assert daemon.process.exitcode == 0
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))


def test_manager_hosts_plugins_and_disables_colliding_dependents(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from cynthia.daemons import dman as dman_module

    module = ModuleType("test_managed_web_exports")

    def factory(path):
        def create(context):
            router = APIRouter()
            router.add_api_route(path, lambda: path)
            return router

        return create

    module.first = factory("/first")
    module.conflict = factory("/first")
    module.child = factory("/child")
    module.other = factory("/other")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(dman_module, "_core_modules", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        dman_module.DMan,
        "_create_frame_rings",
        lambda self: (Mock(), Mock(), Mock()),
    )
    plugins = PluginManager(tmp_path / "plugins.toml")
    plugins.active = {
        "first": Plugin("first", "", web=("test_managed_web_exports:first",)),
        "bad": Plugin("bad", "", web=("test_managed_web_exports:conflict",)),
        "bridge": Plugin("bridge", "", requires=("bad",)),
        "child": Plugin(
            "child",
            "",
            requires=("bridge",),
            web=("test_managed_web_exports:child",),
        ),
        "other": Plugin("other", "", web=("test_managed_web_exports:other",)),
    }
    port = available_port()
    context = SimpleNamespace(
        config=Config({"web": {"port": port}}),
        env=Namespace(),
        args=Namespace(),
        drive_path=None,
        plugins=plugins,
    )
    manager = dman_module.DMan(context)

    async def run():
        try:
            await manager.start_services()
            assert set(plugins.active) == {"first", "other"}
            assert set(plugins.disabled) == {"bad", "bridge", "child"}
            status = await manager.request("WebHostDaemon", "status")
            assert status["plugins"] == ["first", "other"]
            async with httpx.AsyncClient() as client:
                base = f"http://127.0.0.1:{port}"
                assert (await client.get(base + "/first")).json() == "/first"
                assert (await client.get(base + "/other")).json() == "/other"
                assert (await client.get(base + "/child")).status_code == 404
        finally:
            await manager.stop_daemons()

    asyncio.run(run())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))


def test_manager_does_not_discover_bundled_web_servers(monkeypatch, tmp_path):
    from cynthia.daemons import dman as dman_module

    monkeypatch.setattr(
        dman_module.pkgutil,
        "iter_modules",
        lambda *args, **kwargs: [
            SimpleNamespace(name="cynthia.daemons.cystream", ispkg=False),
            SimpleNamespace(name="cynthia.daemons.webrtc", ispkg=False),
            SimpleNamespace(name="cynthia.daemons.twitch", ispkg=True),
        ],
    )
    monkeypatch.setattr(
        dman_module.pkgutil,
        "walk_packages",
        lambda *args, **kwargs: pytest.fail("Excluded packages must not be imported."),
    )
    manager = object.__new__(dman_module.DMan)
    manager.context = SimpleNamespace(plugins=PluginManager(tmp_path / "plugins.toml"))
    count, errors = manager.load_daemons()
    assert count == 0
    assert not errors
