"""Discord bot implementation and lifecycle management."""

import asyncio
import copy
import importlib.resources
import logging
import os
import signal
import time
from types import SimpleNamespace

import discord
from discord.ext import commands

from cynthia.daemons import DMan
from cynthia.owner_cli import OwnerServer
from cynthia.plugins import PluginError, collect_plugin_state, run_plugin_hooks
from cynthia.utils import Namespace
from cynthia.utils.about import build_about_embed
from cynthia.utils.db import Database
from cynthia.utils.drive import Drive
from cynthia.utils.logger import Logger
from cynthia.utils.onmessage import OnMessage, load_onmessage, save_onmessage
from cynthia.utils.plugin_events import NoticeHandlers
from cynthia.utils.rowan import Rowan, publish_heartbeats
from cynthia.utils.status import StatusAuthority

from .applications import CommandTree
from .messenger import Messenger

_logger = logging.getLogger(__name__)
_logger.setLevel(logging.DEBUG)

EXIT_CLEANUP_SECONDS = 300
EXIT_TASK_SECONDS = 60
CHECKPOINT_SECONDS = 5


class Bot(commands.Bot):
    """Configure Discord integrations, commands, daemons, and cleanup."""

    def __init__(self, context, *, onexit=None, test_mode=False, test_guild_id=None):
        """Initialize bot services and optionally disable daemons for tests."""
        if test_mode and test_guild_id is None:
            raise ValueError("Test mode requires an explicit test guild ID.")
        self.started_at_ms = int(time.time() * 1000)
        self.test_mode = test_mode
        socket_path = os.environ.get("CYNTHIA_ROWAN_SOCKET")
        self.rowan = Rowan(socket_path) if socket_path and not test_mode else None
        self.rowan_reboot_supervised = False
        self.rowan_checkpoint_allowed = False
        self._context = context
        self.plugins = getattr(context, "plugins", None)
        self._plugins_reported = False
        self._plugin_offers_reported = set()
        self._plugin_poll_task = None
        self._rowan_task = None
        self._rowan_signal_task = None
        self._rowan_signal_previous = None
        self._cleanup_task = None
        self._owner_server = None
        self.command_guild_id = test_guild_id
        self.config = context.config
        self.env = context.env
        self.app_meta = context.app_meta
        self.args = context.args
        self.vars = context.vars
        self.messenger = Messenger(self)
        self.drive = Drive(context.drive_path)
        self.status_authority = StatusAuthority(self.drive)
        self.status_authority.declare(
            "cynthia",
            {
                "bot_started": {"description": "Bot start time in epoch milliseconds."},
                "bot_uptime_ms": {"description": "Elapsed bot uptime in milliseconds."},
                "manual_status": {"description": "Owner-provided manual status."},
            },
        )
        self.status_authority.update(
            "cynthia",
            {
                "bot_started": self.started_at_ms,
                "bot_uptime_ms": lambda: max(
                    0, int(time.time() * 1000) - self.started_at_ms
                ),
            },
        )
        self.sync_guild_id = context.env.get("SYNC_GUILD_ID", None) or None
        hosts = context.env.get("STATUS_HOSTS", None) or ""
        self.status_hosts = [h.strip() for h in hosts.split(",") if h.strip()]
        self.database = Database(self.drive)
        if test_mode:
            self.dman = _DisabledDMan()
        else:
            self.dman = DMan(context)
            self.dman.status_authority = self.status_authority
        self._dman_monitor_task = None
        self._daemon_events_task = None
        self._config_task = None
        self._state_task = None
        self.daemon_notice_handlers = NoticeHandlers()
        self._cog_registrations = {}
        self._config_pending = None
        self._config_failures = None
        self.onexit = {}
        if onexit is not None:
            self.onexit["user"] = onexit

        self.owner = self.config.owner
        self.kill_reason = None
        self.verify = lambda code: False
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(
            intents=intents,
            status=discord.Status.idle,
            command_prefix="!!!!!!!!!!!",
            tree_cls=CommandTree,
            help_command=None,
        )
        self.logging_enabled = self.drive.enabled
        self.logger = Logger(self.drive, self.database)
        self.permsloader = context.permsloader
        if self.logger.logging_enabled:
            self.onexit["logging"] = self.logger.log_stop

            async def onmessage_cleanup(*_):
                """Persist message handlers during bot shutdown."""
                save_onmessage(self.database)

            self.onexit["onmessage"] = onmessage_cleanup

        async def dman_cleanup(*_):
            """Stop all managed daemons during bot shutdown."""
            await self.dman.stop_daemons()

        self.onexit["dman"] = dman_cleanup
        self.discovered_cogs = list()
        self.loaded_command_count = 0
        self.loaded_cog_count = 0
        set_callback = getattr(type(self.config), "set_change_callback", None)
        if set_callback is not None:
            self.config.set_change_callback(self._config_changed)

    async def reload_tree(self, interaction=None):
        """Load command modules, sync commands, and report reload results."""
        n = 0
        n, errors = await self.tree.load_commands()
        if getattr(self, "plugins", None) is not None:
            await self._contain_failed_plugins()
        if n:
            self.loaded_command_count = n
            await self._sync_command_tree()
        if not self.test_mode:
            await self.wake_message(interaction, errors)

        _logger.notice(f"Loaded {self.loaded_command_count} commands.")
        fetched_commands = (
            await self.tree.fetch_commands(
                guild=discord.Object(id=self.command_guild_id)
            )
            if self.test_mode
            else await self.tree.fetch_commands()
        )
        _logger.debug(f"Fetched {len(fetched_commands)} commands.")

    async def reload_application(self, module):
        """Reload one command module and sync the updated command tree."""
        errors = await self.tree.reload_module(module)
        self.loaded_command_count = len(self.tree.get_commands())
        await self._sync_command_tree()
        return errors

    async def _sync_command_tree(self):
        """Sync commands globally or to the configured test guild."""
        if self.test_mode:
            guild = discord.Object(id=self.command_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            return
        await self.tree.sync()
        if self.sync_guild_id:
            # Guild syncs apply immediately, unlike global syncs
            guild = discord.Object(id=int(self.sync_guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)

    async def get_all_guilds(self) -> list:
        """Returns guilds from local cache, or fetches them from the API if cache is empty."""
        # 1. Try reading directly from memory cache
        if self.guilds:
            return self.guilds

        # 2. Fallback to API lookup if cache isn't filled yet
        try:
            # fetch_guilds returns an AsyncIterator; we flatten it into a list
            return [guild async for guild in self.fetch_guilds(limit=None)]
        except Exception as e:
            _logger.warning(f"Failed to fetch guilds from API: {e}")
            return []

    def _discover_cogs(self, traversable, current_pkg: str):
        """Recursively find cog modules beneath a package directory."""
        cog_extensions = []

        for item in traversable.iterdir():
            if item.is_dir() and not item.name.startswith("__"):
                cog_extensions.extend(
                    self._discover_cogs(item, f"{current_pkg}.{item.name}")
                )
            elif (
                item.is_file()
                and item.name.endswith(".py")
                and not item.name.startswith("__")
            ):
                cog_name = item.stem
                cog_extensions.append(f"{current_pkg}.{cog_name}")

        return cog_extensions

    async def load_cogs(self):
        """Discover and load cog extensions, logging individual failures."""
        if not hasattr(self, "_cog_registrations"):
            self._cog_registrations = {}
        cogs_pkg_path = "cynthia.bot.cogs"
        cogs_pkg = importlib.resources.files(cogs_pkg_path)

        count = 0
        self.discovered_cogs = self._discover_cogs(cogs_pkg, cogs_pkg_path)
        plugins = getattr(self, "plugins", None)
        if plugins is not None:
            for plugin in plugins.active.values():
                self.discovered_cogs.extend(plugin.cogs)
        _logger.notice(f"Loading {len(self.discovered_cogs)} cogs:")
        for cog in self.discovered_cogs:
            if plugins is not None and any(
                cog in plugin.cogs for plugin in plugins.disabled.values()
            ):
                continue
            owner = (
                next(
                    (
                        plugin.name
                        for plugin in plugins.active.values()
                        if cog in plugin.cogs
                    ),
                    None,
                )
                if plugins is not None
                else None
            )
            tree = getattr(self, "tree", None)
            snapshots = (
                tree._snapshot_registries()
                if owner is not None and tree is not None
                else None
            )
            try:
                await self.load_extension(cog)
                if snapshots is not None:
                    self._cog_registrations[cog] = tree._registration_changes(snapshots)
                _logger.info(f"  `{cog.removeprefix(cogs_pkg_path + '.')}`")
                count += 1
            except Exception as e:
                if snapshots is not None:
                    tree._rollback_registrations(tree._registration_changes(snapshots))
                _logger.error(f"  `{cog}`: failed: {e}")
                if plugins is not None:
                    for plugin in list(plugins.active.values()):
                        if cog in plugin.cogs:
                            plugins.block(
                                plugin.name,
                                "Cog exports failed to load; check the logs.",
                            )

        if count == 0:
            _logger.warning("No cogs loaded.")
        self.loaded_cog_count = count
        if plugins is not None:
            await Bot._contain_failed_plugins(self)

    async def _contain_failed_plugins(self):
        """Unload failed plugin cogs and stop their workers before serving commands."""
        plugins = self.plugins
        if not plugins.disabled:
            return
        for plugin in reversed(list(plugins.disabled.values())):
            tree = getattr(self, "tree", None)
            if tree is not None and hasattr(tree, "remove_plugin"):
                tree.remove_plugin(plugin.name)
            for cog in reversed(plugin.cogs):
                if cog in self.extensions:
                    try:
                        await self.unload_extension(cog)
                    except Exception:
                        _logger.exception("Could not unload failed plugin cog %s.", cog)
                changes = getattr(self, "_cog_registrations", {}).pop(cog, ())
                if changes and tree is not None:
                    tree._rollback_registrations(changes)
        names = {
            daemon
            for name in plugins.disabled
            for daemon in getattr(self.dman, "plugin_daemons", {}).get(name, [])
        }
        if names:
            for name in reversed(self.dman._dependency_order()):
                if name in names and name in self.dman.running_daemons:
                    await self.dman.stop_daemons(daemons=[name])
        self.loaded_cog_count = len(self.extensions)

    async def reload_cog(self, extension):
        """Reload one cog; discord.py rolls back to the old cog if the new one fails."""
        self.discovered_cogs = self._discover_cogs(
            importlib.resources.files("cynthia.bot.cogs"), "cynthia.bot.cogs"
        )
        plugins = getattr(self, "plugins", None)
        if plugins is not None:
            for plugin in plugins.active.values():
                self.discovered_cogs.extend(plugin.cogs)
        if extension not in self.discovered_cogs:
            return f"Unknown cog: {extension}"
        owner = (
            next(
                (
                    plugin.name
                    for plugin in plugins.active.values()
                    if extension in plugin.cogs
                ),
                None,
            )
            if plugins is not None
            else None
        )
        tree = getattr(self, "tree", None)
        tracked = getattr(self, "_cog_registrations", {})
        previous = tracked.get(extension, ())
        if owner is not None and tree is not None:
            tree._rollback_registrations(previous)
            snapshots = tree._snapshot_registries()
        else:
            snapshots = None
        try:
            if extension in self.extensions:
                await self.reload_extension(extension)
            else:
                await self.load_extension(extension)
        except Exception as e:
            if snapshots is not None:
                tree._rollback_registrations(tree._registration_changes(snapshots))
                for registry, key, old, new, missing in previous:
                    if registry.get(key, missing) is old:
                        if new is missing:
                            registry.pop(key, None)
                        else:
                            registry[key] = new
            _logger.error(f"Failed to reload cog `{extension}`: {e!r}")
            return repr(e)
        if snapshots is not None:
            tracked[extension] = tree._registration_changes(snapshots)
        self.loaded_cog_count = len(self.extensions)
        await self._sync_command_tree()
        return None

    async def setup_hook(self):
        """Load permissions, cogs and commands, then start the daemon monitor."""
        if getattr(self, "rowan", None) is not None:
            self._rowan_task = asyncio.create_task(
                publish_heartbeats(self.rowan, self.dman, self.deliver_rowan_notice)
            )
        await super().setup_hook()
        guilds = [] if self.test_mode else await self.get_all_guilds()
        _logger.notice(f"Member of {len(guilds)} guilds.")
        self.perms = Namespace(self.permsloader(self))
        self.perms_check = self.permsloader.check
        if not self.test_mode:
            await self.dman.start_services()
        await self.load_cogs()
        await self.reload_tree()
        if not self.test_mode:
            self._owner_server = OwnerServer(self)
            try:
                await self._owner_server.start()
            except OSError:
                self._owner_server = None
                _logger.warning(
                    "Owner command socket could not be started.", exc_info=True
                )
            self._daemon_events_task = asyncio.create_task(self.deliver_daemon_events())
            self._state_task = asyncio.create_task(self.publish_bot_state())
            self.start_daemon_monitor()

    async def deliver_rowan_notice(self, text):
        await self.wait_until_ready()
        await self.messenger.msg_owner(text, alert=True)

    def _config_changed(self, *_):
        """Coalesce config edits without creating an unbounded task per edit."""
        self._config_pending = self.config.dict()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self.test_mode and (
            self._config_task is None or self._config_task.done()
        ):
            self._config_task = asyncio.create_task(self.apply_daemon_config())

    async def apply_daemon_config(self):
        while self._config_pending is not None:
            settings, self._config_pending = self._config_pending, None
            failures = await self.dman.configure(settings)
            self._config_failures = failures
            if failures:
                _logger.warning("Configuration not applied to daemons: %s", failures)
                pending = getattr(self.dman, "_startup_configuration_failures", None)
                if pending is None:
                    pending = self.dman._startup_configuration_failures = {}
                pending.update(failures)
                getattr(
                    self, "_startup_config_errors_reported", set()
                ).difference_update(failures)
                if self.is_ready() and self.plugins is not None:
                    from cynthia.views.plugins import report_plugins

                    try:
                        async with asyncio.timeout(5):
                            await report_plugins(self, startup=False)
                    except TimeoutError:
                        _logger.warning(
                            "Could not deliver configuration failure report."
                        )

    async def config_update_result(self):
        """Report whether the latest desired settings reached running daemons."""
        if self.test_mode:
            return None
        task = self._config_task
        if task is not None:
            try:
                async with asyncio.timeout(20):
                    await asyncio.shield(task)
            except TimeoutError:
                return {"configuration": "Runtime application is still pending."}
        return self._config_failures

    async def deliver_daemon_events(self):
        await self.wait_until_ready()
        async for event in self.dman.events():
            try:
                if event["kind"] == "config_patch":
                    self.config.update(event["changes"])
                elif event["kind"] == "owner_notice":
                    content = event["text"]
                    if isinstance(content, dict):
                        handler = getattr(self, "daemon_notice_handlers", {}).get(
                            content.get("kind")
                        )
                        if handler is not None:
                            await handler(content, alert=event.get("alert", False))
                            continue
                        if "kind" in content:
                            continue
                        content = discord.Embed.from_dict(content)
                    async with asyncio.timeout(10):
                        await self.messenger.msg_owner(
                            content, alert=event.get("alert", False)
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Could not deliver daemon event.")
                retry = getattr(self.dman, "retry_event", None)
                if event["kind"] == "owner_notice" and retry is not None:
                    await retry(event)

    async def publish_bot_state(self):
        while True:
            self.dman.uns.bot_state = collect_plugin_state(
                self,
                {
                    "started_at_ms": self.started_at_ms,
                    "status": self.status_authority.manual()["text"],
                },
            )
            await asyncio.sleep(3)

    def start_daemon_monitor(self):
        """Restart dead, stalled or frozen daemons, DMing the owner about them."""

        async def notify(text, alert=False):
            """DM the owner about daemon problems the monitor finds."""
            await self.messenger.msg_owner(text, alert=alert)

        self.dman.notify = notify
        self._dman_monitor_task = asyncio.create_task(self.dman.monitor_daemons())

    async def on_ready(self):
        """Load message handlers and mark the bot as online."""
        await load_onmessage(self)
        _logger.notice("Ready.")
        await self.change_presence(status=discord.Status.online)
        await run_plugin_hooks(self, "on_ready")
        if getattr(self, "plugins", None) is not None and not self._plugins_reported:
            self._plugins_reported = True
            check_core = getattr(self.plugins, "check_core", None)
            if check_core is not None:
                try:
                    await asyncio.to_thread(check_core)
                except PluginError:
                    _logger.exception("Could not check for Cynthia core updates.")
            _logger.notice(
                "Loaded plugins (%d): %s.",
                len(self.plugins.active),
                ", ".join(
                    f"{name} {plugin.version or 'unknown'}"
                    for name, plugin in sorted(self.plugins.active.items())
                )
                or "none",
            )
            from cynthia.views.plugins import report_plugins

            await report_plugins(self)
        if getattr(self, "plugins", None) is not None:
            self.start_plugin_polling()

    def start_plugin_polling(self):
        """Own one delayed release-check loop for this bot session."""
        if (
            self.plugins is None
            or self.test_mode
            or self._cleanup_task is not None
            or self._plugin_poll_task is not None
        ):
            return
        from cynthia.views.plugins import poll_plugins

        self._plugin_poll_task = asyncio.create_task(poll_plugins(self))

    async def on_message(self, message):
        """Run registered message handlers and respond to permitted messages."""
        if message.author.id == self.user.id:
            return
        for key, unit in OnMessage.units.items():
            if await unit.call(self, message):
                _logger.debug(f"Ran onmessage unit: `{key}`")

        try:
            if not self.perms_check(
                Namespace(
                    {
                        "user": message.author,
                        "guild_id": getattr(message, "guild_id", None),
                    }
                ),
                perm="privileged",
            ):
                return
        except Exception as e:
            _logger.error(f"Error checking permissions: {e}")
            return
        await self.messenger.respond(message)

    async def wake_message(self, interaction=None, errors=None):
        """Report startup status and command-loading errors to the owner."""
        embed = build_about_embed(self, errors)
        if interaction is not None:
            await interaction.followup.send(embed=embed)
        else:
            await self.messenger.msg_owner(embed, alert=True)

    async def close(self):
        """Share one cleanup across signal, Discord, and command callers."""
        task = getattr(self, "_cleanup_task", None)
        if task is None:
            task = self._cleanup_task = asyncio.create_task(self._close_once())
        await asyncio.shield(task)

    async def _close_once(self):
        """Run registered cleanup tasks before closing the Discord client."""
        owner_server = getattr(self, "_owner_server", None)
        if owner_server is not None:
            await owner_server.close()
            self._owner_server = None
        if (
            getattr(self, "rowan", None) is not None
            and not self.test_mode
            and getattr(self, "rowan_checkpoint_allowed", False)
        ):
            await self._checkpoint_before_cleanup()
        tasks = [
            task
            for task in (
                getattr(self, "_daemon_events_task", None),
                getattr(self, "_config_task", None),
                getattr(self, "_state_task", None),
                getattr(self, "_plugin_poll_task", None),
            )
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._daemon_events_task = None
        self._config_task = self._state_task = None
        self._plugin_poll_task = None
        # Stop the monitor first so it cannot restart daemons that exit on purpose
        if self._dman_monitor_task is not None:
            self._dman_monitor_task.cancel()
            try:
                await self._dman_monitor_task
            except asyncio.CancelledError:
                pass
            self._dman_monitor_task = None
        for extension in tuple(self.extensions):
            await self.unload_extension(extension)
        for name in tuple(self.cogs):
            await self.remove_cog(name)
        if self.onexit is not None:
            exit_tasks = self.onexit.items()
            self.onexit = None
            deadline = asyncio.get_running_loop().time() + EXIT_CLEANUP_SECONDS
            clean = True
            if not self.is_closed():
                try:
                    async with asyncio.timeout(5):
                        await self.messenger.msg_owner(
                            "Cynthia is closing. Running cleanup..."
                        )
                except Exception:
                    _logger.warning("Could not send the cleanup notice.")
            for name, func in exit_tasks:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    _logger.warning("Cleanup deadline expired before %s.", name)
                    clean = False
                    break
                try:
                    limit = (
                        remaining
                        if name == "dman"
                        else min(EXIT_TASK_SECONDS, remaining)
                    )
                    await asyncio.wait_for(func(self), timeout=limit)
                except TimeoutError:
                    _logger.warning("Cleanup task %s timed out.", name)
                    clean = False
                except Exception:
                    _logger.exception("Cleanup task %s failed.", name)
                    clean = False
            if not self.is_closed():
                try:
                    async with asyncio.timeout(5):
                        await self.messenger.msg_owner(
                            "Cleanup complete."
                            if clean
                            else "Cleanup finished with errors."
                        )
                except Exception:
                    _logger.warning("Could not send the cleanup completion notice.")
        if not self.is_closed():
            try:
                async with asyncio.timeout(5):
                    await self.messenger.msg_owner("Cynthia will now exit.")
            except Exception:
                _logger.warning("Could not send the exit notice.")
        try:
            await super().close()
        finally:
            task = getattr(self, "_rowan_task", None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self._rowan_task = None

    async def _checkpoint_before_cleanup(self):
        try:
            config = copy.deepcopy(self.config.dict())
            perms = copy.deepcopy(self.perms.dict())
            async with asyncio.timeout(CHECKPOINT_SECONDS):
                await asyncio.to_thread(self._context.update_config, config, perms)
        except Exception:
            _logger.warning(
                "Early configuration and permissions checkpoint failed or timed out; "
                "unsaved changes may be lost.",
                exc_info=True,
            )
            try:
                async with asyncio.timeout(2):
                    await self.messenger.msg_owner(
                        "Early configuration and permissions checkpoint failed or "
                        "timed out; unsaved changes may be lost.",
                        alert=True,
                    )
            except Exception:
                _logger.warning(
                    "Could not report the failed checkpoint.", exc_info=True
                )

    def raise_(self, ExceptionType, /, *args, **kwargs):
        """Raise an exception type, matching the client's callback interface."""
        raise ExceptionType()

    def _rowan_sigterm(self):
        """Schedule one normal close without recording an owner command."""
        self.rowan_checkpoint_allowed = True
        if self._rowan_signal_task is None:

            async def close_for_signal():
                try:
                    await self.close()
                except Exception:
                    _logger.exception("Rowan-requested cleanup failed.")

            self._rowan_signal_task = asyncio.create_task(close_for_signal())

    async def __aenter__(self):
        result = await super().__aenter__()
        if self.rowan is not None and not self.test_mode:
            loop = asyncio.get_running_loop()
            self._rowan_signal_previous = signal.getsignal(signal.SIGTERM)
            loop.add_signal_handler(signal.SIGTERM, self._rowan_sigterm)
        return result

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Record shutdown exceptions and delegate client exit handling."""
        if exc_type is not None:
            if self.kill_reason is not None:
                if not isinstance(self.kill_reason, list):
                    self.kill_reason = [self.kill_reason]
                self.kill_reason.append((exc_type, exc_val, exc_tb))
            else:
                self.kill_reason = (exc_type, exc_val, exc_tb)
        try:
            await super().__aexit__(exc_type, exc_val, exc_tb)
        finally:
            previous = getattr(self, "_rowan_signal_previous", None)
            if previous is not None:
                asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
                signal.signal(signal.SIGTERM, previous)
                self._rowan_signal_previous = None


class _DisabledDMan:
    """No-op daemon manager used when the bot runs in test mode."""

    def __init__(self):
        """Initialize empty daemon state for test-mode operation."""
        self.running_daemons = {}
        self.loaded_daemons = {}
        self.uns = SimpleNamespace()

    async def stop_daemons(self):
        """Match the daemon manager shutdown API without starting daemons."""
        return None
