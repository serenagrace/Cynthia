# Plugins

Cynthia can install trusted external Python plugins and load their applications,
daemons, Discord cogs, and web routes. Capture, streaming, OBS, Twitch, CV,
API, Discord member screening, music, and the LLM are supplied by optional plugins.
The official plugins require Cynthia 1.11.0 or newer; older Cynthia versions do
not support the plugin system. CyLLM needs the Cynthia 2.0.0 build with external
LLM support.

## Upgrading from a bundled release

Stop Cynthia before upgrading its environment to 1.11.0. Add the plugins and
their required dependencies to `plugins.toml` before restarting: features
formerly provided by bundled media, controller, music, LLM, or moderation modules are
disabled until their plugins are enabled. Existing configuration, permissions,
and drive data are retained; keep credentials in the working-directory `.env`.
Install plugins as the non-root environment owner.

For rollback, stop Cynthia and restore the earlier Cynthia environment and its
matching configuration backup; the earlier version does not load plugins.

## Trust and installation

Plugins are **not sandboxed**. Their build backends, Python dependencies, imports,
commands, and workers execute arbitrary code with Cynthia's permissions. Only
list repositories you trust. GitHub hosting and manifest validation do not make
a plugin safe.

Run initial installation and approved-update installation as the non-root owner
of Cynthia's Python 3.11 virtual environment. The installer refuses root and
system-Python installations. An already installed plugin can load without running
pip, but running Cynthia as root gives every loaded plugin root permissions.

Copy `examples/plugins.example.toml` to `plugins.toml` in Cynthia's working directory:

```toml
[[plugins]]
name = "example"
repository = "https://github.com/your-account/cynthia-example"
ref = "main"
```

To enable CyMod, add:

```toml
[[plugins]]
name = "cymod"
repository = "https://github.com/serenagrace/cymod.git"
```

Removing the entry disables its commands and member screening.

To enable CyDJ's music commands, add:

```toml
[[plugins]]
name = "cydj"
repository = "https://github.com/serenagrace/cydj.git"
```

CyDJ requires system FFmpeg and Opus for Discord voice. Its existing
`music_pins.json` data remains on the drive.

For controller and media features, explicitly list each required plugin:

| Plugin | Repository | Required plugins | Provides |
| --- | --- | --- | --- |
| CyNX | `https://github.com/serenagrace/cynx.git` | None | Switch controller, macros, and optional CyCV integration |
| CyCapture | `https://github.com/serenagrace/cycapture.git` | None | Capture video/audio and shared rings |
| CyStream | `https://github.com/serenagrace/cystream.git` | CyCapture | Browser streaming and WebRTC |
| cynthia-obs | `https://github.com/serenagrace/cynthia-obs.git` | CyCapture | OBS and its capture feed |
| CyCV | `https://github.com/serenagrace/cycv.git` | CyCapture | Computer vision, hunts, and automatic status |
| cynthia-twitch | `https://github.com/serenagrace/cynthia-twitch.git` | CyCapture, cynthia-obs | Twitch integration and chat |
| CyAPI | `https://github.com/serenagrace/cyapi.git` | None | Status APIs; enables CyCV's SSIM API and pane when CyCV is active |
| CyLLM | `https://github.com/serenagrace/cyllm.git` | cynthia-twitch | Ollama chat, filtering, memory, and voice |

Use the lowercase repository name as each entry's `name`. For example:

```toml
[[plugins]]
name = "cycapture"
repository = "https://github.com/serenagrace/cycapture.git"

[[plugins]]
name = "cystream"
repository = "https://github.com/serenagrace/cystream.git"
```

