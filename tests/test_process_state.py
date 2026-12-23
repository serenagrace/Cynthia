import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cynthia.bot.applications import control as commands
from cynthia.daemons.process_control import ProcessControl, ProcessError
from cynthia.daemons.process_state import ProcessState


def test_process_state_survives_reload_and_fresh_reset(tmp_path):
    path = tmp_path / "process-state.json"
    state = ProcessState(path)
    state.stopped.update(("capture", "cv"))
    state.restore["capture"] = ["cv"]
    state.save()

    loaded = ProcessState(path)
    assert loaded.stopped == {"capture", "cv"}
    assert loaded.restore == {"capture": ["cv"]}
    loaded.reset()
    assert ProcessState(path).stopped == set()
    assert ProcessState(path).restore == {}


def test_process_state_rejects_invalid_or_symlinked_state(tmp_path):
    path = tmp_path / "process-state.json"
    path.write_text(
        json.dumps({"version": 1, "stopped": ["../capture"], "restore": {}})
    )
    with pytest.raises(ValueError):
        ProcessState(path)

    path.unlink()
    path.symlink_to(tmp_path / "other.json")
    with pytest.raises(OSError):
        ProcessState(path)


def test_process_control_checks_stream_and_restores_only_previous_dependents(tmp_path):
    class Policy:
        def __init__(self, target, running=True, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires
            self.running = running

        async def process_status(self):
            return {"running": self.running}

        async def process_stop(self):
            events.append(("stop", self.PROCESS_TARGET))
            self.running = False

        async def process_start(self):
            events.append(("start", self.PROCESS_TARGET))
            self.running = True

    class Guard:
        value = None

        async def process_stream_guard(self):
            return self.value

    async def run():
        nonlocal events
        guard = Guard()
        capture = Policy("capture")
        cv = Policy("cv", requires=("capture",))
        web = Policy("webrtc", requires=("capture",))
        obs = Policy("obs", running=False, requires=("capture",))
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={
                    "guard": guard,
                    "capture": capture,
                    "cv": cv,
                    "web": web,
                    "obs": obs,
                },
            )
        )
        assert await control.stop("capture") == {"confirmation_required": True}
        assert not state.stopped
        guard.value = True
        with pytest.raises(ProcessError, match="active stream"):
            await control.stop("capture", confirm_unknown=True)
        assert not state.stopped
        guard.value = False
        await control.stop("capture")
        assert state.stopped == {"capture", "cv", "webrtc"}
        assert events[-1] == ("stop", "capture")
        await control.stop("capture")
        await control.stop("cv")
        events.clear()
        await control.start("capture")
        assert events == [("start", "capture"), ("start", "webrtc")]
        assert state.stopped == {"cv"}
        assert not obs.running

    events = []
    asyncio.run(run())


@pytest.mark.parametrize("changed", [True, None])
def test_process_control_rechecks_stream_after_preflight(tmp_path, changed):
    class Guard:
        value = False

        async def process_stream_guard(self):
            return self.value

    class Policy:
        PROCESS_TARGET = "capture"
        stopped = False

        async def process_status(self):
            return {"running": True}

        async def process_can_stop(self):
            guard.value = changed

        async def process_stop(self):
            self.stopped = True

    async def run():
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={"capture": policy, "guard": guard},
            )
        )
        if changed:
            with pytest.raises(ProcessError, match="stream"):
                await control.stop("capture")
        else:
            assert await control.stop("capture") == {"confirmation_required": True}
        assert not state.stopped
        assert not policy.stopped
        assert not state.path.exists()

    guard, policy = Guard(), Policy()
    asyncio.run(run())


def test_process_stop_stops_no_further_targets_if_stream_starts_midway(tmp_path):
    class Guard:
        active = False

        async def process_stream_guard(self):
            return self.active

    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires

        async def process_status(self):
            return {"running": True}

        async def process_stop(self):
            stopped.append(self.PROCESS_TARGET)
            guard.active = True

    async def run():
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={
                    "guard": guard,
                    "capture": Policy("capture"),
                    "cv": Policy("cv", ("capture",)),
                },
            )
        )
        with pytest.raises(ProcessError, match="active stream"):
            await control.stop("capture")
        assert stopped == ["cv"]
        assert state.stopped == {"cv"}

    guard, stopped = Guard(), []
    asyncio.run(run())


