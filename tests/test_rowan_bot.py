import asyncio
import json
import os
import signal
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.ext import commands

from cynthia.bot.applications import control
from cynthia.bot.bot import Bot
from cynthia.utils import rowan as rowan_module
from cynthia.utils.ipc import DaemonTimeout, DaemonUnavailable
from cynthia.utils.rowan import Rowan, RowanBusyError, RowanError, heartbeat


def interaction(rowan=None):
    client = SimpleNamespace(rowan=rowan, rowan_reboot_supervised=False)
    client.__aexit__ = AsyncMock()
    return SimpleNamespace(
        client=client,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


@pytest.mark.parametrize(
    "action,fresh,clears",
    [
        ("restart", None, False),
        ("restart", True, True),
        ("shutdown", None, True),
        ("shutdown", False, False),
    ],
)
def test_lifecycle_fresh_resets_only_when_requested(monkeypatch, action, fresh, clears):
    async def run():
        ctx = interaction()
        state = SimpleNamespace(reset=Mock())
        ctx.client.dman = SimpleNamespace(process_state=state)
        monkeypatch.setattr(control, "prepare_shutdown", AsyncMock())
        monkeypatch.setattr(control, "prepare_restart", AsyncMock())
        callback = getattr(control, action).callback
        if fresh is None:
            await callback(ctx)
        else:
            await callback(ctx, fresh=fresh)
        assert state.reset.call_count == int(clears)
        ctx.client.__aexit__.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    "action,force", [("restart", False), ("reboot", False), ("reboot", True)]
)
@pytest.mark.parametrize("ack", [True, False])
def test_lifecycle_rowan_acknowledgement(monkeypatch, action, force, ack):
    async def run():
        events = []
        guard = SimpleNamespace(intent=AsyncMock())
        if not ack:
            guard.intent.side_effect = RowanError("lost reply")
        ctx = interaction(guard)

        async def close(*args):
            events.append("close")

        ctx.client.__aexit__.side_effect = close
        monkeypatch.setattr(control, "prepare_restart", AsyncMock())
        monkeypatch.setattr(control.asyncio, "create_subprocess_exec", AsyncMock())
        if action == "restart":
            await control.restart.callback(ctx)
        else:
            await control.reboot.callback(ctx, graceful=not force)
        guard.intent.assert_awaited_once_with(action, force=force)
        assert events == (["close"] if ack and not force else [])
        assert getattr(ctx.client, "rowan_checkpoint_allowed", False) is ack
        assert ctx.client.rowan_reboot_supervised == (ack and action == "reboot")
        control.asyncio.create_subprocess_exec.assert_not_awaited()
        if not ack:
            assert "outcome is unknown" in ctx.followup.send.await_args.args[0]
            assert "Do not retry" in ctx.followup.send.await_args.args[0]

    asyncio.run(run())


@pytest.mark.parametrize("with_rowan", [False, True])
def test_reboot_defaults_to_graceful_cleanup(monkeypatch, with_rowan):
    assert next(p for p in control.reboot.parameters if p.name == "graceful").default

    async def run():
        guard = SimpleNamespace(intent=AsyncMock()) if with_rowan else None
        ctx = interaction(guard)
        monkeypatch.setattr(control, "prepare_restart", AsyncMock())
        spawn = AsyncMock()
        monkeypatch.setattr(control.asyncio, "create_subprocess_exec", spawn)

        await control.reboot.callback(ctx)

        ctx.client.__aexit__.assert_awaited_once()
        spawn.assert_not_awaited()
        if guard:
            guard.intent.assert_awaited_once_with("reboot", force=False)

    asyncio.run(run())


