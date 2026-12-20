# CyLLM

Local Ollama chat, filtering, memory, owner conversations, and Piper voice.
Requires Cynthia Twitch, which resolves OBS/capture dependencies.

## Install

Use Python 3.11 and compatible host/plugins.
Install [Ollama](https://docs.ollama.com/linux) on the model host:

```bash
ollama pull llama3.2:3b
curl --fail http://127.0.0.1:11434/api/tags
```

Set `llm.url` and `llm.model`. Add `serenagrace/cyllm` to `plugins.toml`,
configure [Twitch authorization](cynthia-twitch.md), and restart through the
non-root environment.

## Controls

Owner `/llm switch` toggles behavior; `state`, `log`, and `filtered` inspect it.
Speaking, events, voice, and free-form owner conversation default off.
Test public behavior privately before enabling it.

Piper is included; initial voice use may download a model.
`voices`, `setvoice`, and `tts` control it. Voice plays through OBS,
not the WebRTC viewer.

## Data and safety

Generated replies are rate-limited and filtered, not guaranteed safe.
Memory/journals can retain personal chat information; review and protect storage
or disable learning. Removal preserves configuration, database records, memories,
and drive-backed journals.

## Archive coordination

Compatible [Canalave](cylibrarian.md#analysis) can pause requests and unload
CyLLM during ingest. Saved owner switches do not change.
Interrupted ingest requires checking the old archive model server has stopped
before explicit recovery; until then, requests remain disabled.

[Source](https://github.com/serenagrace/cyllm) · [Chat workflow](../local-chat.md) · [Catalog](README.md)
