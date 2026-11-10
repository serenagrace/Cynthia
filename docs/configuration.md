# Configuration reference

Representative settings are in [`config.example.yaml`](../config.example.yaml);
the complete default values are defined in `cynthia/context/defaults.py`. This page
explains the common runtime settings by purpose. Environment variables and
permissions are described in [getting started](getting-started.md).

## Hierarchy and compatibility

Configuration uses top-level `main` and `bot` sections for host/Discord
settings and separate `obs`, `twitch`, `llm`, `obsfeed`, `cynx`, `uvc`, `cv`,
`nxbt`, `cystream`, `webrtc`, and `audio` daemon sections. There is no
`daemons` wrapper. The dotted paths below describe nested YAML:

```yaml
bot:
  owner: "123456789012345678"
obs:
  auto_sync: true
  restart_hours: 24
obsfeed:
  delay_ms: 1000
llm:
  model: llama3.2:3b
  voice:
    name: en_US-amy-medium
```

Missing values are filled recursively from defaults. Legacy flat settings
are migrated when loaded, and explicit nested values override conflicting
flat settings; unknown values are preserved. For example, `obs_auto_sync`
becomes `obs.auto_sync`, `twitch_forward_chat` becomes `twitch.forward_chat`,
and `tts_voice` becomes `llm.voice.name`. The legacy `llm_voice` switch
becomes `llm.voice.enabled`, distinct from the selected voice name.
`twitch_restart_hours` and `twitch_no_signal_stop_minutes` belong to OBS
output and become `obs.restart_hours` and `obs.no_signal_stop_minutes`.
Known top-level sections must be mappings: `obs: false` is invalid; toggle a
subsystem's `enabled` leaf where supported instead. Loading, setting, patching,
and replacing configuration all enforce this structure before mutation.
The old flat `webrtc: false` spelling remains an alias for `webrtc.enabled`.

Before upgrading, back up the private `config.yaml` locally. Loading does
not rewrite the file; the normal save at shutdown persists the canonical
nested mapping. Repeated loads/saves are idempotent. Legacy spelling remains
supported by runtime `Config` reads/writes, but flat duplicate keys are not
saved. To return to a release that only accepts flat YAML, stop Cynthia and
restore the backup before starting that release.

The complete alias rules are:

| Legacy key(s) | Canonical path(s) |
| --- | --- |
| `debug` | `main.debug` |
| `silent`, `owner`, `drive_path`, `status_services` | Corresponding `bot.*` keys |
| `encounter_reset`, `failsafe_macros` | Corresponding `nxbt.*` keys |
| `capture_freeze_seconds` | `uvc.freeze_seconds` |
| `obs_feed` | `obsfeed.enabled` |
| `obs_feed_*` | `obsfeed.*` (for example `obs_feed_delay_ms` → `obsfeed.delay_ms`) |
| `obs_fps`, `obs_height` | `obsfeed.fps`, `obsfeed.height` |
| `web_fps`, `web_height`, `stream_delay_ms` | `cystream.fps`, `cystream.height`, `cystream.delay_ms` |
| `webrtc` (old boolean) | `webrtc.enabled` |
| `twitch_bitrate_kbps`, `twitch_restart_hours`, `twitch_no_signal_stop_minutes` | `obs.bitrate_kbps`, `obs.restart_hours`, `obs.no_signal_stop_minutes` |
| `llm_voice` (old boolean) | `llm.voice.enabled` |
| `tts_voice`, `tts_speaker`, `tts_speed`, `tts_loudness`, `tts_stream_volume` | `llm.voice.name`, `.speaker`, `.speed`, `.loudness`, `.stream_volume` |
| Remaining `tts_*` fields | Corresponding `llm.voice.*` fields, preserving unknown/obsolete values without adding behavior |
| Remaining `<section>_*` keys | `<section>.*`, with the prefix removed |

