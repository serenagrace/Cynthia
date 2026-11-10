import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

import cynthia.daemons.twitch.api as twitchapi
from cynthia.daemons.twitch import ChannelInfoTracker, TwitchDaemon
from cynthia.daemons.twitch.api import TwitchAPI
from cynthia.daemons.twitch.chat import TwitchChat
from cynthia.utils.drive import Drive
from cynthia.utils.namespace import Namespace


def confirmed(tracker, game, hunt, start):
    """Observe one detection twice, `confirm_seconds` apart."""
    tracker.observe(game, hunt, start)
    return tracker.observe(game, hunt, start + tracker.confirm_seconds)


def test_tracker_waits_for_a_steady_known_game():
    tracker = ChannelInfoTracker(60)

    assert tracker.observe("Pokémon Shining Pearl", "cresselia", 0) is None
    assert tracker.observe("Pokémon Shining Pearl", "cresselia", 59) is None
    # A trip to HOME restarts the wait
    assert tracker.observe(None, None, 60) is None
    assert tracker.observe("Pokémon Shining Pearl", "cresselia", 61) is None
    assert tracker.observe("Pokémon Shining Pearl", "cresselia", 121) == {
        "game": "Pokémon Shining Pearl",
        "hunt": "cresselia",
    }


def test_tracker_only_changes_the_channel_for_a_new_game_or_hunt():
    tracker = ChannelInfoTracker(
        60, {"game": "Pokémon Shining Pearl", "hunt": "cresselia"}
    )

    # Same game and hunt, e.g. after a restart or a manual edit on Twitch
    assert confirmed(tracker, "Pokémon Shining Pearl", "cresselia", 0) is None
    # Clearing the hunt, then setting the same hunt again
    assert confirmed(tracker, "Pokémon Shining Pearl", None, 100) is None
    assert confirmed(tracker, "Pokémon Shining Pearl", "cresselia", 200) is None
    # A different hunt in the same game
    assert confirmed(tracker, "Pokémon Shining Pearl", "giratina", 300) == {
        "game": "Pokémon Shining Pearl",
        "hunt": "giratina",
    }
    # A different game, with no hunt yet
    assert confirmed(tracker, "Pokémon Brilliant Diamond", None, 400) == {
        "game": "Pokémon Brilliant Diamond",
        "hunt": None,
    }
    tracker.mark_applied({"game": "Pokémon Brilliant Diamond", "hunt": None})
    # After a game change the next hunt is new, even if it was hunted before
    assert confirmed(tracker, "Pokémon Brilliant Diamond", "cresselia", 500) == {
        "game": "Pokémon Brilliant Diamond",
        "hunt": "cresselia",
    }


def make_cog(tmp_path, ns, hunt=None, api=None, config=None):
    cog = TwitchDaemon.__new__(TwitchDaemon)
    cog.context = SimpleNamespace(
        namespaces={"CVDaemon": ns},
        args=SimpleNamespace(hunt=hunt),
        drive=Drive(tmp_path),
        config=config or {},
        uns=SimpleNamespace(),
        env={},
        request=AsyncMock(return_value={"streaming": True}),
        notify=AsyncMock(),
    )
    cog.api = api
    cog.tracker = ChannelInfoTracker(60)
    return cog


@pytest.mark.parametrize("error", [BrokenPipeError, EOFError])
def test_unloading_after_daemon_shutdown_still_cancels_pending_clip(error):
    class ClosedNamespace:
        def __setattr__(self, key, value):
            raise error("Manager already stopped")

    async def run():
        cog = TwitchDaemon.__new__(TwitchDaemon)
        cog.context = SimpleNamespace(uns=ClosedNamespace())
        cog.clip_task = asyncio.create_task(asyncio.Event().wait())
        await cog.shutdown()
        assert cog.clip_task.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_chat_forwarding_uses_only_its_switch_and_excludes_accounts(
    tmp_path, monkeypatch, live, enabled
):
    readers = []

    async def read(chat):
        readers.append(chat)
        await asyncio.Event().wait()

    monkeypatch.setattr(TwitchChat, "run", read)

    async def run():
        delivered = asyncio.Event()
        messages = []

        async def send(message):
            messages.append(message)
            if len(messages) == 2:
                delivered.set()

        context = SimpleNamespace(
            env={"TWITCH_CHANNEL": "#Streamer"},
            config=Namespace({"twitch_forward_chat": enabled, "llm_enabled": False}),
            drive=Drive(tmp_path),
            notify=AsyncMock(side_effect=send),
            request=AsyncMock(return_value={"streaming": live}),
            uns=SimpleNamespace(),
        )
        cog = TwitchDaemon.__new__(TwitchDaemon)
        cog.context = context
        await cog.initialize()
        cog.api = SimpleNamespace(login="owner")
        cog.bot_api = SimpleNamespace(login="CyNtHiABoT", authorized=False)
        await asyncio.sleep(0)
        message = {"login": "viewer", "user": "Viewer", "text": "hello"}
        if enabled:
            for login in (
                "Streamer",
                "OWNER",
                "cynthiabot",
                "StReAmElEmEnTs",
                "nightbot",
                "viewer",
            ):
                readers[0].handle(
                    f":{login}!{login}@host PRIVMSG #streamer :@everyone hello"
                )
            readers[0].handle(":tmi.twitch.tv CLEARCHAT #streamer")
            await asyncio.wait_for(delivered.wait(), 1)
            assert [message["title"] for message in messages] == [
                "Twitch chat: nightbot",
                "Twitch chat: viewer",
            ]
            assert all(
                message["description"] == "@everyone hello" for message in messages
            )
            assert all(message["footer"]["text"] == "#Streamer" for message in messages)
            assert all(
                message["url"] == "https://twitch.tv/Streamer" for message in messages
            )
        else:
            # Overlay/LLM still share one reader while DMs are disabled.
            assert len(readers) == 1
            cog.queue_chat("message", message)
            await asyncio.sleep(0)
            assert not messages
        context.request.assert_not_awaited()
        pending = [task for task in (cog.chat_task, cog.forward_task) if task]
        await cog.shutdown()
        await asyncio.gather(*pending, return_exceptions=True)
        assert all(task.cancelled() for task in pending)

    asyncio.run(run())


