import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cynthia.bot.applications.status import clear_status, set_status
from cynthia.bot.bot import Bot
from cynthia.bot.cogs.status import StatusCog
from cynthia.daemons.dman import DMan
from cynthia.utils.drive import Drive
from cynthia.utils.embeds import error_embed
from cynthia.utils.namespace import Namespace
from cynthia.utils.status import StatusAuthority


def make_vars(text=None, start=None):
    return Namespace({"status": Namespace({"text": text, "start": start})})


def make_status_cog(
    tmp_path, *, hunt, self_encounter=False, playing=True, home=False, vars=None
):
    daemon = SimpleNamespace(
        ns=SimpleNamespace(
            game="Pokemon Brilliant Diamond",
            home=home,
            playing=playing,
            self_encounter=self_encounter,
            embed=None,
            png=None,
        )
    )
    bot = SimpleNamespace(
        dman=SimpleNamespace(
            running_daemons={"CVDaemon": daemon},
            uns=SimpleNamespace(
                nxbt_daemon_stop=False,
                nxbt_connection_lost=False,
            ),
        ),
        args=SimpleNamespace(hunt=hunt),
        vars=vars or make_vars(),
        drive=Drive(tmp_path),
        change_presence=AsyncMock(),
        messenger=SimpleNamespace(msg_owner=AsyncMock()),
    )
    bot.status_authority = StatusAuthority()
    bot.status_authority.set_manual(bot.vars.status.text, bot.vars.status.start)
    return StatusCog(bot), None


def _controller_notice_bot():
    embed = error_embed("USB host disconnected.", title="CyNX Controller Error")
    embed.set_footer(text="Use /cynx status to check the controller.")
    event = {
        "kind": "owner_notice",
        "source": "CyNXDaemon",
        "text": embed.to_dict(),
        "alert": True,
    }

    async def events():
        yield event

    return (
        SimpleNamespace(
            wait_until_ready=AsyncMock(),
            dman=SimpleNamespace(events=events),
            messenger=SimpleNamespace(msg_owner=AsyncMock()),
        ),
        event,
    )


def test_cynx_errors_are_forwarded_to_owner_once():
    bot, _ = _controller_notice_bot()
    asyncio.run(Bot.deliver_daemon_events(bot))
    bot.messenger.msg_owner.assert_awaited_once()
    call = bot.messenger.msg_owner.await_args
    embed = call.args[0]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "CyNX Controller Error"
    assert embed.description == "USB host disconnected."
    assert "/cynx status" in embed.footer.text
    assert call.kwargs == {"alert": True}


def test_cynx_error_waits_for_discord_connection():
    async def run():
        bot, _ = _controller_notice_bot()
        ready = asyncio.Event()
        bot.wait_until_ready = ready.wait
        task = asyncio.create_task(Bot.deliver_daemon_events(bot))
        await asyncio.sleep(0)
        bot.messenger.msg_owner.assert_not_awaited()
        ready.set()
        await asyncio.wait_for(task, 1)
        bot.messenger.msg_owner.assert_awaited_once()

    asyncio.run(run())


def test_cynx_errors_do_not_require_computer_vision():
    bot, event = _controller_notice_bot()
    bot.dman.running_daemons = {}
    event["text"]["description"] = "Controller failed."
    asyncio.run(Bot.deliver_daemon_events(bot))
    bot.messenger.msg_owner.assert_awaited_once()
    embed = bot.messenger.msg_owner.await_args.args[0]
    assert isinstance(embed, discord.Embed)
    assert embed.description == "Controller failed."


