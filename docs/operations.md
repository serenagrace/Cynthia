# Operations

This guide covers routine operation of a running bot. See
[getting started](getting-started.md) for installing dependencies and creating
runtime files, and [streaming](streaming.md) for OBS-specific setup.

## Starting and stopping

Run Cynthia from the repository root so it finds `.env`, `config.yaml`, and
`perms.yaml`:

```bash
bin/run.sh --config config.yaml --perms perms.yaml
```

The wrapper starts `env/bin/cynthia` with `sudo` and restarts the process for
most nonzero exit statuses. Exit statuses 0 and 1 stop the loop. Its `-v`
option prints macro steps in the terminal; the full log is written to the
drive when logging is enabled.

Use `/shutdown` to stop the bot cleanly. The bot saves configuration and
permissions on exit and stops its managed daemons. `/restart` exits through
the wrapper so the bot can start again. `/reboot` waits for Cynthia cleanup
before requesting a host reboot by default. Set `graceful: false` to request
the OS reboot without waiting for Cynthia cleanup.
These lifecycle commands are privileged and some control commands are only
available in owner DMs. Check Discord command access and bot permissions before
relying on them.

`bin/install.sh` refreshes installed package metadata after a version change
without changing dependencies. Restart the running process after installing:
daemons and code already in memory do not change merely because files on disk
were updated. `/about` and OBS version watermark use startup version
information. The version display marks an unreleased checkout with `-alpha`
when Cynthia source/package files are modified or the checkout is not on
`origin/master`; this is evaluated at startup against the local ref, so fetch
the upstream branch before using it as a release check.

## Independent recovery Rowan

The cynthia-obs plugin provides the optional, separately supervised Rowan.
It watches the
bot's event-loop heartbeat and capture progress, controls OBS directly, and
holds lifecycle and stream-recovery intent in a private local state directory.
It does not use Cynthia's manager or media-ring locks. Its systemd unit is
separate from both the bot and OBS, so a bot restart does not itself stop OBS.

The Rowan allows 300 seconds for cleanup before terminating a stuck bot.
After bounded local recovery attempts fail, it requests at most one automatic
host reboot per hour; the limit is persisted across boots. An explicitly
requested graceful reboot is handed to the Rowan before cleanup, followed
by a normal reboot and a forced attempt if normal reboot stalls. A non-graceful
reboot skips waiting for Cynthia cleanup but still requests a normal OS reboot;
the Rowan does not escalate that request to a forced reboot. Forced recovery
can lose unsaved data. A completely hung kernel or a shutdown that has already
killed the Rowan cannot be guaranteed to recover without a working hardware
watchdog. Check the host's watchdog configuration independently; merely
having `/dev/watchdog0` does not prove that it works.

When live capture is unhealthy or its health is unknown, the Rowan allows
ten seconds for recovery, switches OBS to a self-contained BRB scene, and
silences audio.
After five minutes on BRB it stops the stream. If OBS cannot be controlled,
the dedicated OBS service is stopped as a last resort. Following a reboot,
only a confirmed prior live intent may resume, initially on BRB; an intentional
shutdown or stream stop must not resume automatically. OBS and its WebSocket
must be on the local host, and OBS must not be configured to start streaming
automatically on launch. Scene and mute recovery is conservative when the
Rowan detects missing events or an intervention. OBS does not identify who
caused an event: an operator action that exactly races a matching Rowan
change can be mistaken for the Rowan's own action and overwritten during
automatic restoration. Live output is rechecked before a managed reboot (or
before emergency OBS containment); if it cannot be confirmed, automatic
resume is disabled. Stream status is observed rather than transactional, so an
external stop racing that last check and the host failure could be missed.

### Installation and rollback

