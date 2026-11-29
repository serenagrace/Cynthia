"""Discover CyNX, monitor its heartbeat, and own its two network channels."""

import asyncio
import contextlib
import logging
import time
from collections import deque
from types import SimpleNamespace

from cynthia.utils.cynx import (
    CyNXClient,
    CyNXError,
    CyNXRejected,
    CyNXStopped,
    CyNXUnavailable,
)
from cynthia.utils.embeds import error_embed
from cynthia.utils.log import setup_logging
from cynthia.utils.nxbt_utils import shows_change_grip_order

from .daemon import Daemon

logger = logging.getLogger(__name__)


async def run_client(ns, uns, settings, passphrase, *, bridge, notify=None):
    """Keep socket ownership in one process while servicing playback IPC."""
    jobs = {}
    want_connected = bool(getattr(ns, "want_connected", False))
    seen_errors = deque(maxlen=256)
    recent_alerts = deque(maxlen=64)

    def relay_errors(state):
        if notify is None:
            return
        for error in state.get("errors", []):
            if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                continue
            key = (state.get("boot_id"), error.get("id"))
            if key in seen_errors:
                continue
            seen_errors.append(key)
            message = error["message"]
            if passphrase:
                message = message.replace(passphrase, "[redacted]")
            logger.error("CyNX: %s", message)
            now = time.monotonic()
            if any(
                previous == message and now - sent_at < 60
                for previous, sent_at in recent_alerts
            ):
                continue
            recent_alerts.append((message, now))
            embed = error_embed(message[:1500], title="CyNX Controller Error")
            embed.set_footer(text="Use /cynx status for controller details.")
            asyncio.create_task(notify(embed.to_dict(), alert=True))

    def publish(state):
        relay_errors(state)
        connected = bool(
            state.get("network_connected") and state.get("switch_connected")
        )
        if connected and not getattr(uns, "cynx_switch_connected", False):
            uns.cynx_connect_count = getattr(uns, "cynx_connect_count", 0) + 1
        uns.cynx_status = state
        uns.cynx_network_connected = state.get("network_connected", False)
        uns.cynx_switch_connected = connected
        uns.cynx_reconnecting = state.get("reconnecting", False)
        uns.cynx_fallback_ready_at = state.get("fallback_ready_at", 0)
        uns.cynx_error = state.get("error", "")
        ns.available = bool(state.get("network_connected"))

    client = CyNXClient(settings, passphrase=passphrase, publish=publish)

    async def handle(item, job_key):
        nonlocal want_connected
        jobs[job_key] = asyncio.current_task()
        command = item["command"]
        try:
            if command == "step":
                result = await client.play_step(item["step"], item["duration"])
            else:
                if command == "disconnect":
                    want_connected = ns.want_connected = False
                if not client.ready:
                    raise CyNXUnavailable(
                        "CyNX is not connected.",
                        ready_at=client.fallback_ready_at,
                    )
                fields = {}
                if command in ("disconnect", "release") and shows_change_grip_order(
                    uns
                ):
                    fields["skip_cleanup"] = True
                result = await client.command(command, **fields)
                if command == "connect":
                    want_connected = ns.want_connected = True
            response = {"ok": True, "result": result}
        except CyNXUnavailable as error:
            response = {
                "ok": False,
                "kind": "unavailable",
                "error": str(error),
                "completed": error.completed,
                "ready_at": error.ready_at,
            }
        except CyNXStopped as error:
            response = {"ok": False, "kind": "stopped", "error": str(error)}
        except (OSError, CyNXError, ValueError) as error:
            if command == "step" and client.ready:
                with contextlib.suppress(OSError, CyNXError):
                    await client.command("stop")
            response = {"ok": False, "kind": "error", "error": str(error)}
        except asyncio.CancelledError:
            if command == "step" and ns.run:
                client.mark_lost("Controller request was cancelled.")
                await client.close()
            raise
        except Exception as error:
            logger.exception("CyNX request failed")
            response = {"ok": False, "kind": "error", "error": str(error)}
        finally:
            jobs.pop(job_key, None)
        return response

    async def maintain():
        while ns.run:
            generation = client.generation
            try:
                if not client.ready:
                    if client.session and not client.abandoned:
                        await client.recover()
                    else:
                        if (
                            client.active_step
                            or time.monotonic() < client.fallback_ready_at
                        ):
                            await asyncio.sleep(0.1)
                            continue
                        await client.find()
                state = await client.command("status")
                if (
                    state.get("recovering")
                    or state.get("connection_state") == "reconnecting"
                ):
                    client.mark_lost("CyNX reported an interrupted network session.")
                    await client.recover()
                    continue
                backend = getattr(uns, "controller_backend", "none")
                if (
                    want_connected
                    and not state.get("spoofing")
                    and backend in ("none", "cynx")
                ):
                    await client.command("connect")
                await asyncio.sleep(settings.get("cynx_heartbeat_interval", 1.0))
            except CyNXUnavailable as error:
                logger.debug("%s", error)
                await asyncio.sleep(settings.get("cynx_discovery_interval", 2.0))
            except CyNXRejected as error:
                uns.cynx_error = str(error)
                logger.debug("CyNX command could not complete: %s", error)
                await asyncio.sleep(settings.get("cynx_discovery_interval", 2.0))
            except (OSError, CyNXError, ValueError) as error:
                if generation != client.generation and client.ready:
                    continue
                if client.session and not client.abandoned:
                    client.mark_lost(error)
                    with contextlib.suppress(CyNXUnavailable):
                        await client.recover()
                else:
                    publish(
                        {
                            "network_connected": False,
                            "reconnecting": False,
                            "error": str(error),
                            "fallback_ready_at": client.fallback_ready_at,
                        }
                    )
                await asyncio.sleep(settings.get("cynx_discovery_interval", 2.0))

    bridge.loop = asyncio.get_running_loop()
    bridge.handle = handle
    heartbeat = asyncio.create_task(maintain())
    try:
        while ns.run:
            if heartbeat.done():
                heartbeat.result()
            await asyncio.sleep(0.025)
    finally:
        heartbeat.cancel()
        pending = list(jobs.values())
        for job in pending:
            job.cancel()
        await asyncio.gather(heartbeat, *pending, return_exceptions=True)
        if client.ready:
            with contextlib.suppress(OSError, CyNXError):
                fields = {}
                if shows_change_grip_order(uns):
                    fields["skip_cleanup"] = True
                await client.command("release", **fields)
        await client.close()
        publish({"network_connected": False, "reconnecting": False, "error": ""})
        ns.done = True
        bridge.loop = None


