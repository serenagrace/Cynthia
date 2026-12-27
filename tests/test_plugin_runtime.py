import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cynthia.bot.applications import status
from cynthia.bot.bot import Bot
from cynthia.plugins import Plugin, PluginError
from cynthia.views import plugins as ui


def runtime():
    manager = SimpleNamespace(
        configured={
            "new": Plugin("new", "https://github.com/example/new", version="2")
        },
        active={},
        errors={},
        updates={"new": "a" * 40},
        installed=[],
        _state={"new": {"pending": "a" * 40}},
        poll=Mock(),
        add=Mock(),
        clean=Mock(return_value=2),
        stage_update=Mock(),
        set_enabled=Mock(),
        is_enabled=Mock(return_value=False),
    )
    owner = SimpleNamespace(send=AsyncMock())
    return (
        SimpleNamespace(
            plugins=manager, owner="42", fetch_user=AsyncMock(return_value=owner)
        ),
        owner,
    )


def interaction(bot, user=42):
    return SimpleNamespace(
        client=bot,
        user=SimpleNamespace(id=user),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        message=None,
    )


def stop_views(send):
    for call in send.await_args_list:
        if view := call.kwargs.get("view"):
            view.stop()


def test_group_has_only_owner_authorized_management_commands():
    async def run():
        bot, _ = runtime()
        ctx = interaction(bot, user=7)
        assert {cmd.name for cmd in status.plugin.commands} == {
            "list",
            "info",
            "updates",
            "update",
            "enable",
            "disable",
            "unstage",
            "add",
            "clean",
        }
        assert not hasattr(status, "plugin_versions")
        assert status.plugin in status.__application__
        assert status.plugin_refresh not in status.__application__
        assert not status.plugin.allowed_contexts.guild
        with pytest.raises(app_commands.CheckFailure):
            await status.plugin.interaction_check(ctx)
        for cmd in status.plugin.commands:
            with pytest.raises(app_commands.CheckFailure):
                await cmd.checks[0](ctx)
        bot.perms_check = Mock(return_value=True)
        with pytest.raises(app_commands.CheckFailure):
            await status.plugin.interaction_check(ctx)
        ctx.user.id = 42
        assert await status.plugin.interaction_check(ctx)

    asyncio.run(run())


def test_manual_refresh_defers_before_polling_off_thread_and_forces_offers():
    async def run():
        bot, owner = runtime()
        ctx = interaction(bot)
        loop_thread = threading.get_ident()
        events = []
        ctx.response.defer.side_effect = lambda **_: events.append("defer")

        def poll():
            assert events == ["defer"]
            assert threading.get_ident() != loop_thread
            events.append("poll")

        bot.plugins.poll.side_effect = poll
        await ui.report_plugins(bot)
        await status.plugin_refresh.callback(ctx)
        assert events == ["defer", "poll"]
        assert ctx.followup.send.await_count == 2
        summary = ctx.followup.send.await_args_list[0].kwargs["embed"].description
        assert "1 available; 1 staged" in summary
        offer = ctx.followup.send.await_args
        assert "new" in offer.kwargs["view"].buttons
        assert offer.kwargs["ephemeral"]
        assert offer.kwargs["allowed_mentions"].to_dict() == {"parse": []}
        bot.plugins.stage_update.assert_not_called()
        stop_views(owner.send)
        stop_views(ctx.followup.send)

    asyncio.run(run())


