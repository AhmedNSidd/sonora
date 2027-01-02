"""Spotify login and "what's playing"."""
import base64
import logging
import time
import urllib.parse
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("sonora")
SCOPE = "user-read-currently-playing"


class SpotifyError(Exception):
    """Something temporary. Try again later."""


class NeedsLogin(SpotifyError):
    """The login expired or was revoked. Only the person can fix it."""


class NotOnList(SpotifyError):
    """Spotify's Personal tier: this account hasn't been added in the developer dashboard."""


class Limited(SpotifyError):
    """Spotify asked us to slow down. Applies to the whole app, not one person."""


@dataclass
class Track:
    id: str
    title: str
    artists: list
    art_url: str | None
    left: float | None = None    # seconds until it ends
    played: float | None = None  # and how far in they are


class Spotify:
    def __init__(self, session, cfg, store):
        self.session, self.cfg, self.store = session, cfg, store
        self.paused_until = 0.0

    def login_url(self, state):
        return self.cfg.spotify_accounts + "/authorize?" + urllib.parse.urlencode({
            "client_id": self.cfg.spotify_client_id, "response_type": "code", "scope": SCOPE,
            "redirect_uri": self.cfg.redirect_uri, "state": state, "show_dialog": "true"})

    async def _request(self, method, url, **kw):
        if time.time() < self.paused_until:
            raise Limited("waiting for Spotify's limit to clear")
        self.store.count("spotify")
        try:
            async with self.session.request(method, url, timeout=aiohttp.ClientTimeout(total=20), **kw) as r:
                body = {}
                if r.status != 204:
                    try:
                        body = await r.json(content_type=None) or {}
                    except ValueError:
                        pass
                if r.status == 429:
                    try:
                        wait = float(r.headers.get("Retry-After", 60))
                    except ValueError:
                        wait = 60
                    self.paused_until = time.time() + max(wait, 1)
                    reason = (body.get("error") or {}) if isinstance(body, dict) else {}
                    reason = reason.get("reason", "rate limit") if isinstance(reason, dict) else "rate limit"
                    hour, day = self.store.limited("spotify", reason, wait)
                    log.warning("Spotify's limit was hit (%s): nothing more for %.0f seconds. Requests: %s in the last "
                                "1-2 hours, %s in the last day", reason, wait, hour, day)
                    raise Limited(f"Spotify's limit was hit; waiting {wait:.0f}s")
                return r.status, body
        except (aiohttp.ClientError, TimeoutError) as e:
            raise SpotifyError(type(e).__name__) from None

    async def _token(self, old_refresh=None, **data):
        basic = base64.b64encode(f"{self.cfg.spotify_client_id}:{self.cfg.spotify_client_secret}".encode()).decode()
        status, body = await self._request("POST", self.cfg.spotify_accounts + "/api/token", data=data,
                                           headers={"Authorization": "Basic " + basic})
        if status == 400 and body.get("error") == "invalid_grant":
            raise NeedsLogin("login expired or revoked")
        if status != 200 or "access_token" not in body:
            raise SpotifyError(f"token request failed ({status} {body.get('error', '')})")
        return {"access": body["access_token"], "refresh": body.get("refresh_token") or old_refresh,
                "expires": time.time() + body.get("expires_in", 3600) - 60}

    async def exchange(self, code):
        return await self._token(grant_type="authorization_code", code=code, redirect_uri=self.cfg.redirect_uri)

    async def refresh(self, token):
        return await self._token(old_refresh=token["refresh"], grant_type="refresh_token",
                                 refresh_token=token["refresh"])

    async def _playing(self, token):
        """The current Track, None if nothing is playing, or "expired" if the token needs renewing."""
        status, body = await self._request("GET", self.cfg.spotify_api + "/v1/me/player/currently-playing",
                                           headers={"Authorization": "Bearer " + token["access"]})
        if status == 401:
            return "expired"
        if status == 403:
            raise NotOnList("Spotify refused this account")
        if status not in (200, 204):
            raise SpotifyError(f"now-playing request failed ({status})")
        item = body.get("item")
        # Paused, nothing on, or a podcast
        if not body.get("is_playing") or not item or item.get("type", "track") != "track":
            return None
        images = (item.get("album") or {}).get("images") or []
        length, progress = item.get("duration_ms"), body.get("progress_ms")
        return Track(id=item.get("id") or item.get("uri") or item["name"],  # local files have no id
                     title=item["name"], artists=[a["name"] for a in item.get("artists", [])],
                     art_url=images[0]["url"] if images else None,
                     left=(length - progress) / 1000 if length and progress is not None else None,
                     played=progress / 1000 if progress is not None else None)

    async def now_playing(self, token, on_refresh):
        """The current Track or None. on_refresh saves a renewed login before it's used."""
        for attempt in range(2):
            if attempt or time.time() >= token["expires"]:
                token = await self.refresh(token)
                on_refresh(token)
            result = await self._playing(token)
            if result != "expired":
                return result
        raise NeedsLogin("Spotify rejected a fresh login")

    async def art(self, url):
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                r.raise_for_status()
                return await r.read()
        except (aiohttp.ClientError, TimeoutError) as e:
            raise SpotifyError(f"album art: {type(e).__name__}") from None
