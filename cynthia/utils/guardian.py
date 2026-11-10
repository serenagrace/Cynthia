"""Bounded event-loop IPC with the optional independent guardian."""

import asyncio
import json
import logging
import time

logger = logging.getLogger(__name__)
MAX_MESSAGE = 1024 * 1024
REQUEST_SECONDS = 2
HEARTBEAT_ALERT_SECONDS = 10


class GuardianError(Exception):
    """A guardian request was not acknowledged; its outcome may be unknown."""


class GuardianBusyError(GuardianError):
    """Guardian explicitly refused the request without committing it."""


class Guardian:
    """Send bounded requests without replaying uncertain lifecycle intents."""

    def __init__(self, path):
        self.path = path
        self._intent_lock = asyncio.Lock()
        self._intent_attempted = False

    async def request(self, message):
        """Send one request and distinguish explicit busy from unknown outcome."""
        writer = None
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                reader, writer = await asyncio.open_unix_connection(
                    self.path, limit=MAX_MESSAGE + 1
                )
                payload = json.dumps(message, allow_nan=False).encode() + b"\n"
                if len(payload) > MAX_MESSAGE:
                    raise ValueError("Guardian request too large")
                writer.write(payload)
                await writer.drain()
                reply = await reader.readline()
                if len(reply) > MAX_MESSAGE or not reply.endswith(b"\n"):
                    raise ValueError("Invalid guardian reply")
                result = json.loads(reply)
                if (
                    isinstance(result, dict)
                    and result.get("ok") is False
                    and result.get("error") == "busy"
                ):
                    raise GuardianBusyError("Guardian is busy")
                if not isinstance(result, dict) or result.get("ok") is not True:
                    raise ValueError("Guardian did not acknowledge request")
                return result
        except (OSError, TimeoutError, ValueError, UnicodeError) as exc:
            raise GuardianError("Guardian request was not acknowledged") from exc
        finally:
            if writer is not None:
                writer.close()

    async def intent(self, action, force=False):
        """Commit at most one lifecycle intent, except an explicit busy refusal."""
        async with self._intent_lock:
            if self._intent_attempted:
                raise GuardianError("A lifecycle request was already attempted")
            # A lost reply can mean the guardian already committed the intent.
            self._intent_attempted = True
            try:
                await self.request({"type": "intent", "action": action, "force": force})
            except GuardianBusyError:
                self._intent_attempted = False
                raise


def heartbeat(dman):
    """Read only local or lock-free shared state; unknown health stays unknown."""
    data = {
        "type": "heartbeat",
        "frame_age_seconds": None,
        "capture_frozen": None,
        "capture_no_signal": None,
    }
    try:
        timestamp = dman.ring.last_time_ns
        now = time.time_ns()
        if isinstance(timestamp, int) and 0 < timestamp <= now:
            data["frame_age_seconds"] = (now - timestamp) / 1e9
    except (AttributeError, ValueError, TypeError):
        pass
    try:
        watch = dman.freeze_watch
        data["capture_frozen"] = watch.frozen_at is not None
    except AttributeError:
        pass
    no_signal = getattr(dman, "guardian_capture_no_signal", None)
    if type(no_signal) is bool:
        data["capture_no_signal"] = no_signal
    failures = getattr(dman, "guardian_failures", None)
    if type(failures) is list:
        data["daemon_failures"] = [
            {
                key: failure[key]
                for key in ("incident_id", "daemon", "reason", "exhausted")
            }
            for failure in failures
            if type(failure) is dict
            and all(
                type(failure.get(key)) is str
                for key in ("incident_id", "daemon", "reason")
            )
            and failure.get("exhausted") is True
        ]
    return data


async def publish_heartbeats(
    guardian, dman, deliver_notice=None, *, clock=time.monotonic
):
    """Publish health and acknowledge incident notices only after delivery."""
    delivered = set()
    acknowledged = set()
    pending = {}
    failed_since = None
    outage_alerted = False
    status_task = None
    next_status_attempt = 0

    async def report_status(recovered):
        nonlocal outage_alerted, next_status_attempt
        message = (
            "Guardian heartbeats are acknowledged again."
            if recovered
            else "Guardian heartbeats have not been acknowledged for 10 seconds; "
            "independent supervision is not confirmed."
        )
        try:
            async with asyncio.timeout(10):
                await deliver_notice(message)
        except Exception:
            logger.warning("Could not deliver guardian status alert.", exc_info=True)
            next_status_attempt = clock() + HEARTBEAT_ALERT_SECONDS
        else:
            outage_alerted = not recovered
            next_status_attempt = 0

    async def deliver(notice_id, text):
        try:
            if notice_id not in delivered:
                try:
                    async with asyncio.timeout(10):
                        await deliver_notice(text)
                except Exception:
                    logger.warning("Could not deliver guardian notice.", exc_info=True)
                    return
                delivered.add(notice_id)
            try:
                await guardian.request({"type": "ack_notice", "id": notice_id})
            except GuardianError:
                logger.warning("Guardian notice acknowledgment failed.")
            else:
                acknowledged.add(notice_id)
        finally:
            pending.pop(notice_id, None)

    try:
        while True:
            try:
                reply = await guardian.request(heartbeat(dman))
            except GuardianError:
                logger.warning("Guardian heartbeat was not acknowledged.")
                if failed_since is None:
                    failed_since = clock()
            else:
                failed_since = None
                notices = reply.get("notices") if isinstance(reply, dict) else None
                if deliver_notice is not None and isinstance(notices, list):
                    for notice in notices:
                        if not isinstance(notice, dict):
                            continue
                        notice_id, text = notice.get("id"), notice.get("text")
                        if (
                            not isinstance(notice_id, str)
                            or not notice_id
                            or not isinstance(text, str)
                            or not text
                            or notice_id in pending
                            or notice_id in acknowledged
                            or len(pending) >= 16
                        ):
                            continue
                        pending[notice_id] = asyncio.create_task(
                            deliver(notice_id, text)
                        )
            now = clock()
            if (
                deliver_notice is not None
                and (status_task is None or status_task.done())
                and now >= next_status_attempt
            ):
                if failed_since is not None:
                    if (
                        not outage_alerted
                        and now - failed_since >= HEARTBEAT_ALERT_SECONDS
                    ):
                        status_task = asyncio.create_task(report_status(False))
                elif outage_alerted:
                    status_task = asyncio.create_task(report_status(True))
            await asyncio.sleep(1)
    finally:
        tasks = list(pending.values())
        if status_task is not None:
            tasks.append(status_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
