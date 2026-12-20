# Cynthia Twitch

Chat forwarding, broadcast controls, metadata, and clips.
Requires CyCapture and Cynthia OBS; CyCV optionally supplies hunt/game state.

## Install and authorize

Use Cynthia 2.1+ and Python 3.11. Add `serenagrace/cynthia-twitch` to
`plugins.toml`; configure its capture/OBS dependencies and restart through the
non-root environment.

Keep `TWITCH_CHANNEL`, stream keys, and Twitch client credentials in the private
working-directory `.env`. `TWITCH_STREAM_KEY` takes precedence over `OBS_STREAM_KEY`.
Use owner `/twitch auth` for broadcaster scopes and `/twitch botauth` for a
separate chat account. Token files stay in this directory, never the drive.

## Controls and automation

`/twitch start`, `stop`, `test`, `status`, and `uptime` manage output.
Start/stop require confirmation; `test` is bandwidth-test mode.

`twitch.auto_info` applies metadata after stable game/hunt confirmation.
`twitch.auto_clip` needs clip authorization and configured delayed-feed timing.
It reacts to the shiny stop, not proof of an independently verified shiny.
See [shiny hunting](../shiny-hunting.md).

## Chat and panes

`/twitch notifychat` controls forwarding independently of live state.
The chat pane is bundled; CyStream is not required.
CyAPI enables `twitch.api_enabled`/`overlay_enabled` outputs.
CyNX owns controller visualization.

Configured restart/shutdown announcements are lifecycle hooks. After a successful
goodbye, shutdown waits five seconds before stream stop.
For generated replies and voice, add [CyLLM](cyllm.md).

[Source](https://github.com/serenagrace/cynthia-twitch) · [Streaming](../streaming.md) · [Catalog](README.md)
