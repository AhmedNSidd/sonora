"""The small website: the homepage, connecting Spotify, and the privacy page."""
import html
import logging
import os
import re
import secrets
import time

from aiohttp import web

from .spotify import NotOnList, SpotifyError

log = logging.getLogger("sonora")
COOKIE = "sonora_login"
HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(os.path.dirname(HERE), "assets")
ICON = open(os.path.join(ASSETS, "sonora.svg")).read()
HOME = open(os.path.join(HERE, "home.html")).read()
STYLE = """body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:-apple-system,system-ui,sans-serif;background:#f4f3ef;color:#1f1e1c;line-height:1.5}
main{text-align:center;padding:40px 24px;max-width:360px}main.wide{text-align:left;max-width:600px}
svg{width:72px;height:72px}h1{font-size:26px;margin:8px 0 0;font-weight:600}h2{font-size:18px;margin:28px 0 4px}
.t{color:#6b6963;margin:4px 0 24px}a{color:#a3461a}
.b{display:inline-block;padding:12px 22px;border-radius:10px;background:#8a3a12;color:#fff;text-decoration:none}
@media (prefers-color-scheme:dark){body{background:#191918;color:#eceae4}.t{color:#a3a19b}a{color:#e08a5c}a.b{color:#fff}}"""
PRIVACY = """
<p>Sonora shows what you're playing on Spotify as your Telegram profile photo.</p>
<h2>What it stores</h2><ul>
<li>Your Telegram user ID, name and username.</li>
<li>Your Spotify login, encrypted. It lets Sonora see what you're playing.</li>
<li>Telegram's reference for the connection you allowed, and for your current photo, so your own comes back.</li>
<li>The card style you picked.</li>
<li>Spotify's ID for the song on your card, and when you last played something. No listening history.</li></ul>
<p>In the My photo style, which you start with, and the Rain style, Sonora downloads your photo from Telegram for each card and doesn't
keep a copy. The Album art style doesn't need it.</p>
<p>If you ask to join the test, the Spotify email you send goes to the person running Sonora in a Telegram message,
and to Spotify when they add you. Sonora doesn't save it.</p>
<h2>Chat Automation</h2>
<p>Sonora changes your photo through Telegram's Chat Automation, which gives a bot read access to the chats you
include. You can exclude them all, and Sonora doesn't request chat messages from Telegram.</p>
<h2>Who it shares with</h2>
<p>Only Telegram and Spotify, to do its job. Your song card is visible to anyone who can see your profile photo.</p>
<h2>Leaving</h2>
<p>Send <b>/disconnect</b> to the bot. Everything above is deleted straight away. You can also remove Sonora at
<a href="https://www.spotify.com/account/apps/">spotify.com/account/apps</a> and in Telegram under Chat Automation,
where you added it.</p>
<p>Sonora is not made by or affiliated with Spotify or Telegram.</p>"""


def page(title, body, status=200, wide=False):
    return web.Response(status=status, content_type="text/html", headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        text=f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Sonora</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>{STYLE}</style></head>
<body><main{' class="wide"' if wide else ''}>{ICON}<h1>{title}</h1>{body}</main></body></html>""")


def note(title, text, status=200):
    return page(title, f'<p class="t">{html.escape(text)}</p>', status)


EXPIRED = ("This link has expired", "Go back to the Sonora bot in Telegram and send /start for a new one.", 403)


class Web:
    def __init__(self, cfg, store, spotify, updater, bot):
        self.cfg, self.store, self.spotify, self.updater, self.bot = cfg, store, spotify, updater, bot

    def app(self):
        app = web.Application()
        app.on_response_prepare.append(self._cache_files)
        app.add_routes([web.get("/home/icon.svg", self.icon), web.static("/home", os.path.join(ASSETS, "home")),
                        web.get("/", self.home), web.get("/privacy", self.privacy), web.get("/health", self.health),
                        web.get("/connect/{state}", self.connect), web.get("/spotify/callback", self.callback)])
        return app

    async def _cache_files(self, request, response):
        if request.path.startswith("/home/"):
            response.headers["Cache-Control"] = "public, max-age=3600"
            response.headers["X-Content-Type-Options"] = "nosniff"

    async def icon(self, request):
        return web.Response(text=ICON, content_type="image/svg+xml")

    async def home(self, request):
        other = "open" if self.cfg.access == "invite" else "invite"
        text = re.sub(f"<!--{other}-->.*?<!--/{other}-->", "", HOME)
        for key, value in (("BOT", self.bot.username), ("URL", self.cfg.public_url)):
            text = text.replace("{{" + key + "}}", html.escape(value))
        return web.Response(text=text, content_type="text/html", headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; font-src 'self'; "
                                       "frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex"})

    async def privacy(self, request):
        return page("Privacy", PRIVACY, wide=True)

    async def health(self, request):
        return web.Response(text="ok")

    async def connect(self, request):
        """Names the Telegram account before Spotify asks for approval, and marks this browser. Without
        this, someone could send their own link to a friend and end up showing the friend's music."""
        state = request.match_info["state"]
        uid = self.store.login_user(state)
        if not uid:
            return note(*EXPIRED)
        name = html.escape(self.store.get(uid)["name"])
        response = page("Connect Spotify", f'<p class="t">Songs you play will show on the Telegram profile of '
                                           f'<b>{name}</b>. If that isn\'t you, close this page.</p>'
                                           f'<a class="b" href="{html.escape(self.spotify.login_url(state))}">Continue to Spotify</a>')
        response.set_cookie(COOKIE, state, max_age=1800, httponly=True, samesite="Lax", secure=True,
                            path="/spotify/callback")
        return response

    async def callback(self, request):
        state = request.query.get("state", "")
        uid = self.store.login_user(state)
        if not uid or not secrets.compare_digest(request.cookies.get(COOKIE, "").encode(), state.encode()):
            return note(*EXPIRED)
        row = self.store.get(uid)
        if not row or row["status"] != "approved":
            return note(*EXPIRED)
        code = request.query.get("code")
        if not code:
            return note("Spotify wasn't connected", "Go back to the bot and tap Connect Spotify to try again.", 400)
        try:
            token = await self.spotify.exchange(code)
            await self.spotify.now_playing(token, lambda t: token.update(t))  # does Spotify let us in?
        except NotOnList:
            log.info("%s: not on Spotify's list for this app", uid)
            await self.updater.say(uid, "Spotify didn't let that account in. Check that you signed in to Spotify with "
                                        "the same account whose email you gave me, then send /start to try again.")
            return note("This Spotify account isn't on the list", "Sign in with the Spotify account whose email you "
                        "gave the bot. If you did, the person running Sonora still needs to add it.", 403)
        except SpotifyError as e:
            log.warning("%s: connecting Spotify failed: %s", uid, e)
            return note("Couldn't connect Spotify", "Go back to the bot and tap Connect Spotify to try again.", 502)
        async with self.updater.locks[uid]:
            if not self.store.get(uid):  # left while this was loading
                return note(*EXPIRED)
            self.store.save_token(uid, token)
            self.store.update(uid, authorized_at=time.time(), needs_login=0, warned_day=None)
            self.store.finish_login(uid)
        self.updater.wake(uid)
        log.info("%s: Spotify connected", uid)
        try:
            await self.bot.status(uid)
        except Exception as e:
            log.warning("%s: %s", uid, e)
        return note("Spotify connected", "You can close this page and go back to Telegram.")