The final rule applies to the named top-level sections, including `obs`,
`twitch`, `llm`, `cynx`, and `webrtc`. All other unknown keys retain their
names and values. Python callers can use `canonical_key(key)` and
`LEGACY_ALIASES` from `cynthia.utils.config`; these rules do not depend on
the defaults. `Config(partial_settings)` does not add defaults; only the
loader fills missing settings. `Config.dict()` returns the canonical deep
copy. For compatibility, `Config.get("webrtc")` still reads the old boolean;
use `get("webrtc.enabled")` or the canonical snapshot for new code.
`Config.set(path, value)` replaces that value, including a whole mapping:
setting `twitch.categories` to `{}` clears existing categories.
`Config.update(patch)` recursively merges patches and preserves omitted keys.
For full IPC snapshots, `Config.replace(snapshot)` normalizes and replaces all
settings in the existing Config object, so deletions propagate to helpers that
hold that object. It adds no defaults and notifies changed top-level keys only.

## General and host settings

| Key | Default | Description |
| --- | --- | --- |
| `main.debug` | `false` | Debug configuration flag. |
| `bot.silent` | `false` | Send ordinary Discord responses silently where supported; alerts remain visible. |
| `bot.owner` | unset | Discord user ID used for owner checks and notifications. Set this in `config.yaml`. |
| `bot.drive_path` | unset | Directory for persistent state. `DRIVE_PATH` in `.env` overrides it; `null` disables drive-backed features. |
| `bot.status_services` | `[cynthia.service]` | systemd units checked by owner `/status`. |
| `nxbt.encounter_reset` | `true` | Restart the looping hunt macro five seconds after an encounter unless a shiny stop has fired. |
| `nxbt.failsafe_macros` | `[screen_record]` | Fallback macros when the hunt macro gets lost. |
| `obs.scene` | `Cynthia` | Name of the OBS scene managed by the bot. |
| `obs.layout_file` | `obs_layout.yaml` | OBS browser-source and media layout description. Copy `obs_layout.example.yaml` before customizing it. |

`/status` also pings hosts from `STATUS_HOSTS` in `.env`; if unset, it checks
`discord.com`, `github.com`, and `google.com`. The command's service checks
require `systemctl` and a compatible host environment.

Add the Pi's actual hostname to `STATUS_HOSTS` for reachability checks,
while retaining any existing hosts. For this deployment, static-site health is
checked through `nginx.service` in `bot.status_services`; nginx serves the static
site independently, so no separate website service unit is needed. Retain
existing service entries when adding `nginx.service`.

## Wired controller discovery

These settings are used by Cynthia's CyNX daemon; ports must match the
companion service configuration. See [CyNX](cynx.md) for network,
authentication, and recovery details.

| Key | Default | Description |
| --- | --- | --- |
| `cynx.enabled` | `true` | Enable automatic Pi discovery and status monitoring. |
| `cynx.auto_connect` | `true` | Connect USB automatically at startup. Set `false` to require manual connect; discovery/status remain available. |
| `cynx.command_port` | `3140` | TCP command/heartbeat port and UDP discovery port. |
| `cynx.macro_port` | `3141` | TCP macro-step channel. |
| `cynx.heartbeat_interval` | `1.0` | Delay between status heartbeats. Keep below the service heartbeat timeout. |
| `cynx.discovery_timeout` | `1.0` | Wait interval for a discovery response, in seconds. |
| `cynx.discovery_interval` | `2.0` | Delay between discovery attempts, in seconds. |

The optional `CYNX_PASSPHRASE` is an environment variable, not a YAML key.
Configure it in both working-directory `.env` files; a blank value on both
ends disables authentication. It must not be stored on the drive.

## Capture, web, and OBS video

