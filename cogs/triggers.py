"""Custom message triggers: phrase -> reply (text, image/GIF link, inside joke)."""
from __future__ import annotations

import logging
import random
import re
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import BLURPLE, Paginator, paginate_lines, staff_only, truncate

log = logging.getLogger(__name__)
MATCH_TYPES = [
    app_commands.Choice(name="contains (anywhere in the message)", value="contains"),
    app_commands.Choice(name="word (whole word only)", value="word"),
    app_commands.Choice(name="exact (the whole message)", value="exact"),
    app_commands.Choice(name="starts with", value="starts"),
]


def matches(match_type: str, phrase: str, content: str) -> bool:
    c, p = content.lower().strip(), phrase.lower().strip()
    if not p:
        return False
    if match_type == "exact":
        return c == p
    if match_type == "starts":
        return c.startswith(p)
    if match_type == "word":
        return re.search(rf"(?<!\w){re.escape(p)}(?!\w)", c) is not None
    return p in c


def pick_response(response: str) -> str:
    """Responses separated by ' || ' are picked at random."""
    options = [o.strip() for o in response.split("||") if o.strip()]
    return random.choice(options) if options else response


def render(text: str, message: discord.Message) -> str:
    return (
        text.replace("{user}", message.author.display_name)
        .replace("{mention}", message.author.mention)
        .replace("{channel}", getattr(message.channel, "mention", "#channel"))
        .replace("{server}", message.guild.name)
    )


