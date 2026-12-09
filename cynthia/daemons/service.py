"""Daemon process lifecycle for asynchronous, operation-based subsystems."""

import asyncio
import inspect
import logging
import threading
import time
from pathlib import Path
from queue import Full

from cynthia.utils.config import Config
from cynthia.utils.ipc import Client, Server
from cynthia.utils.namespace import Namespace

from .daemon import Daemon

logger = logging.getLogger(__name__)


class ServiceContext:
    """Child-owned resources and explicit references to shared daemon state."""

    def __init__(
        self,
        settings,
        env,
        args,
        drive_path,
        endpoints,
        namespaces,
        uns,
        resources,
        name,
        config_registry=None,
    ):
        from cynthia.utils.config import Config
        from cynthia.utils.db import Database
        from cynthia.utils.drive import Drive

        self.config = Config(settings, registry=config_registry)
        self.env = Namespace(env)
        self.args = Namespace(args)
        self.drive = Drive(drive_path)
        self.database = Database(self.drive)
        self.uns = uns
        self.namespaces = namespaces
        self.resources = dict(resources)
        self.name = name
        self._endpoints = dict(endpoints)
        self._clients = threading.local()
        self.notifications = None

    @property
    def client(self):
        """Use a separate IPC client per worker thread."""
        if not hasattr(self._clients, "client"):
            self._clients.client = Client(self._endpoints)
        return self._clients.client

    @client.setter
    def client(self, value):
        self._clients.client = value

    async def request(self, peer, operation, *, timeout=10, **arguments):
        """Send one bounded request to a named peer without replaying it."""
        return await self.client.request(peer, operation, timeout=timeout, **arguments)

    async def request_versioned(
        self, peer, operation, version, /, *, timeout=10, **arguments
    ):
        """Request an exact peer operation version."""
        return await self.client.request_versioned(
            peer, operation, version, timeout=timeout, **arguments
        )

    async def notify(self, text, alert=False):
        """Queue a notification or send it to the bot through IPC."""
        if self.notifications is not None:
            try:
                self.notifications.put_nowait((text, alert))
            except Full:
                logger.warning("Notification queue for %s is full.", self.name)
            return
        try:
            await self.request(
                "Bot", "notify", timeout=2, source=self.name, text=text, alert=alert
            )
        except Exception:
            logger.warning("Could not deliver %s notification.", self.name)

    async def patch_config(self, changes):
        """Persist a configuration patch through the bot before applying it locally."""
        result = await self.request(
            "Bot", "config.patch", timeout=5, source=self.name, changes=changes
        )
        self.config.update(changes)
        return result

    async def update_status(self, values):
        """Submit resolved JSON-compatible status fields to the bot."""
        return await self.request(
            "Bot", "status.update", timeout=5, source=self.name, values=values
        )

    async def declare_status(self, fields):
        """Declare JSON-compatible status field descriptions to the bot."""
        return await self.request(
            "Bot", "status.declare", timeout=5, source=self.name, fields=fields
        )

    async def set_status_activities(self, entries):
        """Resolve local Discord activities and submit them to the bot."""
        import discord

        if not isinstance(entries, (list, tuple)):
            raise ValueError("Status activities must be a list.")
        resolved = []
        for entry in entries:
            if callable(entry):
                entry = entry()
            if inspect.isawaitable(entry):
                async with asyncio.timeout(2):
                    entry = await entry
            if isinstance(entry, discord.BaseActivity):
                entry = entry.to_dict()
            elif not isinstance(entry, str):
                raise ValueError("Invalid Discord activity.")
            resolved.append(entry)
        return await self.request(
            "Bot", "status.activities", timeout=5, source=self.name, entries=resolved
        )

    async def persist_status(self):
        """Explicitly save this plugin's status fields."""
        return await self.request("Bot", "status.persist", timeout=5, source=self.name)

    async def restore_status(self):
        """Explicitly restore this plugin's saved status fields."""
        return await self.request("Bot", "status.restore", timeout=5, source=self.name)

    def bot_state(self):
        """Return the latest shared bot-state snapshot."""
        return getattr(self.uns, "bot_state", {})


