import asyncio
import multiprocessing
import time

import pytest

from cynthia.utils.ipc import (
    Client,
    DaemonIncompatible,
    DaemonOperationError,
    DaemonTimeout,
    DaemonUnavailable,
    Server,
)


def test_versioned_operation_rejects_mismatch_before_execution(tmp_path):
    async def run():
        calls = []

        async def change():
            calls.append(True)
            return "done"

        server = Server(
            str(tmp_path / "versioned.sock"),
            {"change": change},
            operation_versions={"change": 2},
        )
        await server.start()
        client = Client({"peer": server.path})
        try:
            with pytest.raises(DaemonIncompatible):
                await client.request_versioned("peer", "change", 1)
            assert calls == []
            assert await client.request_versioned("peer", "change", 2) == "done"
            assert await client.request("peer", "change") == "done"
            assert len(calls) == 2
        finally:
            await server.close()

    asyncio.run(run())


def test_versioned_request_cannot_execute_on_a_legacy_server(tmp_path):
    async def run():
        calls = []

        async def change():
            calls.append(True)

        server = Server(str(tmp_path / "legacy.sock"), {"change": change})
        await server.start()
        client = Client({"peer": server.path})
        try:
            with pytest.raises(DaemonIncompatible):
                await client.request_versioned("peer", "change", 1)
            assert calls == []
        finally:
            await server.close()

    asyncio.run(run())


def test_remote_unavailable_preserves_operation_error_compatibility(tmp_path):
    async def run():
        async def unavailable():
            raise DaemonUnavailable("temporarily unavailable")

        server = Server(str(tmp_path / "peer.sock"), {"unavailable": unavailable})
        await server.start()
        try:
            with pytest.raises(
                DaemonOperationError, match="temporarily unavailable"
            ) as error:
                await Client({"peer": server.path}).request("peer", "unavailable")
            assert error.value.code == "unavailable"
        finally:
            await server.close()

    asyncio.run(run())


def test_requests_bytes_and_operation_whitelist(tmp_path):
    async def run():
        async def echo(value):
            return value

        path = str(tmp_path / "peer.sock")
        server = Server(path, {"echo": echo})
        await server.start()
        client = Client({"peer": path})
        try:
            assert (
                await client.request("peer", "echo", value=b"\x00\xff") == b"\x00\xff"
            )
            with pytest.raises(DaemonOperationError, match="Unsupported"):
                await client.request("peer", "__dict__")
        finally:
            await server.close()

    asyncio.run(run())


def test_hung_peer_times_out_then_fails_fast_and_recovers(tmp_path):
    async def run():
        hanging = True

        async def operation():
            if hanging:
                await asyncio.sleep(10)
            return "recovered"

        path = str(tmp_path / "peer.sock")
        server = Server(path, {"operation": operation})
        await server.start()
        client = Client({"peer": path}, backoff=0.05)
        try:
            with pytest.raises(DaemonTimeout, match="uncertain"):
                await client.request("peer", "operation", timeout=0.02)
            started = time.monotonic()
            with pytest.raises(DaemonUnavailable):
                await client.request("peer", "operation", timeout=1)
            assert time.monotonic() - started < 0.2
            hanging = False
            await asyncio.sleep(0.06)
            assert await client.request("peer", "operation") == "recovered"
        finally:
            await server.close()

    asyncio.run(run())


def test_peer_restart_reuses_endpoint_without_replaying_operation(tmp_path):
    async def run():
        path = str(tmp_path / "peer.sock")

        async def status():
            return {"instance": "first"}

        server = Server(path, {"status": status})
        await server.start()
        client = Client({"peer": path}, backoff=0)
        assert await client.request("peer", "status") == {"instance": "first"}
        await server.close()
        (tmp_path / "peer.sock").unlink(missing_ok=True)

        async def replacement_status():
            return {"instance": "replacement"}

        server = Server(path, {"status": replacement_status})
        await server.start()
        try:
            assert await client.request("peer", "status") == {"instance": "replacement"}
        finally:
            await server.close()

    asyncio.run(run())


def test_request_capacity_and_cancellation(tmp_path):
    async def run():
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def hang():
            entered.set()
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.set()

        path = str(tmp_path / "peer.sock")
        server = Server(path, {"hang": hang})
        await server.start()
        client = Client({"peer": path}, max_requests=1)
        task = asyncio.create_task(client.request("peer", "hang"))
        await entered.wait()
        try:
            with pytest.raises(DaemonUnavailable, match="capacity"):
                await client.request("peer", "hang")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert client._active["peer"] == 0
            await asyncio.wait_for(cancelled.wait(), 0.5)
        finally:
            await server.close()

    asyncio.run(run())


def _blocked_child(path, lock, started):
    async def run():
        async def blocked():
            await asyncio.to_thread(lock.acquire)

        server = Server(path, {"blocked": blocked})
        await server.start()
        started.set()
        await asyncio.Event().wait()

    asyncio.run(run())


def test_child_lock_hang_does_not_strand_parent_runner(tmp_path):
    lock = multiprocessing.Lock()
    lock.acquire()
    started = multiprocessing.Event()
    path = str(tmp_path / "child.sock")
    child = multiprocessing.Process(target=_blocked_child, args=(path, lock, started))
    child.start()
    try:
        assert started.wait(5)

        async def run():
            client = Client({"child": path})
            with pytest.raises(DaemonTimeout):
                await client.request("child", "blocked", timeout=0.05)
            # This task still runs, and asyncio.run can close its executor.
            await asyncio.sleep(0)

        before = time.monotonic()
        asyncio.run(run())
        assert time.monotonic() - before < 2
    finally:
        child.terminate()
        child.join(2)
        if child.is_alive():
            child.kill()
            child.join(2)
        lock.release()
        assert not child.is_alive()


def test_dead_peer_does_not_delay_other_peer(tmp_path):
    async def run():
        async def status():
            return True

        path = str(tmp_path / "healthy.sock")
        server = Server(path, {"status": status})
        await server.start()
        client = Client({"dead": str(tmp_path / "missing.sock"), "healthy": path})
        try:
            with pytest.raises(DaemonUnavailable):
                await client.request("dead", "status")
            assert await client.request("healthy", "status") is True
        finally:
            await server.close()

    asyncio.run(run())


def test_timed_out_action_is_not_automatically_replayed(tmp_path):
    async def run():
        executions = 0

        async def change():
            nonlocal executions
            executions += 1
            await asyncio.sleep(10)

        async def status():
            return executions

        path = str(tmp_path / "peer.sock")
        server = Server(path, {"change": change, "status": status})
        await server.start()
        client = Client({"peer": path}, backoff=0)
        try:
            with pytest.raises(DaemonTimeout):
                await client.request("peer", "change", timeout=0.02)
            assert await client.request("peer", "status") == 1
        finally:
            await server.close()

    asyncio.run(run())


def test_recovery_probe_is_not_blocked_by_unrelated_active_request(tmp_path):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def long():
            entered.set()
            await release.wait()
            return True

        async def short():
            await asyncio.sleep(10)

        async def ready():
            return True

        path = str(tmp_path / "peer.sock")
        server = Server(path, {"long": long, "short": short, "ready": ready})
        await server.start()
        client = Client({"peer": path}, backoff=0.02)
        task = asyncio.create_task(client.request("peer", "long"))
        await entered.wait()
        try:
            with pytest.raises(DaemonTimeout):
                await client.request("peer", "short", timeout=0.01)
            await asyncio.sleep(0.03)
            assert await client.request("peer", "ready") is True
            release.set()
            assert await task is True
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await server.close()

    asyncio.run(run())
