# Discord features

Commands require their provider, Cynthia's permission rules, and any Discord
permissions. Use [configuration](configuration.md) when a command is missing.

## Music

[CyDJ](plugins/cydj.md) supplies `/music`. It needs FFmpeg/Opus, voice
Connect/Speak, and `music` in the relevant `allowed_commands`.
Queues are per guild and temporary; drive-backed pins persist.

## Permissions and server administration

Core supplies authorization/configuration tools, guild identity changes, and
privileged lifecycle controls. Global and guild rules combine; the owner is not
automatically in `allowed_commands`.
Restrict host shell, reload, restart, and reboot controls to trusted administrators.

`/process status [target]`, `/process start target`, and `/process stop target`
manage workloads declared by plugins. Only the owner can use them; some targets
also require a DM. Stops are refused while a stream is live. An unknown stream
state requires owner confirmation and another check. Intentional stops persist
across restarts unless a fresh startup is requested; disabled configuration
remains disabled. If a stop fails, attempted processes retain their stop intent;
running processes not yet attempted retain their previous intent. Check status before retrying.
Starting a process also checks its transitive dependencies and their stop intent.
Managed OBS starts are blocked during a stop and output state is rechecked between
stops. External OBS clients and service managers do not share that lock: they can
still start output between checks. Do not start OBS output externally during
process changes. Status reports a process running despite its stop intent; it is
not automatically shut down.

## Member screening and moderation

[CyMod](plugins/cymod.md) screens members only with its `Bouncer` role.
It can automatically kick/ban; review policy and role/channel permissions before
enabling it. [CyLLM's](plugins/cyllm.md) reply filter is separate.

## Status, logs, and messaging

`/about`, `/status`, and module/command listings help diagnose startup and
availability. Manual `/status set` remains in core; CyCV supplies automatic hunt
status. Drive-backed logs can contain sensitive content.

## Optional commands

[CyCV](plugins/cycv.md) supplies `/show`, hunts, and game lookups;
[Canalave](plugins/cylibrarian.md) supplies archive/review controls;
[WireGuard](plugins/cynthia-wireguard.md) and [CyShock](plugins/cyshock.md)
have their own access and safety requirements.
See the [complete catalog](plugins/README.md), not an exhaustive command list here.
