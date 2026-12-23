# Getting started

Install the host first, then choose [plugins](plugins/README.md).
For a controller/capture setup, continue with [shiny hunting](shiny-hunting.md).

## Requirements

Linux, Python `>=3.11,<3.12`, and a Discord bot token. Enable the member and
message-content intents used by the bot. Bluetooth control additionally needs
NXBT's host privileges and tools.

## Install

From a trusted stable-release checkout:

```bash
python3.11 -m venv env
source env/bin/activate
python -m pip install -e .
cp examples/.env.example .env
cp examples/config.example.yaml config.yaml
cp examples/perms.example.yaml perms.yaml
```

### Optional Python packages

`python -m pip install -e ".[dev]"` adds development tools.
Paddle runtimes belong to [CyCV](plugins/cycv.md); Rich Presence belongs to
[CyAPI](plugins/cyapi.md), not core.

### Optional system packages and services

Install hardware/media dependencies from the owning plugin's guide.
OBS, MediaMTX, Ollama, and the wired Pi service are optional, not host prerequisites.

## Runtime files

Run from the directory containing `.env`, `config.yaml`, `perms.yaml`, and
`plugins.toml`. Keep real files private and gitignored.

### Environment variables

Set `DISCORD_BOT_TOKEN`. `DRIVE_PATH` overrides `bot.drive_path`;
`SYNC_GUILD_ID` optionally accelerates guild command syncing.
Plugin credentials belong in this working directory, never the drive or Discord.
Process environment values override `.env`.

### Configuration and permissions

Set `bot.owner` to the Discord owner ID and `bot.drive_path` to a writable
state directory, or `null` to disable it.
`perms.yaml` combines global and guild rules; allow command groups through
`allowed_commands`. Discord permissions and runtime checks still apply.
See [configuration](configuration.md).

## Run

```bash
env/bin/cynthia --config config.yaml --perms perms.yaml
```

This runs unprivileged. `bin/run.sh` adds `sudo` for Bluetooth and a restart loop.
Plugin installation still uses the virtual environment's non-root owner.

## Drive-backed state

The drive holds macros, logs, databases, and plugin data. Without it, those
features may be unavailable or temporary. Keep credentials elsewhere and back
up state according to its privacy requirements.

## Dependency maintenance

Use compatible stable core/plugin releases. Stage updates for startup; do not
replace live modules. Preserve CyCV's pinned OCR dependency set.
See [plugin updates](plugins/README.md#updates) and [operations](operations.md).
