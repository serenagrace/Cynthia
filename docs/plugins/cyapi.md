# CyAPI

Shared localhost HTTP/WebSocket hosting and status APIs. Requires Cynthia 2.1+
and Python 3.11; plugins supply their own routes.

## Install

Merge `serenagrace/cyapi` into `plugins.toml` and restart through the non-root
environment. Configure shared listeners:

```yaml
cyapi:
  ports: [8000]
```

All ports serve the same routes. Without this setting, legacy `web.port` or
8000 is used. Conflicting old per-plugin ports must be resolved explicitly.
Use HTTPS and access controls at the reverse proxy.

## Status

`/api/status` publishes shared fields; `/api/status_fields` describes producer
fields. Do not place secrets in status. CyCV optionally contributes hunt state.

## Plugin routers

Declare FastAPI router factories in the manifest's `web` list.
`cyapi.api.register_json(router, path, value)` accepts JSON or a no-argument
sync/async callback. Callbacks run in the web process: use shared state or IPC
for child-owned values. Route collisions reject the later plugin's web routes,
not its other features.

## Discord Rich Presence

Run the client beside Discord desktop, not necessarily on the bot host.
From a CyAPI checkout, `pip install -e ".[client]"` and `cyclient` use Python
3.11 and install the bot dependencies too. For a lightweight standalone client:

```bash
python3 -m venv client-env
client-env/bin/python -m pip install pypresence requests
client-env/bin/python cyapi/cyclient.py
```

Edit `CLIENT_ID`, `CYNTHIA_HOSTNAME`, and `CYNTHIA_PROTOCOL` in the script.
Optional `cyapi.cyclient_fields` maps supported consumer fields to shared status;
`null` removes a field.

[Source](https://github.com/serenagrace/cyapi) · [Catalog](README.md) · [Plugin development](../plugin-development.md)