def test_cancelled_intermediate_stream_check_releases_unattempted_intent(tmp_path):
    class Guard:
        calls = 0

        async def process_stream_guard(self):
            self.calls += 1
            if self.calls == 4:
                entered.set()
                await asyncio.Event().wait()
            return False

    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires

        async def process_status(self):
            return {"running": True}

        async def process_stop(self):
            pass

    async def run():
        nonlocal entered
        entered = asyncio.Event()
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={
                    "guard": Guard(),
                    "capture": Policy("capture"),
                    "cv": Policy("cv", ("capture",)),
                },
            )
        )
        task = asyncio.create_task(control.stop("capture"))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.stopped == {"cv"}

    entered = None
    asyncio.run(run())


def test_guarded_start_checks_dependencies_and_excludes_process_stop(tmp_path):
    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires
            self.running = True

        async def process_status(self):
            return {"running": self.running}

        async def process_stop(self):
            self.running = False

    class Guard:
        live = False

        async def process_stream_guard(self):
            return self.live

    async def run():
        capture = Policy("capture")
        obs = Policy("obs", ("capture",))
        guard = Guard()
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={"capture": capture, "obs": obs, "guard": guard},
            )
        )
        state.stopped.add("capture")
        with pytest.raises(ProcessError, match="Start capture"):
            async with control.guarded_start(("obs",)):
                pytest.fail("Started with a suspended dependency")
        state.stopped.clear()
        capture.running = False
        with pytest.raises(ProcessError, match="capture is not running"):
            async with control.guarded_start(("obs",)):
                pytest.fail("Started with an unavailable dependency")
        capture.running = True
        async with control.guarded_start(("obs",)):
            stop = asyncio.create_task(control.stop("capture"))
            await asyncio.sleep(0)
            assert not stop.done()
            guard.live = True
        with pytest.raises(ProcessError, match="stream"):
            await stop
        assert capture.running and obs.running and not state.stopped

    asyncio.run(run())


def test_process_stop_holds_output_guard_through_preflight_and_stop(tmp_path):
    class Policy:
        PROCESS_TARGET = "work"
        held = False

        @asynccontextmanager
        async def process_output_hold(self):
            self.held = True
            try:
                yield
            finally:
                self.held = False

        async def process_stream_guard(self):
            assert self.held
            return False

        async def process_status(self):
            assert self.held
            return {"running": True}

        async def process_stop(self):
            assert self.held
            raise RuntimeError("synthetic stop failure")

    async def run():
        policy = Policy()
        control = ProcessControl(
            SimpleNamespace(
                process_state=ProcessState(tmp_path / "state.json"),
                manager_policies={"work": policy},
            )
        )
        with pytest.raises(ProcessError, match="synthetic stop failure"):
            await control.stop("work")
        assert not policy.held

    asyncio.run(run())


def test_unavailable_output_guard_requires_unknown_confirmation(tmp_path):
    class Policy:
        PROCESS_TARGET = "work"
        stopped = False

        @asynccontextmanager
        async def process_output_hold(self):
            raise RuntimeError("unavailable")
            yield

        async def process_stream_guard(self):
            return None

        async def process_status(self):
            return {"running": True}

        async def process_stop(self):
            self.stopped = True

    async def run():
        policy = Policy()
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies={"work": policy})
        )
        assert await control.stop("work") == {"confirmation_required": True}
        assert not policy.stopped and not state.stopped
        assert (await control.stop("work", confirm_unknown=True))["stopped"] == "work"
        assert policy.stopped

    asyncio.run(run())


