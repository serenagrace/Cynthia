# Local chat model and voice

Cynthia's [CyLLM plugin](https://github.com/serenagrace/cyllm) can read Twitch
chat and generate replies through a local model served
by [Ollama](https://ollama.com). This integration is optional. It is not a
hosted model API: model inference and configuration use the configured Ollama
server (`llm.url`, default `http://127.0.0.1:11434`).
Install CyLLM and its required plugins as described in
[Plugins](plugins.md) before following this guide.

## Install Ollama

On Arch Linux, install Ollama and enable its service:

```bash
sudo pacman -S ollama
sudo systemctl enable --now ollama.service
```

On Debian/Ubuntu, follow the
[official Linux installation instructions](https://docs.ollama.com/linux).
If using the official installer, download and inspect it before running it:

```bash
curl -fsSLo /tmp/ollama-install.sh https://ollama.com/install.sh
```

After reviewing `/tmp/ollama-install.sh`, run:

```bash
sh /tmp/ollama-install.sh
sudo systemctl enable --now ollama.service
```

Then fetch the default model and verify that the server responds:

```bash
ollama pull llama3.2:3b
curl --fail http://127.0.0.1:11434/api/tags
```

The 3B model with a 4096-token context uses about 2.5 GB of VRAM. To constrain
Ollama to one loaded model and one concurrent request, an optional systemd
override is:

```ini
[Service]
Environment="OLLAMA_MAX_LOADED_MODELS=1"
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_KEEP_ALIVE=30m"
```

The voice integration uses Piper TTS and an OBS source named `Cynthia Voice`.
Piper inference runs on CPU. The voice is included in OBS output, not the
WebRTC browser viewer.

`piper-tts` is installed with CyLLM; no separate system Piper executable or
Python extra is required. Use owner-only `/llm voices` to list voices and
`/llm setvoice` to select one; `/llm tts` tests synthesis. Initial voice use
downloads its model, so allow outbound access and space in the voice cache.
OBS and its browser/media sources must be configured for stream playback;
see [optional system packages](getting-started.md#optional-system-packages-and-services).

## Twitch authorization

Set `TWITCH_CHANNEL` and authorize the broadcaster with `/twitch auth` to
enable Twitch API features. The model's chat listener uses the channel and a
valid Twitch authorization. To post replies under a separate Twitch bot
account:

1. Create the bot account and run owner-only `/twitch botauth`.
2. Open the approval link in a private browser window signed in as that bot
   account.
3. Keep `twitch_chat_token.json` private in the bot working directory.

When authorized, the bot account is used for chat; replies still appear in the
configured channel. If its token is invalid or expires, the bot reports a
posting error rather than falling back to the broadcaster account.

## Controls

All `/llm` controls are owner-oriented; use them in the owner's DMs.

| Command | Purpose |
| --- | --- |
| `/llm switch [name] [enabled]` | Inspect or toggle `listen`, `learn`, `speak`, `events`, `voice`, `talk`, or all switches. |
| `/llm say`, `/event`, `/trigger`, `/moderate` | Test reply generation, an event, reply eligibility, or filtering. |
| `/llm state`, `/chat`, `/log`, `/filtered` | Inspect model state, recent chat, decisions, or filtered drafts. |
| `/llm prompt [default]`, `/context`, `/show`, `/sysprompt` | Edit or inspect persona and context. |
| `/llm memory`, `/memories`, `/learn` | View/edit chatter memory and apply a memory update. |
| `/llm teach`, `/lessons`, `/unlearn` | Manage lessons. |
| `/llm tts`, `/voices`, `/setvoice` | Test speech and inspect/select Piper voices. |
| `/llm reset`, `/status` | Clear the test conversation or inspect Ollama/GPU state. |

The master `llm.enabled` switch disables all behavior. `listen` and `learn`
default on; `speak`, spontaneous `events`, `voice`, and owner free-form `talk`
default off. Prompt/context edits made with commands are saved to
`config.yaml` at shutdown.

## Reply behavior and safety

Mentions and recent follow-up questions receive a reply attempt; other
questions, short messages, and ordinary chat use configured probabilities.
Cooldowns, per-chatter throttles, repetition checks, and hard post-rate caps
limit output. Parenthesized text is removed before model input, which can be
used to talk without the bot hearing the parenthetical portion. Event remarks
are independent of normal replies and are off by default.

Generated replies pass safety and repetition filters and are bounded to
Twitch's 500-character limit. When a draft fails, it can be regenerated up to
three times. The owner can be notified of blocked replies and review recent
filters in `/llm filtered`. No model output should be treated as guaranteed
safe; leave public speaking disabled until its prompt and behavior have been
tested in a private setting.

The streamer is treated as trusted input. Chatter memories are based on
first-person statements; claims about other people are treated as unconfirmed.
The bot uses stated pronouns or sufficiently repeated evidence, and learns
nicknames after multiple uses. Review memory before relying on it; use
`/llm memory` to inspect and edit notes.

## Memory and journal

When `learn` is enabled, chatter notes are updated in batches or after a period
of inactivity. Recent messages, notes, and lessons can be included in model
context. Chat journaling is written to
`chat_journal/YYYY-MM-DD.jsonl` on the drive and records messages, decisions,
prompts, drafts, and replies. Journals can contain personal information and
should be stored and retained accordingly. Disable learning or protect the
drive if this data is not desired.

## Configuration reference

See CyLLM’s `examples/config.example.yaml` for representative settings and its manifest for complete defaults. The most useful groups are:

| Settings | Purpose |
| --- | --- |
| `llm.url`, `llm.model`, `llm.num_ctx` | Ollama location, model, and context size. Larger contexts use more memory. |
| `llm.enabled`, `llm.listen`, `llm.learn`, `llm.speak`, `llm.events`, `llm.voice.enabled`, `llm.owner_talk` | Master and behavior switches. |
| `llm.system_prompt`, `llm.context` | Persona and extra notes. |
| `llm.reply_*_chance`, `llm.followup_seconds`, `llm.streamer_*` | Reply eligibility and streamer-specific behavior. |
| `llm.reply_*_seconds`, `llm.user_cooldown_seconds`, `llm.mention_cooldown_seconds` | Overall and per-user pacing. |
| `llm.max_posts_per_minute`, `llm.max_posts_per_10_minutes` | Hard chat rate caps; `0` disables the respective cap. |
| `llm.event_*`, `llm.idle_minutes` | Event and idle remarks. |
| `llm.allowed_words`, `llm.blocked_words`, `llm.notify_filtered` | Filter exceptions/additions and owner notifications. |
| `llm.memory_*`, `llm.*_history` | Memory update cadence and context history. |
| `llm.max_tokens`, `llm.temperature` | Reply length and sampling behavior. |
| `llm.voice.name`, `llm.voice.loudness`, `llm.voice.speed` | Piper voice and output level. |

The default `llm.model` is `llama3.2:3b`; the default context size is 4096
tokens, temperature 0.85, and maximum reply length 80 tokens. Tune settings
gradually and monitor `/llm log`, `/llm state`, and owner alerts.
