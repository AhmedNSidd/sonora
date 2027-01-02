"""Runs the real bot, updater and website against stand-in Telegram and Spotify servers."""
import asyncio
import contextlib
import io
import json
import os
import random
import re
import sqlite3
import time
import urllib.parse

import aiohttp
import av
import pytest
from aiohttp import web
from cryptography.fernet import Fernet
from PIL import Image

from sonora_bot import card
from sonora_bot.__main__ import run
from sonora_bot.config import Config
from sonora_bot.spotify import Track
from sonora_bot.store import Store
from sonora_bot.updater import Updater, next_look

OWNER, ANN = 1, 2
CACHE = .06  # how long the stand-in Telegram repeats an answer; 60 seconds for the real one


def jpeg(color=(180, 60, 40)):
    out = io.BytesIO()
    Image.new("RGB", (640, 640), color).save(out, "JPEG")
    return out.getvalue()


def first_frame(video):
    with av.open(io.BytesIO(video)) as v:
        assert [s.type for s in v.streams] == ["video"]
        out = io.BytesIO()
        next(v.decode(video=0)).to_image().save(out, "JPEG", quality=90)
        return out.getvalue()


def add_rain(tmp_path):
    """A tiny rain clip, beside the database."""
    with av.open(str(tmp_path / "rain.mp4"), "w") as clip:
        stream = clip.add_stream("libx264", rate=30)
        stream.width = stream.height = 800
        stream.pix_fmt = "yuv420p"
        for n in range(3):
            drop = Image.new("RGB", (800, 800))
            for x in range(20, 800, 60):
                drop.paste((255, 255, 255), (x, (x * 7 + n * 30) % 780, x + 4, (x * 7 + n * 30) % 780 + 20))
            clip.mux(stream.encode(av.VideoFrame.from_image(drop)))
        clip.mux(stream.encode())


