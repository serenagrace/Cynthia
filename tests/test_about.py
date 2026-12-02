import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from cynthia.bot.applications.status import about, plugin_list
from cynthia.plugins import Plugin
from cynthia.utils.about import GITHUB_URL, build_about_embed


def make_client():
    return SimpleNamespace(
        app_meta=SimpleNamespace(
            version="1.6.0",
            run_timestamp="2026-10-29 12:00:00",
            git_hash="abc123",
            git_timestamp="2026-10-29 11:00:00",
        ),
        user=SimpleNamespace(
            name="CynthiaBot",
            display_avatar=SimpleNamespace(url="https://example.invalid/bot.png"),
        ),
        loaded_command_count=3,
        loaded_cog_count=2,
        tree=SimpleNamespace(loaded_modules=["one"], modules=["one", "two"]),
        discovered_cogs=["first", "second"],
    )


def test_about_embed_includes_version_link_bot_identity_and_startup_details():
    embed = build_about_embed(
        make_client(), ["load failed", "second", "third", "fourth"]
    )

    assert embed.title == "Cynthia (1.6.0)"
    assert embed.description == f"View my [GitHub]({GITHUB_URL})"
    assert embed.url is None
    assert embed.author.name == "CynthiaBot"
    assert embed.author.icon_url == "https://example.invalid/bot.png"
    assert embed.fields[0].name == "Launch Time:"
    assert embed.fields[1].name == "Loaded Commands:"
    assert embed.fields[2].name == "Loaded Cogs:"
    assert embed.fields[3].value == "-load failed\n-second\n-third\n..."
    assert embed.footer.text == "#abc123 2026-10-29 11:00:00"


def test_about_command_sends_shared_embed():
    interaction = SimpleNamespace(
        client=make_client(),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    asyncio.run(about.callback(interaction))

    sent_embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert sent_embed.title == "Cynthia (1.6.0)"
    assert sent_embed.author.name == "CynthiaBot"


def test_about_displays_loaded_disabled_and_unavailable_plugins():
    client = make_client()
    client.plugins = SimpleNamespace(
        configured={"active": None, "disabled": None, "failed": None},
        active={"active": Plugin("active", "", version="1.0.0")},
        disabled={"disabled": Plugin("disabled", "", version="0.1.0")},
    )
    embed = build_about_embed(client)
    field = next(field for field in embed.fields if field.name == "Plugins:")
    assert field.value == (
        "active: 1.0.0\ndisabled: 0.1.0 (disabled)\nfailed: not loaded"
    )


def test_plugin_list_command_paginates_and_handles_empty_list():
    client = make_client()
    interaction = SimpleNamespace(
        client=client,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    asyncio.run(plugin_list.callback(interaction))
    assert (
        interaction.followup.send.await_args.kwargs["embed"].description
        == "No plugins configured."
    )

    active = {
        f"plugin-{i:04d}": Plugin(f"plugin-{i:04d}", "", version="1.0.0")
        for i in range(300)
    }
    client.plugins = SimpleNamespace(
        configured=active,
        active=active,
        disabled={},
        updates={},
        is_enabled=Mock(return_value=True),
    )
    interaction.followup.send.reset_mock()
    asyncio.run(plugin_list.callback(interaction))
    pages = [
        call.kwargs["embed"].description
        for call in interaction.followup.send.await_args_list
    ]
    assert len(pages) > 1
    assert all(len(page) <= 4000 for page in pages)
    text = "".join(pages)
    assert all(f"**{name}**" in text for name in active)
    assert text.count("Active version: 1.0.0") == len(active)
    field = next(f for f in build_about_embed(client).fields if f.name == "Plugins:")
    assert len(field.value) <= 1024
    assert field.value.endswith("... see /plugin list")
