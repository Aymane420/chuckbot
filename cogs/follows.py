"""Game release alerts (incl. optional Early Access) and update / patch / DLC notifications, via Steam."""
from __future__ import annotations

import logging
import re
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services import steam
from utils import BLURPLE, Paginator, default_mode, notify_users, paginate_lines, staff_only, truncate

log = logging.getLogger(__name__)
MAX_PER_USER = 100
DEFAULT_KEYWORDS = "update,patch,dlc,expansion,season,release,launch,roadmap"
STATE_LABEL = {"unreleased": "not released yet", "early_access": "in Early Access", "released": "released"}
_BBCODE = re.compile(r"\[/?[a-zA-Z0-9=*\-_ ]+\]|\{STEAM_CLAN_IMAGE\}\S*")


def classify_transition(prev: str, cur: str, wants_release: bool, wants_ea: bool) -> Optional[str]:
    """Return 'early_access' | 'released' | 'full_release' | None for a state change."""
    if prev == cur:
        return None
    if cur == "early_access" and prev == "unreleased" and wants_ea:
        return "early_access"
    if cur == "released" and wants_release:
        return "released" if prev == "unreleased" else "full_release"
    return None


def is_major(item: dict, keywords: list[str]) -> bool:
    title = (item.get("title") or "").lower()
    tags = [t.lower() for t in (item.get("tags") or [])]
    return "patchnotes" in tags or any(k in title for k in keywords)


def clean_news(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _BBCODE.sub("", text or "")).strip()


