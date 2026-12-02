"""Default environment, bot configuration, and permission values."""

from cynthia.utils.config import Config


class Defaults:
    """Container for generic configuration and permission mappings."""

    env = {
        "DISCORD_BOT_TOKEN": None,
        "OTP_SECRET": None,
        "DRIVE_PATH": None,
        "SYNC_GUILD_ID": None,
        "STATUS_HOSTS": None,
    }
    config = Config(
        {
            "main": {"debug": False},
            "bot": {
                "silent": False,
                "owner": None,
                "drive_path": None,
                "status_services": ["cynthia.service"],
            },
        }
    )
    context = {}
    perms = {
        "privileged": [],
        "drive": [],
        "owners": [],
        "admins": [],
        "allowed_commands": [],
    }
