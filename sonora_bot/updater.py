"""Keeps everyone's Telegram photo in step with their Spotify.

Never delete someone's own photo. Telegram can only remove "the current photo", and may answer questions
about it from a copy up to a minute old, so taking a card down follows strict rules:

  * Only _take_down removes anything, and only right after a fresh look shows the exact card we put up.
    We know the card's id because we downloaded that photo and it looked like the card we made.
  * One attempt per card. If the reply is lost we look again later, and never try that card a second time.
  * If we can't see their photo, or anything doesn't add up, we leave it all alone and say so.

What's left is someone changing their photo in the instant between that look and the removal.

A card is "none", "setting" (sent, not confirmed), "up" (confirmed) or "removing" (asked, not confirmed).
Each step is saved before it's taken, so a crash at any point ends in a fresh look, not a guess."""
import asyncio
import logging
import time
from collections import defaultdict
from datetime import datetime

from . import card
from .spotify import Limited, NeedsLogin, NotOnList, SpotifyError
from .telegram import TelegramError

log = logging.getLogger("sonora")
LOGIN_DAYS = 180   # Spotify ends each login after this long
WARN_DAYS = 7


def next_look(track, poll, play_first):
    """Seconds until it's worth asking again: when the next song could be shown, or `poll` in case they skip to one."""
    if not track.left or track.left <= 0:
        return poll
    return min(poll, track.left + play_first + 1)


