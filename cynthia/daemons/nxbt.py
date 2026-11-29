"""Daemon that connects to Nintendo Switch and plays queued macros."""

import asyncio
import logging
import os
import time
from collections import deque
from queue import Empty, Queue

import nxbt

from cynthia.utils.cynx import (
    CyNXController,
    CyNXError,
    CyNXStopped,
    CyNXUnavailable,
)
from cynthia.utils.cynx import request as cynx_request
from cynthia.utils.encounters import (
    DEFAULT_ENCOUNTER_LOG,
    START_MARKER,
    STOP_MARKER,
    average_interval_ms,
    marker_line,
)
from cynthia.utils.ipc import DaemonUnavailable
from cynthia.utils.log import setup_logging
from cynthia.utils.nxbt_utils import (
    Macro,
    cynx_connect_setup,
    load_macros,
    nxbt_connect,
    nxbt_disconnect,
    save_macros,
)

from .daemon import Daemon

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


class WorkerState:
    """Keep control state local while publishing read-only snapshots."""

    def __init__(self, snapshot):
        object.__setattr__(self, "_snapshot", snapshot)
        for key in (
            "done",
            "loop",
            "connect",
            "disconnect",
            "connected",
            "backend",
            "requested_backend",
            "allow_auto_cynx",
            "playing",
            "pause",
            "stop",
            "epoch",
        ):
            object.__setattr__(self, key, getattr(snapshot, key))

    @property
    def run(self):
        return self._snapshot.run

    def __setattr__(self, key, value):
        object.__setattr__(self, key, value)
        setattr(self._snapshot, key, value)


PeerController = CyNXController


