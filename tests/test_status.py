import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cynthia.bot.applications.status import clear_status, set_status
from cynthia.bot.bot import Bot
from cynthia.bot.cogs.status import StatusCog, game_image_asset
from cynthia.daemons.dman import DMan
from cynthia.utils.drive import Drive
from cynthia.utils.embeds import error_embed
from cynthia.utils.encounters import encounter_log_name
from cynthia.utils.namespace import Namespace


def make_vars(text=None, start=None):
    return Namespace({"status": Namespace({"text": text, "start": start})})


def make_status_cog(
    tmp_path, *, hunt, self_encounter=False, playing=True, home=False, vars=None
):
    log_name = encounter_log_name(hunt) if hunt else None
    if log_name:
        (tmp_path / log_name).write_text(
            "2026-10-27 12:00:00.000000, first\n" "2026-10-27 12:00:02.000000, second\n"
        )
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
    return StatusCog(bot), log_name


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


def test_status_hunt_uses_per_hunt_log_and_count(tmp_path):
    cog, log_name = make_status_cog(tmp_path, hunt="Uxie")

    bot_activity, user_activity = asyncio.run(cog.get_status())

    assert log_name == "encounter_times.uxie.log"
    assert bot_activity[2].name == "2 encounters"
    assert user_activity["details"] == "Hunting shiny Uxie"
    assert user_activity["state"] == "2 encounters"
    assert isinstance(user_activity["timestamps"]["start"], int)
    assert (tmp_path / log_name).exists()
    assert not (tmp_path / "encounter_times.log").exists()


def test_status_with_disabled_drive_keeps_hunt_status_without_file_io(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt="Uxie")
    cog.bot.drive = Drive(None)
    cog.bot.started_at_ms = 123

    asyncio.run(cog.update_status.coro(cog))

    assert cog.user_activity["details"] == "Hunting shiny Uxie"
    assert cog.user_activity["state"] == "No encounters yet"
    assert cog.get_activity_stats() == {
        "bot_started": 123,
        "hunt": "Uxie",
        "self_encounter": False,
    }


def test_activity_stats_carry_status_text_and_self_encounter(tmp_path):
    cog, _ = make_status_cog(
        tmp_path, hunt=None, vars=make_vars(text="Breeding Eevees")
    )
    cog.bot.started_at_ms = 123
    assert cog.get_activity_stats() == {"bot_started": 123, "status": "Breeding Eevees"}

    cog, _ = make_status_cog(tmp_path, hunt="mew", self_encounter=True)
    cog.bot.drive = Drive(None)
    cog.bot.started_at_ms = 123
    assert cog.get_activity_stats()["self_encounter"] is True


def test_status_cycle_clears_when_activity_becomes_none(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt="Uxie")
    cog.bot.started_at_ms = 123
    asyncio.run(cog.update_status.coro(cog))
    assert cog.status_cycle is not None

    cog.bot.dman.running_daemons["CVDaemon"].ns = None
    asyncio.run(cog.update_status.coro(cog))
    asyncio.run(cog.set_status.coro(cog))

    assert cog.status_cycle is None
    cog.bot.change_presence.assert_awaited_once_with(activity=None)


def test_status_self_encounter_uses_reset_count(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt="Uxie", self_encounter=True)

    bot_activity, user_activity = asyncio.run(cog.get_status())

    assert bot_activity[2].name == "2 resets"
    assert user_activity["details"] == "Looking for shiny Uxie"
    assert user_activity["state"] == "2 resets"


def test_status_without_hunt_reports_game_only(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None)

    bot_activity, user_activity = asyncio.run(cog.get_status())

    assert bot_activity.name == "Pokemon Brilliant Diamond"
    assert user_activity["name"] == "Pokemon Brilliant Diamond"
    assert "details" not in user_activity


@pytest.mark.parametrize("blank_game", [None, "", " \t"])
def test_blank_game_keeps_remembered_title_and_hunt(tmp_path, blank_game):
    cog, _ = make_status_cog(tmp_path, hunt="Cresselia")
    asyncio.run(cog.get_status())
    cog.bot.dman.running_daemons["CVDaemon"].ns.game = blank_game

    _, activity = asyncio.run(cog.get_status())

    assert activity["name"] == "Pokemon Brilliant Diamond"
    assert activity["details"] == "Hunting shiny Cresselia"
    assert activity["state"] == "2 encounters"


def test_blank_game_without_remembered_title_still_publishes_hunt(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt="Cresselia")
    cog.bot.dman.running_daemons["CVDaemon"].ns.game = ""

    _, activity = asyncio.run(cog.get_status())

    assert activity["name"] == "Nintendo Switch"
    assert activity["details"] == "Hunting shiny Cresselia"
    assert activity["assets"]["large_image"] == "nintendo_switch"