def test_chat_forwarding_toggle_discards_pending_messages_and_unloads(
    tmp_path, monkeypatch
):
    async def read(chat):
        await asyncio.Event().wait()

    monkeypatch.setattr(TwitchChat, "run", read)

    async def run():
        delivered = asyncio.Event()
        context = SimpleNamespace(
            env={"TWITCH_CHANNEL": "streamer"},
            config=Namespace({}),
            drive=Drive(tmp_path),
            notify=AsyncMock(side_effect=lambda _: delivered.set()),
            uns=SimpleNamespace(),
        )
        cog = TwitchDaemon.__new__(TwitchDaemon)
        cog.context = context
        await cog.initialize()
        cog.queue_chat("message", {"login": "viewer", "user": "V", "text": "old"})
        old_tasks = (cog.forward_task,)
        cog.sync_forwarding(on=False)
        await asyncio.gather(*old_tasks, return_exceptions=True)
        cog.sync_forwarding(on=True)
        cog.queue_chat("message", {"login": "viewer", "user": "V", "text": "new"})
        await asyncio.wait_for(delivered.wait(), 1)
        assert context.notify.await_count == 1
        assert context.notify.await_args.args[0]["description"] == "new"
        pending = (cog.chat_task, cog.forward_task)
        await cog.shutdown()
        assert all(task.cancelled() for task in pending)

    asyncio.run(run())


def test_chat_forwarding_survives_a_failed_discord_delivery(tmp_path, monkeypatch):
    async def read(chat):
        await asyncio.Event().wait()

    monkeypatch.setattr(TwitchChat, "run", read)

    async def run():
        delivered = asyncio.Event()

        async def send(message):
            if message["description"] == "first":
                raise RuntimeError("Discord unavailable")
            delivered.set()

        context = SimpleNamespace(
            env={"TWITCH_CHANNEL": "streamer"},
            config=Namespace({}),
            drive=Drive(tmp_path),
            notify=AsyncMock(side_effect=send),
            uns=SimpleNamespace(),
        )
        cog = TwitchDaemon.__new__(TwitchDaemon)
        cog.context = context
        await cog.initialize()
        for text in ("first", "second"):
            cog.queue_chat(
                "message", {"login": "viewer", "user": "Viewer", "text": text}
            )
        await asyncio.wait_for(delivered.wait(), 1)
        assert context.notify.await_count == 2
        pending = (cog.chat_task, cog.forward_task)
        await cog.shutdown()
        await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(run())


def test_cog_only_detects_known_games_that_are_playing(tmp_path):
    ns = SimpleNamespace(
        playing=True, home=False, game="Pokémon Shining Pearl", self_encounter=True
    )
    cog = make_cog(tmp_path, ns, hunt="cresselia")

    assert cog.detected() == ("Pokémon Shining Pearl", "cresselia", True)
    ns.game = "Pokem0n Shnng Prl"
    assert cog.detected() == (None, None, False)
    ns.game, ns.home, ns.playing = "Pokémon Shining Pearl", True, False
    assert cog.detected() == (None, None, False)


def test_cog_apply_skips_an_unknown_category_and_saves_state(tmp_path):
    calls = []

    class FakeAPI:
        async def find_category(self, name):
            return None

        async def update_channel(self, game_id=None, title=None):
            calls.append((game_id, title))

    cog = make_cog(tmp_path, None, api=FakeAPI())
    change = {"game": "Pokémon Shining Pearl", "hunt": "cresselia"}

    asyncio.run(cog.apply(change, self_encounter=True))

    assert calls == [(None, "Looking for shiny Cresselia")]
    assert cog.tracker.applied == change
    assert json.loads((tmp_path / "twitch_channel.json").read_text()) == change


