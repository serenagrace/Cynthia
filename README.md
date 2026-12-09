# Cynthia

[![Tests](https://github.com/serenagrace/cynthia/actions/workflows/tests.yml/badge.svg)](https://github.com/serenagrace/cynthia/actions/workflows/tests.yml)
[![License: GPL v3](https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg)](LICENSE)
[![Python 3.11](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)

**Customizable Internal Network Task Handler + Interactive Assistant**

Cynthia is a Python Discord bot for server tools, Nintendo Switch control and
automation, game capture, and optional streaming and chat integrations.

External plugin installation and authoring: [Plugins](docs/plugins.md).

## What it does

- Control a Switch with the [CyNX plugin](https://github.com/serenagrace/cynx)
  over Bluetooth or through the [CyNX Wired](https://github.com/serenagrace/cynx-wired)
  Raspberry Pi service.
- Create and run macros, inspect game scenes, and automate supported hunts.
- Serve a live capture feed and integrate it with OBS and Twitch.
- Add Discord music playback with CyDJ, server utilities, and a local Ollama
  chat persona with the optional CyLLM plugin.
- Expose status APIs and optional desktop Discord Rich Presence.

Hardware, credentials, permissions, and optional integrations are required for
some features. See the [feature guides](docs/README.md) for scope and setup.

## Quick start

Cynthia requires Linux and Python 3.11. Computer vision and its PaddlePaddle
runtime are optional and supplied by the CyCV plugin.

```bash
python3.11 -m venv env
source env/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
cp examples/.env.example .env
cp examples/config.example.yaml config.yaml
cp examples/perms.example.yaml perms.yaml
```

Set `DISCORD_BOT_TOKEN` in `.env`, set the owner ID and drive path in
`config.yaml`, and configure command permissions in `perms.yaml`. Then run:

```bash
bin/run.sh --config config.yaml --perms perms.yaml
```

`bin/run.sh` uses `sudo` because NXBT Bluetooth control needs elevated host
access. Install and update plugins as the non-root owner of the virtual
environment; see [Plugins](docs/plugins.md).

For USB control, also install [CyNX Wired](https://github.com/serenagrace/cynx-wired) and
follow the [wired-controller setup guide](docs/cynx.md).

Optional Python tools: `python -m pip install -e ".[dev]"` adds testing and
formatting tools. CyAPI provides the desktop Rich Presence client, and CyCV
users additionally choose a CPU or GPU OCR runtime.
See [optional packages and services](docs/getting-started.md#optional-python-packages)
for explicit OBS, WebRTC, Ollama, voice, and standalone desktop-client setup.

## Plugins

The development plugin manager accepts one GitHub repository per line in
`plugins.toml`, without headers or redundant names:

```text
"serenagrace/cystream"
"serenagrace/cynthia-twitch"
```

Required repositories declared in plugin manifests are installed automatically
in dependency order; file order does not matter. Existing TOML arrays and
`[[plugins]]` entries remain supported. Cynthia 2.0.3 supports TOML shorthand,
but needs dependencies listed explicitly.

Owner-only `/plugin` commands add, list, inspect, enable, disable, check and stage
plugins. Release checks run every 15 minutes; the same release is announced once
per session. Only compatible stable release tags are offered, never untagged
branch changes. Installation progress appears in the console, and startup reports
new installations and loaded versions. The owner also receives alerts for
plugin loading failures, services that do not become ready, and configuration
that failed to apply or requires a restart. Configuration alerts name affected
services without sending their configuration values; failed delivery is retried
with the next plugin check. Core releases have a separate staging
button. Staged installs/upgrades take effect on restart, not in the live bot.
See [Plugins](docs/plugins.md) for commands, trust, pins and cleanup.

## Documentation

Start with [installation and getting started](docs/getting-started.md), then
browse the [GitHub documentation index](docs/README.md) or the
[public documentation site](https://serenegrace.io/docs/cynthia/). Guides cover
configuration, operations, features, and a code-oriented reference for every
daemon and discovered cog. Documentation is published separately from the
Cynthia bot; its local API does not host it.

## Development

```bash
python -m pytest -m "not discord_live"
bin/black.sh
```

See [development and integrations](docs/development.md) for the architecture,
extension conventions, test setup, API, and optional `cyclient` utility.

## License

Cynthia is licensed under the [GNU General Public License v3.0 or later](LICENSE).
