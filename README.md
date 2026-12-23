# Cynthia

A Discord host for optional controller, capture, streaming, music, and local AI
plugins. Linux and Python 3.11 are required.

## Getting started

Clone [Cynthia](https://github.com/serenagrace/cynthia) and check out a
[stable release](https://github.com/serenagrace/cynthia/releases), then:

```bash
python3.11 -m venv env
source env/bin/activate
python -m pip install -e .
cp examples/.env.example .env
cp examples/config.example.yaml config.yaml
cp examples/perms.example.yaml perms.yaml
```

Set `DISCORD_BOT_TOKEN` in `.env`, `bot.owner` and `bot.drive_path` in
`config.yaml`, and command access in `perms.yaml`. Enable the bot's required
Discord intents, then run:

```bash
env/bin/cynthia --config config.yaml --perms perms.yaml
```

Add trusted repositories to the existing `plugins.toml` and restart:

```toml
plugins = ["serenagrace/cynx"]
```

Plugin installation uses the virtual environment's non-root owner. See the
[plugin catalog](https://serenegrace.io/docs/cynthia/plugins/) for dependencies
and [shiny hunting](https://serenegrace.io/docs/cynthia/shiny-hunting/) for a
controller/capture setup.

## FAQ

**Does the bot need root?** Not generally. NXBT Bluetooth control needs elevated
host access; `bin/run.sh` adds `sudo` and a restart loop.

**When do updates apply?** Approved stable plugin/core updates are staged for
startup, not loaded into the running bot. Plugins are trusted code, not sandboxed.

**How do I control managed processes?** Owners can use `/process status`,
`/process start`, and `/process stop`. Intentional stops persist across restarts.
See [process controls](docs/discord-features.md) for safety limits.

**Where does data go?** Persistent state uses the configured drive. Keep tokens,
cookies, and passphrases in the working directory, gitignored and private.

[Documentation](https://serenegrace.io/docs/cynthia/) covers configuration,
operations, and development; its source is in [docs/](docs/README.md).

Licensed under [GPL-3.0-or-later](LICENSE).
