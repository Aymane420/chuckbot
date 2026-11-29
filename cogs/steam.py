"""Steam profile lookup: profile, currently playing, recently played, public library."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from services import steam
from utils import BLURPLE, Paginator, paginate_lines, staff_only

log = logging.getLogger(__name__)
PERSONA = {0: "⚫ Offline", 1: "🟢 Online", 2: "🔴 Busy", 3: "🟡 Away", 4: "💤 Snooze", 5: "🔄 Looking to trade", 6: "🎮 Looking to play"}
STEAM_BLUE = discord.Color.from_str("#1b2838")


def hours(minutes: int) -> str:
    return f"{minutes / 60:,.1f} h"


class SteamLookup(commands.Cog):
    steam_group = app_commands.Group(name="steam", description="Steam profile lookup", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ------------------------------------------------------------ resolving who to look up
    async def _target(self, interaction: discord.Interaction, who: Optional[str], member: Optional[discord.Member]) -> Optional[tuple[str, dict]]:
        """Return (steamid, player_summary), or send an error and return None."""
        key = self.bot.steam_key
        if not key:
            await interaction.followup.send("❌ Steam lookup isn't set up (the bot owner needs to add `STEAM_API_KEY`).")
            return None
        try:
            if who:
                steamid = await steam.resolve_steamid(self.bot.session, key, who)
                if not steamid:
                    await interaction.followup.send("❌ I couldn't find that Steam profile. Try a profile link, a vanity name, or a 17-digit Steam ID.")
                    return None
            else:
                user = member or interaction.user
                row = await self.bot.db.fetchone("SELECT steamid FROM steam_links WHERE user_id=?", (user.id,))
                if row is None:
                    who_txt = "You haven't" if user.id == interaction.user.id else f"{user.display_name} hasn't"
                    await interaction.followup.send(f"❌ {who_txt} linked a Steam account. Use `/steam link`, or pass a profile in the `profile` option.")
                    return None
                steamid = row["steamid"]
            player = await steam.player_summary(self.bot.session, key, steamid)
        except steam.SteamError as e:
            await interaction.followup.send(f"❌ {e}")
            return None
        if player is None:
            await interaction.followup.send("❌ Steam doesn't know that account.")
            return None
        return steamid, player

    async def _ephemeral(self, interaction: discord.Interaction) -> bool:
        return await self.bot.db.get_bool(interaction.guild_id, "steam_ephemeral", False)

    # ------------------------------------------------------------ commands
    @steam_group.command(name="link", description="Link your Steam account so others can look you up with /steam profile @you")
    @app_commands.describe(profile="Your profile link, vanity name or 17-digit Steam ID")
    async def link(self, interaction: discord.Interaction, profile: str):
        await interaction.response.defer(ephemeral=True)
        if not self.bot.steam_key:
            return await interaction.followup.send("❌ Steam lookup isn't set up (missing `STEAM_API_KEY`).")
        try:
            steamid = await steam.resolve_steamid(self.bot.session, self.bot.steam_key, profile)
            player = await steam.player_summary(self.bot.session, self.bot.steam_key, steamid) if steamid else None
        except steam.SteamError as e:
            return await interaction.followup.send(f"❌ {e}")
        if not player:
            return await interaction.followup.send("❌ I couldn't find that Steam profile.")
        await self.bot.db.execute(
            "INSERT INTO steam_links (user_id, steamid) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET steamid=excluded.steamid",
            (interaction.user.id, steamid),
        )
        await interaction.followup.send(f"✅ Linked to **{player.get('personaname')}**.")

    @steam_group.command(name="unlink", description="Remove your linked Steam account")
    async def unlink(self, interaction: discord.Interaction):
        n = await self.bot.db.execute("DELETE FROM steam_links WHERE user_id=?", (interaction.user.id,))
        await interaction.response.send_message("✅ Unlinked." if n else "You didn't have one linked.", ephemeral=True)

    @steam_group.command(name="profile", description="Show a Steam profile")
    @app_commands.describe(profile="Profile link / vanity / Steam ID (skip to use a linked account)", member="A server member who linked their account")
    async def profile(self, interaction: discord.Interaction, profile: Optional[str] = None, member: Optional[discord.Member] = None):
        await interaction.response.defer(ephemeral=await self._ephemeral(interaction))
        target = await self._target(interaction, profile, member)
        if target is None:
            return
        steamid, p = target
        e = discord.Embed(title=p.get("personaname", "Unknown"), url=p.get("profileurl"), color=STEAM_BLUE)
        e.set_thumbnail(url=p.get("avatarfull"))
        e.add_field(name="Status", value=PERSONA.get(p.get("personastate", 0), "Unknown"))
        if p.get("gameextrainfo"):
            e.add_field(name="Playing", value=f"🎮 {p['gameextrainfo']}")
        if p.get("timecreated"):
            e.add_field(name="Member since", value=f"<t:{p['timecreated']}:D>")
        if p.get("loccountrycode"):
            e.add_field(name="Country", value=p["loccountrycode"])
        public = p.get("communityvisibilitystate") == 3
        if public:
            try:
                owned = await steam.owned_games(self.bot.session, self.bot.steam_key, steamid)
                if owned.get("games") is not None:
                    total = sum(g.get("playtime_forever", 0) for g in owned["games"])
                    e.add_field(name="Library", value=f"{owned.get('game_count', len(owned['games'])):,} games • {hours(total)} played")
                else:
                    e.add_field(name="Library", value="🔒 game details are private")
            except steam.SteamError:
                pass
        else:
            e.set_footer(text="🔒 This profile is private, so game info isn't available.")
        e.add_field(name="Steam ID", value=f"`{steamid}`", inline=False)
        await interaction.followup.send(embed=e)

    @steam_group.command(name="playing", description="What is someone playing right now?")
    @app_commands.describe(profile="Profile link / vanity / Steam ID (skip to use a linked account)", member="A server member who linked their account")
    async def playing(self, interaction: discord.Interaction, profile: Optional[str] = None, member: Optional[discord.Member] = None):
        await interaction.response.defer(ephemeral=await self._ephemeral(interaction))
        target = await self._target(interaction, profile, member)
        if target is None:
            return
        _, p = target
        name = p.get("personaname", "They")
        if p.get("gameextrainfo"):
            e = discord.Embed(title=f"🎮 {name} is playing {p['gameextrainfo']}", color=STEAM_BLUE)
            if p.get("gameid", "").isdigit():
                e.url = steam.store_url(int(p["gameid"]))
                e.set_image(url=steam.header_image(int(p["gameid"])))
            e.set_author(name=name, icon_url=p.get("avatar"))
            return await interaction.followup.send(embed=e)
        if p.get("communityvisibilitystate") != 3:
            return await interaction.followup.send(f"🔒 **{name}**'s profile is private, so I can't see what they're playing.")
        status = PERSONA.get(p.get("personastate", 0), "").split(" ", 1)[-1].lower()
        last = f" Last seen <t:{p['lastlogoff']}:R>." if p.get("lastlogoff") and p.get("personastate", 0) == 0 else ""
        await interaction.followup.send(f"💤 **{name}** isn't in a game right now (they're {status}).{last}")

    @steam_group.command(name="recent", description="Games someone played in the last two weeks")
    @app_commands.describe(profile="Profile link / vanity / Steam ID (skip to use a linked account)", member="A server member who linked their account")
    async def recent(self, interaction: discord.Interaction, profile: Optional[str] = None, member: Optional[discord.Member] = None):
        await interaction.response.defer(ephemeral=await self._ephemeral(interaction))
        target = await self._target(interaction, profile, member)
        if target is None:
            return
        steamid, p = target
        try:
            games = await steam.recent_games(self.bot.session, self.bot.steam_key, steamid, 10)
        except steam.SteamError as e:
            return await interaction.followup.send(f"❌ {e}")
        name = p.get("personaname", "They")
        if not games:
            why = "their game details are private" if p.get("communityvisibilitystate") != 3 else "nothing played in the last two weeks"
            return await interaction.followup.send(f"**{name}**: no recent games ({why}).")
        lines = [f"[{g['name']}]({steam.store_url(g['appid'])}) — **{hours(g.get('playtime_2weeks', 0))}** (2 weeks) • {hours(g.get('playtime_forever', 0))} total" for g in games]
        e = discord.Embed(title=f"🕹️ {name}: recently played", description="\n".join(lines), color=STEAM_BLUE)
        e.set_thumbnail(url=p.get("avatarfull"))
        await interaction.followup.send(embed=e)

    @steam_group.command(name="library", description="Someone's public game library, most played first")
    @app_commands.describe(profile="Profile link / vanity / Steam ID (skip to use a linked account)", member="A server member who linked their account")
    async def library(self, interaction: discord.Interaction, profile: Optional[str] = None, member: Optional[discord.Member] = None):
        await interaction.response.defer(ephemeral=await self._ephemeral(interaction))
        target = await self._target(interaction, profile, member)
        if target is None:
            return
        steamid, p = target
        try:
            owned = await steam.owned_games(self.bot.session, self.bot.steam_key, steamid)
        except steam.SteamError as e:
            return await interaction.followup.send(f"❌ {e}")
        name = p.get("personaname", "They")
        games = owned.get("games")
        if not games:
            return await interaction.followup.send(f"🔒 **{name}**'s game library is private (or empty). They can change this in Steam → Privacy Settings → Game details.")
        games.sort(key=lambda g: g.get("playtime_forever", 0), reverse=True)
        total = sum(g.get("playtime_forever", 0) for g in games)
        unplayed = sum(1 for g in games if not g.get("playtime_forever"))
        lines = [f"`{i}.` [{g.get('name', g['appid'])}]({steam.store_url(g['appid'])}) — {hours(g.get('playtime_forever', 0))}" for i, g in enumerate(games, 1)]
        pages = paginate_lines(f"📚 {name}'s library", lines, 15, STEAM_BLUE)
        pages[0].description = f"**{len(games):,}** games • **{hours(total)}** played • **{unplayed:,}** never launched\n\n" + (pages[0].description or "")
        await Paginator.send(interaction, pages)

    @steam_group.command(name="config", description="View or change Steam lookup settings")
    @app_commands.describe(private_replies="Show lookup results only to the person who ran the command")
    @staff_only()
    async def config(self, interaction: discord.Interaction, private_replies: Optional[bool] = None):
        if private_replies is not None:
            await self.bot.db.set(interaction.guild_id, "steam_ephemeral", private_replies)
        on = await self.bot.db.get_bool(interaction.guild_id, "steam_ephemeral", False)
        key = "✅ configured" if self.bot.steam_key else "❌ missing STEAM_API_KEY"
        await interaction.response.send_message(f"**Steam lookup**\nAPI key: {key}\nReplies: {'private (only the caller sees them)' if on else 'public'}", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(SteamLookup(bot))