@pytest.mark.parametrize(
    "repository", ["example/new", "https://github.com/example/new.git"]
)
def test_add_defers_validates_off_thread_and_offers_staging_with_trust_warning(
    repository,
):
    async def run():
        bot, owner = runtime()
        manager = bot.plugins
        added = manager.configured["new"]
        manager.releases = {"new": "v2"}
        manager.release_times = {"new": 1750000000}
        ctx = interaction(bot)
        loop_thread = threading.get_ident()
        events = []
        ctx.response.defer.side_effect = lambda **_: events.append("defer")

        def add(value):
            assert value == repository
            assert events == ["defer"]
            assert threading.get_ident() != loop_thread
            events.append("add")
            return added

        manager.add.side_effect = add
        await status.plugin_add.callback(ctx, repository)
        assert events == ["defer", "add"]
        ctx.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        manager.add.assert_called_once_with(repository)
        manager.stage_update.assert_not_called()
        assert not manager.active
        assert ctx.followup.send.await_count == 3
        confirm = ctx.followup.send.await_args_list[0].kwargs
        assert confirm["embed"].title == "Plugin added"
        text = confirm["embed"].description
        for expected in (
            "Added **new**",
            "Available release: v2",
            "https://github.com/example/new",
            "No code was installed or activated.",
            "plugins execute arbitrary code",
            "NOT a security audit",
        ):
            assert expected in text
        assert all(
            call.kwargs["allowed_mentions"].to_dict() == {"parse": []}
            and call.kwargs["ephemeral"]
            for call in ctx.followup.send.await_args_list
        )
        view = ctx.followup.send.await_args.kwargs["view"]
        assert "new" in view.buttons
        assert view.owner == bot.owner
        owner.send.assert_not_awaited()
        stop_views(ctx.followup.send)

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure",
    [
        "Repository is inaccessible.",
        "No compatible release is available.",
        "Manifest is invalid.",
        "Warning: dependency is incompatible.",
        "Template repositories cannot be added.",
    ],
)
def test_add_validation_failures_are_visible_without_confirmation_or_controls(
    failure,
):
    async def run():
        bot, owner = runtime()
        manager = bot.plugins
        manager.add.side_effect = PluginError(failure)
        configured = dict(manager.configured)
        ctx = interaction(bot)
        await status.plugin_add.callback(ctx, "example/invalid")
        ctx.response.defer.assert_awaited_once()
        ctx.followup.send.assert_awaited_once()
        result = ctx.followup.send.await_args.kwargs
        assert failure in result["embed"].description
        assert "view" not in result
        assert result["ephemeral"]
        assert result["allowed_mentions"].to_dict() == {"parse": []}
        assert manager.configured == configured
        assert not manager.active
        manager.stage_update.assert_not_called()
        owner.send.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("queued", [0, 3])
def test_clean_queues_all_repositories_off_thread_only_for_exit(queued):
    async def run():
        bot, _ = runtime()
        manager = bot.plugins
        manager.cleanup = Mock()
        ctx = interaction(bot)
        loop_thread = threading.get_ident()
        events = []
        ctx.response.defer.side_effect = lambda **_: events.append("defer")

        def clean():
            assert events == ["defer"]
            assert threading.get_ident() != loop_thread
            return queued

        manager.clean.side_effect = clean
        configured, active = dict(manager.configured), dict(manager.active)
        assert not status.plugin_clean.parameters
        await status.plugin_clean.callback(ctx)
        manager.clean.assert_called_once_with()
        manager.cleanup.assert_not_called()
        manager.stage_update.assert_not_called()
        assert manager.configured == configured
        assert manager.active == active
        text = ctx.followup.send.await_args.args[0]
        assert f"Queued {queued}" in text
        assert "cleanup at exit" in text
        assert "same pinned commits" in text
        assert "explicitly staged an update" in text
        assert "Configuration, secrets, data, and deployed files are untouched" in text
        assert ctx.followup.send.await_args.kwargs["ephemeral"]
        assert ctx.followup.send.await_args.kwargs["allowed_mentions"].to_dict() == {
            "parse": []
        }

    asyncio.run(run())


def test_clean_failure_reports_error_without_success_confirmation():
    async def run():
        bot, _ = runtime()
        bot.plugins.clean.side_effect = PluginError("Could not save cleanup request")
        ctx = interaction(bot)
        await status.plugin_clean.callback(ctx)
        ctx.followup.send.assert_awaited_once()
        assert (
            "Could not save cleanup request"
            in ctx.followup.send.await_args.kwargs["embed"].description
        )

    asyncio.run(run())


def test_incompatible_releases_are_silent_automatically_and_manual_warnings_only():
    async def run():
        bot, owner = runtime()
        bot.plugins.incompatible = {"new": "Requires a newer Cynthia version"}
        await ui.report_plugins(bot)
        owner.send.assert_not_awaited()
        ctx = interaction(bot)
        await status.plugin_refresh.callback(ctx)
        assert ctx.followup.send.await_count == 2
        warning = ctx.followup.send.await_args.kwargs
        assert warning["embed"].title == "Incompatible plugin releases"
        assert "Requires a newer Cynthia version" in warning["embed"].description
        assert not any(
            "view" in call.kwargs for call in ctx.followup.send.await_args_list
        )

    asyncio.run(run())


