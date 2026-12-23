"""Coordinate plugin-owned workloads without embedding subsystem policies."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy


class ProcessError(RuntimeError):
    """A workload operation was refused or could not be confirmed."""


class ProcessControl:
    """Serialize workload operations and persist intentional suspension."""

    def __init__(self, manager):
        self.manager = manager
        self.state = manager.process_state
        self.lock = asyncio.Lock()

    def providers(self):
        result = {}
        for policy in self.manager.manager_policies.values():
            target = getattr(policy, "PROCESS_TARGET", None)
            if target:
                if target in result:
                    raise ProcessError(f"Duplicate process target: {target}.")
                result[target] = policy
        return result

    def _provider(self, target):
        provider = self.providers().get(target)
        if provider is None:
            raise ProcessError(f"Process {target} is unavailable.")
        return provider

    async def status(self, target):
        result = await self._provider(target).process_status()
        if not isinstance(result, dict) or type(result.get("running")) is not bool:
            raise ProcessError(f"Process {target} state could not be confirmed.")
        return {**result, "stopped": target in self.state.stopped}

    async def stream_state(self):
        guards = [
            policy
            for policy in self.manager.manager_policies.values()
            if callable(getattr(policy, "process_stream_guard", None))
        ]
        if not guards:
            return None
        values = []
        for guard in guards:
            try:
                value = await guard.process_stream_guard()
            except Exception:
                value = None
            values.append(value if type(value) is bool else None)
        if True in values:
            return True
        return False if all(value is False for value in values) else None

    def _dependents(self, target, providers):
        ordered, visiting = [], set()

        def visit(current):
            if current in visiting:
                raise ProcessError("Process dependency cycle detected.")
            visiting.add(current)
            for name, provider in providers.items():
                stop_dependencies = (
                    *getattr(provider, "PROCESS_REQUIRES", ()),
                    *getattr(provider, "PROCESS_STOP_WITH", ()),
                )
                if current in stop_dependencies:
                    if name not in ordered:
                        visit(name)
                        ordered.append(name)
            visiting.remove(current)

        visit(target)
        return ordered

    def _save(self, change):
        stopped, restore = set(self.state.stopped), deepcopy(self.state.restore)
        change()
        try:
            self.state.save()
        except Exception:
            self.state.stopped, self.state.restore = stopped, restore
            raise

    async def _start_provider(self, name, provider):
        """Notify the policy only after the cleared intent is persisted."""
        was_stopped = name in self.state.stopped
        await provider.process_start()
        self._save(lambda: self.state.stopped.discard(name))
        try:
            started = getattr(provider, "process_started", None)
            if started is not None:
                await started()
        except BaseException:
            if was_stopped:
                self._save(lambda: self.state.stopped.add(name))
            raise

    async def _check_running(self, targets, providers):
        checked, visiting = set(), set()

        async def check(target):
            if target in checked:
                return
            if target in visiting:
                raise ProcessError("Process dependency cycle detected.")
            provider = providers.get(target)
            if provider is None:
                raise ProcessError(f"Process {target} is unavailable.")
            visiting.add(target)
            for dependency in getattr(provider, "PROCESS_REQUIRES", ()):
                await check(dependency)
            visiting.remove(target)
            if target in self.state.stopped:
                raise ProcessError(f"Start {target} before starting this operation.")
            if not (await self.status(target))["running"]:
                raise ProcessError(f"Process {target} is not running.")
            checked.add(target)

        for target in targets:
            await check(target)

    @asynccontextmanager
    async def guarded_start(self, targets):
        """Hold process changes while a plugin starts dependent external work."""
        async with self.lock:
            await self._check_running(targets, self.providers())
            yield

    @asynccontextmanager
    async def _hold_output_starts(self):
        async with AsyncExitStack() as stack:
            held = True
            for policy in self.manager.manager_policies.values():
                hold = getattr(policy, "process_output_hold", None)
                if callable(hold):
                    try:
                        await stack.enter_async_context(hold())
                    except Exception:
                        held = False
            yield held

    async def stop(self, target, *, confirm_unknown=False):
        async with self.lock, self._hold_output_starts() as held:
            providers = self.providers()
            if target not in providers:
                raise ProcessError(f"Process {target} is unavailable.")
            if not held and not confirm_unknown:
                return {"confirmation_required": True}
            stream = await self.stream_state()
            if stream is True:
                raise ProcessError(
                    "Stop the active stream or recording before stopping processes."
                )
            if stream is None and not confirm_unknown:
                return {"confirmation_required": True}

            dependents = self._dependents(target, providers)
            active = []
            for name in [*dependents, target]:
                result = await self.status(name)
                if result["running"] or (
                    name == target
                    and getattr(providers[name], "PROCESS_STOP_IF_INACTIVE", False)
                ):
                    active.append(name)
            for name in active:
                check = getattr(providers[name], "process_can_stop", None)
                if check is not None:
                    await check()

            stream = await self.stream_state()
            if stream is True:
                raise ProcessError(
                    "Stop the active stream or recording before stopping processes."
                )
            if stream is None and not confirm_unknown:
                return {"confirmation_required": True}

            previously_stopped = set(self.state.stopped)

            def record():
                inherited = []
                for root, values in self.state.restore.items():
                    if target in values:
                        if root != target:
                            inherited.extend(
                                name for name in values if name in dependents
                            )
                            values[:] = [
                                name
                                for name in values
                                if name != target and name not in dependents
                            ]
                        else:
                            values.remove(target)
                self.state.stopped.add(target)
                self.state.stopped.update(active)
                if dependents:
                    previous = self.state.restore.get(target, [])
                    additional = [
                        name
                        for name in reversed(dependents)
                        if name in active and name not in previously_stopped
                    ]
                    self.state.restore[target] = list(
                        dict.fromkeys(previous + inherited + additional)
                    )

            self._save(record)
            warnings = []

            def release_unattempted(names):
                release = set(names) - previously_stopped

                def change():
                    self.state.stopped.difference_update(release)
                    for values in self.state.restore.values():
                        values[:] = [value for value in values if value not in release]

                self._save(change)

            for index, name in enumerate(active):
                try:
                    stream = await self.stream_state()
                except asyncio.CancelledError:
                    release_unattempted(active[index:])
                    raise
                if stream is True or (stream is None and not confirm_unknown):
                    release_unattempted(active[index:])
                    reason = (
                        "An active stream or recording was detected"
                        if stream is True
                        else "Stream state could not be confirmed"
                    )
                    raise ProcessError(
                        f"{reason}; remaining processes were not stopped."
                    )
                try:
                    outcome = await providers[name].process_stop()
                except (Exception, asyncio.CancelledError) as error:
                    unattempted = active[index + 1 :]
                    release_unattempted(unattempted)
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    detail = str(error) or type(error).__name__
                    pending = (
                        f" Not attempted: {', '.join(unattempted)}."
                        if unattempted
                        else ""
                    )
                    raise ProcessError(
                        f"Stopping {name} failed: {detail}.{pending} "
                        "The failed process state is uncertain."
                    ) from error
                if isinstance(outcome, dict) and isinstance(
                    outcome.get("warnings"), list
                ):
                    warnings.extend(
                        f"{name}: {warning}"
                        for warning in outcome["warnings"]
                        if isinstance(warning, str) and warning
                    )
            result = {
                "stopped": target,
                "dependents": [n for n in active if n != target],
            }
            if warnings:
                result["warnings"] = warnings
            return result

    async def start(self, target):
        async with self.lock:
            providers = self.providers()
            provider = providers.get(target)
            if provider is None:
                raise ProcessError(f"Process {target} is unavailable.")
            await self._check_running(
                getattr(provider, "PROCESS_REQUIRES", ()), providers
            )
            await self._start_provider(target, provider)
            restored = []
            for name in list(self.state.restore.get(target, ())):
                if name not in self.state.stopped:
                    continue
                dependency = providers.get(name)
                if dependency is None:
                    raise ProcessError(f"Process {name} is unavailable.")
                await self._check_running(
                    getattr(dependency, "PROCESS_REQUIRES", ()), providers
                )
                await self._start_provider(name, dependency)
                restored.append(name)
            self._save(lambda: self.state.restore.pop(target, None))
            return {"started": target, "restored": restored}


class WorkerProcessPolicy:
    """Control an IPC worker while its daemon remains available."""

    def __init__(self, manager, name):
        self.manager = manager
        self.name = name

    async def process_status(self):
        result = await self.manager.request(self.name, "workload_status", timeout=5)
        return {"running": result["running"]}

    async def process_stop(self):
        return await self.manager.request(self.name, "suspend_workload", timeout=15)

    async def process_start(self):
        return await self.manager.request(self.name, "resume_workload", timeout=15)
