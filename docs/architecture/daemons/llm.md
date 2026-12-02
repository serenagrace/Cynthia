# LLM daemon

**Source:** [CyLLM](https://github.com/serenagrace/cyllm) — `LLMDaemon` and its model, memory,
moderation, prompting and voice implementation.

## Responsibility and task model

`LLMDaemon` connects Twitch chat events to the configured model and optional
voice output. It uses a single bounded message queue (capacity 500) and one
worker to serialize replies and switching actions rather than allowing every
chat event to start a concurrent model request. The worker can handle
moderation, memory/journal updates, and optional responses according to the
active configuration and channel state.

The daemon owns background event and memory loops (approximately two seconds and
60 seconds, respectively) and cancels them on shutdown. It tracks active chat,
voice, and switching state, and forwards owner-facing notices through the
bounded Discord adapter. Twitch chat reception belongs to TwitchDaemon;
speech synthesis belongs here, and OBS playback is requested from OBSDaemon.

## Extension and tests

Keep rate-sensitive chat work in the serialized worker and apply queue bounds
before adding new event sources. Do not call a model or synthesis provider
directly from a Discord listener. Keep user-facing safety, provider
configuration, and data retention documented in the
[local chat guide](../../local-chat.md). Add focused tests for queue ordering,
moderation, or provider-independent behavior in `tests/`; do not require live
Discord/Twitch credentials for ordinary unit tests.
