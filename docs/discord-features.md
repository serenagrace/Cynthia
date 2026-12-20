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

## Member screening and moderation

[CyMod](plugins/cymod.md) screens members only with its `Bouncer` role.
It can automatically kick/ban; review policy and role/channel permissions before
enabling it. [CyLLM's](plugins/cyllm.md) reply filter is separate.

## Status, logs, and messaging

`/about`, `/status`, and module/command listings help diagnose startup and
availability. Manual `/set_status` remains in core; CyCV supplies automatic hunt
status. Drive-backed logs can contain sensitive content.

## Optional commands

[CyCV](plugins/cycv.md) supplies `/show`, hunts, and game lookups;
[Canalave](plugins/cylibrarian.md) supplies archive/review controls;
[WireGuard](plugins/cynthia-wireguard.md) and [CyShock](plugins/cyshock.md)
have their own access and safety requirements.
See the [complete catalog](plugins/README.md), not an exhaustive command list here.
