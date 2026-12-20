# Cynthia WireGuard

Owner-only controls and managed peers for one self-hosted interface.
Live-network behavior is not yet verified; test locally before relying on it.

## Prepare the host

Use Python 3.11 and compatible Cynthia 2.x. Cynthia must run unprivileged.
The standalone root-owned helper uses narrowly scoped sudo; never execute it
as root from a user-writable plugin checkout.

Install WireGuard/kernel support, `wg-quick`, nftables, sudo, systemd, and iproute2.
From a trusted checkout, review and run:

```bash
sudo ./bin/setup_wireguard.sh
```

It prompts for interface/subnet/account settings, installs the helper and
restricted sudo rule, and enables restoration. It refuses overwrites.
Inspect partial setup before retrying.

| Managed path | Protection / role |
| --- | --- |
| `/etc/wireguard/<interface>.conf` | Root-only keys/config; no `SaveConfig` |
| `/etc/cynthia-wireguard.json` | Root 0600; matching interface/subnet/server address |
| `/var/lib/cynthia-wireguard` | Root 0700; private state |
| `/usr/local/libexec/cynthia-wireguard` | Root-owned helper and non-writable parents |

The setup does not start WireGuard or configure routing, port forwarding, DNS,
or HTTPS. Choose non-overlapping private subnets and test local recovery.
Use the `wg-quick@<interface>` systemd unit so restoration runs before startup,
not direct `wg-quick`. Keep an independent access route.

## Load the plugin

Merge into Cynthia's `plugins.toml` and restart:

```toml
[[plugins]]
name = "wireguard"
repository = "serenagrace/Cynthia-Wireguard"
```

Loading does not install privileged helpers or change networking.

## Controls and boundaries

`/wireguard status`, `add`, `remove`, and `control` manage the interface.
Mutations requiring confirmation retain that check.
Supply device public keys only; private keys stay on the device.

Pause uses the reserved `inet cynthia_wireguard` table; restoration is required
for reboot persistence. Start/stop/restart can disconnect remote sessions.
Recent handshakes are not proof of current reachability.

The helper owns only marked peers. Preserve unmanaged configuration and private
state; after an uncertain timeout, reconcile status before retrying.
WireGuard access does not replace [Canalave portal](cylibrarian-portal.md)
HTTPS/authentication.

[Source](https://github.com/serenagrace/Cynthia-Wireguard) · [Catalog](README.md)
