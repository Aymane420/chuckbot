"""Quote archive: save memorable messages, then search, browse or pull a random one."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from utils import GOLD, Paginator, add_reactions, get_reactions, is_staff, paginate_lines, parse_emojis, staff_only, truncate

log = logging.getLogger(__name__)
LINK_RE = re.compile(r"discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)")


def quote_embed(row) -> discord.Embed:
    embed = discord.Embed(description=f"“{truncate(row['content'], 3800)}”" if row["content"] else None, color=GOLD)
    embed.set_author(name=f"— {row['author_name']}")
    if row["image_url"]:
        embed.set_image(url=row["image_url"])
    if row["jump_url"]:
        embed.add_field(name="Source", value=f"[Jump to message]({row['jump_url']})", inline=False)
    saved_by = f" • saved by {row['saved_by_name']}" if row["saved_by_name"] else ""
    embed.set_footer(text=f"Quote #{row['num']}{saved_by}")
    try:
        embed.timestamp = datetime.fromisoformat(row["saved_at"]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    return embed


class Quotes(commands.Cog):
    quote = app_commands.Group(name="quote", description="Quote archive", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.ctx_menu = app_commands.ContextMenu(name="Save as quote", callback=self.save_from_menu)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    # ------------------------------------------------------------ helpers
    async def _can_save(self, interaction: discord.Interaction) -> bool:
        role_id = await self.bot.db.get_int(interaction.guild_id, "quotes_save_role")
        if not role_id:
            return True
        if any(r.id == role_id for r in interaction.user.roles):
            return True
        return await is_staff(interaction)

    async def _save_message(self, interaction: discord.Interaction, message: discord.Message) -> None:
        gid = interaction.guild_id
        text = message.clean_content.strip()
        image = next((a.url for a in message.attachments if (a.content_type or "").startswith("image/")), None)
        if not text and not image:
            return await interaction.response.send_message("❌ That message has no text or image to quote.", ephemeral=True)
        try:
            num = await self.bot.db.insert_numbered(
                "quotes",
                gid,
                {
                    "content": text or None,
                    "author_id": message.author.id,
                    "author_name": message.author.display_name,
                    "channel_id": message.channel.id,
                    "message_id": message.id,
                    "jump_url": message.jump_url,
                    "image_url": image,
                    "saved_by": interaction.user.id,
                    "saved_by_name": interaction.user.display_name,
                },
            )
        except aiosqlite.IntegrityError:
            row = await self.bot.db.fetchone("SELECT num FROM quotes WHERE guild_id=? AND message_id=?", (gid, message.id))
            return await interaction.response.send_message(
                f"ℹ️ That message is already saved as **#{row['num'] if row else '?'}**.", ephemeral=True
            )
        row = await self.bot.db.fetchone("SELECT * FROM quotes WHERE guild_id=? AND num=?", (gid, num))
        await self._publish(interaction, row)

    async def _publish(self, interaction: discord.Interaction, row) -> None:
        """Post a freshly saved quote to the quotes channel and react to it.

        With no quotes channel set, the quote is shown in the channel where it was saved instead.
        """
        db, gid = self.bot.db, interaction.guild_id
        embed = quote_embed(row)
        reactions = await get_reactions(db, gid, "quotes")
        no_pings = discord.AllowedMentions.none()
        channel_id = await db.get_int(gid, "quotes_log_channel")
        channel = interaction.guild.get_channel_or_thread(channel_id) if channel_id else None
        if channel is not None:
            try:
                posted = await channel.send(embed=embed, allowed_mentions=no_pings)
            except discord.HTTPException:
                posted = None
            if posted is not None:
                await interaction.response.send_message(
                    f"💬 Quote **#{row['num']}** saved → {posted.jump_url}", ephemeral=True
                )
                problem = await add_reactions(posted, reactions)
                if problem:
                    await interaction.followup.send(f"⚠️ Quote saved, but no reactions: {problem}", ephemeral=True)
                return
        public = await db.get_bool(gid, "quotes_public", True)
        await interaction.response.send_message(
            content="💬 Quote saved!", embed=embed, ephemeral=not public, allowed_mentions=no_pings
        )
        if public and reactions:
            try:
                problem = await add_reactions(await interaction.original_response(), reactions)
            except discord.HTTPException:
                problem = None
            if problem:
                await interaction.followup.send(f"⚠️ Quote saved, but no reactions: {problem}", ephemeral=True)

    # ------------------------------------------------------------ context menu
    async def save_from_menu(self, interaction: discord.Interaction, message: discord.Message):
        if interaction.guild is None:
            return await interaction.response.send_message("Server only.", ephemeral=True)
        if not await self._can_save(interaction):
            return await interaction.response.send_message("⛔ You're not allowed to save quotes here.", ephemeral=True)
        await self._save_message(interaction, message)

    # ------------------------------------------------------------ commands
    @quote.command(name="add", description="Save a quote from a message link, or type one in")
    @app_commands.describe(
        message_link="Link to the message (right-click → Copy Message Link)",
        text="Quote text (if not using a link)",
        author="Who said it (if not using a link)",
        author_name="Who said it, for people not in this server",
    )
    async def add(
        self,
        interaction: discord.Interaction,
        message_link: Optional[str] = None,
        text: Optional[str] = None,
        author: Optional[discord.Member] = None,
        author_name: Optional[str] = None,
    ):
        if not await self._can_save(interaction):
            return await interaction.response.send_message("⛔ You're not allowed to save quotes here.", ephemeral=True)
        gid = interaction.guild_id
        if message_link:
            m = LINK_RE.search(message_link)
            if not m or int(m.group(1)) != gid:
                return await interaction.response.send_message("❌ Paste a message link from **this** server.", ephemeral=True)
            channel = interaction.guild.get_channel_or_thread(int(m.group(2)))
            if channel is None:
                return await interaction.response.send_message("❌ I can't see that channel.", ephemeral=True)
            try:
                message = await channel.fetch_message(int(m.group(3)))
            except discord.HTTPException:
                return await interaction.response.send_message("❌ I couldn't fetch that message.", ephemeral=True)
            return await self._save_message(interaction, message)

        if not text or not (author or author_name):
            return await interaction.response.send_message(
                "❌ Either give a **message_link**, or both **text** and **author**/**author_name**.", ephemeral=True
            )
        num = await self.bot.db.insert_numbered(
            "quotes",
            gid,
            {
                "content": truncate(text, 3800),
                "author_id": author.id if author else None,
                "author_name": author.display_name if author else truncate(author_name, 80),
                "saved_by": interaction.user.id,
                "saved_by_name": interaction.user.display_name,
            },
        )
        row = await self.bot.db.fetchone("SELECT * FROM quotes WHERE guild_id=? AND num=?", (gid, num))
        await self._publish(interaction, row)

    @quote.command(name="random", description="Show a random quote")
    @app_commands.describe(user="Only quotes from this person")
    async def random(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        sql, params = "SELECT * FROM quotes WHERE guild_id=?", [interaction.guild_id]
        if user:
            sql += " AND author_id=?"
            params.append(user.id)
        row = await self.bot.db.fetchone(sql + " ORDER BY RANDOM() LIMIT 1", params)
        if row is None:
            return await interaction.response.send_message("No quotes yet. Right-click a message → Apps → **Save as quote**.", ephemeral=True)
        await interaction.response.send_message(embed=quote_embed(row), allowed_mentions=discord.AllowedMentions.none())

    @quote.command(name="get", description="Show a quote by its number")
    async def get(self, interaction: discord.Interaction, number: int):
        row = await self.bot.db.fetchone("SELECT * FROM quotes WHERE guild_id=? AND num=?", (interaction.guild_id, number))
        if row is None:
            return await interaction.response.send_message("❌ No quote with that number.", ephemeral=True)
        await interaction.response.send_message(embed=quote_embed(row), allowed_mentions=discord.AllowedMentions.none())

    @quote.command(name="search", description="Search quotes by text or author")
    @app_commands.describe(query="Words to look for", user="Only quotes from this person")
    async def search(self, interaction: discord.Interaction, query: str, user: Optional[discord.Member] = None):
        sql = "SELECT * FROM quotes WHERE guild_id=? AND (content LIKE ? OR author_name LIKE ?)"
        params: list = [interaction.guild_id, f"%{query}%", f"%{query}%"]
        if user:
            sql += " AND author_id=?"
            params.append(user.id)
        rows = await self.bot.db.fetchall(sql + " ORDER BY num DESC LIMIT 200", params)
        lines = [f"`#{r['num']}` “{truncate(r['content'] or '[image]', 120)}” — **{r['author_name']}**" for r in rows]
        await Paginator.send(interaction, paginate_lines(f"🔎 Quotes matching “{truncate(query, 40)}”", lines, 8, GOLD, "No matches."))

    @quote.command(name="browse", description="Page through all saved quotes")
    @app_commands.describe(user="Only quotes from this person")
    async def browse(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        sql, params = "SELECT * FROM quotes WHERE guild_id=?", [interaction.guild_id]
        if user:
            sql += " AND author_id=?"
            params.append(user.id)
        rows = await self.bot.db.fetchall(sql + " ORDER BY num DESC", params)
        lines = [f"`#{r['num']}` “{truncate(r['content'] or '[image]', 120)}” — **{r['author_name']}**" for r in rows]
        await Paginator.send(interaction, paginate_lines("💬 Quote archive", lines, 8, GOLD, "No quotes saved yet."))

    @quote.command(name="delete", description="Delete a quote (the person who saved it, or staff)")
    async def delete(self, interaction: discord.Interaction, number: int):
        row = await self.bot.db.fetchone("SELECT saved_by FROM quotes WHERE guild_id=? AND num=?", (interaction.guild_id, number))
        if row is None:
            return await interaction.response.send_message("❌ No quote with that number.", ephemeral=True)
        if row["saved_by"] != interaction.user.id and not await is_staff(interaction):
            return await interaction.response.send_message("⛔ Only the person who saved it, or staff, can delete it.", ephemeral=True)
        await self.bot.db.execute("DELETE FROM quotes WHERE guild_id=? AND num=?", (interaction.guild_id, number))
        await interaction.response.send_message(f"🗑️ Deleted quote #{number}.", ephemeral=True)

    @quote.command(name="config", description="View or change quote settings (run with no options to view)")
    @app_commands.describe(
        save_role="Only this role (and staff) can save quotes",
        clear_save_role="Let everyone save quotes again",
        channel="Channel where every new quote is posted (the bot reacts to it)",
        clear_channel="Stop posting quotes to a channel (they show where they were saved)",
        reactions="Emoji the bot adds to each new quote, e.g. <:bluebruh:123> <:omgblue:456>",
        clear_reactions="Stop adding reactions to quotes",
        public_replies="Show 'quote saved' confirmations to everyone (default) or only to the saver",
    )
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        save_role: Optional[discord.Role] = None,
        clear_save_role: bool = False,
        channel: Optional[discord.TextChannel] = None,
        clear_channel: bool = False,
        reactions: Optional[str] = None,
        clear_reactions: bool = False,
        public_replies: Optional[bool] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        if save_role is not None:
            await db.set(gid, "quotes_save_role", save_role.id)
        if clear_save_role:
            await db.set(gid, "quotes_save_role", None)
        notes: list[str] = []
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.add_reactions):
                return await interaction.response.send_message(
                    f"❌ I need **View Channel, Send Messages, Embed Links and Add Reactions** in {channel.mention}.", ephemeral=True
                )
            await db.set(gid, "quotes_log_channel", channel.id)
        if clear_channel:
            await db.set(gid, "quotes_log_channel", None)
        if reactions is not None:
            emojis, problems = parse_emojis(self.bot, reactions)
            if not emojis:
                return await interaction.response.send_message(
                    "❌ I couldn't use any of those emoji. " + "; ".join(problems), ephemeral=True
                )
            await db.set_json(gid, "quotes_reactions", emojis)
            notes.append("reactions → " + " ".join(emojis))
            if problems:
                notes.append("skipped: " + "; ".join(problems))
        if clear_reactions:
            await db.set_json(gid, "quotes_reactions", [])
            notes.append("reactions turned off")
        if public_replies is not None:
            await db.set(gid, "quotes_public", public_replies)
        role = await db.get_int(gid, "quotes_save_role")
        log_ch = await db.get_int(gid, "quotes_log_channel")
        public = await db.get_bool(gid, "quotes_public", True)
        e = discord.Embed(title="💬 Quote settings", color=GOLD)
        e.add_field(name="Who can save", value=f"<@&{role}> + staff" if role else "everyone")
        e.add_field(name="Quotes channel", value=f"<#{log_ch}>" if log_ch else "none (shown where saved)")
        e.add_field(name="Reactions", value=" ".join(await get_reactions(db, gid, "quotes")) or "none")
        e.add_field(name="Confirmations", value="public" if public else "only to the saver")
        await interaction.response.send_message(
            content=("✅ " + "; ".join(notes)) if notes else None, embed=e, ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Quotes(bot))
