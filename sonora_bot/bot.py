"""The Telegram chat: asking to join, connecting, pausing, leaving."""
import asyncio
import html
import logging
import re

from .telegram import TelegramError

log = logging.getLogger("sonora")
EMAIL = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")
COMMANDS = {"start": ("Set up, or see your status", "see where you are and what's next"),
            "pause": ("Put your own photo back", "put your own photo back for now"),
            "resume": ("Show songs again", "start showing songs again"),
            "style": ("Turn rain on or off", "turn rain on or off"),
            "reconnect": ("Connect Spotify again", "connect Spotify again"),
            "disconnect": ("Leave and delete your data", "leave Sonora and delete your data"),
            "privacy": ("What Sonora stores", "what Sonora stores")}
STYLES = {"photo": "My photo", "rain": "My photo with rain"}


def button(text, data=None, url=None):
    return [{"text": text, "url": url} if url else {"text": text, "callback_data": data}]


class Bot:
    def __init__(self, cfg, store, tg, updater):
        self.cfg, self.store, self.tg, self.updater = cfg, store, tg, updater
        self.username = ""
        self.premium = {}  # user_id -> whether they have Telegram Premium, as last seen
        self.menus = {}    # user_id, or None for everyone -> the commands in their menu
        updater.on_left = self.left

    async def run(self):
        self.username = (await self.tg.call("getMe"))["username"]
        await self._menu(None)
        for row in self.store.active():  # everyone else gets theirs when they next write
            await self._menu(row["user_id"])
        log.info("running as @%s", self.username)
        offset = 0
        while True:
            try:
                updates = await self.tg.updates(offset)
            except TelegramError as e:
                log.warning("%s", e)
                await asyncio.sleep(e.retry_after or 5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    await self.handle(update)
                except Exception:
                    log.exception("couldn't handle an update")

    async def handle(self, update):
        if conn := update.get("business_connection"):
            user = conn["user"]
            if not conn["is_enabled"] and not self.store.get(user["id"]):
                return  # removing the bot after leaving: don't store them again
            self._ensure(user)
            allowed = await self.updater.set_connection(conn)
            if allowed or conn["is_enabled"]:
                await self.status(user["id"])
        elif query := update.get("callback_query"):
            try:
                await self.on_button(query)
            finally:
                await self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
        elif (msg := update.get("message")) and msg["chat"]["type"] == "private" and msg.get("text"):
            self._ensure(msg["from"])
            await self._menu(msg["from"]["id"])
            await self.on_text(msg["from"], msg["text"].strip())

    def _ensure(self, user):
        self.premium[user["id"]] = bool(user.get("is_premium"))
        name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
        row = self.store.ensure(user["id"], name + (f" (@{user['username']})" if user.get("username") else ""))
        if row["status"] not in ("approved", "leaving") and (user["id"] == self.cfg.owner_id or self.cfg.access == "open"):
            self.store.update(user["id"], status="approved")

    def _styles(self, uid):
        """Rain moves, and only Telegram Premium shows that in chats. The owner can try it either way."""
        row = self.store.get(uid)
        rain = self.cfg.rain_clip and (self.premium.get(uid, row["style"] == "rain") or uid == self.cfg.owner_id)
        return {style: name for style, name in STYLES.items() if style != "rain" or rain}

    def _commands(self, uid):
        """The commands that do something for them. With one style, there's nothing to choose."""
        choice = uid and len(self._styles(uid)) > 1
        return {name: texts for name, texts in COMMANDS.items() if name != "style" or choice}

    def _help(self, uid):
        return "\n".join(f"/{name}: {text}" for name, (_, text) in self._commands(uid).items())

    async def _menu(self, uid):
        """Telegram's command menu: for everyone, or for one person if theirs differs or has changed."""
        commands = self._commands(uid)
        if self.menus.get(uid, self.menus.get(None)) == list(commands):
            return
        try:
            await self.tg.call("setMyCommands", scope={"type": "chat", "chat_id": uid} if uid else None,
                               commands=[{"command": name, "description": text} for name, (text, _) in commands.items()])
            self.menus[uid] = list(commands)
        except TelegramError as e:
            log.warning("%s", e)

    async def on_text(self, user, text):
        uid, row = user["id"], self.store.get(user["id"])
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else None
        if command == "/pause":
            self.store.update(uid, paused=1)
            self.updater.wake(uid)
            await self.tg.send(uid, "Paused." + (" Your own photo comes back in about a minute." if row["card"] != "none"
                                                 else "") + " Send /resume to show songs again.")
        elif command == "/resume":
            self.store.update(uid, paused=0)
            self.updater.wake(uid)
            await self.status(uid)
        elif command == "/style" and row["status"] == "approved":
            if len(self._styles(uid)) > 1:
                await self.tg.send(uid, "How should your photo look while music plays?", self._style_buttons(uid))
            else:
                await self.tg.send(uid, "Songs show up over your own photo. " + (
                    "With Telegram Premium, you can add rain to it." if self.cfg.rain_clip else "There's only this one style."))
        elif command == "/reconnect" and row["status"] == "approved":
            await self.tg.send(uid, "Tap to connect Spotify again.", [self._connect_button(uid)])
        elif command == "/disconnect":
            await self.tg.send(uid, "Leave Sonora? Your own photo comes back, and your Spotify login and "
                                    "everything else I store about you is deleted.",
                               [button("Leave and delete my data", "leave"), button("Stay", "stay")])
        elif command == "/privacy":
            await self.tg.send(uid, f"What Sonora stores and why: {self.cfg.public_url}/privacy")
        elif command == "/help":
            await self.tg.send(uid, self._help(uid))
        elif command is None and row["status"] == "awaiting_email":
            await self._request(uid, row, text)
        else:
            await self.status(uid)

    async def status(self, uid):
        """Where someone is, and the one thing to do next."""
        row = self.store.get(uid)
        if row["status"] == "leaving":
            return await self.tg.send(uid, "You're leaving Sonora. I'll message you when it's done.")
        if row["status"] == "requested":
            return await self.tg.send(uid, "You've asked to join. People are added by hand, so it can take a while. I'll message you when you're in.")
        if row["status"] != "approved":
            if self.store.places_taken(self.cfg.owner_id) >= self.cfg.max_users:
                return await self.tg.send(uid, "Sonora shows what you're playing on Spotify as your Telegram photo. "
                                               "It's a small test and every place is taken right now.")
            return await self.tg.send(
                uid, "<b>Sonora</b>: your music within earshot.\n\nWhile you play something on Spotify, your Telegram "
                     "photo becomes a card with the song. When you stop, your own photo comes back.\n\n"
                     "It's a small test for now, so someone has to let you in.", [button("Ask to join", "join")])
        if not row["token"] or row["needs_login"]:
            return await self.tg.send(uid, "<b>Step 1 of 2: connect Spotify</b>\n\nThis lets Sonora see what "
                                           "you're playing. The link works for 30 minutes.",
                                      [self._connect_button(uid)])
        if not row["can_photo"]:
            return await self.tg.send(
                uid, "<b>Step 2 of 2: let me change your photo</b>\n\n"
                     "1. Open <b>Chat Automation</b> in Telegram:\n"
                     "• iPhone: <b>Settings</b>, <b>Edit</b> at the top, scroll down\n"
                     "• Android: <b>Settings</b>, <b>Account</b>, scroll down\n"
                     "• Computer app: <b>Settings</b>, <b>My Account</b>\n"
                     "• Web: <b>Settings</b>, the ⋮ menu, <b>Edit Profile</b>, scroll down\n"
                     f"2. Add <code>@{self.username}</code>.\n"
                     "3. Choose <b>All Private Chats Except...</b>, then open <b>Excluded Chats</b> and tick every "
                     "chat category.\n"
                     "4. Open <b>Manage Profile</b> and turn on the permission to edit your <b>profile photo</b>. "
                     "Leave the other permissions as they are.\n"
                     "5. Save with the tick at the top.\n\nI'll message you when it works.")
        if row["paused"]:
            return await self.tg.send(uid, "Sonora is paused. Send /resume to show songs again.")
        await self.tg.send(uid, "You're all set. Play something on Spotify and your photo changes within about "
                                "a minute. It changes at most once every minute or two, and your own photo comes back "
                                "about 10 minutes after the music stops.\n\n" + self._help(uid))

    def _style_buttons(self, uid):
        now = self.store.get(uid)["style"]
        return [button(("✓ " if style == now else "") + name, f"style:{style}") for style, name in self._styles(uid).items()]

    async def _pick_style(self, query, style):
        """Switch right away, also for the song that's showing, and move the tick in the same message."""
        uid = query["from"]["id"]
        row = self.store.get(uid)
        if style not in self._styles(uid) or style == row["style"]:
            return
        self.store.update(uid, style=style)
        self.updater.wake(uid)
        then = ("Sonora is paused. Send /resume to see it." if row["paused"] else
                "Changing your photo now. Give it a minute or two." if row["card"] != "none" else
                "You'll see it when you play something.")
        await self.tg.call("editMessageText", chat_id=uid, message_id=query["message"]["message_id"],
                           text=f"How should your photo look while music plays?\n\n{then}",
                           reply_markup={"inline_keyboard": self._style_buttons(uid)})

    def _connect_button(self, uid):
        return button("Connect Spotify", url=f"{self.cfg.public_url}/connect/{self.store.new_login(uid)}")

    async def _request(self, uid, row, text):
        found = EMAIL.fullmatch(text)
        if not found:
            return await self.tg.send(uid, "That doesn't look like an email address. Send just the email on your "
                                           "Spotify account. You can find it at spotify.com/account.")
        await self.tg.send(
            self.cfg.owner_id,
            f"<b>{html.escape(row['name'])}</b> wants to join.\nSpotify email: <code>{html.escape(text)}</code>\n\n"
            "Add them under User Management for the app at developer.spotify.com/dashboard, then tap Let them in.",
            [button("I've added them. Let them in", f"ok:{uid}"), button("Turn down", f"no:{uid}")])
        self.store.update(uid, status="requested")
        await self.tg.send(uid, "Thanks, I've passed it on. People are added by hand, so it can take a while. I'll message you when you're in.")

    async def on_button(self, query):
        uid, data = query["from"]["id"], query.get("data", "")
        self._ensure(query["from"])
        row = self.store.get(uid)
        if data == "join" and row["status"] in ("new", "awaiting_email"):
            self.store.update(uid, status="awaiting_email")
            await self.tg.send(uid, "What's the email on your Spotify account? Spotify makes the person running "
                                    "Sonora add each tester by email, so I'll pass it on to them.")
        elif data.startswith("style:") and row["status"] == "approved":
            await self._pick_style(query, data[6:])
        elif data == "leave":
            await self.leave(uid)
        elif data == "stay":
            await self.tg.send(uid, "Nothing changed.")
        elif data[:3] in ("ok:", "no:") and uid == self.cfg.owner_id:
            await self._decide(query, int(data[3:]), data[:2] == "ok")

    async def _decide(self, query, who, approve):
        row = self.store.get(who)
        if not row or row["status"] != "requested":
            outcome = "That request is no longer open."
        elif approve and self.store.places_taken(self.cfg.owner_id) >= self.cfg.max_users:
            return await self.tg.send(self.cfg.owner_id, f"All {self.cfg.max_users} places are taken. "
                                                         "Someone has to leave first.")
        elif approve:
            self.store.update(who, status="approved")
            outcome = f"{html.escape(row['name'])} is in."
            await self.updater.say(who, "You're in!")
            await self.status(who)
        else:
            self.store.update(who, status="new")
            outcome = f"Turned down {html.escape(row['name'])}."
            await self.updater.say(who, "Sorry, there isn't a place for you in the test right now.")
        # Replaces the request, which had their email in it
        await self.tg.call("editMessageText", chat_id=self.cfg.owner_id, parse_mode="HTML", text=outcome,
                           message_id=query["message"]["message_id"])

    async def leave(self, uid):
        """Forget Spotify now. The updater takes the card down, then deletes the rest and calls left()."""
        row = self.store.get(uid)
        if row["status"] == "leaving":
            return
        self.store.finish_login(uid)
        if row["status"] != "approved":  # never let in, so there's no photo or login to undo
            self.store.delete(uid)
            return await self.tg.send(uid, "Done. Everything I stored about you is deleted.")
        self.store.update(uid, status="leaving", token=None)
        if row["card"] != "none" and row["conn_id"]:
            await self.tg.send(uid, "OK. Your own photo comes back in about a minute, and I'll message you when "
                                    "everything is deleted.")
        self.updater.wake(uid)

    async def left(self, row):
        uid = row["user_id"]
        await self.updater.say(uid, "Done. Your Spotify login and everything else I stored about you is deleted."
                               + (f"\n\nTo finish, remove @{self.username} under Chat Automation, where you "
                                  "added it."
                                  if row["conn_id"] else ""))
        if uid != self.cfg.owner_id and self.cfg.access == "invite":
            await self.updater.say(self.cfg.owner_id, f"{html.escape(row['name'])} left Sonora. You can remove them "
                                                      "under User Management in the Spotify dashboard.")
