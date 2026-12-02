"""Daemon-owned lifecycle for the opt-in shared plugin web host."""

import asyncio
import logging

from cynthia.daemons.service import ServiceDaemon
from cynthia.web import WebHost

logger = logging.getLogger(__name__)


class WebHostDaemon(ServiceDaemon):
    """Run registered plugin routers together in a supervised process."""

    AUTO_RESTART = True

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

            registry = getattr(self.context.config, "registry", None)
            old_config, new_config = Config(old, registry=registry), Config(
                new, registry=registry
            )
            if any(
                old_config.get(key) != new_config.get(key)
                for key in self.host.config_paths
            ):
                await self.restart()
        self._applied_config = new
