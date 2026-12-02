import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord import app_commands

from cynthia.bot.applications.daemons import (
    daemon_status,
    dependency_lines,
    loaded_daemons,
)
from cynthia.utils.ipc import DaemonUnavailable


def _interaction(loaded, running=None, request=None):
    return SimpleNamespace(
        client=SimpleNamespace(
            owner="1",
            dman=SimpleNamespace(
                loaded_daemons=loaded,
                running_daemons=running or {},
                request=request or AsyncMock(return_value={"worker_running": True}),
            ),
        ),
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_daemon_status_includes_stopped_exited_and_unavailable_services():
    cls = SimpleNamespace(IPC_SERVICE=True)
    loaded = dict.fromkeys(("Capture", "Missing", "Exited", "Healthy"), cls)
    alive = lambda pid: SimpleNamespace(
        process=SimpleNamespace(is_alive=lambda: True, pid=pid)
    )
    running = {
        "Capture": alive(10),
        "Healthy": alive(11),
        "Exited": SimpleNamespace(
            process=SimpleNamespace(is_alive=lambda: False, exitcode=1)
        ),
    }

    async def request(name, operation, **kwargs):
        if name == "Capture":
            raise DaemonUnavailable("private failure details")
        return {"worker_running": True, "connected": False, "token": "not displayed"}

    interaction = _interaction(loaded, running, AsyncMock(side_effect=request))
    asyncio.run(daemon_status.callback(interaction))
    interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    embed = interaction.followup.send.await_args.kwargs["embeds"][0]
    fields = {field.name: field.value for field in embed.fields}
    assert set(fields) == set(loaded)
    assert "Unavailable" in fields["Capture"]
    assert "Available" in fields["Healthy"] and "Connected: No" in fields["Healthy"]
    assert "Stopped" in fields["Missing"] and "Exited" in fields["Exited"]
    assert "not displayed" not in str(embed.to_dict())
    assert interaction.client.dman.request.await_count == 2


def test_daemon_status_probes_services_concurrently():
    async def run():
        entered = asyncio.Queue()
        release = asyncio.Event()

        async def request(name, *args, **kwargs):
            entered.put_nowait(name)
            await release.wait()
            return {}

        loaded = dict.fromkeys(("One", "Two"), SimpleNamespace(IPC_SERVICE=True))
        instance = SimpleNamespace(
            process=SimpleNamespace(is_alive=lambda: True, pid=1)
        )
        interaction = _interaction(loaded, dict.fromkeys(loaded, instance), request)
        task = asyncio.create_task(daemon_status.callback(interaction))
        try:
            assert {await asyncio.wait_for(entered.get(), 1) for _ in loaded} == set(
                loaded
            )
            release.set()
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_status_displays_plugin_defined_flags_and_declared_text_only():
    cls = SimpleNamespace(IPC_SERVICE=True, STATUS_FIELDS=("implementation",))
    instance = SimpleNamespace(process=SimpleNamespace(is_alive=lambda: True, pid=1))
    interaction = _interaction(
        {"Worker": cls},
        {"Worker": instance},
        AsyncMock(
            return_value={
                "custom_flag": True,
                "implementation": "example",
                "token": "private",
            }
        ),
    )
    asyncio.run(daemon_status.callback(interaction))
    field = interaction.followup.send.await_args.kwargs["embeds"][0].fields[0]
    assert "Custom flag: Yes" in field.value
    assert "Implementation: example" in field.value
    assert "private" not in field.value


def test_dependency_tree_preserves_shared_and_missing_edges_and_handles_cycles():
    loaded = {
        "Root": SimpleNamespace(REQUIRES=("B", "C", "Missing")),
        "B": SimpleNamespace(REQUIRES=("Shared",)),
        "C": SimpleNamespace(REQUIRES=(), OPTIONAL_PEERS=("Shared",)),
        "Shared": SimpleNamespace(REQUIRES=()),
        "Independent": SimpleNamespace(REQUIRES=()),
    }
    lines = dependency_lines(loaded)
    assert "|  `- Shared" in lines
    assert "|  `- Shared [shared] [optional]" in lines
    assert "`- Missing [missing]" in lines
    assert "Independent" in lines
    cycle = {
        "A": SimpleNamespace(REQUIRES=("B",)),
        "B": SimpleNamespace(REQUIRES=("A",)),
    }
    assert any("[cycle]" in line for line in dependency_lines(cycle))
    peers = {
        "A": SimpleNamespace(REQUIRES=(), OPTIONAL_PEERS=("B",)),
        "B": SimpleNamespace(REQUIRES=(), OPTIONAL_PEERS=("A",)),
    }
    assert any("[peer link] [optional]" in line for line in dependency_lines(peers))


def test_loaded_dependency_embeds_cover_large_inventory_without_discord_overflow():
    loaded = {
        f"Worker{index:03d}" + "x" * 80: SimpleNamespace(REQUIRES=())
        for index in range(90)
    }
    interaction = _interaction(loaded)
    asyncio.run(loaded_daemons.callback(interaction))
    pages = [interaction.response.send_message.await_args.kwargs["embeds"]]
    pages.extend(
        call.kwargs["embeds"] for call in interaction.followup.send.await_args_list
    )
    embeds = [embed for page in pages for embed in page]
    assert len(embeds) > 1
    assert all(
        len(embed.description) <= 4096 and len(embed) <= 6000 for embed in embeds
    )
    assert all(len(page) <= 10 and sum(map(len, page)) <= 6000 for page in pages)
    descriptions = "\n".join(embed.description for embed in embeds)
    assert all(name in descriptions for name in loaded)


@pytest.mark.parametrize("command", (daemon_status, loaded_daemons))
def test_daemon_inventory_commands_reject_non_owner(command):
    interaction = _interaction({})
    interaction.user.id = 2

    async def run():
        with pytest.raises(app_commands.CheckFailure, match="owner"):
            for check in command.checks:
                await check(interaction)

    asyncio.run(run())
