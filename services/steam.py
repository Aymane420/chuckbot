"""Steam helpers. Store endpoints need no key; profile lookups need STEAM_API_KEY."""
from __future__ import annotations

import re
from typing import Any, Optional, Sequence

import aiohttp

STORE = "https://store.steampowered.com"
API = "https://api.steampowered.com"
TIMEOUT = aiohttp.ClientTimeout(total=12)


class SteamError(Exception):
    pass


async def _get_json(session: aiohttp.ClientSession, url: str, params: Optional[dict] = None) -> Any:
    try:
        async with session.get(url, params=params, timeout=TIMEOUT) as r:
            if r.status == 403:
                raise SteamError("Steam rejected the request (403) - check STEAM_API_KEY.")
            if r.status != 200:
                raise SteamError(f"Steam returned HTTP {r.status}.")
            return await r.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError) as e:
        raise SteamError(f"Could not reach Steam: {e}") from e


def header_image(appid: int) -> str:
    return f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg"


def store_url(appid: int) -> str:
    return f"{STORE}/app/{appid}"


# ------------------------------------------------------------------ store (no key)
async def store_search(session, term: str, cc: str = "us") -> list[dict]:
    data = await _get_json(session, f"{STORE}/api/storesearch/", {"term": term, "l": "english", "cc": cc})
    return [i for i in data.get("items", []) if i.get("id")]


async def app_prices(session, appids: Sequence[int], cc: str = "us") -> dict[int, Optional[dict]]:
    """appid -> price_overview dict (or None when free / unpriced / unavailable)."""
    out: dict[int, Optional[dict]] = {}
    ids = list(dict.fromkeys(appids))
    for i in range(0, len(ids), 25):
        chunk = ids[i : i + 25]
        data = await _get_json(
            session,
            f"{STORE}/api/appdetails",
            {"appids": ",".join(map(str, chunk)), "filters": "price_overview", "cc": cc},
        )
        for key, val in data.items():
            body = val.get("data") if isinstance(val, dict) else None
            out[int(key)] = body.get("price_overview") if isinstance(body, dict) else None
    return out


async def app_details(session, appid: int, cc: str = "us") -> Optional[dict]:
    data = await _get_json(session, f"{STORE}/api/appdetails", {"appids": appid, "cc": cc, "l": "english"})
    entry = data.get(str(appid)) or {}
    return entry.get("data") if entry.get("success") else None


async def app_news(session, appid: int, count: int = 8) -> list[dict]:
    data = await _get_json(
        session,
        f"{API}/ISteamNews/GetNewsForApp/v2/",
        {"appid": appid, "count": count, "maxlength": 500, "format": "json"},
    )
    return (data.get("appnews") or {}).get("newsitems", [])


async def resolve_game(session, text: str, cc: str = "us") -> Optional[tuple[int, str]]:
    """Turn an autocomplete value (appid), a store URL or a free-text name into (appid, name)."""
    text = text.strip()
    m = re.search(r"store\.steampowered\.com/app/(\d+)", text)
    if m:
        text = m.group(1)
    if text.isdigit():
        details = await app_details(session, int(text), cc)
        return (int(text), details["name"]) if details else None
    results = await store_search(session, text, cc)
    return (int(results[0]["id"]), results[0]["name"]) if results else None


def state_from_details(details: dict) -> str:
    """'unreleased' | 'early_access' | 'released'."""
    if (details.get("release_date") or {}).get("coming_soon"):
        return "unreleased"
    for genre in details.get("genres") or []:
        if str(genre.get("id")) == "70":  # Steam's Early Access genre
            return "early_access"
    return "released"


# ------------------------------------------------------------------ web API (key)
STEAMID_RE = re.compile(r"^\d{17}$")


def parse_steam_input(text: str) -> tuple[str, str]:
    """('id', steamid64) or ('vanity', name)."""
    text = text.strip().rstrip("/")
    m = re.search(r"steamcommunity\.com/profiles/(\d{17})", text)
    if m:
        return "id", m.group(1)
    m = re.search(r"steamcommunity\.com/id/([\w\-]+)", text)
    if m:
        return "vanity", m.group(1)
    if STEAMID_RE.match(text):
        return "id", text
    return "vanity", text


async def resolve_vanity(session, key: str, vanity: str) -> Optional[str]:
    data = await _get_json(session, f"{API}/ISteamUser/ResolveVanityURL/v1/", {"key": key, "vanityurl": vanity})
    resp = data.get("response", {})
    return resp.get("steamid") if resp.get("success") == 1 else None


async def resolve_steamid(session, key: str, text: str) -> Optional[str]:
    kind, value = parse_steam_input(text)
    return value if kind == "id" else await resolve_vanity(session, key, value)


async def player_summary(session, key: str, steamid: str) -> Optional[dict]:
    data = await _get_json(session, f"{API}/ISteamUser/GetPlayerSummaries/v2/", {"key": key, "steamids": steamid})
    players = data.get("response", {}).get("players", [])
    return players[0] if players else None


async def recent_games(session, key: str, steamid: str, count: int = 10) -> list[dict]:
    data = await _get_json(
        session, f"{API}/IPlayerService/GetRecentlyPlayedGames/v1/", {"key": key, "steamid": steamid, "count": count}
    )
    return data.get("response", {}).get("games", [])


async def owned_games(session, key: str, steamid: str) -> dict:
    data = await _get_json(
        session,
        f"{API}/IPlayerService/GetOwnedGames/v1/",
        {"key": key, "steamid": steamid, "include_appinfo": 1, "include_played_free_games": 1},
    )
    return data.get("response", {})
