"""Load and expose the bot's runtime configuration and metadata."""

import threading

from cynthia.utils import Namespace
from cynthia.utils.config import Config
from cynthia.utils.log import register_sensitive_values

from .app_info import get_app_info
from .config import ConfigLoader
from .defaults import Defaults
from .env import EnvLoader
from .perms import PermsLoader


class Context:
    """Collect configuration, permissions, environment, and app metadata."""

    def __init__(self, args, plugins=None):
        """Load runtime state using paths and options from parsed arguments."""
        self._save_lock = threading.Lock()
        self.plugins = plugins
        registry = plugins.settings_registry() if plugins is not None else {}
        self.configloader = ConfigLoader(args.config, registry)
        self.permsloader = PermsLoader(args.perms, registry.get("permissions", ()))
        env_defaults = {
            **Defaults.env,
            **{name: None for name in registry.get("environment", ())},
        }
        self.env = Namespace(EnvLoader(".env", env_defaults)())
        register_sensitive_values(
            self.env.get(name)
            for name in (
                "DISCORD_BOT_TOKEN",
                "OTP_SECRET",
                *registry.get("sensitive_environment", ()),
            )
        )
        self.config = Config(self.configloader(), registry=registry)
        # DRIVE_PATH from the environment wins over `drive_path` in config.yaml
        self.drive_path = self.env.get("DRIVE_PATH", None) or self.config.get(
            "drive_path", None
        )
        self.perms = Namespace(PermsLoader.default(registry.get("permissions", ())))
        self.app_meta = Namespace(get_app_info())
        self.args = Namespace(vars(args))
        self.vars = Namespace({"status": Namespace({"start": None, "text": None})})

    def update_config(self, updated_config, updated_perms):
        """Persist the bot's updated configuration and permissions."""
        with self._save_lock:
            self.configloader.save(updated_config)
            self.permsloader.save(updated_perms)
