import asyncio
import io
import multiprocessing
import os
import threading
import time
from types import SimpleNamespace

import pytest

from cynthia.daemons.audio import AudioDaemon
from cynthia.daemons.obsfeed import OBSFeedDaemon
from cynthia.daemons.uvc import UVC, UVCDaemon
from cynthia.daemons.webrtc import WebRTCDaemon
from cynthia.utils.config import Config
from cynthia.utils.ipc import (
    Client,
    DaemonOperationError,
    DaemonTimeout,
    DaemonUnavailable,
)
from cynthia.utils.namespace import Namespace


class EmptyRing:
    def wait_frame(self, sequence, timeout):
        time.sleep(timeout)
        return None


def manager_for(manager, path, classes, settings=None, env=None):
    return SimpleNamespace(
        context=SimpleNamespace(
            config=Config(settings or {}),
            env=Namespace(env or {}),
            args=Namespace({}),
            drive_path=None,
        ),
        uns=manager.Namespace(),
        namespaces=manager.dict(),
        pending_state={},
        ring=EmptyRing(),
        native_ring=EmptyRing(),
        audio_ring=EmptyRing(),
        endpoints={
            cls.__name__: str(path / (cls.__name__ + ".sock")) for cls in classes
        },
    )


async def wait_ready(client, name):
    async with asyncio.timeout(5):
        while True:
            try:
                await client.request(name, "ready", timeout=0.5)
                return
            except DaemonUnavailable:
                await asyncio.sleep(0.05)


def stop(daemons):
    for daemon in daemons:
        daemon.ns.run = False
    for daemon in daemons:
        daemon.process.join(7)
        if daemon.process.is_alive():
            daemon.process.kill()
            daemon.process.join(2)
        daemon.close()


def test_real_capture_child_recovery_and_cancelled_hang(monkeypatch, tmp_path):
    starts = multiprocessing.Value("i", 0)
    entered = multiprocessing.Event()
    release = multiprocessing.Event()

    class FakeUVC:
        def __init__(self, usb_id):
            self.cap = None
            self.native = False
            self.capturing = False

        async def setup(self, *args, **kwargs):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.02)
            self.cap = True

        def describe(self):
            return "fake"

        def start_capture(self, *args):
            with starts.get_lock():
                starts.value += 1
            self.capturing = True

        def stop_capture(self):
            self.capturing = False
            return True

        def release(self):
            self.cap = None

    monkeypatch.setattr("cynthia.daemons.uvc.UVC", FakeUVC)
    with multiprocessing.Manager() as manager:
        dman = manager_for(manager, tmp_path, [UVCDaemon])
        daemon = UVCDaemon(dman)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await wait_ready(client, "UVCDaemon")
            assert entered.wait(1)
            assert (await client.request("UVCDaemon", "status"))["capture_mode"] is None
            with pytest.raises(DaemonTimeout):
                await client.request("UVCDaemon", "recover", timeout=0.2)
            async with asyncio.timeout(2):
                while daemon.ns.run:
                    await asyncio.sleep(0.01)
            release.set()
            await asyncio.sleep(0.5)
            assert starts.value == 0

        try:
            asyncio.run(run())
        finally:
            release.set()
            stop([daemon])


def test_capture_recovery_stops_old_worker_before_starting_new(monkeypatch, tmp_path):
    generations = multiprocessing.Value("i", 0)
    active = multiprocessing.Value("i", 0)
    overlap = multiprocessing.Value("i", 0)

    class FakeUVC:
        def __init__(self, usb_id):
            self.cap = None
            self.native = False
            self.capturing = False

        async def setup(self, *args, **kwargs):
            self.cap = True

        def describe(self):
            return "fake"

        def start_capture(self, *args):
            with active.get_lock():
                active.value += 1
                overlap.value = max(overlap.value, active.value)
            with generations.get_lock():
                generations.value += 1
            self.capturing = True

        def stop_capture(self):
            if self.capturing:
                with active.get_lock():
                    active.value -= 1
                self.capturing = False
            return True

        def release(self):
            self.cap = None

    monkeypatch.setattr("cynthia.daemons.uvc.UVC", FakeUVC)
    with multiprocessing.Manager() as manager:
        dman = manager_for(manager, tmp_path, [UVCDaemon])
        daemon = UVCDaemon(dman)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await wait_ready(client, "UVCDaemon")
            async with asyncio.timeout(5):
                while generations.value < 1:
                    await asyncio.sleep(0.05)
            assert (await client.request("UVCDaemon", "recover"))["restarted"]
            async with asyncio.timeout(5):
                while generations.value < 2:
                    await asyncio.sleep(0.05)
            assert overlap.value == 1
            assert (await client.request("UVCDaemon", "status"))[
                "capture_mode"
            ] == "fake"

        try:
            asyncio.run(run())
        finally:
            stop([daemon])