@pytest.mark.parametrize(
    "game,asset",
    [
        ("Pokémon HOME", "pokemon_home_icon"),
        ("Pokémon: Let's Go, Pikachu!", "pokemon_lets_go_pikachu_icon"),
        ("Pokémon: Let's Go, Eevee!", "pokemon_lets_go_eevee_icon"),
        ("Pokémon Legends: Arceus", "pokemon_legends_arceus_icon"),
        ("Pokémon Legends: Z-A", "pokemon_legends_za_icon"),
        ("Pokémon Scarlet", "pokemon_scarlet_icon"),
        ("Pokémon Violet", "pokemon_violet_icon"),
        ("Pokémon Sword", "pokemon_sword_icon"),
        ("Pokémon Shield", "pokemon_shield_icon"),
        ("Pokémon Brilliant Diamond", "pokemon_brilliant_diamond_icon"),
        ("Pokémon Shining Pearl", "pokemon_shining_pearl_icon"),
        ("Pokémon FireRed Version", "pokemon_firered_icon"),
        ("Pokémon LeafGreen Version", "pokemon_leafgreen_icon"),
        ("Unknown Game", "nintendo_switch"),
    ],
)
def test_game_image_asset(game, asset):
    assert game_image_asset(game) == asset


@pytest.mark.parametrize(
    "game,asset",
    [
        ("Pokémon HOME", "pokemon_home_icon"),
        ("Pokémon: Let's Go, Pikachu!", "pokemon_lets_go_pikachu_icon"),
        ("Pokémon: Let's Go, Eevee!", "pokemon_lets_go_eevee_icon"),
        ("Pokémon Legends: Arceus", "pokemon_legends_arceus_icon"),
        ("Pokémon Legends: Z-A", "pokemon_legends_za_icon"),
        ("Pokémon Scarlet", "pokemon_scarlet_icon"),
        ("Pokémon Shield", "pokemon_shield_icon"),
        ("Pokémon Brilliant Diamond", "pokemon_brilliant_diamond_icon"),
        ("Pokémon Shining Pearl", "pokemon_shining_pearl_icon"),
    ],
)
def test_hunt_activity_includes_matching_game_asset(game, asset, tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt="Darkrai")
    cog.bot.dman.running_daemons["CVDaemon"].ns.game = game

    _, user_activity = asyncio.run(cog.get_status())

    assert user_activity["details"] == "Hunting shiny Darkrai"
    assert user_activity["assets"]["large_image"] == asset


def test_status_custom_text_added_to_game_activity(tmp_path):
    start = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
    cog, _ = make_status_cog(tmp_path, hunt=None, vars=make_vars("Resetting", start))

    bot_activity, user_activity = asyncio.run(cog.get_status())

    assert bot_activity[0].name == "Pokemon Brilliant Diamond"
    assert bot_activity[1].name == "Resetting"
    assert user_activity["details"] == "Resetting"
    assert user_activity["timestamps"] == {"start": int(start.timestamp() * 1000)}
    json.dumps(user_activity)


def test_status_custom_text_without_time_has_no_timestamps(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None, vars=make_vars("Resetting"))

    _, user_activity = asyncio.run(cog.get_status())

    assert "timestamps" not in user_activity


def test_status_hunt_takes_precedence_over_custom_text(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt="Uxie", vars=make_vars("Custom"))

    _, user_activity = asyncio.run(cog.get_status())

    assert user_activity["details"] == "Hunting shiny Uxie"


def test_status_custom_text_when_not_playing(tmp_path):
    cog, _ = make_status_cog(
        tmp_path, hunt=None, playing=False, vars=make_vars("Be right back")
    )

    bot_activity, user_activity = asyncio.run(cog.get_status())

    assert bot_activity.name == "Be right back"
    assert user_activity is None


def test_status_no_activity_when_idle_without_text(tmp_path):
    cog, _ = make_status_cog(tmp_path, hunt=None, playing=False)

    assert asyncio.run(cog.get_status()) == (None, None)


def _interaction(vars):
    return SimpleNamespace(
        client=SimpleNamespace(vars=vars),
        response=SimpleNamespace(send_message=AsyncMock()),
    )


def test_set_status_command_updates_vars():
    vars = make_vars()
    interaction = _interaction(vars)

    asyncio.run(set_status.callback(interaction, "Shiny hunting"))

    assert vars.status.text == "Shiny hunting"
    assert vars.status.start is not None
    interaction.response.send_message.assert_awaited_once()


def test_set_status_command_without_time():
    vars = make_vars(start=datetime.now(timezone.utc))
    interaction = _interaction(vars)

    asyncio.run(set_status.callback(interaction, "Shiny hunting", False))

    assert vars.status.text == "Shiny hunting"
    assert vars.status.start is None


def test_clear_status_command_resets_vars():
    vars = make_vars("Shiny hunting", datetime.now(timezone.utc))
    interaction = _interaction(vars)

    asyncio.run(clear_status.callback(interaction))

    assert vars.status.text is None
    assert vars.status.start is None
    interaction.response.send_message.assert_awaited_once()


def test_brief_home_screen_keeps_game_activity(tmp_path, monkeypatch):
    cog, _ = make_status_cog(tmp_path, hunt=None, playing=False, home=True)
    clock = [100.0]
    monkeypatch.setattr("cynthia.bot.cogs.status.time.monotonic", lambda: clock[0])

    bot_activity, user_activity = asyncio.run(cog.get_status())
    assert user_activity["name"] == "Pokemon Brilliant Diamond"

    clock[0] += 4
    _, user_activity = asyncio.run(cog.get_status())
    assert user_activity["name"] == "Pokemon Brilliant Diamond"

    clock[0] += 2
    bot_activity, user_activity = asyncio.run(cog.get_status())
    assert user_activity["details"] == "on the Home Screen"
