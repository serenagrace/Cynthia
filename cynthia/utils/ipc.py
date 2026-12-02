"""Bounded asynchronous control messages over private local sockets."""

import asyncio
import base64
import json
import logging
import time
import uuid
from contextlib import suppress

from cynthia.utils.log import redact_text

logger = logging.getLogger(__name__)
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_REQUESTS = 16
MAX_SECONDS = 300
VERSION = 1
VERSIONED_PREFIX = "__cynthia_versioned__."


class IPCError(Exception):
    """A rejected, failed, or unavailable daemon request."""


class DaemonUnavailable(IPCError):
    """The peer cannot currently accept requests."""


class DaemonTimeout(TimeoutError, IPCError):
    """The request deadline expired; execution may already have occurred."""


class DaemonOperationError(IPCError):
    """The peer rejected or failed an operation."""

    def __init__(self, message, *, code="operation_failed"):
        super().__init__(message)
        self.code = code


class DaemonIncompatible(DaemonOperationError):
    """The peer does not provide the requested operation version."""


def _encode(value):
    if isinstance(value, bytes):
        return {"__ipc_bytes__": base64.b64encode(value).decode("ascii")}
    raise TypeError(f"Unsupported IPC value: {type(value).__name__}")


def _decode(value):
    if set(value) == {"__ipc_bytes__"}:
        return base64.b64decode(value["__ipc_bytes__"], validate=True)
    return value


async def send(writer, message):
    """Write one size-limited JSON frame, encoding byte values as base64."""
    data = json.dumps(message, default=_encode, allow_nan=False).encode() + b"\n"
    if len(data) > MAX_MESSAGE_BYTES:
        raise DaemonOperationError("IPC message exceeds the size limit.")
    writer.write(data)
    await writer.drain()


async def receive(reader):
    """Read one JSON object or raise an IPC error for invalid or closed input."""
    try:
        data = await reader.readuntil(b"\n")
        if len(data) > MAX_MESSAGE_BYTES:
            raise ValueError("Message too large")
        value = json.loads(data, object_hook=_decode)
        if not isinstance(value, dict):
            raise ValueError("Expected an object")
        return value
    except (ValueError, asyncio.LimitOverrunError) as exc:
        raise DaemonOperationError("Invalid IPC message.") from exc
    except asyncio.IncompleteReadError as exc:
        raise DaemonUnavailable("Daemon connection closed.") from exc


async def close_writer(writer):
    """Close a connection without waiting indefinitely for its transport."""
    writer.close()
    with suppress(Exception):
        async with asyncio.timeout(0.5):
            await writer.wait_closed()


class Client:
    """Resolve stable endpoints locally and fail fast after peer failures."""

    def __init__(self, endpoints, *, backoff=2, max_requests=MAX_REQUESTS):
        self.endpoints = dict(endpoints)
        self.backoff = backoff
        self.max_requests = max_requests
        self._active = {}
        self._retry_at = {}
        self._probing = set()

    async def request_versioned(
        self, peer, operation, version, /, *, timeout=10, **arguments
    ):
        """Request one exact operation version without falling back to an old server."""
        if type(version) is not int or version < 1:
            raise ValueError("Operation version must be a positive integer.")
        return await self.request(
            peer,
            f"{VERSIONED_PREFIX}{version}.{operation}",
            timeout=timeout,
            **arguments,
        )

    async def request(self, peer, operation, *, timeout=10, **arguments):
        """Send an operation once; a timeout leaves its outcome uncertain."""
        path = self.endpoints.get(peer)
        if path is None:
            raise DaemonUnavailable(f"Daemon {peer} is not registered.")
        if time.monotonic() < self._retry_at.get(peer, 0):
            raise DaemonUnavailable(f"Daemon {peer} is temporarily unavailable.")
        count = self._active.get(peer, 0)
        if count >= self.max_requests:
            raise DaemonUnavailable(f"Daemon {peer} request capacity is exhausted.")
        # After a failure only one caller may probe the peer.
        if peer in self._probing:
            raise DaemonUnavailable(f"Daemon {peer} recovery probe is pending.")
        if not 0 < timeout <= MAX_SECONDS:
            raise ValueError(f"IPC timeout must be between 0 and {MAX_SECONDS}.")
        self._active[peer] = count + 1
        probing = peer in self._retry_at
        if probing:
            self._probing.add(peer)
        writer = None
        request_id = uuid.uuid4().hex
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_unix_connection(
                    path, limit=MAX_MESSAGE_BYTES
                )
                request = {
                    "version": VERSION,
                    "id": request_id,
                    "operation": operation,
                    "arguments": arguments,
                    "timeout": timeout,
                }
                await send(writer, request)
                reply = await receive(reader)
                if (
                    reply.get("id") != request_id
                    or reply.get("version") != VERSION
                    or not isinstance(reply.get("instance"), str)
                    or not isinstance(reply.get("ok"), bool)
                ):
                    self._retry_at[peer] = time.monotonic() + self.backoff
                    raise DaemonOperationError("Invalid daemon response.")
                self._retry_at.pop(peer, None)
                if not reply["ok"]:
                    code = reply.get("code", "operation_failed")
                    error_type = (
                        DaemonIncompatible
                        if code == "incompatible"
                        else DaemonOperationError
                    )
                    raise error_type(reply.get("error", "Operation failed."), code=code)
                return reply.get("result")
        except TimeoutError as exc:
            self._retry_at[peer] = time.monotonic() + self.backoff
            raise DaemonTimeout(
                f"Daemon {peer} did not finish {operation} before the deadline; "
                "the outcome may be uncertain."
            ) from exc
        except (OSError, DaemonUnavailable) as exc:
            self._retry_at[peer] = time.monotonic() + self.backoff
            raise DaemonUnavailable(f"Daemon {peer} is unavailable.") from exc
        finally:
            self._active[peer] -= 1
            if probing:
                self._probing.discard(peer)
            if writer is not None:
                await close_writer(writer)


