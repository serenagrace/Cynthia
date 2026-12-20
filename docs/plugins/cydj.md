# CyDJ

YouTube search/playback, per-guild queues, and saved pins in Discord voice.
Playback stays in the bot process because voice connections are not shareable
with a daemon.

## Install

Use compatible Cynthia 2.x and Python 3.11.
Install `ffmpeg libopus0` on Debian/Ubuntu or `ffmpeg opus` on Arch.
Add `serenagrace/cydj` to `plugins.toml` and restart through the non-root environment.

Allow `music` in the relevant `allowed_commands` and grant Connect/Speak in
the user's voice channel.

## Playback

`/music play` and `search` queue tracks/playlists; play without a query resumes.
The group also controls pause, skip, stop, queue, clear, join/leave, and pins.
Live streams are not queued.

Queues hold 100 tracks; playlists are capped at 50 playable entries.
Queues reset on restart. Pins persist in drive-backed `music_pins.json`;
without a drive they are temporary.
The bot leaves when no human listeners remain or after 30 minutes idle.

## Restricted media

Public videos need no login. Optional `YTDL_COOKIES_FILE` points to a private
Netscape-format browser cookie file in Cynthia's working directory.
Never place cookies in Git, Discord arguments, or the drive.

Unplayable streams are checked before joining voice or mutating playback state.
Check permissions, FFmpeg/Opus, voice membership, and source availability separately.

[Source](https://github.com/serenagrace/cydj) · [Discord features](../discord-features.md) · [Catalog](README.md)