class Follows(commands.Cog):
    follow = app_commands.Group(name="follow", description="Follow games for release and update alerts", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.last_run: dict[int, float] = {}
        self._cache: dict[tuple, tuple[float, object]] = {}

    async def cog_load(self) -> None:
        self.poller.start()

    async def cog_unload(self) -> None:
        self.poller.cancel()

    async def _cached(self, key: tuple, factory, ttl: int = 600):
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        value = await factory()
        self._cache[key] = (time.monotonic(), value)
        return value

    # ------------------------------------------------------------ autocomplete
    async def _search_ac(self, interaction: discord.Interaction, current: str):
        if len(current) < 2:
            return []
        try:
            results = await steam.store_search(self.bot.session, current)
        except steam.SteamError:
            return []
        return [app_commands.Choice(name=truncate(r["name"], 100), value=str(r["id"])) for r in results[:25]]

    async def _mine_ac(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall(
            "SELECT appid, name FROM follows WHERE guild_id=? AND user_id=? AND name LIKE ? ORDER BY name LIMIT 25",
            (interaction.guild_id, interaction.user.id, f"%{current}%"),
        )
        return [app_commands.Choice(name=truncate(r["name"], 100), value=str(r["appid"])) for r in rows]

    # ------------------------------------------------------------ commands
    @follow.command(name="add", description="Follow a Steam game")
    @app_commands.describe(
        game="Start typing a game name (or paste a Steam store link)",
        releases="Alert me when it releases",
        early_access="Also alert me when it launches into Early Access",
        updates="Alert me about patches, DLC and announcements",
        major_only="Only major updates (patch notes, DLC, seasons...). Off = every news post",
    )
    async def add(
        self,
        interaction: discord.Interaction,
        game: str,
        releases: bool = True,
        early_access: bool = False,
        updates: bool = True,
        major_only: bool = True,
    ):
        await interaction.response.defer(ephemeral=True)
        db, gid = self.bot.db, interaction.guild_id
        count = (await db.fetchone("SELECT COUNT(*) c FROM follows WHERE guild_id=? AND user_id=?", (gid, interaction.user.id)))["c"]
        try:
            found = await steam.resolve_game(self.bot.session, game)
            if not found:
                return await interaction.followup.send("❌ I couldn't find that game on Steam.")
            appid, name = found
            details = await steam.app_details(self.bot.session, appid)
            if not details:
                return await interaction.followup.send("❌ Steam has no public store page for that game (yet).")
            news = await steam.app_news(self.bot.session, appid, 5) if updates else []
        except steam.SteamError as e:
            return await interaction.followup.send(f"❌ {e}")
        existing = await db.fetchone("SELECT id FROM follows WHERE guild_id=? AND user_id=? AND appid=?", (gid, interaction.user.id, appid))
        if existing is None and count >= MAX_PER_USER:
            return await interaction.followup.send(f"❌ You're following the maximum of {MAX_PER_USER} games.")
        state = steam.state_from_details(details)
        baseline = max((n.get("date", 0) for n in news), default=int(time.time()))
        await db.execute(
            "INSERT INTO follows (guild_id, user_id, appid, name, releases, early_access, updates, major_only, state, last_news_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(guild_id, user_id, appid) DO UPDATE SET "
            "releases=excluded.releases, early_access=excluded.early_access, updates=excluded.updates, major_only=excluded.major_only",
            (gid, interaction.user.id, appid, name, int(releases), int(early_access), int(updates), int(major_only), state, baseline),
        )
        bits = [b for b, on in (("release", releases), ("Early Access", early_access), ("updates (major only)" if major_only else "all updates", updates)) if on]
        e = discord.Embed(
            title=f"{'Updated' if existing else 'Following'}: {name}",
            url=steam.store_url(appid),
            description=f"Status: **{STATE_LABEL[state]}**" + (f" ({(details.get('release_date') or {}).get('date')})" if state == "unreleased" and (details.get("release_date") or {}).get("date") else "")
            + f"\nAlerts: {', '.join(bits) or 'none'}",
            color=BLURPLE,
        )
        e.set_thumbnail(url=steam.header_image(appid))
        await interaction.followup.send(embed=e)

    @add.autocomplete("game")
    async def _add_ac(self, interaction: discord.Interaction, current: str):
        return await self._search_ac(interaction, current)

    @follow.command(name="remove", description="Stop following a game")
    @app_commands.describe(game="Pick from your followed games")
    async def remove(self, interaction: discord.Interaction, game: str):
        where = "appid=?" if game.isdigit() else "name LIKE ?"
        n = await self.bot.db.execute(
            f"DELETE FROM follows WHERE guild_id=? AND user_id=? AND {where}",
            (interaction.guild_id, interaction.user.id, int(game) if game.isdigit() else f"%{game}%"),
        )
        await interaction.response.send_message("✅ Unfollowed." if n else "❌ You aren't following that.", ephemeral=True)

    @remove.autocomplete("game")
    async def _remove_ac(self, interaction: discord.Interaction, current: str):
        return await self._mine_ac(interaction, current)

    @follow.command(name="list", description="Show the games someone follows")
    async def list_(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        target = user or interaction.user
        rows = await self.bot.db.fetchall("SELECT * FROM follows WHERE guild_id=? AND user_id=? ORDER BY name", (interaction.guild_id, target.id))
        lines = []
        for r in rows:
            flags = [t for t, on in (("release", r["releases"]), ("EA", r["early_access"]), ("updates" if r["major_only"] else "all news", r["updates"])) if on]
            lines.append(f"[{r['name']}]({steam.store_url(r['appid'])}) — {STATE_LABEL.get(r['state'], r['state'])} • {', '.join(flags) or 'muted'}")
        await Paginator.send(interaction, paginate_lines(f"📌 {target.display_name}'s followed games", lines, 10, BLURPLE, "Not following anything yet."), ephemeral=True)

    @follow.command(name="config", description="View or change follow-alert settings (run with no options to view)")
    @app_commands.describe(
        channel="Channel for alerts (followers get pinged)",
        delivery="Where alerts go: the channel, DMs, or both",
        keywords="Comma-separated words that mark a news post as a 'major' update",
        interval="Minutes between checks (15-1440)",
        enabled="Turn alerts on or off",
    )
    @app_commands.choices(
        delivery=[
            app_commands.Choice(name="Channel (ping users)", value="channel"),
            app_commands.Choice(name="DMs only", value="dm"),
            app_commands.Choice(name="Both", value="both"),
        ]
    )
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        delivery: Optional[app_commands.Choice[str]] = None,
        keywords: Optional[str] = None,
        interval: Optional[app_commands.Range[int, 15, 1440]] = None,
        enabled: Optional[bool] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                return await interaction.response.send_message(f"❌ I need **View Channel, Send Messages and Embed Links** in {channel.mention}.", ephemeral=True)
            await db.set(gid, "follows_channel", channel.id)
        if delivery is not None:
            await db.set(gid, "follows_mode", delivery.value)
        for key, val in (("follows_keywords", keywords), ("follows_interval", interval), ("follows_enabled", enabled)):
            if val is not None:
                await db.set(gid, key, val)
        mode, ch = await default_mode(db, gid, "follows")
        e = discord.Embed(title="📌 Follow alert settings", color=BLURPLE)
        e.add_field(name="Status", value="🟢 on" if await db.get_bool(gid, "follows_enabled", True) else "⚪ off")
        e.add_field(name="Delivery", value=mode)
        e.add_field(name="Channel", value=f"<#{ch}>" if ch else "not set")
        e.add_field(name="Check every", value=f"{await db.get_int(gid, 'follows_interval', 30)} min")
        e.add_field(name="'Major update' keywords", value=await db.get(gid, "follows_keywords", DEFAULT_KEYWORDS), inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)

    # ------------------------------------------------------------ polling
    @tasks.loop(minutes=5)
    async def poller(self):
        now = time.monotonic()
        for guild in self.bot.guilds:
            try:
                if not await self.bot.db.get_bool(guild.id, "follows_enabled", True):
                    continue
                interval = await self.bot.db.get_int(guild.id, "follows_interval", 30)
                last = self.last_run.get(guild.id)
                if last is not None and now - last < interval * 60:
                    continue
                self.last_run[guild.id] = now
                await self.check_guild(guild)
            except Exception:
                log.exception("Follow check failed for guild %s", guild.id)

    @poller.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    async def check_guild(self, guild: discord.Guild):
        db = self.bot.db
        rows = await db.fetchall("SELECT * FROM follows WHERE guild_id=?", (guild.id,))
        if not rows:
            return
        keywords = [k.strip().lower() for k in (await db.get(guild.id, "follows_keywords", DEFAULT_KEYWORDS)).split(",") if k.strip()]
        mode, channel_id = await default_mode(db, guild.id, "follows")
        by_app: dict[int, list] = {}
        for r in rows:
            by_app.setdefault(r["appid"], []).append(r)

        for appid, followers in by_app.items():
            name = followers[0]["name"]
            try:
                details = await self._cached(("details", appid), lambda a=appid: steam.app_details(self.bot.session, a))
                need_news = any(f["updates"] for f in followers)
                news = await self._cached(("news", appid), lambda a=appid: steam.app_news(self.bot.session, a, 8)) if need_news else []
            except steam.SteamError as e:
                log.warning("Steam lookup failed for %s: %s", appid, e)
                continue

            release_events: dict[str, set[int]] = {}
            news_events: dict[str, tuple[dict, set[int]]] = {}
            newest = max((n.get("date", 0) for n in news), default=0)
            state = steam.state_from_details(details) if details else None

            for f in followers:
                if state and state != f["state"]:
                    event = classify_transition(f["state"], state, bool(f["releases"]), bool(f["early_access"]))
                    if event:
                        release_events.setdefault(event, set()).add(f["user_id"])
                    await db.execute("UPDATE follows SET state=? WHERE id=?", (state, f["id"]))
                if f["updates"] and news:
                    fresh = [n for n in news if n.get("date", 0) > f["last_news_ts"]]
                    for n in fresh:
                        if f["major_only"] and not is_major(n, keywords):
                            continue
                        news_events.setdefault(str(n.get("gid")), (n, set()))[1].add(f["user_id"])
                    if newest > f["last_news_ts"]:
                        await db.execute("UPDATE follows SET last_news_ts=? WHERE id=?", (newest, f["id"]))

            titles = {
                "early_access": f"🧪 {name} just launched in Early Access!",
                "released": f"🚀 {name} is out now!",
                "full_release": f"✅ {name} is out of Early Access!",
            }
            for event, users in release_events.items():
                e = discord.Embed(title=titles[event], url=steam.store_url(appid), color=discord.Color.green())
                e.set_image(url=steam.header_image(appid))
                await notify_users(self.bot, guild, channel_id=channel_id, mode=mode, user_ids=list(users), embed=e)

            for n, users in sorted(news_events.values(), key=lambda x: x[0].get("date", 0))[-3:]:  # at most 3 newest per game
                e = discord.Embed(
                    title=truncate(f"📰 {name}: {n.get('title', 'News')}", 250),
                    url=n.get("url"),
                    description=truncate(clean_news(n.get("contents", "")), 400) or None,
                    color=BLURPLE,
                )
                e.set_thumbnail(url=steam.header_image(appid))
                if n.get("feedlabel"):
                    e.set_footer(text=n["feedlabel"])
                await notify_users(self.bot, guild, channel_id=channel_id, mode=mode, user_ids=list(users), embed=e)


async def setup(bot: commands.Bot):
    await bot.add_cog(Follows(bot))