def test_cog_apply_uses_a_category_id_override(tmp_path):
    calls = []

    class FakeAPI:
        async def find_category(self, name):
            raise AssertionError("an id override needs no lookup")

        async def update_channel(self, game_id=None, title=None):
            calls.append((game_id, title))

    cog = make_cog(
        tmp_path,
        None,
        api=FakeAPI(),
        config={"twitch_categories": {"Pokémon Shining Pearl": "123"}},
    )

    asyncio.run(cog.apply({"game": "Pokémon Shining Pearl", "hunt": None}, False))

    assert calls == [("123", None)]


def test_twitch_api_refreshes_an_expired_token_and_updates_the_channel(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    seen = {}

    async def token(request):
        form = await request.post()
        seen["refresh"] = dict(form)
        return web.json_response(
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": 14000,
            }
        )

    async def validate(request):
        # A refresh must not depend on this: the old refresh token is spent
        return web.json_response({"message": "unavailable"}, status=503)

    async def games(request):
        names = {"Pokémon Shining Pearl": [{"id": "999"}]}
        return web.json_response({"data": names.get(request.query["name"], [])})

    async def channels(request):
        seen["auth"] = request.headers["Authorization"]
        seen["client"] = request.headers["Client-Id"]
        seen["broadcaster"] = request.query["broadcaster_id"]
        seen["body"] = await request.json()
        return web.Response(status=204)

    async def clips(request):
        seen["clip"] = dict(request.query)
        return web.json_response(
            {"data": [{"id": "Clip", "edit_url": "https://twitch.tv/x/clip/Clip"}]},
            status=202,
        )

    async def get_clips(request):
        assert request.query["id"] == "Clip"
        return web.json_response(
            {"data": [{"id": "Clip", "url": "https://clips.twitch.tv/Clip"}]}
        )

    async def streams(request):
        live = {"serena": [{"type": "live", "title": "Hi"}], "tester": [{"type": ""}]}
        return web.json_response({"data": live.get(request.query["user_login"], [])})

    async def run():
        app = web.Application()
        app.router.add_get("/helix/streams", streams)
        app.router.add_post("/oauth2/token", token)
        app.router.add_get("/oauth2/validate", validate)
        app.router.add_get("/helix/games", games)
        app.router.add_patch("/helix/channels", channels)
        app.router.add_post("/helix/clips", clips)
        app.router.add_get("/helix/clips", get_clips)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(twitchapi, "AUTH_URL", f"http://127.0.0.1:{port}/oauth2")
        monkeypatch.setattr(twitchapi, "HELIX_URL", f"http://127.0.0.1:{port}/helix")
        try:
            api = TwitchAPI("client", "secret")
            api.tokens = {
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "expires_at": time.time() - 1,
                "user_id": "42",
                "scopes": ["clips:edit"],
            }
            found = await api.find_category("Pokémon Shining Pearl")
            missing = await api.find_category("Pokemon Shinning Pearl")
            await api.update_channel(found, "x" * 200)
            clip = await api.create_clip(title="Shiny Cresselia!")
            seen["live"] = [
                await api.live_stream(login) for login in ("serena", "tester", "nobody")
            ]
            return found, missing, clip
        finally:
            await runner.cleanup()

    found, missing, clip = asyncio.run(run())

    assert (found, missing) == ("999", None)
    assert seen["live"] == [{"type": "live", "title": "Hi"}, None, None]
    assert clip["edit_url"] == "https://twitch.tv/x/clip/Clip"
    assert clip["url"] == "https://clips.twitch.tv/Clip"
    assert seen["clip"] == {"broadcaster_id": "42", "title": "Shiny Cresselia!"}
    assert seen["refresh"] == {
        "client_id": "client",
        "client_secret": "secret",
        "grant_type": "refresh_token",
        "refresh_token": "old-refresh",
    }
    assert seen["auth"] == "Bearer new-access"
    assert seen["client"] == "client"
    assert seen["broadcaster"] == "42"
    assert seen["body"] == {"game_id": "999", "title": "x" * 140}
    stored = tmp_path / "twitch_token.json"
    saved = json.loads(stored.read_text())
    assert saved["refresh_token"] == "new-refresh"
    assert saved["user_id"] == "42"
    assert saved["scopes"] == ["clips:edit"]
    assert os.stat(stored).st_mode & 0o777 == 0o600


