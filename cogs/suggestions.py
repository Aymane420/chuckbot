"""Suggestions: members submit, everyone votes with buttons, staff set a status."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import Paginator, is_staff, paginate_lines, staff_only, truncate

log = logging.getLogger(__name__)

STATUS = {
    "pending": ("⏳ Pending", 0xF1C40F),
    "accepted": ("✅ Accepted", 0x2ECC71),
    "rejected": ("❌ Rejected", 0xE74C3C),
    "implemented": ("🚀 Implemented", 0x3498DB),
}
STATUS_CHOICES = [app_commands.Choice(name=v[0], value=k) for k, v in STATUS.items()]


class VoteView(discord.ui.View):
    """Persistent vote buttons. One instance is registered at startup; edits send fresh ones with counts."""

    def __init__(self, cog: "Suggestions", ups: int = 0, downs: int = 0, disabled: bool = False):
        super().__init__(timeout=None)
        self.cog = cog
        self.up.label = f"👍 {ups}"
        self.down.label = f"👎 {downs}"
        self.up.disabled = self.down.disabled = disabled

    @discord.ui.button(label="👍 0", style=discord.ButtonStyle.secondary, custom_id="suggestion:up")
    async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_vote(interaction, 1)

    @discord.ui.button(label="👎 0", style=discord.ButtonStyle.secondary, custom_id="suggestion:down")
    async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_vote(interaction, -1)


class Suggestions(commands.Cog):
    suggestion = app_commands.Group(name="suggestion", description="Manage suggestions", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._last_submit: dict[tuple[int, int], float] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(VoteView(self))

    # ------------------------------------------------------------ helpers
    async def votes(self, suggestion_id: int) -> tuple[int, int]:
        row = await self.bot.db.fetchone(
            "SELECT COALESCE(SUM(vote=1),0) AS ups, COALESCE(SUM(vote=-1),0) AS downs FROM suggestion_votes WHERE suggestion_id=?",
            (suggestion_id,),
        )
        return row["ups"], row["downs"]

    def build_embed(self, row, ups: int, downs: int) -> discord.Embed:
        label, color = STATUS[row["status"]]
        embed = discord.Embed(title=f"Suggestion #{row['num']}", description=truncate(row["content"], 3800), color=color)
        if row["anonymous"]:
            embed.set_author(name="Anonymous")
        else:
            embed.set_author(name=row["user_name"], icon_url=row["avatar_url"] or None)
        embed.add_field(name="Status", value=label)
        embed.add_field(name="Votes", value=f"👍 {ups} • 👎 {downs}")
        if row["response"]:
            who = f" from {row['staff_name']}" if row["staff_name"] else ""
            embed.add_field(name=f"Response{who}", value=truncate(row["response"], 1000), inline=False)
        try:
            embed.timestamp = datetime.fromisoformat(row["created_at"]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pass
        return embed

    async def refresh_message(self, guild: discord.Guild, row) -> None:
        ch = guild.get_channel_or_thread(row["channel_id"]) if row["channel_id"] else None
        if ch is None or not row["message_id"]:
            return
        ups, downs = await self.votes(row["id"])
        lock = await self.bot.db.get_bool(guild.id, "suggestions_lock_votes", True)
        closed = lock and row["status"] != "pending"
        try:
            await ch.get_partial_message(row["message_id"]).edit(
                embed=self.build_embed(row, ups, downs), view=VoteView(self, ups, downs, disabled=closed)
            )
        except discord.HTTPException:
            log.warning("Could not edit suggestion message %s", row["message_id"])

    # ------------------------------------------------------------ voting
    async def handle_vote(self, interaction: discord.Interaction, vote: int):
        row = await self.bot.db.fetchone(
            "SELECT * FROM suggestions WHERE guild_id=? AND message_id=?", (interaction.guild_id, interaction.message.id)
        )
        if row is None:
            return await interaction.response.send_message("I can't find that suggestion anymore.", ephemeral=True)
        lock = await self.bot.db.get_bool(interaction.guild_id, "suggestions_lock_votes", True)
        if lock and row["status"] != "pending":
            return await interaction.response.send_message("Voting is closed on this one.", ephemeral=True)
        existing = await self.bot.db.fetchone(
            "SELECT vote FROM suggestion_votes WHERE suggestion_id=? AND user_id=?", (row["id"], interaction.user.id)
        )
        if existing and existing["vote"] == vote:  # clicking the same button again removes the vote
            await self.bot.db.execute("DELETE FROM suggestion_votes WHERE suggestion_id=? AND user_id=?", (row["id"], interaction.user.id))
        else:
            await self.bot.db.execute(
                "INSERT INTO suggestion_votes (suggestion_id, user_id, vote) VALUES (?,?,?) "
                "ON CONFLICT(suggestion_id, user_id) DO UPDATE SET vote=excluded.vote",
                (row["id"], interaction.user.id, vote),
            )
        ups, downs = await self.votes(row["id"])
        await interaction.response.edit_message(embed=self.build_embed(row, ups, downs), view=VoteView(self, ups, downs))

    # ------------------------------------------------------------ submitting
    @app_commands.command(name="suggest", description="Submit a suggestion for the server")
    @app_commands.describe(suggestion="What would you like to see?", anonymous="Hide your name on the post (staff can still see it in the database)")
    @app_commands.guild_only()
    async def suggest(self, interaction: discord.Interaction, suggestion: app_commands.Range[str, 5, 1500], anonymous: bool = False):
        db, gid = self.bot.db, interaction.guild_id
        channel_id = await db.get_int(gid, "suggestions_channel")
        channel = interaction.guild.get_channel_or_thread(channel_id) if channel_id else None
        if channel is None:
            return await interaction.response.send_message("Suggestions aren't set up yet. Ask staff to run `/suggestion config`.", ephemeral=True)
        cooldown = await db.get_int(gid, "suggestions_cooldown", 30)
        key = (gid, interaction.user.id)
        wait = self._last_submit.get(key, 0) + cooldown - time.monotonic()
        if wait > 0 and not await is_staff(interaction):
            return await interaction.response.send_message(f"⏳ Slow down, try again in {int(wait) + 1}s.", ephemeral=True)
        if anonymous and not await db.get_bool(gid, "suggestions_allow_anonymous", True):
            return await interaction.response.send_message("Anonymous suggestions are turned off here.", ephemeral=True)
        self._last_submit[key] = time.monotonic()

        num = await db.insert_numbered(
            "suggestions",
            gid,
            {
                "user_id": interaction.user.id,
                "user_name": interaction.user.display_name,
                "avatar_url": interaction.user.display_avatar.url,
                "content": suggestion,
                "anonymous": int(anonymous),
                "channel_id": channel.id,
            },
        )
        row = await db.fetchone("SELECT * FROM suggestions WHERE guild_id=? AND num=?", (gid, num))
        role_id = await db.get_int(gid, "suggestions_ping_role")
        try:
            msg = await channel.send(
                content=f"<@&{role_id}>" if role_id else None,
                embed=self.build_embed(row, 0, 0),
                view=VoteView(self),
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        except discord.HTTPException:
            await db.execute("DELETE FROM suggestions WHERE id=?", (row["id"],))
            return await interaction.response.send_message("❌ I couldn't post in the suggestions channel. Tell staff to check my permissions.", ephemeral=True)
        await db.execute("UPDATE suggestions SET message_id=? WHERE id=?", (msg.id, row["id"]))
        await interaction.response.send_message(f"✅ Suggestion **#{num}** posted in {channel.mention}!", ephemeral=True)

    # ------------------------------------------------------------ staff / browsing
    @suggestion.command(name="status", description="Set a suggestion's status and optionally leave a response")
    @app_commands.describe(number="Suggestion number", status="New status", response="Optional note shown on the suggestion")
    @app_commands.choices(status=STATUS_CHOICES)
    @staff_only()
    async def set_status(self, interaction: discord.Interaction, number: int, status: app_commands.Choice[str], response: Optional[str] = None):
        db, gid = self.bot.db, interaction.guild_id
        row = await db.fetchone("SELECT * FROM suggestions WHERE guild_id=? AND num=?", (gid, number))
        if row is None:
            return await interaction.response.send_message("❌ No suggestion with that number.", ephemeral=True)
        await db.execute(
            "UPDATE suggestions SET status=?, response=COALESCE(?, response), staff_name=? WHERE id=?",
            (status.value, truncate(response, 1000) if response else None, interaction.user.display_name, row["id"]),
        )
        row = await db.fetchone("SELECT * FROM suggestions WHERE id=?", (row["id"],))
        await self.refresh_message(interaction.guild, row)
        if await db.get_bool(gid, "suggestions_dm", True):
            member = interaction.guild.get_member(row["user_id"])
            if member is not None:
                try:
                    await member.send(
                        f"Your suggestion **#{row['num']}** in **{interaction.guild.name}** is now **{STATUS[row['status']][0]}**."
                        + (f"\n> {truncate(row['response'], 500)}" if row["response"] else "")
                    )
                except discord.HTTPException:
                    pass
        await interaction.response.send_message(f"✅ Suggestion #{number} → {status.name}.", ephemeral=True)

    @suggestion.command(name="view", description="Show one suggestion")
    async def view(self, interaction: discord.Interaction, number: int):
        row = await self.bot.db.fetchone("SELECT * FROM suggestions WHERE guild_id=? AND num=?", (interaction.guild_id, number))
        if row is None:
            return await interaction.response.send_message("❌ No suggestion with that number.", ephemeral=True)
        ups, downs = await self.votes(row["id"])
        await interaction.response.send_message(embed=self.build_embed(row, ups, downs), ephemeral=True)

    @suggestion.command(name="list", description="List suggestions, optionally by status")
    @app_commands.choices(status=STATUS_CHOICES)
    async def list_(self, interaction: discord.Interaction, status: Optional[app_commands.Choice[str]] = None):
        sql, params = "SELECT * FROM suggestions WHERE guild_id=?", [interaction.guild_id]
        if status:
            sql += " AND status=?"
            params.append(status.value)
        rows = await self.bot.db.fetchall(sql + " ORDER BY num DESC LIMIT 300", params)
        lines = []
        for r in rows:
            ups, downs = await self.votes(r["id"])
            who = "Anonymous" if r["anonymous"] else r["user_name"]
            lines.append(f"{STATUS[r['status']][0].split()[0]} `#{r['num']}` {truncate(r['content'], 90)} — *{who}* (👍{ups} 👎{downs})")
        await Paginator.send(interaction, paginate_lines("💡 Suggestions", lines, 8, discord.Color.gold(), "No suggestions yet."), ephemeral=True)

    @suggestion.command(name="delete", description="Delete a suggestion (staff, or the author while it's still pending)")
    async def delete(self, interaction: discord.Interaction, number: int):
        db, gid = self.bot.db, interaction.guild_id
        row = await db.fetchone("SELECT * FROM suggestions WHERE guild_id=? AND num=?", (gid, number))
        if row is None:
            return await interaction.response.send_message("❌ No suggestion with that number.", ephemeral=True)
        own_pending = row["user_id"] == interaction.user.id and row["status"] == "pending"
        if not own_pending and not await is_staff(interaction):
            return await interaction.response.send_message("⛔ Only staff, or the author while it's pending, can delete it.", ephemeral=True)
        ch = interaction.guild.get_channel_or_thread(row["channel_id"]) if row["channel_id"] else None
        if ch is not None and row["message_id"]:
            try:
                await ch.get_partial_message(row["message_id"]).delete()
            except discord.HTTPException:
                pass
        await db.execute("DELETE FROM suggestion_votes WHERE suggestion_id=?", (row["id"],))
        await db.execute("DELETE FROM suggestions WHERE id=?", (row["id"],))
        await interaction.response.send_message(f"🗑️ Deleted suggestion #{number}.", ephemeral=True)

    @suggestion.command(name="config", description="View or change suggestion settings (run with no options to view)")
    @app_commands.describe(
        channel="Where suggestions are posted",
        ping_role="Role to ping on every new suggestion",
        clear_ping="Stop pinging a role",
        allow_anonymous="Let members hide their name",
        dm_submitter="DM the author when staff change the status",
        lock_votes="Close voting once a suggestion is no longer pending",
        cooldown="Seconds between a member's suggestions (staff are exempt)",
    )
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        ping_role: Optional[discord.Role] = None,
        clear_ping: bool = False,
        allow_anonymous: Optional[bool] = None,
        dm_submitter: Optional[bool] = None,
        lock_votes: Optional[bool] = None,
        cooldown: Optional[app_commands.Range[int, 0, 3600]] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                return await interaction.response.send_message(f"❌ I need **View Channel, Send Messages and Embed Links** in {channel.mention}.", ephemeral=True)
            await db.set(gid, "suggestions_channel", channel.id)
        if ping_role is not None:
            await db.set(gid, "suggestions_ping_role", ping_role.id)
        if clear_ping:
            await db.set(gid, "suggestions_ping_role", None)
        for key, val in (
            ("suggestions_allow_anonymous", allow_anonymous),
            ("suggestions_dm", dm_submitter),
            ("suggestions_lock_votes", lock_votes),
            ("suggestions_cooldown", cooldown),
        ):
            if val is not None:
                await db.set(gid, key, val)
        ch = await db.get_int(gid, "suggestions_channel")
        role = await db.get_int(gid, "suggestions_ping_role")
        e = discord.Embed(title="💡 Suggestion settings", color=discord.Color.gold())
        e.add_field(name="Channel", value=f"<#{ch}>" if ch else "not set")
        e.add_field(name="Ping", value=f"<@&{role}>" if role else "none")
        e.add_field(name="Anonymous allowed", value="yes" if await db.get_bool(gid, "suggestions_allow_anonymous", True) else "no")
        e.add_field(name="DM author on status change", value="yes" if await db.get_bool(gid, "suggestions_dm", True) else "no")
        e.add_field(name="Lock votes when resolved", value="yes" if await db.get_bool(gid, "suggestions_lock_votes", True) else "no")
        e.add_field(name="Cooldown", value=f"{await db.get_int(gid, 'suggestions_cooldown', 30)}s")
        await interaction.response.send_message(embed=e, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Suggestions(bot))
