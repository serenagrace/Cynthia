# Local chat model and voice

[CyLLM](plugins/cyllm.md) owns Ollama replies, filtering, memory, and Piper voice.
Its [Twitch](plugins/cynthia-twitch.md) dependency supplies chat transport.

## Install Ollama

Install [Ollama](https://docs.ollama.com/linux) on the model host, pull a local
model, and set `llm.url`/`llm.model`. The default is `llama3.2:3b`.
Verify `/api/tags` before debugging the bot.

## Twitch authorization

Use `/twitch auth` for the broadcaster and `/twitch botauth` for a separate chat
account. Keep both token files private in the application working directory.
Invalid bot authorization does not silently fall back to the broadcaster.

## Controls

Owner `/llm switch` controls listening, learning, speaking, events, voice, and
conversation. `/llm state`, `log`, and `filtered` diagnose output;
`voices`, `setvoice`, and `tts` manage Piper.
Speaking, events, and voice default off.

## Reply behavior and safety

Replies are rate-limited and filtered, not guaranteed safe. Test prompts and
public-speaking behavior privately. Piper voice goes to OBS, not the WebRTC
viewer; first use can download a model.

## Memory and journal

Learning and journals can retain personal chat information on the drive.
Review memories and protect storage, or disable learning.
Removing the plugin does not delete existing records.

## Configuration reference

Use CyLLM's examples and manifest for defaults. Change model/context sizes with
their memory cost in mind; tune reply rates gradually. Optional
[Canalave coordination](plugins/cylibrarian.md#analysis) temporarily unloads the
chat model during ingest and requires recovery after an interrupted handoff.