CyCV needs one separately installed Paddle runtime; see
[optional packages](getting-started.md#install). Configure OBS, Twitch, and
capture hardware only if their respective plugins are enabled.
CyLLM retains the existing LLM configuration and drive-backed data, including
its safety filter. Without CyLLM, the model and its `/llm` commands do not run.

`name` must match the plugin manifest. Only HTTPS `github.com/owner/repository`
URLs are accepted; omit credentials. `ref` can select a branch, tag, or full
commit. Without it, the remote's default branch is tracked. A pinned commit
does not receive rolling update offers.

Start Cynthia normally using the virtual environment:

```bash
env/bin/cynthia --config config.yaml --perms perms.yaml
```

Before creating bot services, Cynthia clones configured repositories into
`.cynthia-plugins/`, reads their metadata, orders dependencies, and installs
new plugins with the current interpreter's pip. Missing dependencies are never
automatically added to `plugins.toml`: explicitly list every required plugin.
Missing plugins, dependency cycles, incompatible Python/API versions, and
installation failures block the affected plugins and their dependents. Other
plugins and bundled features can still start. Errors are reported to the owner.
An invalid top-level configuration prevents loading external plugins.

Use `/about` to see plugin versions, or `/plugin_versions` for the complete
list. Plugins that failed to load are identified rather than shown as active.
CyClient has moved from Cynthia to CyAPI; see the
[CyAPI README](https://github.com/serenagrace/cyapi#discord-rich-presence-client)
for its client extra and standalone installation.

Python requirements use standard `[project].dependencies`. Installations share
Cynthia's environment; run only one Cynthia instance per managed environment.
Existing packages other than the plugin being updated are
constrained to their installed versions; a conflicting requirement fails rather
than upgrading or downgrading shared packages. Resolve conflicts in a separate,
tested environment. Pip installation is not transactional: a failed build or
installation can leave Python packages changed. Review the error and repair the
environment before retrying. This is not a dependency sandbox or rollback system.

## Update approval

Startup fetches repository heads without changing installed plugin code.
Available fast-forward updates appear in an owner DM with a **Stage** button.
Buttons are owner-only and expire after 15 minutes. A click fetches again and
approves only the exact offered commit. Changed offers require a new startup
check; non-fast-forward histories and tracked local modifications are refused.

Staging does **not** pull into the working tree, run pip, reload a daemon, or
restart Cynthia. It records the approved commit in `.cynthia-plugins/state.json`.
On the next process start, Cynthia checks out that commit and installs it before
loading services. This provides fast-forward pull semantics without changing
files beneath running plugin code. Normal later starts reuse that installed
commit, even if a newer upstream commit exists. An offline update check leaves
an installed plugin usable.

When upgrading an existing set of 0.1.0 plugins to 1.0.0, stage and restart
in dependency order **from dependents to providers**: first cynthia-twitch,
then cynthia-obs, CyCV, and CyStream, and finally CyCapture. Skip plugins that
are not installed. This lets the newer dependents accept either CyCapture
version and avoids the old `<1` constraints blocking a provider update.
Independent plugins can be updated at any time. For rollback, restore a tested
environment backup, or restore providers before their old dependents.
Before upgrading Cynthia from 1.11 to 2.0, update all installed official
plugins to versions that allow Cynthia 2.0, then upgrade Cynthia itself.

Do not edit managed checkouts. Remove a plugin's entry from `plugins.toml` and
restart to stop loading its exports; installed Python packages are not
automatically uninstalled. Remove dependents too, or they will fail validation.
On the next startup with a valid `plugins.toml`, unchanged deployment files
installed by the removed plugin are removed. Pre-existing and modified files
are preserved, as are installed systemd units, services, OBS profiles, and
configuration. Stop or reconfigure services separately before removing their
plugin. Removing `plugins.toml` itself does not run cleanup.
Keep the configuration and managed state outside the drive. Neither should
contain secrets.

## Plugin author contract

Use an ordinary installable Python package with a unique project name and module
namespace. A minimal `pyproject.toml`:

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "cynthia-example"
version = "0.1.0"
requires-python = ">=3.11,<3.12"
dependencies = []

[tool.cynthia.plugin]
api = 1
name = "example"
requires = []
applications = ["cynthia_example.applications"]
daemons = ["cynthia_example.worker:ExampleDaemon"]
cogs = []
files = ["bin/example.sh", "deploy/example.service"]

[tool.setuptools.packages.find]
include = ["cynthia_example*"]
```

Metadata must be static. `requires` contains plugin names, not repository URLs
or pip requirements. Versioned plugin-to-plugin requirements are not supported
in API 1. Put Python package requirements in `[project].dependencies`.
Plugin project names must not collide with Cynthia, another configured plugin,
or an already installed unrelated distribution.

Optional `files` entries are regular files in the plugin checkout under `bin/`
or `deploy/`. On installation and approved updates, the plugin manager copies
them to the same relative paths beside `plugins.toml`, retaining permissions.
It tracks content and mode in its installation receipt, updates or removes only
unchanged managed copies, and logs conflicts instead of overwriting existing or
locally modified files. Symbolic links and paths outside those directories are
rejected. Files removed from a plugin manifest are cleaned up the same way.
Installing a file does not install or activate a systemd unit.

Application modules export `__application__`, following the bundled command,
iterable, or application-class contract. Use `interaction.client` for services,
existing permission checks for authorization, and defer before slow operations.
Duplicate Discord command names are rejected rather than replacing core commands.
Imports and application construction failures are reported without terminating
the whole command-tree load.

Daemon exports use explicit `module:Class` references. Classes must derive from
`cynthia.daemons.daemon.Daemon` or `cynthia.daemons.service.ServiceDaemon`.
Declare daemon-level `REQUIRES` for worker ordering and plugin-level `requires`
for cross-plugin dependencies. Daemon names must be globally unique; missing
daemon dependencies block that plugin. Daemons use the same DMan startup,
IPC, configuration, and shutdown mechanisms as bundled daemons.

A capture plugin can set `frame_provider` to a
`module:factory` returning `(video_ring, native_ring, audio_ring)`. Cynthia
calls the factory before starting workers and closes the rings during shutdown.
The factory must clean up partial allocations if it fails. Only one active
plugin may supply the rings; an invalid or conflicting provider is disabled.
Without an active provider, no capture rings or capture workers are started.

Cog exports are importable discord.py extensions providing `async def setup(bot)`.
Plugin module paths must not use the reserved `cynthia` namespace. Keep heavy
clients and background subsystem work in daemons rather than importing them into
the bot process. Plugins run in the same interpreter environment and must avoid
import-time side effects.

Web exports are `module:factory` references returning FastAPI routers. The
shared host listens on localhost only when an active plugin registers routes.
It uses `web.port` (default 8000), or
`web.plugins.<plugin-name>.port` for a plugin-specific listener. Plugins may
share a port, but conflicting routes on that port are rejected along with the
later plugin and its dependents. Restart Cynthia after changing listener
configuration. CyStream explicitly imports the optional status, SSIM, and
controller-input GET routes onto its own listener under `/__cynthia/`, so its
pages work even when their providers use different ports. Only explicitly
imported GET routes are exposed there; the prefix is reserved by the host.

The official plugin CI workflows use the `CYNTHIA_RELEASE_TAG` repository
variable to select the Cynthia release used at publication. Until a compatible
release is available, test development builds against a locally built wheel;
the release-pinned CI jobs cannot pass without that published release and
configured tag.
