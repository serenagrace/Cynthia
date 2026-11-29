import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cynthia.utils.preview import PNG_SIGNATURE, preview_file


def fixture_preview(tmp_path):
    token = "a" * 32
    folder = tmp_path / "cv-previews"
    folder.mkdir()
    path = folder / f"{token}.png"
    path.write_bytes(PNG_SIGNATURE + b"test")
    dman = SimpleNamespace(
        endpoints={"CVDaemon": str(tmp_path / "cv.sock")}, request=AsyncMock()
    )
    return dman, {"artifact": {"id": token, "path": str(path)}}, path


def test_cv_service_rejects_empty_preview():
    import threading

    from cynthia.daemons.cv import CVDaemon
    from cynthia.utils.ipc import DaemonUnavailable

    daemon = CVDaemon.__new__(CVDaemon)
    daemon._cv_lock = threading.Lock()
    daemon._cv_state = {"preview": {"png": b""}}
    with pytest.raises(DaemonUnavailable, match="No CV preview"):
        asyncio.run(daemon.preview())


def test_preview_inline_and_artifact_release_after_send_failure(tmp_path):
    dman, preview, _ = fixture_preview(tmp_path)

    async def run():
        async with preview_file(dman, {"png": PNG_SIGNATURE + b"inline"}) as stream:
            assert stream.read() == PNG_SIGNATURE + b"inline"
        dman.request.assert_not_awaited()
        with pytest.raises(RuntimeError, match="send failed"):
            async with preview_file(dman, preview) as stream:
                assert stream.read() == PNG_SIGNATURE + b"test"
                raise RuntimeError("send failed")
        dman.request.assert_awaited_once_with(
            "CVDaemon", "release_preview", artifact_id="a" * 32, timeout=2
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid", ["outside", "symlink", "directory_symlink", "not_png"]
)
def test_preview_rejects_invalid_files_and_still_releases(tmp_path, invalid):
    dman, preview, path = fixture_preview(tmp_path)
    if invalid == "outside":
        preview["artifact"]["path"] = str(tmp_path / "outside.png")
    elif invalid == "symlink":
        path.unlink()
        outside = tmp_path / "outside.png"
        outside.write_bytes(PNG_SIGNATURE)
        path.symlink_to(outside)
    elif invalid == "directory_symlink":
        path.parent.rename(tmp_path / "elsewhere")
        path.parent.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    else:
        path.write_bytes(b"not a PNG")

    async def run():
        with pytest.raises((ValueError, OSError)):
            async with preview_file(dman, preview):
                raise AssertionError("Invalid preview must not be opened.")
        dman.request.assert_awaited_once()

    asyncio.run(run())


def test_preview_releases_artifact_on_cancelled_send(tmp_path):
    dman, preview, _ = fixture_preview(tmp_path)

    async def run():
        with pytest.raises(asyncio.CancelledError):
            async with preview_file(dman, preview):
                raise asyncio.CancelledError()
        dman.request.assert_awaited_once()

    asyncio.run(run())


def test_show_releases_artifact_when_discord_send_fails(tmp_path):
    from cynthia.bot.applications.nxbt import show

    dman, preview, _ = fixture_preview(tmp_path)
    preview["embed"] = {"title": "UVC Data:"}
    dman.request.return_value = preview
    interaction = SimpleNamespace(
        client=SimpleNamespace(dman=dman),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(
            send=AsyncMock(side_effect=RuntimeError("send failed"))
        ),
    )
    with pytest.raises(RuntimeError, match="send failed"):
        asyncio.run(show.callback(interaction))
    assert dman.request.await_args_list[0].args == ("CVDaemon", "preview")
    assert dman.request.await_args_list[-1].args == ("CVDaemon", "release_preview")


@pytest.mark.parametrize("failure", ["unavailable", "invalid_artifact", "empty"])
def test_show_reports_unavailable_preview(tmp_path, failure):
    from cynthia.bot.applications.nxbt import show
    from cynthia.utils.ipc import DaemonUnavailable

    dman, preview, path = fixture_preview(tmp_path)
    if failure == "unavailable":
        dman.request.side_effect = DaemonUnavailable(
            "No CV preview frame is available yet."
        )
    elif failure == "invalid_artifact":
        path.write_bytes(b"invalid")
        dman.request.return_value = preview
    else:
        dman.request.return_value = {"png": b"", "embed": {"title": "UVC Data:"}}
    interaction = SimpleNamespace(
        client=SimpleNamespace(dman=dman),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    asyncio.run(show.callback(interaction))

    interaction.response.defer.assert_awaited_once()
    message = interaction.followup.send.await_args.kwargs
    assert message["ephemeral"] is True
    assert "file" not in message
    assert "preview is unavailable" in message["embed"].description
    if failure == "invalid_artifact":
        assert dman.request.await_args_list[-1].args == (
            "CVDaemon",
            "release_preview",
        )