def core_offer(commit="c" * 40):
    return {
        "commit": commit,
        "version": "3.0.0",
        "tag": "v3.0.0",
        "released_at": 1750000000,
        "url": "https://github.com/example/cynthia/releases/tag/v3.0.0",
    }


def test_core_only_offer_is_deduplicated_but_manual_refresh_stays_fresh():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins.core = {"offer": core_offer()}
        await ui.report_plugins(bot)
        assert owner.send.await_count == 1
        first = owner.send.await_args.kwargs
        assert isinstance(first["view"], ui.CoreUpdate)
        assert first["view"].children[0].label == "Stage core"
        description = first["embed"].description
        assert "Version: 3.0.0" in description
        assert (
            "[v3.0.0](https://github.com/example/cynthia/releases/tag/v3.0.0)"
            in description
        )
        assert "Released: <t:1750000000:R>" in description
        await ui.report_plugins(bot, startup=False)
        assert owner.send.await_count == 1
        ctx = interaction(bot)
        await status.plugin_refresh.callback(ctx)
        assert ctx.followup.send.await_count == 2
        assert isinstance(ctx.followup.send.await_args.kwargs["view"], ui.CoreUpdate)
        bot.plugins.core["offer"] = core_offer("d" * 40)
        await ui.report_plugins(bot, startup=False)
        assert owner.send.await_count == 2
        fresh = SimpleNamespace(
            plugins=bot.plugins, owner=bot.owner, fetch_user=bot.fetch_user
        )
        await ui.report_plugins(fresh)
        assert owner.send.await_count == 3
        stop_views(owner.send)
        stop_views(ctx.followup.send)

    asyncio.run(run())


@pytest.mark.parametrize("stage_from", ["button", "command"])
def test_staging_clears_automatic_and_manual_notices(stage_from):
    async def run():
        bot, owner = runtime()
        bot.plugins.updates["other"] = "b" * 40
        bot.plugins.stage_update.side_effect = lambda name, commit: (
            bot.plugins.updates.pop(name)
        )
        automatic = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        manual = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        owner.send.return_value = automatic
        await ui.report_plugins(bot)
        automatic_view = owner.send.await_args.kwargs["view"]
        refresh = interaction(bot)
        refresh.followup.send.side_effect = [None, manual]
        await ui.report_plugins(bot, force=True, interaction=refresh)
        manual_view = refresh.followup.send.await_args.kwargs["view"]

        ctx = interaction(bot)
        ctx.message = manual
        if stage_from == "button":
            await manual_view.buttons["new"].callback(ctx)
        else:
            await status.plugin_update.callback(ctx, "new")
        for notice in (automatic, manual):
            notice.delete.assert_not_awaited()
            description = notice.edit.await_args.kwargs["embed"].description
            assert "**new**" not in description and "**other**" in description
        await automatic_view.buttons["other"].callback(interaction(bot))
        automatic.delete.assert_awaited_once()
        manual.delete.assert_awaited_once()
        stop_views(owner.send)
        stop_views(refresh.followup.send)

    asyncio.run(run())


def test_staging_core_clears_all_matching_notices():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins.core = {"offer": core_offer()}
        bot.plugins.stage_core_update = Mock()
        automatic = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        manual = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        owner.send.return_value = automatic
        await ui.report_plugins(bot)
        refresh = interaction(bot)
        refresh.followup.send.side_effect = [None, manual]
        await ui.report_plugins(bot, force=True, interaction=refresh)
        view = refresh.followup.send.await_args.kwargs["view"]
        ctx = interaction(bot)
        ctx.message = manual
        await view.children[0].callback(ctx)
        automatic.delete.assert_awaited_once()
        manual.delete.assert_awaited_once()
        stop_views(owner.send)
        stop_views(refresh.followup.send)

    asyncio.run(run())


