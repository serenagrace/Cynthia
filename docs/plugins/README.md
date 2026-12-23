# Plugins

Plugins share Cynthia's Python environment and permissions; they are trusted
code, **not sandboxed**. The current stack uses Python 3.11 and compatible
Cynthia 2.x releases.

## Install

Merge repositories into the existing working-directory `plugins.toml`:

```toml
plugins = ["serenagrace/cystream"]
```

Cynthia resolves declared dependencies in order. Install as the environment's
non-root owner, then restart. Do not combine this array with `[[plugins]]`
sections. Named tables support explicit `name` and stable `ref` pins.

## Catalog

| Plugin | Required plugins | Purpose |
| --- | --- | --- |
| [CyAPI](cyapi.md) | None | Shared HTTP/WebSocket host and status |
| [CyCapture](cycapture.md) | None | Capture-card video/audio and rings |
| [CyCV](cycv.md) | CyCapture | Scenes, hunt status, supported shiny detection |
| [CyNX](cynx.md) | None | Bluetooth/wired control and macros |
| [CyStream](cystream.md) | CyCapture, CyAPI | Browser MJPEG/WebRTC viewer |
| [Cynthia OBS](cynthia-obs.md) | CyCapture | OBS, layouts, Rowan recovery |
| [Cynthia Twitch](cynthia-twitch.md) | CyCapture, Cynthia OBS | Chat, broadcast controls, metadata, clips |
| [CyLLM](cyllm.md) | Cynthia Twitch | Local chat, filtering, memory, voice |
| [CyDJ](cydj.md) | None | Discord voice music |
| [CyMod](cymod.md) | None | Member screening and moderation |
| [CyLibrarian](cylibrarian.md) | CyAPI | Canalave archive, search, analysis, review |
| [Cynthia WireGuard](cynthia-wireguard.md) | None | Managed VPN peers and controls |
| [CyShock](cyshock.md) | None | PiShock integration |

[CyNX Wired](cynx-wired.md) is a separate Pi service.
The [plugin template](cynthia-plugin.md) is not loadable;
see [plugin development](../plugin-development.md).

## Updates

Owner `/plugin list`, `info`, and `updates` inspect installations.
`update` stages an exact compatible stable release for next startup; core
staging is separate. Untagged branch changes are not offered.

`disable` applies on restart. Removing an entry does not uninstall its Python
package or remove edited deployment files. Stop dependent services separately.
`clean` queues cache cleanup for exit and preserves configuration, secrets,
application data, and the installed or explicitly staged commit.

Back up before coordinated core/plugin upgrades. Shared-package conflicts and
failed installs need repair; pip installation is not transactional.
