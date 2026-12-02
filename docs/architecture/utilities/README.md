# Shared utilities and services

These modules provide shared behavior used by slash commands, cogs, daemons,
and `Context`. They are not auto-discovered extension modules; import them
through their owning service or helper API instead of creating parallel state.

## Configuration and persistence

| Source | Role |
| --- | --- |
| `cynthia/utils/namespace.py` | Mapping-style `Namespace` used for defaults, config, and shared state. |
| `cynthia/utils/drive.py` | Optional filesystem Drive abstraction. |
| `cynthia/utils/db.py` | Drive-backed SQLite database for logging and message rules. |
| `cynthia/utils/onmessage.py` | Stored message-trigger rules. |
| `cynthia/utils/auth.py` | Permission decorators and authorization helpers. |
| `cynthia/utils/version.py`, `about.py` | Build/version and bot information used by status/help paths. |

Configuration is loaded and persisted by `Context`; see
[configuration](../../configuration.md) before adding defaults or runtime
settings. Drive-backed features are optional when a valid drive path is not
configured. Secrets belong in the working-directory `.env` or local token
files, never on the Drive.

## Integrations and domain behavior

| Source | Role |
| --- | --- |
| [CyNX `cynx/macros.py`](https://github.com/serenagrace/cynx) | Controller setup/cleanup, macro parsing and input execution support. |
| [CyNX `cynx/transport.py`](https://github.com/serenagrace/cynx) | Wired-service discovery, authenticated clients, and step protocol. |
| `cynthia/utils/streamcfg.py` | Shared capture/stream configuration and no-signal checks. |
| `cynthia/utils/ipc.py` | Bounded asynchronous local requests/replies and peer failure handling. |
| `cynthia/utils/encounters.py` | Encounter timing/logging used by Switch hunting. |
| `cynthia/utils/strings.py`, `snowflake.py`, `types.py`, `embeds.py` | Shared formatting, Discord types/IDs, and embed helpers. |
| `cynthia/utils/log.py`, `logger.py` | Logging setup and shared log helpers. |

OBS and Twitch clients/layout code live in the
[cynthia-obs](https://github.com/serenagrace/cynthia-obs) and
[cynthia-twitch](https://github.com/serenagrace/cynthia-twitch) plugins. The
local model system lives in the [CyLLM plugin](https://github.com/serenagrace/cyllm).

The local homepage snapshot endpoints are separate from Discord extensions:
CyStream's `cystream/homepage.py` registers `/api/homepage_status` and
`/api/homepage_thumbnail` on the local stream service. The static homepage and
documentation are maintained by the independent `serenegrace.io` project;
see [documentation publishing](../../operations.md#publishing-the-documentation-site).

## Change and test guidance

Prefer the established manager/service accessor for stateful integrations.
Keep authorization at command or
service boundaries, and do not add live credentials to tests. Focused tests
are grouped by behavior in the core `tests/` and the owning plugin's `tests/`.
