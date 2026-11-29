"""Optional movie metadata (poster, summary, rating) from TMDB."""
from __future__ import annotations

import asyncio
from typing import Optional

import aiohttp


async def lookup_movie(session: aiohttp.ClientSession, key: str, title: str, year: Optional[int] = None) -> Optional[dict]:
    """Return {tmdb_id, overview, poster, rating, year, url} or None. Never raises."""
    params = {"query": title, "include_adult": "false"}
    headers = {}
    if key.startswith("eyJ"):  # v4 read-access token
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    if year:
        params["year"] = str(year)
    try:
        async with session.get(
            "https://api.themoviedb.org/3/search/movie",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=8),
        ) as r:
            if r.status != 200:
                return None
            data = await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None
    results = data.get("results") or []
    if not results:
        return None
    hit = results[0]
    release = hit.get("release_date") or ""
    return {
        "tmdb_id": hit.get("id"),
        "overview": hit.get("overview") or "",
        "poster": f"https://image.tmdb.org/t/p/w500{hit['poster_path']}" if hit.get("poster_path") else None,
        "rating": round(hit.get("vote_average") or 0, 1),
        "year": int(release[:4]) if release[:4].isdigit() else year,
        "url": f"https://www.themoviedb.org/movie/{hit.get('id')}",
    }
