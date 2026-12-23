# Operations

Run one Cynthia instance per environment. Use [getting started](getting-started.md)
for installation and the [plugin catalog](plugins/README.md) for subsystem setup.

## Starting and stopping

Run from the application working directory. `bin/run.sh` adds elevated access
and a restart loop; the direct `env/bin/cynthia` entry point does neither.
Owner `/shutdown`, `/restart`, and `/reboot` coordinate cleanup.
Do not grant lifecycle or shell controls to untrusted users.

Updates take effect at startup. `bin/install.sh` refreshes core package metadata;
it does not replace code already loaded into a running process.

## Independent recovery Rowan

The OBS plugin supplies Rowan, supervised separately from the bot.
It can contain unhealthy output, stop OBS, and request bounded recovery.
It cannot guarantee recovery from a hung kernel or replace a verified hardware
watchdog.

### Installation and rollback

Follow [Rowan deployment](operations/rowan.md). Install matching bot/OBS/Rowan
units, preserve private recovery state, and run only one supervision scheme.
Stop broadcasts and services before migration or rollback.

## Legacy systemd and tmux example

`deploy/` contains older examples. Review accounts, paths, and privileges before
installing them; never run the tmux restart loop alongside Rowan's bot ownership.

## Publishing the documentation site

[serenegrace.io](https://github.com/serenagrace/serenegrace.io) owns the static
builder and nginx deployment. Cynthia owns Markdown in `docs/`.
Publishing generated docs requires neither a bot restart nor an nginx reload.
Do not overwrite unrelated homepage or deployment edits.

## Health and logs

Use `/status`, `/daemon status`, and `/cynx status`, plus `journalctl` for the
actual service unit. The drive holds `cynthia.log` when enabled.
IPC readiness is not proof of working hardware or external connectivity.
Plugin policies own recovery; the host enforces process/dependency limits.

## Hardware checks

| Component | Useful checks |
| --- | --- |
| Capture | `lsusb`, `v4l2-ctl --list-devices`, device/group permissions |
| Bluetooth | `bluetoothctl list`, `hciconfig`, competing adapter users |
| Wired Pi | `/cynx status`, Pi journal, data cable, power, USB enumeration |
| OBS | WebSocket reachability, output state, NVENC availability |

Review matching udev rules before installing them. Bluetooth compatibility
restarts can interrupt other peripherals.

## Privacy and security

Keep secrets private and gitignored in the working directory, not shared storage.
Restrict control listeners to a trusted LAN and proxy only intended web routes.
Back up configuration, permissions, plugin state, and application data together.
Use PostgreSQL-aware backups for [Canalave](plugins/cylibrarian.md).

## Common failures

Missing commands usually mean plugin load/sync failure, `allowed_commands`, or
Discord/runtime permission checks. Missing video usually means device access,
capture mode, cabling, or encoder support. Resolve those layers before restarting
unrelated services. See [hunting](shiny-hunting.md) and [streaming](streaming.md).
