# Plugin development

Start from the [sample template](plugins/cynthia-plugin.md), create a separate
repository, and rename its project, package, manifest, daemon, and command.
The template repository itself cannot be loaded.

## Environment

Use Python 3.11 and a non-root repository-local `env/`. Install the published
Cynthia release your CI targets, then the plugin's development extra:

```bash
python3.11 -m venv env
env/bin/python -m pip install \
  "cynthia @ git+https://github.com/serenagrace/cynthia.git@v2.2.1"
env/bin/python -m pip install -e ".[dev]"
env/bin/pre-commit install --install-hooks
```

## Manifest

Metadata must be static; names and exports must be unique.
Declare Python dependencies separately from required plugins:

```toml
[project]
name = "cynthia-example"
version = "0.1.0"
requires-python = ">=3.11,<3.12"
dependencies = ["cynthia>=2.1,<3"]

[tool.cynthia.plugin]
api = 1
name = "example"
applications = ["cynthia_example.applications"]
daemons = ["cynthia_example.worker:ExampleDaemon"]
cogs = ["cynthia_example.cog"]
requires = ["cycapture"]
dependency_repositories = { cycapture = "serenagrace/cycapture" }
```

Use actual repositories, never inferred owners. Keep the bare-name mapping for
older-host compatibility. Declare `api_requires` when an optional contract
minor is required; the API constraint does not replace the Cynthia dependency.

## Ownership and interfaces

Keep defaults, assets, dependencies, clients, and policies in the plugin.
Application modules export `__application__`; cogs expose `async setup(bot)`.
Defer Discord interactions and use runtime authorization plus standard embeds.

Initialize heavy clients in a daemon child. Declare daemon `REQUIRES`, expose
explicit bounded operations, and release tasks/resources on shutdown.
Use [IPC](architecture/daemons/ipc.md) for control and shared resources for media.
Timeouts leave mutations uncertain; reconcile rather than blindly retry.

Manifest hooks, routers, status fields, and configuration migrations are optional.
Ready hooks can repeat after reconnect; migrations must be idempotent and confined
to owned sections. Never publish secrets in status, metadata, or logs.
Use [CyAPI](plugins/cyapi.md#plugin-routers) for web routes.

## Verify and publish

```bash
env/bin/python -m cynthia.plugin_conformance .
env/bin/python -m pytest -m "not discord_live"
PATH="$PWD/env/bin:$PATH" bin/black.sh
```

Conformance imports the package: run it only on trusted code. Test real host
boundaries, packaged assets, failures, and shutdown; mock hardware/external
services, not Cynthia's APIs.

Set CI's `CYNTHIA_RELEASE_TAG` to a compatible published host release.
For coordinated candidates, plugin branches under `candidate/` use the full
core commit in `CYNTHIA_CANDIDATE_CORE_SHA` and the same branch in dependent
plugins. Core's candidate-set workflow accepts a common plugin ref through
`CYNTHIA_PLUGIN_CANDIDATE_REF` or its manual-dispatch input. Clear the variable
after the candidate rollout; normal plugin CI still checks a published release.
Use `bin/bump_version.py`, verify the exact commit, and publish immutable
`vX.Y.Z` tags. Installs and approved upgrades apply at startup, not by replacing
live modules. See [plugin installation](plugins/README.md).
