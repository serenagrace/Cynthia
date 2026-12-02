"""
Config Loader and handler.
"""

from pathlib import Path

import yaml

from cynthia.utils.atomic import atomic_write
from cynthia.utils.config import merge_config, normalize_config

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
        defaults = merge_config(
            Defaults.config.dict(), self.registry.get("defaults", {})
        )
        return merge_config(defaults, overrides)

    def __call__(self):
        """Return the cached configuration, loading it on first access."""
        if not hasattr(self, "_config"):
            self._config = self._load()
        return self._config

    def save(self, updated_config):
        """Write updated configuration when it differs from the loaded file."""
        updated_config = normalize_config(updated_config, self.registry)
        if not hasattr(self, "_file_config"):
            self()
        if self._file_config != updated_config:
            atomic_write(
                self.filename,
                lambda file: yaml.safe_dump(updated_config, file, sort_keys=False),
            )
            self._file_config = updated_config
            self._config = updated_config
