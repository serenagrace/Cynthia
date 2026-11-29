"""Private, expiring speech and memory exports; never arbitrary file exports."""

import re
import shutil
import time
from pathlib import Path
from uuid import uuid4

FOLDER = ".cynthia-llm-audio"
LIFETIME = 600
MAX_ARTIFACTS = 8
TOKEN = re.compile(r"^[0-9a-f]{32}$")


class AudioArtifacts:
    def __init__(self):
        self.base = Path.cwd() / FOLDER
        self.folder = self.base / uuid4().hex
        self.pending = {}

    def reserve(self, extension="wav"):
        from .voice import VoiceError

        self.prune()
        if extension not in {"wav", "json"}:
            raise ValueError("Unsupported generated artifact type.")
        if len(self.pending) >= MAX_ARTIFACTS:
            raise VoiceError("Too many generated attachments are awaiting upload.")
        if self.base.is_symlink():
            raise VoiceError("Speech attachment directory must not be a symlink.")
        self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.base.chmod(0o700)
        self.folder.chmod(0o700)
        token = uuid4().hex
        path = self.folder / f"{token}.{extension}"
        self.pending[token] = (path, time.monotonic() + LIFETIME)
        return {"id": token, "path": str(path)}

    def release(self, artifact_id):
        entry = self.pending.pop(artifact_id, None)
        if entry is None:
            return False
        entry[0].unlink(missing_ok=True)
        if not self.pending:
            try:
                self.folder.rmdir()
            except OSError:
                pass
        return True

    def prune(self):
        now = time.monotonic()
        for token, (_, expires) in list(self.pending.items()):
            if now > expires:
                self.release(token)
        if not self.base.exists() or self.base.is_symlink():
            return
        for folder in self.base.iterdir():
            if (
                folder != self.folder
                and TOKEN.fullmatch(folder.name)
                and folder.is_dir()
                and not folder.is_symlink()
                and time.time() - folder.stat().st_mtime > LIFETIME
            ):
                shutil.rmtree(folder)

    def close(self):
        for token in list(self.pending):
            self.release(token)
        if self.folder.exists():
            self.folder.rmdir()
        try:
            self.base.rmdir()
        except OSError:
            pass
