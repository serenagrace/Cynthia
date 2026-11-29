import asyncio
import io
import multiprocessing
import time
from types import SimpleNamespace

import numpy
import pytest

from cynthia.daemons.frames import FrameRing
from cynthia.utils.config import Config
from cynthia.utils.drive import Drive
from cynthia.utils.ipc import Client, DaemonOperationError, DaemonUnavailable, Server
from cynthia.utils.namespace import Namespace


def manager_for(tmp_path, manager, ring, name):
    return SimpleNamespace(
        context=SimpleNamespace(
            config=Config({}),
            env=Namespace({}),
            args=Namespace({"hunt": None}),
            drive_path=str(tmp_path),
        ),
        drive=Drive(tmp_path),
        uns=manager.Namespace(),
        namespaces=manager.dict(),
        pending_state={},
        ring=ring,
        native_ring=None,
        audio_ring=None,
        endpoints={name: str(tmp_path / "daemon.sock")},
    )


async def ready(client, name):
    async with asyncio.timeout(5):
        while True:
            try:
                return await client.request(name, "ready", timeout=0.5)
            except (DaemonUnavailable, TimeoutError):
                await asyncio.sleep(0.05)


def stop(daemon):
    daemon.ns.run = False
    daemon.process.join(6)
    if daemon.process.is_alive():
        daemon.process.kill()
        daemon.process.join(2)
        pytest.fail("daemon did not stop")
    daemon.close()


def test_real_cv_child_control_freshness_and_restart(tmp_path, monkeypatch):
    from cynthia.daemons import cv

    shape = (12, 16, 3)
    monkeypatch.setattr(cv.FB0, "shape", lambda: shape)
    monkeypatch.setattr(cv, "get_ocr", lambda: None)
    monkeypatch.setattr(cv.os, "nice", lambda value: None)
    monkeypatch.setattr(
        cv,
        "_score_scenes",
        lambda frame, stamp, check_quick_settings=False: (
            {"home": 1.0 if frame[0, 0, 0] else 0.1},
            bool(frame[0, 0, 0]) if check_quick_settings else None,
        ),
    )
    monkeypatch.setattr(cv.CV, "scrape_text", lambda *a, **k: "")
    monkeypatch.setattr(
        cv.UVC,
        "frame_to_buffer",
        lambda frame: io.BytesIO(cv.PNG_SIGNATURE + b"fake"),
    )
    ring = FrameRing(shape)
    try:
        with multiprocessing.Manager() as manager:
            dman = manager_for(tmp_path, manager, ring, "CVDaemon")
            daemon = cv.CVDaemon(dman)

            async def run():
                client = Client(dman.endpoints, backoff=0)
                assert (await ready(client, "CVDaemon"))["ready"]
                with pytest.raises(DaemonOperationError, match="No CV preview"):
                    await client.request("CVDaemon", "preview")
                with pytest.raises(DaemonOperationError, match="No fresh CV frame"):
                    await client.request(
                        "CVDaemon", "scene_request", scene_id="home", wait=0.1
                    )
                await client.request("CVDaemon", "set_hunt", hunt="Mew")
                await client.request(
                    "CVDaemon", "set_self_encounter", self_encounter=True
                )
                assert daemon.ns.self_encounter
                assert "mew" in daemon.ns.encounter_log

                async def frame(value):
                    await asyncio.sleep(0.1)
                    slot = ring.begin_write()
                    ring.view(slot)[:] = value
                    ring.end_write(slot, time.time_ns(), value)

                request = asyncio.create_task(
                    client.request("CVDaemon", "scene_request", scene_id="home", wait=1)
                )
                await frame(1)
                matched = await request
                assert matched["matched"]
                async with asyncio.timeout(2):
                    while True:
                        try:
                            preview = await client.request("CVDaemon", "preview")
                            break
                        except DaemonOperationError:
                            await asyncio.sleep(0.02)
                assert preview["png"].startswith(cv.PNG_SIGNATURE)

                cancelled = asyncio.create_task(
                    client.request("CVDaemon", "quick_settings_watch", wait=1)
                )
                await asyncio.sleep(0.1)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                await asyncio.sleep(0.1)
                request = asyncio.create_task(
                    client.request("CVDaemon", "quick_settings_watch", wait=1)
                )
                await frame(1)
                watched = await request
                assert watched["open"]
                assert (
                    await client.request(
                        "CVDaemon",
                        "quick_settings_recovered",
                        session=watched["session"],
                        frame=watched["frame"],
                    )
                ) == {"accepted": True}
                assert (
                    await client.request(
                        "CVDaemon",
                        "quick_settings_recovered",
                        session=watched["session"],
                        frame=watched["frame"],
                    )
                ) == {"accepted": False}

                await client.request("CVDaemon", "restart")
                async with asyncio.timeout(2):
                    while True:
                        status = await client.request("CVDaemon", "status")
                        if status["session"] != matched["session"]:
                            break
                        await asyncio.sleep(0.02)
                assert status["frame"] == 0
                with pytest.raises(DaemonOperationError, match="No CV preview"):
                    await client.request("CVDaemon", "preview")
                request = asyncio.create_task(
                    client.request("CVDaemon", "quick_settings_watch", wait=1)
                )
                assert (
                    await client.request(
                        "CVDaemon",
                        "quick_settings_recovered",
                        session=watched["session"],
                        frame=watched["frame"],
                    )
                ) == {"accepted": False}
                await frame(1)
                new_watch = await request
                assert new_watch["open"] and new_watch["session"] != watched["session"]
                assert (
                    await client.request(
                        "CVDaemon",
                        "quick_settings_recovered",
                        session=new_watch["session"],
                        frame=new_watch["frame"],
                    )
                ) == {"accepted": True}

                settings = {"cv": {"future_setting": 42}}
                for revision in (1, 2):
                    result = await client.request(
                        "CVDaemon", "configure", settings=settings, revision=revision
                    )
                    assert result["restart_required"]
                    assert daemon.ns.configuration_pending
                await client.request("CVDaemon", "restart")
                assert daemon.ns.configuration_pending
                result = await client.request(
                    "CVDaemon", "configure", settings=settings, revision=3
                )
                assert result["restart_required"] and daemon.ns.configuration_pending
                result = await client.request(
                    "CVDaemon", "configure", settings={}, revision=4
                )
                assert result["restart_required"] is False
                assert not daemon.ns.configuration_pending

            try:
                asyncio.run(run())
            finally:
                stop(daemon)
    finally:
        ring.close(unlink=True)


