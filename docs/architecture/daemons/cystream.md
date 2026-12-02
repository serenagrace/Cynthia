# Local stream and API daemon

**Source:** CyStream's `cystream/stream.py` — `CYStream`, `create_app`,
`JpegCache`; homepage routes are registered by `cystream/homepage.py`.

## Responsibility

CyStream registers its endpoints with Cynthia's shared FastAPI host, which
starts only when routes are requested and binds to loopback. It uses shared
video/audio rings to provide the browser viewer, MJPEG and audio streams,
overlay panes, and WebRTC signaling. CyAPI, CyCV, and cynthia-twitch provide
their optional APIs. CyStream serves its own viewer template; Cynthia also
bundles `cynthia/site/html/video_feed.html` and required frontend assets,
independently of the static `serenegrace.io` project. A reverse proxy is
required for public HTTP access.

This is not the static documentation site. Documentation is generated from
`docs/**` and served directly by nginx; see
[static site publishing](../../operations.md#publishing-the-documentation-site).

## Data flow and endpoints

The MJPEG encoder idles when there are no viewers and caches JPEGs by frame
hash and output height in a bounded LRU. Each viewer's video can be delayed by
`cystream.delay_ms`; a bounded history provides matching delayed inputs and scene
scores. Audio is encoded for each listener from `AudioRing` and catches up to
the live edge rather than replaying stale audio. WebRTC signaling is forwarded
to MediaMTX; the separate [`WebRTCDaemon`](webrtc.md) owns that process/feed.

Status endpoints consume the files written by `StatusCog`; other routes expose
viewer counts, input/scene overlays, stream/audio statistics, Twitch chat, and
StreamElements plain-text values when their providers are enabled. The narrow
homepage API in `cystream/homepage.py` returns only ribbon status and a no-store JPEG
thumbnail; it does not add a video viewer. Its status uses recent Twitch Helix
state published by `TwitchDaemon`, and its capture thumbnail is hidden when
frames are stale or the no-signal scene is detected.

## Operations and tests

Keep the API listener bound to loopback. It has no general authentication
layer; proxy only the needed endpoints and apply network/access controls.
Access logs go to the drive as `uvicorn_access.log.gz` when the drive exists.
The `mediamtx` process and WebRTC ports belong to `WebRTCDaemon`, not this
worker.

Private daemon IPC provides status, stream settings, configuration, and
bounded worker recovery. FPS and height are hot-applied; listener recovery is
supervised by the shared host without exposing daemon control through HTTP.

Route, viewer, status, and homepage behavior is covered by CyStream's
`tests/test_cystream_api.py`, `tests/test_homepage.py`, and
`tests/test_host_integration.py`. Preserve the route
contracts consumed by the static homepage, OBS overlay, StreamElements, and
`cyclient`.