| Key | Default | Description |
| --- | --- | --- |
| `obsfeed.enabled` | `true` | Send an OBS video feed while OBS is running. Use `"always"` to send continuously or `false` to disable. |
| `obsfeed.port` | `5000` | Local UDP port receiving OBS's MPEG-TS feed. |
| `obsfeed.bitrate` | `50M` | FFmpeg H.264 bitrate for the OBS feed. |
| `obsfeed.fps`, `obsfeed.height` | `60`, `1080` | OBS output frame rate and height. Supported rates are 15, 24, 30, and 60 fps; heights are 480, 720, and 1080. |
| `cystream.fps`, `cystream.height` | `30`, `720` | Browser stream frame rate and height. CV remains capped at 30 fps. |
| `webrtc.enabled` | `true` | Enable WebRTC output when MediaMTX is available; the page falls back to MJPEG. |
| `webrtc.port` | `8889` | WebRTC web/signaling port. |
| `webrtc.media_port` | `8189` | WebRTC media port; forward TCP and UDP for off-LAN viewers. |
| `webrtc.api_port` | `9997` | MediaMTX API port used by the local service. |
| `webrtc.ingest_port` | `5100` | Local ingest port used by the stream pipeline. |
| `webrtc.bitrate` | `8M` | WebRTC encoder bitrate. |
| `webrtc.hosts` | `[]` | Public hostname/IP values advertised to remote viewers. |
| `cystream.delay_ms` | `1000` | Browser-video holdback used to smooth the video/audio path. |

For OBS timing:

| Key | Default | Description |
| --- | --- | --- |
| `obs.auto_sync` | `true` | Measure OBS video age and adjust overlay timing when frame matches are reliable. |
| `obsfeed.delay_ms` | `1000` | Fixed holdback applied to OBS audio/video. |
| `obs.overlay_lag_ms` | `1700` | Additional fallback delay for OBS input and scene overlays. |

