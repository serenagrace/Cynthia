"""Default environment, bot configuration, context, and permission values."""

from cynthia.utils.config import Config


class Defaults:
    """Container for default configuration and permission mappings."""

    env = {
        "DISCORD_BOT_TOKEN": None,
        "OTP_SECRET": None,
        "DRIVE_PATH": None,
        "ELGATO_USB_ID": None,
        "SYNC_GUILD_ID": None,
        "STATUS_HOSTS": None,
        "CYNX_PASSPHRASE": None,
        "YTDL_COOKIES_FILE": None,
        # obs-websocket (OBS 28+): Tools > WebSocket Server Settings
        "OBS_WS_HOST": None,
        "OBS_WS_PORT": None,
        "OBS_WS_PASSWORD": None,
        # Stream key OBS uses; TWITCH_STREAM_KEY takes precedence for /twitch
        "OBS_STREAM_KEY": None,
        "TWITCH_STREAM_KEY": None,
        # Channel name for /twitchurl and the chat overlay
        "TWITCH_CHANNEL": None,
        # Twitch app credentials (dev.twitch.tv) for setting the title and category
        "TWITCH_CLIENT_ID": None,
        "TWITCH_CLIENT_SECRET": None,
    }
    config = Config(
        {
            "main": {"debug": False},
            "bot": {
                "silent": False,
                "owner": None,
                "drive_path": None,
                # systemd units checked by /status
                "status_services": ["cynthia.service"],
            },
            "obs": {
                "scene": "Cynthia",
                "layout_file": "obs_layout.yaml",
                "bitrate_kbps": 6000,
                # restart before Twitch's broadcast limit; 0 disables
                "restart_hours": 24,
                # stop prolonged no-signal broadcasts; 0 disables
                "no_signal_stop_minutes": 10,
                # overlay fallback includes encode, OBS buffering and decode
                "overlay_lag_ms": 1700,
                "auto_sync": True,
            },
            "obsfeed": {
                # True follows OBS, "always" feeds regardless, False disables.
                "enabled": True,
                "port": 5000,
                "bitrate": "50M",
                # rates: 15/24/30/60; heights: 480/720/1080
                "fps": 60,
                "height": 1080,
                "delay_ms": 1000,
            },
            "twitch": {
                # fixed chat messages, not model replies; "" disables
                "reboot_message": "be right back, rebooting real quick!",
                "goodbye_message": "that's all for now, thanks for hanging out! bye!",
                "auto_clip": True,
                # delay after the shiny reaches the OBS input visualizer
                "clip_delay_seconds": 10,
                "auto_info": True,
                "info_confirm_seconds": 60,
                # detected game title -> Twitch category name or id
                "categories": {},
                # owner DMs are independent of stream/model state
                "forward_chat": True,
            },
            "cynx": {
                # CyNX discovery shares the command port number over UDP.
                "enabled": True,
                "auto_connect": True,
                "command_port": 3140,
                "macro_port": 3141,
                "discovery_timeout": 1.0,
                "discovery_interval": 2.0,
                "heartbeat_interval": 1.0,
            },
            "uvc": {
                # unchanged picture with frames arriving; 0 disables recovery
                "freeze_seconds": 120,
            },
            "cv": {},
            "nxbt": {
                # restart the looping macro 5s after an encounter
                "encounter_reset": True,
                "failsafe_macros": ["screen_record"],
            },
            "cystream": {
                "fps": 30,
                "height": 720,
                # video holdback so audio can buffer smoothly
                "delay_ms": 1000,
            },
            "webrtc": {
                # MediaMTX is optional; viewers fall back to MJPEG.
                "enabled": True,
                "port": 8889,
                "media_port": 8189,
                "api_port": 9997,
                "ingest_port": 5100,
                "bitrate": "8M",
                # public IPs or hostnames advertised to off-LAN viewers
                "hosts": [],
            },
            "audio": {},
            "llm": {
                "url": "http://127.0.0.1:11434",
                "model": "llama3.2:3b",
                # empty uses the built-in persona; /llm prompt edits it
                "system_prompt": "",
                # notes below the persona; /llm context edits them
                "context": "",
                "max_tokens": 80,
                "temperature": 0.85,
                # tokens for state, memories and lessons (~2.5 GB VRAM with 3B)
                "num_ctx": 4096,
                "lessons_max": 40,
                "owner_history": 12,
                "owner_talk": False,
                # /llm switch all toggles enabled; off disables every switch
                "enabled": True,
                "listen": True,
                "learn": True,
                "speak": False,
                "events": False,
                "voice": {
                    "enabled": False,
                    # Piper runs on the CPU; /llm voices lists models
                    "name": "en_US-amy-medium",
                    "speaker": None,
                    "speed": 1.0,
                    # normalized dBFS; the game feed averages about -29
                    "loudness": -20,
                    # extra OBS voice-source volume
                    "stream_volume": 1.0,
                },
                "speak_offline": False,
                # chat context: recent lines, history, mentioned memories, names
                "context_messages": 8,
                "user_history": 8,
                "mentioned_memories": 3,
                "present_names": 10,
                "pokedex_facts": 6,
                "bot_names": ["cynthia"],
                "ignored_chatters": [
                    "streamelements",
                    "nightbot",
                    "streamlabs",
                    "moobot",
                ],
                "allowed_words": [],
                "blocked_words": [],
                "reply_mention_chance": 1.0,
                "reply_question_chance": 0.5,
                "reply_short_chance": 0.03,
                "reply_random_chance": 0.05,
                # overall cooldown varies on a bell curve (mean ± 2x jitter)
                "reply_min_seconds": 9,
                "reply_jitter_seconds": 2.5,
                "reply_cooldown_seconds": 30,
                "mention_cooldown_seconds": 5,
                # each excess mention multiplies reply chance by spam_factor
                "mention_window_seconds": 60,
                "mention_spam_free": 2,
                "mention_spam_factor": 0.5,
                "user_cooldown_seconds": 20,
                # hard posting caps (shiny news exempt); 0 disables
                "max_posts_per_minute": 4,
                "max_posts_per_10_minutes": 20,
                "followup_seconds": 90,
                "reply_followup_chance": 1.0,
                # quiet chat and silence boost replies; short lines exempt
                "quiet_window_seconds": 180,
                "busy_chatters": 5,
                "silence_boost_seconds": 900,
                "streamer_boost": 0.15,
                "streamer_question_chance": 1.0,
                "event_shiny_chance": 1.0,
                "event_watchdog_chance": 0.75,
                "event_failsafe_chance": 0.5,
                "event_encounter_chance": 0.05,
                "event_idle_chance": 1.0,
                "event_cooldown_seconds": 60,
                "idle_minutes": 20,
                # similarity threshold and chance retained per repeat
                "repeat_similarity": 0.8,
                "repeat_input_factor": 0.3,
                "repeat_allow_chance": 0.2,
                # owner notifications and mistake history in the prompt
                "notify_filtered": True,
                "notify_repetition": False,
                "notify_seconds": 60,
                "mistake_hours": 24,
                # chatter memory: batch size, idle update, maximum characters
                "memory_batch": 6,
                "memory_idle_minutes": 15,
                "memory_max_chars": 500,
            },
        }
    )
    context = {}
    perms = {
        "privileged": [],
        "nxbt": [],
        "drive": [],
        "owners": [],
        "admins": [],
        "allowed_commands": [],
    }
