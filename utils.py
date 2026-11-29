"""Shared helpers: permission check, paginator, confirm dialog, notifier."""
from __future__ import annotations

import logging
import re
from typing import Optional, Sequence
from zoneinfo import ZoneInfo, available_timezones

import discord
from discord import app_commands

log = logging.getLogger(__name__)

BLURPLE = discord.Color.blurple()
GOLD = discord.Color.gold()
GREEN = discord.Color.green()
RED = discord.Color.red()

URL_RE = re.compile(r"https?://[^\s<>()\[\]]+", re.I)
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


# ---------------------------------------------------------------- permissions
async def _staff_predicate(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        raise app_commands.NoPrivateMessage()
    perms = interaction.user.guild_permissions
    if perms.manage_guild or perms.administrator:
        return True
    role_id = await interaction.client.db.get_int(interaction.guild.id, "manager_role")
    if role_id and any(r.id == role_id for r in interaction.user.roles):
        return True
    raise app_commands.CheckFailure(
        "You need **Manage Server** (or the bot's manager role) to change settings."
    )


def staff_only():
    """Allow Manage Server / Administrator, or the role set with /config manager-role."""
    return app_commands.check(_staff_predicate)


async def is_staff(interaction: discord.Interaction) -> bool:
    """Non-raising version, for commands that are public but have staff overrides."""
    try:
        return await _staff_predicate(interaction)
    except app_commands.CheckFailure:
        return False


# ---------------------------------------------------------------- small helpers
def truncate(text: Optional[str], limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def parse_hhmm(value: str) -> Optional[tuple[int, int]]:
    m = TIME_RE.match((value or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


_TZ_CACHE: list[str] = []


async def timezone_autocomplete(interaction: discord.Interaction, current: str):
    if not _TZ_CACHE:
        _TZ_CACHE.extend(sorted(available_timezones()))
    cur = current.lower().replace(" ", "_")
    matches = [t for t in _TZ_CACHE if cur in t.lower()][:25]
    return [app_commands.Choice(name=t, value=t) for t in matches]


def paginate_lines(
    title: str,
    lines: Sequence[str],
    per_page: int = 10,
    color: discord.Color = BLURPLE,
    empty: str = "Nothing here yet.",
) -> list[discord.Embed]:
    if not lines:
        return [discord.Embed(title=title, description=empty, color=color)]
    chunks = [lines[i : i + per_page] for i in range(0, len(lines), per_page)]
    pages = []
    for i, chunk in enumerate(chunks, 1):
        e = discord.Embed(title=title, description="\n".join(truncate(l, 380) for l in chunk), color=color)
        e.set_footer(text=f"Page {i}/{len(chunks)} • {len(lines)} total")
        pages.append(e)
    return pages


# ---------------------------------------------------------------- paginator
class Paginator(discord.ui.View):
    def __init__(self, pages: list[discord.Embed], author_id: Optional[int] = None):
        super().__init__(timeout=180)
        self.pages = pages
        self.index = 0
        self.author_id = author_id
        self.message: Optional[discord.Message] = None
        self._sync()

    def _sync(self) -> None:
        self.prev_btn.disabled = self.index <= 0
        self.next_btn.disabled = self.index >= len(self.pages) - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id and interaction.user.id != self.author_id:
            await interaction.response.send_message("Run the command yourself to page through it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index += 1
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True  # type: ignore[attr-defined]
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @classmethod
    async def send(cls, interaction: discord.Interaction, pages: list[discord.Embed], ephemeral: bool = False):
        """Send pages as the first response (or a followup if already deferred)."""
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        if len(pages) == 1:
            await send(embed=pages[0], ephemeral=ephemeral)
            return
        view = cls(pages, interaction.user.id)
        await send(embed=pages[0], view=view, ephemeral=ephemeral)
        view.message = await interaction.original_response()


# ---------------------------------------------------------------- confirm dialog
class ConfirmView(discord.ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=45)
        self.user_id = user_id
        self.value: Optional[bool] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = True
        await interaction.response.edit_message(content="Working on it…", view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        await interaction.response.edit_message(content="Cancelled.", view=None)
        self.stop()


async def confirm(interaction: discord.Interaction, prompt: str) -> bool:
    """Ask for confirmation (ephemeral). Afterwards reply with interaction.followup."""
    view = ConfirmView(interaction.user.id)
    await interaction.response.send_message(prompt, view=view, ephemeral=True)
    await view.wait()
    if view.value is None:
        try:
            await interaction.edit_original_response(content="Timed out.", view=None)
        except discord.HTTPException:
            pass
    return bool(view.value)


# ---------------------------------------------------------------- reactions
def parse_emojis(bot, text: str, limit: int = 10) -> tuple[list[str], list[str]]:
    """Split a string like '<:a:123> <:b:456> ⭐' into reaction emojis.

    Returns (usable_emojis, problems). Custom emoji must belong to a server the bot is in.
    """
    emojis: list[str] = []
    problems: list[str] = []
    for token in text.replace(",", " ").split():
        partial = discord.PartialEmoji.from_str(token)
        if partial.id is not None:
            if bot.get_emoji(partial.id) is None:
                problems.append(f"{token} (I can't see that emoji: I must be in the server that owns it)")
                continue
        elif re.search(r"[A-Za-z0-9]", token) and "⃣" not in token:
            problems.append(f"{token} (not an emoji)")
            continue
        emojis.append(str(partial))
    return emojis[:limit], problems


# Used until staff change them with /quote config reactions: or /song config reactions:
# (clear_reactions turns them off). Custom emoji only work in servers the bot is in.
DEFAULT_REACTIONS = {
    "quotes": [
        "<:bruhblue:1576632488783118488>",
        "<:blueomg:1576632486262218822>",
        "<:bluelmfao:1576632484605726970>",
    ],
    "song": [
        "<:steamhappy:1576632045516488855>",
        "<:steambored:1576632482814500915>",
    ],
}


async def get_reactions(db, guild_id: int, feature: str) -> list[str]:
    """Saved reactions for a feature, or its built-in defaults if never changed."""
    saved = await db.get_json(guild_id, f"{feature}_reactions", None)
    return list(DEFAULT_REACTIONS.get(feature, [])) if saved is None else saved


async def add_reactions(message, emojis: Sequence[str]) -> Optional[str]:
    """React in order. Never raises. Returns a human-readable problem, or None if all went well."""
    for emoji in emojis:
        try:
            await message.add_reaction(emoji)
        except discord.Forbidden:
            log.warning("Missing Add Reactions / Use External Emojis permission for %s", emoji)
            return (
                "I'm missing a permission in that channel: I need **Add Reactions**, and "
                "**Use External Emojis** if the emoji come from another server."
            )
        except discord.NotFound:
            log.warning("Reaction %s not found", emoji)
            return f"Discord says {emoji} doesn't exist for me. I have to be in the server that owns that emoji."
        except discord.HTTPException as exc:
            log.warning("Could not add reaction %s: %s", emoji, exc)
            return f"I couldn't add {emoji}: {exc.text or exc.status}"
    return None


# ---------------------------------------------------------------- notifications
async def notify_users(
    bot,
    guild: discord.Guild,
    *,
    channel_id: Optional[int],
    mode: str,
    user_ids: Sequence[int],
    embed: discord.Embed,
) -> None:
    """Deliver an alert to users via the guild channel (with pings), DMs, or both."""
    user_ids = list(dict.fromkeys(user_ids))
    if not user_ids:
        return
    if mode in ("channel", "both") and channel_id:
        channel = guild.get_channel_or_thread(channel_id)
        if channel is not None:
            mentions = truncate(" ".join(f"<@{u}>" for u in user_ids), 1900)
            try:
                await channel.send(
                    content=mentions,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                )
            except discord.HTTPException:
                log.warning("Could not post alert in channel %s", channel_id)
    if mode in ("dm", "both"):
        for uid in user_ids:
            try:
                user = guild.get_member(uid) or await bot.fetch_user(uid)
                await user.send(embed=embed)
            except discord.HTTPException:
                pass  # DMs closed or user gone


async def default_mode(db, guild_id: int, prefix: str) -> tuple[str, Optional[int]]:
    """Resolve (delivery mode, channel_id) for features that alert users."""
    channel_id = await db.get_int(guild_id, f"{prefix}_channel")
    mode = await db.get(guild_id, f"{prefix}_mode")
    if mode not in ("channel", "dm", "both"):
        mode = "channel" if channel_id else "dm"
    return mode, channel_id
