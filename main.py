"""Entry point:  python main.py"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from db import Database
from services.spotify import SpotifyClient

log = logging.getLogger("bot")

EXTENSIONS = [
    "cogs.config",
    "cogs.starboard",
    "cogs.rotation",  # Song of the Day/Week + Movie of the Day/Week
    "cogs.quotes",
    "cogs.suggestions",
    "cogs.wishlist",
    # "cogs.freegames",  # free game alerts: unloaded on purpose; uncomment to bring them back
    "cogs.follows",
    "cogs.steam",
    "cogs.triggers",
    "cogs.links",
    "cogs.aliases",
    "cogs.debug",
]


async def _reply(interaction: discord.Interaction, message: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


class BotTree(app_commands.CommandTree):
    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.CheckFailure):  # includes cooldowns, missing perms, guild-only
            await _reply(interaction, f"⛔ {error}" if str(error) else "⛔ You can't use that command here.")
            return
        log.error("Unhandled error in /%s", getattr(interaction.command, "qualified_name", "?"), exc_info=error)
        await _reply(interaction, "❌ Something went wrong on my end. Try again in a moment.")


class Bot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # needed for triggers, alias prefix, link auto-archive
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=BotTree,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False),
        )
        self.db = Database(Path(__file__).parent / "data" / "bot.db")
        self.session: aiohttp.ClientSession | None = None
        self.steam_key = os.getenv("STEAM_API_KEY") or None
        self.tmdb_key = os.getenv("TMDB_API_KEY") or None
        self.spotify: SpotifyClient | None = None

    async def setup_hook(self) -> None:
        await self.db.connect()
        self.session = aiohttp.ClientSession(headers={"User-Agent": "DiscordCommunityBot/1.0"})
        self.spotify = SpotifyClient(
            self.session,
            os.getenv("SPOTIFY_CLIENT_ID"),
            os.getenv("SPOTIFY_CLIENT_SECRET"),
            os.getenv("SPOTIFY_REFRESH_TOKEN"),
        )
        for ext in EXTENSIONS:
            await self.load_extension(ext)
            log.info("Loaded %s", ext)

        if os.getenv("SYNC_COMMANDS", "1") == "1":
            dev = os.getenv("DEV_GUILD_ID")
            if dev:
                guild = discord.Object(int(dev))
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
            else:
                synced = await self.tree.sync()
            log.info("Synced %d top-level commands", len(synced))

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) in %d servers", self.user, getattr(self.user, "id", "?"), len(self.guilds))

    async def close(self) -> None:
        if self.session:
            await self.session.close()
        await self.db.close()
        await super().close()


def main() -> None:
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
    discord.utils.setup_logging()
    Bot().run(token, log_handler=None)


if __name__ == "__main__":
    main()