@pytest.mark.parametrize("ack", [True, False])
def test_shutdown_always_stops_stream_after_rowan_attempt(monkeypatch, ack):
    async def run():
        events = []

        async def intent(*args, **kwargs):
            events.append("intent")
            if not ack:
                raise RowanError("lost reply")

        ctx = interaction(SimpleNamespace(intent=intent))
        ctx.client.__aexit__.side_effect = lambda *args: events.append("close")
        monkeypatch.setattr(
            control,
            "prepare_shutdown",
            AsyncMock(side_effect=lambda *_: events.append("stop")),
        )
        await control.shutdown.callback(ctx)
        assert events == ["intent", "stop", "close"]
        if not ack:
            assert (
                "independent safety is not confirmed"
                in ctx.followup.send.await_args.args[0]
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "error",
    [DaemonUnavailable("offline"), DaemonTimeout("timeout"), RuntimeError("failed")],
)
def test_acknowledged_shutdown_continues_after_obs_ipc_failure(monkeypatch, error):
    async def run():
        ctx = interaction(SimpleNamespace(intent=AsyncMock()))
        hooks = AsyncMock(side_effect=error)
        monkeypatch.setattr(control, "run_plugin_hooks", hooks)

        await control.shutdown.callback(ctx)

        hooks.assert_awaited_once_with(ctx.client, "on_shutdown", propagate=True)
        ctx.client.__aexit__.assert_awaited_once()
        message = ctx.followup.send.await_args.args[0]
        assert "not confirmed" in message
        assert "Rowan" in message and "fallback" in message
        assert "continuing bot cleanup" in message

    asyncio.run(run())


@pytest.mark.parametrize("rowan_enabled", [False, True])
def test_unconfirmed_shutdown_preserves_obs_failure(monkeypatch, rowan_enabled):
    async def run():
        rowan = (
            SimpleNamespace(intent=AsyncMock(side_effect=RowanError("unknown")))
            if rowan_enabled
            else None
        )
        ctx = interaction(rowan)
        hooks = AsyncMock(side_effect=DaemonUnavailable("offline"))
        monkeypatch.setattr(control, "run_plugin_hooks", hooks)
        with pytest.raises(DaemonUnavailable):
            await control.shutdown.callback(ctx)
        hooks.assert_awaited_once_with(ctx.client, "on_shutdown", propagate=True)
        ctx.client.__aexit__.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["shutdown", "restart", "reboot"])
def test_busy_intent_refuses_without_local_action(monkeypatch, action):
    async def run():
        guard = SimpleNamespace(intent=AsyncMock(side_effect=RowanBusyError()))
        ctx = interaction(guard)
        monkeypatch.setattr(control, "prepare_shutdown", AsyncMock())
        monkeypatch.setattr(control, "prepare_restart", AsyncMock())
        monkeypatch.setattr(control.asyncio, "create_subprocess_exec", AsyncMock())
        await getattr(control, action).callback(ctx)
        ctx.client.__aexit__.assert_not_awaited()
        control.prepare_shutdown.assert_not_awaited()
        control.prepare_restart.assert_not_awaited()
        control.asyncio.create_subprocess_exec.assert_not_awaited()
        message = ctx.followup.send.await_args.args[0]
        assert "without committing" in message
        assert "may retry" in message
        assert not ctx.client.rowan_reboot_supervised

    asyncio.run(run())


def test_heartbeat_uses_published_health_snapshot():
    dman = SimpleNamespace(
        rowan_health={
            "frame_age_seconds": 3.2,
            "capture_frozen": True,
            "capture_no_signal": True,
            "type": "intent",
            "daemon_failures": "not trusted",
        },
        rowan_failures=[
            {"incident_id": "1", "daemon": "CV", "reason": "dead", "exhausted": True},
        ],
    )
    msg = heartbeat(dman)
    assert msg["type"] == "heartbeat"
    assert msg["frame_age_seconds"] == 3.2
    assert msg["capture_frozen"] is True
    assert msg["capture_no_signal"] is True
    assert msg["daemon_failures"] == dman.rowan_failures
    unknown = heartbeat(SimpleNamespace())
    assert "frame_age_seconds" not in unknown
    assert "capture_frozen" not in unknown
    assert "capture_no_signal" not in unknown
    dman.rowan_health = {"capture_no_signal": False}
    assert heartbeat(dman)["capture_no_signal"] is False