def test_stage_all_keeps_failed_offers_and_deletes_empty_pages():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {f"new-{i}": f"{i:040x}" for i in range(25)}

        def stage(name, commit):
            if name == "new-3":
                raise PluginError("release changed")
            bot.plugins.updates.pop(name)

        bot.plugins.stage_update.side_effect = stage
        first = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        second = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        owner.send.side_effect = [first, second]
        await ui.report_plugins(bot)
        view = owner.send.await_args_list[0].kwargs["view"]
        await view.all_button.callback(interaction(bot))
        first.delete.assert_not_awaited()
        description = first.edit.await_args.kwargs["embed"].description
        assert "**new-3**" in description and "**new-4**" not in description
        second.delete.assert_awaited_once()
        assert set(bot.plugins.updates) == {"new-3"}
        stop_views(owner.send)

    asyncio.run(run())


def test_core_stage_is_owner_only_deferred_off_thread_and_does_not_install():
    async def run():
        bot, _ = runtime()
        manager = bot.plugins
        events = []
        loop_thread = threading.get_ident()

        def stage(commit):
            assert commit == "c" * 40
            assert events == ["defer"]
            assert threading.get_ident() != loop_thread

        manager.stage_core_update = Mock(side_effect=stage)
        view = ui.CoreUpdate(manager, bot.owner, "c" * 40)
        ctx = interaction(bot, user=7)
        ctx.response.defer.side_effect = lambda **_: events.append("defer")
        button = view.children[0]
        await button.callback(ctx)
        manager.stage_core_update.assert_not_called()
        ctx.response.defer.assert_not_awaited()
        ctx.user.id = 42
        ctx.message = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        await button.callback(ctx)
        manager.stage_core_update.assert_called_once_with("c" * 40)
        assert button.disabled
        assert "Restart Cynthia" in ctx.followup.send.await_args.args[0]
        assert "running process is unchanged" in ctx.followup.send.await_args.args[0]
        ctx.message.delete.assert_awaited_once()
        manager.stage_update.assert_not_called()
        assert not manager.active
        await button.callback(ctx)
        manager.stage_core_update.assert_called_once()
        assert "already being staged" in ctx.followup.send.await_args.args[0]
        assert all(
            call.kwargs["allowed_mentions"].to_dict() == {"parse": []}
            for call in ctx.followup.send.await_args_list
        )
        view.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", [PluginError("release changed"), RuntimeError("offline")]
)
def test_core_stage_failure_keeps_button_retryable(failure):
    async def run():
        bot, _ = runtime()
        manager = bot.plugins
        manager.stage_core_update = Mock(side_effect=failure)
        view = ui.CoreUpdate(manager, bot.owner, "c" * 40)
        ctx = interaction(bot)
        await view.children[0].callback(ctx)
        assert not view.children[0].disabled
        assert not view.staging
        text = ctx.followup.send.await_args.kwargs["embed"].description
        assert "release changed" in text or "Check the bot logs" in text
        manager.stage_core_update.side_effect = None
        await view.children[0].callback(ctx)
        assert view.children[0].disabled
        view.stop()

    asyncio.run(run())


def test_stage_all_plugins_never_stages_core():
    async def run():
        bot, owner = runtime()
        manager = bot.plugins
        manager.core = {"offer": core_offer()}
        manager.stage_core_update = Mock()
        manager.stage_update.side_effect = lambda name, commit: manager.updates.pop(
            name
        )
        await ui.report_plugins(bot)
        views = [call.kwargs["view"] for call in owner.send.await_args_list]
        core_view = next(view for view in views if isinstance(view, ui.CoreUpdate))
        plugin_view = next(
            view for view in views if not isinstance(view, ui.CoreUpdate)
        )
        ctx = interaction(bot)
        await plugin_view.children[-1].callback(ctx)
        manager.stage_update.assert_called_once_with("new", "a" * 40)
        manager.stage_core_update.assert_not_called()
        assert not core_view.children[0].disabled
        stop_views(owner.send)

    asyncio.run(run())


