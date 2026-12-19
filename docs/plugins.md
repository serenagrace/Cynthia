# Plugins

Cynthia can install trusted external Python plugins and load their applications,
daemons, Discord cogs, and web routes. Capture, streaming, OBS, Twitch, CV,
API, Discord member screening, music, and the LLM are supplied by optional plugins.
Most extracted plugins require Cynthia 2.0.1 or newer compatible 2.x releases
and compatible plugin dependencies of at least 1.0.1. The Rowan-enabled OBS
release requires Cynthia 2.0.4 or newer compatible core. Check each release's
declared minimum; do not mix incompatible host/plugin generations.

## Upgrading to Cynthia 2.1

Cynthia 2.1 removes the core web host. Stage CyAPI 2 and compatible releases of
web-dependent plugins alongside the core upgrade. Older web plugin releases
will not serve routes on Cynthia 2.1. Back up the environment, plugin state,
configuration, and permissions before switching a stopped deployment; rollback
requires restoring the matching previous set. Review legacy `web.plugins`
ports before configuring the shared `cyapi.ports` listeners.

## Upgrading to Cynthia 2.0.1

Despite the patch version numbers, this upgrade removes old core subsystem
APIs and requires a coordinated deployment. Do not mix the new core with
older plugins or deploy an incomplete set of dependent upgrades. Back up the
environment, plugin state, configuration and permissions. In a separate Python
3.11 environment, stage Cynthia 2.0.1 and the complete compatible plugin 1.0.1 set
together, including all required plugins. Test startup, dependency checks,
configuration and the features you use before switching the stopped deployment.
Install plugins as the non-root environment owner. Existing configuration,
permissions and drive data are retained; keep credentials in the working-directory
`.env`.

For rollback, stop Cynthia and restore the earlier tested environment, plugin
state and matching configuration backup together.

## Trust and installation

Plugins are **not sandboxed**. Their build backends, Python dependencies, imports,
commands, and workers execute arbitrary code with Cynthia's permissions. Only
list repositories you trust. GitHub hosting and manifest validation do not make
a plugin safe.

Run initial installation and approved-update installation in Cynthia's Python
3.11 virtual environment. When Cynthia runs as root, it delegates plugin
management to the virtual environment's non-root owner, including supplementary
groups, before starting the bot. A root-owned or system-Python environment is
not accepted. The owner must be able to write the environment, managed checkout,
state, and declared deployment paths. If preparation fails, Cynthia continues
starting and reports the affected plugins; it does not install as root.

This privilege drop protects installation, not the running bot: plugins loaded
by root Cynthia still execute with root permissions.

Copy `examples/plugins.example.toml` to `plugins.toml` in Cynthia's working directory:

```text
"your-account/example"
```

The development host accepts quoted or unquoted repositories, comments and blank
lines. TOML arrays and tables remain supported. TOML shorthand requires Cynthia
2.0.3 or later; earlier hosts need the explicitly
named full-URL entries shown below. GitHub HTTPS URLs are implied. Each plugin's
name defaults to the lowercase repository name without `.git`. To enable CyMod:

```text
"serenagrace/cymod"
```

Removing the entry disables its commands and member screening.

To also enable CyDJ's music commands, add another line:

```text
"serenagrace/cymod"
"serenagrace/cydj"
```

CyDJ requires system FFmpeg and Opus for Discord voice. Its existing
`music_pins.json` data remains on the drive.

For controller and media features, dependencies are resolved automatically when
their repositories are declared in the plugin manifest. File order does not
matter. Older hosts still require every dependency to be configured explicitly.

| Plugin | Repository | Required plugins | Provides |
| --- | --- | --- | --- |
| CyNX | `https://github.com/serenagrace/cynx.git` | None | Switch controller, macros, and optional CyCV integration |
| CyCapture | `https://github.com/serenagrace/cycapture.git` | None | Capture video/audio and shared rings |
| CyStream | `https://github.com/serenagrace/cystream.git` | CyCapture, CyAPI | Browser streaming and WebRTC |
| cynthia-obs | `https://github.com/serenagrace/cynthia-obs.git` | CyCapture | OBS and its capture feed |
| CyCV | `https://github.com/serenagrace/cycv.git` | CyCapture | Computer vision, hunts, and automatic status |
| cynthia-twitch | `https://github.com/serenagrace/cynthia-twitch.git` | CyCapture, cynthia-obs | Twitch integration and chat |
| CyAPI | `https://github.com/serenagrace/cyapi.git` | None | Status APIs; enables CyCV's SSIM API and pane when CyCV is active |
| CyLLM | `https://github.com/serenagrace/cyllm.git` | cynthia-twitch | Ollama chat, filtering, memory, and voice |

