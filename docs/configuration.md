# Configuration

Start from [`examples/config.example.yaml`](../examples/config.example.yaml)
and [`examples/perms.example.yaml`](../examples/perms.example.yaml).
Plugin defaults and aliases belong to their [owning repositories](plugins/README.md).

## Hierarchy and compatibility

Core owns `main` and `bot`; plugins own their sections. Values merge
recursively, nested values win over legacy aliases, and unknown settings are
retained. There is no `daemons` wrapper. Back up private files before upgrades;
the canonical mapping is saved on clean shutdown.

## General and host settings

| Setting | Purpose |
| --- | --- |
| `bot.owner` | Discord owner ID |
| `bot.drive_path` | Persistent state directory; `null` disables it |
| `bot.silent` | Quiet ordinary responses; alerts remain visible |
| `bot.status_services` | systemd units checked by `/status` |

`DRIVE_PATH` overrides the configured drive. `STATUS_HOSTS` controls host checks.
Do not put credentials in YAML; use the working-directory environment.

## Wired controller discovery

[CyNX](plugins/cynx.md) owns `cynx`/`nxbt`. Match wired listener ports and
`CYNX_PASSPHRASE` with [the Pi service](plugins/cynx-wired.md).

## Capture, web, and OBS video

[CyCapture](plugins/cycapture.md) owns `uvc`/`audio`;
[CyAPI](plugins/cyapi.md) owns shared `cyapi.ports`;
[CyStream](plugins/cystream.md) owns browser/WebRTC settings;
[Cynthia OBS](plugins/cynthia-obs.md) owns `obs`/`obsfeed`.
Resolve conflicting legacy web ports before enabling routes.

## Twitch safeguards and metadata

Use [Cynthia Twitch](plugins/cynthia-twitch.md) for authorization, chat, titles,
and clips, and [OBS](plugins/cynthia-obs.md) for output safeguards.

## Local model and text-to-speech

[CyLLM](plugins/cyllm.md) owns `llm` and voice settings.
[Canalave](plugins/cylibrarian.md) owns archive/analysis settings separately.

## Editing and persistence

Owner `/config get`, `/config set`, and `/config append` use dotted keys and safe YAML values.
Quote strings that resemble booleans or numbers. `force:true` permits new keys.
Permission rules combine global/guild contexts; matching denies override allows.
The owner is not automatically included in `allowed_commands`.

### Live snapshots versus startup settings

Only declared hot settings apply live. Other changes need restart; configuration
alerts identify affected services without revealing values. Keep a matching
backup for rollback rather than assuming an older plugin can read newer settings.