def test_heartbeat_does_not_read_capture_hardware_or_proxy():
    class Manager:
        rowan_health = {"capture_no_signal": False}

        @property
        def ring(self):
            raise AssertionError("capture must come from the snapshot")

        @property
        def freeze_watch(self):
            raise AssertionError("capture must come from the snapshot")

        @property
        def rowan_capture_no_signal(self):
            raise AssertionError("capture must come from the snapshot")

    assert heartbeat(Manager()) == {"type": "heartbeat", "capture_no_signal": False}


def test_unix_protocol_and_uncertain_intent_is_not_retried(monkeypatch):
    async def run():
        path = f".rowan-test-{os.getpid()}.sock"
        received = []

        async def handle(reader, writer):
            received.append(json.loads(await reader.readline()))
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(handle, path)
        try:
            guard = Rowan(path)
            await guard.request(
                {"type": "heartbeat", "frame_age_seconds": None, "capture_frozen": None}
            )
            await guard.intent("reboot", force=True)
            assert received == [
                {
                    "type": "heartbeat",
                    "frame_age_seconds": None,
                    "capture_frozen": None,
                },
                {"type": "intent", "action": "reboot", "force": True},
            ]
            with pytest.raises(RowanError):
                await guard.intent("reboot", force=True)
        finally:
            server.close()
            await server.wait_closed()
            os.unlink(path)

        guard = Rowan(path)
        with pytest.raises(RowanError):
            await guard.intent("restart")
        with pytest.raises(RowanError, match="already attempted"):
            await guard.intent("restart")

    asyncio.run(run())


