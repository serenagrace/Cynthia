"""Base process wrapper used by bot daemons."""

import asyncio
import logging
import signal
import threading
import time
from multiprocessing import Manager, Process
from queue import Empty, Queue

from cynthia.utils.config import Config


def _run_loop(loop, args, owner=None):
    """Run a daemon loop with Ctrl-C ignored; the parent stops it via ``ns.run``.

    Ctrl-C reaches the whole process group. Without this, children die with a
    KeyboardInterrupt and the monitor treats that as a crash and restarts them.
    """
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        if owner is not None:
            asyncio.run(owner._worker_main(loop, args))
        else:
            loop(*args)
    except Exception:
        # multiprocessing would print this to stderr only; log it for the file.
        # Exit code 1 matches an uncaught exception, so the monitor restarts it
        logging.getLogger(__name__).exception(
            f"`{getattr(loop, '__qualname__', loop)}` crashed"
        )
        raise SystemExit(1)


class _WorkerNamespace:
    """Keep internal worker restarts independent of the process shutdown flag."""

    def __init__(self, namespace, stop):
        object.__setattr__(self, "_namespace", namespace)
        object.__setattr__(self, "_stop", stop)

    def __getattr__(self, name):
        if name == "run":
            return self._namespace.run and not self._stop.is_set()
        return getattr(self._namespace, name)

    def __setattr__(self, name, value):
        if name == "run":
            if not value:
                self._stop.set()
            return
        setattr(self._namespace, name, value)