def test_cynx_error_embed_is_requeued_when_discord_delivery_fails():
    async def run():
        bot, event = _controller_notice_bot()
        dman = DMan.__new__(DMan)
        dman._events = asyncio.Queue(maxsize=100)
        dman._events.put_nowait(event)
        bot.dman = dman
        delivered = asyncio.Event()
        attempts = 0

        async def send(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise discord.ClientException("Disconnected")
            delivered.set()

        bot.messenger.msg_owner.side_effect = send
        task = asyncio.create_task(Bot.deliver_daemon_events(bot))
        try:
            await asyncio.wait_for(delivered.wait(), 2)
            assert attempts == 2
            assert dman._events.empty()
            assert isinstance(bot.messenger.msg_owner.await_args.args[0], discord.Embed)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_controller_status_is_safe_with_the_disabled_test_daemon_manager(tmp_path):
    from cynthia.bot.bot import _DisabledDMan

    cog, _ = make_status_cog(tmp_path, hunt=None)
    cog.bot.dman = _DisabledDMan()
    assert asyncio.run(cog.get_status()) == (None, None)
    cog.bot.messenger.msg_owner.assert_not_awaited()


def test_manual_status_without_computer_vision(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None)
    cog.bot.dman.running_daemons = {}
    cog.bot.status_authority.set_manual("Taking a break")

    activity, user_activity = asyncio.run(cog.get_status())
    assert isinstance(activity, discord.CustomActivity)
    assert activity.name == "Taking a break"
    assert user_activity is None

    cog.bot.status_authority.set_manual(None)
    assert asyncio.run(cog.get_status()) == (None, None)


def test_overlong_activities_do_not_block_other_entries(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None)
    cog.bot.status_authority.set_activities(
        "plugin", ["x" * 129, discord.Game(name="x" * 129), "valid"]
    )
    activities, _ = asyncio.run(cog.get_status())
    assert [activity.name for activity in activities] == ["valid"]


def test_core_status_publishes_manual_data_without_persisting(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None, vars=make_vars("Taking a break"))
    cog.bot.started_at_ms = 123
    asyncio.run(cog.update_status.coro(cog))
    asyncio.run(cog.set_status.coro(cog))

    assert cog.bot_activity.name == "Taking a break"
    cog.bot.change_presence.assert_awaited_once_with(activity=cog.bot_activity)
    assert not (tmp_path / "user_status.json").exists()
    assert not (tmp_path / "activity_stats.json").exists()
    assert cog.bot.dman.uns.status_snapshot["activity_stats"] == {
        "bot_started": 123,
        "status": "Taking a break",
    }


def test_core_status_publishes_plugin_values_without_drive(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None)
    cog.bot.started_at_ms = 123
    cog.bot.drive = Drive(None)
    cog.bot.status_authority.update(
        "example",
        {
            "user_status": {"name": "Example"},
            "activity_stats": {"hunt": "Example"},
        },
    )
    cog.bot.status_authority.set_activities("example", ["Hunting"])
    asyncio.run(cog.update_status.coro(cog))
    assert cog.bot_activity[0].name == "Hunting"
    assert cog.bot.dman.uns.status_snapshot == {
        "user_status": {"name": "Example"},
        "activity_stats": {"bot_started": 123, "hunt": "Example"},
    }


def test_unloading_status_waits_for_background_readers_to_stop(tmp_path):
    async def run():
        cog, _ = make_status_cog(tmp_path, hunt=None)
        started, stopped = asyncio.Event(), asyncio.Event()

        async def get_status():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        cog.get_status = get_status
        await cog.cog_load()
        await asyncio.wait_for(started.wait(), 1)
        await cog.cog_unload()
        assert stopped.is_set()
        assert not cog.update_status.is_running()
        assert not cog.set_status.is_running()

    asyncio.run(run())


def _interaction(authority):
    return SimpleNamespace(
        client=SimpleNamespace(status_authority=authority),
        response=SimpleNamespace(send_message=AsyncMock()),
    )


def test_set_status_command_updates_authority():
    authority = StatusAuthority()
    interaction = _interaction(authority)

    asyncio.run(set_status.callback(interaction, "Shiny hunting"))

    assert authority.manual()["text"] == "Shiny hunting"
    assert authority.manual()["start"] is not None
    interaction.response.send_message.assert_awaited_once()


def test_set_status_command_without_time():
    authority = StatusAuthority()
    authority.set_manual(None, datetime.now(timezone.utc))
    interaction = _interaction(authority)

    asyncio.run(set_status.callback(interaction, "Shiny hunting", False))

    assert authority.manual()["text"] == "Shiny hunting"
    assert authority.manual()["start"] is None


def test_clear_status_command_resets_vars():
    authority = StatusAuthority()
    authority.set_manual("Shiny hunting", datetime.now(timezone.utc))
    interaction = _interaction(authority)

    asyncio.run(clear_status.callback(interaction))

    assert authority.manual()["text"] is None
    assert authority.manual()["start"] is None
    interaction.response.send_message.assert_awaited_once()
