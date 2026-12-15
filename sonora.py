""" Sonora: your music within earshot.
Shows what you're playing on Spotify in your Telegram profile photo and bio.

Based on tgbiofy by elpideus <elpideus@gmail.com> (v1.4, https://github.com/elpideus/tgbiofy),
modified by Ahmed Siddiqui. Licensed under the GNU GPL v3; see LICENSE.

Usage:
  sonora                 run (the default)
  sonora login           first-time setup: sign in to Telegram and connect Spotify
  sonora login spotify   reconnect Spotify only (safe while Sonora is running)
"""

from telethon.tl.functions.photos import UploadProfilePhotoRequest, DeletePhotosRequest
from telethon.tl.functions.account import UpdateProfileRequest
from telethon import TelegramClient, events
from datetime import datetime, timedelta

from telethon.tl.functions.users import GetFullUserRequest
from termcolor import colored
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import urllib.request
import urllib.parse
import configparser
import io
import json
import re
import textwrap
import spotipy
import asyncio
import secrets
import html
import time
import os
import sys
from aiohttp import web
import segno
try:
    import zxingcpp  # used to check each QR code still scans with the logo in it
except ImportError:
    zxingcpp = None

# Code and its assets live next to this file; config, logins and state live in the
# working directory (/data in the Docker image).
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = "config.ini"

config = configparser.ConfigParser()
if not config.read(CONFIG_FILE):
    sys.exit(f"No {CONFIG_FILE} in {os.getcwd()}. Copy config.example.ini to {CONFIG_FILE} and fill it in.")
if not config.has_section("!SETTINGS!"):
    config.add_section("!SETTINGS!")
try:
    client = TelegramClient(
        'default',
        int(config["!USER!"]["tg_api_id"]),
        config["!USER!"]["tg_api_hash"])
    sp = spotipy.Spotify(auth_manager=spotipy.SpotifyOAuth(scope="user-read-currently-playing",
                                                           client_id=config["!SPOTIFY!"]["client"],
                                                           client_secret=config["!SPOTIFY!"]["secret"],
                                                           redirect_uri=config["!SPOTIFY!"]["redirect"],
                                                           open_browser=False
                                                           ))
except (KeyError, ValueError) as e:
    sys.exit(f"{CONFIG_FILE} is missing or has a bad value for {e}. Compare it with config.example.ini.")
working = True

FONT_BOLD = os.path.join(APP_DIR, "fonts", "Montserrat-Bold.ttf")
FONT_REGULAR = os.path.join(APP_DIR, "fonts", "Montserrat-Regular.ttf")


NOW_PLAYING_MARKER = ".now_playing_photo"  # exists while a now-playing photo is up


def clear_marker():
    try:
        os.remove(NOW_PLAYING_MARKER)
    except OSError:
        pass


TG_TIMEOUT = 30  # Max seconds to wait on any Telegram request; guards against wedged connections


async def tg(coro):
    """Run a Telethon request with a hard timeout so a wedged connection can't hang the loop forever."""
    return await asyncio.wait_for(coro, timeout=TG_TIMEOUT)


def log(msg, color="white"):
    print(datetime.now().strftime("%H:%M:%S > ") + colored(msg, color))


# --- Spotify token expiry alerts -------------------------------------------------
# Spotify refresh tokens die 180 days after authorization. The login records when that
# happened; Sonora sends a reminder daily during the last week, and daily while the login
# is missing or rejected. Alerts are optional and go to Pushover ([!PUSHOVER!]) or an
# Apprise API server ([!SETTINGS!] apprise_url). With neither set they only go to the log.
# If the Spotify redirect URI is a public address that reaches Sonora's port 8080, the
# alert carries a one-tap "Reconnect Spotify" link; otherwise it says to run login again.
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
AUTHORIZED_AT_FILE = ".spotify_authorized_at"
TOKEN_LIFETIME_DAYS = 180
WARN_DAYS_BEFORE = 7
OAUTH_STATE_FILE = ".oauth_state"
CALLBACK_PORT = 8080  # serves /callback for the optional one-tap reconnect link
AUTH_DEAD_POLL_INTERVAL = 600  # Back off to 10 min while the token is dead
RELOGIN_HINT = "Run: docker compose exec sonora sonora login spotify"


