"""Song of the Day/Week and Movie of the Day/Week.

Both features share one engine: a pool of items per server, a schedule, and a no-repeat random
pick that only starts repeating once every item has been posted (then a new cycle begins).
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import random
import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services import spotify as spotify_svc
from services import tmdb as tmdb_svc
from utils import (
    Paginator,
    add_reactions,
    confirm,
    get_reactions,
    paginate_lines,
    parse_emojis,
    parse_hhmm,
    staff_only,
    timezone_autocomplete,
    truncate,
    valid_timezone,
)

log = logging.getLogger(__name__)

KINDS = {
    "song": {"label": "Song", "emoji": "🎵", "color": 0x1DB954},
    "movie": {"label": "Movie", "emoji": "🎬", "color": 0xE50914},
}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
CATCH_UP = timedelta(hours=3)  # if the bot was offline at post time, still post within this window
MAX_IMPORT_BYTES = 2_000_000


# ====================================================================== pure helpers (unit-tested)
def _norm(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", h.lower())


_SONG_TITLE = {"trackname", "name", "title", "song", "songname", "track"}
_SONG_ARTIST = {"artistnames", "artistname", "artists", "artist"}
_SONG_URL = {"trackuri", "spotifyurl", "url", "link", "uri", "externalurl"}
_MOVIE_TITLE = {"name", "title", "film", "movie", "filmtitle"}
_MOVIE_YEAR = {"year", "releaseyear"}
_MOVIE_URL = {"letterboxduri", "url", "link"}


def parse_import_text(kind: str, text: str) -> list[dict]:
    """Parse a CSV (Exportify / Letterboxd / generic) or plain list into pool items.

    Item dict keys: title, subtitle, url, meta.
    """
    text = text.lstrip("﻿")
    if not text.strip():
        return []
    items: list[dict] = []
    rows = list(csv.reader(io.StringIO(text)))
    header = [_norm(c) for c in rows[0]] if rows else []
    title_keys = _SONG_TITLE if kind == "song" else _MOVIE_TITLE

    if len(header) > 1 and any(h in title_keys for h in header):
        def col(keys):
            return next((i for i, h in enumerate(header) if h in keys), None)

        t_i = col(title_keys)
        a_i = col(_SONG_ARTIST) if kind == "song" else col(_MOVIE_YEAR)
        u_i = col(_SONG_URL) if kind == "song" else col(_MOVIE_URL)
        for row in rows[1:]:
            if t_i is None or t_i >= len(row) or not row[t_i].strip():
                continue
            title = row[t_i].strip()
            extra = row[a_i].strip() if a_i is not None and a_i < len(row) else ""
            url = row[u_i].strip() if u_i is not None and u_i < len(row) else ""
            if kind == "song":
                items.append(
                    {
                        "title": title,
                        "subtitle": extra.replace(";", ", ") or None,
                        "url": spotify_svc.uri_to_url(url) or None,
                        "meta": {},
                    }
                )
            else:
                year = int(extra) if extra.isdigit() else None
                items.append({"title": title, "subtitle": str(year) if year else None, "url": url or None, "meta": {"year": year}})
        return items

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if kind == "song":
            if re.match(r"^(https?://open\.spotify\.com/|spotify:)", line):
                items.append({"title": line, "subtitle": None, "url": spotify_svc.uri_to_url(line), "meta": {"needs_lookup": True}})
            elif " - " in line:
                artist, title = line.split(" - ", 1)
                items.append({"title": title.strip(), "subtitle": artist.strip(), "url": None, "meta": {}})
            else:
                items.append({"title": line, "subtitle": None, "url": None, "meta": {}})
        else:
            m = re.match(r"^(.*?)[\s,]*\((\d{4})\)\s*$", line) or re.match(r"^(.*?),\s*(\d{4})\s*$", line)
            if m:
                year = int(m.group(2))
                items.append({"title": m.group(1).strip(), "subtitle": str(year), "url": None, "meta": {"year": year}})
            else:
                items.append({"title": line, "subtitle": None, "url": None, "meta": {}})
    return items


def due_period(cfg: dict, now: datetime) -> Optional[str]:
    """Return the period key (e.g. '2026-11-28' or '2026-W48') if a post is due right now, else None."""
    tz = ZoneInfo(cfg["tz"])
    now = now.astimezone(tz)
    hm = parse_hhmm(cfg["time"])
    if hm is None:
        return None
    if cfg["freq"] == "weekly" and now.weekday() != cfg["weekday"]:
        return None
    scheduled = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    if now < scheduled or now - scheduled > CATCH_UP:
        return None
    if cfg["freq"] == "weekly":
        year, week, _ = now.isocalendar()
        return f"{year}-W{week:02d}"
    return now.date().isoformat()


def next_run(cfg: dict, now: Optional[datetime] = None) -> datetime:
    tz = ZoneInfo(cfg["tz"])
    now = (now or datetime.now(tz)).astimezone(tz)
    h, m = parse_hhmm(cfg["time"]) or (12, 0)
    for add in range(0, 9):
        candidate = (now + timedelta(days=add)).replace(hour=h, minute=m, second=0, microsecond=0)
        if candidate <= now:
            continue
        if cfg["freq"] == "weekly" and candidate.weekday() != cfg["weekday"]:
            continue
        return candidate
    return now


# ====================================================================== the cog
class Rotation(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.groups = [self._build_group(kind) for kind in KINDS]

    async def cog_load(self) -> None:
        for g in self.groups:
            self.bot.tree.add_command(g)
        self.scheduler.start()

    async def cog_unload(self) -> None:
        self.scheduler.cancel()
        for g in self.groups:
            self.bot.tree.remove_command(g.name)

    # ------------------------------------------------------------ data access
    async def get_cfg(self, gid: int, kind: str) -> dict:
        db = self.bot.db
        return {
            "enabled": await db.get_bool(gid, f"{kind}_enabled", False),
            "channel": await db.get_int(gid, f"{kind}_channel"),
            "freq": await db.get(gid, f"{kind}_freq", "daily"),
            "time": await db.get(gid, f"{kind}_time", "12:00"),
            "tz": await db.get(gid, f"{kind}_tz", "UTC"),
            "weekday": await db.get_int(gid, f"{kind}_weekday", 0),
            "role": await db.get_int(gid, f"{kind}_role"),
            "last_period": await db.get(gid, f"{kind}_last_period"),
            "playlist": await db.get(gid, f"{kind}_playlist"),
            "autosync": await db.get_bool(gid, f"{kind}_autosync", True),
            "reactions": await get_reactions(db, gid, kind),
        }

    async def counts(self, gid: int, kind: str) -> tuple[int, int]:
        row = await self.bot.db.fetchone(
            "SELECT COUNT(*) AS total, COALESCE(SUM(used),0) AS used FROM pool_items WHERE guild_id=? AND kind=?",
            (gid, kind),
        )
        return row["total"], row["used"]

    async def add_items(self, gid: int, kind: str, items: list[dict], user_id: int) -> tuple[int, int]:
        existing = {
            (r["title"].lower(), (r["subtitle"] or "").lower())
            for r in await self.bot.db.fetchall("SELECT title, subtitle FROM pool_items WHERE guild_id=? AND kind=?", (gid, kind))
        }
        added = skipped = 0
        for it in items:
            title = truncate(it["title"], 200)
            sub = truncate(it.get("subtitle") or "", 200) or None
            key = (title.lower(), (sub or "").lower())
            if key in existing:
                skipped += 1
                continue
            existing.add(key)
            await self.bot.db.insert_numbered(
                "pool_items",
                gid,
                {"title": title, "subtitle": sub, "url": it.get("url"), "meta": json.dumps(it.get("meta") or {}), "added_by": user_id},
                scope={"kind": kind},
            )
            added += 1
        return added, skipped

    async def _resolve_spotify_links(self, items: list[dict]) -> None:
        """Fill in titles for bare Spotify links using the keyless oEmbed endpoint."""
        todo = [it for it in items if it["meta"].get("needs_lookup")][:150]
        sem = asyncio.Semaphore(5)

        async def one(it: dict):
            async with sem:
                data = await spotify_svc.oembed(self.bot.session, it["url"])
            if data and data.get("title"):
                it["title"] = data["title"]
                if data.get("thumbnail_url"):
                    it["meta"]["image"] = data["thumbnail_url"]
            it["meta"].pop("needs_lookup", None)

        await asyncio.gather(*(one(it) for it in todo))
        for it in items:
            it["meta"].pop("needs_lookup", None)

    # ------------------------------------------------------------ picking + posting
    async def pick(self, gid: int, kind: str) -> Optional[dict]:
        db = self.bot.db
        rows = await db.fetchall("SELECT * FROM pool_items WHERE guild_id=? AND kind=? AND used=0", (gid, kind))
        if not rows:
            all_rows = await db.fetchall("SELECT * FROM pool_items WHERE guild_id=? AND kind=?", (gid, kind))
            if not all_rows:
                return None
            await db.execute("UPDATE pool_items SET used=0 WHERE guild_id=? AND kind=?", (gid, kind))  # new cycle
            last = await db.get_int(gid, f"{kind}_last_item")
            rows = [r for r in all_rows if r["id"] != last] or all_rows
        return dict(random.choice(rows))

    async def enrich_movie(self, item: dict, meta: dict) -> dict:
        if not self.bot.tmdb_key or meta.get("tmdb_checked"):
            return meta
        found = await tmdb_svc.lookup_movie(self.bot.session, self.bot.tmdb_key, item["title"], meta.get("year"))
        meta = {**meta, "tmdb_checked": True, **(found or {})}
        await self.bot.db.execute(
            "UPDATE pool_items SET meta=?, url=COALESCE(url, ?) WHERE id=?",
            (json.dumps(meta), (found or {}).get("url"), item["id"]),
        )
        return meta

    def build_embed(self, kind: str, item: dict, meta: dict, cfg: dict, used: int, total: int) -> discord.Embed:
        info = KINDS[kind]
        word = "Week" if cfg["freq"] == "weekly" else "Day"
        embed = discord.Embed(title=f"{info['emoji']} {info['label']} of the {word}", color=info["color"])
        if kind == "song":
            name = f"**[{item['title']}]({item['url']})**" if item["url"] else f"**{item['title']}**"
            desc = name + (f"\nby {item['subtitle']}" if item["subtitle"] else "")
            if meta.get("album"):
                desc += f"\n💿 {meta['album']}"
            embed.description = desc
            if meta.get("image"):
                embed.set_thumbnail(url=meta["image"])
        else:
            year = meta.get("year")
            name = f"{item['title']} ({year})" if year else item["title"]
            embed.description = f"**[{name}]({item['url']})**" if item["url"] else f"**{name}**"
            if meta.get("overview"):
                embed.description += "\n\n" + truncate(meta["overview"], 600)
            if meta.get("rating"):
                embed.add_field(name="TMDB rating", value=f"⭐ {meta['rating']}/10")
            if meta.get("poster"):
                embed.set_image(url=meta["poster"])
        embed.set_footer(text=f"#{item['num']} • {used}/{total} played this cycle")
        return embed

    async def post_item(
        self, guild: discord.Guild, kind: str, channel: Optional[discord.abc.Messageable] = None, count: bool = True
    ) -> Optional[dict]:
        cfg = await self.get_cfg(guild.id, kind)
        target = channel or (guild.get_channel_or_thread(cfg["channel"]) if cfg["channel"] else None)
        if target is None:
            raise RuntimeError("No channel configured")
        item = await self.pick(guild.id, kind)
        if item is None:
            return None
        meta = json.loads(item["meta"] or "{}")
        if kind == "movie":
            meta = await self.enrich_movie(item, meta)
        total, used = await self.counts(guild.id, kind)
        embed = self.build_embed(kind, item, meta, cfg, used + (1 if count else 0), total)
        role = cfg["role"]
        sent = await target.send(
            content=f"<@&{role}>" if role else None,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(roles=True),
        )
        if count:
            await self.bot.db.execute(
                "UPDATE pool_items SET used=1, times_posted=times_posted+1 WHERE id=?", (item["id"],)
            )
            await self.bot.db.set(guild.id, f"{kind}_last_item", item["id"])
        item["react_problem"] = await add_reactions(sent, cfg["reactions"])
        return item

    async def sync_playlist(self, guild_id: int, playlist: str, user_id: int = 0) -> tuple[int, int]:
        tracks = await self.bot.spotify.playlist_tracks(playlist)
        items = [
            {"title": t["name"], "subtitle": t["artists"] or None, "url": t["url"], "meta": {"image": t["image"], "album": t["album"]}}
            for t in tracks
        ]
        return await self.add_items(guild_id, "song", items, user_id)

    # ------------------------------------------------------------ scheduler
    @tasks.loop(seconds=45)
    async def scheduler(self):
        for guild in self.bot.guilds:
            for kind in KINDS:
                try:
                    await self.run_scheduled(guild, kind)
                except Exception:
                    log.exception("Scheduled %s post failed in guild %s", kind, guild.id)

    @scheduler.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    async def run_scheduled(self, guild: discord.Guild, kind: str, force: bool = False) -> str:
        """The exact code path the scheduler uses. force=True pretends the schedule is due right now
        (ignores on/off, the clock, and the 'already posted today' marker). Returns a status string."""
        cfg = await self.get_cfg(guild.id, kind)
        if not cfg["channel"]:
            return "no channel is set"
        if not force:
            if not cfg["enabled"]:
                return "disabled"
            period = due_period(cfg, datetime.now(ZoneInfo(cfg["tz"])))
            if period is None or cfg["last_period"] == period:
                return "not due"
            await self.bot.db.set(guild.id, f"{kind}_last_period", period)  # claim first: never double-post
        note = ""
        if kind == "song" and cfg["playlist"] and cfg["autosync"]:
            try:
                await self.sync_playlist(guild.id, cfg["playlist"])
            except spotify_svc.SpotifyError as e:
                log.warning("Playlist auto-sync failed for guild %s: %s", guild.id, e)
                note = f" (playlist sync failed: {e})"
        item = await self.post_item(guild, kind)
        if item is None:
            return "the pool is empty, add some first" + note
        if item.get("react_problem"):
            note += f" ⚠️ reactions failed: {item['react_problem']}"
        return f"posted #{item['num']} {item['title']}" + note

    # ------------------------------------------------------------ slash commands
    def _build_group(self, kind: str) -> app_commands.Group:
        cog = self
        info = KINDS[kind]
        label, emoji = info["label"], info["emoji"]
        group = app_commands.Group(
            name=kind, description=f"{label} of the Day/Week: schedule, pool and posting", guild_only=True
        )

        # ---- config -------------------------------------------------
        @group.command(name="config", description="View or change the schedule (run with no options to view)")
        @app_commands.describe(
            channel="Channel to post in",
            frequency="Post daily or weekly",
            time="Time of day, 24h like 18:30",
            weekday="Day of the week (weekly mode only)",
            timezone="Timezone name, e.g. Africa/Casablanca",
            ping_role="Role to ping with each post",
            clear_ping="Remove the ping role",
            reactions="Emoji the bot adds to every post, e.g. <:steamhappy:123> <:steambored:456>",
            clear_reactions="Stop adding reactions",
            enabled="Turn scheduled posting on or off",
        )
        @app_commands.choices(
            frequency=[app_commands.Choice(name="Daily", value="daily"), app_commands.Choice(name="Weekly", value="weekly")],
            weekday=[app_commands.Choice(name=d, value=i) for i, d in enumerate(WEEKDAYS)],
        )
        @staff_only()
        async def config(
            interaction: discord.Interaction,
            channel: Optional[discord.TextChannel] = None,
            frequency: Optional[app_commands.Choice[str]] = None,
            time: Optional[str] = None,
            weekday: Optional[app_commands.Choice[int]] = None,
            timezone: Optional[str] = None,
            ping_role: Optional[discord.Role] = None,
            clear_ping: bool = False,
            reactions: Optional[str] = None,
            clear_reactions: bool = False,
            enabled: Optional[bool] = None,
        ):
            db, gid = cog.bot.db, interaction.guild_id
            notes: list[str] = []
            if channel is not None:
                perms = channel.permissions_for(interaction.guild.me)
                if not (perms.view_channel and perms.send_messages and perms.embed_links):
                    return await interaction.response.send_message(
                        f"❌ I need **View Channel, Send Messages and Embed Links** in {channel.mention}.", ephemeral=True
                    )
                await db.set(gid, f"{kind}_channel", channel.id)
                if enabled is None and not await db.get(gid, f"{kind}_enabled"):
                    enabled = True  # first-time setup: turn it on
                notes.append(f"channel → {channel.mention}")
            if frequency is not None:
                await db.set(gid, f"{kind}_freq", frequency.value)
                notes.append(f"frequency → {frequency.value}")
            if time is not None:
                if parse_hhmm(time) is None:
                    return await interaction.response.send_message("❌ Time must look like `18:30` (24-hour).", ephemeral=True)
                await db.set(gid, f"{kind}_time", f"{parse_hhmm(time)[0]:02d}:{parse_hhmm(time)[1]:02d}")
                notes.append(f"time → {time}")
            if weekday is not None:
                await db.set(gid, f"{kind}_weekday", weekday.value)
                notes.append(f"weekday → {weekday.name}")
            if timezone is not None:
                if not valid_timezone(timezone):
                    return await interaction.response.send_message(
                        "❌ Unknown timezone. Start typing and pick one from the list, e.g. `Africa/Casablanca`.", ephemeral=True
                    )
                await db.set(gid, f"{kind}_tz", timezone)
                notes.append(f"timezone → {timezone}")
            if ping_role is not None:
                await db.set(gid, f"{kind}_role", ping_role.id)
                notes.append(f"ping → {ping_role.mention}")
            if clear_ping:
                await db.set(gid, f"{kind}_role", None)
                notes.append("ping cleared")
            if reactions is not None:
                emojis, problems = parse_emojis(cog.bot, reactions)
                if not emojis:
                    return await interaction.response.send_message(
                        "❌ I couldn't use any of those emoji. " + "; ".join(problems), ephemeral=True
                    )
                await db.set_json(gid, f"{kind}_reactions", emojis)
                notes.append("reactions → " + " ".join(emojis))
                if problems:
                    notes.append("skipped: " + "; ".join(problems))
            if clear_reactions:
                await db.set_json(gid, f"{kind}_reactions", [])
                notes.append("reactions turned off")
            if enabled is not None:
                await db.set(gid, f"{kind}_enabled", enabled)
                notes.append("enabled" if enabled else "disabled")
            if any(x is not None for x in (frequency, time, weekday, timezone)):
                await db.set(gid, f"{kind}_last_period", None)  # let the new schedule fire today if it still can

            cfg = await cog.get_cfg(gid, kind)
            total, used = await cog.counts(gid, kind)
            nxt = next_run(cfg)
            e = discord.Embed(title=f"{emoji} {label} of the {'Week' if cfg['freq'] == 'weekly' else 'Day'}", color=info["color"])
            live = cfg["enabled"] and cfg["channel"]
            e.add_field(name="Status", value="🟢 on" if live else "⚪ off")
            e.add_field(name="Channel", value=f"<#{cfg['channel']}>" if cfg["channel"] else "not set")
            when = f"{cfg['freq']} at {cfg['time']} ({cfg['tz']})"
            if cfg["freq"] == "weekly":
                when = f"weekly, {WEEKDAYS[cfg['weekday']]} at {cfg['time']} ({cfg['tz']})"
            e.add_field(name="Schedule", value=when, inline=False)
            e.add_field(name="Ping", value=f"<@&{cfg['role']}>" if cfg["role"] else "none")
            e.add_field(name="Pool", value=f"{total} total • {used} played this cycle")
            e.add_field(name="Reactions", value=" ".join(cfg["reactions"]) or "none")
            if live:
                e.add_field(name="Next post", value=f"<t:{int(nxt.timestamp())}:F> (<t:{int(nxt.timestamp())}:R>)", inline=False)
            if kind == "song" and cfg["playlist"]:
                e.add_field(name="Spotify playlist", value=f"{cfg['playlist']}\nauto-sync: {'on' if cfg['autosync'] else 'off'}", inline=False)
            await interaction.response.send_message(
                content=("✅ Updated: " + ", ".join(notes)) if notes else None,
                embed=e,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @config.autocomplete("timezone")
        async def _tz_ac(interaction: discord.Interaction, current: str):
            return await timezone_autocomplete(interaction, current)

        # ---- add ----------------------------------------------------
        if kind == "song":

            @group.command(name="add", description="Add one song to the pool")
            @app_commands.describe(title="Song title", artist="Artist name", url="Spotify (or other) link; title can be left out if you give a Spotify link")
            @staff_only()
            async def add(interaction: discord.Interaction, title: Optional[str] = None, artist: Optional[str] = None, url: Optional[str] = None):
                if not title and not url:
                    return await interaction.response.send_message("❌ Give a title, a link, or both.", ephemeral=True)
                await interaction.response.defer(ephemeral=True)
                meta: dict = {}
                if not title and url:
                    data = await spotify_svc.oembed(cog.bot.session, url)
                    if not data or not data.get("title"):
                        return await interaction.followup.send("❌ Couldn't read that link. Add the title yourself.")
                    title = data["title"]
                    if data.get("thumbnail_url"):
                        meta["image"] = data["thumbnail_url"]
                added, _ = await cog.add_items(
                    interaction.guild_id, kind, [{"title": title, "subtitle": artist, "url": url, "meta": meta}], interaction.user.id
                )
                await interaction.followup.send("✅ Added." if added else "ℹ️ That song is already in the pool.")

        else:

            @group.command(name="add", description="Add one movie to the pool")
            @app_commands.describe(title="Movie title", year="Release year (helps poster matching)", url="Letterboxd / IMDb / any link")
            @staff_only()
            async def add(interaction: discord.Interaction, title: str, year: Optional[app_commands.Range[int, 1888, 2100]] = None, url: Optional[str] = None):
                added, _ = await cog.add_items(
                    interaction.guild_id,
                    kind,
                    [{"title": title, "subtitle": str(year) if year else None, "url": url, "meta": {"year": year}}],
                    interaction.user.id,
                )
                await interaction.response.send_message("✅ Added." if added else "ℹ️ That movie is already in the pool.", ephemeral=True)

        # ---- import-file --------------------------------------------
        hint = "Exportify CSV, or one 'Artist - Title' / Spotify link per line" if kind == "song" else "Letterboxd CSV export, or one 'Title (Year)' per line"

        @group.command(name="import-file", description=f"Import a list from a file: {hint}")
        @app_commands.describe(file="A .csv or .txt file")
        @staff_only()
        async def import_file(interaction: discord.Interaction, file: discord.Attachment):
            if file.size > MAX_IMPORT_BYTES:
                return await interaction.response.send_message("❌ File is too big (2 MB max).", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            raw = await file.read()
            text = raw.decode("utf-8-sig", errors="replace")
            items = parse_import_text(kind, text)
            if not items:
                return await interaction.followup.send("❌ I couldn't find any entries in that file.")
            if kind == "song":
                await cog._resolve_spotify_links(items)
            added, skipped = await cog.add_items(interaction.guild_id, kind, items, interaction.user.id)
            await interaction.followup.send(f"✅ Imported **{added}** new {kind}s ({skipped} already in the pool).")

        # ---- spotify playlist (songs only) ---------------------------
        if kind == "song":

            @group.command(name="playlist", description="Link a Spotify playlist and import it (run again to re-sync)")
            @app_commands.describe(url="Spotify playlist link (leave empty to re-sync the linked one)", auto_sync="Re-import automatically before each post")
            @staff_only()
            async def playlist(interaction: discord.Interaction, url: Optional[str] = None, auto_sync: Optional[bool] = None):
                db, gid = cog.bot.db, interaction.guild_id
                if auto_sync is not None:
                    await db.set(gid, "song_autosync", auto_sync)
                target = url or await db.get(gid, "song_playlist")
                if not target:
                    return await interaction.response.send_message("❌ Give me a playlist link first.", ephemeral=True)
                await interaction.response.defer(ephemeral=True)
                try:
                    added, skipped = await cog.sync_playlist(gid, target, interaction.user.id)
                except spotify_svc.SpotifyError as e:
                    return await interaction.followup.send(f"❌ {e}")
                await db.set(gid, "song_playlist", target)
                await interaction.followup.send(
                    f"✅ Imported **{added}** new tracks ({skipped} already there). Linked playlist saved; "
                    f"auto-sync is {'on' if await db.get_bool(gid, 'song_autosync', True) else 'off'}."
                )

        # ---- list / remove / clear ----------------------------------
        @group.command(name="list", description=f"Browse the {kind} pool")
        @app_commands.describe(search="Only show entries containing this text", unplayed_only="Hide entries already played this cycle")
        async def list_items(interaction: discord.Interaction, search: Optional[str] = None, unplayed_only: bool = False):
            sql = "SELECT * FROM pool_items WHERE guild_id=? AND kind=?"
            params: list = [interaction.guild_id, kind]
            if search:
                sql += " AND (title LIKE ? OR subtitle LIKE ?)"
                params += [f"%{search}%", f"%{search}%"]
            if unplayed_only:
                sql += " AND used=0"
            rows = await cog.bot.db.fetchall(sql + " ORDER BY num", params)
            lines = [
                f"{'✅' if r['used'] else '⬜'} `#{r['num']}` **{r['title']}**" + (f" — {r['subtitle']}" if r["subtitle"] else "")
                for r in rows
            ]
            pages = paginate_lines(f"{emoji} {label} pool", lines, per_page=12, color=discord.Color(info["color"]), empty="Nothing matches.")
            await Paginator.send(interaction, pages, ephemeral=True)

        @group.command(name="remove", description=f"Remove a {kind} from the pool by its #number")
        @app_commands.describe(number="The # shown in /" + kind + " list")
        @staff_only()
        async def remove(interaction: discord.Interaction, number: int):
            n = await cog.bot.db.execute(
                "DELETE FROM pool_items WHERE guild_id=? AND kind=? AND num=?", (interaction.guild_id, kind, number)
            )
            await interaction.response.send_message("✅ Removed." if n else "❌ No entry with that number.", ephemeral=True)

        @group.command(name="clear", description=f"Delete the ENTIRE {kind} pool")
        @staff_only()
        async def clear(interaction: discord.Interaction):
            if not await confirm(interaction, f"Delete **every** {kind} in the pool? This can't be undone."):
                return
            n = await cog.bot.db.execute("DELETE FROM pool_items WHERE guild_id=? AND kind=?", (interaction.guild_id, kind))
            await interaction.followup.send(f"🗑️ Deleted {n} entries.", ephemeral=True)

        # ---- post now / reset cycle ---------------------------------
        @group.command(name="post", description=f"Post a random {kind} right now")
        @app_commands.describe(count_towards_cycle="Mark it as played so it won't repeat until the cycle resets")
        @staff_only()
        async def post(interaction: discord.Interaction, count_towards_cycle: bool = True):
            await interaction.response.defer(ephemeral=True)
            cfg = await cog.get_cfg(interaction.guild_id, kind)
            target = interaction.guild.get_channel_or_thread(cfg["channel"]) if cfg["channel"] else interaction.channel
            try:
                item = await cog.post_item(interaction.guild, kind, channel=target, count=count_towards_cycle)
            except discord.Forbidden:
                return await interaction.followup.send("❌ I can't post in that channel.")
            await interaction.followup.send(f"✅ Posted in {target.mention}." if item else f"❌ The {kind} pool is empty. Add some first.")

        @group.command(name="reset-cycle", description="Mark everything as unplayed so the pool starts over")
        @staff_only()
        async def reset_cycle(interaction: discord.Interaction):
            await cog.bot.db.execute("UPDATE pool_items SET used=0 WHERE guild_id=? AND kind=?", (interaction.guild_id, kind))
            await interaction.response.send_message("✅ Cycle reset.", ephemeral=True)

        return group


async def setup(bot: commands.Bot):
    await bot.add_cog(Rotation(bot))
