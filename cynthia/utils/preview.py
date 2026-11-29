"""Read bounded CV previews and release child-owned attachment artifacts."""

import asyncio
import io
import logging
import os
import re
import stat
from contextlib import asynccontextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PREVIEW_BYTES = 32 * 1024 * 1024
TOKEN = re.compile(r"[0-9a-f]{32}")


def _directory_descriptor(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _artifact_bytes(dman, artifact):
    token = artifact.get("id")
    if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
        raise ValueError("Invalid CV preview artifact ID.")
    runtime = Path(dman.endpoints["CVDaemon"]).parent
    expected = runtime / "cv-previews" / f"{token}.png"
    path = artifact.get("path")
    if not isinstance(path, str) or not runtime.is_absolute() or path != str(expected):
        raise ValueError("Invalid CV preview artifact path.")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    runtime_fd = _directory_descriptor(runtime)
    try:
        directory_fd = os.open("cv-previews", directory_flags, dir_fd=runtime_fd)
        try:
            descriptor = os.open(
                f"{token}.png",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            with os.fdopen(descriptor, "rb") as source:
                info = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or not 0 < info.st_size <= MAX_PREVIEW_BYTES
                ):
                    raise ValueError("Invalid CV preview artifact size or type.")
                return source.read(MAX_PREVIEW_BYTES + 1)
        finally:
            os.close(directory_fd)
    finally:
        os.close(runtime_fd)


@asynccontextmanager
async def preview_file(dman, preview):
    """Yield a PNG stream; always release an artifact after use or failure."""
    artifact = preview.get("artifact")
    stream = None
    try:
        if artifact is not None:
            if not isinstance(artifact, dict):
                raise ValueError("Invalid CV preview artifact.")
            data = await asyncio.to_thread(_artifact_bytes, dman, artifact)
        else:
            data = preview.get("png")
        if (
            not isinstance(data, bytes)
            or not data.startswith(PNG_SIGNATURE)
            or len(data) > MAX_PREVIEW_BYTES
        ):
            raise ValueError("Invalid CV preview PNG.")
        stream = io.BytesIO(data)
        yield stream
    finally:
        if stream is not None:
            stream.close()
        token = artifact.get("id") if isinstance(artifact, dict) else None
        if isinstance(token, str) and TOKEN.fullmatch(token):
            try:
                await dman.request(
                    "CVDaemon", "release_preview", artifact_id=token, timeout=2
                )
            except Exception:
                logger.warning("Could not release CV preview artifact.")