def test_failed_core_notification_retries_and_pending_core_is_summarized():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins.core = {"offer": core_offer()}
        owner.send.side_effect = RuntimeError("offline")
        await ui.report_plugins(bot)
        assert not bot._core_offers_reported
        owner.send.side_effect = None
        await ui.report_plugins(bot, startup=False)
        assert bot._core_offers_reported == {"c" * 40}
        bot.plugins.core = {"pending": {"version": "3.0.0", "commit": "c" * 40}}
        ctx = interaction(bot)
        await status.plugin_refresh.callback(ctx)
        ctx.followup.send.assert_awaited_once()
        text = ctx.followup.send.await_args.kwargs["embed"].description
        assert "Core staged: 3.0.0" in text
        stop_views(owner.send)

    asyncio.run(run())


def test_automatic_reports_dedupe_per_commit_and_errors_but_manual_is_fresh():
    async def run():
        bot, owner = runtime()
        bot.plugins.errors = {"broken": "Missing dependency"}
        await ui.report_plugins(bot)
        assert owner.send.await_count == 2
        await ui.report_plugins(bot, startup=False)
        assert owner.send.await_count == 2
        bot.plugins.updates["new"] = "b" * 40
        await ui.report_plugins(bot, startup=False)
        assert owner.send.await_count == 3
        await ui.report_plugins(bot, startup=False, force=True)
        assert owner.send.await_count == 5
        # A new bot session announces the offer again.
        fresh = SimpleNamespace(
            plugins=bot.plugins, owner=bot.owner, fetch_user=bot.fetch_user
        )
        await ui.report_plugins(fresh)
        assert owner.send.await_count == 7
        stop_views(owner.send)

    asyncio.run(run())


def test_failed_delivery_does_not_consume_offer():
    async def run():
        bot, owner = runtime()
        owner.send.side_effect = RuntimeError("offline")
        await ui.report_plugins(bot)
        assert not bot._plugin_offers_reported
        owner.send.side_effect = None
        await ui.report_plugins(bot, startup=False)
        assert bot._plugin_offers_reported == {("new", "a" * 40)}
        stop_views(owner.send)

    asyncio.run(run())


def test_startup_config_failure_is_reported_without_sensitive_details():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins.errors = {"broken": "secret plugin error"}
        bot.dman = SimpleNamespace(
            _startup_configuration_failures={"ExampleDaemon": "secret configuration"}
        )
        await ui.report_plugins(bot)
        embeds = [call.kwargs["embed"] for call in owner.send.await_args_list]
        assert any(embed.title == "Plugin loading errors" for embed in embeds)
        assert all("secret plugin error" not in embed.description for embed in embeds)
        alert = next(
            embed for embed in embeds if embed.title == "Configuration failures"
        )
        assert "ExampleDaemon" in alert.description
        assert "secret configuration" not in alert.description
        count = owner.send.await_count
        await ui.report_plugins(bot, startup=False)
        assert owner.send.await_count == count

    asyncio.run(run())


def test_failed_config_alert_is_retried():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.dman = SimpleNamespace(_startup_configuration_failures={"Worker": "failed"})
        owner.send.side_effect = RuntimeError("offline")
        await ui.report_plugins(bot)
        assert not bot._startup_config_errors_reported
        owner.send.side_effect = None
        await ui.report_plugins(bot, startup=False)
        assert bot._startup_config_errors_reported == {"Worker"}

    asyncio.run(run())


def test_new_installs_are_offered_and_paginated_stage_all_handles_failure():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {f"new-{i}": f"{i:040x}" for i in range(25)}

        def stage(name, commit):
            if name == "new-3":
                raise PluginError("release changed")
            bot.plugins.updates.pop(name)

        bot.plugins.stage_update.side_effect = stage
        await ui.report_plugins(bot)
        assert owner.send.await_count == 2
        first, second = [call.kwargs["view"] for call in owner.send.await_args_list]
        ctx = interaction(bot, user=7)
        await first.children[-1].callback(ctx)
        bot.plugins.stage_update.assert_not_called()
        ctx.user.id = 42
        await first.children[-1].callback(ctx)
        ctx.response.defer.assert_awaited_once()
        assert bot.plugins.stage_update.call_count == 25
        assert bot.plugins.updates == {"new-3": f"{3:040x}"}
        assert not first.buttons["new-3"].disabled
        assert all(button.disabled for button in second.children)
        assert "release changed" in ctx.followup.send.await_args.args[0]
        stop_views(owner.send)

    asyncio.run(run())