class Daemon:
    """Run a daemon loop in a child process with shared state."""

    # Namespace attributes carried over when the manager restarts the daemon
    PERSISTED_STATE = ()
    IPC_SERVICE = False
    WORKER_IPC = False
    WORKLOAD_NAME = None
    SUSPENDABLE_WORKER = False
    CONFIG_SECTION = None
    REQUIRES = ()
    # Seconds the IPC supervisor waits for worker cleanup; keep below DMan's grace
    WORKER_STOP_SECONDS = 5

    def __init__(self, dman, *args, resources=(), tqueue=False):
        """Create shared namespace state and resolve requested shared resources."""
        self.process = None
        self._manager = Manager()
        self.ns = self._manager.Namespace()
        self.ns.run = True
        process_state = getattr(dman, "process_state", None)
        self.ns.workload_suspended = bool(
            self.WORKLOAD_NAME
            and process_state is not None
            and self.WORKLOAD_NAME in process_state.stopped
        )
        self.uns = dman.uns
        self._pending_state = getattr(dman, "pending_state", {}).pop(
            type(self).__name__, {}
        )
        self._resources = tuple(dman.resources.get(name) for name in resources)
        self._args = args
        if self.WORKER_IPC:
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

    def start(self, *, daemon=True):
        """Start the daemon loop in a child process."""
        self.restore_state(self._pending_state)
        self.process = Process(
            target=_run_loop,
            args=(
                self.loop,
                (self.ns, self.uns) + self._resources + self._args,
                self if self.WORKER_IPC else None,
            ),
        )
        self.process.daemon = daemon
        self.process.start()
        self.started_at = time.time()

    async def _worker_main(self, loop, args):
        from pathlib import Path

        from cynthia.utils.ipc import Server

        from .service import ServiceContext

        self.context = ServiceContext(
            self._settings,
            self._environment,
            self._arguments,
            self._drive_path,
            self._endpoints,
            self._namespaces,
            self.uns,
            self._context_resources,
            type(self).__name__,
            config_registry=self._config_registry,
        )
        self._worker_loop = loop
        self._worker = None
        self._worker_restarting = False
        self._restart_lock = asyncio.Lock()
        self._configure_lock = asyncio.Lock()
        self._applied_worker_settings = self.context.config.dict()
        self.context.notifications = Queue(maxsize=100)
        notices = asyncio.create_task(self._deliver_notifications())
        for dependency in self.REQUIRES:
            from cynthia.utils.ipc import DaemonUnavailable

            async with asyncio.timeout(30):
                while True:
                    try:
                        ready = await self.context.request(
                            dependency, "ready", timeout=2
                        )
                        if ready.get("ready", False):
                            break
                    except (DaemonUnavailable, TimeoutError):
                        pass
                    await asyncio.sleep(0.25)
        await self.initialize_control()
        if not (self.SUSPENDABLE_WORKER and self.ns.workload_suspended):
            self._start_worker()
        path = Path(self._endpoints[type(self).__name__])
        path.unlink(missing_ok=True)
        from functools import partial

        operations = {
            name: partial(self._dispatch_worker, handler)
            for name, handler in self.operations.items()
        }
        operations.setdefault("status", self.worker_status)
        operations.update(
            {
                "ready": self.worker_ready,
                "configure": self.worker_configure,
                "restart": self.restart_worker,
                "shutdown": self.request_shutdown,
            }
        )
        if self.SUSPENDABLE_WORKER:
            operations.update(
                {
                    "workload_status": self.workload_status,
                    "suspend_workload": self.suspend_workload,
                    "resume_workload": self.resume_workload,
                }
            )
        server = Server(str(path), operations)
        await server.start()
        self.ns.ipc_ready = True
        try:
            while self.ns.run:
                self.ns.ipc_heartbeat = time.time()
                if (
                    not self._worker_restarting
                    and not (self.SUSPENDABLE_WORKER and self.ns.workload_suspended)
                    and self._worker is not None
                    and self._worker.done()
                ):
                    await self._worker
                    raise RuntimeError("Daemon worker exited unexpectedly.")
                await asyncio.sleep(0.1)
        finally:
            self.ns.ipc_ready = False
            if self._worker is not None:
                self._worker_stop.set()
                try:
                    await self.worker_stopping()
                except Exception:
                    logging.getLogger(__name__).exception("Worker cleanup failed.")
            await server.close()
            try:
                if self._worker is not None:
                    async with asyncio.timeout(self.WORKER_STOP_SECONDS):
                        await asyncio.shield(self._worker)
            except TimeoutError:
                logging.getLogger(__name__).error(
                    "%s worker did not finish within %ss; manager must reap it.",
                    type(self).__name__,
                    self.WORKER_STOP_SECONDS,
                )
            except Exception:
                pass
            try:
                await self.shutdown_control()
            finally:
                notices.cancel()
                await asyncio.gather(notices, return_exceptions=True)
                path.unlink(missing_ok=True)
                self.ns.done = self._worker is None or self._worker.done()

    async def _dispatch_worker(self, handler, **arguments):
        from cynthia.utils.ipc import DaemonUnavailable

        if (
            self._worker_restarting
            or self._worker is None
            or self._worker.done()
            or not self.ns.run
        ):
            raise DaemonUnavailable("Daemon worker is not accepting operations.")
        return await handler(**arguments)

    async def _deliver_notifications(self):
        pending = None
        while True:
            if pending is None:
                try:
                    pending = self.context.notifications.get_nowait()
                except Empty:
                    await asyncio.sleep(0.1)
                    continue
            text, alert = pending
            try:
                await self.context.request(
                    "Bot",
                    "notify",
                    timeout=2,
                    source=type(self).__name__,
                    text=text,
                    alert=alert,
                )
                pending = None
            except Exception:
                await asyncio.sleep(0.5)

    def _start_worker(self):
        self._worker_stop = threading.Event()
        self.ns.done = False
        arguments = (
            (_WorkerNamespace(self.ns, self._worker_stop), self.uns)
            + self._resources
            + tuple(self.worker_arguments())
        )
        self._worker = asyncio.create_task(
            asyncio.to_thread(self._worker_loop, *arguments)
        )

    def worker_arguments(self):
        """Return non-resource arguments for the next worker generation."""
        return self._args

    @property
    def operations(self):
        return {}

    async def initialize_control(self):
        """Initialize child-owned command state before starting the worker."""

    async def shutdown_control(self):
        """Close any child-owned command resources."""

    async def worker_stopping(self):
        """Release worker-owned resources after its stop signal is set."""

    async def worker_ready(self):
        return {
            "ready": bool(
                self.ns.run
                and not self._worker_restarting
                and (
                    self.SUSPENDABLE_WORKER
                    and self.ns.workload_suspended
                    or self._worker is not None
                    and not self._worker.done()
                )
            ),
            "daemon": type(self).__name__,
        }

    async def request_shutdown(self):
        self.ns.run = False
        return {"accepted": True}

    async def worker_status(self):
        return {
            "worker_running": self._worker is not None and not self._worker.done(),
            "restarting": self._worker_restarting,
            "configuration_pending": bool(
                getattr(self.ns, "configuration_pending", False)
            ),
        }

    async def worker_configure(self, settings, revision=0):
        async with self._configure_lock:
            current = getattr(self.ns, "desired_revision", 0)
            if revision < current:
                return {"revision": current}
            previous = self.context.config.dict()
            self.context.config.replace(settings)
            try:
                result = await self.configured(previous)
            except BaseException:
                self.context.config.replace(previous)
                raise
            result = result or {}
            self.ns.desired_revision = revision
            pending = bool(result.get("restart_required", False))
            self.ns.configuration_pending = pending
            if not pending:
                self._applied_worker_settings = self.context.config.dict()
                self.ns.config_revision = revision
            return {"revision": revision, **result}

    async def configured(self, previous):
        before = self._applied_worker_settings.get(self.CONFIG_SECTION, {})
        after = self.context.config.dict().get(self.CONFIG_SECTION, {})
        return {"restart_required": before != after}

    async def restart_worker(self):
        """Never start another hardware worker until the old one has exited."""
        from cynthia.utils.ipc import DaemonUnavailable

        async with self._restart_lock:
            if self.SUSPENDABLE_WORKER and self.ns.workload_suspended:
                return {"restarted": False}
            self._worker_restarting = True
            self._worker_stop.set()
            try:
                await self.worker_stopping()
                async with asyncio.timeout(5):
                    await asyncio.shield(self._worker)
                self._start_worker()
                return {"restarted": True}
            except BaseException as exc:
                # A cancelled/failed recovery must not create overlapping owners.
                self.ns.restart_required = True
                self.ns.run = False
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise DaemonUnavailable(
                    "Worker recovery failed; daemon requires process recovery."
                ) from exc
            finally:
                self._worker_restarting = False

    async def workload_status(self):
        return {
            "suspended": bool(self.ns.workload_suspended),
            "running": self._worker is not None and not self._worker.done(),
        }

    async def suspend_workload(self):
        from cynthia.utils.ipc import DaemonUnavailable

        async with self._restart_lock:
            if self.ns.workload_suspended and (
                self._worker is None or self._worker.done()
            ):
                return {"suspended": True}
            self._worker_restarting = True
            self.ns.workload_suspended = True
            try:
                if self._worker is not None:
                    self._worker_stop.set()
                    await self.worker_stopping()
                    async with asyncio.timeout(self.WORKER_STOP_SECONDS):
                        await asyncio.shield(self._worker)
                    self._worker = None
                return {"suspended": True}
            except BaseException as exc:
                self.ns.restart_required = True
                self.ns.run = False
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise DaemonUnavailable(
                    "Worker suspension failed; its outcome is uncertain."
                ) from exc
            finally:
                self._worker_restarting = False

    async def resume_workload(self):
        async with self._restart_lock:
            if not self.ns.workload_suspended:
                return {"suspended": False}
            self._start_worker()
            self.ns.workload_suspended = False
            return {"suspended": False}

    def snapshot_state(self):
        """Return the persisted namespace attributes of a running daemon."""
        return {
            key: getattr(self.ns, key)
            for key in self.PERSISTED_STATE
            if hasattr(self.ns, key)
        }

    def restore_state(self, state):
        """Apply a snapshot taken from a previous instance of this daemon."""
        for key, value in state.items():
            setattr(self.ns, key, value)

    def close(self):
        """Shut down the manager process backing this daemon's namespace."""
        self._manager.shutdown()