def test_stopped_setup_does_not_reopen_after_blocked_native_read(monkeypatch):
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    opens = []

    class Capture:
        def read(self):
            entered.set()
            release.wait()
            return False, None

    monkeypatch.setattr(UVC, "_open", lambda *args: opens.append(args) or Capture())

    async def no_sleep(_):
        pass

    monkeypatch.setattr("cynthia.daemons.uvc.asyncio.sleep", no_sleep)
    capture = UVC()
    thread = threading.Thread(
        target=lambda: asyncio.run(capture.setup(running=lambda: not stopped.is_set()))
    )
    thread.start()
    try:
        assert entered.wait(2)
        stopped.set()
        release.set()
        thread.join(2)
        assert not thread.is_alive()
        assert len(opens) == 1
    finally:
        release.set()
        thread.join(2)


def test_media_children_configure_and_restart_without_hardware(monkeypatch, tmp_path):
    monkeypatch.setattr("cynthia.daemons.audio.find_audio_device", lambda env: None)
    monkeypatch.setattr("cynthia.daemons.webrtc.shutil.which", lambda name: None)
    classes = [AudioDaemon, OBSFeedDaemon, WebRTCDaemon]
    with multiprocessing.Manager() as manager:
        dman = manager_for(
            manager,
            tmp_path,
            classes,
            {"obsfeed": {"enabled": False}, "webrtc": {"enabled": True}},
        )
        daemons = [cls(dman) for cls in classes]

        async def run():
            client = Client(dman.endpoints, backoff=0)
            for cls in classes:
                await wait_ready(client, cls.__name__)
            assert (await client.request("AudioDaemon", "status"))["capturing"] is False
            assert (await client.request("WebRTCDaemon", "status"))["ready"] is False
            assert await client.request("WebRTCDaemon", "request_feed") == {
                "requested": True
            }
            assert not hasattr(dman.uns, "webrtc_requested")
            result = await client.request(
                "OBSFeedDaemon", "settings", obs_fps=30, obs_height=720
            )
            assert (result["fps"], result["height"]) == (30, 720)
            settings = {
                "obsfeed": {"enabled": False, "port": 5001, "fps": 24, "height": 480},
                "webrtc": {"enabled": False, "port": 8890},
            }
            for name in ("OBSFeedDaemon", "WebRTCDaemon"):
                result = await client.request(
                    name, "configure", settings=settings, revision=1, timeout=8
                )
                assert result["revision"] == 1
                assert not result.get("restart_required", False)
            assert (dman.uns.obs_fps, dman.uns.obs_height) == (24, 480)
            async with asyncio.timeout(2):
                while (await client.request("WebRTCDaemon", "status"))["port"] != 8890:
                    await asyncio.sleep(0.05)
            assert (await client.request("AudioDaemon", "restart", timeout=8))[
                "restarted"
            ]
            settings["obsfeed"]["unknown"] = True
            for revision in (2, 3):
                result = await client.request(
                    "OBSFeedDaemon", "configure", settings=settings, revision=revision
                )
                assert result["restart_required"]

        try:
            asyncio.run(run())
        finally:
            stop(daemons)


def test_obsfeed_invalid_video_config_preserves_state_and_worker(monkeypatch, tmp_path):
    generations = multiprocessing.Value("i", 0)
    start_worker = OBSFeedDaemon._start_worker

    def count_start(daemon):
        with generations.get_lock():
            generations.value += 1
        start_worker(daemon)

    monkeypatch.setattr(OBSFeedDaemon, "_start_worker", count_start)
    with multiprocessing.Manager() as manager:
        initial = {
            "obsfeed": {"enabled": False, "port": 5000, "fps": 30, "height": 720}
        }
        dman = manager_for(manager, tmp_path, [OBSFeedDaemon], initial)
        dman.uns.obs_fps, dman.uns.obs_height = 30, 720
        daemon = OBSFeedDaemon(dman)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await wait_ready(client, "OBSFeedDaemon")
            for fps, height in ((999, 480), (24, 999)):
                invalid = {
                    "obsfeed": {
                        "enabled": False,
                        "port": 5001,
                        "fps": fps,
                        "height": height,
                    }
                }
                with pytest.raises(DaemonOperationError):
                    await client.request(
                        "OBSFeedDaemon", "configure", settings=invalid, revision=1
                    )
                assert (dman.uns.obs_fps, dman.uns.obs_height) == (30, 720)
                assert generations.value == 1
                assert getattr(daemon.ns, "config_revision", 0) == 0

            valid = {
                "obsfeed": {"enabled": False, "port": 5000, "fps": 24, "height": 480}
            }
            await client.request(
                "OBSFeedDaemon", "configure", settings=valid, revision=1
            )
            assert (dman.uns.obs_fps, dman.uns.obs_height) == (24, 480)
            assert generations.value == 1

            valid["obsfeed"]["port"] = 5001
            await client.request(
                "OBSFeedDaemon", "configure", settings=valid, revision=2, timeout=8
            )
            assert generations.value == 2
            assert (dman.uns.obs_fps, dman.uns.obs_height) == (24, 480)

        try:
            asyncio.run(run())
        finally:
            stop([daemon])


