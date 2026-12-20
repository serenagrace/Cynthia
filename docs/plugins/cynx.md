# CyNX

Switch control, macro expansion, and playback. Bluetooth uses NXBT;
wired input uses the separate [CyNX Wired](cynx-wired.md) Pi service.

## Install

Use Cynthia 2.1+ and Python 3.11. NXBT dependencies need
`libdbus-1-dev libglib2.0-dev pkg-config` on Debian/Ubuntu, or
`dbus glib2 pkgconf` on Arch.
Bluetooth also needs BlueZ and `hciconfig`, `hcitool`, `sdptool`;
Arch supplies compatibility tools in `bluez-deprecated-tools`.

Add `serenagrace/cynx` to `plugins.toml` and restart through Cynthia's non-root
environment. Bluetooth operation still needs elevated host access.
Keep existing `nxbt`/`cynx` settings and command permissions.

## Connect and automate

Open Change Grip/Order before connecting.
`/connect` prefers a discovered Pi but retains active Bluetooth.
`/nxbt connect` and `/cynx connect` explicitly select a transport.
Switching transports stops playback first.

Define/queue macros using [macro syntax](../switch-control.md).
`/stop` cancels work; `/pause` does not disconnect.
[CyCV](cycv.md) is optional for manual control but required for
[supported shiny hunts](../shiny-hunting.md).

## Wired and overlays

Match wired ports and private `CYNX_PASSPHRASE` on both hosts.
Keep listeners on a trusted LAN; authentication is not encryption.
See [wired setup/recovery](../cynx.md).

CyAPI enables `/api/inputs` and `/pane/inputs`.
`cynx.api_enabled` and `cynx.overlay_enabled` control them; CyCapture supplies
timing for delayed video/input presentation.

[Source](https://github.com/serenagrace/cynx) · [Catalog](README.md)