def test_busy_intent_can_be_retried_on_same_rowan():
    async def run():
        path = f".rowan-test-{os.getpid()}.sock"
        received = []

        async def handle(reader, writer):
            received.append(json.loads(await reader.readline()))
            writer.write(
                b'{"ok":false,"error":"busy"}\n'
                if len(received) == 1
                else b'{"ok":true}\n'
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(handle, path)
        try:
            guard = Rowan(path)
            with pytest.raises(RowanBusyError):
                await guard.intent("restart")
            await guard.intent("restart")
            assert received == [
                {"type": "intent", "action": "restart", "force": False},
                {"type": "intent", "action": "restart", "force": False},
            ]
            with pytest.raises(RowanError, match="already attempted"):
                await guard.intent("restart")
        finally:
            server.close()
            await server.wait_closed()
            os.unlink(path)

    asyncio.run(run())


def test_invalid_or_timed_out_rowan_reply(monkeypatch):
    async def run():
        path = f".rowan-test-{os.getpid()}.sock"
        handlers = []

        async def handle(reader, writer):
            handlers.append(asyncio.current_task())
            await reader.readline()
            if len(handlers) == 1:
                writer.write(b'{"ok":false}\n')
                await writer.drain()
            else:
                await asyncio.sleep(0.2)
            writer.close()

        monkeypatch.setattr(rowan_module, "REQUEST_SECONDS", 0.05)
        server = await asyncio.start_unix_server(handle, path)
        try:
            negative = Rowan(path)
            with pytest.raises(RowanError):
                await negative.intent("restart")
            with pytest.raises(RowanError, match="already attempted"):
                await negative.intent("restart")
            timeout = Rowan(path)
            with pytest.raises(RowanError):
                await timeout.intent("reboot")
            with pytest.raises(RowanError, match="already attempted"):
                await timeout.intent("reboot")
        finally:
            server.close()
            await server.wait_closed()
            await asyncio.gather(*handlers)
            os.unlink(path)

    asyncio.run(run())


def test_publisher_runs_on_event_loop_and_recovers_after_failure(monkeypatch):
    async def run():
        messages = []
        loop = asyncio.get_running_loop()
        complete = asyncio.Event()

        async def send(message):
            assert asyncio.get_running_loop() is loop
            messages.append(message)
            if len(messages) == 1:
                raise RowanError("offline")
            complete.set()

        async def tick(_):
            await original_sleep(0)

        original_sleep = asyncio.sleep
        monkeypatch.setattr(rowan_module.asyncio, "sleep", tick)
        task = asyncio.create_task(
            rowan_module.publish_heartbeats(
                SimpleNamespace(request=send), SimpleNamespace()
            )
        )
        try:
            await asyncio.wait_for(complete.wait(), 1)
            assert all(message["type"] == "heartbeat" for message in messages)
            assert all("frame_age_seconds" not in message for message in messages)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_heartbeat_outage_alert_and_recovery_are_nonblocking(monkeypatch):
    async def run():
        original_sleep = asyncio.sleep
        now = 0
        failing = True
        outage_started = asyncio.Event()
        release = asyncio.Event()
        recovered = asyncio.Event()
        messages = []

        async def tick(_):
            await original_sleep(0.001)

        async def request(message):
            nonlocal now
            now += 1
            if failing:
                raise RowanError("offline")
            return {"ok": True}

        async def send(text):
            messages.append(text)
            if len(messages) == 1:
                outage_started.set()
                await release.wait()
            else:
                recovered.set()

        monkeypatch.setattr(rowan_module.asyncio, "sleep", tick)
        task = asyncio.create_task(
            rowan_module.publish_heartbeats(
                SimpleNamespace(request=request),
                SimpleNamespace(),
                send,
                clock=lambda: now,
            )
        )
        try:
            await asyncio.wait_for(outage_started.wait(), 1)
            assert now >= 11
            before = now
            await original_sleep(0.02)
            assert now > before
            assert len(messages) == 1
            failing = False
            release.set()
            await asyncio.wait_for(recovered.wait(), 1)
            await original_sleep(0.02)
            assert len(messages) == 2
            assert "not been acknowledged" in messages[0]
            assert "acknowledged again" in messages[1]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_short_heartbeat_outage_does_not_alert(monkeypatch):
    async def run():
        original_sleep = asyncio.sleep
        now = 0
        done = asyncio.Event()
        send = AsyncMock()

        async def tick(_):
            await original_sleep(0.001)

        async def request(message):
            nonlocal now
            now += 1
            if now <= 5:
                raise RowanError("offline")
            if now >= 12:
                done.set()
            return {"ok": True}

        monkeypatch.setattr(rowan_module.asyncio, "sleep", tick)
        task = asyncio.create_task(
            rowan_module.publish_heartbeats(
                SimpleNamespace(request=request),
                SimpleNamespace(),
                send,
                clock=lambda: now,
            )
        )
        try:
            await asyncio.wait_for(done.wait(), 1)
            send.assert_not_awaited()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_heartbeat_alert_delivery_failure_is_retried_without_false_recovery(
    monkeypatch,
):
    async def run():
        original_sleep = asyncio.sleep
        now = 0
        attempts = []
        delivered = asyncio.Event()

        async def tick(_):
            await original_sleep(0.001)

        async def request(message):
            nonlocal now
            now += 1
            raise RowanError("offline")

        async def send(text):
            attempts.append((now, text))
            if len(attempts) == 1:
                raise RuntimeError("Discord unavailable")
            delivered.set()

        monkeypatch.setattr(rowan_module.asyncio, "sleep", tick)
        task = asyncio.create_task(
            rowan_module.publish_heartbeats(
                SimpleNamespace(request=request),
                SimpleNamespace(),
                send,
                clock=lambda: now,
            )
        )
        try:
            await asyncio.wait_for(delivered.wait(), 1)
            assert attempts[1][0] - attempts[0][0] >= 10
            assert all("not been acknowledged" in text for _, text in attempts)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_notice_delivery_retries_without_blocking_heartbeats(monkeypatch):
    async def run():
        original_sleep = asyncio.sleep
        sending = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        heartbeats = 0
        deliveries = []
        acknowledgments = []

        async def tick(_):
            await original_sleep(0.01)

        async def request(message):
            nonlocal heartbeats
            if message["type"] == "heartbeat":
                heartbeats += 1
                notice = {"id": "incident", "text": "Stream recovered"}
                return {"ok": True, "notices": [notice, notice, {}, None]}
            acknowledgments.append(message)
            if len(acknowledgments) == 1:
                raise RowanError("lost ack")
            finished.set()
            return {"ok": True}

        async def send(text):
            deliveries.append(text)
            if len(deliveries) == 1:
                sending.set()
                await release.wait()
                raise RuntimeError("Discord unavailable")

        monkeypatch.setattr(rowan_module.asyncio, "sleep", tick)
        task = asyncio.create_task(
            rowan_module.publish_heartbeats(
                SimpleNamespace(request=request), SimpleNamespace(), send
            )
        )
        try:
            await asyncio.wait_for(sending.wait(), 1)
            await original_sleep(0.05)
            assert heartbeats > 1
            assert len(deliveries) == 1
            assert not acknowledgments
            release.set()
            await asyncio.wait_for(finished.wait(), 1)
            await original_sleep(0.03)
            assert deliveries == ["Stream recovered", "Stream recovered"]
            assert acknowledgments == [
                {"type": "ack_notice", "id": "incident"},
                {"type": "ack_notice", "id": "incident"},
            ]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_cancelled_notice_is_not_acknowledged(monkeypatch):
    async def run():
        started = asyncio.Event()
        requests = []

        async def request(message):
            requests.append(message)
            return {"ok": True, "notices": [{"id": "1", "text": "alert"}]}

        async def send(text):
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(
            rowan_module.publish_heartbeats(
                SimpleNamespace(request=request), SimpleNamespace(), send
            )
        )
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert all(message["type"] != "ack_notice" for message in requests)

    asyncio.run(run())


def test_rowan_rejects_oversized_reply():
    async def run():
        path = f".rowan-test-{os.getpid()}.sock"

        async def handle(reader, writer):
            await reader.readline()
            writer.write(b" " * (rowan_module.MAX_MESSAGE + 1) + b"\n")
            try:
                await writer.drain()
            except ConnectionError:
                pass
            writer.close()

        server = await asyncio.start_unix_server(handle, path)
        try:
            with pytest.raises(RowanError):
                await Rowan(path).intent("restart")
        finally:
            server.close()
            await server.wait_closed()
            os.unlink(path)

    asyncio.run(run())


def test_main_does_not_duplicate_rowan_reboot(monkeypatch, tmp_path):
    import cynthia.__main__ as main
    from cynthia.exceptions import ExitCynthia

    monkeypatch.chdir(tmp_path)
    for supervised in (False, True):
        bot = SimpleNamespace(
            kill_reason=(ExitCynthia, ExitCynthia("Reboot"), None),
            rowan_reboot_supervised=supervised,
            config=SimpleNamespace(dict=lambda: {}),
            perms=SimpleNamespace(dict=lambda: {}),
            run=Mock(),
        )
        context = SimpleNamespace(
            drive_path=None,
            env=SimpleNamespace(DISCORD_BOT_TOKEN="test", OTP_SECRET=None),
            update_config=Mock(),
        )
        reboot = Mock()
        monkeypatch.setattr(main, "Context", lambda args, plugins=None: context)
        monkeypatch.setattr(main, "Bot", lambda context: bot)
        monkeypatch.setattr(main, "log_to_file", lambda path: None)
        monkeypatch.setattr(main.subprocess, "run", reboot)
        monkeypatch.setattr("sys.argv", ["cynthia"])
        with pytest.raises(SystemExit):
            main.main()
        assert reboot.call_count == int(not supervised)


def test_main_starts_after_plugin_installation_failure(monkeypatch, tmp_path):
    import cynthia.__main__ as main
    from cynthia.exceptions import ExitCynthia
    from cynthia.plugins import PluginError, PluginManager

    monkeypatch.chdir(tmp_path)
    (tmp_path / "plugins.toml").write_text("plugins = []\n")
    bot = SimpleNamespace(
        kill_reason=(ExitCynthia, ExitCynthia("Reboot"), None),
        rowan_reboot_supervised=True,
        config=SimpleNamespace(dict=lambda: {}),
        perms=SimpleNamespace(dict=lambda: {}),
        run=Mock(),
    )
    context = SimpleNamespace(
        drive_path=None,
        env=SimpleNamespace(DISCORD_BOT_TOKEN="test", OTP_SECRET=None),
        update_config=Mock(),
    )
    monkeypatch.setattr("cynthia.plugins.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        PluginManager,
        "_run_as_owner",
        Mock(side_effect=PluginError("installation failed")),
    )

    def make_context(args, plugins=None):
        context.plugins = plugins
        return context

    monkeypatch.setattr(main, "Context", make_context)
    monkeypatch.setattr(main, "Bot", lambda context: bot)
    monkeypatch.setattr(main, "log_to_file", lambda path: None)
    monkeypatch.setattr("sys.argv", ["cynthia"])
    with pytest.raises(SystemExit) as result:
        main.main()
    assert result.value.code == 0
    assert context.plugins.errors["plugins"] == "installation failed"
    bot.run.assert_called_once()


def test_heartbeat_continues_during_cleanup_and_is_cancelled_after():
    async def run():
        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot._dman_monitor_task = None
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())
        running = asyncio.Event()
        stopped = asyncio.Event()

        async def publisher():
            try:
                running.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def cleanup(_):
            assert running.is_set()
            assert not stopped.is_set()

        bot.onexit = {"dman": cleanup}
        bot._rowan_task = asyncio.create_task(publisher())
        await running.wait()
        await bot.close()
        assert stopped.is_set()
        assert bot._rowan_task is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "enabled,test_mode,allowed,expected",
    [
        (True, False, True, True),
        (False, False, True, False),
        (True, True, True, False),
        (True, False, False, False),
    ],
)
def test_rowan_checkpoint_precedes_daemon_cleanup(
    enabled, test_mode, allowed, expected
):
    async def run():
        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot.rowan = object() if enabled else None
        bot.test_mode = test_mode
        bot.rowan_checkpoint_allowed = allowed
        bot._dman_monitor_task = None
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())
        bot.config = SimpleNamespace(dict=lambda: {"setting": ["new"]})
        bot.perms = SimpleNamespace(dict=lambda: {"owners": [7]})
        events = []
        loop_thread = threading.get_ident()

        def save(config, perms):
            assert threading.get_ident() != loop_thread
            assert config == {"setting": ["new"]}
            assert perms == {"owners": [7]}
            events.append("checkpoint")

        async def cleanup(_):
            events.append("daemon")

        bot._context = SimpleNamespace(update_config=save)
        bot.onexit = {"dman": cleanup}
        await bot.close()
        assert events == (["checkpoint", "daemon"] if expected else ["daemon"])

    asyncio.run(run())