class Triggers(commands.Cog):
    trigger = app_commands.Group(name="trigger", description="Custom message triggers", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._cache: dict[int, list] = {}
        self._cooldowns: dict[tuple[int, int], float] = {}

    async def _triggers(self, gid: int) -> list:
        if gid not in self._cache:
            rows = await self.bot.db.fetchall("SELECT * FROM triggers WHERE guild_id=? AND enabled=1", (gid,))
            self._cache[gid] = sorted(rows, key=lambda r: len(r["phrase"]), reverse=True)  # most specific phrase wins
        return self._cache[gid]

    # ------------------------------------------------------------ listener
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or not message.content or message.author.id == self.bot.user.id:
            return
        db, gid = self.bot.db, message.guild.id
        if message.author.bot and await db.get_bool(gid, "triggers_ignore_bots", True):
            return
        if not await db.get_bool(gid, "triggers_enabled", True):
            return
        for t in await self._triggers(gid):
            if t["channel_id"] and t["channel_id"] != message.channel.id:
                continue
            if not matches(t["match_type"], t["phrase"], message.content):
                continue
            key = (gid, t["id"])
            if time.monotonic() - self._cooldowns.get(key, 0) < t["cooldown"]:
                return
            self._cooldowns[key] = time.monotonic()
            text = truncate(render(pick_response(t["response"]), message), 2000)
            allowed = discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False)
            try:
                if t["reply"]:
                    await message.reply(text, mention_author=False, allowed_mentions=allowed)
                else:
                    await message.channel.send(text, allowed_mentions=allowed)
            except discord.HTTPException:
                return
            await db.execute("UPDATE triggers SET uses=uses+1 WHERE id=?", (t["id"],))
            return  # one trigger per message

    # ------------------------------------------------------------ commands
    @trigger.command(name="add", description="Create a trigger")
    @app_commands.describe(
        phrase="What people type",
        response="What I say back. Image/GIF links embed. Separate several with ' || ' to pick one at random. Placeholders: {user} {mention} {channel} {server}",
        match="How the phrase is matched (default: contains)",
        cooldown="Seconds before it can fire again (default 10)",
        channel="Only fire in this channel",
        reply="Reply to the message (default) instead of sending a normal message",
    )
    @app_commands.choices(match=MATCH_TYPES)
    @staff_only()
    async def add(
        self,
        interaction: discord.Interaction,
        phrase: app_commands.Range[str, 1, 100],
        response: app_commands.Range[str, 1, 1500],
        match: Optional[app_commands.Choice[str]] = None,
        cooldown: Optional[app_commands.Range[int, 0, 86400]] = None,
        channel: Optional[discord.TextChannel] = None,
        reply: bool = True,
    ):
        gid = interaction.guild_id
        default_cd = await self.bot.db.get_int(gid, "triggers_cooldown", 10)
        num = await self.bot.db.insert_numbered(
            "triggers",
            gid,
            {
                "phrase": phrase,
                "response": response,
                "match_type": match.value if match else "contains",
                "cooldown": cooldown if cooldown is not None else default_cd,
                "channel_id": channel.id if channel else None,
                "reply": int(reply),
                "created_by": interaction.user.id,
            },
        )
        self._cache.pop(gid, None)
        await interaction.response.send_message(f"✅ Trigger **#{num}** created.", ephemeral=True)

    @trigger.command(name="edit", description="Change an existing trigger (only the options you fill in change)")
    @app_commands.describe(number="Trigger number from /trigger list")
    @app_commands.choices(match=MATCH_TYPES)
    @staff_only()
    async def edit(
        self,
        interaction: discord.Interaction,
        number: int,
        phrase: Optional[app_commands.Range[str, 1, 100]] = None,
        response: Optional[app_commands.Range[str, 1, 1500]] = None,
        match: Optional[app_commands.Choice[str]] = None,
        cooldown: Optional[app_commands.Range[int, 0, 86400]] = None,
        channel: Optional[discord.TextChannel] = None,
        reply: Optional[bool] = None,
    ):
        gid = interaction.guild_id
        updates = {
            "phrase": phrase,
            "response": response,
            "match_type": match.value if match else None,
            "cooldown": cooldown,
            "channel_id": channel.id if channel else None,
            "reply": int(reply) if reply is not None else None,
        }
        updates = {k: v for k, v in updates.items() if v is not None}
        if not updates:
            return await interaction.response.send_message("Nothing to change. Fill in at least one option.", ephemeral=True)
        sets = ", ".join(f"{k}=?" for k in updates)  # column names are the fixed keys above
        n = await self.bot.db.execute(f"UPDATE triggers SET {sets} WHERE guild_id=? AND num=?", (*updates.values(), gid, number))
        self._cache.pop(gid, None)
        await interaction.response.send_message("✅ Updated." if n else "❌ No trigger with that number.", ephemeral=True)

    @trigger.command(name="remove", description="Delete a trigger")
    @staff_only()
    async def remove(self, interaction: discord.Interaction, number: int):
        n = await self.bot.db.execute("DELETE FROM triggers WHERE guild_id=? AND num=?", (interaction.guild_id, number))
        self._cache.pop(interaction.guild_id, None)
        await interaction.response.send_message("🗑️ Deleted." if n else "❌ No trigger with that number.", ephemeral=True)

    @trigger.command(name="toggle", description="Turn one trigger on or off without deleting it")
    @staff_only()
    async def toggle(self, interaction: discord.Interaction, number: int, enabled: bool):
        n = await self.bot.db.execute("UPDATE triggers SET enabled=? WHERE guild_id=? AND num=?", (int(enabled), interaction.guild_id, number))
        self._cache.pop(interaction.guild_id, None)
        await interaction.response.send_message(f"✅ Trigger #{number} {'enabled' if enabled else 'disabled'}." if n else "❌ No trigger with that number.", ephemeral=True)

    @trigger.command(name="list", description="List all triggers")
    async def list_(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall("SELECT * FROM triggers WHERE guild_id=? ORDER BY num", (interaction.guild_id,))
        lines = []
        for r in rows:
            where = f" in <#{r['channel_id']}>" if r["channel_id"] else ""
            lines.append(f"{'🟢' if r['enabled'] else '⚪'} `#{r['num']}` **{truncate(r['phrase'], 40)}** ({r['match_type']}{where}) → {truncate(r['response'], 60)} • used {r['uses']}×")
        await Paginator.send(interaction, paginate_lines("💬 Triggers", lines, 8, BLURPLE, "No triggers yet. Staff can add one with `/trigger add`."), ephemeral=True)

    @trigger.command(name="test", description="See which trigger a message would fire (without sending anything)")
    @staff_only()
    async def test(self, interaction: discord.Interaction, text: str):
        for t in await self._triggers(interaction.guild_id):
            if matches(t["match_type"], t["phrase"], text):
                return await interaction.response.send_message(f"Would fire **#{t['num']}** ({t['phrase']}).", ephemeral=True)
        await interaction.response.send_message("No trigger matches that.", ephemeral=True)

    @trigger.command(name="config", description="View or change trigger settings")
    @app_commands.describe(enabled="Master switch for all triggers", ignore_bots="Don't react to other bots' messages", default_cooldown="Default cooldown for new triggers (seconds)")
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        enabled: Optional[bool] = None,
        ignore_bots: Optional[bool] = None,
        default_cooldown: Optional[app_commands.Range[int, 0, 86400]] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        for key, val in (("triggers_enabled", enabled), ("triggers_ignore_bots", ignore_bots), ("triggers_cooldown", default_cooldown)):
            if val is not None:
                await db.set(gid, key, val)
        await interaction.response.send_message(
            f"**Triggers**\nEnabled: {'yes' if await db.get_bool(gid, 'triggers_enabled', True) else 'no'}\n"
            f"Ignore bots: {'yes' if await db.get_bool(gid, 'triggers_ignore_bots', True) else 'no'}\n"
            f"Default cooldown: {await db.get_int(gid, 'triggers_cooldown', 10)}s",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Triggers(bot))