def test_startup_announces_only_newly_installed_active_versions():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins.active = {
            name: Plugin(name, "", version="2.1") for name in ("new", "existing")
        }
        bot.plugins.installed = ["new", "failed"]
        await ui.report_plugins(bot)
        embed = owner.send.await_args.kwargs["embed"]
        assert embed.title == "Plugins installed"
        assert embed.description == "**new**: 2.1"
        await ui.report_plugins(bot, startup=False)
        assert owner.send.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "command,args,method,expected",
    [
        (status.plugin_update, ("new",), "stage_update", ("new", "a" * 40)),
        (status.plugin_enable, ("new",), "set_enabled", ("new", True)),
        (status.plugin_disable, ("new",), "set_enabled", ("new", False)),
    ],
)
def test_mutations_defer_and_do_not_change_live_plugins(
    command, args, method, expected
):
    async def run():
        bot, _ = runtime()
        ctx = interaction(bot)
        active = dict(bot.plugins.active)
        events = []
        ctx.response.defer.side_effect = lambda **_: events.append("defer")

        def change(*values):
            assert events == ["defer"]
            assert values == expected

        getattr(bot.plugins, method).side_effect = change
        await command.callback(ctx, *args)
        getattr(bot.plugins, method).assert_called_once_with(*expected)
        assert bot.plugins.active == active
        assert "restart" in ctx.followup.send.await_args.args[0].lower()

    asyncio.run(run())


def test_update_missing_offer_and_poll_failure_are_reported():
    async def run():
        bot, _ = runtime()
        ctx = interaction(bot)
        await status.plugin_update.callback(ctx, "missing")
        bot.plugins.stage_update.assert_not_called()
        assert (
            "/plugin updates"
            in ctx.followup.send.await_args.kwargs["embed"].description
        )
        bot.plugins.poll.side_effect = PluginError("fetch failed")
        await status.plugin_refresh.callback(ctx)
        assert (
            "fetch failed" in ctx.followup.send.await_args.kwargs["embed"].description
        )

    asyncio.run(run())


def test_background_fetch_failures_are_silent_but_manual_updates_report_them():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins._poll_errors = {"new": "git failed (exit status 128)."}
        await ui.report_plugins(bot)
        await ui.report_plugins(bot, startup=False)
        await ui.report_plugins(
            bot, startup=False, force=True, include_update_errors=True
        )
        owner.send.assert_not_awaited()

        unrelated = interaction(bot)
        await ui.report_plugins(bot, startup=False, interaction=unrelated)
        assert all(
            call.kwargs["embed"].title != "Plugin update check failures"
            for call in unrelated.followup.send.await_args_list
        )

        ctx = interaction(bot)
        await status.plugin_refresh.callback(ctx)
        embeds = [call.kwargs["embed"] for call in ctx.followup.send.await_args_list]
        assert any(embed.title == "Plugin update check failures" for embed in embeds)
        assert all(embed.title != "Plugin loading errors" for embed in embeds)
        failure = next(
            embed for embed in embeds if embed.title == "Plugin update check failures"
        )
        assert "new" in failure.description
        assert "running plugins are unchanged" in failure.description.lower()
        owner.send.assert_not_awaited()

        ctx = interaction(bot)
        await status.plugin_update.callback(ctx, "new")
        text = ctx.followup.send.await_args.kwargs["embed"].description
        assert "update check failed" in text.lower()
        bot.plugins.stage_update.assert_not_called()

    asyncio.run(run())


def test_background_load_errors_still_report_without_fetch_failures():
    async def run():
        bot, owner = runtime()
        bot.plugins.updates = {}
        bot.plugins.errors = {"broken": "Could not load plugin."}
        bot.plugins._poll_errors = {"new": "git failed (exit status 128)."}
        await ui.report_plugins(bot, startup=False)
        owner.send.assert_awaited_once()
        embed = owner.send.await_args.kwargs["embed"]
        assert embed.title == "Plugin loading errors"
        assert "broken" in embed.description
        assert "**new**" not in embed.description

    asyncio.run(run())


