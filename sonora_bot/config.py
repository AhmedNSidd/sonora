"""Settings, all from environment variables (see .env.example)."""
import os
import sys
from dataclasses import dataclass


@dataclass
class Config:
    bot_token: str
    owner_id: int
    spotify_client_id: str
    spotify_client_secret: str
    encryption_key: str
    public_url: str                 # e.g. https://sonora.example.com, no trailing slash
    # "invite": the owner lets people in one at a time, as Spotify's Personal tier requires.
    # "open": anyone can connect. Only works once Spotify grants the app Business access.
    access: str = "invite"
    max_users: int = 5              # Spotify's Personal tier limit, not counting the owner
    db_path: str = "/data/sonora.db"
    port: int = 8080
    # Seconds
    poll: float = 30                # between looks at what someone's playing, at most
    poll_fast: float = 15           # and at least, while requests stay within spotify_budget
    play_first: float = 15          # how far into a song they have to be to show it, so skipped ones never are
    poll_idle: float = 60           # once the normal photo is back; saves Spotify requests
    restore_after: float = 600      # silence before the normal photo comes back
    update_cooldown: float = 120    # between changes of someone's photo, after Telegram has refused any for going too fast
    cooldown_fast: float = 70       # and until then. No lower: taking a card down needs fresh_after to have passed
    settle: float = 1               # between looks while Telegram catches up with a photo change
    fresh_after: float = 65         # Telegram may repeat its last answer about a photo for 60 seconds
    # Spotify requests a minute for everyone together. Its real quota is unpublished, shared by all of a developer's
    # apps, and going over it can mean hours without songs. See the usage and limits tables for how we're doing.
    spotify_budget: float = 12
    careful_for: float = 7 * 86400  # how long to go at the slow speeds after Spotify or Telegram says it's too much
    # Overridden by the tests
    telegram_api: str = "https://api.telegram.org"
    spotify_api: str = "https://api.spotify.com"
    spotify_accounts: str = "https://accounts.spotify.com"

    @property
    def rain_clip(self):
        """A short loop of rain on black, kept beside the database. Without one there's no Rain style."""
        path = os.path.join(os.path.dirname(self.db_path), "rain.mp4")
        return path if os.path.exists(path) else None

    @property
    def redirect_uri(self):
        return self.public_url + "/spotify/callback"


def from_env():
    names = {"bot_token": "BOT_TOKEN", "owner_id": "OWNER_ID", "spotify_client_id": "SPOTIFY_CLIENT_ID",
             "spotify_client_secret": "SPOTIFY_CLIENT_SECRET", "encryption_key": "ENCRYPTION_KEY",
             "public_url": "PUBLIC_URL"}
    values = {field: os.environ.get(env, "").strip() for field, env in names.items()}
    missing = [names[f] for f, v in values.items() if not v]
    if missing:
        sys.exit("Missing settings: " + ", ".join(missing) + ". See .env.example.")
    if not values["owner_id"].isdigit():
        sys.exit("OWNER_ID must be your numeric Telegram user ID.")
    values["owner_id"] = int(values["owner_id"])
    values["public_url"] = values["public_url"].rstrip("/")
    if not values["public_url"].startswith("https://"):
        sys.exit("PUBLIC_URL must start with https://")
    access = os.environ.get("ACCESS", "invite").strip().lower()
    if access not in ("invite", "open"):
        sys.exit("ACCESS must be invite or open.")
    return Config(**values, access=access, max_users=int(os.environ.get("MAX_USERS", "5")),
                  spotify_budget=float(os.environ.get("SPOTIFY_BUDGET", "12")),
                  db_path=os.environ.get("DB_PATH", "/data/sonora.db"))