def test_explicit_dependent_stop_preserves_transitive_restore_order(tmp_path):
    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires
            self.running = True

        async def process_status(self):
            return {"running": self.running}

        async def process_stop(self):
            self.running = False

        async def process_start(self):
            events.append(self.PROCESS_TARGET)
            self.running = True

    class Guard:
        async def process_stream_guard(self):
            return False

    async def run():
        policies = {
            "capture": Policy("capture"),
            "middle": Policy("middle", ("capture",)),
            "leaf": Policy("leaf", ("middle",)),
            "guard": Guard(),
        }
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies=policies)
        )
        await control.stop("capture")
        assert state.restore["capture"] == ["middle", "leaf"]
        await control.stop("middle")
        assert state.restore["capture"] == []
        assert state.restore["middle"] == ["leaf"]
        await control.start("capture")
        assert events == ["capture"]
        await control.start("middle")
        assert events == ["capture", "middle", "leaf"]
        assert not state.stopped

    events = []
    asyncio.run(run())


def test_process_confirmation_is_owner_only_one_use_and_rechecks_stream():
    async def run():
        controller = SimpleNamespace(
            providers=lambda: {"capture": SimpleNamespace()},
            stop=AsyncMock(
                side_effect=[
                    {"confirmation_required": True},
                    ProcessError("Stream is live."),
                ]
            ),
        )
        client = SimpleNamespace(
            owner="1", dman=SimpleNamespace(process_control=controller)
        )

        def interaction(user_id):
            return SimpleNamespace(
                client=client,
                user=SimpleNamespace(id=user_id),
                guild=None,
                response=SimpleNamespace(
                    defer=AsyncMock(),
                    send_message=AsyncMock(),
                    edit_message=AsyncMock(),
                ),
                followup=SimpleNamespace(send=AsyncMock()),
            )

        owner = interaction(1)
        stranger = interaction(2)
        with pytest.raises(discord.app_commands.CheckFailure):
            await commands.process_stop.checks[0](stranger)
        await commands.process_stop.callback(owner, "capture")
        sent = owner.followup.send.await_args.kwargs
        view = sent["view"]
        assert isinstance(view, commands.ProcessConfirmation)
        assert view.confirm.style == discord.ButtonStyle.danger
        assert not await view.interaction_check(stranger)
        assert controller.stop.await_count == 1
        assert await view.interaction_check(owner)
        await view.confirm.callback(owner)
        assert controller.stop.await_count == 2
        assert controller.stop.await_args.kwargs == {"confirm_unknown": True}
        assert (
            "Stream is live"
            in owner.followup.send.await_args.kwargs["embed"].description
        )
        await view.confirm.callback(owner)
        assert controller.stop.await_count == 2

    asyncio.run(run())


def test_process_commands_hide_private_targets_and_report_unavailable():
    async def run():
        controller = SimpleNamespace(
            providers=lambda: {
                "capture": SimpleNamespace(),
                "obs": SimpleNamespace(PROCESS_DM_ONLY=True),
                "private": SimpleNamespace(PROCESS_HIDDEN=True),
            },
            status=AsyncMock(side_effect=RuntimeError("unavailable")),
        )
        client = SimpleNamespace(
            owner="1", dman=SimpleNamespace(process_control=controller)
        )
        owner = SimpleNamespace(
            user=SimpleNamespace(id=1),
            client=client,
            guild=object(),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        choices = await commands.process_choices(owner, "")
        assert [choice.value for choice in choices] == ["capture"]
        with pytest.raises(discord.app_commands.CheckFailure):
            await commands.process_start.callback(owner, "obs")
        with pytest.raises(discord.app_commands.CheckFailure):
            await commands.process_start.callback(owner, "private")
        await commands.process_status.callback(owner)
        status = owner.followup.send.await_args.kwargs["embed"].description
        assert status == "capture: state unavailable."
        controller.status.side_effect = None
        controller.status.return_value = {"running": True, "stopped": True}
        await commands.process_status.callback(owner)
        status = owner.followup.send.await_args.kwargs["embed"].description
        assert "Running despite stop intent" in status

    asyncio.run(run())


def test_process_stop_reports_provider_warnings(tmp_path):
    class Policy:
        PROCESS_TARGET = "workload"

        async def process_status(self):
            return {"running": True}

        async def process_stop(self):
            return {"warnings": ["Memory release is unconfirmed."]}

        async def process_stream_guard(self):
            return False

    async def run():
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies={"work": Policy()})
        )
        result = await control.stop("workload")
        assert result["warnings"] == ["workload: Memory release is unconfirmed."]
        assert "Memory release is unconfirmed." in commands.process_result(result)

    asyncio.run(run())