OBS sync adjusts overlay timing, not OBS's internal video buffer. See
[streaming](streaming.md#feed-recovery-and-overlay-timing) for automatic
measurement, fallback behavior, and troubleshooting.

## Twitch safeguards and metadata

The stream key, channel name, and Twitch application credentials are
environment variables; see [getting started](getting-started.md#environment-variables).
The following YAML keys control behavior:

| Key | Default | Description |
| --- | --- | --- |
| `obs.bitrate_kbps` | `6000` | Twitch OBS output bitrate, in kilobits per second. |
| `obs.restart_hours` | `24` | Stop and restart long streams before Twitch's broadcast limit; `0` disables. |
| `obs.no_signal_stop_minutes` | `10` | Stop the broadcast after capture remains on the no-signal screen this long; `0` disables. |
| `uvc.freeze_seconds` | `120` | Reset a capture card whose image remains frozen while frames continue; `0` disables. Repeated failed recovery attempts wait longer. |
| `twitch.reboot_message` | Fixed message | Chat message sent during `/restart` and `/reboot` if streaming; empty disables it. |
| `twitch.goodbye_message` | Fixed message | Message sent on `/shutdown` before ending the stream; empty skips the message. |
| `twitch.auto_clip` | `true` | Create a clip when the shiny stop fires; requires Twitch authorization. |
| `twitch.clip_delay_seconds` | `10` | Delay after the event reaches the delayed OBS overlay before requesting a clip. |
| `twitch.auto_info` | `true` | Set channel title/category from a stable, recognized game and hunt after authorization. |
| `twitch.info_confirm_seconds` | `60` | How long game/hunt state must remain stable before updating the channel. |
| `twitch.categories` | `{}` | Mapping from detected game title to a Twitch category name or ID. |
| `twitch.forward_chat` | `true` | DM viewer chat to the owner, live or offline. Toggle with owner-only `/twitch notifychat on:true` or `on:false`. |

See [streaming](streaming.md#twitch-authorization-metadata-and-clips) for
authorization, stored token files, title/category behavior, and clip scope.

## Local model and text-to-speech

The local model settings are listed in
[Local chat: configuration reference](local-chat.md#configuration-reference).
The important host settings are:

| Key | Default | Description |
| --- | --- | --- |
| `llm.url` | `http://127.0.0.1:11434` | Ollama server URL. |
| `llm.model` | `llama3.2:3b` | Model tag already available to Ollama. |
| `llm.voice.name` | `en_US-amy-medium` | Piper voice used by the OBS voice source. |
| `llm.voice.loudness` | `-20` | Normalized voice output level in dBFS. |
| `llm.voice.speaker`, `llm.voice.speed`, `llm.voice.stream_volume` | `null`, `1.0`, `1.0` | Speaker selection, speech speed, and OBS voice-source volume. |

## Editing and persistence

Owner-only `/cget`, `/cset`, and `/cappend` accept dotted paths, for example
`/cset key:obs.auto_sync value:false`. Values use safe YAML typing: `false`
is a boolean, `1000` is an integer, and `[cynthia, cynth]` is a list. Quote a
value to keep it a string. `/cappend` appends the parsed argument to an existing
list; `/cset force:true` allows creating a missing key.

Command responses are private and credential-like values are redacted.
Changes made in memory and through commands notify the configuration change
handler and are saved when the process exits. Commands distinguish the desired
configuration update from daemon acknowledgement, rejection, or unavailability.
An acknowledgement reports worker handling, not support for arbitrary unknown
keys. Recognized media settings can be applied by an internal worker restart;
some startup-only settings still require an explicit restart of Cynthia.
Restart Cynthia after editing the file or changing environment-only settings.
Back up `config.yaml` before broad changes. Keep secrets in `.env`, not in
YAML configuration or drive-backed state.

### Live snapshots versus startup settings

IPC workers receive configuration snapshots and run their configuration hooks.
Media workers can recycle their internal worker to apply recognized argument
changes without restarting unrelated capture or controller daemons:

| Canonical setting | Runtime handling |
| --- | --- |
| `cystream.fps`, `cystream.height` | Hot shared settings (`web_fps`, `web_height` internally). |
| `obsfeed.fps`, `obsfeed.height` | Hot shared settings (`obs_fps`, `obs_height` internally). |
| `uvc.freeze_seconds` | Read live by the manager's capture watchdog; no capture restart needed to change the threshold. |
| `obsfeed.enabled`, `obsfeed.port`, `obsfeed.bitrate`, `obsfeed.delay_ms` | Applied by `OBSFeedDaemon`'s configuration hook, recycling its worker when arguments change. Delay changes also recycle `CYStream` to refresh its overlay fallback. |
| `cystream.delay_ms` | Applied by bounded internal worker restarts in `CYStream` and `WebRTCDaemon`. |
| `webrtc.enabled`, `webrtc.port`, `webrtc.media_port`, `webrtc.api_port`, `webrtc.ingest_port`, `webrtc.bitrate`, `webrtc.hosts` | Applied by `WebRTCDaemon`'s configuration hook using a bounded internal worker restart when arguments change. |
| `cynx.enabled`, `cynx.command_port`, `cynx.macro_port`, `cynx.discovery_timeout`, `cynx.discovery_interval`, `cynx.heartbeat_interval` | Captured by `CyNXDaemon` at startup. |
| `cynx.auto_connect` | Seeds both CyNX connection intent and NXBT's automatic wired-connection policy at startup. |
| `nxbt.encounter_reset`, `nxbt.failsafe_macros` | Applied live to shared controller policy without restarting the controller or running macros; other NXBT settings remain restart-required. |
| `obs.overlay_lag_ms` | OBS receives the new setting; `CYStream` recycles its internal worker to refresh the overlay fallback. |

The four shared media settings accept the supported frame rates/resolutions
and may cause encoders to adapt their output modes. Other recognized media
argument changes can briefly interrupt the affected viewer/feed while its
worker restarts. A worker that cannot stop or restart within its deadline
fails closed and reports failure rather than falsely acknowledging the update.
Unrelated capture and running macros are not restarted by those media edits.
Apply any settings explicitly reported as restart-needed with a Cynthia
restart at a safe point.
An explicit CyNX worker restart reloads its recognized startup settings;
unknown fields remain pending rather than being claimed as applied.
An explicit NXBT worker restart pauses and disconnects the controller and
discards queued inputs. Do not use it as a transparent live update while a
macro is running. `cynx.auto_connect` remains a startup setting for both
controller workers.

For example, these media changes are handled by configuration hooks:

```yaml
obsfeed:
  enabled: always
  port: 5001
  bitrate: 35M
  delay_ms: 1500
webrtc:
  hosts: [viewer.example.com]
```

`cv` and `audio` currently have no default YAML knobs; arbitrary unknown
settings are preserved but are not guaranteed to be consumed, even after a
restart. Environment-only device/credential settings are unaffected by this
configuration migration and still require the appropriate service restart.