class CyNXDaemon(Daemon):
    """Expose checked Pi commands while a child process handles discovery."""

    IPC_SERVICE = True
    WORKER_IPC = True
    CONFIG_SECTION = "cynx"

    @staticmethod
    def settings(config):
        return {
            "cynx_" + key: config.get("cynx_" + key, default)
            for key, default in {
                "enabled": True,
                "auto_connect": True,
                "command_port": 3140,
                "macro_port": 3141,
                "discovery_timeout": 1.0,
                "discovery_interval": 2.0,
                "heartbeat_interval": 1.0,
            }.items()
        }

    def __init__(self, dman):
        settings = self.settings(dman.context.config)
        passphrase = dman.context.env.get("CYNX_PASSPHRASE", "") or ""
        super().__init__(dman, settings, passphrase)
        self.ns.available = False
        self.ns.done = False
        self.ns.want_connected = bool(settings.get("cynx_auto_connect", True))
        self.uns.cynx_connect_count = 0
        self.uns.cynx_network_connected = False
        self.uns.cynx_switch_connected = False
        self.uns.cynx_reconnecting = False
        self.uns.cynx_fallback_ready_at = 0
        self.uns.cynx_status = {}
        self.uns.cynx_error = ""
        self.start()

    def worker_arguments(self):
        settings = self.settings(self.context.config)
        old = self._applied_worker_settings.get("cynx", {}) or {}
        current = self.context.config.dict().get("cynx", {}) or {}
        if old.get("auto_connect") != current.get("auto_connect"):
            self.ns.want_connected = bool(settings["cynx_auto_connect"])
        return settings, self._args[1]

    async def restart_worker(self):
        result = await super().restart_worker()
        desired = self.context.config.dict().get("cynx", {}) or {}
        applied = dict(self._applied_worker_settings.get("cynx", {}) or {})
        for key in (
            name.removeprefix("cynx_") for name in self.settings(self.context.config)
        ):
            if key in desired:
                applied[key] = desired[key]
            else:
                applied.pop(key, None)
        self._applied_worker_settings["cynx"] = applied
        pending = applied != desired
        self.ns.configuration_pending = pending
        if not pending:
            self.ns.config_revision = getattr(self.ns, "desired_revision", 0)
        return {**result, "restart_required": pending}

    def loop(self, ns, uns, settings, passphrase):
        setup_logging()
        self._bridge = SimpleNamespace(loop=None, handle=None)
        if not settings.get("cynx_enabled", True):
            while ns.run:
                time.sleep(0.1)
            ns.done = True
            return
        asyncio.run(
            run_client(
                ns,
                uns,
                settings,
                passphrase,
                bridge=self._bridge,
                notify=self.context.notify,
            )
        )

    @property
    def operations(self):
        return {"command": self.command, "status": self.status}

    async def status(self):
        return {
            **await self.worker_status(),
            "connected": bool(self.ns.available),
            "reconnecting": bool(self.uns.cynx_reconnecting),
        }

    async def command(self, command, step=None, duration=None):
        if command not in {
            "step",
            "connect",
            "disconnect",
            "status",
            "stop",
            "release",
            "reboot",
            "restart",
        }:
            raise ValueError("Unsupported CyNX command.")
        bridge = getattr(self, "_bridge", None)
        if bridge is None or bridge.loop is None:
            return {"ok": False, "kind": "unavailable", "error": "CyNX is unavailable."}
        item = {"command": command, "step": step, "duration": duration}
        future = asyncio.run_coroutine_threadsafe(
            bridge.handle(item, object()), bridge.loop
        )
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            future.cancel()
            raise
