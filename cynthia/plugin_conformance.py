"""Reusable checks for a trusted plugin installed in the current environment."""

import argparse
import importlib
import importlib.metadata
import inspect
import tomllib
from pathlib import Path

from cynthia.daemons.daemon import Daemon
from cynthia.plugins import Plugin, PluginError, PluginManager, read_manifest
from cynthia.utils.config import Config


def check_plugin(source):
    """Validate metadata and installed exports without starting plugin services."""
    source = Path(source)
    with (source / "pyproject.toml").open("rb") as file:
        name = tomllib.load(file)["tool"]["cynthia"]["plugin"]["name"]
    plugin = read_manifest(source, Plugin(name, ""))
    if importlib.metadata.version(plugin.project) != plugin.version:
        raise PluginError("Installed plugin version does not match the manifest.")
    manager = PluginManager()
    manager.active[name] = plugin
    registry = manager.settings_registry()
    Config(registry["defaults"], registry=registry)
    for module_name in plugin.applications:
        module = importlib.import_module(module_name)
        if not hasattr(module, "__application__"):
            raise PluginError(f"Application module {module_name} has no export.")
    for module_name in plugin.cogs:
        module = importlib.import_module(module_name)
        if not inspect.iscoroutinefunction(getattr(module, "setup", None)):
            raise PluginError(f"Cog {module_name} must export async setup.")
    for entry in plugin.daemons:
        module, symbol = entry.split(":")
        daemon = getattr(importlib.import_module(module), symbol)
        if not inspect.isclass(daemon) or not issubclass(daemon, Daemon):
            raise PluginError(f"Daemon {entry} must derive from Daemon.")
    for entry in (
        *plugin.web,
        *plugin.cli,
        *plugin.state,
        *plugin.on_ready,
        *plugin.on_restart,
        *plugin.on_shutdown,
        *plugin.config_migrations,
        *((plugin.resource_provider,) if plugin.resource_provider else ()),
    ):
        module, symbol = entry.split(":")
        if not callable(getattr(importlib.import_module(module), symbol)):
            raise PluginError(f"Export {entry} must be callable.")
    for entry in (*plugin.on_ready, *plugin.on_restart, *plugin.on_shutdown):
        module, symbol = entry.split(":")
        if not inspect.iscoroutinefunction(
            getattr(importlib.import_module(module), symbol)
        ):
            raise PluginError(f"Lifecycle export {entry} must be async.")
    return plugin


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Plugin checkout containing pyproject.toml")
    args = parser.parse_args()
    plugin = check_plugin(args.source)
    print(f"{plugin.name} {plugin.version}: conformance checks passed")


if __name__ == "__main__":
    main()
