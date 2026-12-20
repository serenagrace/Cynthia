# Plugin template

One daemon, one cog, and owner-only `/sample_echo`.
The template itself is explicitly rejected as a loadable plugin.

## Create a plugin

Create a separate repository from
[serenagrace/cynthia-plugin](https://github.com/serenagrace/cynthia-plugin).
Rename project/package/manifest/daemon/command names and update exports.
Follow [plugin development](../plugin-development.md) for the Python environment,
host version, conformance, tests, and CI selector.

## Design

The daemon handles bounded IPC echo requests in its own process.
The cog defers Discord, requests the daemon, and sends an ephemeral reply.
Cynthia supplies lifecycle; do not duplicate its service loop or shutdown.

Keep subsystem work in the daemon and Discord adaptation in the cog.
Add dependencies, defaults, permissions, and hooks only when needed.
Preserve the real-host offline test and mock external systems, not host APIs.

## Install your result

Publish a tested immutable stable tag and configure the actual repository:

```toml
[[plugins]]
name = "example"
repository = "your-account/cynthia-example"
ref = "v1.0.0"
```

The name must match the manifest. Omit `ref` for compatible stable-release
selection; do not pin branch names. Install in a non-root Python 3.11 environment.
Plugins are trusted code, not sandboxed.

[Catalog](README.md) · [Developer guide](../plugin-development.md)