def test_timed_out_checkpoint_reports_and_continues_cleanup(monkeypatch):
    async def run():
        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot.rowan = object()
        bot.test_mode = False
        bot.rowan_checkpoint_allowed = True
        bot._dman_monitor_task = None
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())
        bot.config = SimpleNamespace(dict=lambda: {})
        bot.perms = SimpleNamespace(dict=lambda: {})
        release = threading.Event()
        finished = threading.Event()
        events = []

        def save(*_):
            try:
                release.wait()
            finally:
                finished.set()

        async def cleanup(_):
            events.append("daemon")
            release.set()

        bot._context = SimpleNamespace(update_config=save)
        bot.onexit = {"dman": cleanup}
        monkeypatch.setattr("cynthia.bot.bot.CHECKPOINT_SECONDS", 0.02)
        try:
            await asyncio.wait_for(bot.close(), 1)
            assert events == ["daemon"]
            assert any(
                "unsaved changes may be lost" in call.args[0]
                for call in bot.messenger.msg_owner.await_args_list
            )
        finally:
            release.set()
            await asyncio.to_thread(finished.wait, 1)

    asyncio.run(run())


def test_test_mode_never_uses_rowan(monkeypatch):
    monkeypatch.setenv("CYNTHIA_ROWAN_SOCKET", "/ignored")
    context = SimpleNamespace(
        config=SimpleNamespace(owner=1),
        env={},
        app_meta=None,
        args=None,
        vars=None,
        drive_path=None,
        permsloader=None,
    )
    bot = Bot(context, test_mode=True, test_guild_id=123)
    assert bot.rowan is None