def test_audio_and_feed_workers_use_fake_sources(monkeypatch, tmp_path):
    class Claim:
        seq = 1
        time_ns = 1_000_000_000

        def release(self):
            pass

    class Source:
        def wait_frame(self, sequence, timeout):
            if not sequence:
                return Claim()
            time.sleep(timeout)
            return None

    with multiprocessing.Manager() as manager:
        dman = manager_for(
            manager,
            tmp_path,
            [AudioDaemon, OBSFeedDaemon],
            {"obsfeed": {"enabled": "always"}},
        )
        dman.uns.audio_listeners = 1
        dman.uns.audio_writes = 0
        dman.uns.video_writes = 0
        dman.ring = Source()

        class AudioSink:
            def write(self, data, timestamp):
                if data:
                    dman.uns.audio_writes += 1

        class FakeProcess:
            def __init__(self, *args, **kwargs):
                self.stdout = os.fdopen(os.dup(read_fd), "rb", buffering=0)
                self.stderr = io.BytesIO()
                self.stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def terminate(self):
                self.stopped = True

            def wait(self, timeout=None):
                return 0

        class FakeFeed:
            def __init__(self, *args, **kwargs):
                self.proc = SimpleNamespace(poll=lambda: None)

            def write_claim(self, claim):
                dman.uns.video_writes += 1

            def stop(self):
                pass

        read_fd, write_fd = os.pipe()
        os.write(write_fd, bytes(1920))
        dman.audio_ring = AudioSink()
        monkeypatch.setattr(
            "cynthia.daemons.audio.find_audio_device", lambda env: "fake"
        )
        monkeypatch.setattr("cynthia.daemons.audio.subprocess.Popen", FakeProcess)
        monkeypatch.setattr("cynthia.daemons.obsfeed.Feed", FakeFeed)
        daemons = [AudioDaemon(dman), OBSFeedDaemon(dman)]

        async def run():
            client = Client(dman.endpoints, backoff=0)
            for daemon in daemons:
                await wait_ready(client, type(daemon).__name__)
            async with asyncio.timeout(5):
                while not (dman.uns.audio_writes and dman.uns.video_writes):
                    await asyncio.sleep(0.05)
            assert (await client.request("AudioDaemon", "status"))["capturing"]
            assert (await client.request("OBSFeedDaemon", "status"))["feeding"]

        try:
            asyncio.run(run())
        finally:
            stop(daemons)
            os.close(read_fd)
            os.close(write_fd)


def test_webrtc_child_requests_start_feed_without_shared_command(monkeypatch, tmp_path):
    class FakeProcess:
        def __init__(self, *args, **kwargs):
            pass

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    class FakeFeed:
        def __init__(self, *args, **kwargs):
            self.proc = FakeProcess()

        def stop(self):
            pass

    workdir = tmp_path / "fake-mediamtx"
    workdir.mkdir()
    with multiprocessing.Manager() as manager:
        dman = manager_for(manager, tmp_path, [WebRTCDaemon])
        monkeypatch.setattr("cynthia.daemons.webrtc.shutil.which", lambda name: "fake")
        monkeypatch.setattr(
            "cynthia.daemons.webrtc.tempfile.mkdtemp", lambda **kwargs: str(workdir)
        )
        monkeypatch.setattr("cynthia.daemons.webrtc.subprocess.Popen", FakeProcess)
        monkeypatch.setattr("cynthia.daemons.webrtc.count_readers", lambda port: 0)
        monkeypatch.setattr("cynthia.daemons.webrtc.Feed", FakeFeed)
        daemon = WebRTCDaemon(dman)

        async def run():
            client = Client(dman.endpoints, backoff=0)
            await wait_ready(client, "WebRTCDaemon")
            async with asyncio.timeout(5):
                while not (await client.request("WebRTCDaemon", "status"))["ready"]:
                    await asyncio.sleep(0.05)
            assert not dman.uns.webrtc_feeding
            assert await client.request("WebRTCDaemon", "request_feed") == {
                "requested": True
            }
            async with asyncio.timeout(5):
                while not (await client.request("WebRTCDaemon", "status"))["feeding"]:
                    await asyncio.sleep(0.05)
            assert not hasattr(dman.uns, "webrtc_requested")

        try:
            asyncio.run(run())
        finally:
            stop([daemon])
        assert not workdir.exists()
