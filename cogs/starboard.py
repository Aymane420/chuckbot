"""⭐ Starboard: any message that gets the star reaction is forwarded, no matter how many stars."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import GOLD, staff_only, truncate

log = logging.getLogger(__name__)


class Starboard(commands.Cog):
    starboard = app_commands.Group(name="starboard", description="Starboard settings", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._lock = asyncio.Lock()  # stops two quick stars from double-posting the same message

    # ------------------------------------------------------------ settings
    async def cfg(self, gid: int) -> dict:
        db = self.bot.db
        return {
            "enabled": await db.get_bool(gid, "starboard_enabled", True),
            "channel": await db.get_int(gid, "starboard_channel"),
            "emoji": await db.get(gid, "starboard_emoji", "⭐"),
            "threshold": await db.get_int(gid, "starboard_threshold", 1),
            "allow_self": await db.get_bool(gid, "starboard_allow_self", True),
            "allow_bots": await db.get_bool(gid, "starboard_allow_bots", True),
            "allow_nsfw": await db.get_bool(gid, "starboard_allow_nsfw", False),
            "ignored": await db.get_json(gid, "starboard_ignored", []),
        }

    def settings_embed(self, guild: discord.Guild, c: dict) -> discord.Embed:
        ch = f"<#{c['channel']}>" if c["channel"] else "not set"
        ignored = ", ".join(f"<#{i}>" for i in c["ignored"]) or "none"
        e = discord.Embed(title="⭐ Starboard settings", color=GOLD)
        e.add_field(name="Status", value="🟢 on" if c["enabled"] and c["channel"] else "⚪ off")
        e.add_field(name="Channel", value=ch)
        e.add_field(name="Emoji", value=c["emoji"])
        e.add_field(name="Stars needed", value=str(c["threshold"]))
        e.add_field(name="Author's own star counts", value="yes" if c["allow_self"] else "no")
        e.add_field(name="Bot messages", value="allowed" if c["allow_bots"] else "ignored")
        e.add_field(name="NSFW channels", value="allowed" if c["allow_nsfw"] else "ignored")
        e.add_field(name="Ignored channels", value=ignored, inline=False)
        return e

    # ------------------------------------------------------------ commands
    @starboard.command(name="config", description="View or change starboard settings (run with no options to view)")
    @app_commands.describe(
        channel="Where starred messages are forwarded",
        emoji="Reaction that triggers it (default ⭐; custom emoji work too)",
        threshold="Stars needed before forwarding (default 1 = any single star)",
        allow_self_star="Count the message author starring their own message",
        allow_bots="Forward messages written by bots",
        allow_nsfw="Forward messages from NSFW channels",
        enabled="Turn the starboard on or off",
    )
    @staff_only()
    async def config(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        emoji: Optional[str] = None,
        threshold: Optional[app_commands.Range[int, 1, 50]] = None,
        allow_self_star: Optional[bool] = None,
        allow_bots: Optional[bool] = None,
        allow_nsfw: Optional[bool] = None,
        enabled: Optional[bool] = None,
    ):
        db, gid = self.bot.db, interaction.guild_id
        notes: list[str] = []
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                await interaction.response.send_message(
                    f"❌ I need **View Channel, Send Messages and Embed Links** in {channel.mention}.", ephemeral=True
                )
                return
            await db.set(gid, "starboard_channel", channel.id)
            notes.append(f"channel → {channel.mention}")
        if emoji is not None:
            raw = emoji.strip()
            partial = discord.PartialEmoji.from_str(raw)
            if partial.id is None and re.search(r"[A-Za-z0-9]", raw):
                await interaction.response.send_message(
                    "❌ That isn't an emoji. Use a normal emoji like ⭐ or a custom one from this server.", ephemeral=True
                )
                return
            await db.set(gid, "starboard_emoji", str(partial))
            notes.append(f"emoji → {partial}")
        if threshold is not None:
            await db.set(gid, "starboard_threshold", threshold)
            notes.append(f"stars needed → {threshold}")
        if allow_self_star is not None:
            await db.set(gid, "starboard_allow_self", allow_self_star)
            notes.append(f"self-star → {'counts' if allow_self_star else 'ignored'}")
        if allow_bots is not None:
            await db.set(gid, "starboard_allow_bots", allow_bots)
            notes.append(f"bot messages → {'allowed' if allow_bots else 'ignored'}")
        if allow_nsfw is not None:
            await db.set(gid, "starboard_allow_nsfw", allow_nsfw)
            notes.append(f"NSFW → {'allowed' if allow_nsfw else 'ignored'}")
        if enabled is not None:
            await db.set(gid, "starboard_enabled", enabled)
            notes.append(f"{'enabled' if enabled else 'disabled'}")

        c = await self.cfg(gid)
        await interaction.response.send_message(
            content=("✅ Updated: " + ", ".join(notes)) if notes else None,
            embed=self.settings_embed(interaction.guild, c),
            ephemeral=True,
        )

    @starboard.command(name="ignore", description="Stop (or resume) forwarding stars from a channel")
    @app_commands.describe(channel="Channel to ignore", ignored="True = ignore it, False = stop ignoring it")
    @staff_only()
    async def ignore(self, interaction: discord.Interaction, channel: discord.abc.GuildChannel, ignored: bool = True):
        gid = interaction.guild_id
        current: list[int] = await self.bot.db.get_json(gid, "starboard_ignored", [])
        if ignored and channel.id not in current:
            current.append(channel.id)
        if not ignored and channel.id in current:
            current.remove(channel.id)
        await self.bot.db.set_json(gid, "starboard_ignored", current)
        verb = "now ignored" if ignored else "no longer ignored"
        await interaction.response.send_message(f"✅ {channel.mention} is {verb}.", ephemeral=True)

    # ------------------------------------------------------------ events
    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await self._handle(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await self._handle(payload)

    async def _count(self, message: discord.Message, emoji: str, allow_self: bool) -> int:
        for reaction in message.reactions:
            if str(reaction.emoji) == emoji:
                if allow_self:
                    return reaction.count
                total = 0
                async for user in reaction.users():
                    if user.id != message.author.id:
                        total += 1
                return total
        return 0

    async def _handle(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        c = await self.cfg(guild.id)
        if not c["enabled"] or not c["channel"] or str(payload.emoji) != c["emoji"]:
            return
        if payload.channel_id == c["channel"] or payload.channel_id in c["ignored"]:
            return
        board = guild.get_channel_or_thread(c["channel"])
        source = guild.get_channel_or_thread(payload.channel_id)
        if board is None or source is None:
            return
        if not c["allow_nsfw"] and getattr(source, "is_nsfw", lambda: False)():
            return
        try:
            message = await source.fetch_message(payload.message_id)
        except discord.HTTPException:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if message.author.bot and not c["allow_bots"]:
            return

        async with self._lock:
            row = await self.bot.db.fetchone(
                "SELECT board_message_id, stars FROM starboard_posts WHERE guild_id=? AND message_id=?",
                (guild.id, message.id),
            )
            count = await self._count(message, c["emoji"], c["allow_self"])
            if row is not None:
                # Already forwarded: never remove it, just keep the counter current.
                if count > 0 and count != row["stars"] and row["board_message_id"]:
                    try:
                        board_msg = board.get_partial_message(row["board_message_id"])
                        await board_msg.edit(content=self._header(c["emoji"], count, source))
                    except discord.HTTPException:
                        pass
                    await self.bot.db.execute(
                        "UPDATE starboard_posts SET stars=? WHERE guild_id=? AND message_id=?",
                        (count, guild.id, message.id),
                    )
                return
            if count < c["threshold"]:
                return
            try:
                sent = await board.send(
                    content=self._header(c["emoji"], count, source),
                    embed=self._embed(message),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                log.warning("Could not post to starboard channel %s in guild %s", board.id, guild.id)
                return
            await self.bot.db.execute(
                "INSERT OR IGNORE INTO starboard_posts (guild_id, message_id, channel_id, board_message_id, stars) "
                "VALUES (?,?,?,?,?)",
                (guild.id, message.id, source.id, sent.id, count),
            )

    @staticmethod
    def _header(emoji: str, count: int, source) -> str:
        return f"{emoji} **{count}** | {source.mention}"

    @staticmethod
    def _embed(message: discord.Message) -> discord.Embed:
        embed = discord.Embed(
            description=truncate(message.content, 4000) or None,
            color=GOLD,
            timestamp=message.created_at,
        )
        embed.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)
        image = None
        extras: list[str] = []
        for att in message.attachments:
            if image is None and (att.content_type or "").startswith("image/"):
                image = att.url
            else:
                extras.append(f"[{truncate(att.filename, 40)}]({att.url})")
        if image is None:
            for emb in message.embeds:
                if emb.image and emb.image.url:
                    image = emb.image.url
                    break
                if emb.thumbnail and emb.thumbnail.url:
                    image = emb.thumbnail.url
                    break
        if image:
            embed.set_image(url=image)
        if extras:
            embed.add_field(name="Attachments", value="\n".join(extras[:5]), inline=False)
        embed.add_field(name="Source", value=f"[Jump to message]({message.jump_url})", inline=False)
        return embed


async def setup(bot: commands.Bot):
    await bot.add_cog(Starboard(bot))