def test_info_and_list_show_inactive_pending_install_and_settings():
    async def run():
        bot, _ = runtime()
        for command, args in (
            (status.plugin_info, ("new",)),
            (status.plugin_list, ()),
        ):
            ctx = interaction(bot)
            await command.callback(ctx, *args)
            ctx.response.defer.assert_awaited_once()
            text = ctx.followup.send.await_args.kwargs["embed"].description
            for expected in (
                "Configured version: 2",
                "Active version: not loaded",
                "Setting: disabled",
                "Staged: yes",
                f"Available commit: [`{'a' * 12}`]",
                "https://github.com/example/new",
            ):
                assert expected in text

    asyncio.run(run())


@pytest.mark.parametrize("command", [status.plugin_info, status.plugin_list])
def test_plugin_metadata_separates_installed_and_available_release(command):
    async def run():
        bot, _ = runtime()
        manager = bot.plugins
        manager.active["new"] = Plugin("new", "", version="1")
        manager._state["new"].update(commit="b" * 40, released_at=1700000000)
        manager.releases = {"new": "v2"}
        manager.release_times = {"new": 1750000000}
        ctx = interaction(bot)
        args = ("new",) if command.name == "info" else ()
        await command.callback(ctx, *args)
        text = ctx.followup.send.await_args.kwargs["embed"].description
        repository = "https://github.com/example/new"
        assert f"Repository: [{repository}]({repository})" in text
        assert (
            f"Installed commit: [`{'b' * 12}`]({repository}/commit/{'b' * 40})" in text
        )
        assert "Installed release published: <t:1700000000:R>" in text
        assert "Available release: v2" in text
        assert (
            f"Available commit: [`{'a' * 12}`]({repository}/commit/{'a' * 40})" in text
        )
        assert "Available release published: <t:1750000000:R>" in text
        assert "Active version: 1" in text

    asyncio.run(run())


def test_plugin_metadata_gracefully_handles_old_or_uninstalled_receipts():
    async def run():
        bot, _ = runtime()
        bot.plugins._state["new"] = {"commit": "b" * 40}
        ctx = interaction(bot)
        await status.plugin_info.callback(ctx, "new")
        text = ctx.followup.send.await_args.kwargs["embed"].description
        assert "Installed release published: unavailable" in text
        assert "Available release published: unavailable" in text
        bot.plugins._state["new"] = {"pending": "a" * 40}
        await status.plugin_info.callback(ctx, "new")
        text = ctx.followup.send.await_args.kwargs["embed"].description
        assert "Installed commit: unavailable" in text
        assert "Staged: yes" in text
        assert "Available commit: [`aaaaaaaaaaaa`]" in text

    asyncio.run(run())


def test_paginated_plugin_list_preserves_repository_and_commit_links():
    async def run():
        bot, _ = runtime()
        bot.plugins.configured = {
            f"plugin-{i}": Plugin(
                f"plugin-{i}", f"https://github.com/example/plugin-{i}", version="2"
            )
            for i in range(25)
        }
        bot.plugins.updates = dict.fromkeys(bot.plugins.configured, "a" * 40)
        ctx = interaction(bot)
        await status.plugin_list.callback(ctx)
        pages = [
            call.kwargs["embed"].description
            for call in ctx.followup.send.await_args_list
        ]
        assert len(pages) > 1
        assert all(len(page) <= 4000 for page in pages)
        for name, configured in bot.plugins.configured.items():
            page = next(page for page in pages if f"**{name}**" in page)
            assert (
                f"Repository: [{configured.repository}]({configured.repository})"
                in page
            )
            assert (
                f"Available commit: [`{'a' * 12}`]"
                f"({configured.repository}/commit/{'a' * 40})"
            ) in page

    asyncio.run(run())


def test_ready_logs_loaded_plugin_names_and_versions_once(monkeypatch):
    import cynthia.bot.bot as bot_module

    async def run():
        bot, _ = runtime()
        bot.plugins.active = {
            "second": Plugin("second", "", version="2.3.4"),
            "first": Plugin("first", "", version="1.2.3"),
        }
        bot._plugins_reported = False
        bot.change_presence = AsyncMock()
        bot.start_plugin_polling = Mock()
        monkeypatch.setattr(bot_module, "load_onmessage", AsyncMock())
        monkeypatch.setattr(bot_module, "run_plugin_hooks", AsyncMock())
        monkeypatch.setattr(ui, "report_plugins", AsyncMock())
        notice = Mock()
        monkeypatch.setattr(bot_module._logger, "notice", notice)
        await Bot.on_ready(bot)
        await Bot.on_ready(bot)
        loaded_calls = [
            call for call in notice.call_args_list if "Loaded plugins" in call.args[0]
        ]
        assert len(loaded_calls) == 1
        message = loaded_calls[0].args[0] % loaded_calls[0].args[1:]
        assert "first 1.2.3" in message
        assert "second 2.3.4" in message
        assert "new" not in message

    asyncio.run(run())


