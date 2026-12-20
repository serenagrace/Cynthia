# Rowan recovery

Rowan belongs to [Cynthia OBS](../plugins/cynthia-obs.md), but runs independently
of the bot. Treat its sample units as one reviewed deployment, not an automatic
plugin installation.

## Deploy

Schedule a broadcast outage and back up units, profiles, configuration, and
private state. Install matching versions before starting services.

| Unit | Owner / role |
| --- | --- |
| `cynthia-bot.service` | Core; bot process |
| `cynthia-obs.service` | OBS plugin; dedicated OBS process |
| `cynthia-rowan.service` | OBS plugin; supervisor |
| `cynthia-rowan-failed.service` | OBS plugin; emergency containment |

Review `User=`, paths, permissions, watchdog setup, and the OBS profile.
Set the bot's `CYNTHIA_ROWAN_SOCKET=/run/cynthia-rowan/rowan.sock`.
Install the reviewed units together and reload systemd during maintenance.
Rowan starts the bot; do not enable a competing bot restart loop or unmanaged OBS.
OBS must not start streaming automatically on launch.

## Recovery behavior

Rowan watches bot/capture health independently of manager/media locks.
Unhealthy or unknown capture gets ten seconds to recover, then BRB with muted
audio; after five minutes it stops the stream. Failed OBS control can stop the
dedicated service.

Bot cleanup has a 300-second window. Escalation may request at most one automatic
host reboot per hour, persisted across boots. Forced recovery risks unsaved data.
Only confirmed prior live intent can resume after reboot, initially on BRB.
Intentional shutdown or stream stop must not resume automatically.

## Operate

Inspect `systemctl status cynthia-rowan cynthia-bot cynthia-obs` and
`python -m cynthia_obs.rowan.ctl status` using the installed service environment.
After intentional shutdown, `rowan.ctl start` permits the bot to start again.
Resolve containment failures before manually restarting OBS.

The private state is under `/var/lib/cynthia-rowan/`; do not reset its cooldown.
During migration from Guardian, stop both schemes and preserve its state,
ownership, and cooldown at the new path. Replace both supervisor units and the
socket setting together.

## Limits and rollback

Unknown output state disables automatic resume. OBS events do not identify their
actor; an operator action racing recovery can be misattributed. A hung kernel
still requires a working hardware watchdog.

For rollback, stop the broadcast and all supervised processes, restore matching
units/packages/core and configuration, and keep recovery state. Removing the
plugin does not remove installed systemd units.
