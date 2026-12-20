# Cynthia OBS

OBS output control, capture feeds, layouts, and independent Rowan recovery.
Requires CyCapture.

## Install

Use compatible Cynthia 2.x and Python 3.11. Install OBS 28+, FFmpeg, and
OBS Browser Source support for panes. The capture feed requires NVIDIA/NVENC.
Headless operation needs Xvfb or the reviewed NVIDIA Xorg setup.

Add `serenagrace/cynthia-obs` to `plugins.toml` and restart through the non-root
environment. Configure `obs`/`obsfeed` and private
`OBS_WS_HOST`, `OBS_WS_PORT`, `OBS_WS_PASSWORD`.

## Feed and layout

Import the plugin's `deploy/obs/Cynthia.json`, or configure an MPEG-TS Media
Source for the matching `obsfeed.port` (default localhost UDP 5000).
Customize the plugin's layout example, not core defaults.
`/obs` controls output/layout; browser streaming is [CyStream](cystream.md).
Measured overlay sync adjusts overlay timing, not OBS's video buffer.

## Process and recovery

Review `deploy/` units and `bin/obs.sh` before installing services.
`/obs process` refuses closing while streaming/recording or when output state
is unknown. Never run unmanaged OBS alongside the dedicated service.

[Rowan](../operations/rowan.md) needs matching bot/OBS/supervisor/failure units,
private state, and a single supervision scheme. It is not installed or activated
just by loading the plugin.

## Upgrade/removal

Preserve profiles, scene collections, edited deployment files, and recovery state.
Stop/reconfigure services before removing their package. Plugin management does
not remove installed systemd units. Recovery cannot guarantee a hung-kernel fix.

[Source](https://github.com/serenagrace/cynthia-obs) · [Streaming](../streaming.md) · [Catalog](README.md)
