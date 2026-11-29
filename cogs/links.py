"""Shared link archive: save links/videos/posts, organise by category, search later."""
from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urlparse

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from services.web import fetch_title
from utils import BLURPLE, URL_RE, Paginator, is_staff, paginate_lines, staff_only, truncate

log = logging.getLogger(__name__)


def clean_url(url: str) -> str:
    return url.strip().rstrip(".,;:!?)\"'")


def link_embed(row) -> discord.Embed:
    e = discord.Embed(title=truncate(row["title"] or row["url"], 250), url=row["url"], color=BLURPLE)
    if row["note"]:
        e.description = truncate(row["note"], 1000)
    if row["category"]:
        e.add_field(name="Category", value=row["category"])
    e.set_footer(text=f"Link #{row['num']} • {urlparse(row['url']).netloc} • saved by {row['added_name'] or 'someone'}")
    return e


class Links(commands.Cog):
    link = app_commands.Group(name="link", description="Shared link archive", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.ctx_menu = app_commands.ContextMenu(name="Archive link(s)", callback=self.archive_from_menu)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    # ------------------------------------------------------------ saving
    async def save(self, gid: int, url: str, user: discord.abc.User, *, title=None, category=None, note=None) -> tuple[bool, int, bool]:
        """Returns (created, number, fetched_title)."""
        url = clean_url(url)
        existing = await self.bot.db.fetchone("SELECT num FROM links WHERE guild_id=? AND url=?", (gid, url))
        if existing:
            return False, existing["num"], False
        fetched = False
        if not title and await self.bot.db.get_bool(gid, "links_fetch_titles", True):
            title = await fetch_title(self.bot.session, url)
            fetched = bool(title)
        try:
            num = await self.bot.db.insert_numbered(
                "links",
                gid,
                {
                    "url": url,
                    "title": truncate(title, 200) if title else None,
                    "category": category.lower().strip()[:40] if category else None,
                    "note": truncate(note, 500) if note else None,
                    "added_by": user.id,
                    "added_name": user.display_name,
                },
            )
        except aiosqlite.IntegrityError:
            row = await self.bot.db.fetchone("SELECT num FROM links WHERE guild_id=? AND url=?", (gid, url))
            return False, row["num"] if row else 0, False
        return True, num, fetched

    async def _categories(self, gid: int, current: str):
        rows = await self.bot.db.fetchall(
            "SELECT category, COUNT(*) c FROM links WHERE guild_id=? AND category IS NOT NULL AND category LIKE ? GROUP BY category ORDER BY c DESC LIMIT 25",
            (gid, f"%{current.lower()}%"),
        )
        return [app_commands.Choice(name=truncate(r["category"], 100), value=r["category"]) for r in rows]

    # ------------------------------------------------------------ auto-archive + context menu
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or not message.content:
            return
        channels = await self.bot.db.get_json(message.guild.id, "links_auto_channels", {})
        if str(message.channel.id) not in channels:
            return
        category = channels[str(message.channel.id)] or None
        urls = list(dict.fromkeys(clean_url(u) for u in URL_RE.findall(message.content)))[:5]
        saved = 0
        for url in urls:
            created, _, _ = await self.save(message.guild.id, url, message.author, category=category)
            saved += created
        if saved:
            try:
                await message.add_reaction("🔖")
            except discord.HTTPException:
                pass

    async def archive_from_menu(self, interaction: discord.Interaction, message: discord.Message):
        if interaction.guild is None:
            return await interaction.response.send_message("Server only.", ephemeral=True)
        urls = list(dict.fromkeys(clean_url(u) for u in URL_RE.findall(message.content or "")))
        urls += [a.url for a in message.attachments if a.url not in urls]
        if not urls:
            return await interaction.response.send_message("❌ I don't see any links in that message.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        results = []
        for url in urls[:5]:
            created, num, _ = await self.save(interaction.guild_id, url, interaction.user)
            results.append(f"{'🔖 saved as' if created else 'ℹ️ already'} `#{num}` — {truncate(url, 70)}")
        await interaction.followup.send("\n".join(results))

    # ------------------------------------------------------------ commands
    @link.command(name="add", description="Save a link to the archive")
    @app_commands.describe(url="The link", title="Title (I'll look it up if you leave this out)", category="Category, e.g. music, tutorials, memes", note="Why it's worth saving")
    async def add(self, interaction: discord.Interaction, url: str, title: Optional[str] = None, category: Optional[str] = None, note: Optional[str] = None):
        if not re.match(r"^https?://\S+$", url.strip(), re.I):
            return await interaction.response.send_message("❌ That doesn't look like a web link (it must start with http:// or https://).", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        created, num, _ = await self.save(interaction.guild_id, url, interaction.user, title=title, category=category, note=note)
        if not created:
            return await interaction.followup.send(f"ℹ️ Already in the archive as **#{num}**.")
        row = await self.bot.db.fetchone("SELECT * FROM links WHERE guild_id=? AND num=?", (interaction.guild_id, num))
        await interaction.followup.send(content="🔖 Saved!", embed=link_embed(row))

    @add.autocomplete("category")
    async def _add_cat_ac(self, interaction: discord.Interaction, current: str):
        return await self._categories(interaction.guild_id, current)

    @link.command(name="search", description="Search saved links by title, URL, note or category")
    @app_commands.describe(query="Words to look for", category="Limit to a category")
    async def search(self, interaction: discord.Interaction, query: str, category: Optional[str] = None):
        sql = "SELECT * FROM links WHERE guild_id=? AND (title LIKE ? OR url LIKE ? OR note LIKE ? OR category LIKE ?)"
        like = f"%{query}%"
        params: list = [interaction.guild_id, like, like, like, like]
        if category:
            sql += " AND category=?"
            params.append(category.lower())
        rows = await self.bot.db.fetchall(sql + " ORDER BY num DESC LIMIT 200", params)
        lines = [f"`#{r['num']}` [{truncate(r['title'] or r['url'], 70)}]({r['url']})" + (f" · *{r['category']}*" if r["category"] else "") for r in rows]
        await Paginator.send(interaction, paginate_lines(f"🔎 Links matching “{truncate(query, 40)}”", lines, 8, BLURPLE, "No matches."), ephemeral=True)

    @search.autocomplete("category")
    async def _search_cat_ac(self, interaction: discord.Interaction, current: str):
        return await self._categories(interaction.guild_id, current)

    @link.command(name="browse", description="Page through the archive")
    @app_commands.describe(category="Limit to a category")
    async def browse(self, interaction: discord.Interaction, category: Optional[str] = None):
        sql, params = "SELECT * FROM links WHERE guild_id=?", [interaction.guild_id]
        if category:
            sql += " AND category=?"
            params.append(category.lower())
        rows = await self.bot.db.fetchall(sql + " ORDER BY num DESC", params)
        lines = [f"`#{r['num']}` [{truncate(r['title'] or r['url'], 70)}]({r['url']})" + (f" · *{r['category']}*" if r["category"] else "") for r in rows]
        await Paginator.send(interaction, paginate_lines("🔖 Link archive", lines, 8, BLURPLE, "The archive is empty."), ephemeral=True)

    @browse.autocomplete("category")
    async def _browse_cat_ac(self, interaction: discord.Interaction, current: str):
        return await self._categories(interaction.guild_id, current)

    @link.command(name="random", description="Show a random saved link")
    @app_commands.describe(category="Limit to a category")
    async def random(self, interaction: discord.Interaction, category: Optional[str] = None):
        sql, params = "SELECT * FROM links WHERE guild_id=?", [interaction.guild_id]
        if category:
            sql += " AND category=?"
            params.append(category.lower())
        row = await self.bot.db.fetchone(sql + " ORDER BY RANDOM() LIMIT 1", params)
        if row is None:
            return await interaction.response.send_message("Nothing saved yet.", ephemeral=True)
        await interaction.response.send_message(embed=link_embed(row))

    @random.autocomplete("category")
    async def _random_cat_ac(self, interaction: discord.Interaction, current: str):
        return await self._categories(interaction.guild_id, current)

    @link.command(name="categories", description="See all categories and how many links are in each")
    async def categories(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall(
            "SELECT COALESCE(category, '(none)') AS cat, COUNT(*) c FROM links WHERE guild_id=? GROUP BY category ORDER BY c DESC", (interaction.guild_id,)
        )
        lines = [f"**{r['cat']}** — {r['c']}" for r in rows]
        await Paginator.send(interaction, paginate_lines("🗂️ Link categories", lines, 15, BLURPLE, "No links yet."), ephemeral=True)

    @link.command(name="edit", description="Change a saved link's title, category or note")
    async def edit(self, interaction: discord.Interaction, number: int, title: Optional[str] = None, category: Optional[str] = None, note: Optional[str] = None):
        gid = interaction.guild_id
        row = await self.bot.db.fetchone("SELECT added_by FROM links WHERE guild_id=? AND num=?", (gid, number))
        if row is None:
            return await interaction.response.send_message("❌ No link with that number.", ephemeral=True)
        if row["added_by"] != interaction.user.id and not await is_staff(interaction):
            return await interaction.response.send_message("⛔ Only the person who saved it, or staff, can edit it.", ephemeral=True)
        updates = {"title": truncate(title, 200) if title else None, "category": category.lower()[:40] if category else None, "note": truncate(note, 500) if note else None}
        updates = {k: v for k, v in updates.items() if v is not None}
        if not updates:
            return await interaction.response.send_message("Nothing to change.", ephemeral=True)
        sets = ", ".join(f"{k}=?" for k in updates)
        await self.bot.db.execute(f"UPDATE links SET {sets} WHERE guild_id=? AND num=?", (*updates.values(), gid, number))
        await interaction.response.send_message("✅ Updated.", ephemeral=True)

    @edit.autocomplete("category")
    async def _edit_cat_ac(self, interaction: discord.Interaction, current: str):
        return await self._categories(interaction.guild_id, current)

    @link.command(name="remove", description="Delete a saved link (whoever saved it, or staff)")
    async def remove(self, interaction: discord.Interaction, number: int):
        gid = interaction.guild_id
        row = await self.bot.db.fetchone("SELECT added_by FROM links WHERE guild_id=? AND num=?", (gid, number))
        if row is None:
            return await interaction.response.send_message("❌ No link with that number.", ephemeral=True)
        if row["added_by"] != interaction.user.id and not await is_staff(interaction):
            return await interaction.response.send_message("⛔ Only the person who saved it, or staff, can delete it.", ephemeral=True)
        await self.bot.db.execute("DELETE FROM links WHERE guild_id=? AND num=?", (gid, number))
        await interaction.response.send_message(f"🗑️ Deleted link #{number}.", ephemeral=True)

    @link.command(name="config", description="View or change link-archive settings")
    @app_commands.describe(
        auto_channel="A channel where every link posted is archived automatically",
        auto_category="Category given to links archived from that channel",
        stop_auto="Stop auto-archiving the channel given in auto_channel",
        fetch_titles="Look up page titles when saving links",
    )
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        auto_channel: Optional[discord.TextChannel] = None,
        auto_category: Optional[str] = None,
        stop_auto: bool = False,
        fetch_titles: Optional[bool] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        channels: dict = await db.get_json(gid, "links_auto_channels", {})
        if auto_channel is not None:
            if stop_auto:
                channels.pop(str(auto_channel.id), None)
            else:
                channels[str(auto_channel.id)] = (auto_category or "").lower()[:40]
            await db.set_json(gid, "links_auto_channels", channels)
        if fetch_titles is not None:
            await db.set(gid, "links_fetch_titles", fetch_titles)
        auto = "\n".join(f"<#{cid}>" + (f" → *{cat}*" if cat else "") for cid, cat in channels.items()) or "none"
        await interaction.response.send_message(
            f"**Link archive**\nAuto-archive channels:\n{auto}\nFetch page titles: {'yes' if await db.get_bool(gid, 'links_fetch_titles', True) else 'no'}",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Links(bot))
