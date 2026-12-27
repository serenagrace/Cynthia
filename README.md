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

## Local owner commands

With Cynthia running, send a JSON request on standard input from the same
working directory:

```bash
printf '%s\n' '{"command":"drive download","arguments":{"filename":"example.txt"}}' | env/bin/cynthia-owner
```

Slash commands are resolved from the currently loaded core and plugin command
tree. Responses go to the configured owner's DMs, including responses normally
marked ephemeral. Use `--directory` to specify Cynthia's working directory.
For a guild command, include both `"guild_id"` and `"channel_id"` in the JSON;
the owner's membership, channel permissions, and command checks still apply.
Discord user, role, and channel arguments use their numeric IDs. An attachment
argument uses `{"file":"/path/to/file"}` and is first uploaded to the owner's
DM. Do not submit credentials as command arguments or attachments.

The socket is restricted to the operating-system user running Cynthia. Any
process running as that user, including trusted plugins, has owner-equivalent
access. Commands depending on a real Discord interaction or on guild-only
components in a DM may not work through this bridge; context-menu commands are
not supported. Forms are opened using a button sent to the owner.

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