def test_real_web_child_hot_config_and_cooperative_recovery(tmp_path, monkeypatch):
    from cynthia.daemons import cystream

    class FakeServer:
        def __init__(self, config):
            self.started = False
            self.should_exit = False

        async def serve(self):
            self.started = True
            while not self.should_exit:
                await asyncio.sleep(0.02)

    monkeypatch.setattr(cystream.uvicorn, "Server", FakeServer)
    ring = FrameRing((12, 16, 3))
    try:
        with multiprocessing.Manager() as manager:
            dman = manager_for(tmp_path, manager, ring, "CYStream")
            daemon = cystream.CYStream(dman)

            async def run():
                client = Client(dman.endpoints, backoff=0)
                assert (await ready(client, "CYStream"))["ready"]
                assert await client.request(
                    "CYStream", "settings", web_fps=15, web_height=480
                ) == {
                    "web_fps": 15,
                    "web_height": 480,
                }
                assert dman.uns.web_fps == 15
                result = await client.request(
                    "CYStream",
                    "configure",
                    settings={"cystream": {"fps": 24, "height": 720, "delay_ms": 1500}},
                    revision=1,
                )
                assert result["revision"] == 1
                assert (await client.request("CYStream", "status"))["web_fps"] == 24
                assert (await client.request("CYStream", "restart"))["restarted"]
                with pytest.raises(DaemonOperationError):
                    await client.request("CYStream", "settings", web_fps=999)

            try:
                asyncio.run(run())
            finally:
                stop(daemon)
    finally:
        ring.close(unlink=True)


def test_cv_encounter_retries_same_id_after_uncertain_delivery(tmp_path, monkeypatch):
    from cynthia.daemons import cv

    shape = (12, 16, 3)
    monkeypatch.setattr(cv.FB0, "shape", lambda: shape)
    monkeypatch.setattr(cv, "get_ocr", lambda: None)
    monkeypatch.setattr(cv.os, "nice", lambda value: None)
    monkeypatch.setattr(
        cv,
        "_score_scenes",
        lambda frame, stamp, **kwargs: ({"bdsp_tbox": 1.0}, None),
    )
    monkeypatch.setattr(
        cv.CV,
        "scrape_text",
        lambda frame, **kwargs: "appeared" if frame[0, 0, 0] in (1, 3) else "",
    )
    monkeypatch.setattr(
        cv.UVC,
        "frame_to_buffer",
        lambda frame: io.BytesIO(cv.PNG_SIGNATURE + b"fake"),
    )
    ring = FrameRing(shape)
    try:
        with multiprocessing.Manager() as manager:
            dman = manager_for(tmp_path, manager, ring, "CVDaemon")
            dman.endpoints["NXBTDaemon"] = str(tmp_path / "nxbt.sock")
            dman.endpoints["Bot"] = str(tmp_path / "bot.sock")
            daemon = cv.CVDaemon(dman)

            async def run():
                calls = []
                notices = []

                async def encounter(event_id, active):
                    calls.append((event_id, active))
                    if len(calls) == 1:
                        raise DaemonUnavailable("Acknowledgement lost")
                    return {"active": active}

                async def notify(source, text, alert):
                    async with asyncio.timeout(3):
                        while len(calls) < 3:
                            await asyncio.sleep(0.02)
                    notices.append((source, text, alert))
                    if len(notices) == 1:
                        raise DaemonUnavailable("Acknowledgement lost")
                    return {"accepted": True}

                server = Server(dman.endpoints["NXBTDaemon"], {"encounter": encounter})
                bot = Server(dman.endpoints["Bot"], {"notify": notify})
                await server.start()
                await bot.start()
                try:
                    client = Client(dman.endpoints, backoff=0)
                    await ready(client, "CVDaemon")
                    base = time.time_ns()
                    for number, seconds in enumerate((3, 6, 9, 10), 1):
                        slot = ring.begin_write()
                        ring.view(slot)[:] = number
                        ring.end_write(slot, base + seconds * 1_000_000_000, number)
                        async with asyncio.timeout(3):
                            while (await client.request("CVDaemon", "status"))[
                                "frame"
                            ] < number:
                                await asyncio.sleep(0.02)
                    async with asyncio.timeout(5):
                        while len(notices) < 2:
                            await asyncio.sleep(0.05)
                    assert calls[0] == calls[1]
                    assert calls[0][1] is True
                    assert len(calls) == 3 and calls[2][1] is False
                    assert notices[0] == notices[1]
                    source, notice, alert = notices[0]
                    assert source == "CVDaemon" and alert
                    assert notice["kind"] == "cv.shiny"
                    assert notice["event_id"] == calls[0][0]
                    assert notice["png"].startswith(cv.PNG_SIGNATURE)
                    assert not hasattr(dman.uns, "nxbt_daemon_stop")
                finally:
                    await server.close()
                    await bot.close()

            try:
                asyncio.run(run())
            finally:
                stop(daemon)
    finally:
        ring.close(unlink=True)


