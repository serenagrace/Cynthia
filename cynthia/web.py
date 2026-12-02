"""Shared, opt-in HTTP and WebSocket listeners for plugin routes."""

import asyncio
import importlib
import re
import socket
from contextlib import contextmanager
from importlib.resources import files

import uvicorn
from fastapi import APIRouter, FastAPI
from starlette.routing import Route, WebSocketRoute

_PARAMETER = re.compile(r"\{[^{}]+\}")
_PATH_PARAMETER = re.compile(r"\{[^{}]+:path\}")
_RESERVED = (
    "/openapi.json",
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
    "/__cynthia/{path:path}",
)


def render_overlay():
    """Render the bundled overlay template for independently installed plugins."""
    from cynthia.utils.version import display_version

    directory = files("cynthia").joinpath("site", "html")
    html = directory.joinpath("overlay.html").read_text(encoding="utf-8")
    pad = directory.joinpath("pad.html").read_text(encoding="utf-8")
    return html.replace("<!--VERSION-->", display_version()).replace("<!--PAD-->", pad)


def _overlap(first, second):
    """Conservatively detect paths which could match the same request."""
    first, second = first.split("/"), second.split("/")
    for left, right in zip(first, second):
        if _PATH_PARAMETER.search(left) or _PATH_PARAMETER.search(right):
            return True
        if left != right and not (_PARAMETER.search(left) or _PARAMETER.search(right)):
            return False
    return len(first) == len(second)


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield

    def install_signal_handlers(self):
        pass


class WebHost:
    """Collect plugin routes and start one localhost listener per requested port."""

    def __init__(self, default_port=8000):
        self.default_port = self._port(default_port)
        self._registrations = {}
        self._routers = {}
        self._imports = {}
        self._servers = {}
        self._tasks = {}
        self._sockets = {}
        self._started = False
        self._closed = asyncio.Event()

    @staticmethod
    def _port(port):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("HTTP listener port must be an integer from 1 to 65535.")
        return port

    def _validate_router(self, owner, router, port):
        if self._started:
            raise RuntimeError("Cannot register routes after the web host starts.")
        if not isinstance(owner, str) or not owner:
            raise ValueError("A route owner is required.")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", owner):
            raise ValueError("Route owner must be a single safe path segment.")
        if not isinstance(router, APIRouter):
            raise TypeError("Plugin routes must be an APIRouter.")
        paths = []
        for route in router.routes:
            if not isinstance(route, (Route, WebSocketRoute)):
                raise ValueError("Nested mounts are not supported in plugin routers.")
            path = route.path
            if any(_overlap(path, reserved) for reserved in _RESERVED):
                raise ValueError(f"Route {path} conflicts with a core endpoint.")
            for existing_owner, existing_path in self._registrations.get(port, ()):
                if existing_owner != owner and _overlap(path, existing_path):
                    raise ValueError(
                        f"Route {path} for {owner} conflicts with "
                        f"{existing_path} owned by {existing_owner} on port {port}."
                    )
            paths.append(path)
        return paths

    def register(self, owner, router, *, port=None):
        """Register a plugin's router before startup; reject cross-plugin overlaps."""
        port = self.default_port if port is None else self._port(port)
        paths = self._validate_router(owner, router, port)
        if not paths:
            return
        if port not in self._servers:
            app = FastAPI()
            config = uvicorn.Config(
                app, host="127.0.0.1", port=port, log_config=None, access_log=True
            )
            self._servers[port] = _Server(config)
            self._registrations[port] = []
        self._servers[port].config.app.include_router(router)
        self._registrations[port].extend((owner, path) for path in paths)
        self._routers.setdefault(owner, []).append(router)
        self._imports.setdefault(port, []).extend(
            getattr(router, "cynthia_web_imports", ())
        )

    def register_exports(self, owner, exports, context, *, port=None):
        """Create and register all of one plugin's routers as one transaction."""
        if self._started:
            raise RuntimeError("Cannot register routes after the web host starts.")
        port = self.default_port if port is None else self._port(port)
        routers = []
        for export in exports:
            module, symbol = export.split(":")
            factory = getattr(importlib.import_module(module), symbol)
            plugin_router = factory(context)
            if not isinstance(plugin_router, APIRouter):
                raise TypeError(f"Web export {export} must return an APIRouter.")
            self._validate_router(owner, plugin_router, port)
            routers.append(plugin_router)
        for router in routers:
            self.register(owner, router, port=port)

    def _install_imports(self):
        """Expose explicitly imported read-only routes on each consumer listener."""
        for port, imports in self._imports.items():
            installed = set()
            app = self._servers[port].config.app
            for owner, path in imports:
                if (owner, path) in installed:
                    continue
                routes = [
                    route
                    for router in self._routers.get(owner, ())
                    for route in router.routes
                    if route.path == path and getattr(route, "methods", None) == {"GET"}
                ]
                if len(routes) > 1:
                    raise ValueError(f"Ambiguous imported route {owner}:{path}.")
                if routes:
                    proxy = APIRouter()
                    proxy.routes.extend(routes)
                    app.include_router(proxy, prefix=f"/__cynthia/{owner}")
                    installed.add((owner, path))

    async def start(self):
        """Bind all requested ports atomically; do nothing without registrations."""
        if self._started:
            raise RuntimeError("The web host is already started.")
        self._started = True
        try:
            self._install_imports()
            for port in self._servers:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self._sockets[port] = sock
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                sock.listen(2048)
                sock.setblocking(False)
            for port, server in self._servers.items():
                self._tasks[port] = asyncio.create_task(
                    server.serve(sockets=[self._sockets[port]])
                )
            async with asyncio.timeout(10):
                while any(not server.started for server in self._servers.values()):
                    for port, task in self._tasks.items():
                        if task.done():
                            await task
                            raise RuntimeError(f"HTTP listener on port {port} exited.")
                    await asyncio.sleep(0.01)
        except BaseException:
            await self.close()
            raise

    async def close(self):
        """Stop all listeners and release their sockets."""
        for server in self._servers.values():
            server.should_exit = True
        try:
            async with asyncio.timeout(10):
                await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        except TimeoutError:
            for task in self._tasks.values():
                task.cancel()
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        finally:
            for sock in self._sockets.values():
                sock.close()
            self._sockets.clear()
            self._tasks.clear()
            self._closed.set()

    async def wait(self):
        """Raise if a listener exits unexpectedly, or wait until cancelled."""
        if not self._tasks:
            await self._closed.wait()
            raise RuntimeError("The HTTP host was closed.")
        done, _ = await asyncio.wait(
            self._tasks.values(), return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            await task
        raise RuntimeError("An HTTP listener exited unexpectedly.")
