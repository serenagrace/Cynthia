"""Daemon-owned lifecycle for the opt-in shared plugin web host."""

import asyncio
import gzip
import logging
import zlib

from cynthia.daemons.service import ServiceDaemon
from cynthia.web import WebHost

logger = logging.getLogger(__name__)


class GzipAccessHandler(logging.StreamHandler):
    """Keep the compressed access log readable while the listener is running."""

    def __init__(self, path):
        super().__init__(gzip.open(path, "at", encoding="utf-8"))
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

    def flush(self):
        super().flush()
        self.stream.buffer.flush(zlib_mode=zlib.Z_SYNC_FLUSH)

    def close(self):
        super().close()
        self.stream.close()


class WebHostDaemon(ServiceDaemon):
    """Run registered plugin routers together in a supervised process."""

    def __init__(self, dman):
        self._all_plugins = set(dman.context.plugins.active)
        self._web_plugins = tuple(
            (name, plugin.web, plugin.requires)
            for name, plugin in dman.context.plugins.active.items()
            if plugin.web
        )
        super().__init__(dman)

    async def initialize(self):
        self._active = {name for name, _, _ in self._web_plugins}
        self.context.active_plugins = set(self._all_plugins)
        self._restart_lock = asyncio.Lock()
        self._restart_done = asyncio.Event()
        self._restart_done.set()
        self._restarting = False
        self._restart_error = None
        self._access_handler = None
        self._access_state = None
        await self._start_host()
        self._applied_config = self.context.config.dict()

    async def _start_host(self):
        config = self.context.config
        self.host = WebHost(config.get("web.port", 8000))
        errors = {}
        registered = []
        for name, exports, requires in self._web_plugins:
            if name not in self._active:
                continue
            failed = [dependency for dependency in requires if dependency in errors]
            if failed:
                errors[name] = f"Required web plugin failed: {', '.join(failed)}."
                continue
            try:
                self.host.register_exports(
                    name,
                    exports,
                    self.context,
                    port=config.get(f"web.plugins.{name}.port", None),
                )
                registered.append(name)
            except Exception as error:
                logger.exception("Could not register web routes for plugin %s.", name)
                errors[name] = str(error)
        self.ns.web_errors = errors
        self._registered = registered
        await self.host.start()
        try:
            self._configure_access_log()
        except BaseException:
            await self.host.close()
            self._registered = []
            self._configure_access_log()
            raise

    def _configure_access_log(self):
        access = logging.getLogger("uvicorn.access")
        if self._access_handler is not None:
            access.removeHandler(self._access_handler)
            self._access_handler.close()
            self._access_handler = None
        if self._access_state is not None:
            access.setLevel(self._access_state[0])
            access.propagate = self._access_state[1]
            self._access_state = None
        if "cystream" not in self._registered:
            return
        self._access_state = (access.level, access.propagate)
        access.setLevel(logging.INFO)
        access.propagate = False
        drive = getattr(self.context, "drive", None)
        path = drive.path("uvicorn_access.log.gz") if drive is not None else None
        if path is not None:
            self._access_handler = GzipAccessHandler(path)
            access.addHandler(self._access_handler)

    async def run(self):
        while True:
            host = self.host
            try:
                await host.wait()
            except Exception:
                if host is self.host and not self._restarting:
                    raise
                await self._restart_done.wait()
                if self._restart_error is not None:
                    raise RuntimeError("Shared web host restart failed.") from (
                        self._restart_error
                    )

    async def shutdown(self):
        await self.host.close()
        self._registered = []
        self._configure_access_log()

    @property
    def operations(self):
        return {
            "status": self.status,
            "restart": self.restart,
            "set_plugins": self.set_plugins,
        }

    async def status(self):
        return {
            "ports": sorted(self.host._servers),
            "errors": dict(self.ns.web_errors),
            "plugins": list(self._registered),
            "serving": bool(self.host._servers)
            and all(server.started for server in self.host._servers.values()),
        }

    async def restart(self):
        async with self._restart_lock:
            self._restarting = True
            self._restart_done.clear()
            self._restart_error = None
            try:
                await self.host.close()
                await self._start_host()
            except Exception as error:
                self._restart_error = error
                raise
            finally:
                self._restarting = False
                self._restart_done.set()
        return await self.status()

    async def set_plugins(self, names):
        if not isinstance(names, list) or not all(
            isinstance(name, str) for name in names
        ):
            raise ValueError("Active plugin names must be a list of strings.")
        requested = set(names)
        if requested - self._all_plugins:
            raise ValueError("Unknown plugin.")
        self.context.active_plugins = requested
        self._active = requested & {name for name, _, _ in self._web_plugins}
        return await self.restart()

    async def configured(self):
        old = self._applied_config
        new = self.context.config.dict()
        if any(old.get(section) != new.get(section) for section in ("web",)):
            await self.restart()
        else:
            from cynthia.utils.config import Config

            old_config, new_config = Config(old), Config(new)
            if any(
                old_config.get(key) != new_config.get(key)
                for key in (
                    "stream_delay_ms",
                    "obs_feed_delay_ms",
                    "obs_overlay_lag_ms",
                )
            ):
                await self.restart()
        self._applied_config = new
