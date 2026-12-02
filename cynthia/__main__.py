"""Command-line entry point for the Cynthia bot."""

import argparse
import importlib
import os
import subprocess
import sys

from .utils.log import VERBOSE_ENV, get_logger, log_to_file, setup_logging

setup_logging()

from .bot import Bot  # noqa: E402
from .context import Context  # noqa: E402
from .exceptions import ExitCynthia  # noqa: E402
from .utils.auth import verify_factory  # noqa: E402

logger = get_logger(__name__)


def configure_plugin_parser(parser, plugins):
    """Let active plugins register their own synchronous command-line options."""
    for plugin in list(plugins.active.values()):
        if plugin.name not in plugins.active:
            continue
        try:
            for entry in plugin.cli:
                module, _, symbol = entry.partition(":")
                getattr(importlib.import_module(module), symbol)(parser)
        except Exception:
            logger.exception(
                "Could not register plugin %s command-line options.", plugin.name
            )
            plugins.block(plugin.name, "Command-line option registration failed.")


def main():
    """Load configuration, start the bot, and handle its shutdown action."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml", help="Override config file")
    parser.add_argument(
        "--perms", default="perms.yaml", help="Override permissions file"
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    args, _ = parser.parse_known_args()
    if args.verbose:
        os.environ[VERBOSE_ENV] = "1"
        setup_logging()

    from .plugins import PluginError, PluginManager

    plugins = PluginManager()
    try:
        if plugins.prepare_core():
            os.execv(
                sys.executable,
                [sys.executable, "-I", "-m", "cynthia", *sys.argv[1:]],
            )
    except (PluginError, OSError, ValueError):
        logger.exception("Could not apply the staged Cynthia release; startup stopped.")
        return 1
    plugins.prepare()
    configure_plugin_parser(parser, plugins)
    args = parser.parse_args()
    _context = Context(args, plugins=plugins)
    log_path = log_to_file(_context.drive_path)
    if log_path is None:
        logger.warning("No drive configured; logging to the console only.")
    else:
        logger.notice(f"Logging to `{log_path}`.")
    sys.excepthook = _log_uncaught
    bot = None
    try:
        bot = Bot(_context)
        if _context.env.DISCORD_BOT_TOKEN is None:
            logger.error("'DISCORD_BOT_TOKEN' not specified in .env file.")
            raise ValueError("Must specify 'DISCORD_BOT_TOKEN' in .env file.")

        if _context.env.OTP_SECRET is None:
            logger.warning(
                "'OTP_SECRET' not specified in .env file. OTP verification will be disabled."
            )
        else:
            bot.verify = verify_factory(_context.env.OTP_SECRET)

        bot.run(_context.env.DISCORD_BOT_TOKEN, log_handler=None)
    except KeyboardInterrupt:
        # Ctrl-C is an expected way to stop the bot, at any point in startup
        pass
    finally:
        try:
            plugins.cleanup()
        except (PluginError, OSError, ValueError):
            logger.exception("Could not finish queued plugin repository cleanup.")

    action = _exit_action(bot)
    logger.notice(f"Shutting down ({action or 'interrupted'}).")
    if bot is not None:
        try:
            _context.update_config(bot.config.dict(), bot.perms.dict())
        except KeyboardInterrupt:
            logger.warning("Interrupted while saving config; config not saved.")

    if action == "Restart":
        logger.notice("Restarting...")
        exit(2)
    if action == "Reboot":
        if getattr(bot, "rowan_reboot_supervised", False):
            logger.notice("Reboot handed off to rowan.")
        else:
            logger.notice("Rebooting host...")
            subprocess.run(["sudo", "-n", "reboot"])
    exit(0)


def _log_uncaught(exc_type, exc, tb):
    """Send a crash's traceback through logging so the log file keeps it."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    logger.critical("Uncaught exception", exc_info=(exc_type, exc, tb))


def _exit_action(bot):
    """Return the ExitCynthia action ("Restart", "Reboot", ...) or None for Ctrl-C."""
    reason = getattr(bot, "kill_reason", None)
    if reason is None:
        return None
    reasons = reason if isinstance(reason, list) else [reason]
    for _, exc, _ in reasons:
        if isinstance(exc, ExitCynthia) and exc.args:
            return exc.args[0]
    return None


if __name__ == "__main__":
    main()
