import asyncio
import socket
import sys
from contextlib import asynccontextmanager
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter, WebSocket
from fastapi.testclient import TestClient

from cynthia.web import WebHost


def available_ports(count):
    sockets = []
    try:
        for _ in range(count):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def test_no_plugin_routes_do_not_open_a_listener():
    async def run():
        port = available_ports(1)[0]
        host = WebHost(port)
        await host.start()
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        finally:
            await host.close()

    asyncio.run(run())


def test_plugins_share_listener_and_alternate_port_without_sharing_endpoints():
    async def run():
        default, alternate = available_ports(2)
        host = WebHost(default)
        first, second, third = APIRouter(), APIRouter(), APIRouter()

        @first.get("/capture")
        async def capture():
            return {"owner": "capture"}

        @second.get("/status")
        async def status():
            return {"owner": "api"}

        @third.get("/capture")
        async def alternate_capture():
            return {"owner": "other"}

        host.register("capture", first)
        host.register("api", second)
        host.register("other", third, port=alternate)
        await host.start()
        try:
            async with httpx.AsyncClient() as client:
                base = f"http://127.0.0.1:{default}"
                other = f"http://127.0.0.1:{alternate}"
                assert (await client.get(base + "/capture")).json() == {
                    "owner": "capture"
                }
                assert (await client.get(base + "/status")).json() == {"owner": "api"}
                assert (await client.get(other + "/capture")).json() == {
                    "owner": "other"
                }
                assert (await client.get(other + "/status")).status_code == 404
        finally:
            await host.close()

    asyncio.run(run())


def test_explicit_read_imports_work_across_ports_without_exposing_other_routes():
    async def run():
        default, alternate = available_ports(2)
        host = WebHost(default)
        consumer, provider = APIRouter(), APIRouter()
        consumer.add_api_route("/page", lambda: "page")
        consumer.cynthia_web_imports = [("api", "/status"), ("api", "/write")]
        provider.add_api_route("/status", lambda: {"ok": True})
        provider.add_api_route("/secret", lambda: "not imported")
        provider.add_api_route("/write", lambda: None, methods=["POST"])
        host.register("consumer", consumer)
        host.register("api", provider, port=alternate)
        await host.start()
        try:
            async with httpx.AsyncClient() as client:
                base = f"http://127.0.0.1:{default}"
                assert (await client.get(base + "/__cynthia/api/status")).json() == {
                    "ok": True
                }
                assert (
                    await client.get(base + "/__cynthia/api/secret")
                ).status_code == 404
                assert (
                    await client.post(base + "/__cynthia/api/write")
                ).status_code == 404
                assert (await client.get(base + "/status")).status_code == 404
        finally:
            await host.close()

    asyncio.run(run())


def test_plugin_websocket_routes_share_application_with_http():
    async def run():
        port = available_ports(1)[0]
        host = WebHost(port)
        router = APIRouter()

        @router.websocket("/events")
        async def events(websocket: WebSocket):
            await websocket.accept()
            await websocket.send_text("ready")
            await websocket.close()

        host.register("events", router)
        await host.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"GET /events HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            await writer.drain()
            assert b"101 Switching Protocols" in await reader.readuntil(b"\r\n\r\n")
            assert await reader.readexactly(2) == b"\x81\x05"
            assert await reader.readexactly(5) == b"ready"
            writer.close()
            await writer.wait_closed()
        finally:
            await host.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "existing,new",
    [
        ("/item", "/item"),
        ("/item/{name}", "/item/one"),
        ("/item/{name}", "/item/{number:int}"),
        ("/assets/{path:path}", "/assets/css/main.css"),
        ("/docs", "/docs"),
        ("/__cynthia/api/status", "/__cynthia/api/status"),
    ],
)
def test_cross_plugin_or_core_endpoint_collisions_are_rejected(existing, new):
    host = WebHost()
    first, second = APIRouter(), APIRouter()
    first.add_api_route(existing, lambda: None)
    second.add_api_route(new, lambda: None)
    if existing in {"/docs", "/__cynthia/api/status"}:
        with pytest.raises(ValueError, match="core endpoint"):
            host.register("first", first)
    else:
        host.register("first", first)
        with pytest.raises(ValueError, match="conflicts"):
            host.register("second", second)


