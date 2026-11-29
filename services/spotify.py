"""Spotify helpers for Song of the Day.

Since February 2026, Development Mode apps can only read playlist items for playlists the
authorising account owns or collaborates on. So the playlist import needs a refresh token
from that account (see scripts/spotify_login.py). oEmbed needs no auth at all.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Optional

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=15)

HINT = (
    "Spotify wouldn't let the bot read that playlist (HTTP {status}). Development Mode apps can only read "
    "playlists owned or collaborated on by the account that authorised the app. Set SPOTIFY_REFRESH_TOKEN "
    "(run `python scripts/spotify_login.py` with the playlist owner's account), or use the "
    "import-file command with an Exportify CSV instead."
)


class SpotifyError(Exception):
    pass


def parse_playlist_id(text: str) -> Optional[str]:
    text = (text or "").strip()
    m = re.search(r"playlist[/:]([A-Za-z0-9]{10,})", text)
    if m:
        return m.group(1)
    return text if re.fullmatch(r"[A-Za-z0-9]{22}", text) else None


def uri_to_url(value: str) -> str:
    m = re.match(r"spotify:(track|episode):([A-Za-z0-9]+)", (value or "").strip())
    return f"https://open.spotify.com/{m.group(1)}/{m.group(2)}" if m else value


class SpotifyClient:
    def __init__(self, session: aiohttp.ClientSession, client_id, client_secret, refresh_token=None):
        self.session = session
        self.client_id = client_id or None
        self.client_secret = client_secret or None
        self.refresh_token = refresh_token or None
        self._token: Optional[str] = None
        self._expires = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def _get_token(self) -> str:
        if self._token and time.time() < self._expires - 30:
            return self._token
        if not self.configured:
            raise SpotifyError("Spotify isn't configured. Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in .env.")
        data = (
            {"grant_type": "refresh_token", "refresh_token": self.refresh_token}
            if self.refresh_token
            else {"grant_type": "client_credentials"}
        )
        try:
            async with self.session.post(
                "https://accounts.spotify.com/api/token",
                data=data,
                auth=aiohttp.BasicAuth(self.client_id, self.client_secret),
                timeout=TIMEOUT,
            ) as r:
                body = await r.json(content_type=None)
                if r.status != 200:
                    raise SpotifyError(
                        f"Spotify login failed: {body.get('error_description') or body.get('error') or r.status}"
                    )
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise SpotifyError(f"Could not reach Spotify: {e}") from e
        self._token = body["access_token"]
        self._expires = time.time() + int(body.get("expires_in", 3600))
        return self._token

    async def playlist_tracks(self, playlist: str) -> list[dict]:
        """Return [{name, artists, url, image, album}] for every track in the playlist."""
        pid = parse_playlist_id(playlist)
        if not pid:
            raise SpotifyError("That doesn't look like a Spotify playlist link.")
        tracks: list[dict] = []
        url: Optional[str] = f"https://api.spotify.com/v1/playlists/{pid}/items"
        params: Optional[dict] = {"limit": 100}
        retried = False
        while url:
            token = await self._get_token()
            try:
                async with self.session.get(
                    url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT
                ) as r:
                    if r.status == 429 and not retried:
                        retried = True
                        await asyncio.sleep(min(int(r.headers.get("Retry-After", "2")), 30))
                        continue
                    if r.status == 401:
                        self._token = None
                        raise SpotifyError("Spotify rejected the login token. Try again in a moment.")
                    if r.status in (403, 404):
                        raise SpotifyError(HINT.format(status=r.status))
                    if r.status != 200:
                        raise SpotifyError(f"Spotify returned HTTP {r.status}.")
                    page = await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                raise SpotifyError(f"Could not reach Spotify: {e}") from e
            for entry in page.get("items", []):
                track = entry.get("item") or entry.get("track")  # field was renamed in 2026
                parsed = _parse_track(track)
                if parsed:
                    tracks.append(parsed)
            url, params, retried = page.get("next"), None, False
        return tracks


def _parse_track(track: Optional[dict]) -> Optional[dict[str, Any]]:
    if not track or track.get("is_local") or not track.get("name"):
        return None
    if track.get("type") not in (None, "track"):
        return None
    images = (track.get("album") or {}).get("images") or []
    return {
        "name": track["name"],
        "artists": ", ".join(a.get("name", "") for a in track.get("artists", []) if a.get("name")),
        "url": (track.get("external_urls") or {}).get("spotify"),
        "image": images[0]["url"] if images else None,
        "album": (track.get("album") or {}).get("name"),
    }


async def oembed(session: aiohttp.ClientSession, url: str) -> Optional[dict]:
    """Keyless lookup of a Spotify link: {title, thumbnail_url}. Never raises."""
    try:
        async with session.get(
            "https://open.spotify.com/oembed", params={"url": url}, timeout=aiohttp.ClientTimeout(total=8)
        ) as r:
            if r.status != 200:
                return None
            return await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None
