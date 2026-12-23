# Video, OBS, and Twitch

These are separate plugins, not a single mandatory stack.

## Choose the stack

| Goal | Install |
| --- | --- |
| Capture only | [CyCapture](plugins/cycapture.md) |
| Browser MJPEG/WebRTC | [CyStream](plugins/cystream.md); resolves capture and CyAPI |
| OBS output/layouts | [Cynthia OBS](plugins/cynthia-obs.md) |
| Twitch chat/broadcast/clips | [Cynthia Twitch](plugins/cynthia-twitch.md); resolves OBS/capture |
| Hunt/scene overlays | [CyCV](plugins/cycv.md) and [CyAPI](plugins/cyapi.md) |

Follow [plugin installation](plugins/README.md) and each guide's system requirements.

## Browser video

CyStream serves `/video_feed`. MediaMTX enables WebRTC; MJPEG remains the fallback.
`cystream.fps`/`height` set browser output, independently of CV's 30 fps cap.
Remote WebRTC needs correct advertised hosts, media ports, and network policy.

## OBS feed and scene

The OBS plugin sends NVENC H.264/MPEG-TS to its configured local UDP port.
Configure obs-websocket credentials and import its sample scene or create a
matching Media Source. Browser panes need OBS Browser Source support.

## Feed recovery and overlay timing

`obs.auto_sync` measures video age; configured feed/overlay delays are fallbacks.
It adjusts overlay timing, not OBS's internal video buffer. Ambiguous matches
keep the last valid delay. Avoid stacking manual pane lag on measured sync.

## Twitch streaming

Owner `/twitch` controls output; start/stop require confirmation.
Stream keys stay in the private working directory. Output safeguards belong to
OBS; independent recovery is covered by [Rowan](operations/rowan.md).

## Twitch authorization, metadata, and clips

Use `/twitch auth` for broadcaster scopes. CyCV can supply stable game/hunt
metadata; shiny clips need clip authorization and configured delayed-feed timing.
See [Twitch setup](plugins/cynthia-twitch.md).

## Twitch chat notifications

Owner `/twitch notifychat` controls forwarding independently of live state.
Chat-account authorization is separate from broadcaster authorization.

## Access and proxying

Keep CyAPI on localhost and publish only intended routes through a secured proxy.
Do not expose private status, control interfaces, or Canalave.
The static documentation site needs neither the viewer nor a running bot.