def test_rejected_router_does_not_partially_register():
    host = WebHost()
    first, conflicting = APIRouter(), APIRouter()
    first.add_api_route("/used", lambda: None)
    conflicting.add_api_route("/unused", lambda: None)
    conflicting.add_api_route("/used", lambda: None)
    host.register("first", first)
    with pytest.raises(ValueError, match="conflicts"):
        host.register("second", conflicting)
    app = host._servers[8000].config.app
    with TestClient(app) as client:
        assert client.get("/unused").status_code == 404


def test_plugin_exports_receive_context_and_share_listener(monkeypatch):
    module = ModuleType("test_web_exports")

    def create_router(context):
        router = APIRouter()

        @router.get("/status")
        async def status():
            return {"name": context.name}

        return router

    module.create_router = create_router
    monkeypatch.setitem(sys.modules, module.__name__, module)
    host = WebHost()
    host.register_exports(
        "plugin", ["test_web_exports:create_router"], SimpleNamespace(name="plugin")
    )
    with TestClient(host._servers[8000].config.app) as client:
        assert client.get("/status").json() == {"name": "plugin"}


def test_failed_plugin_export_does_not_register_any_routes(monkeypatch):
    module = ModuleType("test_failed_web_exports")
    router = APIRouter()
    router.add_api_route("/unused", lambda: None)
    module.good = lambda context: router
    module.bad = lambda context: object()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    host = WebHost()
    with pytest.raises(TypeError, match="must return an APIRouter"):
        host.register_exports(
            "plugin",
            ["test_failed_web_exports:good", "test_failed_web_exports:bad"],
            None,
        )
    assert not host._servers


def test_plugin_export_conflict_leaves_existing_routes_intact(monkeypatch):
    module = ModuleType("test_conflicting_web_exports")
    router = APIRouter()
    router.add_api_route("/unused", lambda: None)
    router.add_api_route("/used", lambda: None)
    module.create_router = lambda context: router
    monkeypatch.setitem(sys.modules, module.__name__, module)
    host = WebHost()
    existing = APIRouter()
    existing.add_api_route("/used", lambda: {"owner": "first"})
    host.register("first", existing)

    with pytest.raises(ValueError, match="conflicts"):
        host.register_exports(
            "second", ["test_conflicting_web_exports:create_router"], None
        )
    with TestClient(host._servers[8000].config.app) as client:
        assert client.get("/used").json() == {"owner": "first"}
        assert client.get("/unused").status_code == 404


def test_plugin_export_lifespan_runs_with_listener(monkeypatch):
    events = []
    module = ModuleType("test_lifespan_web_exports")

    @asynccontextmanager
    async def lifespan(app):
        events.append("start")
        yield
        events.append("stop")

    def create_router(context):
        router = APIRouter(lifespan=lifespan)
        router.add_api_route("/status", lambda: None)
        return router

    module.create_router = create_router
    monkeypatch.setitem(sys.modules, module.__name__, module)
    host = WebHost()
    host.register_exports("plugin", ["test_lifespan_web_exports:create_router"], None)
    with TestClient(host._servers[8000].config.app):
        assert events == ["start"]
    assert events == ["start", "stop"]


def test_started_host_rejects_exports_before_calling_factory(monkeypatch):
    module = ModuleType("test_started_web_exports")
    calls = []
    module.create_router = lambda context: calls.append(context)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    async def run():
        host = WebHost()
        await host.start()
        try:
            with pytest.raises(RuntimeError, match="after the web host starts"):
                host.register_exports(
                    "plugin", ["test_started_web_exports:create_router"], None
                )
            assert calls == []
        finally:
            await host.close()

    asyncio.run(run())


def test_router_lifespan_stops_with_listener():
    events = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("start")
        yield
        events.append("stop")

    async def run():
        host = WebHost(available_ports(1)[0])
        router = APIRouter(lifespan=lifespan)
        router.add_api_route("/test", lambda: None)
        host.register("plugin", router)
        await host.start()
        assert events == ["start"]
        await host.close()
        assert events == ["start", "stop"]

    asyncio.run(run())


def test_failed_port_binding_releases_other_sockets():
    async def run():
        first, busy = available_ports(2)
        host = WebHost(first)
        router = APIRouter()
        router.add_api_route("/test", lambda: None)
        host.register("one", router)
        host.register("two", router, port=busy)
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", busy))
            occupied.listen()
            with pytest.raises(OSError):
                await host.start()
            with socket.socket() as check:
                check.bind(("127.0.0.1", first))

    asyncio.run(run())
