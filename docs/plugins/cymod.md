# CyMod

Optional Discord member screening and moderation, separate from CyLLM's reply filter.

## Install

Use compatible Cynthia 2.x and Python 3.11.
Add `serenagrace/cymod` to `plugins.toml` and restart through the non-root environment.
Review rules and Discord permissions before giving the bot a `Bouncer` role.

## Screening

With `Bouncer`, new-member screening can greet in `general-chat`, publish
insight views in `user-insights`, and automatically kick or ban based on
profile signals. Signals are not proof of malicious intent.

Removing the role disables automatic screening. Removing the plugin entry
disables its cog/commands on restart; it does not disable CyLLM's filter.

## Moderator tools

`/insight`, `/greet`, and `/test_join` remain subject to Cynthia command access
and Discord moderation permissions. Insight buttons also check permissions.
Test in a dedicated guild before using automatic actions in a real community.

[Source](https://github.com/serenagrace/cymod) · [Discord features](../discord-features.md) · [Catalog](README.md)
