"""Free game alerts: Epic Games Store (direct) + GamerPower (Steam, GOG, itch.io, Ubisoft, ...)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import GREEN, staff_only, truncate

log = logging.getLogger(__name__)

EPIC_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
GAMERPOWER_URL = "https://www.gamerpower.com/api/giveaways"
PLATFORMS = ["epic", "steam", "gog", "itch", "ubisoft", "console", "mobile", "other"]
DEFAULT_PLATFORMS = ["epic", "steam", "gog", "itch", "ubisoft", "other"]
_NEEDLES = {
    "epic": ("epic",),
    "steam": ("steam",),
    "gog": ("gog",),
    "itch": ("itch",),
    "ubisoft": ("ubisoft", "uplay"),
    "console": ("xbox", "playstation", "ps4", "ps5", "switch", "nintendo"),
    "mobile": ("android", "ios"),
}


def platform_key(platforms: str) -> str:
    low = platforms.lower()
    for key, needles in _NEEDLES.items():
        if any(n in low for n in needles):
            return key
    return "other"


def _parse_end(value: Optional[str]) -> Optional[datetime]:
    if not value or value.upper() == "N/A":
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def fetch_epic(session: aiohttp.ClientSession) -> list[dict]:
    async with session.get(
        EPIC_URL,
        params={"locale": "en-US", "country": "US", "allowCountries": "US"},
        timeout=aiohttp.ClientTimeout(total=15),
    ) as r:
        r.raise_for_status()
        data = await r.json(content_type=None)
    out = []
    for el in (((data.get("data") or {}).get("Catalog") or {}).get("searchStore") or {}).get("elements", []):
        offers = [o for g in ((el.get("promotions") or {}).get("promotionalOffers") or []) for o in g.get("promotionalOffers", [])]
        free = [o for o in offers if (o.get("discountSetting") or {}).get("discountPercentage") == 0]
        if not free:
            continue
        offer = free[0]
        slug = next((m.get("pageSlug") for m in (el.get("offerMappings") or []) if m.get("pageSlug")), None) or el.get("productSlug") or el.get("urlSlug")
        image = next((i["url"] for i in el.get("keyImages", []) if i.get("type") in ("OfferImageWide", "DieselStoreFrontWide", "Thumbnail")), None)
        worth = (((el.get("price") or {}).get("totalPrice") or {}).get("fmtPrice") or {}).get("originalPrice")
        out.append(
            {
                "source": "epic",
                "id": f"{el.get('id')}:{offer.get('startDate')}",
                "title": el.get("title", "Unknown game"),
                "url": f"https://store.epicgames.com/en-US/p/{slug.replace('/home', '')}" if slug else "https://store.epicgames.com/en-US/free-games",
                "image": image,
                "end": _parse_end(offer.get("endDate")),
                "platform": "epic",
                "platform_label": "Epic Games Store",
                "worth": worth if worth and worth != "0" else None,
            }
        )
    return out


async def fetch_gamerpower(session: aiohttp.ClientSession) -> list[dict]:
    async with session.get(
        GAMERPOWER_URL, params={"type": "game", "sort-by": "date"}, timeout=aiohttp.ClientTimeout(total=15)
    ) as r:
        r.raise_for_status()
        data = await r.json(content_type=None)
    out = []
    for g in data if isinstance(data, list) else []:
        platforms = g.get("platforms") or ""
        if g.get("status") != "Active" or "epic" in platforms.lower():  # Epic is covered by the direct feed
            continue
        out.append(
            {
                "source": "gamerpower",
                "id": str(g.get("id")),
                "title": g.get("title", "Unknown game").replace(" (Steam) Giveaway", "").replace(" Giveaway", ""),
                "url": g.get("open_giveaway_url") or g.get("gamerpower_url"),
                "image": g.get("image") or g.get("thumbnail"),
                "end": _parse_end(g.get("end_date")),
                "platform": platform_key(platforms),
                "platform_label": platforms,
                "worth": g.get("worth") if g.get("worth") not in (None, "N/A") else None,
            }
        )
    return out


def build_embed(item: dict) -> discord.Embed:
    e = discord.Embed(title=f"🎁 Free: {truncate(item['title'], 200)}", url=item["url"], color=GREEN)
    price = f"~~{item['worth']}~~ **FREE**" if item["worth"] else "**FREE**"
    e.description = f"{price}\nPlatform: {item['platform_label']}"
    if item["end"]:
        e.description += f"\nEnds <t:{int(item['end'].timestamp())}:R>"
    if item["image"]:
        e.set_image(url=item["image"])
    return e


class FreeGames(commands.Cog):
    freegames = app_commands.Group(name="freegames", description="Free game alerts", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.poller.start()

    async def cog_unload(self) -> None:
        self.poller.cancel()

    async def platforms(self, gid: int) -> list[str]:
        return await self.bot.db.get_json(gid, "freegames_platforms", DEFAULT_PLATFORMS)

    # ------------------------------------------------------------ commands
    @freegames.command(name="config", description="View or change free-game alerts (run with no options to view)")
    @app_commands.describe(channel="Where to post free games", role="Role to ping", clear_role="Stop pinging a role", enabled="Turn alerts on or off")
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        role: Optional[discord.Role] = None,
        clear_role: bool = False,
        enabled: Optional[bool] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                return await interaction.response.send_message(f"❌ I need **View Channel, Send Messages and Embed Links** in {channel.mention}.", ephemeral=True)
            await db.set(gid, "freegames_channel", channel.id)
        if role is not None:
            await db.set(gid, "freegames_role", role.id)
        if clear_role:
            await db.set(gid, "freegames_role", None)
        if enabled is not None:
            await db.set(gid, "freegames_enabled", enabled)
        ch = await db.get_int(gid, "freegames_channel")
        rl = await db.get_int(gid, "freegames_role")
        e = discord.Embed(title="🎁 Free game alerts", color=GREEN)
        e.add_field(name="Status", value="🟢 on" if ch and await db.get_bool(gid, "freegames_enabled", True) else "⚪ off")
        e.add_field(name="Channel", value=f"<#{ch}>" if ch else "not set")
        e.add_field(name="Ping", value=f"<@&{rl}>" if rl else "none")
        e.add_field(name="Platforms", value=", ".join(await self.platforms(gid)) or "none", inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @freegames.command(name="platform", description="Turn a platform's free games on or off")
    @app_commands.describe(platform="Which platform", enabled="Include it (true) or skip it (false)")
    @app_commands.choices(platform=[app_commands.Choice(name=p, value=p) for p in PLATFORMS])
    @staff_only()
    async def platform(self, interaction: discord.Interaction, platform: app_commands.Choice[str], enabled: bool):
        current = set(await self.platforms(interaction.guild_id))
        (current.add if enabled else current.discard)(platform.value)
        await self.bot.db.set_json(interaction.guild_id, "freegames_platforms", sorted(current))
        await interaction.response.send_message(f"✅ Now watching: {', '.join(sorted(current)) or 'nothing'}", ephemeral=True)

    @freegames.command(name="now", description="Show what's free to claim right now")
    async def now(self, interaction: discord.Interaction):
        await interaction.response.defer()
        results = await asyncio.gather(fetch_epic(self.bot.session), fetch_gamerpower(self.bot.session), return_exceptions=True)
        allowed = set(await self.platforms(interaction.guild_id))
        items = [i for res in results if not isinstance(res, Exception) for i in res if i["platform"] in allowed]
        if not items:
            return await interaction.followup.send("Nothing free right now (or the feeds are unreachable). Try again later.")
        await interaction.followup.send(embeds=[build_embed(i) for i in items[:10]])

    # ------------------------------------------------------------ polling
    @tasks.loop(minutes=15)
    async def poller(self):
        results = await asyncio.gather(fetch_epic(self.bot.session), fetch_gamerpower(self.bot.session), return_exceptions=True)
        for source, res in zip(("epic", "gamerpower"), results):
            if isinstance(res, Exception):
                log.warning("Free-game feed %s failed: %s", source, res)
                continue
            try:
                await self._process(source, res)
            except Exception:
                log.exception("Processing %s feed failed", source)

    @poller.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    async def _process(self, source: str, items: list[dict]):
        db = self.bot.db
        marker = await db.fetchone("SELECT 1 FROM seen_items WHERE source=? AND item_id='__init__'", (source,))
        seen = {r["item_id"] for r in await db.fetchall("SELECT item_id FROM seen_items WHERE source=?", (source,))}
        new = [i for i in items if i["id"] not in seen]
        for i in new:
            await db.execute("INSERT OR IGNORE INTO seen_items (source, item_id) VALUES (?,?)", (source, i["id"]))
        if marker is None:  # very first run: remember what's already free, announce nothing
            await db.execute("INSERT OR IGNORE INTO seen_items (source, item_id) VALUES (?, '__init__')", (source,))
            return
        for item in new:
            for guild in self.bot.guilds:
                await self._announce(guild, item)

    async def _announce(self, guild: discord.Guild, item: dict):
        db = self.bot.db
        channel_id = await db.get_int(guild.id, "freegames_channel")
        if not channel_id or not await db.get_bool(guild.id, "freegames_enabled", True):
            return
        if item["platform"] not in await self.platforms(guild.id):
            return
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            return
        role = await db.get_int(guild.id, "freegames_role")
        try:
            await channel.send(
                content=f"<@&{role}>" if role else None,
                embed=build_embed(item),
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        except discord.HTTPException:
            log.warning("Could not post free game in guild %s", guild.id)


async def setup(bot: commands.Bot):
    await bot.add_cog(FreeGames(bot))
