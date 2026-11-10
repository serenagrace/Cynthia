import os
from types import SimpleNamespace

import pytest
import yaml

from cynthia.context.config import ConfigLoader
from cynthia.context.perms import PermsLoader


def test_config_save_preserves_symlink_and_permissions(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("main: {debug: false}\n")
    target.chmod(0o600)
    link = tmp_path / "current.yaml"
    link.symlink_to(target.name)
    loader = ConfigLoader(link)
    loader()
    loader.save({"main": {"debug": True}})
    assert link.is_symlink()
    assert yaml.safe_load(target.read_text()) == {"main": {"debug": True}}
    assert target.stat().st_mode & 0o777 == 0o600


def test_failed_config_write_leaves_previous_file_intact(tmp_path, monkeypatch):
    target = tmp_path / "config.yaml"
    original = "main: {debug: false}\n"
    target.write_text(original)
    loader = ConfigLoader(target)
    loader()

    def fail(value, file, **kwargs):
        file.write("partial")
        raise OSError("disk failure")

    monkeypatch.setattr("cynthia.context.config.yaml.safe_dump", fail)
    with pytest.raises(OSError):
        loader.save({"main": {"debug": True}})
    assert target.read_text() == original
    assert list(tmp_path.iterdir()) == [target]


def test_permissions_save_is_atomic_and_preserves_mode(tmp_path):
    target = tmp_path / "perms.yaml"
    target.write_text("{}\n")
    target.chmod(0o640)
    loader = PermsLoader(target)
    loader(SimpleNamespace(owner="1", guilds=[]))
    loader.save({"global": {"privileged": ["+u:1"]}})
    assert yaml.safe_load(target.read_text()) == {"global": {"privileged": ["+u:1"]}}
    assert os.stat(target).st_mode & 0o777 == 0o640