class ServiceDaemon(Daemon):
    """An async daemon with bounded IPC and child-owned subsystem resources."""

    CONFIG_SECTION = None
    REQUIRES = ()
    IPC_SERVICE = True
    OPERATION_VERSIONS = {}

    def __init__(self, dman):
        super().__init__(dman)
        self.ns.heartbeat = time.time()
        self._settings = dman.context.config.dict()
        self._config_registry = (
            dman.context.config.registry
            if issubclass(type(dman.context.config), Config)
            else {}
        )
        self._environment = dman.context.env.dict()
        self._arguments = dman.context.args.dict()
        self._drive_path = dman.context.drive_path
        self._endpoints = dict(dman.endpoints)
        self._namespaces = dman.namespaces
        self._context_resources = dict(dman.resources)
        self.loop = self._loop
        self.start()

    def _loop(self, ns, uns):
        self.ns, self.uns = ns, uns
        self.context = ServiceContext(
            self._settings,
            self._environment,
            self._arguments,
            self._drive_path,
            self._endpoints,
            self._namespaces,
            uns,
            self._context_resources,
            type(self).__name__,
            config_registry=self._config_registry,
        )
        self.context.namespace = ns
        asyncio.run(self._main())

    async def _main(self):
        from cynthia.utils.ipc import DaemonUnavailable

        for dependency in self.REQUIRES:
            async with asyncio.timeout(30):
                while True:
                    try:
                        await self.context.request(dependency, "ready", timeout=2)
                        break
                    except (DaemonUnavailable, TimeoutError):
                        await asyncio.sleep(0.25)
        await self.initialize()
        operations = dict(self.operations)
        operations.update(
            {
                "ready": self.ready,
                "configure": self.configure,
                "shutdown": self.request_shutdown,
            }
        )
        if "health" not in operations:
            operations["health"] = self.health
        if self.OPERATION_VERSIONS:
            if "capabilities" in operations:
                raise ValueError("The capabilities operation is reserved.")
            operations["capabilities"] = self.capabilities
        path = Path(self._endpoints[type(self).__name__])
        path.unlink(missing_ok=True)
        server = Server(
            str(path), operations, operation_versions=self.OPERATION_VERSIONS
        )
        await server.start()
        worker = asyncio.create_task(self.run())
        try:
            while self.ns.run:
                self.ns.heartbeat = time.time()
                if worker.done():
                    await worker
                    raise RuntimeError("Subsystem loop exited unexpectedly.")
                await asyncio.sleep(0.25)
        finally:
            worker.cancel()
            await server.close()
            await asyncio.gather(worker, return_exceptions=True)
            await self.shutdown()
            path.unlink(missing_ok=True)
            self.ns.done = True

    @property
    def operations(self):
        """Return the explicit IPC operation registry supplied by a subclass."""
        return {}

    async def initialize(self):
        """Initialize child-owned resources before announcing readiness."""
        pass

    async def run(self):
        """Run subsystem work until shutdown is requested."""
        while self.ns.run:
            await asyncio.sleep(1)

    async def shutdown(self):
        """Release child-owned resources after IPC request handling stops."""
        pass

    async def ready(self):
        """Report service initialization readiness, not external connectivity."""
        return {"ready": True, "daemon": type(self).__name__}

    async def capabilities(self):
        """Report explicitly versioned operations."""
        return {"operations": dict(self.OPERATION_VERSIONS)}

    async def health(self):
        """Report service readiness without guessing external connectivity."""
        return {
            "liveness": "alive",
            "readiness": "ready",
            "connectivity": "unknown",
            "condition": "unknown",
        }

    async def configure(self, settings, revision=0):
        """Apply a complete configuration snapshot unless its revision is stale."""
        if not hasattr(self, "_service_config_lock"):
            self._service_config_lock = asyncio.Lock()
        async with self._service_config_lock:
            if revision < getattr(self.ns, "config_revision", 0):
                return {"revision": self.ns.config_revision}
            self.context.config.replace(settings)
            await self.configured()
            self.ns.config_revision = revision
            return {"revision": revision}

    async def configured(self):
        """Apply subclass-specific updates after a configuration replacement."""
        pass
