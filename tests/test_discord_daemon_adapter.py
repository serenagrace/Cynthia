import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cynthia.bot.bot import Bot
from cynthia.utils.ipc import DaemonUnavailable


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


def test_owner_model_timeout_is_contained_and_worker_is_cancellable():
    class Typing:
        async def __aenter__(self):
            pass

        async def __aexit__(self, *_):
            pass

    async def run():
        message = SimpleNamespace(
            channel=SimpleNamespace(typing=Typing),
            author=SimpleNamespace(display_name="owner"),
            content="hello",
            reply=AsyncMock(),
        )
        queue = asyncio.Queue(maxsize=10)
        queue.put_nowait(message)
        bot = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            _owner_chat_queue=queue,
            dman=SimpleNamespace(
                request=AsyncMock(side_effect=DaemonUnavailable("unavailable"))
            ),
        )
        task = asyncio.create_task(Bot.owner_conversations(bot))
        await asyncio.wait_for(queue.join(), 1)
        message.reply.assert_awaited_once()
        assert "unavailable" in message.reply.await_args.args[0]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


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


def test_shiny_notification_delivers_preview_and_releases_artifact(tmp_path):
    async def run():
        from cynthia.utils.preview import PNG_SIGNATURE

        token = "a" * 32
        directory = tmp_path / "cv-previews"
        directory.mkdir()
        path = directory / f"{token}.png"
        path.write_bytes(PNG_SIGNATURE + b"preview")
        notice = {
            "kind": "cv.shiny",
            "text": "Possible shiny found!",
            "embed": {"title": "Capture", "image": {"url": "attachment://frame.png"}},
            "artifact": {"id": token, "path": str(path)},
        }

        async def events():
            yield {"kind": "owner_notice", "text": notice, "alert": True}

        received = {}

        async def send(text, *, embed, file, alert):
            received.update(
                text=text, title=embed.title, png=file.fp.read(), alert=alert
            )

        bot = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            dman=SimpleNamespace(
                endpoints={"CVDaemon": str(tmp_path / "cv.sock")},
                events=events,
                request=AsyncMock(),
            ),
            messenger=SimpleNamespace(msg_owner=AsyncMock(side_effect=send)),
        )
        await Bot.deliver_daemon_events(bot)
        assert received == {
            "text": "Possible shiny found!",
            "title": "Capture",
            "png": PNG_SIGNATURE + b"preview",
            "alert": True,
        }
        bot.dman.request.assert_awaited_once_with(
            "CVDaemon", "release_preview", artifact_id=token, timeout=2
        )

    asyncio.run(run())


def test_failed_shiny_artifact_delivery_refreshes_preview_on_retry(tmp_path):
    async def run():
        from cynthia.utils.preview import PNG_SIGNATURE

        token = "a" * 32
        folder = tmp_path / "cv-previews"
        folder.mkdir()
        path = folder / f"{token}.png"
        path.write_bytes(PNG_SIGNATURE + b"initial")
        event = {
            "kind": "owner_notice",
            "alert": True,
            "text": {
                "kind": "cv.shiny",
                "text": "Possible shiny found!",
                "embed": {"title": "Capture"},
                "artifact": {"id": token, "path": str(path)},
            },
        }
        queue = asyncio.Queue()
        queue.put_nowait(event)
        delivered = asyncio.Event()

        async def events():
            while True:
                yield await queue.get()

        async def retry(item):
            queue.put_nowait(item)

        async def request(peer, operation, **kwargs):
            if operation == "preview":
                return {"png": PNG_SIGNATURE + b"fresh", "embed": {"title": "Fresh"}}
            assert operation == "release_preview"

        async def send(text, *, embed, file, alert):
            if embed.title == "Capture":
                raise RuntimeError("Discord disconnected")
            assert file.fp.read() == PNG_SIGNATURE + b"fresh"
            delivered.set()

        bot = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            dman=SimpleNamespace(
                endpoints={"CVDaemon": str(tmp_path / "cv.sock")},
                events=events,
                retry_event=retry,
                request=AsyncMock(side_effect=request),
            ),
            messenger=SimpleNamespace(msg_owner=AsyncMock(side_effect=send)),
        )
        task = asyncio.create_task(Bot.deliver_daemon_events(bot))
        try:
            await asyncio.wait_for(delivered.wait(), 1)
            assert bot.dman.request.await_count == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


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
