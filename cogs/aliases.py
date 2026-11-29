"""Custom command aliases: short names for links, server IPs and other things people keep asking for.

Use them as  /alias run <name>  or, if enabled, by typing the prefix + name in chat (e.g. !ip).
"""
from __future__ import annotations

import logging
import re
import time
from typing import Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from utils import BLURPLE, Paginator, paginate_lines, staff_only, truncate

log = logging.getLogger(__name__)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def render(content: str, *, user: discord.abc.User, guild: discord.Guild, channel, args: str = "") -> str:
    return (
        content.replace("{user}", user.display_name)
        .replace("{mention}", user.mention)
        .replace("{server}", guild.name)
        .replace("{channel}", getattr(channel, "mention", "#channel"))
        .replace("{args}", args)
    )


class Aliases(commands.Cog):
    alias = app_commands.Group(name="alias", description="Custom command shortcuts", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._last_use: dict[tuple[int, int], float] = {}

    async def _names_ac(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall(
            "SELECT name FROM aliases WHERE guild_id=? AND name LIKE ? ORDER BY uses DESC, name LIMIT 25", (interaction.guild_id, f"{current.lower()}%")
        )
        return [app_commands.Choice(name=r["name"], value=r["name"]) for r in rows]

    async def _lookup(self, gid: int, name: str):
        return await self.bot.db.fetchone("SELECT * FROM aliases WHERE guild_id=? AND name=?", (gid, name.lower().strip().lstrip("!/")))

    # ------------------------------------------------------------ prefix usage in chat
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or not message.content:
            return
        db, gid = self.bot.db, message.guild.id
        if not await db.get_bool(gid, "alias_prefix_enabled", True):
            return
        prefix = await db.get(gid, "alias_prefix", "!")
        if not message.content.startswith(prefix):
            return
        name, _, args = message.content[len(prefix):].partition(" ")
        if not NAME_RE.match(name.lower()):
            return
        row = await self._lookup(gid, name)
        if row is None:
            return
        key = (gid, message.author.id)
        if time.monotonic() - self._last_use.get(key, 0) < 3:  # small per-user cooldown
            return
        self._last_use[key] = time.monotonic()
        text = truncate(render(row["content"], user=message.author, guild=message.guild, channel=message.channel, args=args.strip()), 2000)
        try:
            await message.channel.send(text, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        except discord.HTTPException:
            return
        await db.execute("UPDATE aliases SET uses=uses+1 WHERE id=?", (row["id"],))

    # ------------------------------------------------------------ commands
    @alias.command(name="run", description="Use an alias")
    @app_commands.describe(name="Alias name", args="Optional text for aliases that use {args}")
    async def run(self, interaction: discord.Interaction, name: str, args: Optional[str] = None):
        row = await self._lookup(interaction.guild_id, name)
        if row is None:
            return await interaction.response.send_message(f"❌ No alias called `{name}`. Try `/alias list`.", ephemeral=True)
        text = truncate(render(row["content"], user=interaction.user, guild=interaction.guild, channel=interaction.channel, args=args or ""), 2000)
        await interaction.response.send_message(text, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        await self.bot.db.execute("UPDATE aliases SET uses=uses+1 WHERE id=?", (row["id"],))

    @run.autocomplete("name")
    async def _run_ac(self, interaction: discord.Interaction, current: str):
        return await self._names_ac(interaction, current)

    @alias.command(name="add", description="Create an alias")
    @app_commands.describe(
        name="Short name: lowercase letters, numbers, - and _",
        content="What it says. Placeholders: {user} {mention} {server} {channel} {args}",
        description="What it's for (shown in /alias list)",
    )
    @staff_only()
    async def add(self, interaction: discord.Interaction, name: str, content: app_commands.Range[str, 1, 1900], description: Optional[str] = None):
        name = name.lower().strip().lstrip("!/")
        if not NAME_RE.match(name):
            return await interaction.response.send_message("❌ Names must be 1-32 characters: lowercase letters, numbers, `-` or `_`.", ephemeral=True)
        try:
            await self.bot.db.execute(
                "INSERT INTO aliases (guild_id, name, content, description, created_by) VALUES (?,?,?,?,?)",
                (interaction.guild_id, name, content, truncate(description, 100) if description else None, interaction.user.id),
            )
        except aiosqlite.IntegrityError:
            return await interaction.response.send_message(f"❌ `{name}` already exists. Use `/alias edit` to change it.", ephemeral=True)
        await interaction.response.send_message(f"✅ Alias `{name}` created. Use it with `/alias run {name}`.", ephemeral=True)

    @alias.command(name="edit", description="Change an alias's content or description")
    @staff_only()
    async def edit(self, interaction: discord.Interaction, name: str, content: Optional[app_commands.Range[str, 1, 1900]] = None, description: Optional[str] = None):
        if content is None and description is None:
            return await interaction.response.send_message("Nothing to change.", ephemeral=True)
        row = await self._lookup(interaction.guild_id, name)
        if row is None:
            return await interaction.response.send_message("❌ No alias with that name.", ephemeral=True)
        await self.bot.db.execute(
            "UPDATE aliases SET content=COALESCE(?, content), description=COALESCE(?, description) WHERE id=?",
            (content, truncate(description, 100) if description else None, row["id"]),
        )
        await interaction.response.send_message("✅ Updated.", ephemeral=True)

    @edit.autocomplete("name")
    async def _edit_ac(self, interaction: discord.Interaction, current: str):
        return await self._names_ac(interaction, current)

    @alias.command(name="remove", description="Delete an alias")
    @staff_only()
    async def remove(self, interaction: discord.Interaction, name: str):
        n = await self.bot.db.execute("DELETE FROM aliases WHERE guild_id=? AND name=?", (interaction.guild_id, name.lower().strip()))
        await interaction.response.send_message("🗑️ Deleted." if n else "❌ No alias with that name.", ephemeral=True)

    @remove.autocomplete("name")
    async def _remove_ac(self, interaction: discord.Interaction, current: str):
        return await self._names_ac(interaction, current)

    @alias.command(name="list", description="Show all aliases")
    async def list_(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall("SELECT * FROM aliases WHERE guild_id=? ORDER BY name", (interaction.guild_id,))
        prefix = await self.bot.db.get(interaction.guild_id, "alias_prefix", "!")
        on = await self.bot.db.get_bool(interaction.guild_id, "alias_prefix_enabled", True)
        lines = [f"`{r['name']}` — {truncate(r['description'] or r['content'], 80)} • {r['uses']}×" for r in rows]
        pages = paginate_lines("⚡ Aliases", lines, 12, BLURPLE, "No aliases yet. Staff can add one with `/alias add`.")
        pages[0].set_footer(text=(f"Type {prefix}<name> in chat, or " if on else "") + "use /alias run <name>")
        await Paginator.send(interaction, pages, ephemeral=True)

    @alias.command(name="config", description="View or change how aliases are triggered in chat")
    @app_commands.describe(prefix="Character(s) that start an alias in chat, e.g. ! or ?", chat_prefix="Allow typing the prefix + name in chat (off = /alias run only)")
    @staff_only()
    async def config(self, interaction: discord.Interaction, prefix: Optional[app_commands.Range[str, 1, 3]] = None, chat_prefix: Optional[bool] = None):
        db, gid = self.bot.db, interaction.guild_id
        if prefix is not None:
            if prefix.strip() != prefix or "/" == prefix:
                return await interaction.response.send_message("❌ The prefix can't contain spaces or be just `/`.", ephemeral=True)
            await db.set(gid, "alias_prefix", prefix)
        if chat_prefix is not None:
            await db.set(gid, "alias_prefix_enabled", chat_prefix)
        on = await db.get_bool(gid, "alias_prefix_enabled", True)
        await interaction.response.send_message(
            f"**Aliases**\nChat prefix: `{await db.get(gid, 'alias_prefix', '!')}` ({'on' if on else 'off'})", ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Aliases(bot))