class Server:
    """Dispatch an explicit operation registry; never execute arbitrary attributes."""

    def __init__(
        self, path, operations, *, max_requests=MAX_REQUESTS, operation_versions=None
    ):
        self.path = path
        self.operations = dict(operations)
        if any(name.startswith(VERSIONED_PREFIX) for name in self.operations):
            raise ValueError("The versioned operation namespace is reserved.")
        self.operation_versions = dict(operation_versions or {})
        if any(
            name not in self.operations or type(version) is not int or version < 1
            for name, version in self.operation_versions.items()
        ):
            raise ValueError("Operation versions must name registered operations.")
        self.max_requests = max_requests
        self.instance = uuid.uuid4().hex
        self._tasks = set()
        self._server = None

    async def start(self):
        """Listen on the private Unix socket for registered operations."""
        self._server = await asyncio.start_unix_server(
            self._handle, path=self.path, limit=MAX_MESSAGE_BYTES
        )
        # The containing runtime directory is private as well.
        import os

        os.chmod(self.path, 0o600)

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        if len(self._tasks) >= self.max_requests:
            await close_writer(writer)
            return
        self._tasks.add(task)
        request_id = None
        try:
            async with asyncio.timeout(5):
                request = await receive(reader)
            request_id = request.get("id")
            operation = request.get("operation")
            arguments = request.get("arguments")
            budget = request.get("timeout", 10)
            if (
                request.get("version") != VERSION
                or not isinstance(request_id, str)
                or not isinstance(operation, str)
                or not isinstance(arguments, dict)
                or not isinstance(budget, (int, float))
                or not 0 < budget <= MAX_SECONDS
            ):
                raise DaemonOperationError("Invalid daemon request.")
            if operation.startswith(VERSIONED_PREFIX):
                version_text, separator, operation = operation.removeprefix(
                    VERSIONED_PREFIX
                ).partition(".")
                if (
                    not separator
                    or not version_text.isascii()
                    or not version_text.isdecimal()
                    or int(version_text) != self.operation_versions.get(operation)
                ):
                    raise DaemonIncompatible(
                        f"Unsupported version for operation {operation}."
                    )
            handler = self.operations.get(operation)
            if handler is None:
                raise DaemonOperationError(f"Unsupported operation: {operation}.")
            async with asyncio.timeout(budget):
                result = await self._dispatch(reader, handler, arguments)
                await send(
                    writer,
                    {
                        "version": VERSION,
                        "id": request_id,
                        "instance": self.instance,
                        "ok": True,
                        "result": result,
                    },
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not isinstance(exc, (IPCError, TimeoutError, OSError)):
                logger.exception("Daemon operation failed.")
            with suppress(Exception):
                async with asyncio.timeout(1):
                    await send(
                        writer,
                        {
                            "version": VERSION,
                            "id": request_id,
                            "instance": self.instance,
                            "ok": False,
                            "code": (
                                "incompatible"
                                if isinstance(exc, DaemonIncompatible)
                                else (
                                    "unavailable"
                                    if isinstance(exc, DaemonUnavailable)
                                    else "operation_failed"
                                )
                            ),
                            "error": (
                                redact_text(str(exc))
                                if isinstance(exc, IPCError)
                                else f"{type(exc).__name__}: daemon operation failed."
                            ),
                        },
                    )
        finally:
            self._tasks.discard(task)
            await close_writer(writer)

    async def _dispatch(self, reader, handler, arguments):
        operation = asyncio.create_task(handler(**arguments))
        disconnected = asyncio.create_task(reader.read(1))
        try:
            done, _ = await asyncio.wait(
                (operation, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if operation not in done:
                raise DaemonUnavailable("Request connection closed.")
            return await operation
        finally:
            operation.cancel()
            disconnected.cancel()
            await asyncio.gather(operation, disconnected, return_exceptions=True)

    async def close(self):
        """Stop accepting requests and cancel active operations."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
