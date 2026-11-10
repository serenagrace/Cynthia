"""Atomic replacement of existing local configuration files."""

import os
import shutil
import tempfile
from pathlib import Path


def atomic_write(filename, writer):
    """Write beside the existing target, preserving its ownership and mode."""
    target = Path(filename).resolve(strict=True)
    original = target.stat()
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        current = os.fstat(fd)
        if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
            os.fchown(fd, original.st_uid, original.st_gid)
        shutil.copystat(target, temporary)
        with os.fdopen(fd, "w") as file:
            fd = None
            writer(file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, target)
        temporary = None
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if fd is not None:
            os.close(fd)
        if temporary is not None:
            os.unlink(temporary)
