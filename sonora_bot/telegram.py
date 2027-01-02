"""The few Telegram Bot API calls Sonora needs."""
import json

import aiohttp


class TelegramError(Exception):
    def __init__(self, description, code=0, retry_after=None):
        super().__init__(description)
        self.code, self.retry_after = code, retry_after

    @property
    def refused(self):
        """Telegram answered no, so nothing changed. Otherwise (a timeout, a server error) it may have."""
        return self.code in (400, 401, 403, 429)


class Telegram:
    def __init__(self, session, token, base):
        self.session = session
        self._url = f"{base}/bot{token}/"
        self._files = f"{base}/file/bot{token}/"

    async def call(self, method, files=None, http_timeout=30, **params):
        form = aiohttp.FormData()
        for key, value in params.items():
            if value is not None:
                form.add_field(key, value if isinstance(value, str) else json.dumps(value))
        for name, (data, kind) in (files or {}).items():
            form.add_field(name, data, filename=f"{name}.{kind.split('/')[1]}", content_type=kind)
        try:
            async with self.session.post(self._url + method, data=form if params or files else None,
                                         timeout=aiohttp.ClientTimeout(total=http_timeout)) as r:
                body = await r.json(content_type=None)
        except Exception as e:
            # The address holds the bot token, so never let the original error reach a log.
            raise TelegramError(f"{method}: {type(e).__name__}") from None
        if not isinstance(body, dict) or not body.get("ok"):
            body = body if isinstance(body, dict) else {}
            raise TelegramError(f"{method}: {body.get('description', 'bad response')}", body.get("error_code", 0),
                                (body.get("parameters") or {}).get("retry_after"))
        return body["result"]

    async def send(self, chat_id, text, buttons=None):
        return await self.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                               link_preview_options={"is_disabled": True},
                               reply_markup={"inline_keyboard": buttons} if buttons else None)

    async def updates(self, offset):
        # Only these three kinds. Sonora never asks for messages from people's chats.
        return await self.call("getUpdates", offset=offset, timeout=50, http_timeout=65,
                               allowed_updates=["message", "callback_query", "business_connection"])

    async def current_photo(self, user_id):
        """(id, file_id) of someone's current photo, or None if there is none or it's hidden.
        Not getUserProfilePhotos: that kept listing the old photo after a card went up."""
        photo = (await self.call("getChat", chat_id=user_id)).get("photo")
        return (photo["big_file_unique_id"], photo["big_file_id"]) if photo else None

    async def download(self, file_id):
        path = (await self.call("getFile", file_id=file_id))["file_path"]
        try:
            async with self.session.get(self._files + path, timeout=aiohttp.ClientTimeout(total=30)) as r:
                r.raise_for_status()
                return await r.read()
        except Exception as e:
            raise TelegramError(f"download: {type(e).__name__}") from None

    async def set_photo(self, conn_id, jpeg, video=None):
        """Put up a card. With a video it moves, and its first frame is the still version."""
        photo = ({"type": "animated", "animation": "attach://card", "main_frame_timestamp": 0} if video else
                 {"type": "static", "photo": "attach://card"})
        await self.call("setBusinessAccountProfilePhoto", http_timeout=60, business_connection_id=conn_id, photo=photo,
                        files={"card": (video, "video/mp4") if video else (jpeg, "image/jpeg")})

    async def remove_photo(self, conn_id):
        """Removes whatever photo is current. Telegram has no way to name one, so only Updater._take_down,
        which makes sure it's our card first, may call this."""
        await self.call("removeBusinessAccountProfilePhoto", business_connection_id=conn_id)