def test_failed_stop_preserves_attempted_intent_and_releases_unattempted(tmp_path):
    class Policy:
        def __init__(self, target, requires=(), fail=False):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires
            self.fail = fail
            self.running = True

        async def process_status(self):
            return {"running": self.running}

        async def process_stop(self):
            events.append(self.PROCESS_TARGET)
            if self.fail:
                raise TimeoutError("no response")
            self.running = False

        async def process_start(self):
            events.append(f"start {self.PROCESS_TARGET}")
            self.running = True

        async def process_stream_guard(self):
            return False

    async def run():
        root = Policy("root")
        middle = Policy("middle", ("root",), fail=True)
        leaf = Policy("leaf", ("middle",))
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={"root": root, "middle": middle, "leaf": leaf},
            )
        )
        with pytest.raises(ProcessError, match="middle") as error:
            await control.stop("root")
        assert "root" in str(error.value)
        assert events == ["leaf", "middle"]
        assert state.stopped == {"leaf", "middle"}
        assert state.restore["root"] == ["middle", "leaf"]
        assert root.running and middle.running and not leaf.running
        loaded = ProcessState(state.path)
        assert loaded.stopped == state.stopped
        assert loaded.restore == state.restore
        assert await control.start("root") == {
            "started": "root",
            "restored": ["middle", "leaf"],
        }
        assert events[-3:] == ["start root", "start middle", "start leaf"]
        assert not ProcessState(state.path).stopped

    events = []
    asyncio.run(run())


def test_failed_stop_does_not_clear_preexisting_unattempted_intent(tmp_path):
    class Policy:
        PROCESS_TARGET = "root"

        async def process_status(self):
            return {"running": True}

        async def process_stop(self):
            raise AssertionError("root should not be stopped")

        async def process_stream_guard(self):
            return False

    class Dependent(Policy):
        PROCESS_TARGET = "dependent"
        PROCESS_REQUIRES = ("root",)

        async def process_stop(self):
            raise RuntimeError("failed")

    async def run():
        state = ProcessState(tmp_path / "state.json")
        state.stopped.add("root")
        state.save()
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={"root": Policy(), "dependent": Dependent()},
            )
        )
        with pytest.raises(ProcessError, match="dependent"):
            await control.stop("root")
        assert state.stopped == {"root", "dependent"}
        assert ProcessState(state.path).stopped == state.stopped

    asyncio.run(run())


def test_cancelled_stop_releases_only_unattempted_intent(tmp_path):
    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires

        async def process_status(self):
            return {"running": True}

        async def process_stop(self):
            entered.set()
            await asyncio.Event().wait()

        async def process_stream_guard(self):
            return False

    async def run():
        nonlocal entered
        entered = asyncio.Event()
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={
                    "root": Policy("root"),
                    "dependent": Policy("dependent", ("root",)),
                },
            )
        )
        task = asyncio.create_task(control.stop("root"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.stopped == {"dependent"}
        persisted = ProcessState(state.path)
        assert persisted.stopped == state.stopped
        assert persisted.restore == {"root": ["dependent"]}

    entered = None
    asyncio.run(run())


def test_process_start_checks_transitive_intent_even_when_dependency_is_running(
    tmp_path,
):
    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires

        async def process_status(self):
            return {"running": True}

        async def process_start(self):
            events.append(self.PROCESS_TARGET)

    async def run():
        policies = {
            "root": Policy("root"),
            "middle": Policy("middle", ("root",)),
            "leaf": Policy("leaf", ("middle",)),
        }
        state = ProcessState(tmp_path / "state.json")
        state.stopped.add("root")
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies=policies)
        )
        with pytest.raises(ProcessError, match="Start root"):
            await control.start("leaf")
        assert not events
        assert state.stopped == {"root"}

    events = []
    asyncio.run(run())