class Updater:
    def __init__(self, cfg, store, tg, spotify):
        self.cfg, self.store, self.tg, self.spotify = cfg, store, tg, spotify
        self.locks = defaultdict(asyncio.Lock)  # one change to a person's photo at a time
        self.due = {}                           # user_id -> when to look at them next
        self.working = {}
        self.looked = {}                        # user_id -> when we last looked at their photo
        self.uncovered = {}                     # user_id -> their photo, as just seen under a card we removed
        self.on_left = None                     # called with someone's row once they've left
        self.started = time.monotonic()
        self.limit_told = 0                     # when the limit we last told the owner about ends

    def wake(self, user_id):
        self.due.pop(user_id, None)

    async def say(self, user_id, text, buttons=None):
        try:
            await self.tg.send(user_id, text, buttons)
        except TelegramError as e:
            log.warning("couldn't message %s: %s", user_id, e)

    async def run(self):
        try:
            while True:
                now = time.time()
                for user in self.store.active():
                    uid = user["user_id"]
                    if uid not in self.working and self.due.get(uid, 0) <= now:
                        self.working[uid] = asyncio.create_task(self._visit(uid))
                await self._warn_expiring()
                await asyncio.sleep(min(1, self.cfg.poll))
        finally:  # nothing may still be changing photos once we've stopped
            visits = list(self.working.values())
            for visit in visits:
                visit.cancel()
            await asyncio.gather(*visits, return_exceptions=True)

    async def _visit(self, uid):
        try:
            wait = await self.check(uid)
        except Limited:
            left = self.spotify.paused_until - time.time()
            await self._warn_limited(left)
            wait = max(self.cfg.poll, min(left, self.cfg.poll * 2))  # nothing is asked of Spotify until then, but cards still come down
        except TelegramError as e:
            log.warning("%s: %s", uid, e)
            if e.code == 429:
                hour, day = self.store.limited("photo", str(e), e.retry_after or 0)
                log.warning("Telegram's limit was hit. Photo changes: %s in the last 1-2 hours, %s in the last day", hour, day)
            wait = e.retry_after or (await self._recheck_connection(uid) if e.code in (400, 403) else self.cfg.poll)
        except SpotifyError as e:
            log.warning("%s: %s", uid, e)
            wait = self.cfg.poll
        except Exception:
            log.exception("%s: unexpected error", uid)
            wait = self.cfg.poll * 4
        finally:
            self.working.pop(uid, None)
        self.due[uid] = time.time() + wait

    async def check(self, uid):
        """Look at one person. Returns how many seconds to wait before the next look."""
        cfg = self.cfg
        async with self.locks[uid]:
            user = self.store.get(uid)
            if user and user["status"] == "leaving":
                if user["conn_id"] and (wait := await self._take_down(uid)):
                    return wait
                self.store.delete(uid)
                await self.on_left(user)
                return cfg.poll
            if not user or not user["conn_id"]:
                return cfg.poll
            if user["card"] in ("setting", "removing"):
                if wait := await self._resolve(uid):
                    return wait
                user = self.store.get(uid)
            token = self.store.token(uid)
            if user["status"] != "approved" or user["paused"] or user["needs_login"] or not token:
                return await self._take_down(uid) or cfg.poll
            try:
                track = await self.spotify.now_playing(token, lambda t: self.store.save_token(uid, t))
            except Limited:  # we can't tell what's playing, so after a while don't go on showing the last song
                if time.time() - user["last_played"] >= cfg.restore_after:
                    await self._take_down(uid)
                raise
            except (NeedsLogin, NotOnList) as e:
                log.info("%s: %s", uid, e)
                self.store.update(uid, needs_login=1)
                await self.say(uid, "Spotify has disconnected from Sonora, so your photo won't update. "
                                    "Send /start to connect it again.")
                return await self._take_down(uid) or cfg.poll

            now = time.time()
            if track is None:
                if now - user["last_played"] < cfg.restore_after:
                    return self._poll()
                return await self._take_down(uid) or cfg.poll_idle

            self.store.update(uid, last_played=now)
            if f"{user['style']}:{track.id}" == user["track_id"]:
                return next_look(track, self._poll(), cfg.play_first)
            wait = user["last_update"] + self._cooldown() - now
            if track.played is not None and track.played < cfg.play_first:  # they may still be skipping around
                wait = max(wait, cfg.play_first - track.played + 1)
            if wait > 0:
                return wait
            if not track.art_url:
                return cfg.poll
            return await self._show(uid, track)

    # How fast to go

    def _poll(self):
        """Seconds between looks for someone who's listening: quick for a few people, slower as more join in."""
        cfg, now = self.cfg, time.time()
        if self.store.was_limited("spotify", cfg.careful_for):
            return cfg.poll
        people = self.store.active()
        listening = sum(now - user["last_played"] < cfg.restore_after for user in people)
        budget = cfg.spotify_budget / 60 - (len(people) - listening) / cfg.poll_idle  # a second, after those who aren't
        fair = max(listening, 1) / budget if budget > 0 else cfg.poll
        return min(cfg.poll, max(cfg.poll_fast, fair))

    def _cooldown(self):
        """Seconds between changes of someone's photo."""
        slow = self.store.was_limited("photo", self.cfg.careful_for)
        return self.cfg.update_cooldown if slow else min(self.cfg.update_cooldown, self.cfg.cooldown_fast)

    # Looking at photos

    def _not_fresh(self, uid):
        """Seconds until Telegram is sure to give an up-to-date answer. 0 means a look now is fresh."""
        return max(0, self.looked.get(uid, self.started) + self.cfg.fresh_after - time.monotonic())

    async def _look(self, uid):
        try:
            return await self.tg.current_photo(uid)
        finally:
            self.looked[uid] = time.monotonic()

    async def _look_after_change(self, uid, old):
        """The current photo just after we changed it, giving Telegram a moment to stop reporting the old one."""
        for _ in range(5):
            photo = await self._look(uid)
            if photo and photo[0] != old:
                break
            await asyncio.sleep(self.cfg.settle)
        return photo

    async def _is_card(self, photo, user):
        """Whether a photo is the card we made."""
        return bool(photo and user["card_print"] and await asyncio.to_thread(
            card.is_card, await self.tg.download(photo[1]), user["card_print"]))

    # Changing photos. Each returns 0 when done, or how many seconds to wait before trying again.

    def _forget_card(self, uid):
        self.store.update(uid, card="none", card_photo=None, base_photo=None, card_print=None, track_id=None)

    async def _leave_alone(self, uid, text):
        """Something doesn't add up. Touch nothing, and stop until they say so, or cards would pile up."""
        log.warning("%s: left their photo alone", uid)
        leaving = self.store.get(uid)["status"] == "leaving"
        self._forget_card(uid)
        if not leaving:
            self.store.update(uid, paused=1)
        await self.say(uid, text + ("" if leaving else " I've paused. Send /resume to show songs again."))

    async def _show(self, uid, track):
        art = await self.spotify.art(track.art_url)
        if wait := await self._take_down(uid):  # the last card first, so they don't pile up
            return wait
        if self.store.get(uid)["paused"]:
            return self.cfg.poll
        base = self.uncovered.pop(uid, None)  # their own photo, if we saw it a moment ago under the last card
        if not base:
            if wait := self._not_fresh(uid):
                return wait
            base = await self._look(uid)
        if not base:
            await self._leave_alone(uid, "I can't see your profile photo, so I won't change it. If you have one, "
                                         "open Telegram's <b>Settings</b>, <b>Privacy and Security</b>, "
                                         "<b>Profile Photos</b>, and let everybody or this bot see it. If you don't, "
                                         "add one.")
            return self.cfg.poll
        style = self.store.get(uid)["style"]
        try:
            photo = await self.tg.download(base[1])
            image, text = await asyncio.to_thread(card.render, track, art, photo)
        except (TelegramError, OSError) as e:
            log.warning("%s: couldn't make a card, trying again soon: %s", uid, e)
            return self.cfg.fresh_after
        looks = await asyncio.to_thread(card.fingerprint, image, text)
        video = await self._rain(uid, image, text) if style == "rain" and self.cfg.rain_clip else None
        user = self.store.get(uid)
        if user["paused"] or user["status"] != "approved" or not user["conn_id"]:
            return 0
        self.store.update(uid, card="setting", card_photo=None, base_photo=base[0], card_print=looks,
                          track_id=f"{style}:{track.id}", last_update=time.time())
        try:
            self.store.count("photo")
            try:
                await self.tg.set_photo(user["conn_id"], image, video)
            except TelegramError as e:
                if not video or e.code != 400:
                    raise
                log.warning("%s: no moving card, using a still one: %s", uid, e)  # refused, so nothing changed
                await self.tg.set_photo(user["conn_id"], image)
        except TelegramError as e:
            if e.refused:
                self._forget_card(uid)
                raise
            log.warning("%s: %s", uid, e)
            return self.cfg.fresh_after
        photo = await self._look_after_change(uid, base[0])
        if not photo or photo[0] == base[0] or not await self._is_card(photo, self.store.get(uid)):
            return self._not_fresh(uid)  # _resolve looks again
        self.store.update(uid, card="up", card_photo=photo[0])
        log.info("%s: card up", uid)
        return self._cooldown()

    async def _rain(self, uid, image, text):
        """The card with rain on it, or None to use the still one."""
        try:
            return await asyncio.to_thread(card.rain, image, text, self.cfg.rain_clip)
        except Exception as e:
            log.warning("%s: couldn't add rain: %s", uid, e)

    async def _take_down(self, uid):
        """Remove our card, which brings their own photo back."""
        self.uncovered.pop(uid, None)
        user = self.store.get(uid)
        if user["card"] in ("setting", "removing"):
            if wait := await self._resolve(uid):
                return wait
            user = self.store.get(uid)
        if user["card"] == "none":
            return 0
        if wait := self._not_fresh(uid):
            return wait
        photo = await self._look(uid)
        if not photo:
            await self._leave_alone(uid, "I can't see your profile photo any more, so I haven't touched it. If the "
                                         "song card is still up, please delete it yourself.")
            return 0
        if not user["card_photo"] or photo[0] != user["card_photo"]:
            self._forget_card(uid)
            await self.say(uid, "You changed your photo while a song was showing, so I left yours alone. "
                                "The song card may still be among your older profile photos.")
            return 0

        # Nothing slow may come between the look above and the removal
        self.store.update(uid, card="removing")
        self.store.count("photo")
        try:
            await self.tg.remove_photo(user["conn_id"])
        except TelegramError as e:
            if e.refused:
                self.store.update(uid, card="up")
                raise
            log.warning("%s: %s", uid, e)
            return self.cfg.fresh_after
        photo = await self._look_after_change(uid, user["card_photo"])
        if not photo or photo[0] != user["base_photo"]:
            return self._not_fresh(uid)  # _resolve looks again
        self._forget_card(uid)
        self.uncovered[uid] = photo
        log.info("%s: card down", uid)
        return 0

    async def _resolve(self, uid):
        """Find out how an unconfirmed change ended. Only looks, never changes a photo."""
        if wait := self._not_fresh(uid):
            return wait
        user = self.store.get(uid)
        photo = await self._look(uid)
        if photo and photo[0] == user["base_photo"]:
            self._forget_card(uid)  # their own photo is showing
        elif user["card"] == "setting":
            if await self._is_card(photo, user):
                self.store.update(uid, card="up", card_photo=photo[0])
            else:
                await self._leave_alone(uid, "I couldn't tell whether your last song card went up, so I haven't touched "
                                             "your photo. If you see the card, please delete it yourself.")
        elif photo and photo[0] == user["card_photo"]:
            await self._leave_alone(uid, "I tried to take the song card down, but it's still showing. Please delete it "
                                         "yourself. If you changed your photo in the last few minutes, check that the "
                                         "new one is still there.")
        else:
            self._forget_card(uid)
            await self.say(uid, "I took the song card down, but your photo isn't the one that was there before. If you "
                                "didn't change it, check your profile photos.")
        return 0

    async def _recheck_connection(self, uid):
        """Telegram refused a change. See whether we still have permission."""
        user = self.store.get(uid)
        if user and user["conn_id"]:
            try:
                await self.set_connection(await self.tg.call("getBusinessConnection",
                                                             business_connection_id=user["conn_id"]))
            except TelegramError as e:
                log.warning("%s: %s", uid, e)
        return 600 if self.store.get(uid) and self.store.get(uid)["conn_id"] else self.cfg.poll

    async def set_connection(self, conn):
        """Record what someone allowed, or that they removed the bot. True if photos are allowed."""
        uid = conn["user"]["id"]
        user = self.store.get(uid)
        if not user:
            return False
        rights = conn.get("rights") or {}
        allowed = bool(conn["is_enabled"] and rights.get("can_edit_profile_photo"))
        if not allowed and user["card"] != "none":
            await self.say(uid, "I can't change your photo any more, so the song card is still up. Delete it in "
                                "Telegram and your own photo comes back.")
            self._forget_card(uid)
        self.store.update(uid, conn_id=conn["id"] if conn["is_enabled"] else None, can_photo=int(allowed))
        self.wake(uid)
        return allowed

    async def _warn_limited(self, left):
        """Tell the owner once if Spotify has shut us out for long."""
        if left > 600 and time.time() > self.limit_told:
            self.limit_told = time.time() + left
            await self.say(self.cfg.owner_id, f"Spotify is limiting Sonora for the next {left / 3600:.1f} hours. Songs "
                                              "won't show for anyone until then. It carries on by itself.")

    async def _warn_expiring(self):
        today = datetime.now().date().isoformat()
        for user in self.store.with_token():
            days = LOGIN_DAYS - (time.time() - (user["authorized_at"] or time.time())) / 86400
            if user["needs_login"] or days > WARN_DAYS or user["warned_day"] == today:
                continue
            self.store.update(user["user_id"], warned_day=today)
            when = "today" if days < 1 else f"in {int(days)} day{'s' if int(days) != 1 else ''}"
            await self.say(user["user_id"], f"Spotify will disconnect Sonora {when}. It does this every 6 months. "
                                            "Send /reconnect to renew it.")