class NXBTDaemon(Daemon):
    """Execute queued macros through CyNX USB or NXBT Bluetooth."""

    PERSISTED_STATE = ("encounter_state",)
    POLL_RATE = 0.5
    GRACE_PERIOD = 5.0
    WATCHDOG_DEFAULT_TIMEOUT = 60 * 10
    ENCOUNTER_GRACE = 5.0
    WATCHDOG_AVERAGE_FACTOR = 2
    # Cleanup may wait 20s for the CyNX disconnect acknowledgment
    WORKER_STOP_SECONDS = 25
    WATCHDOG_MIN_SAMPLES = 15
    IPC_SERVICE = True
    WORKER_IPC = True
    CONFIG_SECTION = "nxbt"
    OPTIONAL_PEERS = ("CyNXDaemon", "CVDaemon")

    @staticmethod
    def watchdog_timeout(drive, log_name):
        """Return twice the average encounter interval, never below the 10-minute default."""
        try:
            with drive.open(log_name, "r", touch=True) as f:
                average_ms = average_interval_ms(
                    f.readlines(), min_samples=NXBTDaemon.WATCHDOG_MIN_SAMPLES
                )
        except Exception:
            logger.exception("Failed to read encounter log for watchdog")
            average_ms = None
        if not average_ms:
            return NXBTDaemon.WATCHDOG_DEFAULT_TIMEOUT
        return max(
            NXBTDaemon.WATCHDOG_DEFAULT_TIMEOUT,
            average_ms / 1000 * NXBTDaemon.WATCHDOG_AVERAGE_FACTOR,
        )

    @staticmethod
    def mark_hunting(drive, log_name, kind, reason=""):
        """Append a hunt start/stop marker to the encounter log."""
        try:
            with drive.open(log_name or DEFAULT_ENCOUNTER_LOG, "a") as f:
                f.write(marker_line(kind, reason))
        except Exception:
            logger.exception("Failed to write hunt marker")

    def __init__(self, dman):
        """Create daemon state, its work queue, and the worker process."""

        def loop(snapshot, uns, drive):
            """Run the NXBT worker process until its shared run flag clears."""
            ns = self._control = WorkerState(snapshot)
            tqueue = Queue()
            macro_tree = {}
            logger = logging.getLogger(__name__)
            steps_logger = logging.getLogger(f"{__name__}.steps")
            setup_logging()
            bluetooth = None
            nx = None
            pi = PeerController(self.context, uns)
            controller = None
            playing_gen = None
            playing = None
            disconnected_since = None
            watchdog_since = None
            watchdog_seen_encounter = None
            reset_seen_encounter = None
            reset_due = None
            watchdog_timeout = NXBTDaemon.WATCHDOG_DEFAULT_TIMEOUT
            hunting_log = None
            cynx_connect_count = None

            def select_backend(name):
                ns.backend = name
                uns.controller_backend = name

            async def finish_cynx_connect():
                nonlocal cynx_connect_count
                count = getattr(uns, "cynx_connect_count", 0)
                if count == cynx_connect_count:
                    return
                try:
                    logger.info(
                        "Checking CyNX connection setup (connection %s).", count
                    )
                    await cynx_connect_setup(pi, 0, uns)
                except CyNXStopped:
                    ns.pause = True
                except (OSError, CyNXError) as error:
                    logger.exception("CyNX connection setup failed")
                    ns.pause = True
                    uns.controller_error = str(error)
                finally:
                    cynx_connect_count = count

            async def connect_backend(name):
                nonlocal nx, bluetooth, controller
                select_backend(name)
                if name == "cynx":
                    result = await cynx_request(self.context, "connect", timeout=20)
                    nx, controller = pi, 0
                    connected = bool(result.get("switch_connected"))
                    if connected:
                        await finish_cynx_connect()
                    return connected
                if getattr(uns, "cynx_network_connected", False) and (
                    getattr(uns, "cynx_status", {}).get("spoofing")
                ):
                    await cynx_request(self.context, "disconnect", timeout=20)
                if bluetooth is None:
                    bluetooth = nxbt.Nxbt()
                nx = bluetooth
                success, controller = await nxbt_connect(nx)
                return success

            async def disconnect_backend():
                nonlocal controller
                if ns.backend == "cynx":
                    await cynx_request(self.context, "disconnect", timeout=20)
                    controller = None
                    return True
                return await nxbt_disconnect(nx, controller, uns=uns)

            async def fallback(ready_at=0):
                """Wait for Pi recovery/detach, then resume through normal BT setup."""
                nonlocal controller, playing_gen
                ns.connected = False
                sync_hunt_marker()
                ready_at = max(ready_at, getattr(uns, "cynx_fallback_ready_at", 0))
                while ns.run and time.monotonic() < ready_at:
                    if ns.stop or ns.disconnect:
                        return False
                    await asyncio.sleep(0.1)
                if not ns.run or ns.stop or ns.disconnect:
                    return False
                try:
                    success = await connect_backend("nxbt")
                except Exception:
                    logger.exception("Bluetooth fallback connection failed")
                    success = False
                ns.connected = success
                if success:
                    uns.controller_notice = (
                        "CyNX disconnected; resumed controller playback over Bluetooth."
                    )
                    uns.nxbt_connection_lost = False
                    self._connect_failed = False
                    uns.controller_error = ""
                    await self.context.notify(uns.controller_notice, alert=True)
                    return True
                select_backend("none")
                ns.pause = True
                ns.playing = False
                playing_gen = None
                controller = None
                uns.nxbt_connection_lost = True
                self._connect_failed = True
                uns.controller_error = (
                    "CyNX disconnected and Bluetooth fallback failed."
                )
                await self.context.notify(uns.controller_error, alert=True)
                return False

            def sync_hunt_marker(shutdown=False):
                """Log a #STOP/#START marker when the hunting state changes."""
                nonlocal hunting_log
                log_name = getattr(uns, "encounter_log", None) or DEFAULT_ENCOUNTER_LOG
                hunting = (
                    not shutdown
                    and ns.loop
                    and ns.connected
                    and not ns.pause
                    and not ns.stop
                )
                if hunting_log is not None and (not hunting or hunting_log != log_name):
                    if shutdown:
                        reason = "shutdown"
                    elif not ns.connected:
                        reason = "disconnected"
                    elif not ns.loop:
                        reason = "stopped"
                    elif hunting_log != log_name:
                        reason = "hunt changed"
                    else:
                        reason = "paused"
                    NXBTDaemon.mark_hunting(drive, hunting_log, STOP_MARKER, reason)
                    hunting_log = None
                if hunting and hunting_log is None:
                    NXBTDaemon.mark_hunting(drive, log_name, START_MARKER)
                    hunting_log = log_name

            async def update_connection():
                """Apply connection requests and detect drops; True skips this tick."""
                nonlocal controller, disconnected_since, playing_gen, nx
                if ns.disconnect:
                    ns.disconnect = False
                    if not ns.connected:
                        return True
                    try:
                        success = await disconnect_backend()
                    except (OSError, CyNXError):
                        logger.exception("Controller disconnect failed")
                        success = False
                    if success:
                        controller = None
                        ns.connected = False
                        select_backend("none")

                if ns.connect:
                    ns.connect = False
                    if ns.connected:
                        return True
                    name = ns.requested_backend
                    if name == "auto":
                        name = (
                            "cynx"
                            if getattr(uns, "cynx_network_connected", False)
                            else "nxbt"
                        )
                    try:
                        success = await connect_backend(name)
                    except Exception as error:
                        logger.exception("Controller connection failed")
                        uns.controller_error = str(error)
                        success = False
                    if success:
                        ns.connected = True
                        uns.controller_error = ""
                        uns.nxbt_connection_lost = False
                        uns.nxbt_connect_failed = False
                        self._connect_failed = False
                        return True
                    else:
                        # Never connected, so this isn't a lost connection
                        uns.nxbt_connect_failed = True
                        self._connect_failed = True
                        logger.error("Couldn't connect the controller.")
                        if name == "nxbt" and nx is not None:
                            await nxbt_disconnect(nx, controller, uns=uns)
                        controller = None
                        ns.connected = False
                        select_backend("none")

                if (
                    not ns.connected
                    and ns.allow_auto_cynx
                    and getattr(uns, "cynx_network_connected", False)
                    and getattr(uns, "cynx_switch_connected", False)
                ):
                    nx, controller = pi, 0
                    select_backend("cynx")
                    await finish_cynx_connect()
                    ns.connected = True

                # Checked before the pause gate so drops are noticed while paused
                if ns.connected and controller is not None:
                    if ns.backend == "cynx":
                        if ns.stop:
                            return False
                        if getattr(uns, "cynx_reconnecting", False):
                            await asyncio.sleep(0.1)
                            return True
                        await finish_cynx_connect()
                        if nx.state[controller]["state"] != "connected":
                            await fallback()
                            return True
                        return False
                    if nx.state[controller]["state"] == "connected":
                        disconnected_since = None
                    else:
                        now = time.monotonic()
                        if disconnected_since is None:
                            disconnected_since = now
                            logger.warning(
                                "Controller left connected state, waiting for recovery..."
                            )
                        if now - disconnected_since >= NXBTDaemon.GRACE_PERIOD:
                            disconnected_since = None
                            uns.nxbt_connection_lost = True
                            self._connect_failed = True
                            uns.controller_error = "Bluetooth controller disconnected."
                            logger.error("Connection lost, disconnecting controller.")
                            await nxbt_disconnect(nx, controller, uns=uns)
                            controller = None
                            ns.connected = False
                            select_backend("none")
                            ns.playing = False
                            playing_gen = None
                            ns.epoch += 1
                            ns.stop = True
                            await self.context.notify(
                                "Bluetooth controller disconnected.", alert=True
                            )
                        else:
                            await asyncio.sleep(NXBTDaemon.POLL_RATE)
                        return True
                return False

            def update_restarts():
                """Restart looping macros for watchdog expiry or encounter grace."""
                nonlocal playing_gen, watchdog_since, watchdog_seen_encounter
                nonlocal watchdog_timeout, reset_seen_encounter, reset_due
                # Restart the looping macro if a hunt makes no progress for too long
                now = time.time()
                last_encounter = getattr(uns, "last_encounter_time", None)
                if (
                    ns.loop
                    and ns.connected
                    and not ns.pause
                    and not ns.stop
                    and playing_gen is not None
                ):
                    if (
                        watchdog_since is None
                        or last_encounter != watchdog_seen_encounter
                    ):
                        watchdog_since = now
                        watchdog_seen_encounter = last_encounter
                        watchdog_timeout = NXBTDaemon.watchdog_timeout(
                            drive, getattr(uns, "encounter_log", None)
                        )
                    elif now - watchdog_since >= watchdog_timeout:
                        logger.warning("Watchdog triggered, restarting macro.")
                        playing_gen = playing.walk()
                        asyncio.create_task(
                            self.context.notify(
                                "Hunt watchdog triggered: no encounter for too long, "
                                "restarted the current macro.",
                                alert=True,
                            )
                        )
                        uns.watchdog_count = getattr(uns, "watchdog_count", 0) + 1
                        uns.watchdog_at = now
                        watchdog_since = now
                else:
                    watchdog_since = None

                # Loop the macro from the start a grace period after an encounter
                if (
                    self._encounter_reset
                    and ns.loop
                    and ns.connected
                    and not ns.pause
                    and not ns.stop
                    and not self._encounter_active
                    and playing_gen is not None
                ):
                    if last_encounter != reset_seen_encounter:
                        reset_seen_encounter = last_encounter
                        reset_due = (
                            now + NXBTDaemon.ENCOUNTER_GRACE
                            if last_encounter is not None
                            else None
                        )
                    elif reset_due is not None and now >= reset_due:
                        logger.info("Encounter grace elapsed, restarting macro.")
                        playing_gen = playing.walk()
                        reset_due = None
                else:
                    reset_seen_encounter = last_encounter
                    reset_due = None

            async def play_next():
                """Advance playback once, or dequeue a macro from the current epoch."""
                nonlocal playing, playing_gen
                if ns.connected:
                    # Keep playing current Macro
                    if playing_gen is not None:
                        try:
                            _input = next(playing_gen)
                            steps_logger.debug(f"Playing {str(_input)}")
                            try:
                                next_step = await _input.play(
                                    nx, controller, uns=uns, peer=self.context
                                )
                            except CyNXUnavailable as error:
                                if not await fallback(error.ready_at):
                                    return
                                next_step = None
                                if not error.completed:
                                    next_step = await _input.play(
                                        nx, controller, uns=uns, peer=self.context
                                    )
                            if next_step is not None:
                                playing_gen = next_step.walk()
                        except CyNXStopped:
                            ns.playing = False
                            playing_gen = None
                        except StopIteration:
                            ns.playing = False
                            playing_gen = None
                            if ns.loop:
                                tqueue.put((ns.epoch, str(playing)))
                        except Exception as error:
                            logger.exception("Macro playback failed")
                            ns.playing = False
                            ns.pause = True
                            uns.controller_error = str(error)
                            uns.controller_notice = (
                                f"Controller playback stopped: {error}"
                            )
                            playing_gen = None
                            await self.context.notify(uns.controller_notice, alert=True)
                        return
                elif playing_gen is not None:
                    ns.playing = False
                    playing_gen = None

                try:
                    epoch, _input = tqueue.get_nowait()
                    # Queued before the last stop/clear
                    if epoch != ns.epoch or not isinstance(_input, str):
                        return
                    playing = Macro(_input)
                    playing_gen = playing.walk()
                    ns.playing = True
                except Empty:
                    await asyncio.sleep(NXBTDaemon.POLL_RATE)

            async def cleanup():
                """Persist macros, disconnect NXBT, and mark its process safe to reap."""
                sync_hunt_marker(shutdown=True)
                try:
                    save_macros(drive)
                    if ns.connected:
                        await disconnect_backend()
                except Exception:
                    logger.exception("NXBT shutdown cleanup failed")
                finally:
                    # NXBT only cleans up from atexit, which a terminated daemon
                    # skips, leaving its controller and manager processes behind
                    try:
                        if bluetooth is not None:
                            bluetooth._on_exit()
                    except Exception:
                        logger.exception("NXBT process cleanup failed")
                    # Mark process safe to boom
                    self.ns.done = True
                    uns.controller_backend = "none"

            async def main_task():
                """Handle controller connection, macro playback, and shutdown."""
                nonlocal playing_gen
                Macro.bind_macro_tree(macro_tree)
                load_macros(drive)
                self._queue = tqueue
                try:
                    os.setpriority(os.PRIO_PROCESS, 0, -20)
                except PermissionError:
                    logger.warning(
                        "Failed to elevate NXBTDaemon priority. Run with sudo."
                    )
                while ns.run:
                    sync_hunt_marker()
                    if await update_connection():
                        continue
                    # Keep restart bookkeeping before stop/pause gates to reset stale timers.
                    update_restarts()
                    if ns.stop:
                        # Abort the current macro; stale queued items are dropped by epoch
                        playing_gen = None
                        ns.playing = False
                        ns.stop = False
                        continue
                    if ns.pause or not ns.connected:
                        await asyncio.sleep(NXBTDaemon.POLL_RATE)
                        continue
                    if self._encounter_active:
                        await Macro("hold c").play(nx, controller)
                        ns.pause = True
                        continue
                    await play_next()
                await cleanup()

            try:
                asyncio.run(main_task())
            finally:
                self._queue = None

        Macro.bind_macro_tree({})
        load_macros(dman.drive)
        super().__init__(dman, dman.drive)
        self.ns.done = False
        self.ns.loop = False
        self.ns.connect = False
        self.ns.disconnect = False
        self.uns.nxbt_daemon_stop = False
        self.ns.encounter_state = {"active": False, "ids": []}
        self.uns.pressed_buttons = []
        self.ns.connected = False
        self.ns.backend = "none"
        self.ns.requested_backend = "auto"
        self.ns.allow_auto_cynx = bool(
            dman.context.config.get("cynx_auto_connect", True)
        )
        self.uns.controller_backend = "none"
        self.uns.controller_error = ""
        self.uns.controller_notice = ""
        self.uns.nxbt_connection_lost = False
        self.uns.nxbt_connect_failed = False
        self.uns.watchdog_count = 0
        self.uns.watchdog_at = None
        # Ternary branches that mean the macro got lost and is recovering
        self.uns.failsafe_macros = [
            str(name).replace("-", "_")
            for name in dman.context.config.get("failsafe_macros", None) or []
        ]
        self.uns.failsafe_count = 0
        self.uns.failsafe_at = None
        self.uns.encounter_reset = bool(
            dman.context.config.get("encounter_reset", True)
        )
        self.uns.last_encounter_time = None
        self.ns.playing = False
        self.ns.pause = True
        self.ns.stop = False
        self.ns.epoch = 0
        self.loop = loop
        self.start(daemon=False)

    @property
    def operations(self):
        return {
            "queue": self.queue,
            "stop": self.stop,
            "pause": self.pause,
            "unpause": self.unpause,
            "set_loop": self.set_loop,
            "connect": self.connect,
            "disconnect": self.disconnect,
            "clear_queue": self.clear_queue,
            "define_macro": self.define_macro,
            "encounter": self.encounter,
            "status": self.status,
        }

    async def status(self):
        result = await self.worker_status()
        control = getattr(self, "_control", None) if self._queue is not None else None
        return {
            **result,
            "connected": bool(control and control.connected),
            "paused": bool(control is None or control.pause),
            "playing": bool(control and control.playing),
            "backend": control.backend if control is not None else "none",
        }

    async def initialize_control(self):
        self._queue = None
        state = self.ns.encounter_state
        self._encounter_active = bool(state["active"])
        self._encounter_ids = deque(state["ids"], maxlen=256)
        self._connect_failed = False
        self.uns.nxbt_daemon_stop = self._encounter_active
        self._apply_live_settings()

    def _apply_live_settings(self):
        config = self.context.config
        self._encounter_reset = bool(config.get("encounter_reset", True))
        self.context.failsafe_macros = [
            str(name).replace("-", "_")
            for name in config.get("failsafe_macros", None) or []
        ]
        self.uns.encounter_reset = self._encounter_reset
        self.uns.failsafe_macros = self.context.failsafe_macros

    async def configured(self, previous):
        self._apply_live_settings()
        hot = {"encounter_reset", "failsafe_macros"}
        old = self._applied_worker_settings.get("nxbt", {}) or {}
        settings = self.context.config.dict()
        new = settings.get("nxbt", {}) or {}
        old_auto = (self._applied_worker_settings.get("cynx", {}) or {}).get(
            "auto_connect"
        )
        new_auto = (settings.get("cynx", {}) or {}).get("auto_connect")
        return {
            "restart_required": {k: v for k, v in old.items() if k not in hot}
            != {k: v for k, v in new.items() if k not in hot}
            or old_auto != new_auto
        }

    def worker_arguments(self):
        self.ns.connected = False
        self.ns.backend = "none"
        self.ns.playing = False
        self.ns.pause = True
        self.ns.stop = False
        self.ns.loop = False
        self.ns.connect = False
        self.ns.disconnect = False
        self.ns.epoch += 1
        self.uns.controller_backend = "none"
        old = self._applied_worker_settings.get("cynx", {}) or {}
        new = self.context.config.dict().get("cynx", {}) or {}
        if old.get("auto_connect") != new.get("auto_connect"):
            self.ns.allow_auto_cynx = bool(
                self.context.config.get("cynx_auto_connect", True)
            )
        return self._args

    async def restart_worker(self):
        result = await super().restart_worker()
        desired = self.context.config.dict().get("cynx", {}) or {}
        applied = dict(self._applied_worker_settings.get("cynx", {}) or {})
        if "auto_connect" in desired:
            applied["auto_connect"] = desired["auto_connect"]
        else:
            applied.pop("auto_connect", None)
        self._applied_worker_settings["cynx"] = applied
        pending = (await self.configured(self.context.config.dict()))[
            "restart_required"
        ]
        self.ns.configuration_pending = pending
        if not pending:
            self.ns.config_revision = getattr(self.ns, "desired_revision", 0)
        return {**result, "restart_required": pending}

    async def _ready_control(self):
        if self._queue is None or self._worker_restarting or self._worker.done():
            raise DaemonUnavailable("Controller worker is not ready.")
        return self._control

    async def queue(self, macro):
        state = await self._ready_control()
        if not isinstance(macro, str):
            raise ValueError("Macro must be text.")
        self._queue.put((state.epoch, macro))

    async def define_macro(self, name, macro):
        await self._ready_control()
        if not isinstance(name, str) or not isinstance(macro, str):
            raise ValueError("Macro name and definition must be text.")
        key = name.lower()
        previous = Macro._macro_tree.get(key)
        Macro._macro_tree[key] = macro
        try:
            save_macros(self.context.drive)
        except BaseException:
            if previous is None:
                Macro._macro_tree.pop(key, None)
            else:
                Macro._macro_tree[key] = previous
            raise

    async def encounter(self, event_id, active):
        await self._ready_control()
        if not isinstance(event_id, str) or not isinstance(active, bool):
            raise ValueError("Invalid encounter event.")
        if event_id not in self._encounter_ids:
            self._encounter_ids.append(event_id)
            self._encounter_active = active
            self.ns.encounter_state = {
                "active": active,
                "ids": list(self._encounter_ids),
            }
            self.uns.nxbt_daemon_stop = active
        return {"active": self._encounter_active}

    async def stop(self):
        state = await self._ready_control()
        state.epoch += 1
        state.stop = True
        state.pause = True
        state.loop = False
        try:
            await cynx_request(self.context, "stop", timeout=10)
        except (CyNXError, OSError):
            logger.debug("CyNX stop unavailable", exc_info=True)

    async def unpause(self):
        state = await self._ready_control()
        state.pause = False
        self._encounter_active = False
        self.ns.encounter_state = {"active": False, "ids": list(self._encounter_ids)}
        self.uns.nxbt_daemon_stop = False

    async def pause(self):
        state = await self._ready_control()
        state.pause = True

    async def set_loop(self, *, loop=True):
        state = await self._ready_control()
        state.loop = loop
        if loop:
            state.pause = True

    async def connect(self, backend=None):
        """Request a controller connection and wait for its result."""
        state = await self._ready_control()
        if backend is not None and backend not in ("cynx", "nxbt"):
            raise ValueError("Unknown controller backend.")
        if state.connected:
            if backend is None or state.backend == backend:
                return True
            await self.stop()
            if not await self.disconnect():
                return False
        state.requested_backend = backend or "auto"
        state.allow_auto_cynx = backend != "nxbt"
        state.connect = True
        self.uns.nxbt_connect_failed = False
        self.uns.nxbt_connection_lost = False
        self._connect_failed = False

        try:
            async with asyncio.timeout(30):
                while not (state.connected or self._connect_failed):
                    await asyncio.sleep(5)
        except TimeoutError:
            state.connect = False
            return False
        except asyncio.CancelledError:
            state.connect = False
            raise
        return state.connected

    async def disconnect(self, backend=None):
        """Request a controller disconnection and wait for completion."""
        state = await self._ready_control()
        if backend == "cynx" and state.backend != "cynx":
            try:
                await cynx_request(self.context, "disconnect", timeout=20)
                return True
            except (OSError, CyNXError):
                return False
        if backend == "nxbt" and state.backend != "nxbt":
            return True
        state.allow_auto_cynx = False
        await self.stop()
        if state.backend != "cynx" or not state.connected:
            try:
                await cynx_request(self.context, "disconnect", timeout=20)
            except (OSError, CyNXError):
                pass
        state.disconnect = True
        try:
            async with asyncio.timeout(45):
                while state.connected:
                    await asyncio.sleep(1)
        except TimeoutError:
            state.disconnect = False
            return False
        except asyncio.CancelledError:
            state.disconnect = False
            raise
        return True

    @property
    def connected(self):
        """Return whether the worker reports an active controller connection."""
        return self.ns.connected

    @property
    def backend(self):
        """Return the active transport without exposing NXBT-specific internals."""
        return self.ns.backend

    async def clear_queue(self):
        """Stop playback, wait for the queue to clear, and resume the daemon."""
        state = await self._ready_control()
        await self.stop()
        try:
            async with asyncio.timeout(30):
                while state.stop:
                    await asyncio.sleep(1)
        except TimeoutError:
            return False
        await self.unpause()
        return True