def notify(title, body, url=None, url_title="Reconnect Spotify"):
    """Send a notification, optionally with a tappable link. Never raises."""
    try:
        pushover = config["!PUSHOVER!"] if config.has_section("!PUSHOVER!") else {}
        apprise_url = config.get("!SETTINGS!", "apprise_url", fallback="").strip()
        if pushover.get("token") and pushover.get("user"):
            data = urllib.parse.urlencode({
                "token": pushover["token"], "user": pushover["user"],
                "title": title, "message": body,
                **({"url": url, "url_title": url_title} if url else {}),
            }).encode()
            urllib.request.urlopen(PUSHOVER_URL, data=data, timeout=15).read()
        elif apprise_url:
            req = urllib.request.Request(
                apprise_url,
                data=json.dumps({"title": "Sonora: " + title,
                                 "body": body + (f"\n\n{url_title}: {url}" if url else ""),
                                 "tag": "all"}).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=15).read()
        else:
            return
        log(f"[NOTIFY] {title}", "yellow")
    except Exception as e:
        log(f"Notification failed: {e}", "red")


def link_is_tappable():
    """True when the Spotify redirect URI is a real address, so a login link works from a phone."""
    host = urllib.parse.urlparse(config["!SPOTIFY!"]["redirect"]).hostname or ""
    return host not in ("127.0.0.1", "localhost", "::1")


def spotify_days_left():
    """Days until the Spotify refresh token expires, or None if the auth date is unknown."""
    try:
        with open(AUTHORIZED_AT_FILE) as f:
            authorized_at = datetime.fromisoformat(f.read().strip())
    except (OSError, ValueError):
        return None
    age = datetime.now(authorized_at.tzinfo) - authorized_at
    return TOKEN_LIFETIME_DAYS - age.days


expiry_warned_on = None  # date of the last expiry reminder (one per day)
login_alerted_on = None  # date of the last "not connected" alert (one per day)
auth_dead = False
spotify_reconnected = asyncio.Event()


class NeedsLogin(Exception):
    pass


def oauth_state():
    """One-time secret that ties a Spotify login link to this server. Rotated after each login."""
    try:
        with open(OAUTH_STATE_FILE) as f:
            state = f.read().strip()
    except OSError:
        state = ""
    if not state:
        state = secrets.token_urlsafe(24)
        with open(OAUTH_STATE_FILE, "w") as f:
            f.write(state)
    return state


def connect_url():
    return sp.auth_manager.get_authorize_url(state=oauth_state())


def check_expiry():
    global expiry_warned_on
    days_left = spotify_days_left()
    if auth_dead or days_left is None or days_left > WARN_DAYS_BEFORE:
        return
    today = datetime.now().date()
    if expiry_warned_on == today:
        return
    expiry_warned_on = today
    when = "today" if days_left <= 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
    log(f"Spotify access expires {when}. {RELOGIN_HINT}", "yellow")
    if link_is_tappable():
        notify("Spotify access expires " + when,
               "Spotify only allows 6 months per login. Tap Reconnect Spotify to renew.",
               url=connect_url())
    else:
        notify("Spotify access expires " + when,
               f"Spotify only allows 6 months per login. To renew: {RELOGIN_HINT}")


def alert_needs_login():
    global login_alerted_on
    today = datetime.now().date()
    if login_alerted_on == today:
        return
    login_alerted_on = today
    log(f"Spotify not connected. {RELOGIN_HINT}", "yellow")
    if link_is_tappable():
        notify("Spotify isn't connected",
               "Your profile isn't showing your music. Tap Reconnect Spotify to fix it.",
               url=connect_url())
    else:
        notify("Spotify isn't connected",
               f"Your profile isn't showing your music. To fix it: {RELOGIN_HINT}")


