from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from cynthia.daemons.cystream import app_version, create_app
from cynthia.daemons.frames import AUDIO_BYTES_PER_SEC
from cynthia.daemons.obs.control import OBSControl
from cynthia.daemons.obs.layout import LayoutError, load_layout, normalize, source_name
from cynthia.daemons.obsfeed import AudioClock, Feed, audio_shortfall, write_audio
from cynthia.daemons.twitch.chat import TwitchChat, parse_privmsg
from cynthia.utils.drive import Drive
from cynthia.utils.streamcfg import (
    CV_FPS,
    capture_mode,
    init_settings,
    parse_fps,
    parse_height,
)


def uns(**values):
    state = dict(
        web_viewers=0,
        obs_active=False,
        web_fps=30,
        web_height=720,
        obs_fps=60,
        obs_height=1080,
    )
    return SimpleNamespace(**{**state, **values})


def test_obs_control_reconnects_after_websocket_disconnect(monkeypatch):
    from websocket import WebSocketConnectionClosedException

    from cynthia.daemons.obs.control import OBSError

    first, second = Mock(), Mock()
    first.set_video_settings.side_effect = WebSocketConnectionClosedException(
        "Connection to remote host was lost."
    )
    second.set_video_settings.return_value = None
    clients = Mock(side_effect=[first, second])
    monkeypatch.setattr("cynthia.daemons.obs.control.obsws.ReqClient", clients)
    control = OBSControl()

    with pytest.raises(OBSError, match="Lost the OBS connection"):
        control.set_video(1080, 60)
    first.set_video_settings.assert_called_once()
    first.base_client.ws.close.assert_called_once()
    assert not control.connected

    control.set_video(1080, 60)
    second.set_video_settings.assert_called_once()
    assert clients.call_count == 2


def test_obs_control_reports_websocket_error_during_connect(monkeypatch):
    from websocket import WebSocketConnectionClosedException

    from cynthia.daemons.obs.control import OBSError

    monkeypatch.setattr(
        "cynthia.daemons.obs.control.obsws.ReqClient",
        Mock(side_effect=WebSocketConnectionClosedException("closed")),
    )
    with pytest.raises(OBSError, match="Can't reach OBS"):
        OBSControl().status()


