# OBS control daemon

**Source:** cynthia-obs's `cynthia_obs/` — `OBSDaemon`, control and layout helpers.

## Responsibility and state

`OBSDaemon` polls OBS state on a two-second cadence and publishes whether OBS is
active through the shared daemon state. That signal coordinates video-feed
work and the [OBS feed daemon](obsfeed.md). The daemon also applies
configured scene/layout behavior, manages stream safeguards, and handles
long-running broadcasts and no-signal conditions.

The daemon coordinates OBS output lifecycle rather than encoding video
itself. Actual capture and FFmpeg output belong to the daemon layer; media
metadata and confirmed Twitch game/hunt values belong to
[`TwitchDaemon`](twitch.md).

## Extension and tests

Keep websocket polling, state transitions, and safeguards in this process; keep
encoding/process supervision in daemons. New safeguards must be idempotent
across repeated polls and tolerate OBS being absent or disconnected. Use
the cynthia-obs test suite for OBS and feed behavior,
and see the [streaming guide](../../streaming.md) for user configuration.
