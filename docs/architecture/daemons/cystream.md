# Local stream and API

[CyStream](../../plugins/cystream.md) owns viewer/media routes.
[CyAPI](../../plugins/cyapi.md) hosts shared localhost listeners.
The worker class remains `CYStream`; its display label is `CyStream`.

## Data flow and endpoints

Capture rings feed bounded JPEG/audio histories. The viewer supports MJPEG
and optional MediaMTX/WebRTC. Other plugins supply inputs, scenes, and chat.
Homepage APIs publish narrow status and a no-store thumbnail.

This is separate from static documentation: nginx serves generated Markdown
without a running bot. See [publishing](../../operations.md#publishing-the-documentation-site).

## Operations and tests

Keep listeners on localhost and proxy only intended routes.
Control/recovery remains private IPC, not an HTTP controller interface.
CyStream's route, viewer, and host-integration tests cover consumers and lifecycle;
the website tests cover its independent static pages.
