# CyShock

PiShock integration using the unified HTTP API and WebSocket v2 broker.
No legacy `pishock` Python package or continuous background worker is used.

## Install

Use Python 3.11 and compatible Cynthia 2.x.
Add `serenagrace/cyshock` to `plugins.toml` and restart through the non-root environment.
Set `cyshock.username` in configuration and grant the intended `cyshock` command access.

Keep `PISHOCK_API_KEY` and `PISHOCK_SHARE_CODE` in the private application `.env`.
Never send credentials in Discord, Git, logs, or shared storage.
WebSocket access requires an API key generated after 2024-10-15.

## State and limits

The plugin starts disabled on every restart/reload. Enable validates and registers
the share without activating the device. It does not unpause devices or change
share permissions.

Requests remain finite and serialized; concurrent requests are rejected, not queued.
Device/share restrictions apply. No automatic activation or retry is performed.
Disable prevents future requests but cannot interrupt one already in flight.

## Delivery uncertainty

Broker acknowledgment is not confirmation of physical response.
Failed/unconfirmed delivery disables the plugin. Inspect the device before
re-enabling or retrying; an acknowledgment failure does not prove nothing happened.

[Source](https://github.com/serenagrace/cyshock) · [Catalog](README.md)
