"""Testing tools, so you don't have to wait a real day to see something happen. Staff only."""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

from cogs.rotation import due_period, next_run
from utils import BLURPLE, staff_only, truncate

log = logging.getLogger(__name__)
KIND_CHOICES = [
    app_commands.Choice(name="Song of the Day/Week", value="song"),
    app_commands.Choice(name="Movie of the Day/Week", value="movie"),
]


class Debug(commands.Cog):
    debug = app_commands.Group(name="debug", description="Testing tools (staff only)", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @debug.command(name="new-day", description="Fire the Song/Movie post right now, exactly as if the schedule just hit")
    @app_commands.describe(feature="Which one to fire", reset_cycle="Mark everything unplayed first (start a fresh cycle)")
    @app_commands.choices(feature=KIND_CHOICES)
    @staff_only()
    async def new_day(self, interaction: discord.Interaction, feature: app_commands.Choice[str], reset_cycle: bool = False):
        await interaction.response.defer(ephemeral=True)
        if reset_cycle:
            await self.bot.db.execute("UPDATE pool_items SET used=0 WHERE guild_id=? AND kind=?", (interaction.guild_id, feature.value))
        try:
            result = await self.bot.get_cog("Rotation").run_scheduled(interaction.guild, feature.value, force=True)
        except discord.Forbidden:
            result = "I'm not allowed to post (or react) in that channel. Check my permissions."
        except Exception as e:  # noqa: BLE001 - report anything to the tester
            log.exception("debug new-day failed")
            result = f"failed: {e}"
        await interaction.followup.send(f"🧪 **{feature.name}**: {result}\n*(The real schedule is untouched.)*")

    @debug.command(name="sale", description="Pretend a wishlisted game just went on sale and send the real alert")
    @app_commands.describe(
        game="Pick a game someone has wishlisted",
        discount="Fake discount % to simulate (default 50)",
        only_me="Send the alert only to you, not to everyone it would normally reach",
    )
    @staff_only()
    async def sale(self, interaction: discord.Interaction, game: str, discount: app_commands.Range[int, 1, 99] = 50, only_me: bool = False):
        await interaction.response.defer(ephemeral=True)
        if not game.isdigit():
            return await interaction.followup.send("❌ Pick a game from the list that appears as you type.")
        result = await self.bot.get_cog("Wishlist").simulate_sale(
            interaction.guild, int(game), discount, interaction.user.id if only_me else None
        )
        if result is None:
            return await interaction.followup.send("❌ Nobody in this server has that game wishlisted. Add it with `/wishlist add` first.")
        await interaction.followup.send(
            f"🧪 Simulated **{discount}% off {result['name']}** → {result['sent']} alert(s) sent via **{result['mode']}**.\n"
            f"{result['matched']} of {result['wishlisted']} wishlist rule(s) would have triggered at this discount."
        )

    @sale.autocomplete("game")
    async def _sale_ac(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall(
            "SELECT appid, name, COUNT(*) AS c FROM wishlists WHERE guild_id=? AND name LIKE ? GROUP BY appid ORDER BY name LIMIT 25",
            (interaction.guild_id, f"%{current}%"),
        )
        return [app_commands.Choice(name=truncate(f"{r['name']} ({r['c']} wishlisted)", 100), value=str(r["appid"])) for r in rows]

    @debug.command(name="status", description="Show what the Song/Movie schedulers think right now")
    @staff_only()
    async def status(self, interaction: discord.Interaction):
        rotation = self.bot.get_cog("Rotation")
        lines = []
        for kind in ("song", "movie"):
            cfg = await rotation.get_cfg(interaction.guild_id, kind)
            now = datetime.now(ZoneInfo(cfg["tz"]))
            due = due_period(cfg, now)
            nxt = next_run(cfg)
            channel = "<#%d>" % cfg["channel"] if cfg["channel"] else "not set"
            lines.append(
                f"**{kind}** — {'🟢 on' if cfg['enabled'] else '⚪ off'} • channel {channel}\n"
                f"   clock: {now:%a %H:%M} ({cfg['tz']}) • due right now: {due or 'no'} • last posted for: {cfg['last_period'] or 'never'}\n"
                f"   next scheduled: <t:{int(nxt.timestamp())}:F> (<t:{int(nxt.timestamp())}:R>)"
            )
        await interaction.response.send_message(embed=discord.Embed(title="🧪 Scheduler status", description="\n\n".join(lines), color=BLURPLE), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Debug(bot))
