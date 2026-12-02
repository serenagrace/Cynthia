"""
Config Loader and handler.
"""

import importlib
from copy import deepcopy
from pathlib import Path

import yaml

from cynthia.utils.atomic import atomic_write
from cynthia.utils.config import merge_config, normalize_config, validate_config

from .defaults import Defaults


class ConfigLoader:
    """Load default and file-based bot configuration and save updates."""

    def __init__(self, filename, registry=None):
        """Create a loader for an existing configuration file."""
        if not Path(filename).exists():
            raise FileNotFoundError("Specified config file does not exist.")
        self.filename = filename
        self.registry = registry or {}

    def _load(self):
        """Merge file settings over defaults and normalize the owner ID."""
        with open(self.filename, "r") as f:
            self._file_config = yaml.safe_load(f)
        overrides = normalize_config(
            {} if self._file_config is None else self._file_config, self.registry
        )
        migrations = self.registry.get("migrations", {})
        if migrations:
            versions = overrides.get("_plugin_config_versions", {})
            if not isinstance(versions, dict):
                raise ValueError("Plugin configuration versions must be a mapping.")
            versions = dict(versions)
            for name, declaration in migrations.items():
                version = versions.get(name, 0)
                target = declaration["version"]
                if type(version) is not int or version < 0 or version > target:
                    raise ValueError(
                        f"Unsupported configuration version for plugin {name}."
                    )
                for entry in declaration["steps"][version:target]:
                    module, symbol = entry.split(":")
                    patch = getattr(importlib.import_module(module), symbol)(
                        deepcopy(
                            {
                                key: overrides.get(key, {})
                                for key in declaration["sections"]
                            }
                        )
                    )
                    if (
                        not isinstance(patch, dict)
                        or set(patch) - set(declaration["sections"])
                        or any(not isinstance(value, dict) for value in patch.values())
                    ):
                        raise ValueError(
                            f"Invalid configuration migration for plugin {name}."
                        )
                    overrides = merge_config(overrides, patch)
                    version += 1
                versions[name] = version
            overrides["_plugin_config_versions"] = versions
        defaults = merge_config(
            Defaults.config.dict(), self.registry.get("defaults", {})
        )
        merged = merge_config(defaults, overrides)
        validate_config(merged, self.registry)
        return merged

    def __call__(self):
        """Return the cached configuration, loading it on first access."""
        if not hasattr(self, "_config"):
            self._config = self._load()
        return self._config

    def save(self, updated_config):
        """Write updated configuration when it differs from the loaded file."""
        updated_config = normalize_config(updated_config, self.registry)
        validate_config(updated_config, self.registry)
        if not hasattr(self, "_file_config"):
            self()
        if self._file_config != updated_config:
            atomic_write(
                self.filename,
                lambda file: yaml.safe_dump(updated_config, file, sort_keys=False),
            )
            self._file_config = updated_config
            self._config = updated_config
