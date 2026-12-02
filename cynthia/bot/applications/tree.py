"""Discover, load, and reload Discord application command modules."""

import importlib
import logging
import sys
from pathlib import Path

import discord.app_commands

from cynthia.utils.ipc import IPCError
from cynthia.utils.onmessage import OnMessage

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


class TreeLoadError(Exception):
    """Raised when an application command tree cannot be loaded."""

    def __init__(self, message):
        """Initialize the loading error with a diagnostic message."""
        super().__init__(message)


class CommandTree(discord.app_commands.CommandTree):
    """Discord command tree that loads commands from application modules."""

    def __init__(self, client):
        """Initialize the tree for the bot client."""
        self.client = client
        super().__init__(client)
        self._plugin_registrations = {}

    def _registries(self):
        registries = [OnMessage.action_handlers]
        notices = getattr(self.client, "daemon_notice_handlers", None)
        if notices is not None:
            registries.append(notices)
        return registries

    def _snapshot_registries(self):
        return [(registry, dict(registry)) for registry in self._registries()]

    @staticmethod
    def _registration_changes(snapshots):
        changes = []
        missing = object()
        for registry, before in snapshots:
            for key in before.keys() | registry.keys():
                old = before.get(key, missing)
                new = registry.get(key, missing)
                if old is not new:
                    changes.append((registry, key, old, new, missing))
        return changes

    @staticmethod
    def _rollback_registrations(changes):
        for registry, key, old, new, missing in reversed(changes):
            if registry.get(key, missing) is not new:
                continue
            if old is missing:
                registry.pop(key, None)
            else:
                registry[key] = old

    def remove_plugin(self, name):
        """Remove a disabled plugin's commands and tracked registry changes."""
        for module, changes in reversed(
            list(self._plugin_registrations.pop(name, {}).items())
        ):
            for command in self.__module_commands.pop(module, []):
                self.remove_command(command)
            self.__loaded_commands = [
                value
                for value in self.__loaded_commands
                if not value.startswith(f"{module}.")
            ]
            if module in self.__loaded_modules:
                self.__loaded_modules.remove(module)
            if module in self.__modules:
                self.__modules.remove(module)
            self.__plugin_modules.discard(module)
            self._rollback_registrations(changes)

    async def on_error(self, interaction, error):
        """Send a safe interaction error and log unexpected failures."""
        original = getattr(error, "original", error)
        if isinstance(original, IPCError):
            error = discord.app_commands.CheckFailure(str(original))
        # Commands may raise a CheckFailure themselves when a service is missing
        if isinstance(error, discord.app_commands.CommandInvokeError) and isinstance(
            error.original, discord.app_commands.CheckFailure
        ):
            error = error.original
        if isinstance(error, discord.app_commands.CheckFailure):
            message = str(error) or "You do not have permission to use this command."
            message = f"❌ {message}"
        else:
            logger.error("Unhandled command error", exc_info=error)
            message = "❌ Something went wrong running that command."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def load_commands(self):
        """Discover and load command modules, returning count and errors."""
        importlib.invalidate_caches()
        for name in tuple(self._plugin_registrations):
            self.remove_plugin(name)
        self.clear_commands()
        self.__directory = Path(__file__).parent
        self.__modules = [
            module.stem
            for module in Path(__file__).parent.glob("*.py")
            if module.stem not in {"__init__", "tree"}
        ]
        logger.debug(
            f"Loading {len(self.modules)} application modules from {self.application_directory}:"
        )
        errors = list()
        for module in self.modules:
            error = await self._load_module(module)
            if error:
                errors.append(error)
        plugins = getattr(self.client, "plugins", None)
        if plugins is not None:
            for plugin in list(plugins.active.values()):
                if plugin.name not in plugins.active:
                    continue
                previous = set(self.get_commands())
                bookkeeping = (
                    self.__loaded_modules[:],
                    self.__module_commands.copy(),
                    self.__loaded_commands[:],
                )
                snapshots = self._snapshot_registries()
                registrations = {}
                attempted_modules = []
                for module in plugin.applications:
                    module_snapshots = self._snapshot_registries()
                    if module in self.__modules:
                        error = f"Duplicate plugin application module: {module}"
                    else:
                        self.__modules.append(module)
                        self.__plugin_modules.add(module)
                        attempted_modules.append(module)
                        try:
                            error = await self._load_module(module, qualified=True)
                        except Exception:
                            logger.exception(
                                "Could not load plugin application %s.", module
                            )
                            error = (
                                f"Plugin application {module} failed; check the logs."
                            )
                    if error:
                        self._rollback_registrations(
                            self._registration_changes(snapshots)
                        )
                        for attempted in attempted_modules:
                            self.__modules.remove(attempted)
                            self.__plugin_modules.discard(attempted)
                        for command in set(self.get_commands()) - previous:
                            self.remove_command(
                                command.name,
                                type=getattr(
                                    command, "type", discord.AppCommandType.chat_input
                                ),
                            )
                        errors.append(error)
                        plugins.block(
                            plugin.name,
                            "Application exports failed to load; check the logs.",
                        )
                        (
                            self.__loaded_modules,
                            self.__module_commands,
                            self.__loaded_commands,
                        ) = bookkeeping
                        break
                    registrations[module] = self._registration_changes(module_snapshots)
                else:
                    self._plugin_registrations[plugin.name] = registrations
        return len(self.get_commands()), errors

    async def _load_module(self, module, *, qualified=False):
        """Import (or reload) one application module and register its commands."""
        name = module if qualified else f"cynthia.bot.applications.{module}"
        try:
            if name in sys.modules:
                imported = importlib.reload(sys.modules[name])
            else:
                imported = importlib.import_module(name)
            application = imported.__application__
        except Exception as e:
            error = (
                f" ERR.\n\tFailed to load application from module: {module}\n"
                + f"\tError: {e!r}"
            )
            logger.error(f"Failed to load application module `{module}`: {e!r}")
            return error

        commands = []
        if hasattr(application, "apps"):
            _application = application(self.client)
            if hasattr(_application, "__ainit__"):
                await _application.__ainit__()
            application = _application.apps()
        if not hasattr(application, "__iter__"):
            application = [application]
        for command in application:
            if hasattr(command, "apps"):
                _subapplication = command(self.client)
                if hasattr(_subapplication, "__ainit__"):
                    await _subapplication.__ainit__()
                commands.extend(_subapplication.apps())
            else:
                commands.append(command)
        for command in commands:
            self.add_command(command)
            self.__loaded_commands.append(f"{module}.{command.name}")
        self.__module_commands[module] = [command.name for command in commands]
        self.__loaded_modules.append(module)
        logger.debug(f"  `{module}`")
        return None

    async def reload_module(self, module):
        """Reload a single application module without touching the others."""
        if module not in self.modules:
            return [f"Unknown application module: {module}"]
        registrations = next(
            (
                entries
                for entries in self._plugin_registrations.values()
                if module in entries
            ),
            None,
        )
        previous_changes = registrations[module] if registrations is not None else []
        if registrations is not None:
            self._rollback_registrations(previous_changes)
        clean_registries = self._snapshot_registries()
        previous = self.__module_commands.get(module, [])
        old_commands = [self.get_command(name) for name in previous]
        for name in previous:
            self.remove_command(name)
        remaining_commands = set(self.get_commands())
        self.__loaded_commands = [
            c for c in self.__loaded_commands if not c.startswith(f"{module}.")
        ]
        if module in self.__loaded_modules:
            self.__loaded_modules.remove(module)
        logger.debug(f"Reloading application module: `{module}`")
        try:
            error = await self._load_module(
                module, qualified=module in self.__plugin_modules
            )
        except Exception as exc:
            logger.exception("Could not reload application module %s.", module)
            error = f"Could not reload application module {module}: {exc!r}"
        if error:
            self._rollback_registrations(self._registration_changes(clean_registries))
            for registry, key, old, new, missing in previous_changes:
                if registry.get(key, missing) is old:
                    if new is missing:
                        registry.pop(key, None)
                    else:
                        registry[key] = new
            for command in set(self.get_commands()) - remaining_commands:
                self.remove_command(command.name)
            self.__loaded_commands = [
                value
                for value in self.__loaded_commands
                if not value.startswith(f"{module}.")
            ]
            self.__loaded_commands.extend(f"{module}.{name}" for name in previous)
            # Broken new code: keep the previously working commands
            for command in old_commands:
                if command is not None:
                    self.add_command(command)
            self.__module_commands[module] = previous
            self.__loaded_modules.append(module)
        elif registrations is not None:
            registrations[module] = self._registration_changes(clean_registries)
        return [error] if error else []

    def clear_commands(self):
        """Clear loaded-command bookkeeping and registered Discord commands."""
        self.__loaded_modules = []
        self.__plugin_modules = set()
        self.__module_commands = {}
        self.__loaded_commands = []
        super().clear_commands(guild=None)

    @property
    def modules(self):
        """Return discovered application module names."""
        return self.__modules

    @property
    def loaded_modules(self):
        """Return application modules loaded without errors."""
        return self.__loaded_modules

    @property
    def application_directory(self):
        """Return the directory used to discover application modules."""
        return self.__directory

    @property
    def loaded_commands(self):
        """Return qualified names of commands registered in the tree."""
        return self.__loaded_commands
