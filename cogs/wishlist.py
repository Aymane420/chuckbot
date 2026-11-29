"""Game wishlist + Steam sale alerts."""
from __future__ import annotations

import logging
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services import steam
from utils import BLURPLE, GREEN, Paginator, default_mode, notify_users, paginate_lines, staff_only, truncate

log = logging.getLogger(__name__)
MAX_PER_USER = 100


def price_text(p: Optional[dict]) -> str:
    if not p:
        return "no price (free or unavailable)"
    final = p.get("final_formatted") or f"{p.get('final', 0) / 100:.2f}"
    if p.get("discount_percent", 0) > 0:
        return f"~~{p.get('initial_formatted') or '?'}~~ **{final}** (-{p['discount_percent']}%)"
    return final


def is_hit(row, price: dict, default_min: int) -> bool:
    """Does this price satisfy the wishlist entry's alert rule?"""
    discount, final = price.get("discount_percent", 0), price.get("final", 0)
    rules = []
    if row["min_discount"] is not None:
        rules.append(discount > 0 and discount >= row["min_discount"])
    if row["max_price"] is not None:
        rules.append(final / 100 <= row["max_price"])
    if not rules:
        rules.append(discount > 0 and discount >= default_min)
    return any(rules)


class Wishlist(commands.Cog):
    wishlist = app_commands.Group(name="wishlist", description="Game wishlist and sale alerts", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.last_run: dict[int, float] = {}

    async def cog_load(self) -> None:
        self.poller.start()

    async def cog_unload(self) -> None:
        self.poller.cancel()

    async def region(self, gid: int) -> str:
        return await self.bot.db.get(gid, "wishlist_region", "us")

    # ------------------------------------------------------------ autocomplete
    async def _search_ac(self, interaction: discord.Interaction, current: str):
        if len(current) < 2:
            return []
        try:
            results = await steam.store_search(self.bot.session, current, await self.region(interaction.guild_id))
        except steam.SteamError:
            return []
        return [app_commands.Choice(name=truncate(r["name"], 100), value=str(r["id"])) for r in results[:25]]

    async def _mine_ac(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall(
            "SELECT appid, name FROM wishlists WHERE guild_id=? AND user_id=? AND name LIKE ? ORDER BY name LIMIT 25",
            (interaction.guild_id, interaction.user.id, f"%{current}%"),
        )
        return [app_commands.Choice(name=truncate(r["name"], 100), value=str(r["appid"])) for r in rows]

    # ------------------------------------------------------------ commands
    @wishlist.command(name="add", description="Add a Steam game to your wishlist")
    @app_commands.describe(
        game="Start typing a game name (or paste a Steam store link)",
        min_discount="Alert only when it's at least this % off (default: the server's setting)",
        max_price="Alert when the price drops to this amount or less (in the server's currency)",
    )
    async def add(
        self,
        interaction: discord.Interaction,
        game: str,
        min_discount: Optional[app_commands.Range[int, 1, 99]] = None,
        max_price: Optional[app_commands.Range[float, 0.01, 10000.0]] = None,
    ):
        await interaction.response.defer(ephemeral=True)
        db, gid, cc = self.bot.db, interaction.guild_id, await self.region(interaction.guild_id)
        count = (await db.fetchone("SELECT COUNT(*) c FROM wishlists WHERE guild_id=? AND user_id=?", (gid, interaction.user.id)))["c"]
        try:
            found = await steam.resolve_game(self.bot.session, game, cc)
            if not found:
                return await interaction.followup.send("❌ I couldn't find that game on Steam.")
            appid, name = found
            price = (await steam.app_prices(self.bot.session, [appid], cc)).get(appid)
        except steam.SteamError as e:
            return await interaction.followup.send(f"❌ {e}")
        existing = await db.fetchone("SELECT id FROM wishlists WHERE guild_id=? AND user_id=? AND appid=?", (gid, interaction.user.id, appid))
        if existing is None and count >= MAX_PER_USER:
            return await interaction.followup.send(f"❌ Your wishlist is full ({MAX_PER_USER} games).")
        # If it's already on sale right now, remember that price so you're not alerted about the sale you just saw.
        already = price["final"] if price and price.get("discount_percent", 0) > 0 else None
        await db.execute(
            "INSERT INTO wishlists (guild_id, user_id, appid, name, min_discount, max_price, last_alert_final) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(guild_id, user_id, appid) DO UPDATE SET min_discount=excluded.min_discount, max_price=excluded.max_price",
            (gid, interaction.user.id, appid, name, min_discount, max_price, already),
        )
        rule = []
        if min_discount:
            rule.append(f"≥ {min_discount}% off")
        if max_price:
            rule.append(f"price ≤ {max_price:g}")
        e = discord.Embed(
            title=f"{'Updated' if existing else 'Added'}: {name}",
            url=steam.store_url(appid),
            description=f"Right now: {price_text(price)}\nAlert rule: {' or '.join(rule) if rule else 'any sale (server default)'}",
            color=BLURPLE,
        )
        e.set_thumbnail(url=steam.header_image(appid))
        await interaction.followup.send(embed=e)

    @add.autocomplete("game")
    async def _add_ac(self, interaction: discord.Interaction, current: str):
        return await self._search_ac(interaction, current)

    @wishlist.command(name="remove", description="Remove a game from your wishlist")
    @app_commands.describe(game="Pick from your wishlist")
    async def remove(self, interaction: discord.Interaction, game: str):
        where = "appid=?" if game.isdigit() else "name LIKE ?"
        n = await self.bot.db.execute(
            f"DELETE FROM wishlists WHERE guild_id=? AND user_id=? AND {where}",
            (interaction.guild_id, interaction.user.id, int(game) if game.isdigit() else f"%{game}%"),
        )
        await interaction.response.send_message("✅ Removed." if n else "❌ That isn't on your wishlist.", ephemeral=True)

    @remove.autocomplete("game")
    async def _remove_ac(self, interaction: discord.Interaction, current: str):
        return await self._mine_ac(interaction, current)

    @wishlist.command(name="list", description="Show a wishlist with current prices")
    @app_commands.describe(user="Whose wishlist (default: yours)", on_sale_only="Only show games that are on sale right now")
    async def list_(self, interaction: discord.Interaction, user: Optional[discord.Member] = None, on_sale_only: bool = False):
        await interaction.response.defer(ephemeral=True)
        target = user or interaction.user
        gid = interaction.guild_id
        rows = await self.bot.db.fetchall("SELECT * FROM wishlists WHERE guild_id=? AND user_id=? ORDER BY name", (gid, target.id))
        if not rows:
            return await interaction.followup.send(f"{target.display_name} hasn't wishlisted anything yet.")
        try:
            prices = await steam.app_prices(self.bot.session, [r["appid"] for r in rows], await self.region(gid))
        except steam.SteamError as e:
            return await interaction.followup.send(f"❌ {e}")
        lines = []
        for r in rows:
            p = prices.get(r["appid"])
            sale = bool(p and p.get("discount_percent", 0) > 0)
            if on_sale_only and not sale:
                continue
            lines.append(f"{'🔥' if sale else '▫️'} [{r['name']}]({steam.store_url(r['appid'])}) — {price_text(p)}")
        pages = paginate_lines(f"🎮 {target.display_name}'s wishlist", lines, 10, BLURPLE, "Nothing on sale right now.")
        await Paginator.send(interaction, pages, ephemeral=True)

    @wishlist.command(name="config", description="View or change wishlist alert settings (run with no options to view)")
    @app_commands.describe(
        channel="Channel for sale alerts (users get pinged)",
        delivery="Where alerts go: the channel, DMs, or both",
        min_discount="Default minimum % off that counts as a sale",
        region="Store region / currency code, e.g. us, gb, eu, ma",
        interval="Minutes between price checks (30-1440)",
        enabled="Turn sale alerts on or off",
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
        min_discount: Optional[app_commands.Range[int, 1, 99]] = None,
        region: Optional[app_commands.Range[str, 2, 2]] = None,
        interval: Optional[app_commands.Range[int, 30, 1440]] = None,
        enabled: Optional[bool] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                return await interaction.response.send_message(f"❌ I need **View Channel, Send Messages and Embed Links** in {channel.mention}.", ephemeral=True)
            await db.set(gid, "wishlist_channel", channel.id)
        if delivery is not None:
            await db.set(gid, "wishlist_mode", delivery.value)
        for key, val in (
            ("wishlist_min_discount", min_discount),
            ("wishlist_region", region.lower() if region else None),
            ("wishlist_interval", interval),
            ("wishlist_enabled", enabled),
        ):
            if val is not None:
                await db.set(gid, key, val)
        mode, ch = await default_mode(db, gid, "wishlist")
        e = discord.Embed(title="🎮 Wishlist alert settings", color=BLURPLE)
        e.add_field(name="Status", value="🟢 on" if await db.get_bool(gid, "wishlist_enabled", True) else "⚪ off")
        e.add_field(name="Delivery", value=mode)
        e.add_field(name="Channel", value=f"<#{ch}>" if ch else "not set")
        e.add_field(name="Default minimum discount", value=f"{await db.get_int(gid, 'wishlist_min_discount', 1)}%")
        e.add_field(name="Region", value=(await self.region(gid)).upper())
        e.add_field(name="Check every", value=f"{await db.get_int(gid, 'wishlist_interval', 60)} min")
        await interaction.response.send_message(embed=e, ephemeral=True)

    # ------------------------------------------------------------ testing hook (used by /debug sale)
    async def simulate_sale(self, guild: discord.Guild, appid: int, discount: int, only_user: Optional[int] = None) -> Optional[dict]:
        """Send the real sale alert for a pretend discount. Returns a summary, or None if nobody wishlisted it."""
        db = self.bot.db
        rows = await db.fetchall("SELECT * FROM wishlists WHERE guild_id=? AND appid=?", (guild.id, appid))
        if not rows:
            return None
        try:
            real = (await steam.app_prices(self.bot.session, [appid], await self.region(guild.id))).get(appid)
        except steam.SteamError:
            real = None
        initial = (real or {}).get("initial") or (real or {}).get("final") or 2999
        final = round(initial * (100 - discount) / 100)
        currency = (real or {}).get("currency", "")
        fmt = lambda cents: f"{cents / 100:.2f} {currency}".strip()
        fake = {
            "discount_percent": discount,
            "initial": initial,
            "final": final,
            "initial_formatted": fmt(initial),
            "final_formatted": fmt(final),
        }
        default_min = await db.get_int(guild.id, "wishlist_min_discount", 1)
        matched = [r["user_id"] for r in rows if is_hit(r, fake, default_min)]
        recipients = [only_user] if only_user is not None else matched
        mode, channel_id = await default_mode(db, guild.id, "wishlist")
        e = discord.Embed(
            title=f"🧪 TEST: {rows[0]['name']} is on sale!",
            url=steam.store_url(appid),
            description=price_text(fake) + "\n*This is a simulated alert from /debug sale.*",
            color=GREEN,
        )
        e.set_image(url=steam.header_image(appid))
        await notify_users(self.bot, guild, channel_id=channel_id, mode=mode, user_ids=recipients, embed=e)
        return {"wishlisted": len(rows), "matched": len(matched), "sent": len(recipients), "mode": mode, "name": rows[0]["name"]}

    # ------------------------------------------------------------ polling
    @tasks.loop(minutes=5)
    async def poller(self):
        now = time.monotonic()
        for guild in self.bot.guilds:
            try:
                if not await self.bot.db.get_bool(guild.id, "wishlist_enabled", True):
                    continue
                interval = await self.bot.db.get_int(guild.id, "wishlist_interval", 60)
                last = self.last_run.get(guild.id)
                if last is not None and now - last < interval * 60:
                    continue
                self.last_run[guild.id] = now
                await self.check_guild(guild)
            except Exception:
                log.exception("Wishlist check failed for guild %s", guild.id)

    @poller.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    async def check_guild(self, guild: discord.Guild):
        db = self.bot.db
        rows = await db.fetchall("SELECT * FROM wishlists WHERE guild_id=?", (guild.id,))
        if not rows:
            return
        cc = await self.region(guild.id)
        default_min = await db.get_int(guild.id, "wishlist_min_discount", 1)
        prices = await steam.app_prices(self.bot.session, [r["appid"] for r in rows], cc)
        alerts: dict[int, dict] = {}
        for r in rows:
            p = prices.get(r["appid"])
            if not p:
                continue
            if is_hit(r, p, default_min):
                if r["last_alert_final"] != p["final"]:
                    entry = alerts.setdefault(r["appid"], {"name": r["name"], "price": p, "users": []})
                    entry["users"].append(r["user_id"])
                    await db.execute("UPDATE wishlists SET last_alert_final=? WHERE id=?", (p["final"], r["id"]))
            elif r["last_alert_final"] is not None:
                await db.execute("UPDATE wishlists SET last_alert_final=NULL WHERE id=?", (r["id"],))  # sale over; re-arm
        mode, channel_id = await default_mode(db, guild.id, "wishlist")
        for appid, a in alerts.items():
            e = discord.Embed(title=f"🔥 {a['name']} is on sale!", url=steam.store_url(appid), description=price_text(a["price"]), color=GREEN)
            e.set_image(url=steam.header_image(appid))
            await notify_users(self.bot, guild, channel_id=channel_id, mode=mode, user_ids=a["users"], embed=e)


async def setup(bot: commands.Bot):
    await bot.add_cog(Wishlist(bot))