def test_large_cv_preview_artifacts_are_bounded_and_expire(tmp_path, monkeypatch):
    from cynthia.daemons import cv

    shape = (12, 16, 3)
    large_png = cv.PNG_SIGNATURE + b"x" * cv.MAX_PREVIEW_BYTES
    monkeypatch.setattr(cv.FB0, "shape", lambda: shape)
    monkeypatch.setattr(cv, "get_ocr", lambda: None)
    monkeypatch.setattr(cv.os, "nice", lambda value: None)
    monkeypatch.setattr(cv, "PREVIEW_ARTIFACT_TTL", 1.5)
    monkeypatch.setattr(
        cv, "_score_scenes", lambda frame, stamp, **kwargs: ({"idle": 0.1}, None)
    )
    monkeypatch.setattr(cv.UVC, "frame_to_buffer", lambda frame: io.BytesIO(large_png))
    ring = FrameRing(shape)
    try:
        with multiprocessing.Manager() as manager:
            dman = manager_for(tmp_path, manager, ring, "CVDaemon")
            daemon = cv.CVDaemon(dman)

            async def run():
                client = Client(dman.endpoints, backoff=0)
                await ready(client, "CVDaemon")
                await asyncio.sleep(0.1)
                slot = ring.begin_write()
                ring.view(slot)[:] = 0
                ring.end_write(slot, time.time_ns(), 0)
                async with asyncio.timeout(3):
                    while True:
                        try:
                            first = await client.request("CVDaemon", "preview")
                            break
                        except DaemonOperationError:
                            await asyncio.sleep(0.02)
                assert "png" not in first
                artifact = first["artifact"]
                from pathlib import Path

                path = Path(artifact["path"])
                assert path.parent == tmp_path / "cv-previews"
                assert path.name == artifact["id"] + ".png"
                assert path.read_bytes() == large_png
                assert path.stat().st_mode & 0o777 == 0o600
                others = [
                    await client.request("CVDaemon", "preview")
                    for _ in range(cv.MAX_PREVIEW_ARTIFACTS - 1)
                ]
                with pytest.raises(DaemonOperationError, match="Too many"):
                    await client.request("CVDaemon", "preview")
                assert await client.request(
                    "CVDaemon", "release_preview", artifact_id=artifact["id"]
                ) == {"released": True}
                assert not path.exists()
                assert await client.request(
                    "CVDaemon", "release_preview", artifact_id=artifact["id"]
                ) == {"released": False}
                async with asyncio.timeout(4):
                    while Path(others[0]["artifact"]["path"]).exists():
                        await asyncio.sleep(0.1)

            try:
                asyncio.run(run())
            finally:
                stop(daemon)
    finally:
        ring.close(unlink=True)


def test_web_webrtc_routes_request_feed_over_ipc(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cynthia.daemons import cystream

    calls = []
    unavailable = False

    async def request(peer, operation, **kwargs):
        calls.append((peer, operation, kwargs))
        if unavailable:
            raise DaemonUnavailable("WebRTC offline")
        return {"requested": True}

    class Answer:
        status = 201
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b"answer"

    monkeypatch.setattr(cystream.urllib.request, "urlopen", lambda *a, **k: Answer())
    uns = SimpleNamespace(webrtc_ready=True)
    app = cystream.create_app(
        Drive(tmp_path), SimpleNamespace(run=True), uns, None, peer_request=request
    )
    with TestClient(app) as client:
        assert client.get("/api/webrtc").json() == {"enabled": True}
        response = client.post("/api/whep", content=b"offer")
        assert (response.status_code, response.content) == (201, b"answer")
        unavailable = True
        assert client.get("/api/webrtc").json() == {"enabled": False}
        assert client.post("/api/whep", content=b"offer").status_code == 503
    assert calls == [("WebRTCDaemon", "request_feed", {"timeout": 2})] * 4
    assert not hasattr(uns, "webrtc_requested")
