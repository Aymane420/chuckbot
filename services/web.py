"""Safe-ish page title fetching (blocks private/loopback addresses, validates every redirect)."""
from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import socket
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp

_OG_RE = [
    re.compile(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']', re.I),
]
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


async def is_public_host(host: str) -> bool:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0]).is_global:
                return False
        except ValueError:
            return False
    return bool(infos)


def extract_title(page: str) -> Optional[str]:
    for rx in _OG_RE:
        m = rx.search(page)
        if m:
            return html.unescape(m.group(1)).strip()[:200] or None
    m = _TITLE_RE.search(page)
    if m:
        return re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()[:200] or None
    return None


async def fetch_title(session: aiohttp.ClientSession, url: str, max_redirects: int = 3) -> Optional[str]:
    """Return a page title, or None. Never raises."""
    try:
        for _ in range(max_redirects + 1):
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return None
            if not await is_public_host(parsed.hostname):
                return None
            async with session.get(
                url,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=6),
                headers={"User-Agent": "Mozilla/5.0 (compatible; LinkArchiveBot/1.0)"},
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        return None
                    url = urljoin(url, location)
                    continue
                if resp.status != 200 or "html" not in resp.headers.get("Content-Type", ""):
                    return None
                raw = await resp.content.read(150_000)
                return extract_title(raw.decode("utf-8", errors="ignore"))
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None
    return None
