"""Discover, start, stop, and reload daemon processes."""

import asyncio
import importlib
import logging
import pkgutil
import sys
import tempfile
import time
import uuid
from collections import OrderedDict
from multiprocessing import Manager
from pathlib import Path
from types import SimpleNamespace

from discord import app_commands

from cynthia.utils.drive import Drive
from cynthia.utils.ipc import Client, DaemonUnavailable, Server
from cynthia.utils.namespace import Namespace
from cynthia.utils.streamcfg import init_settings, shows_no_signal

from .daemon import Daemon
from .service import ServiceDaemon

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

DEFAULT_FREEZE_SECONDS = 120
# Each failed repair doubles the wait before the next, up to this many times
FREEZE_MAX_DOUBLINGS = 4
# Picture changes needed after a repair before the capture counts as recovered;
# a reset card shows a few black or no-signal frames before any frozen picture
FREEZE_RECOVER_CHANGES = 5
# DM the owner again when this many repairs in a row have not helped
FREEZE_ESCALATE_ATTEMPTS = 3
# Frames older than this are a stall, not a freeze
FREEZE_FRESH_SECONDS = 5


def _core_modules(directory):
    """Discover core daemons without importing optional legacy media packages."""
    excluded = {
        "dman",
        "daemon",
        "frames",
        "service",
        "audio",
        "cynx",
        "cv",
        "cystream",
        "obs",
        "obsfeed",
        "nxbt",
        "twitch",
        "uvc",
        "webrtc",
    }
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


def describe_seconds(seconds):
    """Format a duration for an owner DM, e.g. "45 s" or "12 min"."""
    if seconds < 120:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min"


class FreezeWatch:
    """Notice a capture that keeps publishing one identical picture.

    The stall check only sees frames stop arriving. A hung capture card can
    keep delivering frames whose content never changes; their hash then stays
    the same while their timestamps advance.
    """

    def __init__(self):
        """Start with no picture seen."""
        self.hash = None
        self.since = None
        self.frozen_at = None
        self.attempts = 0
        self.changes = 0

    def update(self, frame_hash, now, timeout, excused=False):
        """Feed the newest frame hash; return "frozen", "recovered" or None.

        `excused` marks moments a static picture is expected (the card's
        no-signal screen, or no fresh frames, which the stall check handles).
        "frozen" means a repair is due now; waits double after each failure.
        """
        if timeout <= 0 or not frame_hash:
            self.__init__()
            return None
        if frame_hash != self.hash:
            self.hash, self.since = frame_hash, now
            if self.frozen_at is None:
                return None
            self.changes += 1
            if self.changes < FREEZE_RECOVER_CHANGES:
                return None
            self.frozen_at = None
            self.attempts = 0
            self.changes = 0
            return "recovered"
        if excused or self.since is None:
            self.since = now
            return None
        wait = timeout * 2 ** min(self.attempts, FREEZE_MAX_DOUBLINGS)
        if now - self.since < wait:
            return None
        if self.frozen_at is None:
            self.frozen_at = self.since
        self.attempts += 1
        self.changes = 0
        self.since = now
        return "frozen"