class Fakes:
    def __init__(self):
        self.updates, self.sent, self.edits, self.keyboards, self.calls = [], [], [], [], []
        self.photos = {OWNER: ["owner-own"], ANN: ["ann-own"]}  # newest first
        self.cards = 0
        self.lag, self.stale = 0, {}
        self.cache = {}                 # uid -> (photo, when asked): what Telegram repeats for a while
        self.changed = {}               # uid -> when they last changed their photos themselves
        self.keep = CACHE
        self.asked = {}                 # uid -> when the bot last asked for their photo
        self.hidden, self.broken = set(), set()
        self.images = {}
        self.own = (20, 90, 160)        # what everyone's own photos look like
        self.wrong, self.unlucky, self.removed = [], [], 0
        self.faults = []                # how the next photo changes go wrong
        self.rights, self.progress = True, 100000
        self.moving, self.no_videos = 0, False  # cards that were videos, and whether Telegram refuses them
        self.song = None
        self.playing_status, self.retry_after, self.asked_spotify = 200, 1, 0
        self.refresh_ok = True
        self.valid = {"access-0"}
        self.refreshes = 0

    def set_photos(self, uid, photos):
        """Someone changes their own photos in their Telegram app. The bot isn't told."""
        self.photos[uid], self.changed[uid] = photos, time.monotonic()

    def report(self, uid, fresh=False):
        """What Telegram says the current photo is: a real look at most every `keep` seconds, like the real one."""
        now = time.monotonic()
        photo, asked = self.cache.get(uid, (None, -1))
        if fresh or now - asked > self.keep:
            photo = None if uid in self.hidden or not self.photos[uid] else self.photos[uid][0]
            self.cache[uid] = (photo, now if not fresh else asked)
        return photo

    def change(self, method, uid, image):
        if method.startswith("set"):
            self.cards += 1
            self.images[f"card-{self.cards}"] = image
            self.photos[uid].insert(0, f"card-{self.cards}")
        elif self.photos[uid]:
            gone = self.photos[uid].pop(0)
            self.removed += 1
            if not gone.startswith("card"):
                # Changed after the bot last asked is the one gap Telegram leaves us. Before that is our fault,
                # even if Telegram's answer was out of date.
                late = self.changed.get(uid, 0) >= self.asked[uid]
                (self.unlucky if late else self.wrong).append((gone, list(self.photos[uid])))

    def push(self, **update):
        self.updates.append({"update_id": len(self.updates) + 1, **update})

    def text(self, uid, text):
        self.push(message={"message_id": 1, "chat": {"id": uid, "type": "private"}, "text": text,
                           "from": {"id": uid, "first_name": "Ann" if uid == ANN else "Boss <b>"}})

    def tap(self, uid, data):
        self.push(callback_query={"id": "q", "from": {"id": uid, "first_name": "Ann" if uid == ANN else "Boss <b>"},
                                  "data": data, "message": {"message_id": 7}})

    def connect(self, uid, enabled=True, photo=True):
        self.push(business_connection={"id": f"conn-{uid}", "user": {"id": uid, "first_name": "Ann"},
                                       "user_chat_id": uid, "date": 0, "is_enabled": enabled,
                                       "rights": {"can_edit_profile_photo": True} if photo else {}})

    async def telegram(self, request):
        method = request.match_info["method"]
        form = dict(await request.post()) if request.can_read_body else {}
        self.calls.append((method, form))
        uid = int(form.get("business_connection_id", "conn-0").split("-")[1])

        def fail(code, text):
            return web.json_response({"ok": False, "error_code": code, "description": text})
        result = True
        if method == "getMe":
            result = {"username": "TestBot"}
        elif method == "getUpdates":
            offset = int(form["offset"])
            for _ in range(20):
                if result := [u for u in self.updates if u["update_id"] >= offset]:
                    break
                await asyncio.sleep(.01)
        elif method == "sendMessage":
            self.sent.append((int(form["chat_id"]), form["text"], json.loads(form.get("reply_markup", "null"))))
        elif method == "editMessageText":
            self.edits.append(form["text"])
            self.keyboards.append(json.loads(form.get("reply_markup", "{}")).get("inline_keyboard"))
        elif method == "getChat":
            who = int(form["chat_id"])
            current = self.report(who)
            self.asked[who] = time.monotonic()
            old, looks = self.stale.get(who, (None, 0))
            if looks:  # Telegram can go on reporting the old photo for a moment
                self.stale[who], current = (old, looks - 1), old
            result = {"id": who, "photo": {"big_file_unique_id": current, "big_file_id": current}} if current else {"id": who}
        elif method == "getFile":
            result = {"file_path": form["file_id"] + ".jpg"}
        elif method in ("setBusinessAccountProfilePhoto", "removeBusinessAccountProfilePhoto"):
            if not self.rights:
                return fail(403, "Forbidden: not enough rights")
            self.stale[uid] = (self.photos[uid][0] if self.photos[uid] else None, self.lag)
            image = None
            if method.startswith("set"):
                photo, image = json.loads(form["photo"]), form["card"].file.read()
                if photo["type"] == "animated":
                    assert photo == {"type": "animated", "animation": "attach://card", "main_frame_timestamp": 0}
                    if self.no_videos:
                        return fail(400, "Bad Request: no videos")
                    self.moving += 1
                    image = first_frame(image)
                else:
                    assert photo == {"type": "static", "photo": "attach://card"}
                assert Image.open(io.BytesIO(image)).size == (800, 800)
            fault = self.faults.pop(0) if self.faults else None
            if fault == "too many":
                return web.json_response({"ok": False, "error_code": 429, "description": "Too Many Requests",
                                          "parameters": {"retry_after": .05}})
            if fault == "never happened":
                return fail(500, "Internal Server Error")
            self.change(method, uid, image)
            self.report(uid, fresh=True)  # Telegram's reply brings its own copy up to date
            if fault == "reply lost":
                return fail(500, "Internal Server Error")
            if fault == "connection lost":
                request.transport.close()
        elif method == "getBusinessConnection":
            result = {"id": f"conn-{uid}", "user": {"id": uid}, "is_enabled": self.rights, "rights": {}}
        return web.json_response({"ok": True, "result": result})

    async def file(self, request):
        name = request.match_info["name"].removesuffix(".jpg")
        if name in self.broken:
            return web.Response(status=500)
        image = io.BytesIO()  # Telegram shrinks and recompresses
        Image.open(io.BytesIO(self.images.get(name) or jpeg(self.own))).resize((640, 640)).save(image, "JPEG", quality=80)
        return web.Response(body=image.getvalue(), content_type="image/jpeg")

    async def token(self, request):
        form = await request.post()
        if form["grant_type"] == "refresh_token":
            if not self.refresh_ok:
                return web.json_response({"error": "invalid_grant"}, status=400)
            self.refreshes += 1
        access = f"access-{self.refreshes}"
        self.valid = {access}
        return web.json_response({"access_token": access, "refresh_token": f"refresh-{self.refreshes}",
                                  "expires_in": 3600})

    async def playing(self, request):
        if request.headers["Authorization"].split()[1] not in self.valid:
            return web.json_response({}, status=401)
        self.asked_spotify += 1
        if self.playing_status != 200:
            return web.json_response({"error": {"status": self.playing_status, "reason": "QUOTA_EXCEEDED"}},
                                     status=self.playing_status, headers={"Retry-After": str(self.retry_after)})
        if self.song is None:
            return web.Response(status=204)
        name, is_playing = self.song
        return web.json_response({"is_playing": is_playing, "progress_ms": self.progress, "item": {"duration_ms": 200000,
            "type": "track", "id": name, "name": name, "artists": [{"name": "Someone"}],
            "album": {"images": [{"url": f"{self.base}/art.jpg", "width": 640}]}}})

    async def art(self, request):
        return web.Response(body=jpeg(), content_type="image/jpeg")

    # Test helpers
    def texts(self, uid):
        return [t for who, t, _ in self.sent if who == uid]

    async def until(self, check, what, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if check():
                return
            await asyncio.sleep(.01)
        raise AssertionError(f"never happened: {what}\nsent: {self.sent[-4:]}\nphotos: {self.photos}")

    async def says(self, uid, text):
        await self.until(lambda: any(text in t for t in self.texts(uid)), f"{uid} told {text!r}")

    def link(self, uid):
        for who, _, markup in reversed(self.sent):
            for row in (markup or {}).get("inline_keyboard", []) if who == uid else []:
                if "url" in row[0]:
                    return row[0]["url"].replace("https://sonora.test", self.site)


@contextlib.asynccontextmanager
async def world(tmp_path, port, fakes=None, **settings):
    f = fakes or Fakes()
    app = web.Application()
    app.add_routes([web.get("/file/bot{token}/{name}", f.file), web.post("/bot{token}/{method}", f.telegram), web.post("/api/token", f.token),
                    web.get("/v1/me/player/currently-playing", f.playing), web.get("/art.jpg", f.art)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    f.base, f.site = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port + 1}"
    keyfile = tmp_path / "key"
    if not keyfile.exists():
        keyfile.write_bytes(Fernet.generate_key())
    cfg = Config("tok", OWNER, "id", "sec", keyfile.read_text(), "https://sonora.test",
                 db_path=str(tmp_path / "t.db"), port=port + 1, telegram_api=f.base, spotify_api=f.base,
                 spotify_accounts=f.base, **{"poll": .03, "poll_idle": .03, "restore_after": .2,
                                             "update_cooldown": .05, "settle": .01, "fresh_after": f.keep + .02, **settings})
    task = asyncio.create_task(run(cfg))
    try:
        yield f
        assert not task.done(), task.exception()
        assert not f.wrong, f"deleted someone's own photo: {f.wrong}"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await runner.cleanup()


async def spotify_login(f, uid, cookie=True):
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as s:
        async with s.get(f.link(uid)) as r:
            assert r.status == 200
            body, jar = await r.text(), r.cookies["sonora_login"].value
        url = urllib.parse.urlparse(re.search(r'class="b" href="([^"]+)"', body)[1].replace("&amp;", "&"))
        q = urllib.parse.parse_qs(url.query)
        assert q["scope"] == ["user-read-currently-playing"]
        assert q["redirect_uri"] == ["https://sonora.test/spotify/callback"]
        async with s.get(f"{f.site}/spotify/callback", params={"code": "c", "state": q["state"][0]},
                         headers={"Cookie": f"sonora_login={jar}"} if cookie else {}) as r:
            return r.status, await r.text()


async def set_up_owner(f):
    f.text(OWNER, "/start")
    await f.says(OWNER, "Step 1 of 2")
    assert (await spotify_login(f, OWNER))[0] == 200
    await f.says(OWNER, "Step 2 of 2")
    f.connect(OWNER)
    await f.says(OWNER, "all set")


def go(coro):
    asyncio.run(coro)


def test_friend_joins_plays_and_leaves(tmp_path):
    async def t():
        async with world(tmp_path, 18100) as f:
            f.text(ANN, "/start")
            await f.says(ANN, "let you in")
            f.tap(ANN, "join")
            await f.says(ANN, "What's the email")
            f.text(ANN, "/start")  # and the button works a second time
            f.tap(ANN, "join")
            await f.until(lambda: sum("What's the email" in t for t in f.texts(ANN)) == 2, "asked for the email again")
            f.text(ANN, "not an email")
            await f.says(ANN, "doesn't look like")
            f.text(ANN, "ann@example.com")
            await f.says(OWNER, "ann@example.com")
            f.tap(ANN, f"ok:{ANN}")  # can't let yourself in
            f.text(ANN, "/start")
            await f.says(ANN, "asked to join")
            f.tap(OWNER, f"ok:{ANN}")
            await f.says(ANN, "You're in!")
            await f.says(ANN, "Step 1 of 2")
            await f.until(lambda: f.edits == ["Ann is in."], "email removed from owner's chat")
            assert (await spotify_login(f, ANN))[0] == 200
            f.connect(ANN)
            await f.says(ANN, "all set")

            f.song = ("One", True)
            await f.until(lambda: f.photos[ANN] == ["card-1", "ann-own"], "first card")
            f.song = ("Two", True)
            await f.until(lambda: f.photos[ANN] == ["card-2", "ann-own"], "replaced, not piled up")
            f.song = ("Two", False)
            await f.until(lambda: f.photos[ANN] == ["ann-own"], "paused song comes down")
            f.song = ("Two", True)
            await f.until(lambda: f.photos[ANN][0] == "card-3", "same song again")
            f.text(ANN, "/pause")
            await f.until(lambda: f.photos[ANN] == ["ann-own"], "/pause")
            f.text(ANN, "/resume")
            await f.until(lambda: f.photos[ANN][0] == "card-4", "/resume")

            assert b"refresh-0" not in b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
            f.tap(ANN, "leave")
            await f.says(ANN, "is deleted")
            await f.says(OWNER, "left Sonora")
            assert f.photos[ANN] == ["ann-own"]
            assert b"Ann" not in b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
            asked = {k for m, form in f.calls if m == "getUpdates" for k in json.loads(form["allowed_updates"])}
            assert asked == {"message", "callback_query", "business_connection"}
    go(t())


def test_own_photo_is_never_deleted(tmp_path):
    async def t():
        async with world(tmp_path, 18110) as f:
            await set_up_owner(f)
            f.song = ("One", True)
            await f.until(lambda: f.photos[OWNER][0] == "card-1", "card")
            await asyncio.sleep(.1)
            f.set_photos(OWNER, ["brand-new"] + f.photos[OWNER])
            f.song = None
            await f.says(OWNER, "left yours alone")
            assert f.photos[OWNER] == ["brand-new", "card-1", "owner-own"]
    go(t())


def test_telegram_slow_to_report_the_new_photo(tmp_path):
    async def t():
        async with world(tmp_path, 18190) as f:
            await set_up_owner(f)
            f.lag = 2
            f.song = ("One", True)
            await f.until(lambda: f.photos[OWNER] == ["card-1", "owner-own"], "card")
            f.song = ("Two", True)
            await f.until(lambda: f.photos[OWNER] == ["card-2", "owner-own"], "replaced, not piled up")
            f.song = None
            await f.until(lambda: f.photos[OWNER] == ["owner-own"], "own photo back")
    go(t())


async def card_up(f):
    await set_up_owner(f)
    f.song = ("One", True)
    await f.until(lambda: f.photos[OWNER][0] == "card-1", "card")
    await asyncio.sleep(.15)  # confirmed


def test_photo_changed_while_telegram_still_reports_the_card(tmp_path):
    async def t():
        f = Fakes()
        f.keep = .8  # long enough to still be repeating itself when the next card is ready
        async with world(tmp_path, 18200, f):
            await card_up(f)
            assert f.report(OWNER) == "card-1"  # and it'll go on saying so for a while
            f.set_photos(OWNER, ["brand-new", "card-1", "owner-own"])
            f.song = ("Two", True)
            await f.says(OWNER, "left yours alone")
            assert "brand-new" in f.photos[OWNER] and "owner-own" in f.photos[OWNER]
    go(t())


@pytest.mark.parametrize("n,fault", list(enumerate(["reply lost", "connection lost"])))
def test_removal_worked_but_the_reply_was_lost(tmp_path, n, fault):
    async def t():
        async with world(tmp_path, 18210 + 10 * n) as f:
            await card_up(f)
            f.faults, f.song = [fault], None
            await f.until(lambda: f.removed == 1, "taken down")
            await asyncio.sleep(.5)
            assert f.photos[OWNER] == ["owner-own"] and f.removed == 1
            f.song = ("Two", True)
            await f.until(lambda: f.photos[OWNER] == ["card-2", "owner-own"], "carries on")
    go(t())


def test_removal_that_never_happened_is_not_repeated(tmp_path):
    async def t():
        async with world(tmp_path, 18230) as f:
            await card_up(f)
            f.faults, f.song = ["never happened"], None
            await f.says(OWNER, "still showing")
            await asyncio.sleep(.3)
            assert f.photos[OWNER] == ["card-1", "owner-own"] and f.removed == 0
    go(t())


def test_photo_hidden_after_the_card_went_up(tmp_path):
    async def t():
        async with world(tmp_path, 18240) as f:
            await card_up(f)
            f.set_photos(OWNER, ["owner-own"])
            f.hidden.add(OWNER)
            f.song = None
            await f.says(OWNER, "can't see your profile photo any more")
            assert f.photos[OWNER] == ["owner-own"] and f.removed == 0
    go(t())


def test_hidden_photo_is_not_covered(tmp_path):
    async def t():
        async with world(tmp_path, 18250) as f:
            await set_up_owner(f)
            f.hidden.add(OWNER)
            await asyncio.sleep(.1)
            f.song = ("One", True)
            await f.says(OWNER, "I can't see your profile photo, so")
            assert f.cards == 0
            f.hidden.clear()
            f.text(OWNER, "/resume")
            await f.until(lambda: f.photos[OWNER] == ["card-1", "owner-own"], "works once visible")
    go(t())


def test_own_photo_set_just_after_the_card_is_not_taken_for_it(tmp_path):
    async def t():
        async with world(tmp_path, 18260) as f:
            await set_up_owner(f)
            f.faults, f.song = ["reply lost"], ("One", True)  # so it has to work out what's showing
            await f.until(lambda: f.cards == 1, "card")
            f.set_photos(OWNER, ["brand-new", "card-1", "owner-own"])
            await f.says(OWNER, "couldn't tell whether")
            assert f.removed == 0
    go(t())


def own_colours(image):
    r, _, b = Image.open(io.BytesIO(image)).convert("RGB").getpixel((20, 20))
    return b > r


def test_songs_over_your_own_photo(tmp_path):
    async def t():
        async with world(tmp_path, 18300) as f:
            await card_up(f)
            assert own_colours(f.images["card-1"])  # what everybody starts with
            for n, song in ((2, "Two"), (3, "Three")):
                f.song = (song, True)
                await f.until(lambda: f.photos[OWNER] == [f"card-{n}", "owner-own"], song)
                # Drawn on their real photo, never on the last card
                expected = card.render(Track(song, song, ["Someone"], None), jpeg(), jpeg(f.own))
                assert card.is_card(f.images[f"card-{n}"], card.fingerprint(*expected))
            f.song = None
            await f.until(lambda: f.photos[OWNER] == ["owner-own"], "own photo back")
    go(t())


def test_rain(tmp_path):
    async def t():
        add_rain(tmp_path)
        async with world(tmp_path, 18400) as f:
            await set_up_owner(f)
            f.tap(OWNER, "style:rain")
            await f.until(lambda: any("when you play something" in x for x in f.edits), "told when")
            for n, song in ((1, "One"), (2, "Two")):
                f.song = (song, True)
                await f.until(lambda: f.photos[OWNER] == [f"card-{n}", "owner-own"], song)
            assert f.moving == 2
            f.tap(OWNER, "style:rain")  # already on
            f.tap(OWNER, "style:art")   # an old button
            f.tap(OWNER, "style:photo")
            await f.until(lambda: f.photos[OWNER] == ["card-3", "owner-own"], "the same song, now without rain")
            assert f.moving == 2
            f.tap(OWNER, "style:rain")
            await f.until(lambda: f.photos[OWNER] == ["card-4", "owner-own"], "and with it again")
            assert f.moving == 3 and sum("Changing your photo now" in x for x in f.edits) == 2 and len(f.edits) == 3
            assert [b[0]["text"] for b in f.keyboards[-1]] == ["My photo", "✓ My photo with rain"]
            f.no_videos, f.song = True, ("Three", True)
            await f.until(lambda: f.photos[OWNER] == ["card-5", "owner-own"], "a still card when videos are refused")
            assert f.moving == 3
            (tmp_path / "rain.mp4").write_bytes(b"broken")
            f.no_videos, f.song = False, ("Four", True)
            await f.until(lambda: f.photos[OWNER] == ["card-6", "owner-own"], "a still card when the clip is broken")
            f.song = None
            await f.until(lambda: f.photos[OWNER] == ["owner-own"], "own photo back")
            assert f.moving == 3 and not any("paused" in x for x in f.texts(OWNER))
    go(t())


@pytest.mark.parametrize("n,clip", list(enumerate([True, False])))
def test_rain_needs_a_clip(tmp_path, n, clip):
    async def t():
        if clip:
            add_rain(tmp_path)
        async with world(tmp_path, 18410 + 10 * n, access="open") as f:
            f.text(ANN, "/style")
            f.tap(ANN, "style:rain")
            f.text(ANN, "/privacy")  # answered last
            await f.says(ANN, "What Sonora stores")
            menu = [form["commands"] for m, form in f.calls if m == "setMyCommands"]
            assert len(menu) == 1 and ('"style"' in menu[0]) == clip
            assert any("How should your photo" in x for x in f.texts(ANN)) == (f.edits != []) == clip
    go(t())


@pytest.mark.parametrize("n,own", list(enumerate([(20, 90, 160), (245, 245, 245), (40, 40, 40), (4, 4, 4)])))
def test_copy_of_your_own_photo_is_not_taken_for_the_card(tmp_path, n, own):
    """The new photo looks just like the old one, so only the darkening and the text tell it from the card."""
    async def t():
        async with world(tmp_path, 18310 + 10 * n) as f:
            f.own = own
            await set_up_owner(f)
            f.faults, f.song = ["reply lost"], ("One", True)
            await f.until(lambda: f.cards == 1, "card")
            f.set_photos(OWNER, ["brand-new", "card-1", "owner-own"])
            await f.says(OWNER, "couldn't tell whether")
            assert f.removed == 0
    go(t())


def telegram(image, quality=80):
    out = io.BytesIO()
    Image.open(io.BytesIO(image)).resize((640, 640)).save(out, "JPEG", quality=quality)
    return out.getvalue()


@pytest.mark.parametrize("cover", [(180, 60, 40), (0, 0, 0), (255, 255, 255), (90, 90, 90)])
def test_cards_are_recognised_and_own_photos_never_are(tmp_path, cover):
    add_rain(tmp_path)
    for title in ("I", "The Long Way Round to the Harbour (Live at the Pier) [feat. Mira Vale]"):
        song = Track("x", title, ["U"], None)
        for own in (0, 8, 25, 60, 105, 128, 180, 255):
            for photo in (jpeg((own,) * 3),):
                image, text = card.render(song, jpeg(cover), photo)
                looks = card.fingerprint(image, text)
                assert card.is_card(telegram(image, 60), looks)
                if own in (0, 105, 255):
                    assert card.is_card(telegram(first_frame(card.rain(image, text, str(tmp_path / "rain.mp4"))), 60), looks)
                for change in (-12, 0, 12):  # the same photo again, or a bit lighter or darker
                    other = jpeg((max(0, min(255, own + change)),) * 3)
                    assert card.difference(other, looks)[1] > 1.5 * card.CLOSE, (own, change)


def test_own_photo_that_wont_download_is_tried_again(tmp_path):
    async def t():
        async with world(tmp_path, 18350) as f:
            await set_up_owner(f)
            f.broken, f.song = {"owner-own"}, ("One", True)
            await asyncio.sleep(.5)
            assert f.cards == 0 and f.photos[OWNER] == ["owner-own"]
            f.broken = set()
            await f.until(lambda: f.photos[OWNER] == ["card-1", "owner-own"], "card once it downloads")
            assert own_colours(f.images["card-1"])
    go(t())


def test_album_art_is_gone_from_older_databases(tmp_path):
    path, key = str(tmp_path / "x.db"), Fernet.generate_key()
    store = Store(path, key)
    store.ensure(ANN, "Ann")
    store.ensure(OWNER, "Owner")
    store.update(OWNER, style="rain")
    store.update(ANN, style="art")
    store.close()
    store = Store(path, key)
    assert store.get(ANN)["style"] == "photo" and store.get(OWNER)["style"] == "rain"
    store.close()


def test_the_gap_is_noticed(tmp_path):
    """The one case Telegram gives no way to prevent: say so, and stop."""
    async def t():
        async with world(tmp_path, 18270) as f:
            await card_up(f)
            real = f.change

            def change(method, uid, image):
                f.set_photos(uid, ["brand-new"] + f.photos[uid])
                real(method, uid, image)
            f.change, f.song = change, None
            await f.says(OWNER, "check that the new one is still there")
            assert len(f.unlucky) == 1 and f.photos[OWNER] == ["card-1", "owner-own"]
    go(t())


def test_second_copy_refuses_to_start(tmp_path):
    key = Fernet.generate_key()
    first = Store(str(tmp_path / "x.db"), key)
    with pytest.raises(SystemExit):
        Store(str(tmp_path / "x.db"), key)
    first.close()
    Store(str(tmp_path / "x.db"), key).close()


@pytest.mark.parametrize("seed", range(int(os.environ.get("CHAOS_FROM", 0)), int(os.environ.get("CHAOS", 6))))
def test_chaos(tmp_path, seed):
    """Random songs, photo changes, faults, pauses and crashes. world() fails if an own photo is ever deleted."""
    async def t():
        r, port = random.Random(seed), 19000 + 10 * (seed % 400)
        f, own = Fakes(), 0
        add_rain(tmp_path)
        f.keep = r.choice([CACHE, .4])
        f.own = r.choice([(20, 90, 160), (245, 245, 245), (40, 40, 40), (4, 4, 4)])
        async with world(tmp_path, port, f):
            await set_up_owner(f)
            if seed % 2:
                f.tap(OWNER, "style:rain")
                await f.until(lambda: f.edits, "rain on")
        for _ in range(4):
            async with world(tmp_path, port, f):  # leaving this block kills the bot wherever it is
                for _ in range(r.randint(3, 14)):
                    act = r.choice(["song"] * 4 + ["stop", "add", "delete", "hide", "show", "show", "pause", "resume",
                                                   "resume", "resume", "fault", "fault", "style"])
                    if act == "song":
                        f.song = (f"Song {r.randint(1, 9)}", True)
                    elif act == "stop":
                        f.song = None
                    elif act == "add":
                        own += 1
                        f.set_photos(OWNER, [f"own-{own}"] + f.photos[OWNER])
                    elif act == "delete" and len(f.photos[OWNER]) > 1:
                        f.set_photos(OWNER, f.photos[OWNER][1:])
                    elif act == "hide":
                        f.hidden.add(OWNER)
                    elif act == "show":
                        f.hidden.discard(OWNER)
                    elif act in ("pause", "resume"):
                        f.text(OWNER, "/" + act)
                    elif act == "style":
                        f.tap(OWNER, r.choice(["style:photo", "style:rain"]))
                    elif act == "fault":
                        f.faults.append(r.choice(["reply lost", "connection lost", "never happened", "too many"]))
                    await asyncio.sleep(r.choice([0, .01, .04, .1, .2, .5]))
        print(f"CHAOS cards={f.cards} moving={f.moving} removed={f.removed} unlucky={len(f.unlucky)} wrong={len(f.wrong)}")
    go(t())


def test_restart_with_card_up(tmp_path):
    async def t():
        async with world(tmp_path, 18120) as f:
            await set_up_owner(f)
            f.song = ("One", True)
            await f.until(lambda: f.photos[OWNER][0] == "card-1", "card")
            await asyncio.sleep(.1)
        f.song, f.updates = None, []
        async with world(tmp_path, 18120, f):
            await f.until(lambda: f.photos[OWNER] == ["owner-own"], "cleaned up after restart")
    go(t())


def test_token_renewal_expiry_and_reconnect(tmp_path):
    async def t():
        async with world(tmp_path, 18130) as f:
            await set_up_owner(f)
            f.valid = set()  # access token stops working
            f.song = ("One", True)
            await f.until(lambda: f.photos[OWNER][0] == "card-1", "renewed quietly")
            assert f.refreshes == 1
            f.valid, f.refresh_ok = set(), False
            await f.says(OWNER, "Spotify has disconnected")
            await f.until(lambda: f.photos[OWNER] == ["owner-own"], "restored")
            assert sum("disconnected" in x for x in f.texts(OWNER)) == 1
            f.refresh_ok = True
            f.text(OWNER, "/reconnect")
            await f.says(OWNER, "Tap to connect")
            assert (await spotify_login(f, OWNER))[0] == 200
            await f.until(lambda: f.photos[OWNER][0] == "card-2", "back after reconnecting")
    go(t())


def test_login_link_is_safe(tmp_path):
    async def t():
        async with world(tmp_path, 18140) as f:
            f.text(OWNER, "/start")
            await f.says(OWNER, "Step 1 of 2")
            assert (await spotify_login(f, OWNER, cookie=False))[0] == 403  # opened in another browser
            async with aiohttp.ClientSession() as s:
                async with s.get(f.link(OWNER)) as r:
                    assert "Boss &lt;b&gt;" in await r.text()
                async with s.get(f"{f.site}/connect/made-up") as r:
                    assert r.status == 403
                async with s.get(f"{f.site}/spotify/callback") as r:
                    assert r.status == 403
                for path in ("/", "/privacy", "/health"):
                    async with s.get(f.site + path) as r:
                        assert r.status == 200
            link = f.link(OWNER)
            assert (await spotify_login(f, OWNER))[0] == 200
            async with aiohttp.ClientSession() as s, s.get(link) as r:
                assert r.status == 403  # works once
    go(t())


def test_spotify_account_not_added(tmp_path):
    async def t():
        async with world(tmp_path, 18150) as f:
            f.playing_status = 403
            f.text(OWNER, "/start")
            await f.says(OWNER, "Step 1 of 2")
            status, body = await spotify_login(f, OWNER)
            assert status == 403 and "on the list" in body
            await f.says(OWNER, "didn't let that account in")
    go(t())


def test_permission_removed(tmp_path):
    async def t():
        async with world(tmp_path, 18160) as f:
            await set_up_owner(f)
            f.song = ("One", True)
            await f.until(lambda: f.photos[OWNER][0] == "card-1", "card")
            f.rights = False
            f.song = ("Two", True)
            await f.says(OWNER, "can't change your photo any more")
            f.rights = True
            f.set_photos(OWNER, ["owner-own"])
            f.connect(OWNER)
            await f.until(lambda: f.photos[OWNER][0] == "card-2", "works again")
    go(t())


def test_rate_limit_pauses_everything(tmp_path):
    async def t():
        async with world(tmp_path, 18170) as f:
            await set_up_owner(f)
            f.playing_status = 429
            await asyncio.sleep(.3)
            f.playing_status, f.song = 200, ("One", True)
            await asyncio.sleep(.3)
            assert f.cards == 0  # still waiting out Retry-After
            await f.until(lambda: f.cards == 1, "resumes")
    go(t())


def test_long_spotify_limit(tmp_path):
    async def t():
        async with world(tmp_path, 18430) as f:
            await card_up(f)
            f.playing_status, f.retry_after = 429, 60000
            await f.until(lambda: f.photos[OWNER] == ["owner-own"], "the last song doesn't stay up for hours")
            asked = f.asked_spotify
            await asyncio.sleep(.5)
            assert f.asked_spotify == asked  # and Spotify is left alone
            db = sqlite3.connect(tmp_path / "t.db")
            what, reason, wait, hour, day = db.execute("SELECT what, reason, wait, last_hour, last_day FROM limits").fetchone()
            assert (what, reason, wait) == ("spotify", "QUOTA_EXCEEDED", 60000) and hour == day >= asked
            assert sum("limiting Sonora for the next 16.7 hours" in x for x in f.texts(OWNER)) == 1
    go(t())


def test_skipped_songs_are_not_shown(tmp_path):
    async def t():
        async with world(tmp_path, 18450) as f:
            await card_up(f)
            f.progress = 14900
            for song in ("Two", "Three", "Four"):
                f.song = (song, True)
                await asyncio.sleep(.2)
            assert f.photos[OWNER] == ["card-1", "owner-own"]
            f.progress = 15100
            await f.until(lambda: f.photos[OWNER] == ["card-2", "owner-own"], "the one they stayed on")
            expected = card.render(Track("Four", "Four", ["Someone"], None), jpeg(), jpeg(f.own))
            assert card.is_card(f.images["card-2"], card.fingerprint(*expected))
    go(t())


def test_looks_again_when_the_next_song_could_show():
    def song(left):
        return next_look(Track("x", "x", [], None, left), 30, 15)
    assert [song(x) for x in (200, 29, 10, 1)] == [30, 30, 26, 17]
    assert song(0) == song(-3) == song(None) == 30  # stuck at the end, or Spotify didn't say


def test_speed_shares_a_budget_and_slows_after_a_limit(tmp_path):
    cfg = Config("tok", OWNER, "id", "sec", "key", "https://sonora.test", db_path=str(tmp_path / "x.db"))
    store = Store(cfg.db_path, Fernet.generate_key())
    updater = Updater(cfg, store, None, None)
    speeds = []
    for uid in range(1, 7):
        store.ensure(uid, "x")
        store.update(uid, status="approved", conn_id="c", can_photo=1, token=b"x", last_played=time.time())
        speeds.append(round(updater._poll()))
    assert speeds == [15, 15, 15, 20, 25, 30]  # never more than 12 requests a minute
    for uid in range(3, 7):
        store.update(uid, last_played=0)  # the other four stop, and are looked at once a minute each
    assert round(updater._poll()) == 15
    assert updater._cooldown() == 70
    store.limited("photo", "Too Many Requests", 30)
    assert updater._cooldown() == 120 and round(updater._poll()) == 15
    store.limited("spotify", "QUOTA_EXCEEDED", 30)
    assert updater._poll() == 30
    store.db.execute("UPDATE limits SET at=at-?", (8 * 86400,))
    assert updater._cooldown() == 70 and round(updater._poll()) == 15
    store.close()


def test_telegram_limit_is_noted(tmp_path):
    async def t():
        async with world(tmp_path, 18440) as f:
            await set_up_owner(f)
            f.faults, f.song = ["too many"], ("One", True)
            await f.until(lambda: f.photos[OWNER] == ["card-1", "owner-own"], "card after the wait")
            db = sqlite3.connect(tmp_path / "t.db")
            assert db.execute("SELECT what, last_day FROM limits").fetchall() == [("photo", 1)]
    go(t())


def test_places_run_out(tmp_path):
    async def t():
        async with world(tmp_path, 18180, max_users=0) as f:
            f.text(ANN, "/start")
            await f.says(ANN, "every place is taken")
    go(t())


@pytest.mark.parametrize("n,access", list(enumerate(["invite", "open"])))
def test_homepage(tmp_path, n, access):
    async def t():
        async with world(tmp_path, 18280 + 10 * n, access=access) as f, aiohttp.ClientSession() as s:
            await f.until(lambda: any(m == "getUpdates" for m, _ in f.calls), "bot started")
            async with s.get(f.site + "/") as r:
                body = await r.text()
                assert r.status == 200 and "https://t.me/TestBot" in body and "{{" not in body
            assert ("Invite-only" in body) == ("Ask to join" in body) == (access == "invite")
            assert ("Message the bot" in body) == (access == "open") and body.count("<li>") == 3
            for path in set(re.findall(r'(?:src="|href="|url\()(/home/[^")]+)', body)) | {"/home/preview.png"}:
                async with s.get(f.site + path) as r:
                    assert r.status == 200, path
            async with s.get(f.site + "/home/..%2fsonora.svg") as r:
                assert r.status == 404
    go(t())


def test_open_mode_skips_the_list(tmp_path):
    async def t():
        async with world(tmp_path, 18190, access="open") as f:
            f.text(ANN, "/start")
            await f.says(ANN, "Step 1 of 2")
    go(t())


@pytest.mark.parametrize("title,artist", [("夜に駆ける", "YOASOBI"), ("좋은 날", "아이유"), ("حبيبي", "عمرو دياب"),
                                          ("Кукушка", "Кино"), ("(I Can't Get No) Satisfaction", "The Rolling Stones")])
def test_cards_draw_every_script(title, artist):
    for path, text in ((card.FONT_BOLD, title), (card.FONT_REGULAR, artist)):
        chosen = card.pick_font(path, 40, text).path
        assert {ord(c) for c in text if not c.isspace()} <= card._characters(chosen), chosen
    assert Image.open(io.BytesIO(card.render(Track("x", title, [artist], None), jpeg(), jpeg())[0])).size == (800, 800)


def test_no_boxes_for_by():
    font = card.pick_font(card.FONT_REGULAR, 44, "عمرو دياب")
    assert card.drawable("by عمرو دياب", font) == "عمرو دياب"
    assert card.drawable("by Justice", card.pick_font(card.FONT_REGULAR, 44, "Justice")) == "by Justice"
