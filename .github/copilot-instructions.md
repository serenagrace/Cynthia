# Cynthia contributor instructions

## Branches and releases

- Never commit or push directly to Cynthia `master`. Commit to `development`;
  the user opens and merges the pull request. Publish the core release only
  after that merge. Plugin repositories may receive direct `master` pushes
  when requested. Release tags are immutable.
- Personal cross-repository setup and workflow instructions are maintained in
  `~/.copilot/copilot-instructions.md`; keep this repository's instructions
  focused on contributor-wide Cynthia facts.

## Setup and validation

- The package requires **Python 3.11** (`requires-python=">=3.11,<3.12"` in `pyproject.toml`). Install core with `python -m pip install -e ".[dev]"` for development, or `python -m pip install -e .` to run it. Optional subsystem packages and runtimes belong to their plugin repositories; see `docs/plugins/README.md` and each plugin's README. The `cynthia` console entry point resolves to `cynthia.__main__:main`.
- Run the bot with `cynthia --config config.yaml --perms perms.yaml`. It reads `DISCORD_BOT_TOKEN` (required) and `OTP_SECRET` (optional) from the repository-root `.env`. `config.yaml` must exist; nested values are recursively merged over `context.defaults.Defaults`.
- Format Python with `bin/black.sh`; it runs Black over the repository using the `py311` target. There is a pytest suite in `tests/` (`python -m pytest`; `-m "not discord_live"` skips the live-bot checks). `cynthia/bot/applications/test.py` defines Discord test commands, not Python tests.
- Exclude `discord_live` unless a live Discord run is explicitly requested;
  that test changes the configured test guild and synchronizes commands.

## Architecture

- `cynthia.__main__` prepares trusted plugins, lets them register command-line options, builds a `Context`, starts `Bot`, then persists configuration and permissions on exit. `Context` owns the config, permission, environment, and app-metadata loaders.
- Core owns only the `main` and `bot` configuration sections. Active plugins statically declare their defaults, compatibility aliases, environment names, and permission lists in their manifests. `ConfigLoader` preserves unknown values; explicit nested settings win. Pass the serializable configuration registry to child contexts and reconstructed `Config` objects. Secrets remain in the working-directory environment.
- `Bot` is the Discord integration root. It creates the optional filesystem `Drive`, SQLite `Database`, logging, message responder, and `DMan` daemon manager. A missing or invalid `drive_path` disables drive/database-backed features rather than preventing startup.
- Slash-command modules live in `cynthia/bot/applications/`. `CommandTree` discovers every direct `.py` file in that directory (except `__init__.py` and `tree.py`) and reloads them before syncing commands. The bot recursively discovers cog modules under `cynthia/bot/cogs/`.
- `DMan` loads declared daemon exports, hosts plugin-owned shared resources, and owns generic process lifecycle and bounded recovery. Daemons declare their dependencies, restart/reload capabilities, health policies, and cleanup ordering. They must honor their manager namespace's `run` flag.
- Subsystem workers own background work in plugin daemon processes. Discord applications/cogs act as adapters; use request/event interfaces instead of moving heavyweight clients or background loops into the bot. Plugin-owned ready, restart, and shutdown hooks use the generic lifecycle dispatcher.
- The drive-backed SQLite database (`cynthia.db`) stores Discord logging and `OnMessage` rules. Those rules are loaded after Discord is ready and saved during cleanup.

## Extension conventions

- Keep all subsystem behavior, configuration, assets, and integrations in owning plugin repositories. Core may provide generic host interfaces, but must not hardcode plugin names, implementation imports, media layouts, or subsystem policies.
- Outside explicitly enabled autopilot mode, obtain the user's explicit approval before creating any cog or daemon, or adding substantially new functionality to the bot process. Keep subsystem work in daemon processes unless Discord integration requires otherwise.
- Never store secrets or tokens on the drive. Keep secret files in the bot's working directory and gitignore them.
- A command module must assign `__application__` to a command, an iterable of commands, or an application class. Application classes receive the bot client, may implement `async __ainit__`, and provide `apps()`.
- A cog module must expose `async def setup(bot)` and register its cog there; it will be found automatically, including in nested cog directories.
- Use `interaction.client` to access shared services (`config`, `perms_check`, `drive`, `database`, `dman`, and `verify`) inside commands and views.
- Enforce authorization with the existing decorators in `cynthia.utils.auth` and/or `interaction.client.perms_check`. Permission files are merged per `global` and guild contexts; the configured owner is added to each non-command permission list.
- Use `Config.get`/`set`/`update`/`append` or attribute/item assignment for configuration changes; `dict()` returns an isolated canonical snapshot. `set` replaces the selected value (including mappings), `update` deep-merges patches, and `replace` applies a full normalized snapshot in the existing Config object, including deletions. Register change notifications with `set_change_callback(callback)`; callbacks receive `(canonical_path, value)` synchronously so the bot can schedule daemon updates. Changes are written back by `Context.update_config()` at shutdown. Do not mutate a returned section or snapshot in place.