@pytest.mark.parametrize("failure", [None, PluginError("core release unavailable")])
def test_ready_checks_core_once_off_thread_before_report_even_on_failure(
    monkeypatch, failure
):
    import cynthia.bot.bot as bot_module

    async def run():
        bot, _ = runtime()
        bot._plugins_reported = False
        bot.change_presence = AsyncMock()
        bot.start_plugin_polling = Mock()
        events = []
        loop_thread = threading.get_ident()

        def check_core():
            assert threading.get_ident() != loop_thread
            events.append("check")
            if failure:
                raise failure
            bot.plugins.core = {"offer": core_offer()}

        async def report(client):
            events.append("report")
            assert client is bot
            if not failure:
                assert client.plugins.core["offer"]["commit"] == "c" * 40

        bot.plugins.check_core = Mock(side_effect=check_core)
        monkeypatch.setattr(bot_module, "load_onmessage", AsyncMock())
        monkeypatch.setattr(bot_module, "run_plugin_hooks", AsyncMock())
        monkeypatch.setattr(ui, "report_plugins", AsyncMock(side_effect=report))
        exception = Mock()
        monkeypatch.setattr(bot_module._logger, "exception", exception)
        await Bot.on_ready(bot)
        await Bot.on_ready(bot)
        assert events == ["check", "report"]
        bot.plugins.check_core.assert_called_once_with()
        assert bot.start_plugin_polling.call_count == 2
        assert bot.change_presence.await_count == 2
        assert exception.call_count == bool(failure)

    asyncio.run(run())


def test_polling_sleeps_first_retries_failure_and_is_cancellable(monkeypatch):
    async def run():
        bot, owner = runtime()
        sleeps = []
        checks = 0
        original_sleep = asyncio.sleep

        async def sleep(seconds):
            sleeps.append(seconds)
            assert bot.plugins.poll.call_count == len(sleeps) - 1
            if len(sleeps) == 3:
                raise asyncio.CancelledError
            await original_sleep(0)

        def poll():
            nonlocal checks
            checks += 1
            if checks == 1:
                raise PluginError("offline")

        bot.plugins.poll.side_effect = poll
        monkeypatch.setattr(ui.asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await ui.poll_plugins(bot)
        assert sleeps == [900, 900, 900]
        assert bot.plugins.poll.call_count == 2
        assert owner.send.await_count == 1
        stop_views(owner.send)

    asyncio.run(run())


def test_bot_owns_one_polling_task_and_cleanup_cancels_it(monkeypatch):
    async def run():
        state, _ = runtime()
        bot = Bot.__new__(Bot)
        commands.Bot.__init__(bot, command_prefix="!", intents=discord.Intents.none())
        bot.plugins = state.plugins
        bot.messenger = SimpleNamespace(msg_owner=AsyncMock())
        bot.test_mode = False
        bot._cleanup_task = None
        bot._plugin_poll_task = None
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def poll(_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(ui, "poll_plugins", poll)
        Bot.start_plugin_polling(bot)
        task = bot._plugin_poll_task
        Bot.start_plugin_polling(bot)
        assert bot._plugin_poll_task is task
        await entered.wait()
        bot._dman_monitor_task = None
        bot.onexit = None
        bot.rowan = None
        monkeypatch.setattr(commands.Bot, "close", AsyncMock())
        await Bot._close_once(bot)
        assert cancelled.is_set()
        assert task.cancelled()
        assert bot._plugin_poll_task is None

    asyncio.run(run())


def test_test_mode_never_starts_polling():
    bot, _ = runtime()
    bot.test_mode = True
    bot._cleanup_task = None
    bot._plugin_poll_task = None
    Bot.start_plugin_polling(bot)
    assert bot._plugin_poll_task is None
