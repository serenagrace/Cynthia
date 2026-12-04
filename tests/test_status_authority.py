import asyncio
import logging
from types import SimpleNamespace

import pytest

from cynthia.utils.drive import Drive
from cynthia.utils.status import StatusAuthority, map_status_fields


def test_status_snapshot_resolves_callbacks_and_is_isolated():
    async def current():
        return {"count": 0}

    status = StatusAuthority()
    status.update(
        "example",
        {"game": lambda: "Game", "hunt": current, "empty": None, "enabled": False},
    )
    snapshot = asyncio.run(status.snapshot())
    assert snapshot == {"game": "Game", "hunt": {"count": 0}, "enabled": False}
    snapshot["hunt"]["count"] = 4
    assert asyncio.run(status.snapshot())["hunt"]["count"] == 0


def test_status_callback_failure_does_not_hide_other_fields():
    def broken():
        raise RuntimeError("unavailable")

    status = StatusAuthority()
    status.update("one", {"bad": broken, "count": 0})
    assert asyncio.run(status.snapshot()) == {"count": 0}


def test_status_declarations_and_source_removal():
    status = StatusAuthority()
    status.declare("one", {"game": {"type": "string"}})
    with pytest.raises(ValueError, match="JSON-compatible"):
        status.declare("bad", {"bad": {"description": object()}})
    status.declare("two", {"game": {"type": "number"}})
    fields = status.fields()
    fields["game"]["type"] = "changed"
    assert status.fields()["game"]["type"] == "string"
    status.update("one", {"game": "Game"})
    status.set_activities("one", ["Game", lambda: "Hunting"])
    assert asyncio.run(status.activities()) == ["Game", "Hunting"]
    status.remove("one")
    assert asyncio.run(status.snapshot()) == {}
    assert asyncio.run(status.activities()) == []
    assert status.fields() == {"game": {"type": "number"}}


def test_same_field_is_last_writer_wins_and_warns_within_window(monkeypatch, caplog):
    clock = [100.0]
    monkeypatch.setattr(
        "cynthia.utils.status.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    status = StatusAuthority()
    status.update("one", {"game": "first", "count": 1})
    clock[0] = 129.0
    with caplog.at_level(logging.WARNING):
        status.update("two", {"game": "second", "count": 2})
    assert asyncio.run(status.snapshot()) == {"game": "second", "count": 2}
    assert "game" in caplog.text and "count" in caplog.text
    assert "one" in caplog.text and "two" in caplog.text
    caplog.clear()
    clock[0] = 160.0
    status.update("one", {"game": "third"})
    assert asyncio.run(status.snapshot()) == {"game": "third", "count": 2}
    assert not caplog.records
    status.remove("one")
    assert asyncio.run(status.snapshot()) == {"count": 2}


def test_collision_warning_reports_all_recent_other_sources(monkeypatch, caplog):
    clock = [0.0]
    monkeypatch.setattr(
        "cynthia.utils.status.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    status = StatusAuthority()
    status.update("one", {"game": "first"})
    clock[0] = 15
    status.update("two", {"game": "second"})
    caplog.clear()
    clock[0] = 30
    status.update("three", {"game": "third"})
    assert "one and three" in caplog.text
    assert "two and three" in caplog.text
    assert asyncio.run(status.snapshot()) == {"game": "third"}


def test_updates_preserve_other_fields_and_clearing_does_not_restore_old_value():
    status = StatusAuthority()
    status.update("one", {"game": "first", "count": 1})
    status.update("one", {"count": 2})
    assert asyncio.run(status.snapshot()) == {"game": "first", "count": 2}
    status.update("two", {"game": None})
    assert asyncio.run(status.snapshot()) == {"count": 2}
    status.remove("two")
    assert asyncio.run(status.snapshot()) == {"count": 2}


def test_status_persistence_requires_explicit_save_and_restore(tmp_path):
    status = StatusAuthority(Drive(tmp_path))
    status.update("one", {"game": lambda: "Example", "count": 2})
    status.update("two", {"other": "value"})
    assert not list(tmp_path.iterdir())
    asyncio.run(status.persist("one"))
    restored = StatusAuthority(Drive(tmp_path))
    assert asyncio.run(restored.snapshot()) == {}
    assert restored.restore("one")
    assert asyncio.run(restored.snapshot()) == {"game": "Example", "count": 2}
    assert not restored.restore("two")
    with pytest.raises(ValueError):
        restored.restore("../escape")


def test_consumer_fields_map_defaults_and_user_overrides():
    snapshot = {"game": "Example", "custom": {"title": "Hunting"}}
    mapped = map_status_fields(
        snapshot,
        {"name", "details"},
        {"name": "game", "details": "missing"},
        {"details": "custom"},
    )
    assert mapped == {"name": "Example", "details": {"title": "Hunting"}}
    mapped["details"]["title"] = "changed"
    assert snapshot["custom"]["title"] == "Hunting"
    assert map_status_fields(snapshot, {"name"}, {"name": "game"}, {"name": None}) == {}
    with pytest.raises(ValueError, match="Unsupported"):
        map_status_fields(snapshot, {"name"}, overrides={"state": "game"})