@pytest.mark.parametrize("action", ["restart", "reboot"])
def test_absent_rowan_preserves_graceful_actions(monkeypatch, action):
    async def run():
        ctx = interaction()
        monkeypatch.setattr(control, "prepare_restart", AsyncMock())
        if action == "restart":
            await control.restart.callback(ctx)
        else:
            await control.reboot.callback(ctx, graceful=True)
        ctx.response.send_message.assert_awaited_once()
        ctx.response.defer.assert_not_awaited()
        ctx.client.__aexit__.assert_awaited_once()
        assert not ctx.client.rowan_reboot_supervised

    asyncio.run(run())


@pytest.mark.parametrize(
    "enabled,test_mode", [(True, False), (False, False), (True, True)]
)
def test_rowan_sigterm_schedules_one_cleanup(monkeypatch, enabled, test_mode):
    async def run():
        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot.rowan = SimpleNamespace(intent=AsyncMock()) if enabled else None
        bot.test_mode = test_mode
        bot._rowan_signal_previous = None
        bot._rowan_signal_task = None
        bot._dman_monitor_task = None
        bot.kill_reason = None
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())
        entered = asyncio.Event()
        release = asyncio.Event()
        cleanups = []

        async def cleanup(_):
            cleanups.append("cleanup")
            entered.set()
            await release.wait()

        bot.onexit = {"dman": cleanup}
        loop = asyncio.get_running_loop()
        add = Mock()
        remove = Mock()
        restore = Mock()
        monkeypatch.setattr(loop, "add_signal_handler", add)
        monkeypatch.setattr(loop, "remove_signal_handler", remove)
        monkeypatch.setattr(signal, "signal", restore)
        await bot.__aenter__()
        if enabled and not test_mode:
            add.assert_called_once_with(signal.SIGTERM, bot._rowan_sigterm)
            bot._rowan_sigterm()
            bot._rowan_sigterm()
            await asyncio.wait_for(entered.wait(), 1)
            close = asyncio.create_task(bot.close())
            release.set()
            await close
            await bot._rowan_signal_task
            assert cleanups == ["cleanup"]
            assert bot.kill_reason is None
            bot.rowan.intent.assert_not_awaited()
        else:
            add.assert_not_called()
            release.set()
        await bot.__aexit__(None, None, None)
        if enabled and not test_mode:
            remove.assert_called_once_with(signal.SIGTERM)
            restore.assert_called_once()
        else:
            remove.assert_not_called()
            restore.assert_not_called()

    asyncio.run(run())


def test_shutdown_skips_optional_obs_when_not_installed(monkeypatch):
    async def run():
        from cynthia.bot.applications import control

        monkeypatch.setattr(control, "run_plugin_hooks", AsyncMock())
        client = SimpleNamespace(
            dman=SimpleNamespace(loaded_daemons={}, request=AsyncMock())
        )
        await control.prepare_shutdown(client)
        client.dman.request.assert_not_awaited()

    asyncio.run(run())


def test_shutdown_does_not_skip_unavailable_installed_obs(monkeypatch):
    async def run():
        from cynthia.bot.applications import control

        monkeypatch.setattr(
            control,
            "run_plugin_hooks",
            AsyncMock(side_effect=DaemonUnavailable("offline")),
        )
        client = SimpleNamespace(
            dman=SimpleNamespace(
                loaded_daemons={"OBSDaemon": object()},
                running_daemons={},
                request=AsyncMock(side_effect=DaemonUnavailable("offline")),
            )
        )
        with pytest.raises(DaemonUnavailable):
            await control.prepare_shutdown(client)

    asyncio.run(run())