The Cynthia and cynthia-obs repositories include four **sample** units:
`cynthia-rowan.service`, `cynthia-rowan-failed.service`,
`cynthia-bot.service`, and cynthia-obs's `deploy/cynthia-obs.service`. Installing
them is an operator action; updating a plugin does not replace an installed unit.
The Rowan and failed-Rowan units are owned by cynthia-obs; the bot unit
is owned by Cynthia. Rowan code is included in the cynthia-obs Python
package and runs independently of the bot. The plugin manager copies the
sample units from the plugin checkout, not from its wheel.
Plan a broadcast outage, back up the existing unit and configuration, and
review the paths in each file. Set `User=` in the OBS unit to the account that
owns the OBS profile and scene collection. The Rowan and bot run as root;
the OBS account still needs the headless-display permissions described below.
Keep `.env` and all credentials in the working directory, never on the drive.
Set `CYNTHIA_ROWAN_SOCKET=/run/cynthia-rowan/rowan.sock` in the bot service
environment so it connects to Rowan's local socket.
Before restarting an existing OBS unit, install the updated Cynthia and
cynthia-obs plugin. On startup, the plugin manager copies the OBS launcher and
deployment files into the working directory. Existing files are never
overwritten unless they are unchanged managed copies; check the logs for
conflicts and review any retained older files. The sample unit uses
`/srv/usr/cynthia/bin/obs.sh`; adjust its paths if your installation differs.

Stop the old tmux-based unit and verify that its bot and OBS processes have
exited before enabling these units: running both supervision schemes would
create competing owners. Install all four reviewed files into
`/etc/systemd/system/`, run `sudo systemctl daemon-reload`, then enable and
start `cynthia-obs.service` and `cynthia-rowan.service`. The Rowan starts
`cynthia-bot.service`; do not separately enable an automatic bot restart loop.
If systemd exhausts Rowan restarts, the failed-Rowan unit stops the
dedicated OBS service and requests an automatic reboot under the same persistent
hourly limit. During the cooldown, OBS remains stopped and operator
intervention may be needed. If the persistent state is unreadable, the
fallback requests an OBS stop but does not bypass the reboot limit.
An intentional stop of the Rowan is not a failure: stop the broadcast
and OBS first.

Check `sudo systemctl status cynthia-rowan cynthia-bot cynthia-obs` and
`sudo /srv/usr/cynthia/env/bin/python -m cynthia_obs.rowan.ctl status`.
After an intentional `/shutdown`, use
`sudo /srv/usr/cynthia/env/bin/python -m cynthia_obs.rowan.ctl start`
to permit the bot to start again. The Rowan state lives under
`/var/lib/cynthia-rowan/`, outside the drive; do not delete or edit it to
bypass the reboot limit.

If the failure helper stopped OBS and the host did not reboot, resolve the
Rowan failure and confirm it is healthy before manually starting
`cynthia-obs.service`. The Rowan does not restart the OBS unit after
containment.

To roll back, first stop the broadcast, then stop the Rowan-managed bot,
OBS, and Rowan. Disable the two enabled Rowan units and restore the
previously backed-up tmux service or matching OBS unit and checkout. For an
older deployment, restore its matching package, core checkout and unit files
together. Start only one supervision scheme. Retain the Rowan state and
configuration backups; do not reset them as part of rollback. Removing cynthia-obs from
`plugins.toml` removes unchanged managed deployment files on the next startup,
but does not disable or remove an installed systemd unit; stop and manage that
unit separately before removing the plugin.

For an existing Guardian installation, plan a broadcast outage and stop OBS,
the bot, and Guardian before changing versions. Install the matching Rowan-capable
core and plugin together. Guardian module and class names and
`CYNTHIA_GUARDIAN_SOCKET` are no longer supported. Replace the old bot unit's
environment and ordering, and install both Rowan units; disable the old
`cynthia-guardian` and `cynthia-guardian-failed` units. The socket moves from
`/run/cynthia-guardian/guardian.sock` to `/run/cynthia-rowan/rowan.sock`.
While all supervisors are stopped, migrate
`/var/lib/cynthia-guardian/state.json` to
`/var/lib/cynthia-rowan/state.json`, retaining its private ownership,
permissions, and reboot cooldown. The lock name also changes, so do not run
old and new supervisors concurrently. OBS's automatically managed BRB scene
and sources use new Rowan names; resolve any pending BRB recovery before
upgrading and review the scene collection after the upgrade. Plugin deployment
copying does not overwrite locally
modified files or installed systemd units: inspect conflicts and replace both
units explicitly as an operator, then reload systemd. Test the failure unit
and monitoring procedure in a controlled environment before relying on them.