@pytest.mark.parametrize("active", [False, True])
def test_obs_poll_waits_for_stable_connection_before_preparing(monkeypatch, active):
    import asyncio
    from unittest.mock import AsyncMock

    from cynthia.daemons.obs import daemon as obs_module

    async def exercise():
        daemon = obs_daemon()
        daemon.ns = SimpleNamespace(run=True)
        daemon.was_connected = False
        daemon._prepare_after = None
        daemon.status = AsyncMock(
            return_value={"streaming": active, "recording": False}
        )
        daemon._set_active = AsyncMock()
        daemon.restart_due = Mock(return_value=False)
        daemon.no_signal_due = Mock(return_value=False)
        daemon._output = AsyncMock()
        daemon._apply_layout_quietly = AsyncMock()
        task = asyncio.create_task(daemon._poll_loop())
        try:
            await asyncio.sleep(0.03)
            assert daemon.status.await_count >= 2
            daemon._output.assert_not_awaited()
            daemon._apply_layout_quietly.assert_not_awaited()
            await asyncio.sleep(0.12)
            assert daemon._output.await_count == (0 if active else 1)
            daemon._apply_layout_quietly.assert_awaited_once()
        finally:
            daemon.ns.run = False
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(obs_module, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(obs_module, "OBS_STARTUP_GRACE_SECONDS", 0.08)
    asyncio.run(exercise())


def test_obs_poll_restarts_startup_grace_after_disconnect(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from cynthia.daemons.obs import daemon as obs_module
    from cynthia.daemons.obs.control import OBSError

    async def exercise():
        daemon = obs_daemon()
        daemon.ns = SimpleNamespace(run=True)
        daemon.was_connected = False
        daemon._prepare_after = None
        disconnect = False
        reconnected = asyncio.Event()

        async def status():
            nonlocal disconnect
            if disconnect:
                disconnect = False
                raise OBSError("Lost the OBS connection")
            if not daemon.was_connected:
                reconnected.set()
            return {"streaming": False, "recording": False}

        daemon.status = status
        daemon._set_active = AsyncMock()
        daemon.restart_due = Mock(return_value=False)
        daemon.no_signal_due = Mock(return_value=False)
        daemon._output = AsyncMock()
        daemon._apply_layout_quietly = AsyncMock()
        task = asyncio.create_task(daemon._poll_loop())
        try:
            await asyncio.wait_for(reconnected.wait(), 1)
            reconnected.clear()
            await asyncio.sleep(0.06)
            disconnect = True
            await asyncio.wait_for(reconnected.wait(), 1)
            await asyncio.sleep(0.04)
            daemon._output.assert_not_awaited()
            await asyncio.sleep(0.1)
            daemon._output.assert_awaited_once()
            daemon._apply_layout_quietly.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(obs_module, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(obs_module, "OBS_STARTUP_GRACE_SECONDS", 0.1)
    asyncio.run(exercise())


def test_obs_poll_survives_disconnect_during_video_setup(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from cynthia.daemons.obs import daemon as obs_module
    from cynthia.daemons.obs.control import OBSError

    async def exercise():
        daemon = obs_daemon()
        daemon.ns = SimpleNamespace(run=True)
        daemon.was_connected = False
        daemon._prepare_after = None
        failed = asyncio.Event()
        prepared = asyncio.Event()
        daemon.obs.connected = True

        async def status():
            daemon.obs.connected = True
            return {"streaming": False, "recording": False}

        async def output(*args):
            if not failed.is_set():
                daemon.obs.connected = False
                failed.set()
                raise OBSError("Lost the OBS connection")
            prepared.set()

        daemon.status = status
        daemon._set_active = AsyncMock()
        daemon.restart_due = Mock(return_value=False)
        daemon.no_signal_due = Mock(return_value=False)
        daemon._output = AsyncMock(side_effect=output)
        daemon._apply_layout_quietly = AsyncMock()
        task = asyncio.create_task(daemon._poll_loop())
        try:
            await asyncio.wait_for(failed.wait(), 1)
            daemon._apply_layout_quietly.assert_not_awaited()
            await asyncio.wait_for(prepared.wait(), 1)
            assert not task.done()
            daemon._apply_layout_quietly.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(obs_module, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(obs_module, "OBS_STARTUP_GRACE_SECONDS", 0.02)
    asyncio.run(exercise())


@pytest.mark.parametrize(
    "fps, windows, restart",
    [
        (60, [(30, 30)] * 4, False),  # capture is slower than requested output
        (30, [(60, 30)] * 4, False),  # intentional frame-rate reduction
        (30, [(30, 6)] * 2, True),  # persistent backpressure
        (30, [(30, 0)] * 2, True),  # a writer blocked inside stdin.write
        (30, [(0, 0)] * 4, False),  # stopped capture is not an encoder failure
        (30, [(30, 6), (30, 30), (30, 6)], False),  # transient slowness
        (30, [(30, 6), (0, 0), (30, 6)], False),  # capture outage resets streak
    ],
)
def test_feed_watchdog_recycles_only_sustained_encoder_backpressure(
    monkeypatch, fps, windows, restart
):
    """Distinguish stuck encoders from normal throttling and capture interruptions."""
    feed = Feed.__new__(Feed)
    feed.frames_written = 0
    feed.proc = Mock(pid=1234)
    feed.proc.poll.return_value = None
    source = SimpleNamespace(seq=0)
    clock = 0
    samples = iter([(0, 0), *windows])

    def wait(_):
        nonlocal clock
        sample = next(samples, None)
        if sample is None:
            return True
        capture_fps, written_fps = sample
        clock += 15
        source.seq += capture_fps * 15
        feed.frames_written += written_fps * 15
        return False

    feed._stopped = Mock(wait=wait)
    monkeypatch.setattr("cynthia.daemons.obsfeed.time.monotonic", lambda: clock)
    feed._watch_video(source, fps)
    assert feed.proc.kill.call_count == int(restart)


def test_feed_stop_unblocks_raw_video_writer():
    """A hung encoder cannot trap daemon cleanup in buffered stdin.close()."""
    import os
    import subprocess
    import sys
    import threading

    import numpy

    feed = Feed.__new__(Feed)
    feed.proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', file=sys.stderr, flush=True); time.sleep(60)",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    read_fd, feed._audio_fd = os.pipe()
    feed._stopped = threading.Event()
    feed._ready = threading.Condition()
    feed._pump = Mock()
    feed._relay = []
    feed._watchdog = None
    feed.delay = 0
    feed.frames_written = 0
    results = []
    writer = threading.Thread(
        target=lambda: results.append(
            feed.write_frame(numpy.zeros(3_110_400, "uint8"))
        ),
        daemon=True,
    )
    try:
        assert feed.proc.stderr.readline() == b"ready\n"
        writer.start()
        writer.join(timeout=0.1)
        assert writer.is_alive()
        feed.stop()
        writer.join(timeout=1)
        assert not writer.is_alive()
        assert results == [False]
        assert feed.proc.poll() is not None
    finally:
        if feed.proc.poll() is None:
            feed.proc.kill()
            feed.proc.wait()
        writer.join(timeout=1)
        os.close(read_fd)


def test_feed_watchdog_kills_frozen_encoder_and_releases_writer(monkeypatch, caplog):
    """Exercise the real constructor, watchdog thread, process and raw-video pipe."""
    import os
    import signal
    import sys
    import threading
    import time

    import numpy

    monkeypatch.setattr("cynthia.daemons.obsfeed.FEED_WATCH_SECONDS", 0.2)
    monkeypatch.setattr(
        "cynthia.daemons.obsfeed.ffmpeg_command",
        lambda *args, **kwargs: [
            sys.executable,
            "-c",
            "import sys\nwhile sys.stdin.buffer.read(65536): pass",
        ],
    )

    def read_audio(pos, *args, **kwargs):
        time.sleep(0.01)
        return bytes(1920), pos + 1920, 0, 0

    audio = SimpleNamespace(live_position=lambda _: 0, read=read_audio)
    source = SimpleNamespace(seq=0)
    done = threading.Event()
    feed = Feed(5000, 30, "8M", audio, source_ring=source)

    def capture():
        while not done.wait(0.01):
            source.seq += 1

    def write():
        frame = numpy.zeros(230_400, "uint8")
        while not done.is_set() and feed.write_frame(frame):
            done.wait(1 / 30)

    publisher = threading.Thread(target=capture, daemon=True)
    writer = threading.Thread(target=write, daemon=True)
    try:
        publisher.start()
        writer.start()
        deadline = time.monotonic() + 2
        while feed.frames_written < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert feed.frames_written >= 3
        os.kill(feed.proc.pid, signal.SIGSTOP)
        feed.proc.wait(timeout=3)
        writer.join(timeout=1)
        assert not writer.is_alive()
        assert feed.proc.returncode == -signal.SIGKILL
        assert "recycling FFmpeg" in caplog.text
    finally:
        done.set()
        feed.stop()
        publisher.join(timeout=1)
        writer.join(timeout=1)


def test_capture_ignores_endpoints_that_are_not_running():
    state = uns()
    assert capture_mode(state) == (1080, 30)  # no 720p30 on the card
    state.web_viewers = 1
    state.web_height = 480
    assert capture_mode(state) == (1080, 30)  # CV needs 720p regardless
    state.obs_active = True
    assert capture_mode(state) == (1080, 60)
    state.obs_fps = 30
    state.obs_height = 720
    assert capture_mode(state) == (1080, 30)
    state.obs_fps = 60
    assert capture_mode(state) == (720, 60)


def test_web_viewers_never_raise_the_mode_over_a_running_obs():
    state = uns(web_viewers=2)
    state.web_height = 1080
    state.web_fps = 60
    assert capture_mode(state) == (1080, 60)  # web alone may ask for 60
    state.obs_height = 720
    state.obs_fps = 30
    state.obs_active = True
    assert capture_mode(state) == (1080, 30)
    assert CV_FPS == 30


def test_settings_parse_and_reject_bad_values():
    assert parse_height("720p") == 720
    assert parse_fps("60fps") == 60
    for bad in ("abc", "999"):
        with pytest.raises(ValueError):
            parse_height(bad)
    with pytest.raises(ValueError):
        parse_fps(45)
    state = SimpleNamespace()
    init_settings(state, {"web_fps": 99, "obs_height": "720"})
    assert (state.web_fps, state.obs_height, state.obs_fps) == (30, 720, 60)


def test_layout_validation(tmp_path):
    panes = normalize({"panes": [{"name": "inputs", "w": 0.5}]})
    assert panes[0]["kind"] == "inputs" and panes[0]["w"] == 0.5
    assert source_name({"name": "v", "kind": "video"}) == "Cynthia Feed"
    for bad in (
        {"panes": [{"name": "a", "kind": "nope"}]},
        {"panes": [{"name": "a", "kind": "chat", "x": 2}]},
        {"panes": [{"name": "a", "kind": "url"}]},
        {"panes": [{"name": "a", "kind": "chat"}, {"name": "a", "kind": "chat"}]},
    ):
        with pytest.raises(LayoutError):
            normalize(bad)
    assert load_layout(tmp_path / "missing.yaml")  # built-in default
    (tmp_path / "l.yaml").write_text("panes:\n- {name: stats, visible: false}\n")
    assert load_layout(tmp_path / "l.yaml")[0]["visible"] is False


class FakeOBS(OBSControl):
    """Records requests instead of talking to OBS."""

    def __init__(self, inputs=None):
        super().__init__(scene="Cynthia")
        self.calls = []
        self.inputs = inputs or {}

    def call(self, name, *args, **kwargs):
        self.calls.append((name, args))
        result = {
            "get_scene_list": SimpleNamespace(scenes=[{"sceneName": "Cynthia"}]),
            "get_video_settings": SimpleNamespace(
                base_width=1920, base_height=1080, fps_numerator=60, fps_denominator=1
            ),
            "get_input_list": SimpleNamespace(
                inputs=[
                    {"inputName": n, "inputKind": k} for n, k in self.inputs.items()
                ]
            ),
            "get_scene_item_list": SimpleNamespace(scene_items=[]),
            "create_input": SimpleNamespace(scene_item_id=7),
            "create_scene_item": SimpleNamespace(scene_item_id=8),
        }
        return result.get(name)


def test_apply_layout_creates_orders_and_prunes_sources():
    obs = FakeOBS({"Cynthia old": "browser_source", "Someone else": "browser_source"})
    panes = normalize(
        {
            "panes": [
                {"name": "video", "kind": "video"},
                {"name": "chat", "x": 0.5, "y": 0.5, "w": 0.5, "h": 0.5},
            ]
        }
    )
    assert obs.apply_layout(panes) == 2
    made = [c for c in obs.calls if c[0] == "create_input"]
    assert [c[1][1] for c in made] == ["Cynthia Feed", "Cynthia chat"]
    chat_settings = made[1][1][3]
    assert chat_settings["url"] == "http://127.0.0.1:8000/pane/chat"
    assert (chat_settings["width"], chat_settings["height"]) == (960, 540)
    assert ("remove_input", ("Cynthia old",)) in obs.calls
    assert ("remove_input", ("Someone else",)) not in obs.calls
    transform = [c for c in obs.calls if c[0] == "set_scene_item_transform"][1][1][2]
    assert (transform["positionX"], transform["positionY"]) == (960, 540)


def test_twitch_chat_parsing():
    line = "@color=#FF0000;display-name=Ash :ash!ash@ash.tmi.twitch.tv PRIVMSG #chan :gotta catch em"
    message = parse_privmsg(line)
    assert (message["user"], message["color"], message["text"]) == (
        "Ash",
        "#FF0000",
        "gotta catch em",
    )
    assert parse_privmsg(":tmi.twitch.tv 001 justinfan1 :Welcome") is None


def test_twitch_chat_drops_deleted_messages():
    chat = TwitchChat("chan")

    def say(nick, user_id, msg_id, text):
        chat.handle(
            f"@display-name={nick};id={msg_id};user-id={user_id} "
            f":{nick.lower()}!{nick.lower()}@x.tmi.twitch.tv PRIVMSG #chan :{text}"
        )

    def texts():
        return [m["text"] for m in chat.recent()]

    say("Ash", "1", "a1", "hi")
    say("Gary", "2", "g1", "smell ya")
    say("Ash", "1", "a2", "spam")
    say("Gary", "2", "g2", "later")

    chat.handle("@login=ash;target-msg-id=a2 :tmi.twitch.tv CLEARMSG #chan :spam")
    assert texts() == ["hi", "smell ya", "later"]
    assert set(chat.recent()[0]) == {"user", "color", "text", "time"}

    # A timeout or ban removes everything that user said
    chat.handle(
        "@ban-duration=600;target-user-id=2 :tmi.twitch.tv CLEARCHAT #chan :gary"
    )
    assert texts() == ["hi"]

    # /clear empties the pane
    chat.handle("@room-id=9 :tmi.twitch.tv CLEARCHAT #chan")
    assert texts() == []


def test_overlay_panes_and_chat_endpoint(tmp_path):
    from cynthia.daemons.frames import FrameRing

    ring = FrameRing((72, 128, 3))
    app = create_app(Drive(tmp_path), SimpleNamespace(run=True), uns(), ring)
    with TestClient(app) as client:
        inputs = client.get("/pane/inputs")
        assert inputs.status_code == 200 and 'id="DPAD_UP"' in inputs.text
        assert client.get("/pane/chat").status_code == 200
        assert client.get("/pane/nope").status_code == 404
        watermark = client.get("/pane/watermark").text
        assert "Cynthia (<!--VERSION-->)" not in watermark
        assert f"Cynthia ({app_version()})" in watermark
        assert client.get("/api/twitch_chat").json() == {"messages": []}
        stats = client.get("/api/stream_stats").json()
    ring.close(unlink=True)
    assert (stats["web_fps"], stats["obs_height"], stats["cv_fps"]) == (30, 1080, 30)


def test_chat_pane_dropdown_user_and_full_clear_without_twitch_access(
    tmp_path, monkeypatch
):
    import asyncio
    from unittest.mock import AsyncMock

    from cynthia.bot.applications import twitch
    from cynthia.daemons.frames import FrameRing
    from cynthia.daemons.twitch import chat as twitchchat
    from cynthia.daemons.twitch.chat import TwitchChat, clear_pane

    now = [1000.0]
    monkeypatch.setattr(twitchchat.time, "time", lambda: now[0])
    state = uns()
    state.twitch_chat_messages = []

    def receive(kind, message):
        if kind == "message":
            state.twitch_chat_messages.append(dict(message))

    chat = TwitchChat("chan", listener=receive)

    def say(login, message_id, text):
        chat.handle(
            f"@display-name={login};id={message_id} "
            f":{login}!{login}@x PRIVMSG #chan :{text}"
        )

    say("ash", "a1", "hi")
    say("gary", "g1", "hello")
    say("ash", "a2", "remove me")
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    followup = SimpleNamespace(send=AsyncMock())

    async def request(peer, operation, **arguments):
        assert (peer, operation) == ("TwitchDaemon", "chat_clear")
        arguments.pop("timeout", None)
        clear_pane(state, **arguments)
        return []

    owner = SimpleNamespace(
        client=SimpleNamespace(dman=SimpleNamespace(uns=state, request=request)),
        user=SimpleNamespace(id=1),
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )

    async def pick_message():
        await twitch.clearchat.callback(owner)
        view = followup.send.call_args.kwargs["view"]
        assert [option.value for option in view.messages.options] == ["a2", "g1", "a1"]
        stranger = SimpleNamespace(user=SimpleNamespace(id=2), response=response)
        assert not await view.interaction_check(stranger)
        assert await view.interaction_check(owner)
        view.messages._values = ["a2"]
        await view.messages.callback(owner)

    ring = FrameRing((72, 128, 3))
    try:
        app = create_app(
            Drive(tmp_path),
            SimpleNamespace(run=True),
            state,
            ring,
            twitch_channel="chan",
        )
        with TestClient(app) as client:

            def texts():
                return [
                    message["text"]
                    for message in client.get("/api/twitch_chat").json()["messages"]
                ]

            assert texts() == ["hi", "hello", "remove me"]
            asyncio.run(pick_message())
            assert texts() == ["hi", "hello"]
            # A reload cannot restore hidden messages.
            assert texts() == ["hi", "hello"]
            asyncio.run(twitch.clearchat.callback(owner, user=" @ASH "))
            assert texts() == ["hello"]
            now[0] += 1
            say("ash", "a3", "new message")
            assert texts() == ["hello", "new message"]

            async def clear_all():
                await twitch.clearchat.callback(owner)
                view = followup.send.call_args.kwargs["view"]
                await view.clear_all.callback(owner)
                assert owner.edit_original_response.call_args.kwargs["view"] is None

            asyncio.run(clear_all())
            assert texts() == []
            now[0] += 1
            say("gary", "g2", "after clearing")
            assert texts() == ["after clearing"]
            # These controls never delete from the chat reader or LLM history.
            assert len(chat.messages) == 5
    finally:
        ring.close(unlink=True)


def test_vbv_args_spread_keyframes_over_the_buffer():
    from cynthia.daemons.obsfeed import vbv_args

    assert vbv_args("8M", 0.25) == ["-maxrate", "8000000", "-bufsize", "2000000"]
    assert vbv_args("6000k", 0.5) == ["-maxrate", "6000000", "-bufsize", "3000000"]
    assert vbv_args("50M", None) == []


def test_native_nv12_feed_skips_conversion_unless_resizing():
    from cynthia.daemons.obsfeed import ffmpeg_command, video_filter

    assert video_filter(1080, native=True) == "null"
    assert video_filter(720, native=True).startswith("scale=1280:720")
    assert "out_color_matrix=bt709" in video_filter(1080, native=False)
    native = ffmpeg_command(5000, 60, "50M", native=True)
    assert native[native.index("-pix_fmt") + 1] == "nv12"
    assert native[native.index("-vf") + 1] == "null"
    legacy = ffmpeg_command(5000, 60, "50M")
    assert legacy[legacy.index("-pix_fmt") + 1] == "bgr24"


def test_native_nv12_frames_encode_through_nvenc_command():
    import shutil
    import subprocess

    import pytest

    from cynthia.daemons.obsfeed import ffmpeg_command

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    command = ffmpeg_command(5000, 30, "8M", native=True)
    command[-1:] = ["-"]
    command[command.index("-f", len(command) - 4) + 1] = "null"
    frame = bytes([16] * 1920 * 1080 + [128] * 1920 * 540)
    result = subprocess.run(command, input=frame * 3, capture_output=True)
    if b"nvenc" in result.stderr.lower() and result.returncode:
        pytest.skip("NVENC is unavailable")
    assert result.returncode == 0, result.stderr.decode()[-300:]


def test_audio_shortfall_ignores_jitter_and_pads_lasting_lag():
    assert (
        audio_shortfall(10.0, 10.0 * AUDIO_BYTES_PER_SEC - 0.1 * AUDIO_BYTES_PER_SEC)
        == 0
    )
    assert audio_shortfall(10.0, 11.0 * AUDIO_BYTES_PER_SEC) == 0

    pad = audio_shortfall(10.0, 9.0 * AUDIO_BYTES_PER_SEC)

    assert pad % 4 == 0
    behind = (
        10.0 * AUDIO_BYTES_PER_SEC - (9.0 * AUDIO_BYTES_PER_SEC + pad)
    ) / AUDIO_BYTES_PER_SEC
    assert 0 < behind < 0.05


@pytest.mark.parametrize("chunk_frames", [1, 48, 480, 4096])
def test_audio_clock_preserves_clean_pcm_across_arbitrary_reads(chunk_frames):
    import numpy

    wave = numpy.rint(
        20000 * numpy.sin(2 * numpy.pi * 13001 * numpy.arange(9600) / 48000)
    ).astype(numpy.int16)
    stereo = numpy.column_stack((wave, -wave))
    clock = AudioClock()
    output = []
    delivered = 0
    for pos in range(0, len(stereo), chunk_frames):
        chunk = stereo[pos : pos + chunk_frames].tobytes()
        # A healthy source may already have buffered audio at reader startup.
        elapsed = max(0, (pos + len(chunk) // 4) / 48000 - 0.06)
        converted = clock.process(chunk, elapsed, delivered)
        output.append(converted)
        delivered += len(converted)
    assert b"".join(output) == stereo[: -clock.RADIUS].tobytes()


def test_audio_clock_rejects_jitter_and_slowly_recovers_capture_drift():
    import numpy

    clock = AudioClock()
    delivered = 0
    previous_ratio = 1.0
    elapsed = 0
    for read in range(6000):
        # Alternating pipe-read sizes and delays must not impose 2% pitch steps.
        count = (48, 480, 912)[read % 3]
        elapsed += count / 48000 * 1.002
        arrival = elapsed + (0.025 if read % 2 else 0)
        out = clock.process(bytes(count * 4), arrival, delivered)
        delivered += len(out)
        assert abs(clock._ratio - previous_ratio) <= 0.00002 + 1e-12
        previous_ratio = clock._ratio
    assert 1.001 < clock._ratio < 1.004
    assert abs(elapsed - delivered / AUDIO_BYTES_PER_SEC) < 0.1
    assert numpy.frombuffer(out, numpy.int16).max() == 0


def test_audio_clock_retains_fractional_phase_and_treble_across_reads():
    import numpy

    ratio = 1.003
    phase = 2 * numpy.pi * 13001 / 48000
    wave = numpy.rint(12000 * numpy.sin(phase * numpy.arange(9600))).astype(numpy.int16)
    stereo = numpy.column_stack((wave, -wave))
    clock = AudioClock()
    clock._ratio = ratio
    parts = [
        clock.process(stereo[pos : pos + 333].tobytes(), 0, 0)
        for pos in range(0, len(stereo), 333)
    ]
    whole = AudioClock()
    whole._ratio = ratio
    assert b"".join(parts) == whole.process(stereo.tobytes(), 0, 0)
    actual = numpy.frombuffer(b"".join(parts), numpy.int16).reshape(-1, 2)
    expected = 12000 * numpy.sin(phase * numpy.arange(len(actual)) / ratio)
    assert numpy.max(numpy.abs(actual[32:-32, 0] - expected[32:-32])) < 12
    assert numpy.max(numpy.abs(actual[:, 0].astype(int) + actual[:, 1])) == 0


def test_audio_clock_fades_outages_across_short_reads_without_touching_clean_audio():
    import numpy

    clock = AudioClock()
    positive = numpy.full((480, 2), 20000, numpy.int16).tobytes()
    clock.smooth(positive)
    assert clock.smooth(positive) == positive
    clock.transition()
    pieces = [clock.smooth(bytes(48 * 4)) for _ in range(5)]
    fade = numpy.frombuffer(b"".join(pieces), numpy.int16).reshape(-1, 2)
    assert fade[0, 0] > 19990
    assert fade[-1, 0] == 0
    assert numpy.abs(numpy.diff(fade[:, 0].astype(int))).max() < 150
    clock.transition()
    resumed = numpy.frombuffer(clock.smooth(positive), numpy.int16).reshape(-1, 2)
    assert resumed[0, 0] < 10
    assert resumed[239, 0] == 20000


def test_audio_pipe_retries_short_writes_without_losing_or_swapping_samples(
    monkeypatch,
):
    written = bytearray()

    def short_write(fd, data):
        assert fd == 123
        count = min(7, len(data))
        written.extend(data[:count])
        return count

    monkeypatch.setattr("cynthia.daemons.obsfeed.os.write", short_write)
    chunk = bytes(range(256)) * 4
    write_audio(123, chunk)
    assert written == chunk


def test_audio_pump_bridges_ring_skips_capture_outages_and_recovery(monkeypatch):
    import threading

    import numpy

    positive = numpy.tile(numpy.array([20000, -20000], numpy.int16), (480, 1))
    negative = -positive
    reads = iter(
        [
            (positive.tobytes(), 0, 0.01),
            (negative.tobytes(), 1920, 0.01),
            (b"", 0, 0.1),
            (positive.tobytes(), 0, 0.01),
        ]
    )
    feed = Feed.__new__(Feed)
    feed._audio_fd = 123
    feed._stopped = threading.Event()
    now = 0.0
    count = 0

    def read(pos, *args, **kwargs):
        nonlocal now, count
        data, skipped, duration = next(reads)
        now += duration
        count += 1
        if count == 4:
            feed._stopped.set()
        return data, pos + len(data) + skipped, 0, skipped

    feed.audio_ring = SimpleNamespace(live_position=lambda _: 0, read=read)
    monkeypatch.setattr("cynthia.daemons.obsfeed.time.monotonic", lambda: now)
    output = []
    monkeypatch.setattr(
        "cynthia.daemons.obsfeed.os.write",
        lambda fd, data: output.append(bytes(data)) or len(data),
    )
    feed._pump_audio()
    assert len(output) == 4
    samples = numpy.frombuffer(b"".join(output), numpy.int16).reshape(-1, 2)
    assert numpy.max(numpy.abs(numpy.diff(samples.astype(int), axis=0))) < 1000
    assert numpy.all(samples[-1] == positive[-1])


def obs_daemon(config=None, uns=None):
    """Build the OBS service without starting its managed child process."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from cynthia.daemons.obs.daemon import OBSDaemon

    daemon = OBSDaemon.__new__(OBSDaemon)
    daemon.context = SimpleNamespace(
        config=config or {},
        uns=uns or SimpleNamespace(),
        notify=AsyncMock(),
        ring=Mock(),
    )
    daemon.obs = Mock()
    daemon._output_lock = asyncio.Lock()
    daemon._output_worker = None
    daemon._output_stalled = False
    daemon.restart_task = None
    daemon.no_signal_since = None
    return daemon


def test_obs_video_commands_sync_feed_without_writing_snapshots():
    import asyncio
    from unittest.mock import AsyncMock

    class ReadOnlyState:
        obs_fps = 60
        obs_height = 1080

        def __setattr__(self, key, value):
            raise AssertionError("OBS must not write feed snapshots")

    calls = []
    daemon = obs_daemon({"obs_auto_sync": True}, ReadOnlyState())

    async def request(peer, operation, **arguments):
        calls.append(("request", peer, operation, arguments))

    daemon.context.request = AsyncMock(side_effect=request)
    daemon.obs.set_video.side_effect = lambda height, fps: calls.append(
        ("video", height, fps)
    )
    daemon._apply_layout = lambda: calls.append(("layout",)) or 3

    async def exercise():
        await daemon.configured()
        daemon.context.request.assert_not_awaited()
        await daemon.set_video(720, 30)
        assert await daemon.prepare(480, 24) == 3

    asyncio.run(exercise())
    assert calls == [
        (
            "request",
            "OBSFeedDaemon",
            "settings",
            {"timeout": 2, "obs_height": 720, "obs_fps": 30},
        ),
        ("video", 720, 30),
        (
            "request",
            "OBSFeedDaemon",
            "settings",
            {"timeout": 2, "obs_height": 480, "obs_fps": 24},
        ),
        ("video", 480, 24),
        ("layout",),
    ]


def test_obs_video_continues_when_feed_service_unavailable():
    import asyncio
    from unittest.mock import AsyncMock

    from cynthia.utils.ipc import DaemonUnavailable

    daemon = obs_daemon()
    daemon.context.request = AsyncMock(side_effect=DaemonUnavailable("offline"))
    daemon._apply_layout = lambda: 1

    async def exercise():
        await daemon.set_video(720, 30)
        assert await daemon.prepare(480, 24) == 1

    asyncio.run(exercise())
    assert daemon.obs.set_video.call_args_list[0].args == (720, 30)
    assert daemon.obs.set_video.call_args_list[1].args == (480, 24)


def test_cancelled_obs_video_never_sends_late_feed_or_output():
    import asyncio
    import threading
    from unittest.mock import AsyncMock

    daemon = obs_daemon()
    entered, release = threading.Event(), threading.Event()
    daemon.context.request = AsyncMock()
    daemon.obs.start_stream.side_effect = lambda: (entered.set(), release.wait(5))

    async def exercise():
        first = asyncio.create_task(daemon.start_stream())
        assert await asyncio.to_thread(entered.wait, 2)
        queued = asyncio.create_task(daemon.set_video(720, 30))
        await asyncio.sleep(0.05)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        release.set()
        await first
        await asyncio.sleep(0.05)
        daemon.context.request.assert_not_awaited()
        daemon.obs.set_video.assert_not_called()

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_cancelled_obs_video_during_feed_request_never_changes_output():
    import asyncio
    from unittest.mock import AsyncMock

    daemon = obs_daemon()

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def request(*args, **kwargs):
            entered.set()
            await release.wait()

        daemon.context.request = AsyncMock(side_effect=request)
        task = asyncio.create_task(daemon.set_video(720, 30))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.sleep(0)
        daemon.obs.set_video.assert_not_called()
        await daemon.start_stream()
        daemon.obs.start_stream.assert_called_once()

    asyncio.run(exercise())


def test_obs_daemon_restarts_a_stream_before_twitchs_48_hour_cutoff():
    import asyncio

    daemon = obs_daemon({"twitch_restart_hours": 24})
    live = {"streaming": True, "recording": False, "stream_seconds": 24 * 3600 - 2}
    assert not daemon.restart_due(live)
    live["stream_seconds"] += 2
    assert daemon.restart_due(live)
    daemon.restart_task = SimpleNamespace(done=lambda: False)
    assert not daemon.restart_due(live)
    daemon.restart_task = None
    daemon.obs.status.side_effect = [
        {"streaming": True},
        {"streaming": False},
    ]

    asyncio.run(daemon.restart_stream(live))

    daemon.obs.stop_stream.assert_called_once()
    daemon.obs.start_stream.assert_called_once()
    assert daemon.context.notify.await_args.args[0].startswith(
        "🔁 Restarted the stream after 24 hours"
    )
    daemon.context.config["twitch_restart_hours"] = 0
    assert not daemon.restart_due(live)


def test_obs_daemon_stops_a_stream_after_ten_minutes_without_signal():
    import asyncio
    import time

    uns = SimpleNamespace(ssim_scores=[("elgato_no_signal", 0.99), ("home", 0.2)])
    daemon = obs_daemon({}, uns)
    live = {"streaming": True}

    assert not daemon.no_signal_due(live, 0, True)
    assert not daemon.no_signal_due(live, 599, True)
    uns.ssim_scores = [("bdsp_run", 0.95)]
    assert not daemon.no_signal_due(live, 600, False)
    uns.ssim_scores = [("elgato_no_signal", 0.99)]
    assert not daemon.no_signal_due(live, 700, True)
    assert not daemon.no_signal_due({"streaming": False}, 1000, True)
    assert not daemon.no_signal_due(live, 1100, True)
    assert daemon.no_signal_due(live, 1700, True)

    daemon.no_signal_since = time.monotonic() - 600
    asyncio.run(daemon.stop_for_no_signal())

    daemon.obs.stop_stream.assert_called_once()
    assert daemon.no_signal_since is None
    assert daemon.context.notify.await_args.args[0].startswith(
        "⏹️ Stopped the stream: no capture signal"
    )
    daemon.context.config["twitch_no_signal_stop_minutes"] = 0
    assert not daemon.no_signal_due(live, 5000, True)


def test_cancelled_output_requests_never_run_later_or_overlap():
    import asyncio
    import threading

    daemon = obs_daemon()
    entered = threading.Event()
    release = threading.Event()
    stopped = threading.Event()

    def blocked_start():
        entered.set()
        assert release.wait(5)

    daemon.obs.start_stream.side_effect = blocked_start
    daemon.obs.stop_stream.side_effect = stopped.set

    async def exercise():
        first = asyncio.create_task(daemon.start_stream())
        assert await asyncio.to_thread(entered.wait, 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        queued = asyncio.create_task(daemon.stop_stream())
        await asyncio.sleep(0.05)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert not stopped.is_set()
        release.set()
        await asyncio.sleep(0.1)
        assert not stopped.is_set()
        await daemon.stop_stream()
        assert stopped.is_set()

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_cancelled_output_queued_in_executor_never_starts():
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    daemon = obs_daemon()
    entered = threading.Event()
    release = threading.Event()

    def occupy_executor():
        entered.set()
        assert release.wait(5)

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        busy = loop.run_in_executor(None, occupy_executor)
        while not entered.is_set():
            await asyncio.sleep(0.01)
        queued = asyncio.create_task(daemon.stop_stream())
        await asyncio.sleep(0.05)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        release.set()
        await busy
        while daemon._output_worker is not None:
            await asyncio.sleep(0.01)
        daemon.obs.stop_stream.assert_not_called()
        await daemon.stop_stream()
        daemon.obs.stop_stream.assert_called_once()

    try:
        asyncio.run(exercise())
    finally:
        release.set()


@pytest.mark.parametrize("cancel", [True, False])
def test_stuck_output_degrades_until_worker_actually_finishes(monkeypatch, cancel):
    import asyncio
    import threading

    from cynthia.daemons.obs import daemon as obs_module
    from cynthia.daemons.obs.control import OBSError

    monkeypatch.setattr(obs_module, "OUTPUT_WORKER_TIMEOUT_SECONDS", 0.1)
    daemon = obs_daemon()
    entered = threading.Event()
    release = threading.Event()

    def blocked_start():
        entered.set()
        assert release.wait(5)

    daemon.obs.start_stream.side_effect = blocked_start

    async def exercise():
        active = asyncio.create_task(daemon.start_stream())
        assert await asyncio.to_thread(entered.wait, 2)
        if cancel:
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
            await asyncio.sleep(0.15)
        else:
            with pytest.raises(OBSError, match="outcome may be uncertain"):
                await active
        with pytest.raises(OBSError, match="stuck"):
            await daemon.stop_stream()
        daemon.obs.stop_stream.assert_not_called()
        release.set()
        while daemon._output_worker is not None:
            await asyncio.sleep(0.01)
        await daemon.stop_stream()
        daemon.obs.stop_stream.assert_called_once()

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_obs_daemon_propagates_poll_failure(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    monkeypatch.setattr("cynthia.daemons.obs.daemon.OBS_STARTUP_GRACE_SECONDS", 0)
    daemon = obs_daemon()
    daemon.ns = SimpleNamespace(run=True)
    daemon.was_connected = False
    daemon.last_status = None
    daemon.status = AsyncMock(
        return_value={"streaming": True, "recording": False, "stream_seconds": 0}
    )
    daemon._set_active = AsyncMock()
    daemon.apply_layout = AsyncMock(side_effect=PermissionError("layout unreadable"))

    async def wait():
        await asyncio.Event().wait()

    daemon._sample_loop = wait
    daemon._overlay_loop = wait
    daemon.restart_task = None
    with pytest.raises(PermissionError, match="layout unreadable"):
        asyncio.run(asyncio.wait_for(daemon.run(), timeout=1))


def test_obs_service_initializes_in_child_and_serves_ready_config_and_status(
    monkeypatch,
):
    import asyncio
    import os
    import time
    from multiprocessing import Manager
    from pathlib import Path
    from types import SimpleNamespace

    from cynthia.daemons.obs import daemon as obs_module
    from cynthia.daemons.obs.daemon import OBSDaemon
    from cynthia.utils.config import Config
    from cynthia.utils.ipc import Client, DaemonUnavailable
    from cynthia.utils.namespace import Namespace

    manager = Manager()
    closed = manager.dict()
    shared = manager.dict()
    socket_path = Path(__file__).parent / f".obs-service-{os.getpid()}.sock"
    bot_path = Path(__file__).parent / f".obs-bot-{os.getpid()}.sock"

    class FakeOBSControl:
        @classmethod
        def from_context(cls, env, config):
            return cls()

        def status(self):
            return {
                "owner_pid": os.getpid(),
                "streaming": True,
                "reconnecting": False,
                "stream_seconds": 0,
                "congestion": 0.0,
                "skipped_frames": 0,
                "total_frames": 0,
                "bytes": 0,
                "recording": False,
                "paused": False,
                "record_seconds": 0,
            }

        def call(self, operation, source):
            assert (operation, source) == (
                "get_media_input_status",
                "Cynthia Feed",
            )
            return SimpleNamespace(
                media_state="OBS_MEDIA_STATE_PLAYING", media_cursor=1
            )

        def source_screenshot(self, source, width, height, image_format):
            assert (source, width, height, image_format) == (
                "Cynthia Feed",
                960,
                540,
                "jpg",
            )
            shared["overlay_started"] = os.getpid()
            time.sleep(2)
            shared["overlay_finished"] = os.getpid()
            return b"not an image"

        def set_video(self, height, fps):
            pass

        def apply_layout(self, panes, web_port, feed_port):
            return len(panes)

        def close(self):
            closed["pid"] = os.getpid()

    monkeypatch.setattr(obs_module, "OBSControl", FakeOBSControl)
    context = SimpleNamespace(
        config=Config({"obs": {"auto_sync": True}}),
        env=Namespace({}),
        args=Namespace({}),
        drive_path=None,
    )
    dman = SimpleNamespace(
        context=context,
        uns=manager.Namespace(),
        pending_state={},
        namespaces={},
        endpoints={"Bot": str(bot_path), "OBSDaemon": str(socket_path)},
        ring=None,
        native_ring=None,
        audio_ring=None,
    )
    service = OBSDaemon(dman)
    client = Client(dman.endpoints, backoff=0.05)

    async def exercise():
        deadline = asyncio.get_running_loop().time() + 10
        while True:
            try:
                ready = await client.request("OBSDaemon", "ready", timeout=2)
                break
            except DaemonUnavailable:
                if not service.process.is_alive():
                    raise RuntimeError(
                        f"OBS service child exited with {service.process.exitcode}"
                    )
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("OBS service did not become ready")
                await asyncio.sleep(0.05)
        assert ready == {"ready": True, "daemon": "OBSDaemon"}
        assert socket_path.exists()
        deadline = asyncio.get_running_loop().time() + 5
        while "overlay_started" not in shared:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("OBS overlay sampler didn't start")
            await asyncio.sleep(0.02)
        started = time.monotonic()
        status = await client.request("OBSDaemon", "status", timeout=1)
        assert time.monotonic() - started < 1
        assert "overlay_finished" not in shared
        assert status["owner_pid"] == service.process.pid
        configured = await client.request(
            "OBSDaemon",
            "configure",
            timeout=10,
            settings={"obs": {"auto_sync": False}},
            revision=3,
        )
        assert configured == {"revision": 3}
        assert await client.request("OBSDaemon", "status", timeout=10)

    try:
        asyncio.run(exercise())
    finally:
        service.ns.run = False
        service.process.join(10)
        if service.process.is_alive():
            service.process.terminate()
            service.process.join(5)
        closed_pid = closed.get("pid")
        socket_removed = not socket_path.exists()
        service.close()
        manager.shutdown()
        socket_path.unlink(missing_ok=True)
        bot_path.unlink(missing_ok=True)

    assert not service.process.is_alive()
    assert closed_pid == service.process.pid
    assert socket_removed


def command_interaction(client):
    """A fake interaction whose followup sends are collected in `sent`."""
    sent = []

    async def defer(**kwargs):
        pass

    async def send(content=None, **kwargs):
        sent.append(kwargs.get("embed") or content)

    return sent, SimpleNamespace(
        client=client,
        response=SimpleNamespace(defer=defer),
        followup=SimpleNamespace(send=send),
    )


def test_twitchurl_embed_reports_live_state_and_always_links():
    import asyncio

    from cynthia.bot.applications.twitch import twitchurl

    def client(login="serena", authorized=False, stream=None, fail=False):
        async def request(peer, operation, **arguments):
            if fail:
                raise RuntimeError("offline")
            if peer == "TwitchDaemon" and operation == "status":
                return {"authorized": authorized}
            if peer == "TwitchDaemon" and operation == "live_stream":
                return stream
            if peer == "OBSDaemon" and operation == "status":
                return {"streaming": False}
            raise AssertionError((peer, operation, arguments))

        return SimpleNamespace(
            dman=SimpleNamespace(request=request),
            env={"TWITCH_CHANNEL": login},
        )

    embeds = []
    for c in (
        client(
            authorized=True,
            stream={
                "type": "live",
                "title": "Shiny hunting",
                "game_name": "BDSP",
                "viewer_count": 3,
            },
        ),
        client("other", authorized=True, stream=None),
        client("serena"),
        client(fail=True),
    ):
        sent, inter = command_interaction(c)
        asyncio.run(twitchurl.callback(inter))
        embeds.append(sent[0])

    live, offline, obs_offline, unknown = embeds
    assert live.url == "https://twitch.tv/serena"
    assert live.description == "🔴 **Live now**\nhttps://twitch.tv/serena"
    assert {f.name: f.value for f in live.fields} == {
        "Title": "Shiny hunting",
        "Category": "BDSP",
        "Viewers": "3",
    }
    assert offline.description.startswith("⚫ Offline")
    assert offline.description.endswith("https://twitch.tv/other")
    assert obs_offline.description.startswith("⚫ Offline")
    assert unknown.description.startswith("Couldn't check")
    assert unknown.description.endswith("https://twitch.tv/serena")


def test_obs_show_embeds_the_screenshot_with_output_state():
    import asyncio

    from cynthia.bot.applications.stream import obs_show

    status = {
        "streaming": True,
        "stream_seconds": 3723,
        "recording": False,
        "record_seconds": 0,
    }
    calls = []

    async def request(peer, operation, **arguments):
        calls.append((peer, operation, arguments))
        return {"screenshot": b"png", "status": status}[operation]

    client = SimpleNamespace(
        dman=SimpleNamespace(
            uns=SimpleNamespace(obs_height=1080, obs_fps=60), request=request
        ),
        config={},
    )
    files = []
    sent, inter = command_interaction(client)

    async def send(content=None, **kwargs):
        sent.append(kwargs.get("embed") or content)
        files.append(kwargs.get("file"))

    inter.followup.send = send
    asyncio.run(obs_show.callback(inter))

    embed = sent[0]
    assert embed.image.url == "attachment://obs.png"
    assert files[0].filename == "obs.png"
    assert {f.name: f.value for f in embed.fields} == {
        "Video mode": "1080p60",
        "Streaming": "🔴 1:02:03",
        "Recording": "No",
    }
    assert [operation for _, operation, _ in calls] == ["screenshot", "status"]


def test_obs_video_command_updates_shared_snapshot_through_service():
    import asyncio

    from cynthia.bot.applications.stream import change_obs_video

    uns = SimpleNamespace(obs_active=False, obs_height=1080, obs_fps=60)

    class Config(dict):
        def set(self, key, value):
            self[key] = value

    config = Config(obs_height=1080, obs_fps=60)
    calls = []

    async def request(peer, operation, **arguments):
        if peer == "OBSFeedDaemon":
            assert operation == "settings"
            assert arguments == {"obs_height": 720}
            uns.obs_height = arguments["obs_height"]
            calls.append(operation)
            return {}
        assert peer == "OBSDaemon"
        assert operation == "prepare"
        assert uns.obs_height == 720
        assert arguments == {"height": 720, "fps": 60}
        calls.append(operation)
        uns.obs_height = arguments["height"]
        uns.obs_fps = arguments["fps"]
        return 2

    sent = []

    async def send(content, **kwargs):
        sent.append(content)

    interaction = SimpleNamespace(
        client=SimpleNamespace(
            dman=SimpleNamespace(uns=uns, request=request), config=config
        ),
        response=SimpleNamespace(defer=lambda **kwargs: asyncio.sleep(0)),
        followup=SimpleNamespace(send=send),
    )

    asyncio.run(change_obs_video(interaction, "obs_height", 720))

    assert calls == ["settings", "prepare"]
    assert uns.obs_height == 720
    assert config["obs_height"] == 720
    assert "Applied to OBS." in sent[0]


def test_web_video_commands_apply_through_cystream_before_persisting():
    import asyncio

    from cynthia.bot.applications.stream import web_framerate, web_resolution

    class ReadOnlyState:
        def __setattr__(self, key, value):
            raise AssertionError("Bot must not write stream snapshots")

    class Config(dict):
        def set(self, key, value):
            self[key] = value

    calls = []

    async def request(peer, operation, **arguments):
        calls.append(("request", peer, operation, arguments))

    async def defer(**kwargs):
        calls.append(("defer", kwargs))

    async def respond(content, **kwargs):
        calls.append(("response", content, kwargs))

    async def followup(content, **kwargs):
        calls.append(("followup", content, kwargs))

    config = Config()
    interaction = SimpleNamespace(
        client=SimpleNamespace(
            dman=SimpleNamespace(uns=ReadOnlyState(), request=request), config=config
        ),
        response=SimpleNamespace(send_message=respond, defer=defer),
        followup=SimpleNamespace(send=followup),
    )
    asyncio.run(web_framerate.callback(interaction, 24))
    asyncio.run(web_resolution.callback(interaction, 480))
    assert calls[0:2] == [
        ("defer", {"thinking": True}),
        ("request", "CYStream", "settings", {"web_fps": 24}),
    ]
    assert calls[2][0] == "followup" and "24 fps" in calls[2][1]
    assert calls[3:5] == [
        ("defer", {"thinking": True}),
        ("request", "CYStream", "settings", {"web_height": 480}),
    ]
    assert calls[5][0] == "followup" and "480p" in calls[5][1]
    assert config == {"web_fps": 24, "web_height": 480}

    calls.clear()
    asyncio.run(web_framerate.callback(interaction))
    asyncio.run(web_resolution.callback(interaction))
    assert len(calls) == 2
    assert all(
        call[0] == "response" and call[2] == {"ephemeral": True} for call in calls
    )
    assert "Web frame rate" in calls[0][1]
    assert "Web resolution" in calls[1][1]


@pytest.mark.parametrize(
    "command_name,value", [("web_framerate", 24), ("web_resolution", 480)]
)
def test_web_video_command_defers_before_service_failure(command_name, value):
    import asyncio

    from discord import app_commands

    from cynthia.bot.applications import stream
    from cynthia.utils.ipc import DaemonUnavailable

    calls = []

    async def defer(**kwargs):
        calls.append("defer")

    async def request(*args, **kwargs):
        calls.append("request")
        raise DaemonUnavailable("offline")

    interaction = SimpleNamespace(
        client=SimpleNamespace(dman=SimpleNamespace(request=request), config=Mock()),
        response=SimpleNamespace(defer=defer),
    )
    with pytest.raises(app_commands.CheckFailure, match="offline"):
        asyncio.run(getattr(stream, command_name).callback(interaction, value))
    assert calls == ["defer", "request"]
    interaction.client.config.set.assert_not_called()


def test_twitch_start_and_stop_wait_for_a_confirming_button_press():
    import asyncio

    from cynthia.bot.applications import twitch

    calls = []
    state = {"streaming": False}

    def status():
        return {
            "streaming": state["streaming"],
            "stream_seconds": 60,
            "bytes": 0,
            "total_frames": 1,
            "skipped_frames": 0,
            "congestion": 0.0,
            "reconnecting": False,
        }

    async def request(peer, operation, **arguments):
        arguments.pop("timeout", None)
        if operation == "status" and peer == "OBSDaemon":
            return status()
        if operation == "needs_authorization" and peer == "TwitchDaemon":
            return False
        if operation == "prepare":
            calls.append("prepare")
            return 0
        if operation == "set_stream_key":
            assert arguments == {
                "key": "k",
                "bandwidth_test": False,
                "bitrate_kbps": 6000,
            }
            calls.append("key")
            return None
        if operation == "start_stream":
            calls.append("start")
            state["streaming"] = True
            return None
        if operation == "stop_stream":
            calls.append("stop")
            state["streaming"] = False
            return None
        raise AssertionError((peer, operation, arguments))

    client = SimpleNamespace(
        dman=SimpleNamespace(uns=SimpleNamespace(), request=request),
        config={},
        env={"TWITCH_STREAM_KEY": "k", "TWITCH_CHANNEL": "serena"},
    )

    def press(user_id):
        """A button interaction from `user_id`; returns it and its replies."""
        replies = []

        async def edit(**kwargs):
            replies.append(kwargs["view"])

        async def send_message(text, **kwargs):
            replies.append(text)

        response = SimpleNamespace(edit_message=edit, send_message=send_message)
        return replies, SimpleNamespace(
            client=client,
            user=SimpleNamespace(id=user_id),
            response=response,
            edit_original_response=edit,
        )

    def text(view):
        return " ".join(
            c.content for c in view.walk_children() if hasattr(c, "content")
        )

    async def ask(command):
        """Run a command and return the ConfirmView it sent."""
        sent = []

        async def defer(**kwargs):
            pass

        async def send(content=None, **kwargs):
            sent.append(kwargs.get("view") or content)

        await command.callback(
            SimpleNamespace(
                client=client,
                user=SimpleNamespace(id=1),
                response=SimpleNamespace(defer=defer),
                followup=SimpleNamespace(send=send),
            )
        )
        return sent[0]

    async def run():
        view = await ask(twitch.start)
        assert isinstance(view, twitch.ConfirmView) and calls == []
        replies, stranger = press(2)
        assert not await view.interaction_check(stranger)
        assert "Only whoever ran" in replies[0]
        replies, owner = press(1)
        await view.cancel(owner)
        assert calls == [] and "wasn't started" in text(replies[-1])

        view = await ask(twitch.start)
        replies, owner = press(1)
        assert await view.interaction_check(owner)
        await view.confirm(owner)
        assert calls == ["prepare", "key", "start"]
        assert "Streaming to Twitch" in text(replies[-1])
        assert "https://twitch.tv/serena" in text(replies[-1])

        view = await ask(twitch.stop)
        assert calls == ["prepare", "key", "start"]
        assert "Stop the Twitch stream?" in text(view)
        replies, owner = press(1)
        await view.confirm(owner)
        assert calls == ["prepare", "key", "start", "stop"]
        assert "Stream stopped" in text(replies[-1])
        assert view.is_finished()

    asyncio.run(run())
