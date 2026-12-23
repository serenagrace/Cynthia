# CyStream

Local MJPEG/WebRTC capture viewer. Requires CyCapture and CyAPI; scene/input/chat
features use their respective optional plugins.

## Install

Use Cynthia 2.1+ and Python 3.11. Install FFmpeg and add
`serenagrace/cystream` to `plugins.toml`. Dependencies resolve automatically.
Configure capture and `cyapi.ports`, then restart through the non-root environment.

`/video_feed` serves the viewer. Keep the listener local and use a secured
reverse proxy for intended remote viewers.

## WebRTC

Install the matching [MediaMTX Linux executable](https://github.com/bluenviron/mediamtx/releases)
on `PATH`. Encoding needs an NVIDIA driver and FFmpeg with `h264_nvenc`.
CyStream starts MediaMTX; do not run a competing service.
Without it, MJPEG remains available.

Remote WebRTC needs correct `webrtc.hosts`, signaling proxying, and the configured
media port over TCP/UDP. Public host advertisement is not firewall configuration.

## Timing and optional features

`cystream.fps`, `height`, and `delay_ms` configure browser output.
CV remains capped separately at 30 fps.
CyCV supplies scenes/hunt data, CyNX supplies inputs, and Twitch supplies chat.
OBS has a separate feed and overlay timing.

The homepage ribbon APIs are narrow status/thumbnail endpoints. Static
documentation is served independently by nginx, not this plugin.

[Source](https://github.com/serenagrace/cystream) · [Streaming workflow](../streaming.md) · [Catalog](README.md)