## Legacy systemd and tmux example

`deploy/` provides sample systemd and tmux files. The service starts the bot in
tmux and opens a second window for headless OBS:

| File | Destination | Purpose |
| --- | --- | --- |
| `deploy/cynthia.service` | `/etc/systemd/system/` | Starts the configured systemd service. Set its `User=`. |
| `deploy/cynthia.sh` | `/usr/local/bin/` | Creates the tmux session and selects the checkout via `CYNTHIA_DIR`. |
| `deploy/99-elgato-capture.rules` | `/etc/udev/rules.d/` | Optional capture-card access rule. |

Review and edit the examples for the actual service account and checkout path
before installing them. A typical setup is:

```bash
sudo cp deploy/cynthia.service /etc/systemd/system/
sudo install -m 755 deploy/cynthia.sh /usr/local/bin/cynthia.sh
sudo systemctl daemon-reload
sudo systemctl enable --now cynthia.service
tmux attach -t cynthia
```

`tmux` is optional if you run the bot another way. The sample script uses
`bin/obs.sh`, installed by the cynthia-obs plugin. Install the plugin first.
Its NVIDIA Xorg path requires the installed headless configuration and
noninteractive `sudo`, and it falls back to Xvfb/software rendering.

## Publishing the documentation site

The homepage and documentation builder belong to the separate
`serenegrace.io` project. Cynthia owns the Markdown source in `docs/**`, but
its FastAPI service does not render or host the documentation. The website
project owns the builder, assets, renderer dependency, tests, and deployment
configuration.

```bash
cd /srv/usr/serenegrace.io
```

Build the homepage and documentation from the website checkout, pointing the
builder at the Cynthia checkout. This example reuses Cynthia's Python
environment; substitute the checkout paths as appropriate on another host:

```bash
/srv/usr/cynthia/env/bin/python tools/build_site.py \
  --cynthia-root /srv/usr/cynthia \
  --output build/site
```

The builder reads Cynthia's `docs/**` plus the website project's static
assets, then emits extensionless documentation URLs such as
`/docs/cynthia/getting-started/`. Install the Markdown renderer dependency in
the website project's environment from its `requirements.txt`; it is not a
Cynthia package extra. Treat `build/site` as disposable generated output, not
as the documentation source or a directory to commit. Rebuilds clean only a
marked generated-output directory; do not use an output path that contains
source files or other data. Review the generated site before publishing it.

The static build does not contain Cynthia's `/video_feed` viewer. That page
and its required frontend assets remain part of Cynthia, with
`cynthia/site/html/video_feed.html` as the canonical template; the route is
served by the bot's FastAPI service and needs its own reverse-proxy routing if
made public.