def test_dependent_restore_respects_other_intentionally_stopped_dependencies(tmp_path):
    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires

        async def process_status(self):
            return {"running": True}

        async def process_start(self):
            events.append(self.PROCESS_TARGET)

    async def run():
        policies = {
            "root": Policy("root"),
            "other": Policy("other"),
            "child": Policy("child", ("root", "other")),
        }
        state = ProcessState(tmp_path / "state.json")
        state.stopped.update(("root", "other", "child"))
        state.restore["root"] = ["child"]
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies=policies)
        )
        with pytest.raises(ProcessError, match="Start other"):
            await control.start("root")
        assert events == ["root"]
        assert state.stopped == {"other", "child"}
        assert ProcessState(state.path).restore == {"root": ["child"]}
        await control.start("other")
        result = await control.start("root")
        assert result["restored"] == ["child"]
        assert events == ["root", "other", "root", "child"]
        assert not ProcessState(state.path).stopped

    events = []
    asyncio.run(run())


def test_started_hook_runs_only_after_intent_is_persisted(tmp_path, monkeypatch):
    class Policy:
        PROCESS_TARGET = "work"

        async def process_start(self):
            events.append("start")

        async def process_started(self):
            assert ProcessState(state.path).stopped == set()
            events.append("committed")

    async def run():
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies={"work": Policy()})
        )
        original_save = state.save
        monkeypatch.setattr(state, "save", MockSave())
        with pytest.raises(OSError, match="disk unavailable"):
            await control.start("work")
        assert state.stopped == {"work"}
        assert events == ["start"]
        monkeypatch.setattr(state, "save", original_save)
        await control.start("work")
        assert events == ["start", "start", "committed"]

    class MockSave:
        def __call__(self):
            raise OSError("disk unavailable")

    state = ProcessState(tmp_path / "state.json")
    state.stopped.add("work")
    state.save()
    events = []
    asyncio.run(run())


def test_failed_started_hook_preserves_dependent_for_retry(tmp_path):
    class Policy:
        def __init__(self, target, requires=()):
            self.PROCESS_TARGET = target
            self.PROCESS_REQUIRES = requires

        async def process_status(self):
            return {"running": True}

        async def process_start(self):
            events.append(f"start {self.PROCESS_TARGET}")

        async def process_started(self):
            if self.PROCESS_TARGET == "child" and fail[0]:
                raise RuntimeError("notification failed")

    async def run():
        state = ProcessState(tmp_path / "state.json")
        state.stopped.update(("root", "child"))
        state.restore["root"] = ["child"]
        state.save()
        control = ProcessControl(
            SimpleNamespace(
                process_state=state,
                manager_policies={
                    "root": Policy("root"),
                    "child": Policy("child", ("root",)),
                },
            )
        )
        with pytest.raises(RuntimeError, match="notification failed"):
            await control.start("root")
        assert ProcessState(state.path).stopped == {"child"}
        fail[0] = False
        assert (await control.start("root"))["restored"] == ["child"]
        assert not ProcessState(state.path).stopped

    fail = [True]
    events = []
    asyncio.run(run())


def test_inactive_target_can_opt_into_stop_confirmation(tmp_path):
    class Policy:
        PROCESS_TARGET = "work"
        PROCESS_STOP_IF_INACTIVE = True

        async def process_status(self):
            return {"running": False}

        async def process_stream_guard(self):
            return False

        async def process_can_stop(self):
            events.append("check")

        async def process_stop(self):
            events.append("stop")

    async def run():
        state = ProcessState(tmp_path / "state.json")
        control = ProcessControl(
            SimpleNamespace(process_state=state, manager_policies={"work": Policy()})
        )
        await control.stop("work")
        assert events == ["check", "stop"]
        assert ProcessState(state.path).stopped == {"work"}

    events = []
    asyncio.run(run())
