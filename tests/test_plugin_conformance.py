import sys
from types import ModuleType

import pytest

from cynthia.plugin_conformance import check_plugin
from cynthia.plugins import PluginError


def test_conformance_checks_installed_exports(tmp_path, monkeypatch):
    source = tmp_path / "pyproject.toml"
    source.write_text(
        '[project]\nname = "sample"\nversion = "1.0"\n'
        'requires-python = ">=3.11,<3.12"\n'
        '[tool.cynthia.plugin]\napi = 1\nname = "sample"\n'
        'applications = ["sample_application"]\ncogs = ["sample_cog"]\n'
    )
    application = ModuleType("sample_application")
    application.__application__ = []
    cog = ModuleType("sample_cog")

    async def setup(bot):
        pass

    cog.setup = setup
    monkeypatch.setitem(sys.modules, application.__name__, application)
    monkeypatch.setitem(sys.modules, cog.__name__, cog)
    monkeypatch.setattr(
        "cynthia.plugin_conformance.importlib.metadata.version", lambda _: "1.0"
    )
    assert check_plugin(tmp_path).name == "sample"
    cog.setup = lambda bot: None
    with pytest.raises(PluginError, match="async setup"):
        check_plugin(tmp_path)