The web root is `/var/www/serenegrace.io`. The public homepage is `/`, and the
documentation is served at
[`https://serenegrace.io/docs/cynthia/`](https://serenegrace.io/docs/cynthia/).
Nginx serves the homepage, `/assets/`, and documentation files directly.
`/docs/cynthia` redirects to `/docs/cynthia/`. Publish the generated output to
the configured web root using the website project's approved deployment
process. Keep the bot's local port-8000 APIs and the static homepage/docs
deployment independent.

For the current deployment, nginx is enabled and active and its configured
document root persists. Nginx serves the static homepage and docs directly;
no separate website app daemon or running Cynthia bot is needed to serve those
files. The homepage's optional live ribbon API is a separate integration. No
host reboot was performed for the static-site deployment.

## Health and logs

- Owner `/status` checks the configured `bot.status_services`, configured
  `STATUS_HOSTS` (or its default hosts), and drive availability.
- `/cynx status` checks the companion Pi separately; see
  [CyNX diagnostics](cynx.md#troubleshooting).
- `systemctl status cynthia.service` shows service state.
- `journalctl -u cynthia.service -n 100 --no-pager` shows service output.
- `tmux attach -t cynthia` shows the sample deployment's windows.
- The drive's `cynthia.log` and rotated siblings include detailed process logs
  and, when verbose logging is enabled, macro steps.

The manager monitors daemon health, restarts selected capture/CV processes
after exits or stalls, and detects an unchanged capture image while frames
continue arriving. It resets the capture daemon, which uses `usbreset` when
`ELGATO_USB_ID` is configured. Repeated recovery failures increase the delay
between attempts and notify the owner. The UVC capture daemon and computer
vision daemon have separate liveness checks.

## Hardware checks

| Component | Check |
| --- | --- |
| Bluetooth adapter | `bluetoothctl list`, `hciconfig` |
| Capture card | `lsusb`, `v4l2-ctl --list-devices` |
| User groups | `id` |
| Pi controller | `/cynx status` |

The capture card normally appears as `/dev/video*`. For the listed Elgato
capture devices, `deploy/99-elgato-capture.rules` grants the `plugdev` group
access. Install it only after confirming the hardware IDs it covers; reload
udev rules and re-login after changing group membership. `ELGATO_USB_ID` is
the `vendor:product` pair shown by `lsusb`, not a GUID.

```bash
sudo cp deploy/99-elgato-capture.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo udevadm trigger
```

Add the service user to the required groups for the host setup (commonly
`video`, `plugdev`, and `bluetooth`) and log in again so the group change takes
effect. At startup, Cynthia runs `usbreset` for the configured
`ELGATO_USB_ID`; leave it empty to skip reset.

NXBT writes a runtime systemd drop-in at
`/run/systemd/system/bluetooth.service.d/nxbt.conf` to run `bluetoothd` with
compatibility options, then restarts Bluetooth. This may disconnect other
Bluetooth devices while the bot runs. The drop-in is under `/run`; the stock
`/etc/bluetooth` files are not changed permanently.

## Privacy and security

- Keep `.env`, Twitch token files, YouTube cookies, and any shared controller
  passphrase in the working directory with restrictive file permissions.
- Do not upload secrets to the drive. The drive is for application state, not
  credentials.
- Keep the control host and companion Pi on a trusted LAN. Do not expose
  CyNX command or macro listeners to the Internet; its optional passphrase is
  not encryption.
- `bin/run.sh` runs as root through `sudo` for NXBT. Treat shell commands and
  host lifecycle controls as privileged capabilities, and grant command
  permissions only to trusted users.
- The local API and video viewer should be published only behind an
  appropriately configured reverse proxy and network policy. Review the
  [API guide](development.md#http-api-and-streamelements) before exposing it.

## Common failures

| Symptom | Checks |
| --- | --- |
| Bot exits at startup | Confirm `.env`, `config.yaml`, and `perms.yaml` exist; check the Python version and service log. |
| Slash command missing | Check startup sync logs, guild `allowed_commands`, Discord permissions, and any command-specific privilege check. |
| Macros are not saved | Check that `bot.drive_path` or `DRIVE_PATH` points to a writable directory and the drive is enabled. |
| Bluetooth does not pair | Open Change Grip/Order on the Switch, check adapter state and other Bluetooth users, and consult the [NXBT fork](https://github.com/serenagrace/nxbt). |
| No capture video | Check the device with `v4l2-ctl`, user access, cables, and the UVC daemon log. |
| OBS feed is absent | Confirm OBS is open (unless `obsfeed.enabled: always`), the configured UDP port matches, and the host has an NVIDIA GPU and `ffmpeg` with `h264_nvenc`. |
| Music cannot play | Check CyDJ is installed, the bot is in the caller's voice channel, the command is enabled, and FFmpeg/Opus are installed. |

For Switch and macro behavior see [Switch control](switch-control.md); for
stream output see [Video, OBS, and Twitch](streaming.md).
