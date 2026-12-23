"""Persist intentional process suspensions in the working directory."""

import json
import os
import re
import stat
import tempfile
from pathlib import Path

NAME = re.compile(r"[a-z][a-z0-9_-]*\Z")


class ProcessState:
    """Keep process intent separate from configured defaults and failures."""

    def __init__(self, path):
        self.path = Path(path)
        self.stopped = set()
        self.restore = {}
        self._load()

    def _load(self):
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("Invalid process state file.")
            with os.fdopen(descriptor, encoding="utf-8") as file:
                descriptor = None
                data = json.load(file)
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or not isinstance(data.get("stopped"), list)
            or not isinstance(data.get("restore"), dict)
        ):
            raise ValueError("Invalid process state file.")
        stopped, restore = data["stopped"], data["restore"]
        if any(
            not isinstance(name, str) or not NAME.fullmatch(name) for name in stopped
        ) or any(
            not isinstance(name, str)
            or not NAME.fullmatch(name)
            or not isinstance(values, list)
            or any(
                not isinstance(value, str) or not NAME.fullmatch(value)
                for value in values
            )
            for name, values in restore.items()
        ):
            raise ValueError("Invalid process state file.")
        self.stopped = set(stopped)
        self.restore = {name: list(values) for name, values in restore.items()}

    def save(self):
        if self.path.is_symlink():
            raise OSError("Process state file must not be a symlink.")
        data = {
            "version": 1,
            "stopped": sorted(self.stopped),
            "restore": self.restore,
        }
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(data, file, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            temporary = None
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                os.unlink(temporary)

    def reset(self):
        previous_stopped, previous_restore = self.stopped, self.restore
        self.stopped, self.restore = set(), {}
        try:
            self.save()
        except Exception:
            self.stopped, self.restore = previous_stopped, previous_restore
            raise
