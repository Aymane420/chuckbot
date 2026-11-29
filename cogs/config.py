"""/config - overview of every feature, manager role, and per-feature reset."""
from __future__ import annotations

from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import BLURPLE, staff_only

FEATURE_PREFIXES = {
    "starboard": "starboard_",
    "song": "song_",
    "movie": "movie_",
    "suggestions": "suggestions_",
    "quotes": "quotes_",
    "wishlist": "wishlist_",
    "freegames": "freegames_",
    "follows": "follows_",
    "steam": "steam_",
    "triggers": "triggers_",
    "links": "links_",
    "aliases": "alias_",
}


def _ch(guild: discord.Guild, channel_id: Optional[int]) -> str:
    if not channel_id:
        return "not set"
    return f"<#{channel_id}>" if guild.get_channel_or_thread(channel_id) else "⚠️ missing channel"


class ConfigCog(commands.Cog):
    config = app_commands.Group(name="config", description="Bot-wide settings and overview", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @config.command(name="overview", description="Show which features are set up and where they post")
    @staff_only()
    async def overview(self, interaction: discord.Interaction):
        db, g = self.bot.db, interaction.guild
        gid = g.id
        lines: list[str] = []

        on = lambda v: "🟢" if v else "⚪"
        sb_ch = await db.get_int(gid, "starboard_channel")
        sb_on = await db.get_bool(gid, "starboard_enabled", True) and bool(sb_ch)
        sb_emoji = await db.get(gid, "starboard_emoji", "⭐")
        lines.append(f"{on(sb_on)} **Starboard** {sb_emoji} → {_ch(g, sb_ch)}")

        for kind, label in (("song", "Song"), ("movie", "Movie")):
            ch = await db.get_int(gid, f"{kind}_channel")
            enabled = await db.get_bool(gid, f"{kind}_enabled", False) and bool(ch)
            freq = await db.get(gid, f"{kind}_freq", "daily")
            at = await db.get(gid, f"{kind}_time", "12:00")
            tz = await db.get(gid, f"{kind}_tz", "UTC")
            total = (await db.fetchone("SELECT COUNT(*) c FROM pool_items WHERE guild_id=? AND kind=?", (gid, kind)))["c"]
            lines.append(f"{on(enabled)} **{label} of the {'Week' if freq == 'weekly' else 'Day'}** → {_ch(g, ch)} • {freq} {at} {tz} • {total} in pool")

        counts = {}
        for table in ("quotes", "suggestions", "triggers", "links", "aliases"):
            counts[table] = (await db.fetchone(f"SELECT COUNT(*) c FROM {table} WHERE guild_id=?", (gid,)))["c"]

        lines.append(f"🟢 **Quotes** • {counts['quotes']} saved")
        sg_ch = await db.get_int(gid, "suggestions_channel")
        lines.append(f"{on(bool(sg_ch))} **Suggestions** → {_ch(g, sg_ch)} • {counts['suggestions']} submitted")

        for key, label in (("wishlist", "Wishlist & sale alerts"), ("follows", "Release & update alerts")):
            ch = await db.get_int(gid, f"{key}_channel")
            mode = await db.get(gid, f"{key}_mode") or ("channel" if ch else "dm")
            enabled = await db.get_bool(gid, f"{key}_enabled", True)
            lines.append(f"{on(enabled)} **{label}** → {mode}" + (f" ({_ch(g, ch)})" if ch else ""))

        fg_ch = await db.get_int(gid, "freegames_channel")
        fg_on = await db.get_bool(gid, "freegames_enabled", True) and bool(fg_ch)
        lines.append(f"{on(fg_on)} **Free game alerts** → {_ch(g, fg_ch)}")

        steam_ok = "🟢" if self.bot.steam_key else "⚪ (no STEAM_API_KEY)"
        lines.append(f"{steam_ok} **Steam lookup**")

        trig_on = await db.get_bool(gid, "triggers_enabled", True)
        lines.append(f"{on(trig_on)} **Triggers** • {counts['triggers']} configured")
        lines.append(f"🟢 **Link archive** • {counts['links']} saved")
        prefix = await db.get(gid, "alias_prefix", "!")
        pre_on = await db.get_bool(gid, "alias_prefix_enabled", True)
        lines.append(f"🟢 **Aliases** • {counts['aliases']} • prefix {'`' + prefix + '`' if pre_on else 'off'}")

        role = await db.get_int(gid, "manager_role")
        lines.append(f"\n🔧 **Manager role:** {f'<@&{role}>' if role else 'none (Manage Server only)'}")

        embed = discord.Embed(title=f"⚙️ {g.name} — bot setup", description="\n".join(lines), color=BLURPLE)
        embed.set_footer(text="Each feature has its own /<feature> config command.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @config.command(name="manager-role", description="Let a role change bot settings (besides Manage Server)")
    @app_commands.describe(role="Role allowed to configure the bot. Leave empty to clear it.")
    @staff_only()
    async def manager_role(self, interaction: discord.Interaction, role: Optional[discord.Role] = None):
        await self.bot.db.set(interaction.guild_id, "manager_role", role.id if role else None)
        msg = f"✅ {role.mention} can now configure the bot." if role else "✅ Manager role cleared."
        await interaction.response.send_message(msg, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @config.command(name="reset", description="Reset ONE feature's settings to defaults (saved data is kept)")
    @app_commands.describe(feature="Which feature's settings to reset")
    @app_commands.choices(feature=[app_commands.Choice(name=n, value=n) for n in FEATURE_PREFIXES])
    @staff_only()
    async def reset(self, interaction: discord.Interaction, feature: app_commands.Choice[str]):
        removed = await self.bot.db.reset_prefix(interaction.guild_id, FEATURE_PREFIXES[feature.value])
        await interaction.response.send_message(
            f"✅ Reset **{feature.value}** settings ({removed} values cleared). Saved quotes, items, etc. are untouched.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ConfigCog(bot))