async def wait_for_reconnect(seconds):
    """Sleep, but wake up as soon as a login comes through."""
    try:
        await asyncio.wait_for(spotify_reconnected.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    spotify_reconnected.clear()


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sonora</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:-apple-system,system-ui,sans-serif;background:#f4f3ef;color:#1f1e1c}}
.c{{text-align:center;padding:40px 28px;max-width:340px}}
.i{{width:64px;height:64px;margin:0 auto 14px}} .i svg{{width:100%;height:100%;display:block}}
h1{{font-size:26px;margin:0;font-weight:600}} .t{{color:#6b6963;margin:4px 0 26px}}
.s{{display:inline-block;padding:8px 14px;border-radius:8px;font-size:15px;background:{bg};color:{fg}}}
.n{{color:#8a8882;font-size:13px;margin-top:16px}}
@media (prefers-color-scheme:dark){{body{{background:#191918;color:#eceae4}}.t{{color:#a3a19b}}.n{{color:#7d7b76}}}}
</style></head><body><div class="c"><div class="i">{icon}</div><h1>Sonora</h1>
<p class="t">Your music within earshot</p><div class="s">{status}</div><p class="n">{note}</p></div></body></html>"""


try:
    with open(os.path.join(APP_DIR, "assets", "sonora.svg")) as f:
        ICON_SVG = f.read()
except OSError:
    ICON_SVG = ""


def page(status, note, ok=True, code=200):
    bg, fg = ("#dff3e4", "#1d6b35") if ok else ("#fbe3e3", "#9b2c2c")
    body = PAGE.format(status=html.escape(status), note=html.escape(note), bg=bg, fg=fg, icon=ICON_SVG)
    return web.Response(text=body, content_type="text/html", status=code)


async def spotify_callback(request):
    """Spotify sends the user here after they approve. Saves the new login."""
    global auth_dead, expiry_warned_on, login_alerted_on
    q = request.query
    if not secrets.compare_digest(q.get("state", ""), oauth_state()):
        return page("This link has expired", "Use the newest Reconnect Spotify link from Sonora.", ok=False, code=403)
    if "error" in q or not q.get("code"):
        return page("Spotify wasn't connected", "Tap the link again to retry.", ok=False, code=400)
    try:
        await asyncio.to_thread(save_spotify_login, q["code"])
    except Exception as e:
        log(f"Spotify login failed: {e}", "red")
        return page("Couldn't connect Spotify", "Tap the link again to retry.", ok=False, code=502)
    auth_dead = False
    expiry_warned_on = login_alerted_on = None
    spotify_reconnected.set()
    due = datetime.now().astimezone() + timedelta(days=TOKEN_LIFETIME_DAYS)
    log("Spotify connected.", "green")
    return page("Spotify connected", f"Next renewal due {due:%B %-d, %Y}. Sonora will remind you.")


def save_spotify_login(code):
    """Trade the code Spotify sent back for a login, and record when it happened."""
    sp.auth_manager.get_access_token(code, as_dict=False, check_cache=False)
    with open(AUTHORIZED_AT_FILE, "w") as f:
        f.write(datetime.now().astimezone().isoformat(timespec="seconds") + "\n")
    try:
        os.remove(OAUTH_STATE_FILE)  # each link works once
    except OSError:
        pass


async def start_callback_server():
    app = web.Application()
    app.router.add_get("/callback", spotify_callback)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", CALLBACK_PORT).start()


def draw_text_with_shadow(draw, position, text, font, fill, shadow_color=(0, 0, 0, 180), shadow_offset=2, shadow_blur=6, **kwargs):
    """Draw text with a soft shadow for readability on varying backgrounds."""
    x, y = position
    # Draw shadow layers for a soft glow effect
    for offset in range(shadow_blur, 0, -2):
        shadow_alpha = int(shadow_color[3] * (1 - offset / shadow_blur))
        draw.multiline_text((x + shadow_offset, y + shadow_offset + offset // 2),
                            text, font=font, fill=(*shadow_color[:3], shadow_alpha), **kwargs)
    # Draw main text
    draw.multiline_text(position, text, font=font, fill=fill, **kwargs)


# Title cleanup: Spotify titles carry extras in brackets or after " - ". Each extra is one of:
#   credits    "(feat. X, Y)" / "(with X)"         -> moved to the details line, max 2 names
#   recording  "(Live)" / "- Jamie Jones Remix"     -> moved to the details line (a different recording)
#   release    "[From GTAVI]" / "- 2011 Remaster"   -> dropped (same recording, release noise)
#   anything else                                   -> left in the title untouched
# A bracket at the very start is part of the name ("(I Can't Get No) Satisfaction") and is never touched.
_FEAT = re.compile(r"^(?:feat\.?|ft\.?|featuring|with)\s+(.+)$", re.I)
_ALWAYS_RECORDING = re.compile(r"\blive\b|taylor's version", re.I)
_RELEASE = re.compile(r"\b(?:from|remaster(?:ed)?|radio edit|single version|album version|radio version|"
                      r"original mix|mono|stereo|deluxe|bonus|explicit|clean)\b", re.I)
_RECORDING = re.compile(r"\b(?:acoustic|unplugged|demo|remix|mix|version|sped up|slowed|instrumental|"
                        r"session|recorded)\b", re.I)


def _credit_names(text, artists):
    """Split a credits string into names, using Spotify's artist names so
    "King Gizzard & the Lizard Wizard" stays whole and "sza" becomes "SZA"."""
    found, rest = [], text
    for a in artists:
        m = re.search(re.escape(a), rest, re.I)
        if m:
            found.append((m.start(), a))
            rest = rest[:m.start()] + " " * len(a) + rest[m.end():]
    leftover = [x.strip() for x in re.split(r",|&|\band\b", rest) if x.strip()]
    return [a for _, a in sorted(found)] + leftover


def split_title(name, artists):
    """Returns (title, recording_tags, featured_names). Credits come from the title text,
    not Spotify's artist list, which also holds co-leads and oddities like "Grand Theft Auto VI"."""
    title, extras = name, []
    for m in re.finditer(r"(?<!^)\s*[\(\[]([^\)\]]+)[\)\]]", name):
        extras.append((m.group(0), m.group(1).strip()))
    dash = re.search(r"\s-\s([^\(\)\[\]]+)$", name)
    if dash:
        extras.append((dash.group(0), dash.group(1).strip()))

    tags, feats = [], []
    for raw, inner in extras:
        f = _FEAT.match(inner)
        if f:
            feats += _credit_names(f.group(1), artists[1:])
        elif _ALWAYS_RECORDING.search(inner):
            tags.append(inner)
        elif _RELEASE.search(inner):
            pass
        elif _RECORDING.search(inner):
            tags.append(inner)
        else:
            continue  # unknown: leave it in the title
        title = title.replace(raw, "", 1)
    title = re.sub(r"\s{2,}", " ", title).strip()
    return (title or name), tags, feats


def details_line(tags, feats, names):
    parts = list(tags)
    if feats:
        parts.append("with " + ", ".join(feats[:names]) + (" and more" if len(feats) > names else ""))
    return " · ".join(parts)


def create_now_playing_image(album_art_path, song_name, artist_name, output_path="nowplaying.jpg", tags=(), feats=(), qr_url=None):
    """Create a blurred album art image with song name, artist and a quiet details line overlaid."""
    img = Image.open(album_art_path).convert("RGBA")
    # Resize to a square suitable for Telegram profile pics
    img = img.resize((800, 800), Image.LANCZOS)
    # Apply blur — enough to soften but keep colors recognizable
    img = img.filter(ImageFilter.GaussianBlur(radius=8))
    # Dark overlay for consistent text readability
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 115))
    img = Image.alpha_composite(img, overlay).convert("RGBA")

    draw = ImageDraw.Draw(img)

    # Load fonts
    try:
        font_label = ImageFont.truetype(FONT_BOLD, 28)
        font_song = ImageFont.truetype(FONT_BOLD, 64)
        font_artist = ImageFont.truetype(FONT_REGULAR, 44)
        font_details = ImageFont.truetype(FONT_REGULAR, 30)
    except (OSError, IOError):
        font_label = ImageFont.load_default()
        font_song = ImageFont.load_default()
        font_artist = ImageFont.load_default()
        font_details = ImageFont.load_default()

    def width(text, font):
        box = draw.multiline_textbbox((0, 0), text, font=font)
        return box[2] - box[0]

    # Details line: up to two featured names; drop to one if it won't fit on a single line
    details = details_line(tags, feats, 2)
    if feats and width(details, font_details) > 720:
        details = details_line(tags, feats, 1)
    if width(details, font_details) > 720:
        details = textwrap.fill(details, width=40)

    # (text, font, colour, gap below) top to bottom
    rows = [("CURRENTLY LISTENING TO", font_label, (200, 200, 200, 220), 16),
            (textwrap.fill(song_name, width=18), font_song, (255, 255, 255, 255), 24),
            (f"by {artist_name}", font_artist, (255, 255, 255, 217), 18)]
    if details:
        rows.append((details, font_details, (255, 255, 255, 150), 0))

    boxes = [draw.multiline_textbbox((0, 0), text, font=font) for text, font, _, _ in rows]
    heights = [b[3] - b[1] for b in boxes]
    total_h = sum(heights) + sum(gap for *_, gap in rows[:-1])

    # Center the text block vertically (slightly below center for circular crop)
    y = (800 - total_h) // 2 + 40
    for (text, font, fill, gap), box, h in zip(rows, boxes, heights):
        draw_text_with_shadow(draw, ((800 - (box[2] - box[0])) / 2, y), text,
                              font=font, fill=fill, align="center")
        y += h + gap

    if qr_url:
        img = add_qr(img, qr_url)
    img.convert("RGB").save(output_path, "JPEG", quality=95)
    return output_path


# QR code of the song link, bottom-right corner of the now-playing photo ([!SETTINGS!] qr).
# The circle crop hides it in thumbnails; it shows when someone opens the full photo.
# Frosted white tile, terracotta code, Sonora ripple mark in the centre (error level H).
# Every code is decoded at half size before use; if the mark makes it unreadable,
# it falls back to a plain code without the mark.
QR_MARK = os.path.join(APP_DIR, "assets", "qr-mark.png")
QR_INK = (138, 58, 18)
QR_TILE, QR_MARGIN, QR_PAD = 148, 14, 8  # tile size picked by decode tests on 12 songs
QR_MARK_SIZE, QR_CLEAR = 0.37, 0.20  # mark width and cleared radius, as fractions of the code
SS = 4  # supersampling for smooth edges


def _rounded(w, h, radius, fill):
    t = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    ImageDraw.Draw(t).rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), radius=radius * SS, fill=fill)
    return t.resize((w, h), Image.LANCZOS)


def _qr_code(size, url, with_mark):
    matrix = segno.make(url, error="h" if with_mark else "m").matrix
    n = len(matrix)
    S = size * SS
    cell = S / n
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    ink = (*QR_INK, 255)
    eyes = [(0, 0), (0, n - 7), (n - 7, 0)]

    def in_eye(r, c):
        return any(er <= r < er + 7 and ec <= c < ec + 7 for er, ec in eyes)

    for r, row in enumerate(matrix):
        for c, v in enumerate(row):
            if not v or in_eye(r, c):
                continue
            x, y = c * cell, r * cell
            if with_mark and ((x + cell / 2 - S / 2) ** 2 + (y + cell / 2 - S / 2) ** 2) ** .5 < S * QR_CLEAR:
                continue
            d.rounded_rectangle((x, y, x + cell, y + cell), radius=cell * 0.3, fill=ink)
    for er, ec in eyes:
        x, y = ec * cell, er * cell
        d.rounded_rectangle((x, y, x + 7 * cell, y + 7 * cell), radius=cell * 2.2, fill=ink)
        d.rounded_rectangle((x + cell, y + cell, x + 6 * cell, y + 6 * cell), radius=cell * 1.5, fill=(0, 0, 0, 0))
        d.rounded_rectangle((x + 2 * cell, y + 2 * cell, x + 5 * cell, y + 5 * cell), radius=cell * 1.0, fill=ink)
    im = im.resize((size, size), Image.LANCZOS)
    if with_mark:
        ms = int(size * QR_MARK_SIZE)
        mark = Image.open(QR_MARK).convert("RGBA").resize((ms, ms), Image.LANCZOS)
        im.alpha_composite(mark, ((size - ms) // 2, (size - ms) // 2))
    return im


def _place_qr(card, url, with_mark):
    card = card.copy()
    x0 = card.width - QR_MARGIN - QR_TILE
    box = (x0, x0, x0 + QR_TILE, x0 + QR_TILE)
    shape = _rounded(QR_TILE, QR_TILE, 22, (255, 255, 255, 255)).split()[3]
    card.paste(card.crop(box).filter(ImageFilter.GaussianBlur(10)), box, shape)  # frosted glass
    card.alpha_composite(_rounded(QR_TILE, QR_TILE, 22, (255, 255, 255, 225)), (x0, x0))
    card.alpha_composite(_qr_code(QR_TILE - 2 * QR_PAD, url, with_mark), (x0 + QR_PAD, x0 + QR_PAD))
    return card


def _scans(card, url):
    if zxingcpp is None:
        return True
    buf = io.BytesIO()
    card.convert("RGB").save(buf, "JPEG", quality=95)  # test what actually gets uploaded
    small = Image.open(buf).resize((card.width // 2, card.height // 2), Image.LANCZOS)
    return any(r.text == url for r in zxingcpp.read_barcodes(small))


def add_qr(card, url):
    """Returns the card with a QR code for url. Uses the logo version only if it scans at half size."""
    if os.path.exists(QR_MARK):
        marked = _place_qr(card, url, with_mark=True)
        if _scans(marked, url):
            return marked
        log("[QR] Logo version didn't scan at half size, using the plain code", "yellow")
    return _place_qr(card, url, with_mark=False)


@client.on(events.NewMessage(chats="me"))
async def incoming_message(event):
    global working
    try:
        if "/sonora stop" == event.raw_text:
            working = False
            await tg(event.reply("Sonora has been stopped.", link_preview=False))
        if "/sonora start" == event.raw_text:
            working = True
            await tg(event.reply("Sonora has been started.", link_preview=False))
    except Exception as e:
        log(f"Message handler error: {e}", "red")


async def main():
    """ This function is the main function of the program. """

    await client.connect()
    if not await client.is_user_authorized():
        log("Telegram isn't signed in yet. Run: docker compose run --rm sonora login", "red")
        sys.exit(1)
    await start_callback_server()
    log("Program has been booted.", "green")

    # bio: "link" (song link), "text" (song and artist), or "off" (leave the bio alone)
    bio = config["!SETTINGS!"].get("bio", "link").strip().lower()
    show_qr = config["!SETTINGS!"].getboolean("qr", fallback=False)

    async def set_bio(text, why="Updating bio"):
        if bio == "off":
            return
        try:
            log(f"[TG] {why}", "magenta")
            await tg(client(UpdateProfileRequest(about=text)))
        except Exception as e:
            log(f"Failed to update bio: {e}", "red")
    market = config["!SPOTIFY!"].get("market", "from_token")
    me = await tg(client.get_me())
    currently_playing_song_verify = ""
    timeout = 0
    old_full = await tg(client(GetFullUserRequest(me)))
    current_about = f'{(old_full.full_user.about if old_full.full_user.about is not None else "")}'
    profile_reset = False
    now_playing_photo = None

    # Failsafe: a Spotify link / song in the bio, or the photo marker file, means the
    # previous run stopped without cleaning up
    stale_bio = "open.spotify.com/track" in current_about or current_about.startswith("🎵 ")
    if stale_bio or os.path.exists(NOW_PLAYING_MARKER):
        log("Stale state detected. Cleaning up...", "yellow")
        try:
            photos = await tg(client.get_profile_photos(me, limit=1))
            if photos:
                await tg(client(DeletePhotosRequest(photos)))
                log("Removed stale now-playing photo.", "yellow")
        except Exception as e:
            log(f"Failed to remove stale photo: {e}", "red")
        if stale_bio:
            try:
                await tg(client(UpdateProfileRequest(about="")))
            except Exception as e:
                log(f"Failed to clear bio: {e}", "red")
        clear_marker()
        log("Cleanup complete.", "green")
        old_about = "" if stale_bio else current_about
    else:
        old_about = current_about

    last_update_time = 0
    UPDATE_COOLDOWN = 120  # Minimum seconds between profile updates
    POLL_INTERVAL = 30  # Seconds between Spotify polls

    global auth_dead
    while True:
        check_expiry()
        try:
            if not working:
                if not profile_reset:
                    await set_bio(old_about, "Restoring bio")
                    if now_playing_photo:
                        try:
                            log("[TG] Deleting now-playing photo", "magenta")
                            await tg(client(DeletePhotosRequest([now_playing_photo])))
                        except Exception:
                            pass
                        now_playing_photo = None
                        clear_marker()
                    profile_reset = True
                await asyncio.sleep(POLL_INTERVAL)
                continue

            # Skip Spotify polling if we're still in the update cooldown
            elapsed = time.time() - last_update_time
            if last_update_time > 0 and elapsed < UPDATE_COOLDOWN:
                log(f"[SKIP] Cooldown active ({int(UPDATE_COOLDOWN - elapsed)}s remaining), skipping Spotify poll", "magenta")
                await asyncio.sleep(POLL_INTERVAL)
                continue

            try:
                if sp.auth_manager.cache_handler.get_cached_token() is None:
                    raise NeedsLogin()
                log("[SPOTIFY] Polling currently playing", "magenta")
                current = sp.currently_playing(market)
                auth_dead = False
            except Exception as e:
                if isinstance(e, NeedsLogin) or getattr(e, "error", None) == "invalid_grant":
                    # Login missing, expired or revoked: only the owner tapping the link fixes it.
                    # Fall through as "nothing playing" so the normal bio/photo gets restored.
                    if not auth_dead:
                        log(f"Spotify login needed: {str(e) or 'no saved login'}", "red")
                    auth_dead = True
                    alert_needs_login()
                    current = None
                    timeout = max(timeout, 19)
                else:
                    log(f"Spotify error: {e}", "red")
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

            if current is not None and current.get("item") is not None and currently_playing_song_verify != current["item"]["name"]:
                timeout = 0
                profile_reset = False
                song_name = current["item"]["name"]
                artists = current["item"].get("artists", [])
                artist_name = artists[0]["name"] if artists else "Unknown Artist"
                title, tags, feats = split_title(song_name, [a["name"] for a in artists])

                spotify_url = current["item"].get("external_urls", {}).get("spotify", "")
                await set_bio(spotify_url if bio == "link" else "🎵 " + title + " - " + artist_name)

                # Download album art and create now-playing image
                try:
                    images = current["item"].get("album", {}).get("images", [])
                    if images:
                        album_url = images[0]["url"]
                        urllib.request.urlretrieve(album_url, "album.jpg")
                        create_now_playing_image("album.jpg", title, artist_name, "nowplaying.jpg", tags, feats,
                                                 qr_url=spotify_url if show_qr and spotify_url else None)
                        # Delete previous now-playing photo if one exists
                        if now_playing_photo:
                            log("[TG] Deleting previous now-playing photo", "magenta")
                            await tg(client(DeletePhotosRequest([now_playing_photo])))
                            now_playing_photo = None
                        # Upload new now-playing photo and track it
                        log("[TG] Uploading now-playing photo", "magenta")
                        result = await tg(client(UploadProfilePhotoRequest(file=(await tg(client.upload_file("nowplaying.jpg"))))))
                        now_playing_photo = result.photo
                        open(NOW_PLAYING_MARKER, "w").close()
                    log(f"Now playing: {song_name} by {artist_name}", "cyan")
                except Exception as e:
                    log(f"Photo update error: {e}", "red")

                last_update_time = time.time()
                currently_playing_song_verify = song_name

            elif current is None or current.get("item") is None:
                timeout += 1
            else:
                timeout = 0

            if timeout >= 20 and not profile_reset:
                await set_bio(old_about, "Restoring bio (music stopped)")
                if now_playing_photo:
                    try:
                        log("[TG] Deleting now-playing photo (music stopped)", "magenta")
                        await tg(client(DeletePhotosRequest([now_playing_photo])))
                    except Exception as e:
                        log(f"Photo restore error: {e}", "red")
                    now_playing_photo = None
                    clear_marker()
                profile_reset = True
                # Forget the last song so resuming the same track posts it again.
                currently_playing_song_verify = ""
                log("Music stopped, profile restored.", "yellow")

        except Exception as e:
            log(f"Unexpected error in main loop: {e}", "red")

        if auth_dead:
            await wait_for_reconnect(AUTH_DEAD_POLL_INTERVAL)
        else:
            await asyncio.sleep(POLL_INTERVAL)

def login_spotify():
    """Connect Spotify from a terminal. Works on a machine with no browser: the person opens
    the link anywhere, and pastes back the address Spotify sends them to, even if it fails to load."""
    am = sp.auth_manager
    print("\nSpotify")
    print("1. Open this link in any browser and approve Sonora:\n")
    print("   " + am.get_authorize_url(state=oauth_state()) + "\n")
    print("2. Spotify then sends you to your redirect address. If that page doesn't load,")
    print("   that's expected. Copy the full address from the address bar and paste it here.\n")
    while True:
        try:
            pasted = input("Address: ").strip()
        except (EOFError, KeyboardInterrupt):
            sys.exit("\n   Cancelled. Spotify isn't connected.")
        try:
            state, code = spotipy.SpotifyOAuth.parse_auth_response_url(pasted)
        except Exception as e:
            print(f"   That didn't work ({e}). Paste the whole address, starting with http.")
            continue
        if not code:
            print("   That address has no code in it. Paste the whole address, starting with http.")
            continue
        if state != oauth_state():
            print("   That address is from an older link. Use the link printed above.")
            continue
        break
    try:
        save_spotify_login(code)
    except Exception as e:
        sys.exit(f"   Spotify didn't accept the login ({e}). Check client, secret and redirect in config.ini, then try again.")
    print("   Spotify connected. Spotify logins last 6 months; Sonora will remind you.\n")


async def login_telegram():
    """Sign in to Telegram from a terminal: phone number, the code Telegram sends, and the
    two-step verification password if the account has one."""
    print("\nTelegram")
    print("Sign in with your own account. The code arrives in your Telegram app.\n")
    await client.start()
    me = await client.get_me()
    print(f"   Signed in as {me.first_name or ''} {me.last_name or ''}".rstrip() + ".\n")
    await client.disconnect()


def run_login(args):
    if args[:1] == ["spotify"]:
        login_spotify()
        return
    if args:
        sys.exit("Usage: sonora login [spotify]")
    client.loop.run_until_complete(login_telegram())
    if sp.auth_manager.cache_handler.get_cached_token():
        print("Spotify is already connected. To connect it again: sonora login spotify\n")
    else:
        login_spotify()
    print("All set. Start Sonora with: docker compose up -d")


if __name__ == '__main__':
    args = sys.argv[1:]
    if args[:1] == ["login"]:
        run_login(args[1:])
    elif args in ([], ["run"]):
        client.loop.run_until_complete(main())
    else:
        sys.exit(__doc__)
