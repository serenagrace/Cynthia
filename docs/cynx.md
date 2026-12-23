# Wired Switch control with CyNX

[CyNX](plugins/cynx.md) is the bot plugin;
[CyNX Wired](plugins/cynx-wired.md) is the separate USB-controller Pi service.
This page covers their shared contract.

## Architecture

Cynthia expands macros; the Pi executes one timed step at a time.
TCP 3140 carries commands/heartbeats, TCP 3141 carries steps, and UDP 3140
provides same-broadcast-domain discovery.

## Prepare the Pi

Use a device-mode USB port, data cable, and adequate power.
Follow the wired service's [installation guide](https://github.com/serenagrace/cynx-wired/blob/master/docs/installation.md).
The Pi needs Python 3.13+, unlike the bot's Python 3.11.

## Configure Cynthia

Match `cynx.command_port`, `cynx.macro_port`, and `CYNX_PASSPHRASE` on both ends.
Keep passphrases in private `.env` files and listeners on a trusted LAN.
Authentication is not encryption. Restart after port/credential changes.

## Automatic connection and menu setup

`cynx.auto_connect` controls startup USB binding; discovery/status remain
available when false. Fresh, confident CyCV matches can assist controller setup;
uncertain scenes do not trigger setup inputs.

## Commands

`/connect` prefers a discovered Pi but retains active Bluetooth.
`/cynx connect` and `/nxbt connect` explicitly choose a transport.
Switching transports stops playback first.
`/stop` cancels work; `/pause` does not disconnect.

## Acknowledgments and recovery

Accepted/completed IDs prevent replay of known completed steps within a session.
Completion confirms USB reports, not a game action. Interrupted steps, restarts,
and power loss cannot provide exactly-once physical effects.
Expired reconnect grace triggers cleanup and detach; fallback still needs working
Bluetooth and the right console state.

## Logging and owner alerts

The Pi journal and `logs/cynx.log` remain available without Cynthia.
Owner alerts are bounded and deduplicated, not a complete error history.

## Troubleshooting

Check `/cynx status`, matching ports/passphrases, LAN firewall rules, Pi journal,
USB enumeration, cable/power, and the Switch's Change Grip/Order screen.
Keep the console awake; USB wake from sleep is unsupported.