class FB0:
    """Dimensions and buffer helpers for captured video frames."""

    WIDTH = 1920
    HEIGHT = 1080
    CHANNELS = 3

    @staticmethod
    def nbytes():
        """Return the byte size of one RGB frame buffer."""
        return FB0.WIDTH * FB0.HEIGHT * FB0.CHANNELS

    @staticmethod
    def shape():
        """Return the array shape for one RGB frame buffer."""
        return (FB0.HEIGHT, FB0.WIDTH, FB0.CHANNELS)

    @staticmethod
    def native_shape():
        """Return the array shape of one NV12 frame: Y plane, then interleaved UV."""
        return (FB0.HEIGHT * 3 // 2, FB0.WIDTH)


class DMan:
    """Manage daemon discovery, shared frame buffers, and process lifecycle."""

    RELOADABLE = ("CYStream", "UVCDaemon")
    RESTARTABLE = (
        "UVCDaemon",
        "CVDaemon",
        "OBSDaemon",
        "TwitchDaemon",
        "LLMDaemon",
        "WebHostDaemon",
    )
    STALL_TIMEOUT = 30
    RESTART_BACKOFF = 10
    RECOVERY_LIMIT = 3
    RECOVERY_WINDOW = 300

    def __init__(self, context):
        """Create shared state, discover daemons, and start loaded daemons."""
        self.context = context
        self.drive = Drive(self.context.drive_path)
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
        self._guardian_incidents = {}
        self._guardian_snapshot = ()
        self._guardian_capture_no_signal = None
        self._contained = set()
        self._intentional_stops = set()
        self._shutting_down = False
        self.freeze_watch = FreezeWatch()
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
        self.uns.controller_backend = "none"
        init_settings(self.uns, self.context.config)
        try:
            self.load_daemons()
            self.ring, self.native_ring, self.audio_ring = self._create_frame_rings()
        except BaseException:
            self.manager.shutdown()
            self._runtime.cleanup()
            raise
        for name, cls in self.loaded_daemons.items():
            if getattr(cls, "IPC_SERVICE", False):
                self.endpoints[name] = str(Path(self._runtime.name) / f"{name}.sock")
        self._client = Client(self.endpoints)
        self.run_daemons()

    def load_daemons(self):
        """Import daemon modules and register their daemon subclasses."""
        importlib.invalidate_caches()
        self.clear_daemons()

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
        llm = self.__loaded_daemons.pop("LLMDaemon", None)
        plugins = getattr(getattr(self, "context", None), "plugins", None)
        self.plugin_daemons = {}
        if plugins is not None:
            for name, plugin in list(plugins.active.items()):
                if name not in plugins.active:
                    continue
                added = []
                replaced = {}
                try:
                    for export in plugin.web:
                        module, symbol = export.split(":")
                        if not callable(
                            getattr(importlib.import_module(module), symbol)
                        ):
                            raise ValueError(f"Not a web router factory: {export}")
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
                    self._dependency_order()
                    self.plugin_daemons[name] = added
                except Exception:
                    for daemon_name in added:
                        self.__loaded_daemons.pop(daemon_name, None)
                    for daemon_name, daemon in replaced.items():
                        self.__loaded_daemons[daemon_name] = daemon
                    logger.exception("Could not load exports for plugin %s.", name)
                    plugins.block(
                        name, "Plugin exports failed validation; check the logs."
                    )
                    errors.append(f"Plugin {name}: export loading failed.")
            if any(plugin.web for plugin in plugins.active.values()):
                from cynthia.web_service import WebHostDaemon

                self.__loaded_daemons["WebHostDaemon"] = WebHostDaemon
        if llm is not None:
            if all(name in self.__loaded_daemons for name in llm.REQUIRES):
                self.__loaded_daemons["LLMDaemon"] = llm
            else:
                logger.info(
                    "LLM daemon is disabled without its required Twitch service."
                )
        self._dependency_order()
        return len(self.loaded_daemons), errors

    def _create_frame_rings(self):
        """Create capture rings only when an active plugin provides them."""
        plugins = getattr(self.context, "plugins", None)
        if plugins is not None:
            providers = [
                (name, plugin.frame_provider)
                for name, plugin in plugins.active.items()
                if plugin.frame_provider
            ]
            if len(providers) > 1:
                for name, _ in providers:
                    plugins.block(name, "Multiple plugins provide capture frame rings.")
                self.load_daemons()
            elif providers:
                name, export = providers[0]
                try:
                    module, symbol = export.split(":")
                    factory = getattr(importlib.import_module(module), symbol)
                    ring, native_ring, audio_ring = factory()
                    return ring, native_ring, audio_ring
                except Exception:
                    logger.exception(
                        "Could not create frame rings for plugin %s.", name
                    )
                    plugins.block(name, "Frame ring provider failed; check the logs.")
                    self.load_daemons()
        return None, None, None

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
            if name not in self.__running_daemons:
                self.__running_daemons[name] = daemon(self)
                self.namespaces[name] = self.__running_daemons[name].ns
                self._applied_settings[name] = self.context.config.dict()
                self._intentional_stops.discard(name)
                self._contained.discard(name)

    async def start_services(self):
        """Open the Discord event endpoint and wait for service readiness."""
        self._events = asyncio.Queue(maxsize=100)
        path = Path(self.endpoints["Bot"])
        path.unlink(missing_ok=True)
        self._event_server = Server(
            str(path),
            {"notify": self._notify_event, "config.patch": self._config_event},
        )
        await self._event_server.start()

        async def wait_ready(name):
            try:
                async with asyncio.timeout(30):
                    while True:
                        try:
                            ready = await self.request(name, "ready", timeout=2)
                            if ready.get("ready", False):
                                break
                            await asyncio.sleep(0.25)
                        except (DaemonUnavailable, TimeoutError):
                            await asyncio.sleep(0.25)
            except TimeoutError:
                logger.error("Daemon %s did not become ready.", name)

        await asyncio.gather(
            *(
                wait_ready(name)
                for name in self._dependency_order()
                if name in self.endpoints
                and name not in getattr(self, "_intentional_stops", set())
            )
        )
        plugins = getattr(self.context, "plugins", None)
        if plugins is not None and "WebHostDaemon" in self.endpoints:
            try:
                status = await self.request("WebHostDaemon", "status", timeout=5)
                for name, error in status["errors"].items():
                    if name in plugins.active:
                        plugins.block(name, f"Web route registration failed: {error}")
                active = [name for name in status["plugins"] if name in plugins.active]
                if active != status["plugins"]:
                    await self.request(
                        "WebHostDaemon",
                        "set_plugins",
                        timeout=20,
                        names=list(plugins.active),
                    )
            except Exception:
                logger.exception("Could not verify plugin web routes.")
                for name, plugin in list(plugins.active.items()):
                    if name in plugins.active and plugin.web:
                        plugins.block(name, "Shared web host is unavailable.")
                await self.stop_daemons(daemons=["WebHostDaemon"])
        await self.configure(self.context.config.dict())

    async def _notify_event(self, source, text, alert=False):
        if (
            source not in self.endpoints
            or source == "Bot"
            or not isinstance(text, (str, dict))
        ):
            raise ValueError("Invalid daemon notification.")
        event_id = None
        if isinstance(text, dict) and text.get("kind") == "cv.shiny":
            event_id = text.get("event_id")
            if (
                source != "CVDaemon"
                or not isinstance(event_id, str)
                or not 1 <= len(event_id) <= 128
            ):
                raise ValueError("Invalid shiny notification.")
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
        normalized = Config(changes).dict()
        if set(normalized) - {section}:
            raise ValueError("Daemon may only change its own configuration section.")
        self.context.config.update(changes)
        return {"applied": True}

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

    async def configure(self, settings):
        """Apply a full configuration snapshot and report unavailable services."""
        from cynthia.utils.config import Config
        from cynthia.utils.streamcfg import parse_fps, parse_height, setting

        self._config_revision += 1
        revision = self._config_revision
        failures = {}
        config = Config(settings)
        for key, parser, owner in (
            ("web_fps", parse_fps, "CYStream"),
            ("web_height", parse_height, "CYStream"),
            ("obs_fps", parse_fps, "OBSFeedDaemon"),
            ("obs_height", parse_height, "OBSFeedDaemon"),
        ):
            try:
                value = parser(config.get(key, setting(self.uns, key)))
                if owner not in self.endpoints:
                    setattr(self.uns, key, value)
            except (TypeError, ValueError):
                failures[key] = (
                    "Invalid media setting; previous runtime value retained."
                )

        applied = getattr(self, "_applied_settings", {})
        for section, daemon, hot in (
            ("obsfeed", "OBSFeedDaemon", {"fps", "height"}),
            ("cystream", "CYStream", {"fps", "height"}),
            ("cynx", "CyNXDaemon", set()),
            ("nxbt", "NXBTDaemon", set()),
            ("webrtc", "WebRTCDaemon", set()),
            ("uvc", "UVCDaemon", {"freeze_seconds"}),
            ("cv", "CVDaemon", set()),
            ("audio", "AudioDaemon", set()),
        ):
            if daemon in self.endpoints:
                continue
            previous = applied.get(daemon, settings)
            old = {k: v for k, v in previous.get(section, {}).items() if k not in hot}
            new = {k: v for k, v in settings.get(section, {}).items() if k not in hot}
            if old != new:
                failures[daemon] = "restart required to apply boot-time settings."
        previous = applied.get("CYStream", settings)
        if "CYStream" not in self.endpoints and previous.get("obsfeed", {}).get(
            "delay_ms"
        ) != settings.get("obsfeed", {}).get("delay_ms"):
            failures["CYStream"] = "restart required to apply OBS feed delay."
        previous = applied.get("WebRTCDaemon", settings)
        if "WebRTCDaemon" not in self.endpoints and previous.get("cystream", {}).get(
            "delay_ms"
        ) != settings.get("cystream", {}).get("delay_ms"):
            failures["WebRTCDaemon"] = "restart required to apply browser video delay."
        previous = applied.get("NXBTDaemon", settings)
        if "NXBTDaemon" not in self.endpoints and previous.get("cynx", {}).get(
            "auto_connect"
        ) != settings.get("cynx", {}).get("auto_connect"):
            failures["NXBTDaemon"] = (
                "restart required to apply startup connection policy."
            )

        async def apply(name):
            try:
                result = await self.request(
                    name, "configure", settings=settings, revision=revision, timeout=10
                )
                if (result or {}).get("restart_required"):
                    failures[name] = "restart required to apply boot-time settings."
                else:
                    self._applied_settings[name] = settings
                pending = self._pending_configuration.get(name)
                if pending is None or pending[1] <= revision:
                    self._pending_configuration.pop(name, None)
            except Exception as exc:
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

    async def retry_configuration(self):
        """Resync startup or failed snapshots after a peer becomes available."""
        for name, (settings, revision) in list(self._pending_configuration.items()):
            if name in getattr(self, "_intentional_stops", set()):
                continue
            try:
                await self.request(
                    name, "configure", settings=settings, revision=revision, timeout=10
                )
            except Exception:
                continue
            if self._pending_configuration.get(name, (None, None))[1] == revision:
                self._pending_configuration.pop(name, None)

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
            self._guardian_capture_no_signal = None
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
        if "CVDaemon" in daemons:
            self._guardian_capture_no_signal = None
        if stopping_all:
            services = [
                name
                for name in daemons
                if getattr(type(self.__running_daemons[name]), "IPC_SERVICE", False)
            ]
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
                    and not (name == "CyNXDaemon" and "NXBTDaemon" in remaining)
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
        if "NXBTDaemon" in daemons and "CyNXDaemon" in daemons:
            # NXBT needs the transport alive for its final disconnect.
            await self.stop_daemons(daemons=["NXBTDaemon"])
            daemons.remove("NXBTDaemon")
        for _daemon in daemons:
            if _daemon == "NXBTDaemon":
                if getattr(type(self.__running_daemons[_daemon]), "IPC_SERVICE", False):
                    try:
                        await self.request(_daemon, "stop", timeout=15)
                    except Exception:
                        logger.warning("Controller stop IPC unavailable.")
                else:
                    self.__running_daemons[_daemon].stop()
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
            if self.ring is not None:
                self.ring.close(unlink=True)
            if self.native_ring is not None:
                self.native_ring.close(unlink=True)
            if self.audio_ring is not None:
                self.audio_ring.close()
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
        """Return names of live capture/CV daemons that stopped producing data."""
        now = time.time() if now is None else now
        stalled = []
        uvc = self.__running_daemons.get("UVCDaemon", None)
        if (
            uvc is not None
            and self.ring is not None
            and uvc.process.is_alive()
            and uvc.ns.run
        ):
            last = getattr(uvc, "started_at", now)
            last = max(last, self.ring.last_time_ns / 1e9)
            if now - last > self.STALL_TIMEOUT:
                stalled.append("UVCDaemon")
        cv = self.__running_daemons.get("CVDaemon", None)
        if cv is not None and cv.process.is_alive() and cv.ns.run:
            beat = getattr(cv.ns, "heartbeat", None)
            if beat is not None:
                beat = max(beat, getattr(cv, "started_at", beat))
                if now - beat > self.STALL_TIMEOUT:
                    stalled.append("CVDaemon")
        for name in ("OBSDaemon", "TwitchDaemon", "LLMDaemon"):
            daemon = self.__running_daemons.get(name, None)
            if daemon is not None and daemon.process.is_alive() and daemon.ns.run:
                beat = getattr(
                    daemon.ns, "heartbeat", getattr(daemon, "started_at", now)
                )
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
    def guardian_failures(self):
        """Return a proxy-free snapshot; reading it never waits on daemon IPC."""
        return [dict(item) for item in getattr(self, "_guardian_snapshot", ())]

    @property
    def guardian_capture_no_signal(self):
        """Return the last CV no-signal decision, or None when unavailable."""
        return getattr(self, "_guardian_capture_no_signal", None)

    def _update_capture_health(self, failures):
        """Publish the existing CV score decision without proxy reads by the bot."""
        self._guardian_capture_no_signal = None
        try:
            cv = self.__running_daemons.get("CVDaemon")
            if (
                cv is None
                or "CVDaemon" in failures
                or "CVDaemon" in self._contained
                or "CVDaemon" in self._intentional_stops
                or not cv.process.is_alive()
                or not cv.ns.run
            ):
                return
            scores = list(getattr(self.uns, "ssim_scores", None) or [])
            if scores:
                self._guardian_capture_no_signal = shows_no_signal(
                    SimpleNamespace(ssim_scores=scores)
                )
        except Exception:
            logger.exception("Could not update capture no-signal health.")

    def reset_daemon_failure(self, name):
        """Explicitly clear an incident and its retry history, without starting it."""
        self._recovery_attempts.pop(name, None)
        self._healthy_since.pop(name, None)
        self._guardian_incidents.pop(name, None)
        self._contained.discard(name)
        self._needs_restart.discard(name)
        self._publish_guardian_failures()

    def _publish_guardian_failures(self):
        self._guardian_snapshot = tuple(
            dict(item) for item in self._guardian_incidents.values()
        )

    async def _contain_daemon(self, name):
        """Stop the owned process; do not infer that external hardware stopped."""
        daemon = self.__running_daemons.get(name)
        if daemon is not None:
            try:
                daemon.ns.run = False
            except Exception:
                logger.exception("Could not signal daemon %s to stop.", name)
        if name == "NXBTDaemon":
            try:
                result = await self.request(
                    "CyNXDaemon", "command", command="stop", timeout=10
                )
                if not isinstance(result, dict) or not result.get("ok"):
                    logger.error(
                        "CyNX stop was not confirmed after NXBT failure: %s", result
                    )
            except Exception:
                logger.exception("CyNX stop was not confirmed after NXBT failure.")
        if daemon is None:
            return
        process = daemon.process
        if process.is_alive() and name == "NXBTDaemon":
            if getattr(type(daemon), "IPC_SERVICE", False):
                try:
                    await self.request(name, "shutdown", timeout=2)
                except Exception:
                    logger.warning("NXBT graceful shutdown was not confirmed.")
            await asyncio.to_thread(process.join, 10)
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
        if name not in self._guardian_incidents:
            self._guardian_incidents[name] = {
                "incident_id": uuid.uuid4().hex,
                "daemon": name,
                "reason": reason,
                "exhausted": True,
            }
            self._recovery_attempts.setdefault(name, [])
            self._publish_guardian_failures()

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

    async def _attempt_recovery(self, name, *, frozen=False):
        """Bound attempts until sustained health, including capture freeze repairs."""
        if (
            self._shutting_down
            or name in self._contained
            or name in self._intentional_stops
        ):
            return False
        if name in self._guardian_incidents:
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
        if not frozen:
            attempts[:] = [t for t in attempts if now - t < self.RECOVERY_WINDOW]
        if len(attempts) >= self.RECOVERY_LIMIT:
            await self._exhaust_daemon(
                name, "capture frozen" if frozen else "daemon failure"
            )
            return False
        if now - self._last_restart.get(name, -1e9) < self.RESTART_BACKOFF:
            return False
        self._healthy_since.pop(name, None)
        self._last_restart[name] = now
        attempts.append(now)
        try:
            daemon = self.__running_daemons.get(name)
            if (
                frozen
                and daemon is not None
                and getattr(type(daemon), "IPC_SERVICE", False)
            ):
                try:
                    await self.request(name, "recover", timeout=10)
                    return True
                except Exception:
                    logger.warning("Capture recovery IPC failed; restarting daemon.")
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
        self._update_capture_health(failures)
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
                and not (
                    name == "UVCDaemon" and self.freeze_watch.frozen_at is not None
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
            if name not in self.RESTARTABLE:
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
        if (
            "UVCDaemon" not in self._needs_restart
            and "UVCDaemon" not in self._contained
        ):
            await self.watch_capture_freeze()
        if getattr(self, "_pending_configuration", None):
            await self.retry_configuration()

    async def monitor_daemons(self):
        """Recover allowlisted failures at most three times in five minutes.

        A capture freeze remains one incident until its picture moves again;
        other retry histories reset after five minutes of observed health.
        Exhausted daemons stay contained until recovery or an explicit reset.
        Non-allowlisted failures are contained and reported without restarting;
        missing dependencies are left stopped without a reboot incident.
        The independent guardian decides whether and when to reboot.
        """
        while True:
            try:
                if not self._shutting_down:
                    await self._monitor_daemons_once()
            except Exception:
                self._guardian_capture_no_signal = None
                logger.exception("Daemon monitor error.")
            await asyncio.sleep(1)

    async def watch_capture_freeze(self, now=None):
        """Reset the capture card when its picture stops changing, and tell the owner.

        Returns the `FreezeWatch` event ("frozen", "recovered" or None).
        """
        now = time.time() if now is None else now
        uvc = self.__running_daemons.get("UVCDaemon", None)
        if uvc is None or self.ring is None or not uvc.process.is_alive():
            return None
        timeout = float(
            self.context.config.get("capture_freeze_seconds", DEFAULT_FREEZE_SECONDS)
        )
        watch = self.freeze_watch
        frozen_at = watch.frozen_at
        # Stale frames are the stall check's job; only a moving clock counts here
        stale = now - self.ring.last_time_ns / 1e9 > FREEZE_FRESH_SECONDS
        event = watch.update(
            self.ring.last_hash,
            now,
            timeout,
            excused=stale or shows_no_signal(self.uns),
        )
        if event == "frozen":
            frozen_for = describe_seconds(now - watch.frozen_at)
            if (
                len(self._recovery_attempts.get("UVCDaemon", ())) >= self.RECOVERY_LIMIT
                or "UVCDaemon" in self._guardian_incidents
            ):
                logger.error("Capture remains frozen; local recovery is exhausted.")
                await self._attempt_recovery("UVCDaemon", frozen=True)
                return event
            logger.error(
                "Capture picture unchanged for %s while frames keep arriving; "
                "resetting the capture card (attempt %d).",
                frozen_for,
                watch.attempts,
            )
            if watch.attempts == 1:
                await self._notify(
                    f"🧊 The capture picture has been frozen for {frozen_for} "
                    "while frames kept arriving. Resetting the capture card.",
                    alert=True,
                )
            elif watch.attempts == FREEZE_ESCALATE_ATTEMPTS:
                await self._notify(
                    f"🧊 The capture is still frozen after {watch.attempts} card "
                    f"resets ({frozen_for}). Check the Switch and the HDMI cable; "
                    "one further freeze will stop automatic resets.",
                    alert=True,
                )
            await self._attempt_recovery("UVCDaemon", frozen=True)
        elif event == "recovered":
            logger.info("Capture picture is moving again.")
            await self._notify(
                "✅ The capture picture is moving again after "
                f"{describe_seconds(now - frozen_at)}."
            )
        return event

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
        if name not in self.RELOADABLE:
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
