import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cynthia.bot.bot import Bot


def test_notification_failure_does_not_stop_later_delivery():
    async def events():
        yield {"kind": "owner_notice", "text": "first"}
        yield {"kind": "owner_notice", "text": "second", "alert": True}

    bot = SimpleNamespace(
        wait_until_ready=AsyncMock(),
        dman=SimpleNamespace(events=events),
        messenger=SimpleNamespace(
            msg_owner=AsyncMock(side_effect=[RuntimeError(), None])
        ),
    )
    asyncio.run(Bot.deliver_daemon_events(bot))
    assert bot.messenger.msg_owner.await_count == 2
    bot.messenger.msg_owner.assert_awaited_with("second", alert=True)


def test_plugin_notice_handlers_deliver_and_retry_failures():
    async def run():
        from cynthia.utils.plugin_events import NoticeHandlers

        payload = {"kind": "example.notice", "message": "hello"}
        event = {"kind": "owner_notice", "text": payload}

        async def events():
            yield event
            yield event

        handler = AsyncMock(side_effect=[RuntimeError("disconnected"), None])
        handlers = NoticeHandlers()
        handlers.register("example.notice", handler)
        bot = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            daemon_notice_handlers=handlers,
            dman=SimpleNamespace(events=events, retry_event=AsyncMock()),
            messenger=SimpleNamespace(msg_owner=AsyncMock()),
        )
        await Bot.deliver_daemon_events(bot)
        assert handler.await_count == 2
        bot.dman.retry_event.assert_awaited_once_with(event)
        bot.messenger.msg_owner.assert_not_awaited()

    asyncio.run(run())


def test_unhandled_structured_notice_is_ignored():
    async def events():
        yield {"kind": "owner_notice", "text": {"kind": "example.unknown"}}

    bot = SimpleNamespace(
        wait_until_ready=AsyncMock(),
        dman=SimpleNamespace(events=events, request=AsyncMock()),
        messenger=SimpleNamespace(msg_owner=AsyncMock()),
    )
    asyncio.run(Bot.deliver_daemon_events(bot))
    bot.dman.request.assert_not_awaited()
    bot.messenger.msg_owner.assert_not_awaited()


def test_twitch_notification_preserves_embed_format():
    async def events():
        yield {
            "kind": "owner_notice",
            "text": {
                "title": "Twitch chat: Viewer",
                "description": "message",
                "color": 0x9146FF,
            },
        }

    bot = SimpleNamespace(
        wait_until_ready=AsyncMock(),
        dman=SimpleNamespace(events=events),
        messenger=SimpleNamespace(msg_owner=AsyncMock()),
    )
    asyncio.run(Bot.deliver_daemon_events(bot))
    embed = bot.messenger.msg_owner.await_args.args[0]
    assert embed.title == "Twitch chat: Viewer"
    assert embed.description == "message"


def test_shiny_notification_retries_are_deduplicated_after_acceptance():
    from collections import OrderedDict

    import pytest

    from cynthia.daemons.dman import DMan

    async def run():
        dman = DMan.__new__(DMan)
        dman.endpoints = {"Bot": "unused", "CVDaemon": "unused"}
        dman._events = asyncio.Queue(maxsize=1)
        dman._notice_ids = OrderedDict()
        notice = {"kind": "cv.shiny", "event_id": "event-1"}
        assert await dman._notify_event("CVDaemon", notice) == {"accepted": True}
        assert await dman._notify_event("CVDaemon", notice) == {"accepted": True}
        assert dman._events.qsize() == 1
        with pytest.raises(asyncio.QueueFull):
            await dman._notify_event(
                "CVDaemon", {"kind": "cv.shiny", "event_id": "event-2"}
            )
        dman._events.get_nowait()
        await dman._notify_event(
            "CVDaemon", {"kind": "cv.shiny", "event_id": "event-2"}
        )
        assert dman._events.qsize() == 1

    asyncio.run(run())


def test_configuration_result_reports_runtime_failure():
    async def run():
        async def apply():
            await asyncio.sleep(0)

        bot = SimpleNamespace(
            test_mode=False,
            _config_task=asyncio.create_task(apply()),
            _config_failures={"OBSDaemon": "unavailable"},
        )
        assert await Bot.config_update_result(bot) == {"OBSDaemon": "unavailable"}

    asyncio.run(run())


def test_config_failure_after_ready_triggers_owner_report(monkeypatch):
    from unittest.mock import Mock

    from cynthia.views import plugins

    async def run():
        report = AsyncMock()
        monkeypatch.setattr(plugins, "report_plugins", report)
        bot = SimpleNamespace(
            _config_pending={"worker": {}},
            dman=SimpleNamespace(
                configure=AsyncMock(return_value={"Worker": "sensitive details"})
            ),
            plugins=object(),
            is_ready=Mock(return_value=True),
            _startup_config_errors_reported={"Worker"},
        )
        await Bot.apply_daemon_config(bot)
        assert bot.dman._startup_configuration_failures == {
            "Worker": "sensitive details"
        }
        assert bot._startup_config_errors_reported == set()
        report.assert_awaited_once_with(bot, startup=False)

    asyncio.run(run())