For example:

```text
"serenagrace/cystream"
```

CyCV needs one separately installed Paddle runtime; see
[optional packages](getting-started.md#install). Configure OBS, Twitch, and
capture hardware only if their respective plugins are enabled.
CyLLM retains the existing LLM configuration and drive-backed data, including
its safety filter. Without CyLLM, the model and its `/llm` commands do not run.

Existing explicitly named entries and full HTTPS GitHub URLs remain supported:

```toml
[[plugins]]
name = "example"
repository = "https://github.com/your-account/cynthia-example.git"
ref = "v1.0.0"
```

In table entries, `repository` also accepts `owner/repository` and `name` is
optional. If the manifest name differs from the repository name, set `name`
explicitly; names must still match the manifest. `ref` selects a release tag or
full commit, not a branch. Without it, the highest stable version tag is selected.
Prereleases and development versions are ignored unless explicitly pinned.
A pinned commit or tag does not receive rolling update offers.

To mix shorthand with per-plugin options, use inline tables in the same array:

```toml
plugins = [
    "serenagrace/cymod",
    { repository = "your-account/cynthia-example", name = "example", ref = "v1.0.0" },
]
```

Do not combine a `plugins = [...]` array and `[[plugins]]` sections in the same
file. Only GitHub repositories over HTTPS are supported; omit credentials.
Switching between equivalent URLs with or without `.git` preserves existing
plugin installations.
The specific `serenagrace/cynthia-plugin` template repository is rejected, including
URL/case/`.git` variants and dependency declarations. A real plugin created in a
different repository from that template is allowed.

Start Cynthia normally using the virtual environment:

```bash
env/bin/cynthia --config config.yaml --perms perms.yaml
```

Before creating bot services, Cynthia clones configured repositories into
`.cynthia-plugins/`, reads their metadata, orders dependencies, and installs
new plugins with the current interpreter's pip. Required repositories are read
recursively from static manifests without importing plugin code. They are not
added to `plugins.toml`; only requested root plugins need to be listed.
Repository ownership is never guessed. Legacy bare dependency names require an
explicit configured entry or a manifest `dependency_repositories` mapping.
Missing plugins, dependency cycles, incompatible Python/API versions, and
installation failures block the affected plugins and their dependents. Other
plugins and bundled features can still start. Errors are reported to the owner.
An invalid top-level configuration prevents loading external plugins.

Plugin manifests may declare static configuration in `[tool.cynthia.plugin]`:
`config_defaults` is a JSON object encoded as a TOML string, with mapping-valued
top-level sections; `config_aliases` maps old names to dotted paths;
`config_prefixes` maps legacy prefixes to dotted prefixes; and `permissions`
and `environment` list permission and environment names. For example:

```toml
config_defaults = '{"example":{"enabled":true,"optional":null}}'
config_aliases = { old_enabled = "example.enabled" }
config_prefixes = { example_ = "example." }
permissions = ["example"]
environment = ["EXAMPLE_TOKEN"]
```

Only active plugins contribute these declarations. They are read without
importing plugin code before configuration is normalized; explicit nested
values win over legacy aliases. Unknown settings and permissions remain saved
when a plugin is removed. Environment declarations contain names only, never
secrets; keep values in `.env` or the process environment.

Use `/about` to see plugin versions, or owner-only `/plugin list` for the complete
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
environment before retrying. Cynthia checks the environment after the
installation batch, so mutually compatible staged updates can be installed
together. If the check fails, affected updated plugins remain disabled and
the check is retried on startup. This is not a dependency sandbox or rollback
system.

## Update approval

Startup checks stable versioned release tags without changing installed plugin
code. Untagged `master` changes are ignored. Only releases compatible with the
running Cynthia/Python/plugin API are offered; incompatible candidates do not
generate automatic update notices. Available fast-forward updates appear in an
owner DM with **Stage** buttons and
one **Stage all** button. Buttons are owner-only and expire after 15 minutes.
Each approval rechecks the remote release and stages only the exact offered
commit; Stage all reports individual failures without undoing successful approvals. Changed offers
require `/plugin updates` to refresh; non-fast-forward histories and tracked local
modifications are refused. Use owner-only `/plugin unstage <plugin>` to cancel a
staged update, including one whose installation failed. If installation was
attempted, Cynthia attempts to reinstall the previous commit on the next
startup; repair any broken environment if that fails.

Staging does **not** pull into the working tree, run pip, reload a daemon, or
restart Cynthia. It records the approved commit in `.cynthia-plugins/state.json`.
On the next process start, Cynthia checks out that commit and installs it before
loading services. This provides fast-forward pull semantics without changing
files beneath running plugin code. Normal later starts reuse that installed
commit, even if a newer upstream commit exists. An offline update check leaves
an installed plugin usable.

Failed background update checks do not send owner alerts and are kept separate
from plugin loading errors. Explicit `/plugin updates` checks report failures
in the command response; `/plugin update <plugin>` also reports if a failed check
prevented an offer. Running plugins remain unchanged, and the next check retries.
Actual startup and loading failures still generate owner alerts.

Checks repeat every 15 minutes after Discord is ready. Plugin checks query remote
release tags and fetch Git objects only when the selected release is not already
cached; compatibility validation still runs on cached candidates. An automatic
notification for the same plugin/commit is sent only once per bot session; startup in a new
session may announce it again. Manual `/plugin updates` always shows fresh
controls. Newly installed plugins are announced at startup, and the ready log
lists loaded plugins and their versions. Lists/info link to repositories and
commits and show release-publication age when GitHub metadata is available.

All commands below belong to the owner-only `/plugin` group:

| Command | Effect |
| --- | --- |
| `add <repository>` | Validate an accessible GitHub URL/shorthand, stable release and static compatibility, then append it to the plugin file; never install live. |
| `list` / `info <plugin>` | Show versions, repository/commit links, release age and activation/staging status. |
| `updates` | Refresh plugin and core release offers, including newly configured installs; show manual compatibility warnings. |
| `update <plugin>` | Stage that exact offered release for next startup. |
| `enable <plugin>` / `disable <plugin>` | Persist activation intent; apply on restart. Disabling a required plugin blocks its dependents. |
| `unstage <plugin>` | Cancel a staged plugin change. |
| `clean` | Queue managed repository-cache deletion for process exit and force a fresh reinstall at next startup. |

Cleaning preserves the installed commit and any explicitly staged upgrade.
It does not delete installed packages, configuration, `.env`, application data,
or deployed files (edited or otherwise). Disabled plugins stay disabled. Normal
startup can finish an interrupted queued cleanup before reinstalling.
Static validation is not a security audit; plugins remain arbitrary trusted code.

Cynthia core releases are checked separately and have a separate owner-only
**Stage core** button; staging all plugins never implicitly upgrades core.
A staged core release is installed as the environment owner before plugin
preparation on the next launch, followed by a fresh interpreter. A failed
application stops startup rather than running mixed old/new core imports;
repair the environment before retrying. No core upgrade is installed live.
As with plugin installs, shared-package constraints may require preparing a
separate compatible environment.

The Cynthia 2.0.1 / plugin 1.0.1 transition is a coordinated breaking upgrade, not a
rolling plugin update. Prepare and validate the entire compatible set in an
isolated environment as described above; do not stage individual new plugins
into an older running installation.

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

Metadata must be static. New hosts accept repository URLs/shorthands in `requires`:

```toml
requires = ["your-account/cynthia-capture"]
```

For compatibility with older hosts, keep bare names and declare repositories
separately instead:

```toml
requires = ["capture"]
dependency_repositories = { capture = "your-account/cynthia-capture" }
```

The configured/required name must match the dependency's manifest. An explicitly
configured matching repository may pin its tag/commit. Conflicting repositories
for the same name are rejected, not chosen according to file order.
Versioned Python requirements belong in `[project].dependencies`; declare the
minimum compatible `cynthia` version there too. Plugins using the Rowan interface
require Cynthia 2.0.4 or newer compatible core.
Plugin project names must not collide with Cynthia, another configured plugin,
or an already installed unrelated distribution.

### Compatibility and contracts

`api = 1` is the plugin contract major version, separate from the Python package
version. The host currently provides contract version `1.1`. Optional
`api_requires = ">=1.1,<2"` declares compatible contract versions and is
checked before plugin imports or installation. Omitting it means `>=1,<2`.
Changes that invalidate an existing contract require a new major API; additive
features increment the minor version. Declare a minimum minor version when
using an interface introduced later. The optional schema, migration,
redaction, health, conformance, and versioned IPC interfaces below require
contract 1.1. The package's Cynthia dependency must
also name a compatible host release; the API constraint does not replace it.

Run `python -m cynthia.plugin_conformance /path/to/checkout` after installing the
plugin in the current environment. It checks metadata, installed version,
default configuration and exported symbols without starting services. It
imports plugin code and therefore must only be run on trusted plugins. Plugin
tests still need to exercise startup, shutdown, failures and packaged assets.
The **Plugin candidates** workflow tests the core pull-request candidate with
the official plugin `master` branches. After this workflow exists on the
default branch, it can also be run manually with a common plugin branch or tag.
Plugin release CI should separately test published Cynthia release tags.

Application and cog loads track changes to the shared notice and message-action
registries, and remove plugin commands and tracked changes on failure or
deactivation. WebHost removes routes when the active set changes; cog extension
unload and daemon shutdown use their normal lifecycle. Plugins remain responsible
for cleaning up external resources, tasks, and any untracked side effects. These
mechanisms are not a sandbox.

### Optional configuration schema and migrations

Declare `config_schema` as JSON text mapping dotted fields in owned sections to
`string`, `integer`, `number`, `boolean`, `object`, or `array`. Fields are
optional; unknown keys remain intact. Declared fields are checked after load
and before runtime mutations, which fail atomically on invalid values.

For versioned migrations, declare `config_version = 1` and
`config_migrations = ["package.module:migrate_to_1"]`. Include one synchronous
function for every version from zero. Each receives an isolated mapping of
owned sections and returns a patch restricted to those sections. Patches merge
without deleting unknown values. Functions must be deterministic and idempotent:
if Cynthia stops before saving configuration, they run again. Successful
versions are saved in `_plugin_config_versions` with the configuration at
shutdown. A future configuration version is rejected rather than downgraded.
Back up configuration and use the matching plugin versions for rollback.

### Optional health and versioned IPC

`ServiceDaemon` exposes `health` with `liveness`, `readiness`, `connectivity`,
and `condition`; its default reports connectivity and condition as `unknown`.
Plugins may override it with honest values, using `alive`/`dead`,
`ready`/`not_ready`/`unknown`, `connected`/`disconnected`/`unknown`, and
`healthy`/`degraded`/`failed`/`unknown`, respectively. Liveness does not imply
external connectivity. Existing `status` and `ready` operations are unchanged.

Declare `OPERATION_VERSIONS = {"example.read": 1}` on a service to expose a
`capabilities` operation and its versioned operations. Call
`request_versioned(peer, "example.read", 1)` to require that exact
version. Versioned requests use a reserved operation namespace, so older
servers reject them instead of silently running an unversioned operation.
An incompatible version raises `DaemonIncompatible`; connection unavailability
raises `DaemonUnavailable`. A rejected operation raises `DaemonOperationError`
with `code` set to `unavailable` or `operation_failed`. Timeouts raise
`DaemonTimeout` and leave the outcome uncertain. Never automatically replay a
timed-out mutation. For events, use
namespaced event names with an explicit version (for example `example.changed.v1`)
and ignore unknown versions.

### Sensitive metadata

Declare `sensitive_environment = ["EXAMPLE_TOKEN"]` as a subset of
`environment`, and optionally `sensitive_fields = ["example.private_id"]`
for fields that must be masked in `/cget`. Declared environment values and
core bot credentials are masked in Cynthia's own console/file log formatter,
including tracebacks and IPC error messages. This is best-effort exact-value
redaction, not a guarantee against transformed secrets, third-party handlers,
or malicious plugins. Do not put secrets in configuration or drive files:
use the working-directory environment instead.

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

Plugins may export async lifecycle callbacks using `module:function` references:

```toml
on_ready = ["cynthia_example.lifecycle:ready"]
on_restart = ["cynthia_example.lifecycle:restart"]
on_shutdown = ["cynthia_example.lifecycle:shutdown"]
```

Each callback receives the bot client. Only active plugins participate, in
dependency order, reversed for shutdown. `on_ready` runs after Discord becomes
ready, including reconnections; make callbacks safe to repeat. `on_restart` runs before approved
process restarts and host reboots, including non-graceful reboot.
`on_shutdown` runs during `/shutdown`, not on every cleanup or
signal exit. Hooks run sequentially with a 15-second timeout each. Ready and
restart failures are logged and suppressed; shutdown failures propagate so the
Rowan can report an unconfirmed stop. Optional announcements should handle
their own errors. Keep background work in daemons and check optional services
before requesting them.

Export `state = ["package.module:bot_state"]` for synchronous, side-effect-free
callbacks accepting the bot and returning dictionaries of shared bot state.
Only active plugins contribute; duplicate keys cannot overwrite host or other
plugin state, and callback failures do not stop publication.

Plugins may register daemon notice handlers with
`client.daemon_notice_handlers.register(kind, handler)`. Handlers are async and
receive the payload and an `alert` keyword; unhandled typed notices are ignored.
Register named message actions in `OnMessage.action_handlers`; persisted actions
remain inert while their provider is absent. Use
`register_verbose_loggers(*names)` for plugin debug logs that should appear only
in the log file unless verbose mode is enabled.

Plugins may also declare `cli = ["cynthia_example.cli:configure_parser"]`.
Each synchronous callback receives the argument parser and registers its own
options. Core options are parsed first, plugins are prepared, then the complete
command line is parsed with active-plugin options. Core `--help` exits without
installing or fetching plugins. Plugin options require their owning plugin to
be active; registration failures disable that plugin.

Daemon exports use explicit `module:Class` references. Classes must derive from
`cynthia.daemons.daemon.Daemon` or `cynthia.daemons.service.ServiceDaemon`.
Declare daemon-level `REQUIRES` for worker ordering and plugin-level `requires`
for cross-plugin dependencies. Daemon names must be globally unique; missing
daemon dependencies block that plugin. Daemons use the same DMan startup,
IPC, configuration, and shutdown mechanisms as bundled daemons.

Status probes display boolean fields generically; declare daemon
`STATUS_FIELDS = ("field_name",)` to additionally display selected string fields.
Undeclared string fields are not shown.

Daemon classes declare their manager-facing capabilities rather than relying
on subsystem names in core:

| Attribute | Contract |
| --- | --- |
| `AUTO_RESTART` | Opt in to bounded automatic process recovery; defaults off |
| `RELOADABLE` | Opt in to explicit code reload; defaults off |
| `DISPLAY_NAME` | Optional label for daemon status, dependency trees, and reload choices; IPC identifiers remain unchanged |
| `MONITOR_HEARTBEAT` | Check the shared `heartbeat` timestamp for stalls |
| `STOP_BEFORE` | Names of optional peers that must remain alive until this worker stops |
| `HOT_CONFIG_KEYS` | Own-section keys that do not require a non-IPC worker restart |
| `BOOT_CONFIG_PATHS` | Additional dotted keys that require a non-IPC worker restart |
| `MANAGER_POLICY` | Optional factory receiving `(manager, daemon_name)` |

A manager policy may implement synchronous `initialize()`,
`configure(settings, failures)`, `stalled(now)`, `healthy()`, and
`health(failed_names)` callbacks, and async `monitor()`, `before_stop()`, and
`contain()` callbacks. Health returns a proxy-free mapping for the independent
Rowan supervisor; keys must not conflict with another provider or protocol fields.
Initialization failures disable the owning plugin and its dependents.
Async monitor calls have a 30-second limit, pre-stop calls 15 seconds, and
containment calls use the policy's `CONTAIN_SECONDS` (default 15).
Policies own subsystem decisions; core owns process limits and dependency
ordering. Do not run heavyweight clients or background work in these callbacks.

Plugins may set `resource_provider` to a `module:factory` returning a context
manager. Entering it yields a mapping of nonempty resource names to plugin-owned
objects; exiting releases them, including after partial setup failure. Cynthia
enters providers before workers start and exits them in reverse order after all
workers stop. Each provider owns its cleanup and must release partial
allocations if entry fails. Multiple providers may coexist; duplicate names
disable the later provider and its dependents. Provider and cleanup failures are
logged; other providers are still cleaned up.

Resources are available through `manager.resources` and
`ServiceContext.resources`. For worker loops, pass `resources=("name", ...)`
to `Daemon.__init__`; those objects precede ordinary worker arguments in the
specified order, with `None` for absent names. Namespace names to avoid
collisions, and declare plugin dependencies when a resource is required.

Cog exports are importable discord.py extensions providing `async def setup(bot)`.
Plugin module paths must not use the reserved `cynthia` namespace. Keep heavy
clients and background subsystem work in daemons rather than importing them into
the bot process. Plugins run in the same interpreter environment and must avoid
import-time side effects.

Bot-process plugins can submit status fields through
`bot.status_authority.update(source, values)` and contribute Discord activities
through `set_activities(source, entries)`. Field updates are independent and
last-writer-wins; use the plugin name as the source. If different sources update
the same field within 30 seconds,
Cynthia logs a warning naming the sources and fields without rejecting either
update. Values and callbacks are resolved into snapshots; do not put secrets in
status.
Currently published common fields include `bot_started` (epoch milliseconds),
`bot_uptime_ms`,
`manual_status`, and, when CyCV submits them, `game`, `status_details`,
`status_description`, `hunt`, `hunt_started`, `hunt_stopped_at`,
`hunt_correction_ms`, `hunt_total_ms`, `hunt_active_ms`, and `last_encounter`.
Total hunt time is wall time since the first logged encounter; active time
excludes logged pauses and stops while the hunt is paused. Plugins may also submit custom
fields. The legacy `user_status` and `activity_stats` shapes remain available.
Consumers can use `map_status_fields` with their supported names, suggested
default mappings, and user overrides. CyClient's `cyapi.cyclient_fields`
configuration is one example; it does not change the viewer's status.
Producers can supply descriptions and suggestions with
`bot.status_authority.declare(source, fields)`; CyAPI publishes those
descriptions at `/api/status_fields`.
Other common field names are `status_title`, `description`, `countdowns`,
`links`, `event`, `charity`, `submission`, `thumbnail`, `image`,
`business_contact`, and `social_links`. Producers submit these only when they
have values; consumers decide which fields and value shapes they support.
Daemon plugins can submit already-resolved JSON values using
`await context.update_status(values)` and descriptions using
`await context.declare_status(fields)`; callbacks remain in their owning
process and are never sent over IPC. `await context.set_status_activities(entries)`
resolves strings, Discord activity objects, and callbacks locally before sending
the results. Call it again when callback results change.
Persistence is opt-in: bot-process plugins call `await
bot.status_authority.persist(source)` to save their currently owned resolved
fields, and `bot.status_authority.restore(source)` to restore them explicitly.
An enabled drive is required. Existing hunt logs are unaffected.
Daemon plugins can request the same operations with
`await context.persist_status()` and `await context.restore_status()`.

Web exports are `module:factory` references returning FastAPI routers. CyAPI
2 hosts those routes on every configured `cyapi.ports` localhost listener.
Without that setting it uses the old `web.port`, or 8000. Conflicting old
per-plugin port settings require manual resolution; they are not added to the
listener list. A route collision rejects the later plugin's web routes without
disabling the plugin or its dependents. Routers may declare
`cynthia_web_config_paths` as an iterable of canonical configuration paths;
changes to these values restart the host. See the CyAPI README for migration,
proxy setup, and route registration.

The official plugin CI workflows use the `CYNTHIA_RELEASE_TAG` repository
variable to select the Cynthia release used at publication. Until a compatible
release is available, test development builds against a locally built wheel;
the release-pinned CI jobs cannot pass without that published release and
configured tag.