def test_create_clip_waits_for_publication(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, call

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(twitchapi, "CLIP_POLL_SECONDS", 0)
    api = TwitchAPI("client", None)
    accepted = {"id": "pending", "edit_url": "https://example.com/edit"}
    published = {"id": "pending", "url": "https://clips.twitch.tv/pending"}
    api._helix = AsyncMock(
        side_effect=[
            {"data": [accepted]},
            {"data": []},
            {"data": [published]},
        ]
    )

    clip = asyncio.run(api.create_clip(title="Shiny found!"))

    assert clip["url"] == published["url"]
    assert api._helix.await_args_list == [
        call("POST", "clips", params={"broadcaster_id": "", "title": "Shiny found!"}),
        call("GET", "clips", params={"id": "pending"}),
        call("GET", "clips", params={"id": "pending"}),
    ]


def test_create_clip_reports_unconfirmed_publication(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(twitchapi, "CLIP_TIMEOUT_SECONDS", 0)
    api = TwitchAPI("client", None)
    api._helix = AsyncMock(
        side_effect=[
            {"data": [{"id": "failed", "edit_url": "https://example.com/edit"}]},
            {"data": []},
        ]
    )

    with pytest.raises(twitchapi.TwitchAPIError, match="failed.*not confirmed"):
        asyncio.run(api.create_clip())


def test_clipping_needs_a_new_authorization_without_the_clip_scope(
    tmp_path, monkeypatch
):
    from cynthia.daemons.twitch.api import TwitchAuthError

    monkeypatch.chdir(tmp_path)
    api = TwitchAPI("client", None)
    api.tokens = {"refresh_token": "r", "user_id": "42"}

    try:
        asyncio.run(api.create_clip())
    except TwitchAuthError as e:
        assert "/twitch auth" in str(e)
    else:
        raise AssertionError("expected TwitchAuthError")


def test_bot_chat_tokens_and_identity_are_separate(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.chdir(tmp_path)
    broadcaster = TwitchAPI("client", None)
    broadcaster.tokens = {
        "refresh_token": "broadcaster-refresh",
        "user_id": "42",
        "login": "streamer",
    }
    broadcaster._save()
    bot = TwitchAPI("client", None, chat=True)
    assert not bot.authorized
    bot.tokens = {
        "refresh_token": "bot-refresh",
        "user_id": "99",
        "login": "cynthiabot",
        "scopes": [twitchapi.CHAT_SCOPE],
    }
    bot._save()
    helix = AsyncMock(
        return_value={"data": [{"is_sent": True, "message_id": "reply-id"}]}
    )
    monkeypatch.setattr(bot, "_helix", helix)

    result = asyncio.run(
        bot.send_chat_message("hi", reply_to="parent-id", broadcaster_id="42")
    )

    assert result == "reply-id"
    helix.assert_awaited_once_with(
        "POST",
        "chat/messages",
        json={
            "broadcaster_id": "42",
            "sender_id": "99",
            "message": "hi",
            "reply_parent_message_id": "parent-id",
        },
    )
    assert TwitchAPI("client", None).tokens == broadcaster.tokens
    assert TwitchAPI("client", None, chat=True).tokens == bot.tokens
    assert bot.scopes == twitchapi.CHAT_SCOPE
    assert os.stat(tmp_path / twitchapi.CHAT_TOKEN_FILE).st_mode & 0o777 == 0o600


def test_tokens_use_working_directory_not_drive(tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.chdir(tmp_path)
    for name in (twitchapi.TOKEN_FILE, twitchapi.CHAT_TOKEN_FILE):
        (drive / name).write_text('{"refresh_token": "old"}')

    for chat, name in (
        (False, twitchapi.TOKEN_FILE),
        (True, twitchapi.CHAT_TOKEN_FILE),
    ):
        api = TwitchAPI.from_env({"TWITCH_CLIENT_ID": "client"}, chat=chat)
        assert not api.authorized
        token = tmp_path / name
        token.write_text("{}")
        token.chmod(0o644)
        api.tokens = {"refresh_token": "new"}
        api._save()
        assert TwitchAPI("client", None, chat=chat).tokens == api.tokens
        assert token.stat().st_mode & 0o777 == 0o600
        assert json.loads((drive / name).read_text()) == {"refresh_token": "old"}


def test_bot_chat_without_scope_requests_bot_authorization(tmp_path, monkeypatch):
    import pytest

    from cynthia.daemons.twitch.api import TwitchAuthError

    monkeypatch.chdir(tmp_path)
    bot = TwitchAPI("client", None, chat=True)
    with pytest.raises(TwitchAuthError, match="/twitch botauth"):
        asyncio.run(bot.send_chat_message("hi", broadcaster_id="42"))


def test_cog_clips_a_new_shiny_once_it_reaches_the_live_stream(tmp_path):
    from unittest.mock import AsyncMock, Mock

    clips = []

    class FakeAPI:
        async def create_clip(self, title=None, duration=None):
            clips.append(title)
            return {
                "id": "c",
                "edit_url": "https://twitch.tv/x/clip/c/edit",
                "url": "https://twitch.tv/x/clip/c",
            }

    uns = SimpleNamespace(nxbt_daemon_stop=True)
    cog = make_cog(tmp_path, None, hunt="cresselia", api=FakeAPI())
    cog.context.uns = uns
    cog.context.config = {"twitch_clip_delay_seconds": 0}
    assert cog.clip_delay() == 0
    cog.context.config = {
        "obs_feed_delay_ms": 1000,
        "obs_overlay_lag_ms": 1700,
        "twitch_clip_delay_seconds": 10,
    }
    assert cog.clip_delay() == 12.7
    uns.obs_overlay_sync = {"delay_ms": 3400, "at": time.monotonic()}
    assert cog.clip_delay() == 13.4
    uns.obs_overlay_sync = None
    cog.context.config = {"twitch_clip_delay_seconds": 0}
    cog.shiny_seen = None
    cog.clip_task = None

    async def run():
        # A shiny already pending at startup isn't clipped
        cog.watch_shiny()
        assert cog.clip_task is None
        uns.nxbt_daemon_stop = False
        cog.watch_shiny()
        uns.nxbt_daemon_stop = True
        cog.watch_shiny()
        await cog.clip_task
        # Still stopped on the same shiny: no second clip
        cog.watch_shiny()
        assert cog.clip_task.done()

    asyncio.run(run())

    assert clips == ["Shiny Cresselia!"]
    text = cog.context.notify.await_args.args[0]
    assert text == "🎬 Clipped the shiny: https://twitch.tv/x/clip/c"


def test_needs_authorization_for_missing_scopes_or_a_dead_token(tmp_path, monkeypatch):
    from cynthia.daemons.twitch.api import TwitchAuthError

    monkeypatch.chdir(tmp_path)
    api = TwitchAPI("client", None)
    assert asyncio.run(api.needs_authorization())

    api.tokens = {
        "access_token": "a",
        "refresh_token": "r",
        "expires_at": time.time() + 3600,
        "user_id": "42",
        "scopes": ["channel:manage:broadcast"],
    }
    assert asyncio.run(api.needs_authorization())

    api.tokens["scopes"].append("clips:edit")
    assert not asyncio.run(api.needs_authorization())

    async def dead(session, force=False):
        raise TwitchAuthError("expired")

    api._access_token = dead
    assert asyncio.run(api.needs_authorization())


def test_refresh_keeps_tokens_without_the_client_secret_and_identity_when_revoked(
    tmp_path, monkeypatch
):
    from cynthia.daemons.twitch.api import TwitchAuthError

    monkeypatch.chdir(tmp_path)
    replies = []

    async def token(request):
        return web.json_response(replies.pop(0), status=400)

    async def run():
        app = web.Application()
        app.router.add_post("/oauth2/token", token)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(twitchapi, "AUTH_URL", f"http://127.0.0.1:{port}/oauth2")
        api = TwitchAPI("client", None, chat=True)
        api.tokens = {
            "refresh_token": "r",
            "expires_at": 0,
            "user_id": "99",
            "login": "cynthiabot",
        }
        errors = []
        try:
            for reply in (
                {"status": 400, "message": "missing client secret"},
                {"status": 400, "message": "Invalid refresh token"},
            ):
                replies.append(reply)
                try:
                    await api._helix("GET", "users")
                except TwitchAuthError as e:
                    errors.append((str(e), dict(api.tokens)))
        finally:
            await runner.cleanup()
        return errors

    (secret, kept), (revoked, identity) = asyncio.run(run())
    assert "TWITCH_CLIENT_SECRET" in secret and kept["refresh_token"] == "r"
    assert "/twitch botauth" in revoked
    assert identity == {"user_id": "99", "login": "cynthiabot"}
    saved = json.loads((tmp_path / twitchapi.CHAT_TOKEN_FILE).read_text())
    assert saved == identity


def test_shared_chat_cursor_preserves_deletions_and_separates_pane_filtering(tmp_path):
    async def run():
        daemon = make_cog(tmp_path, None)
        daemon.context.config = Namespace({"twitch_forward_chat": False})
        await daemon.initialize()
        chat = TwitchChat("channel", listener=daemon.queue_chat)
        chat.handle("@id=one;user-id=1 :viewer!v@host PRIVMSG #channel :first")
        chat.handle("@id=two;user-id=2 :other!o@host PRIVMSG #channel :second")
        first = daemon.chat_since(limit=1)
        assert first["cursor"] == 1 and not first["reset"]
        daemon.chat_clear(message_id="two")
        assert [m["id"] for m in daemon.chat_messages()] == ["one"]
        assert len(daemon.context.uns.twitch_chat_messages) == 2
        assert daemon.chat_since(first["cursor"])["events"][0]["kind"] == "message"
        chat.handle("@target-msg-id=one :tmi.twitch.tv CLEARMSG #channel :first")
        events = daemon.chat_since(first["cursor"])
        assert [(e["kind"], e["data"].get("id")) for e in events["events"]] == [
            ("message", "two"),
            ("delete", "one"),
        ]
        assert [m["id"] for m in daemon.context.uns.twitch_chat_messages] == ["two"]
        chat.handle(":tmi.twitch.tv CLEARCHAT #channel")
        assert daemon.chat_since(events["cursor"])["events"][0]["data"] == {}
        assert daemon.context.uns.twitch_chat_messages == []
        for number in range(510):
            chat.handle(f"@id={number} :viewer!v@host PRIVMSG #channel :hello")
        result = daemon.chat_since(0, limit=10000)
        assert result["reset"] and len(result["events"]) == 500
        assert len(daemon.context.uns.twitch_chat_messages) == 50
        assert daemon.chat_since(result["cursor"])["events"] == []
        assert daemon.chat_since(result["cursor"] + 1)["reset"]
        await daemon.shutdown()

    asyncio.run(run())


def test_chat_cursor_recovers_after_restart_even_when_new_sequence_is_larger(tmp_path):
    async def run():
        daemon = make_cog(tmp_path, None)
        await daemon.initialize()
        chat = TwitchChat("channel", listener=daemon.queue_chat)
        chat.handle("@id=old :viewer!v@host PRIVMSG #channel :old process")
        old = daemon.chat_since()
        await daemon.shutdown()
        await daemon.initialize()
        for number in range(3):
            chat.handle(f"@id=new{number} :viewer!v@host PRIVMSG #channel :new process")
        restarted = daemon.chat_since(old["cursor"], generation=old["generation"])
        assert restarted["reset"]
        assert restarted["generation"] != old["generation"]
        assert [event["data"]["id"] for event in restarted["events"]] == [
            "new0",
            "new1",
            "new2",
        ]
        assert restarted["cursor"] == 3
        future = daemon.chat_since(100, generation=restarted["generation"])
        assert future["reset"] and future["cursor"] == 3
        assert len(future["events"]) == 3
        await daemon.shutdown()

    asyncio.run(run())


def test_chat_tail_discards_disabled_listening_backlog_and_overflow(tmp_path):
    async def run():
        daemon = make_cog(tmp_path, None)
        await daemon.initialize()
        chat = TwitchChat("channel", listener=daemon.queue_chat)
        first = daemon.chat_since()
        for number in range(510):
            chat.handle(f"@id={number} :viewer!v@host PRIVMSG #channel :while disabled")
        skipped = daemon.chat_since(
            first["cursor"], generation=first["generation"], tail=True
        )
        assert skipped["reset"] and skipped["cursor"] == 510
        assert skipped["events"] == []
        chat.handle("@id=new :viewer!v@host PRIVMSG #channel :after enabling")
        next_batch = daemon.chat_since(
            skipped["cursor"], generation=skipped["generation"]
        )
        assert not next_batch["reset"]
        assert [event["data"]["id"] for event in next_batch["events"]] == ["new"]
        await daemon.shutdown()

    asyncio.run(run())


def test_config_updates_preserve_forwarding_exclusions_and_chat_clears(
    tmp_path, monkeypatch
):
    from cynthia.utils.config import Config

    async def read(chat):
        await asyncio.Event().wait()

    monkeypatch.setattr(TwitchChat, "run", read)

    async def run():
        daemon = make_cog(tmp_path, None)
        daemon.context.config = Config({"twitch_forward_chat": True})
        daemon.context.env = {"TWITCH_CHANNEL": "Streamer"}
        await daemon.initialize()
        daemon.api = SimpleNamespace(login="owner")
        daemon.bot_api = SimpleNamespace(login="CyNtHiABoT", authorized=False)
        reader = daemon.chat

        def receive(prefix):
            for login in (
                "Streamer",
                "OWNER",
                "cynthiabot",
                "StReAmElEmEnTs",
                "nightbot",
                "viewer",
            ):
                reader.handle(
                    f"@id={prefix}-{login};user-id={login.lower()} "
                    f":{login}!v@host PRIVMSG #streamer :{prefix}"
                )

        receive("first")
        await asyncio.sleep(0)
        assert [
            call.args[0]["title"] for call in daemon.context.notify.await_args_list
        ] == ["Twitch chat: nightbot", "Twitch chat: viewer"]
        daemon.chat_clear(login="viewer")
        daemon.context.config.update({"twitch": {"forward_chat": False}})
        await daemon.configured()
        receive("disabled")
        await asyncio.sleep(0)
        assert daemon.context.notify.await_count == 2
        assert daemon.chat is reader
        daemon.context.config.update({"twitch": {"forward_chat": True}})
        await daemon.configured()
        pending = asyncio.all_tasks()
        receive("enabled")
        assert asyncio.all_tasks() == pending
        await asyncio.sleep(0)
        assert [
            call.args[0]["description"]
            for call in daemon.context.notify.await_args_list
        ] == ["first", "first", "enabled", "enabled"]
        visible = [message["id"] for message in daemon.chat_messages()]
        assert "first-viewer" not in visible and "enabled-viewer" in visible
        reader.handle(
            "@target-user-id=viewer :tmi.twitch.tv CLEARCHAT #streamer :VIEWER"
        )
        assert not any(
            m["login"] == "viewer" for m in daemon.context.uns.twitch_chat_messages
        )
        cursor = daemon.chat_since(tail=True)
        assert daemon.events[-1]["data"] == {"login": "viewer", "user_id": "viewer"}
        daemon.chat_clear()
        assert daemon.chat_messages() == []
        reader.handle("@id=future :viewer!v@host PRIVMSG #streamer :future")
        assert [message["id"] for message in daemon.chat_messages()] == ["future"]
        assert [
            event["data"]["id"]
            for event in daemon.chat_since(
                cursor["cursor"], generation=cursor["generation"]
            )["events"]
        ] == ["future"]
        await daemon.shutdown()

    asyncio.run(run())


def test_auth_flow_is_child_owned_and_polled_without_long_ipc_requests(tmp_path):
    async def run():
        daemon = make_cog(tmp_path, None)
        await daemon.initialize()
        approved = asyncio.Event()

        async def finish(flow):
            assert flow["device_code"] == "private-device-code"
            await approved.wait()
            return "bot"

        api = SimpleNamespace(
            start_device_flow=AsyncMock(
                return_value={
                    "device_code": "private-device-code",
                    "verification_uri": "https://example.com",
                    "user_code": "PUBLIC",
                    "expires_in": 1800,
                    "interval": 5,
                }
            ),
            finish_device_flow=AsyncMock(side_effect=finish),
        )
        daemon.bot_api = api
        flow = await daemon.auth_begin(chat=True)
        assert "device_code" not in flow
        flow_id = flow["flow_id"]
        assert (await daemon.auth_finish(flow_id)) == {"pending": True, "chat": True}
        assert (await daemon.auth_finish(flow_id))["pending"]
        await asyncio.sleep(0)
        approved.set()
        await asyncio.sleep(0)
        assert await daemon.auth_finish(flow_id) == {
            "pending": False,
            "chat": True,
            "login": "bot",
        }
        api.finish_device_flow.assert_awaited_once()
        assert flow_id not in daemon.flows
        with pytest.raises(twitchapi.TwitchAPIError, match="expired"):
            await daemon.auth_finish(flow_id)
        flow = await daemon.auth_begin(chat=True)
        await daemon.auth_finish(flow["flow_id"])
        task = daemon.flows[flow["flow_id"]]["task"]
        assert daemon.auth_cancel(flow["flow_id"])
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("obs", [False, True, None])
def test_announce_is_independent_of_llm_and_preserves_bot_account(tmp_path, obs):
    async def run():
        daemon = make_cog(tmp_path, None)
        daemon.context.config = Namespace(
            {
                "llm_enabled": False,
                "twitch_reboot_message": "  Back   soon! ",
            }
        )
        daemon.context.env = {"TWITCH_CHANNEL": "streamer"}
        # Do not initialize a network reader for this operation-only test.
        daemon.api = SimpleNamespace(
            tokens={"user_id": "42"},
            login="streamer",
            authorized=True,
        )
        daemon.bot_api = SimpleNamespace(
            login="bot",
            authorized=False,
            send_chat_message=AsyncMock(return_value="post"),
        )
        if obs is None:
            daemon.context.request.side_effect = RuntimeError("OBS unavailable")
        else:
            daemon.context.request.return_value = {"streaming": obs}
        assert await daemon.announce("twitch_reboot_message") is (obs is not False)
        if obs is False:
            daemon.bot_api.send_chat_message.assert_not_awaited()
        else:
            daemon.bot_api.send_chat_message.assert_awaited_once_with(
                "Back soon!", reply_to=None, broadcaster_id="42"
            )

    asyncio.run(run())


def test_discord_auth_adapter_polls_flow_id_only(monkeypatch):
    from cynthia.bot.applications import twitch as app

    interaction = SimpleNamespace(
        client=SimpleNamespace(
            dman=SimpleNamespace(
                request=AsyncMock(
                    side_effect=[
                        {"pending": True, "chat": True},
                        {"pending": False, "chat": True, "login": "bot"},
                    ]
                )
            )
        ),
        user=SimpleNamespace(send=AsyncMock()),
    )
    monkeypatch.setattr(app.asyncio, "sleep", AsyncMock())
    asyncio.run(app.finish_auth(interaction, {"flow_id": "flow", "interval": 5}))
    assert interaction.client.dman.request.await_count == 2
    for call in interaction.client.dman.request.await_args_list:
        assert call.args == ("TwitchDaemon", "auth_finish")
        assert call.kwargs == {"timeout": 30, "flow_id": "flow"}
    interaction.user.send.assert_awaited_once_with(
        "✅ Chat bot authorized for **bot**."
    )


@pytest.mark.parametrize("stream", [None, {"title": "Hunt", "type": "live"}])
def test_public_live_state_uses_twitch_result_without_obs(stream):
    from cynthia.bot.applications import twitch as app

    interaction = SimpleNamespace(
        client=SimpleNamespace(
            env={"TWITCH_CHANNEL": "streamer"},
            dman=SimpleNamespace(
                request=AsyncMock(
                    side_effect=[
                        {"authorized": True},
                        stream,
                    ]
                )
            ),
        )
    )
    live, fields = asyncio.run(app.live_state(interaction))
    assert live is bool(stream)
    assert fields == ([("Title", "Hunt", False)] if stream else [])
    assert all(
        call.args[0] == "TwitchDaemon"
        for call in interaction.client.dman.request.await_args_list
    )


@pytest.mark.parametrize(
    "action", ["notifychat", "clearchat", "authorize", "status", "remove", "clear"]
)
def test_discord_adapters_acknowledge_before_stalled_ipc(action):
    from cynthia.bot.applications import twitch as app

    async def run():
        acknowledged = asyncio.Event()
        entered = asyncio.Event()
        release = asyncio.Event()
        state = SimpleNamespace(twitch_chat_messages=[])

        async def request(peer, operation, **kwargs):
            assert (
                acknowledged.is_set()
            ), "IPC was awaited before Discord acknowledgment"
            entered.set()
            await release.wait()
            if operation == "status":
                return {"configured": True, "streaming": False, "recording": False}
            if operation == "auth_begin":
                raise TimeoutError("Twitch approval unavailable")
            return []

        interaction = SimpleNamespace(
            client=SimpleNamespace(
                config=Namespace({}),
                env={"TWITCH_CHANNEL": "streamer"},
                dman=SimpleNamespace(uns=state, request=AsyncMock(side_effect=request)),
            ),
            user=SimpleNamespace(id=10),
            response=SimpleNamespace(
                defer=AsyncMock(side_effect=lambda **kwargs: acknowledged.set()),
                send_message=AsyncMock(),
                edit_message=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        if action == "notifychat":
            callback = app.notifychat.callback(interaction, True)
        elif action == "clearchat":
            callback = app.clearchat.callback(interaction, "Viewer")
        elif action == "authorize":
            callback = app.authorize(interaction)
        elif action == "status":
            callback = app.status.callback(interaction)
        else:
            view = app.ChatPaneView(10, state)
            view.messages._values = ["one"]
            callback = (
                view.remove_message(interaction)
                if action == "remove"
                else view.clear_all.callback(interaction)
            )
        task = asyncio.create_task(callback)
        try:
            await asyncio.wait_for(entered.wait(), 1)
            interaction.response.defer.assert_awaited_once()
            assert not task.done()
            interaction.response.send_message.assert_not_awaited()
            interaction.response.edit_message.assert_not_awaited()
            release.set()
            await asyncio.wait_for(task, 1)
            if action in ("remove", "clear"):
                interaction.edit_original_response.assert_awaited_once()
                updated_view = interaction.edit_original_response.await_args.kwargs[
                    "view"
                ]
                assert (
                    isinstance(updated_view, app.ChatPaneView)
                    if action == "remove"
                    else updated_view is None
                )
            else:
                interaction.followup.send.assert_awaited_once()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_twitch_child(tmp_path, monkeypatch):
    import multiprocessing
    import tempfile

    from cynthia.utils.config import Config
    from cynthia.utils.ipc import Client, DaemonUnavailable, Server

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with multiprocessing.Manager() as manager:
        endpoints = {
            "OBSDaemon": str(tmp_path / "obs.sock"),
            "TwitchDaemon": str(tmp_path / "twitch.sock"),
        }
        dman = SimpleNamespace(
            context=SimpleNamespace(
                config=Config(
                    {
                        "twitch": {
                            "auto_info": False,
                            "auto_clip": False,
                            "forward_chat": False,
                        }
                    }
                ),
                env=Namespace({}),
                args=Namespace({"hunt": None}),
                drive_path=None,
            ),
            uns=manager.Namespace(),
            namespaces=manager.dict(),
            pending_state={},
            ring=None,
            native_ring=None,
            audio_ring=None,
            endpoints=endpoints,
        )

        async def run():
            dependency_ready = AsyncMock(return_value={"ready": True})
            obs = Server(endpoints["OBSDaemon"], {"ready": dependency_ready})
            await obs.start()
            daemon = None
            try:
                daemon = TwitchDaemon(dman)
                client = Client(endpoints, backoff=0)
                async with asyncio.timeout(5):
                    while True:
                        try:
                            ready = await client.request(
                                "TwitchDaemon", "ready", timeout=0.5
                            )
                            break
                        except (DaemonUnavailable, TimeoutError):
                            await asyncio.sleep(0.05)
                assert ready == {"ready": True, "daemon": "TwitchDaemon"}
                dependency_ready.assert_awaited_once()
                assert daemon.process.pid != os.getpid()
                assert daemon.process.is_alive()
                status = await client.request("TwitchDaemon", "status", timeout=1)
                assert status["configured"] is False
                assert status["authorized"] is False and status["channel"] is None
                batch = await client.request("TwitchDaemon", "chat_since", timeout=1)
                assert batch["cursor"] == 0 and batch["events"] == []
                assert batch["generation"] and not batch["reset"]
                updated = await client.request(
                    "TwitchDaemon",
                    "configure",
                    timeout=1,
                    revision=7,
                    settings={
                        "twitch": {
                            "forward_chat": True,
                            "info_confirm_seconds": 2,
                        }
                    },
                )
                assert updated == {"revision": 7}
                assert daemon.ns.config_revision == 7
                assert (
                    await client.request("TwitchDaemon", "sync_forwarding", timeout=1)
                    is False
                )
                assert (
                    await client.request(
                        "TwitchDaemon",
                        "chat_since",
                        timeout=1,
                        cursor=batch["cursor"],
                        generation=batch["generation"],
                    )
                    == batch
                )
                daemon.ns.run = False
                await asyncio.to_thread(daemon.process.join, 3)
                assert not daemon.process.is_alive()
                assert daemon.process.exitcode == 0 and daemon.ns.done
                assert not (tmp_path / "twitch.sock").exists()
                assert not (tmp_path / twitchapi.TOKEN_FILE).exists()
                assert not (tmp_path / twitchapi.CHAT_TOKEN_FILE).exists()
            finally:
                if daemon is not None:
                    if daemon.process.is_alive():
                        daemon.ns.run = False
                        await asyncio.to_thread(daemon.process.join, 1)
                    if daemon.process.is_alive():
                        daemon.process.kill()
                        await asyncio.to_thread(daemon.process.join, 2)
                    daemon.close()
                await obs.close()

        asyncio.run(run())
