"""Discover, start, stop, and reload daemon processes."""

import asyncio
import importlib
import json
import logging
import pkgutil
import sys
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import ExitStack
from multiprocessing import Manager
from pathlib import Path

from discord import app_commands

from cynthia.utils.drive import Drive
from cynthia.utils.ipc import Client, DaemonOperationError, DaemonUnavailable, Server
from cynthia.utils.namespace import Namespace

from .daemon import Daemon
from .process_control import ProcessControl
from .process_state import ProcessState
from .service import ServiceDaemon

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


def _core_modules(directory):
    """Discover daemon modules, excluding the manager and base classes."""
    excluded = {"dman", "daemon", "service", "process_state", "process_control"}
    prefix = "cynthia.daemons."
    modules = []
    for info in pkgutil.iter_modules([str(directory)], prefix=prefix):
        name = info.name.removeprefix(prefix)
        if name in excluded:
            continue
        modules.append(name)
        if info.ispkg:
            modules.extend(
                nested.name.removeprefix(prefix)
                for nested in pkgutil.walk_packages(
                    [str(directory / name)], prefix=info.name + "."
                )
            )
    return sorted(modules)


class DMan:
    """Manage daemon discovery, shared resources, and process lifecycle."""

    STALL_TIMEOUT = 30
    SERVICE_READY_TIMEOUT = 30
    CONFIG_RETRY_TIMEOUT = 30
    CONFIG_RETRY_INTERVAL = 0.25
    RESTART_BACKOFF = 10
    RECOVERY_LIMIT = 3
    RECOVERY_WINDOW = 300

    def __init__(self, context):
        """Create shared state, discover daemons, and start loaded daemons."""
        self.context = context
        self.drive = Drive(self.context.drive_path)
        self.process_state = ProcessState(Path.cwd() / ".cynthia-process-state.json")
        self.__modules = list()
        self.__loaded_modules = list()
        self.__loaded_daemons = Namespace()
        self.__running_daemons = Namespace()
        self.__previously_loaded_modules = list()
        self.pending_state = {}
        self._last_restart = {}
        self._needs_restart = set()
        self._recovery_attempts = {}
        self._healthy_since = {}
        self._rowan_incidents = {}
        self._rowan_snapshot = ()
        self._rowan_health = {}
        self._contained = set()
        self._intentional_stops = set()
        self._shutting_down = False
        self._policies = {}
        # Bot sets this to an `async (text, alert)` that DMs the owner
        self.notify = None
        self.manager = Manager()
        self.uns = self.manager.Namespace()
        self.namespaces = self.manager.dict()
        self._runtime = tempfile.TemporaryDirectory(prefix="cynthia-ipc-")
        self.endpoints = {"Bot": str(Path(self._runtime.name) / "bot.sock")}
        self._events = None
        self._notice_ids = OrderedDict()
        self._event_server = None
        self._client = None
        self._config_revision = 0
        self._applied_settings = {}
        self._pending_configuration = {}
        self.resources = {}
        self.status_authority = None
        self._resource_owners = {}
        try:
            self.load_daemons()
            self._create_resources()
            for name, policy in self.manager_policies.items():
                if name not in self.loaded_daemons:
                    continue
                initialize = getattr(policy, "initialize", None)
                if initialize is not None:
                    try:
                        initialize()
                    except Exception:
                        logger.exception(
                            "Daemon %s manager policy failed to initialize.", name
                        )
                        plugins = getattr(context, "plugins", None)
                        owner = next(
                            (
                                plugin
                                for plugin, names in self.plugin_daemons.items()
                                if name in names
                            ),
                            None,
                        )
                        if plugins is None or owner is None:
                            raise
                        plugins.block(owner, "Manager policy failed to initialize.")
                        self.load_daemons()
                        self._prune_resources()
        except BaseException:
            self._close_resources()
            self.manager.shutdown()
            self._runtime.cleanup()
            raise
        for name, cls in self.loaded_daemons.items():
            if getattr(cls, "IPC_SERVICE", False):
                self.endpoints[name] = str(Path(self._runtime.name) / f"{name}.sock")
        self._client = Client(self.endpoints)
        self.process_control = ProcessControl(self)
        self.run_daemons()

    @property
    def manager_policies(self):
        """Instantiate only policies explicitly supplied by loaded daemon classes."""
        if not hasattr(self, "_policies"):
            self._policies = {}
        loaded = getattr(self, "_DMan__loaded_daemons", {})
        for name, cls in loaded.items():
            factory = getattr(cls, "MANAGER_POLICY", None)
            if factory is not None and name not in self._policies:
                self._policies[name] = factory(self, name)
        return {
            name: policy for name, policy in self._policies.items() if name in loaded
        }

    def load_daemons(self):
        """Import daemon modules and register their daemon subclasses."""
        importlib.invalidate_caches()
        self.clear_daemons()
        self._policies = {}

        self.__directory = Path(__file__).parent
        self.__modules = _core_modules(self.__directory)
        logger.debug(
            f"Loading {len(self.modules)} daemon modules from {self.daemon_directory}:"
        )
        errors = []
        for module in self.modules:
            daemons_module = None
            try:
                if module in self.__previously_loaded_modules:
                    daemons_module = importlib.reload(
                        sys.modules[f"cynthia.daemons.{module}"]
                    )
                else:
                    daemons_module = importlib.import_module(
                        "." + module, "cynthia.daemons"
                    )
                self.__loaded_modules.append(module)
            except (ImportError, FileNotFoundError, ValueError, KeyError) as e:
                error = (
                    f" ERR.\n\tFailed to load daemon from module: {module}\n"
                    + f"\tError: {e}"
                )
                logger.error(f"Failed to load daemon module `{module}`: {e}")
                errors.append(error)
            if daemons_module is not None:
                public_objects = filter(
                    lambda key: not key.startswith("__"), dir(daemons_module)
                )
                daemons = filter(
                    lambda obj: isinstance(obj, type) and issubclass(obj, Daemon),
                    [getattr(daemons_module, key) for key in public_objects],
                )
                for daemon in daemons:
                    if daemon.__name__ in {"Daemon", "ServiceDaemon"}:
                        continue
                    # Packages may export definitions; helper imports must not
                    # register another module's classes a second time.
                    if not (
                        daemon.__module__ == daemons_module.__name__
                        or daemon.__module__.startswith(daemons_module.__name__ + ".")
                    ):
                        continue
                    if daemon.__name__ in self.__loaded_daemons:
                        existing = self.__loaded_daemons[daemon.__name__]
                        if existing.__module__ != daemon.__module__:
                            raise ValueError(
                                f"Duplicate daemon name: {daemon.__name__}"
                            )
                    self.__loaded_daemons[daemon.__name__] = daemon
                logger.debug(f"  `{module}`")
            else:
                logger.error(f"No daemon found in module: `{module}`")
        plugins = getattr(getattr(self, "context", None), "plugins", None)
        self.plugin_daemons = {}
        if plugins is not None:
            for name, plugin in list(plugins.active.items()):
                if name not in plugins.active:
                    continue
                added = []
                replaced = {}
                try:
                    for export in plugin.daemons:
                        module, symbol = export.split(":")
                        daemon = getattr(importlib.import_module(module), symbol)
                        if (
                            not isinstance(daemon, type)
                            or not issubclass(daemon, Daemon)
                            or daemon in {Daemon, ServiceDaemon}
                        ):
                            raise ValueError(f"Not a concrete daemon: {export}")
                        if daemon.__name__ in self.__loaded_daemons:
                            existing = self.__loaded_daemons[daemon.__name__]
                            if (
                                daemon.__name__ not in plugin.replaces
                                or not existing.__module__.startswith(
                                    "cynthia.daemons."
                                )
                            ):
                                raise ValueError(
                                    f"Duplicate daemon name: {daemon.__name__}"
                                )
                            replaced[daemon.__name__] = existing
                        self.__loaded_daemons[daemon.__name__] = daemon
                        added.append(daemon.__name__)
                        factory = getattr(daemon, "MANAGER_POLICY", None)
                        if factory is not None:
                            self._policies[daemon.__name__] = factory(
                                self, daemon.__name__
                            )
                    self._dependency_order()
                    self.plugin_daemons[name] = added
                except Exception:
                    for daemon_name in added:
                        self.__loaded_daemons.pop(daemon_name, None)
                        self._policies.pop(daemon_name, None)
                    for daemon_name, daemon in replaced.items():
                        self.__loaded_daemons[daemon_name] = daemon
                    logger.exception("Could not load exports for plugin %s.", name)
                    plugins.block(
                        name, "Plugin exports failed validation; check the logs."
                    )
                    errors.append(f"Plugin {name}: export loading failed.")
        self._dependency_order()
        return len(self.loaded_daemons), errors

    def _create_resources(self):
        """Enter each active provider's resource bundle in the parent."""
        plugins = getattr(self.context, "plugins", None)
        if plugins is None:
            return
        failed = False
        for name, plugin in list(plugins.active.items()):
            if name not in plugins.active or not plugin.resource_provider:
                continue
            stack = ExitStack()
            owned_keys = ()
            try:
                module, symbol = plugin.resource_provider.split(":")
                factory = getattr(importlib.import_module(module), symbol)
                supplied = stack.enter_context(factory())
                if not isinstance(supplied, Mapping) or any(
                    not isinstance(key, str) or not key for key in supplied
                ):
                    raise ValueError(
                        "Resource bundle must map nonempty names to objects."
                    )
                supplied = dict(supplied)
                duplicate = self.resources.keys() & supplied.keys()
                if duplicate:
                    raise ValueError(f"Duplicate resource names: {sorted(duplicate)}")
                owned_keys = set(supplied)
                self.resources.update(supplied)
                self._resource_owners[name] = (owned_keys, stack)
            except BaseException as error:
                logger.exception("Could not create resources for plugin %s.", name)
                self._resource_owners.pop(name, None)
                for key in owned_keys:
                    self.resources.pop(key, None)
                try:
                    stack.close()
                except Exception:
                    logger.exception(
                        "Could not clean up resources for plugin %s.", name
                    )
                if not isinstance(error, Exception):
                    raise
                plugins.block(name, "Resource provider failed; check the logs.")
                failed = True
                self._prune_resources()
        if failed:
            self.load_daemons()
            self._prune_resources()

    def _release_resources(self, name):
        keys, stack = self._resource_owners.pop(name)
        for key in keys:
            self.resources.pop(key, None)
        try:
            stack.close()
        except Exception:
            logger.exception("Could not clean up resources for plugin %s.", name)

    def _prune_resources(self):
        plugins = getattr(self.context, "plugins", None)
        for name in reversed(list(self._resource_owners)):
            if plugins is None or name not in plugins.active:
                self._release_resources(name)

    def _close_resources(self):
        for name in reversed(list(self._resource_owners)):
            self._release_resources(name)

    def _dependency_order(self, names=None):
        ordered, visiting, visited = [], set(), set()

        def visit(name):
            if name in visiting:
                raise ValueError(f"Daemon dependency cycle at {name}.")
            if name in visited:
                return
            cls = self.loaded_daemons.get(name, None)
            if cls is None:
                raise ValueError(f"Required daemon {name} is not loaded.")
            visiting.add(name)
            for dependency in getattr(cls, "REQUIRES", ()):
                visit(dependency)
            visiting.remove(name)
            visited.add(name)
            ordered.append(name)

        for name in names if names is not None else self.loaded_daemons:
            visit(name)
        return ordered

    def run_daemons(self, *, daemons=None):
        """Start all loaded daemons or only the named daemons."""
        for name in self._dependency_order(daemons):
            daemon = self.loaded_daemons[name]
            policy = self.manager_policies.get(name)
            if (
                daemons is None
                and getattr(policy, "PROCESS_STOP_DAEMON", False)
                and getattr(policy, "PROCESS_TARGET", None)
                in self.process_state.stopped
            ):
                self._intentional_stops.add(name)
                continue
            if name not in self.__running_daemons:
                self.__running_daemons[name] = daemon(self)
                self.namespaces[name] = self.__running_daemons[name].ns
                self._applied_settings[name] = self.context.config.dict()
                self._intentional_stops.discard(name)
                self._contained.discard(name)

    async def start_services(self):
        """Open the Discord event endpoint and wait for service readiness."""
        if not hasattr(self, "_startup_configuration_failures"):
            self._startup_configuration_failures = {}
        self._events = asyncio.Queue(maxsize=100)
        path = Path(self.endpoints["Bot"])
        path.unlink(missing_ok=True)
        self._event_server = Server(
            str(path),
            {
                "notify": self._notify_event,
                "config.patch": self._config_event,
                "status.update": self._status_event,
                "status.declare": self._status_declare,
                "status.activities": self._status_activities,
                "status.persist": self._status_persist,
                "status.restore": self._status_restore,
            },
        )
        await self._event_server.start()

        async def wait_ready(name):
            try:
                async with asyncio.timeout(self.SERVICE_READY_TIMEOUT):
                    while True:
                        try:
                            ready = await self.request(name, "ready", timeout=2)
                            if ready.get("ready", False):
                                return True
                            await asyncio.sleep(0.25)
                        except (DaemonUnavailable, TimeoutError):
                            await asyncio.sleep(0.25)
            except TimeoutError:
                logger.error("Daemon %s did not become ready.", name)
                return False

        service_names = [
            name
            for name in self._dependency_order()
            if name in self.endpoints
            and name not in getattr(self, "_intentional_stops", set())
        ]
        readiness = dict(
            zip(
                service_names,
                await asyncio.gather(*(wait_ready(name) for name in service_names)),
            )
        )
        for name, ready in readiness.items():
            if not ready:
                await self._notify_event(
                    name,
                    f"{name} did not become ready; its services are unavailable.",
                    alert=True,
                )
        for name, daemon in self.loaded_daemons.items():
            operation = getattr(daemon, "STARTUP_REPORT_OPERATION", None)
            if not operation or name not in self.endpoints:
                continue
            if not readiness.get(name, False):
                continue
            try:
                report = await self.request(name, operation, timeout=5)
                for warning in report.get("warnings", []):
                    logger.warning("%s: %s", name, warning)
                    await self._notify_event(name, warning)
            except Exception:
                logger.exception("Could not obtain startup report from %s.", name)
                await self._notify_event(
                    name, f"Could not obtain the startup report from {name}."
                )
        failures = await self.configure(self.context.config.dict())
        if isinstance(failures, dict):
            self._startup_configuration_failures.update(failures)

    async def _notify_event(self, source, text, alert=False):
        if (
            source not in self.endpoints
            or source == "Bot"
            or not isinstance(text, (str, dict))
        ):
            raise ValueError("Invalid daemon notification.")
        event_id = text.get("event_id") if isinstance(text, dict) else None
        if event_id is not None:
            if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
                raise ValueError("Invalid notification ID.")
            event_id = (source, event_id)
            notices = self._notice_ids
            now = time.monotonic()
            while notices and next(iter(notices.values())) < now:
                notices.popitem(last=False)
            if event_id in notices:
                return {"accepted": True}
        self._events.put_nowait(
            {
                "kind": "owner_notice",
                "source": source,
                "text": text,
                "alert": bool(alert),
            }
        )
        if event_id is not None:
            notices[event_id] = now + 600
            if len(notices) > 1024:
                notices.popitem(last=False)
        return {"accepted": True}

    async def _config_event(self, source, changes):
        from cynthia.utils.config import Config

        cls = self.loaded_daemons.get(source, None)
        section = getattr(cls, "CONFIG_SECTION", None)
        if section is None or not isinstance(changes, dict):
            raise ValueError("Invalid daemon configuration update.")
        config = self.context.config
        registry = config.registry if issubclass(type(config), Config) else {}
        normalized = Config(changes, registry=registry).dict()
        if set(normalized) - {section}:
            raise ValueError("Daemon may only change its own configuration section.")
        self.context.config.update(changes)
        return {"applied": True}

    def _status_owner(self, source):
        if source not in self.endpoints or source == "Bot":
            raise ValueError("Invalid daemon status source.")
        if self.status_authority is None:
            raise ValueError("Status authority is unavailable.")
        return next(
            (
                plugin
                for plugin, names in self.plugin_daemons.items()
                if source in names
            ),
            source,
        )

    async def _status_event(self, source, values):
        owner = self._status_owner(source)
        if not isinstance(values, dict):
            raise ValueError("Invalid daemon status update.")
        try:
            json.dumps(values, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("Daemon status values must be JSON-compatible.") from error
        self.status_authority.update(owner, values)
        return {"applied": True}

    async def _status_declare(self, source, fields):
        owner = self._status_owner(source)
        self.status_authority.declare(owner, fields)
        return {"applied": True}

    async def _status_activities(self, source, entries):
        import discord
        from discord.activity import create_activity

        owner = self._status_owner(source)
        if not isinstance(entries, list):
            raise ValueError("Status activities must be a list.")
        activities = []
        for entry in entries:
            if isinstance(entry, str):
                activities.append(entry)
            elif isinstance(entry, dict):
                activity = create_activity(entry, None)
                if not isinstance(activity, discord.BaseActivity):
                    raise ValueError("Invalid Discord activity.")
                activities.append(activity)
            else:
                raise ValueError("Invalid Discord activity.")
        self.status_authority.set_activities(owner, activities)
        return {"applied": True}

    async def _status_persist(self, source):
        owner = self._status_owner(source)
        await self.status_authority.persist(owner)
        return {"saved": True}

    async def _status_restore(self, source):
        owner = self._status_owner(source)
        return {"restored": self.status_authority.restore(owner)}

    async def events(self):
        while True:
            yield await self._events.get()

    async def retry_event(self, event):
        """Keep failed owner notices bounded and behind newly queued notices."""
        await asyncio.sleep(1)
        try:
            self._events.put_nowait(event)
        except asyncio.QueueFull:
            logger.warning("Owner notice retry queue is full; notice discarded.")

    async def request(self, name, operation, *, timeout=10, **arguments):
        return await self._client.request(name, operation, timeout=timeout, **arguments)

    async def request_versioned(
        self, name, operation, version, /, *, timeout=10, **arguments
    ):
        return await self._client.request_versioned(
            name, operation, version, timeout=timeout, **arguments
        )

    async def configure(self, settings):
        """Apply a full configuration snapshot and report unavailable services."""
        self._config_revision += 1
        revision = self._config_revision
        failures = {}
        applied = getattr(self, "_applied_settings", {})
        for name, cls in getattr(self, "_DMan__loaded_daemons", {}).items():
            if name in self.endpoints:
                continue
            section = getattr(cls, "CONFIG_SECTION", None)
            if section is None:
                continue
            hot = getattr(cls, "HOT_CONFIG_KEYS", ())
            previous = applied.get(name, settings)
            old = {k: v for k, v in previous.get(section, {}).items() if k not in hot}
            new = {k: v for k, v in settings.get(section, {}).items() if k not in hot}
            if old != new:
                failures[name] = "restart required to apply boot-time settings."
            for path in getattr(cls, "BOOT_CONFIG_PATHS", ()):
                section, key = path.split(".", 1)
                if previous.get(section, {}).get(key) != settings.get(section, {}).get(
                    key
                ):
                    failures[name] = "restart required to apply boot-time settings."
        for policy in self.manager_policies.values():
            configure = getattr(policy, "configure", None)
            if configure is not None:
                configure(settings, failures)

        async def apply(name):
            try:
                deadline = time.monotonic() + self.CONFIG_RETRY_TIMEOUT
                while True:
                    try:
                        result = await self.request(
                            name,
                            "configure",
                            settings=settings,
                            revision=revision,
                            timeout=10,
                        )
                        break
                    except (DaemonUnavailable, DaemonOperationError) as exc:
                        if isinstance(exc, DaemonOperationError) and (
                            exc.code != "unavailable"
                        ):
                            raise
                        if revision < self._config_revision:
                            return
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        await asyncio.sleep(min(self.CONFIG_RETRY_INTERVAL, remaining))
                if getattr(self, "_applied_revisions", {}).get(name, 0) > revision:
                    return
                if not isinstance(result, dict) or result.get("revision") != revision:
                    raise ValueError("Daemon did not acknowledge the configuration.")
                if (result or {}).get("restart_required"):
                    failures[name] = "restart required to apply boot-time settings."
                else:
                    self._record_configuration(name, settings, revision, result)
                pending = self._pending_configuration.get(name)
                if pending is None or pending[1] <= revision:
                    self._pending_configuration.pop(name, None)
                    if name not in failures:
                        getattr(self, "_startup_configuration_failures", {}).pop(
                            name, None
                        )
            except Exception as exc:
                if getattr(self, "_applied_revisions", {}).get(name, 0) > revision:
                    return
                failures[name] = str(exc)
                pending = self._pending_configuration.get(name)
                if pending is None or pending[1] <= revision:
                    self._pending_configuration[name] = (settings, revision)

        await asyncio.gather(
            *(
                apply(name)
                for name in self.endpoints
                if name != "Bot"
                and name not in getattr(self, "_intentional_stops", set())
            )
        )
        return failures

    def _record_configuration(self, name, settings, revision, result):
        acknowledged = (result or {}).get("revision", revision)
        if acknowledged != revision:
            return
        if not hasattr(self, "_applied_revisions"):
            self._applied_revisions = {}
        if revision >= self._applied_revisions.get(name, 0):
            self._applied_settings[name] = settings
            self._applied_revisions[name] = revision

    async def retry_configuration(self):
        """Resync startup or failed snapshots after a peer becomes available."""
        for name, (settings, revision) in list(self._pending_configuration.items()):
            if name in getattr(self, "_intentional_stops", set()):
                continue
            try:
                result = await self.request(
                    name, "configure", settings=settings, revision=revision, timeout=10
                )
            except Exception:
                continue
            if self._pending_configuration.get(name, (None, None))[1] == revision:
                if not isinstance(result, dict) or result.get("revision") != revision:
                    continue
                self._pending_configuration.pop(name, None)
                if (result or {}).get("restart_required"):
                    failures = getattr(self, "_startup_configuration_failures", None)
                    if failures is None:
                        failures = self._startup_configuration_failures = {}
                    failures[name] = "restart required to apply boot-time settings."
                else:
                    self._record_configuration(name, settings, revision, result)
                    getattr(self, "_startup_configuration_failures", {}).pop(name, None)
                    logger.info("Configuration applied to %s after retry.", name)

    def clear_daemons(self):
        """Reset discovered daemon classes while retaining modules for reload."""
        self.__previously_loaded_modules = getattr(self, "__loaded_modules", list())
        self.__loaded_modules = list()
        self.__loaded_daemons = Namespace()

    async def stop_daemons(self, *, daemons=None):
        """Signal selected daemons to stop and clean up their processes."""
        stopping_all = daemons is None
        if stopping_all:
            self._shutting_down = True
            self._rowan_health = {}
            daemons = list(self.__running_daemons.keys())
            # Stop service dependents before their dependencies.
            if hasattr(self, "_DMan__loaded_daemons"):
                order = self._dependency_order()
                daemons.sort(
                    key=lambda name: order.index(name) if name in order else -1,
                    reverse=True,
                )
        daemons = [
            d for d in daemons if self.__running_daemons.get(d, None) is not None
        ]
        if not hasattr(self, "_intentional_stops"):
            self._intentional_stops = set()
        self._intentional_stops.update(daemons)
        if hasattr(self, "_needs_restart"):
            self._needs_restart.difference_update(daemons)
        self._rowan_health = {}
        if len(daemons) > 1:
            services = list(daemons)
            remaining = set(services)
            loaded = getattr(self, "_DMan__loaded_daemons", {})
            while remaining:
                # Stop independent services together, while retaining required
                # dependent-before-dependency ordering and controller cleanup.
                batch = [
                    name
                    for name in services
                    if name in remaining
                    and not any(
                        name in getattr(loaded.get(other), "REQUIRES", ())
                        for other in remaining
                        if other != name
                    )
                    and not any(
                        name in getattr(loaded.get(other), "STOP_BEFORE", ())
                        for other in remaining
                        if other != name
                    )
                ]
                if not batch:
                    logger.error("Cannot determine safe daemon shutdown order.")
                    break
                results = await asyncio.gather(
                    *(self.stop_daemons(daemons=[name]) for name in batch),
                    return_exceptions=True,
                )
                for name, result in zip(batch, results):
                    if isinstance(result, BaseException):
                        logger.error("Failed to stop daemon %s: %s", name, result)
                    remaining.remove(name)
                    daemons.remove(name)
        for _daemon in daemons:
            policy = self.manager_policies.get(_daemon)
            before_stop = getattr(policy, "before_stop", None)
            if before_stop is not None:
                try:
                    async with asyncio.timeout(15):
                        await before_stop()
                except Exception:
                    logger.exception("Daemon %s pre-stop policy failed.", _daemon)
            if getattr(type(self.__running_daemons[_daemon]), "IPC_SERVICE", False):
                try:
                    await self.request(_daemon, "shutdown", timeout=2)
                except Exception:
                    self.__running_daemons[_daemon].ns.run = False
            else:
                self.__running_daemons[_daemon].ns.run = False
        try:
            grace = (
                10
                if any(
                    getattr(type(self.__running_daemons[name]), "IPC_SERVICE", False)
                    and not getattr(
                        type(self.__running_daemons[name]), "WORKER_IPC", False
                    )
                    for name in daemons
                )
                else 30
            )
            grace = max(
                [grace]
                + [
                    getattr(
                        type(self.__running_daemons[name]), "WORKER_STOP_SECONDS", 0
                    )
                    + 5
                    for name in daemons
                ]
            )
            async with asyncio.timeout(grace):
                while any(
                    self.__running_daemons[_daemon].process.is_alive()
                    and not getattr(self.__running_daemons[_daemon].ns, "done", False)
                    for _daemon in daemons
                ):
                    logger.debug(
                        f"Still waiting for daemon(s) {list(filter(lambda k: self.__running_daemons[k].process.is_alive() and not getattr(self.__running_daemons[k].ns,'done', False), daemons))} to close..."
                    )
                    await asyncio.sleep(5)
        except TimeoutError:
            logger.error("Some daemon(s) failed to stop.")

        for _daemon in daemons:
            daemon_obj = self.__running_daemons.get(_daemon, None)
            if daemon_obj is None:
                continue
            if daemon_obj.process.is_alive():
                if getattr(daemon_obj.ns, "done", False):
                    logger.debug(f"Terminating non-daemon process `{_daemon}`.")
                    daemon_obj.process.terminate()
                    await asyncio.to_thread(daemon_obj.process.join, 5)
                    if daemon_obj.process.is_alive():
                        daemon_obj.process.kill()
                        await asyncio.to_thread(daemon_obj.process.join, 5)
                    self._forget(_daemon)
                    continue
                logger.error(f"Daemon `{_daemon}` failed to stop.")
                if daemon_obj.process.daemon or getattr(
                    type(daemon_obj), "IPC_SERVICE", False
                ):
                    daemon_obj.process.terminate()
                    await asyncio.to_thread(daemon_obj.process.join, 5)
                    if daemon_obj.process.is_alive():
                        daemon_obj.process.kill()
                        await asyncio.to_thread(daemon_obj.process.join, 5)
                    if not daemon_obj.process.is_alive():
                        self._forget(_daemon)
                continue
            self._forget(_daemon)
        if stopping_all and not self.__running_daemons:
            if getattr(self, "_event_server", None) is not None:
                await self._event_server.close()
                self._event_server = None
            self._close_resources()
            # Without this the shared-state manager process outlives the bot
            self.manager.shutdown()
            if hasattr(self, "_runtime"):
                self._runtime.cleanup()

    def _forget(self, name):
        """Drop a stopped daemon and shut down its namespace manager."""
        daemon_obj = self.__running_daemons.pop(name, None)
        if hasattr(self, "namespaces"):
            self.namespaces.pop(name, None)
        close = getattr(daemon_obj, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                logger.exception(f"Failed to close manager for daemon `{name}`.")

    def reap_exited_daemons(self):
        """Join exited daemon processes and return names that exited unexpectedly."""
        unexpected = []
        for name, daemon_obj in list(self.__running_daemons.items()):
            if daemon_obj.process.is_alive():
                continue
            daemon_obj.process.join()
            if daemon_obj.ns.run or getattr(daemon_obj.ns, "restart_required", False):
                daemon_obj.ns.run = False
                unexpected.append(name)
                logger.error(
                    f"Daemon `{name}` exited unexpectedly with code "
                    f"{daemon_obj.process.exitcode}."
                )
        return unexpected

    def stalled_daemons(self, now=None):
        """Return workers that fail their declared heartbeat or health policy."""
        now = time.time() if now is None else now
        stalled = []
        for policy in self.manager_policies.values():
            check = getattr(policy, "stalled", None)
            if check is not None:
                stalled.extend(check(now))
        for name, daemon in self.__running_daemons.items():
            if (
                getattr(type(daemon), "MONITOR_HEARTBEAT", False)
                and daemon.process.is_alive()
                and daemon.ns.run
                and not (
                    getattr(type(daemon), "SUSPENDABLE_WORKER", False)
                    and getattr(daemon.ns, "workload_suspended", False)
                )
                and not (
                    getattr(daemon.ns, "worker_starting", False)
                    and now - getattr(daemon.ns, "worker_started_at", 0)
                    < getattr(type(daemon), "WORKER_STARTUP_SECONDS", 0)
                )
            ):
                beat = getattr(
                    daemon.ns, "heartbeat", getattr(daemon, "started_at", now)
                )
                beat = max(beat, getattr(daemon, "started_at", beat))
                if now - beat > self.STALL_TIMEOUT:
                    stalled.append(name)
        for name, daemon in self.__running_daemons.items():
            if (
                not getattr(type(daemon), "WORKER_IPC", False)
                or not daemon.process.is_alive()
            ):
                continue
            if getattr(daemon.ns, "restart_required", False):
                stalled.append(name)
                continue
            beat = getattr(
                daemon.ns, "ipc_heartbeat", getattr(daemon, "started_at", now)
            )
            if (
                daemon.ns.run
                and now - beat > self.STALL_TIMEOUT
                and name not in stalled
            ):
                stalled.append(name)
        return stalled

    async def restart_daemon(self, name):
        """Kill one daemon process and start a fresh one with its saved state."""
        daemon_obj = self.__running_daemons.get(name, None)
        if daemon_obj is None:
            return False
        try:
            state = daemon_obj.snapshot_state()
        except Exception:
            logger.exception(
                "Cannot snapshot daemon %s; restarting without state.", name
            )
            state = {}
        daemon_obj.ns.run = False
        process = daemon_obj.process
        if process.is_alive():
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            await asyncio.to_thread(process.join, 5)
        if process.is_alive():
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.to_thread(process.join, 5)
        if process.is_alive():
            logger.error(f"Daemon `{name}` will not die; cannot restart it.")
            return False
        self._forget(name)
        if getattr(self, "_shutting_down", False) or name in getattr(
            self, "_intentional_stops", ()
        ):
            return False
        self.pending_state[name] = state
        self.run_daemons(daemons=[name])
        return True

    @property
    def rowan_failures(self):
        """Return a proxy-free snapshot; reading it never waits on daemon IPC."""
        return [dict(item) for item in getattr(self, "_rowan_snapshot", ())]

    @property
    def rowan_health(self):
        """Return the last proxy-free health snapshot contributed by plugins."""
        return dict(getattr(self, "_rowan_health", {}))

    def _update_health(self, failures):
        snapshot = {}
        for name, policy in self.manager_policies.items():
            health = getattr(policy, "health", None)
            if health is None:
                continue
            try:
                values = health(failures)
                if set(values) & set(snapshot):
                    raise ValueError("Duplicate plugin health keys.")
                snapshot.update(values)
            except Exception:
                logger.exception("Could not update daemon %s health.", name)
        self._rowan_health = snapshot

    def reset_daemon_failure(self, name):
        """Explicitly clear an incident and its retry history, without starting it."""
        self._recovery_attempts.pop(name, None)
        self._healthy_since.pop(name, None)
        self._rowan_incidents.pop(name, None)
        self._contained.discard(name)
        self._needs_restart.discard(name)
        self._publish_rowan_failures()

    def _publish_rowan_failures(self):
        self._rowan_snapshot = tuple(
            dict(item) for item in self._rowan_incidents.values()
        )

    async def _contain_daemon(self, name):
        """Stop the owned process; do not infer that external hardware stopped."""
        daemon = self.__running_daemons.get(name)
        if daemon is not None:
            try:
                daemon.ns.run = False
            except Exception:
                logger.exception("Could not signal daemon %s to stop.", name)
        policy = self.manager_policies.get(name)
        contain = getattr(policy, "contain", None)
        if contain is not None:
            try:
                async with asyncio.timeout(getattr(policy, "CONTAIN_SECONDS", 15)):
                    await contain()
            except Exception:
                logger.exception("Daemon %s containment policy failed.", name)
        if daemon is None:
            return
        process = daemon.process
        if process.is_alive():
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            await asyncio.to_thread(process.join, 5)
        if process.is_alive():
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.to_thread(process.join, 5)
        if process.is_alive():
            logger.error("Daemon %s could not be contained.", name)
        else:
            process.join()
            self._forget(name)

    async def _exhaust_daemon(self, name, reason):
        self._contained.add(name)
        self._needs_restart.discard(name)
        logger.error("Daemon %s exhausted local recovery; containing it.", name)
        try:
            await self._contain_daemon(name)
        except Exception:
            logger.exception("Failed to contain daemon %s.", name)
        if self._shutting_down or name in self._intentional_stops:
            return
        if name not in self._rowan_incidents:
            self._rowan_incidents[name] = {
                "incident_id": uuid.uuid4().hex,
                "daemon": name,
                "reason": reason,
                "exhausted": True,
            }
            self._recovery_attempts.setdefault(name, [])
            self._publish_rowan_failures()

    def _unavailable_dependencies(self, name):
        loaded = getattr(self, "_DMan__loaded_daemons", {})
        if name not in loaded:
            return []
        missing, visiting, visited = set(), set(), set()

        def visit(current):
            if current in visiting:
                raise ValueError(f"Daemon dependency cycle at {current}.")
            if current in visited:
                return
            visiting.add(current)
            for dep in getattr(loaded[current], "REQUIRES", ()):
                daemon = self.__running_daemons.get(dep)
                if (
                    dep not in loaded
                    or daemon is None
                    or not daemon.process.is_alive()
                    or not daemon.ns.run
                ):
                    missing.add(dep)
                if dep in loaded:
                    visit(dep)
            visiting.remove(current)
            visited.add(current)

        visit(name)
        return sorted(missing)

    async def _attempt_recovery(
        self, name, *, persistent=False, operation=None, reason="daemon failure"
    ):
        """Bound recovery attempts, with optional plugin-supplied repair operations."""
        if (
            self._shutting_down
            or name in self._contained
            or name in self._intentional_stops
        ):
            return False
        if name in self._rowan_incidents:
            await self._exhaust_daemon(name, "daemon failure")
            return False
        missing = self._unavailable_dependencies(name)
        if missing:
            logger.error("Daemon %s has unavailable dependencies: %s", name, missing)
            self._contained.add(name)
            self._needs_restart.discard(name)
            await self._contain_daemon(name)
            return False
        now = time.monotonic()
        attempts = self._recovery_attempts.setdefault(name, [])
        if not persistent:
            attempts[:] = [t for t in attempts if now - t < self.RECOVERY_WINDOW]
        if len(attempts) >= self.RECOVERY_LIMIT:
            await self._exhaust_daemon(name, reason)
            return False
        if now - self._last_restart.get(name, -1e9) < self.RESTART_BACKOFF:
            return False
        self._healthy_since.pop(name, None)
        self._last_restart[name] = now
        attempts.append(now)
        try:
            daemon = self.__running_daemons.get(name)
            if (
                operation is not None
                and daemon is not None
                and getattr(type(daemon), "IPC_SERVICE", False)
            ):
                try:
                    await self.request(name, operation, timeout=10)
                    return True
                except Exception:
                    logger.warning("Daemon repair IPC failed; restarting daemon.")
            if daemon is None:
                self.run_daemons(daemons=[name])
                return True
            return await self.restart_daemon(name)
        except (ImportError, FileNotFoundError):
            logger.exception(
                "Daemon %s is missing a dependency; leaving it stopped.", name
            )
            self._contained.add(name)
            self._needs_restart.discard(name)
            await self._contain_daemon(name)
            return False
        except Exception:
            logger.exception("Recovery attempt for daemon %s failed.", name)
            return False

    async def _monitor_daemons_once(self):
        failures = set(self.reap_exited_daemons()) | set(self.stalled_daemons())
        self._update_health(failures)
        ignored = self._contained | self._intentional_stops
        self._needs_restart.update(failures - ignored)
        now = time.monotonic()
        for name in list(self._recovery_attempts):
            daemon = self.__running_daemons.get(name)
            healthy = (
                name not in failures
                and name not in self._needs_restart
                and daemon is not None
                and daemon.process.is_alive()
                and daemon.ns.run
                and (
                    not hasattr(self.manager_policies.get(name), "healthy")
                    or self.manager_policies[name].healthy()
                )
            )
            if not healthy:
                self._healthy_since.pop(name, None)
            elif (
                now - self._healthy_since.setdefault(name, now) >= self.RECOVERY_WINDOW
            ):
                self.reset_daemon_failure(name)
        for name in sorted(self._needs_restart - ignored):
            if self._shutting_down or name in self._intentional_stops:
                self._needs_restart.discard(name)
                continue
            if not getattr(
                getattr(self, "_DMan__loaded_daemons", {}).get(name),
                "AUTO_RESTART",
                False,
            ):
                missing = self._unavailable_dependencies(name)
                if missing:
                    logger.error(
                        "Daemon %s has unavailable dependencies: %s", name, missing
                    )
                    self._contained.add(name)
                    self._needs_restart.discard(name)
                    try:
                        await self._contain_daemon(name)
                    except Exception:
                        logger.exception("Failed to contain daemon %s.", name)
                else:
                    await self._exhaust_daemon(name, "no safe local restart")
                continue
            if await self._attempt_recovery(name):
                self._needs_restart.discard(name)
        for name, policy in self.manager_policies.items():
            monitor = getattr(policy, "monitor", None)
            if (
                monitor is not None
                and name not in self._needs_restart
                and name not in ignored
            ):
                async with asyncio.timeout(30):
                    await monitor()
        if getattr(self, "_pending_configuration", None):
            await self.retry_configuration()

    async def monitor_daemons(self):
        """Recover explicitly opted-in failures at most three times in five minutes.

        Plugin health policies may retain incidents until observed recovery;
        retry histories reset after five minutes of observed health.
        Exhausted daemons stay contained until recovery or an explicit reset.
        Non-allowlisted failures are contained and reported without restarting;
        missing dependencies are left stopped without a reboot incident.
        The independent Rowan decides whether and when to reboot.
        """
        while True:
            try:
                if not self._shutting_down:
                    await self._monitor_daemons_once()
            except Exception:
                self._rowan_health = {}
                logger.exception("Daemon monitor error.")
            await asyncio.sleep(1)

    async def _notify(self, text, alert=False):
        """DM the owner through the bot, never letting a Discord error escape."""
        if self.notify is None:
            return
        try:
            await self.notify(text, alert)
        except Exception:
            logger.exception("Couldn't notify the owner.")

    async def reload_daemon(self, name):
        """Stop one daemon, reload its module from disk and start it again."""
        if not getattr(self.loaded_daemons.get(name), "RELOADABLE", False):
            raise ValueError(f"Daemon `{name}` is not reloadable.")
        daemon_cls = self.__loaded_daemons.get(name, None)
        if daemon_cls is None:
            raise ValueError(f"Daemon `{name}` is not loaded.")

        # Import the new code first so a syntax error leaves the old daemon running
        old_module = sys.modules[daemon_cls.__module__]
        try:
            module = importlib.reload(old_module)
            new_cls = getattr(module, name)
        except Exception:
            logger.exception(f"Failed to reload module for daemon `{name}`.")
            raise

        running = self.__running_daemons.get(name, None)
        if running is not None:
            self.pending_state[name] = running.snapshot_state()
        await self.stop_daemons(daemons=[name])
        if name in self.__running_daemons:
            raise RuntimeError(f"Daemon `{name}` failed to stop.")
        self.__loaded_daemons[name] = new_cls
        self.run_daemons(daemons=[name])

    @property
    def modules(self):
        """Return discovered daemon module names."""
        return self.__modules

    @property
    def loaded_modules(self):
        """Return daemon module names imported successfully."""
        return self.__loaded_modules

    @property
    def daemon_directory(self):
        """Return the directory used to discover daemon modules."""
        return self.__directory

    @property
    def loaded_daemons(self):
        """Return the mapping of registered daemon classes."""
        return self.__loaded_daemons

    @property
    def running_daemons(self):
        """Return the mapping of active daemon instances."""
        return self.__running_daemons


def daemon_running(daemon: str):
    """Create a command check that requires a named daemon to be running."""

    async def predicate(interaction):
        """Check whether the interaction's client has the named daemon."""
        if hasattr(interaction.client, "dman"):
            return daemon in interaction.client.dman.running_daemons
        return False

    return app_commands.check(predicate)
