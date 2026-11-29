# Community Discord Bot

Every feature is configured with slash commands. Nothing is hard-coded to a channel, time or role.
Only `.env` holds secrets. Each server has its own settings.

## Setup

1. https://discord.com/developers/applications → New Application → Bot → copy the token.
2. On the Bot page, turn on **Message Content Intent** (needed for triggers, `!aliases`, link auto-archive).
3. Invite with scopes `bot` + `applications.commands` and permissions: View Channels, Send Messages,
   Embed Links, Read Message History, Add Reactions, Use External Emojis.
4. ```bash
   pip install -r requirements.txt
   cp .env.example .env     # fill in DISCORD_TOKEN (+ optional keys)
   python main.py
   ```
   Set `DEV_GUILD_ID` while testing so commands appear instantly (global sync can take up to an hour).
5. In your server run `/config overview`.

Who can configure: anyone with **Manage Server**, plus an optional role set via `/config manager-role`.
Everything else (`/suggest`, `/wishlist add`, `/quote random`...) is open to members.

## Quick start

```
/starboard config channel:#starboard
/song config channel:#music time:18:00 timezone:Africa/Casablanca
/song import-file file:<exportify.csv>        (or /song playlist url:<spotify link>)
/movie config channel:#movies frequency:Weekly weekday:Friday
/movie import-file file:<letterboxd.csv>
/suggestion config channel:#suggestions
/quote config channel:#quotes reactions:<:one:123> <:two:456>   (any emoji; same for /song config reactions:)
/wishlist config channel:#game-alerts
/follow config channel:#game-alerts
```

## Commands

| Feature | Members | Staff |
|---|---|---|
| **Starboard** | just react ⭐ | `/starboard config` (channel, emoji, stars needed, self-star, bots, NSFW, on/off), `/starboard ignore` |
| **Song / Movie of the Day/Week** | `/song list`, `/movie list` | `config` (channel, daily/weekly, time, weekday, timezone, ping role, on/off), `add`, `import-file`, `playlist` (songs), `remove`, `clear`, `post`, `reset-cycle` |
| **Quotes** | right-click message → Apps → *Save as quote*, `/quote add/random/get/search/browse/delete` | `/quote config` (who can save, log channel, public confirmations) |
| **Suggestions** | `/suggest`, 👍/👎 buttons, `/suggestion view/list/delete` | `/suggestion status` (pending/accepted/rejected/implemented + response), `/suggestion config` |
| **Wishlist & sales** | `/wishlist add/remove/list` | `/wishlist config` (channel, DM/channel/both, default min discount, region, interval) |
| **Release/update alerts** | `/follow add/remove/list` | `/follow config` (channel, delivery, "major update" keywords, interval) |
| **Steam lookup** | `/steam link/unlink/profile/playing/recent/library` | `/steam config` |
| **Triggers** | `/trigger list` | `/trigger add/edit/remove/toggle/test/config` |
| **Link archive** | `/link add/search/browse/random/categories/edit/remove`, right-click → *Archive link(s)* | `/link config` (auto-archive channels, title fetching) |
| **Aliases** | `/alias run <name>` or `!name` in chat, `/alias list` | `/alias add/edit/remove/config` (prefix on/off/change) |
| **Overview** | | `/config overview`, `/config manager-role`, `/config reset <feature>` |
| **Debug / testing** | | `/debug new-day` (fire the Song/Movie post now, as if the schedule hit), `/debug sale` (pretend a wishlisted game went on sale and send the real alert), `/debug status` |

Placeholders in trigger responses and aliases: `{user} {mention} {channel} {server}` (aliases also `{args}`).
Put ` || ` between several trigger responses to pick one at random.

## Notes and limits you should know about

- **Spotify (important):** since Feb 2026, Spotify Development Mode apps can only read playlist items
  for playlists owned/collaborated on by the authorising account, require Premium, and cap at 5 users.
  To use `/song playlist`, create a Spotify app, add `http://127.0.0.1:8888/callback` as a Redirect URI in its
  settings, put the client ID/secret in `.env`, run `python scripts/spotify_login.py` once logged in as the
  playlist owner, and put the printed refresh token in `.env`. Without that, use `/song import-file`
  with an [Exportify](https://exportify.net) CSV; it needs no Spotify API access at all.
- **Starboard** forwards on the *first* star (default threshold 1), never forwards the same message twice,
  and keeps the star counter on the forwarded post updated. It never deletes forwarded posts.
- **Movie posters/summaries** need a free `TMDB_API_KEY`; without it the movie is still posted (title/year/link).
- **Steam profile lookups** need a free `STEAM_API_KEY`. Private profiles show only what Steam exposes.
  Wishlist prices, release and update alerts use Steam's keyless store endpoints.
- **Free game alerts** exist in `cogs/freegames.py` but are not loaded. Uncomment `cogs.freegames` in `main.py` to bring them back.
- **Starboard media**: links are re-posted so GIFs/videos/YouTube unfurl again, and attachments are re-uploaded so
  videos play on the board (files bigger than the server's upload limit fall back to a link). The bot needs **Attach Files** in the starboard channel.
- **Reactions**: `/quote config reactions:` and `/song config reactions:` (also `/movie config`) take any emoji, including custom
  ones from servers the bot is in. Custom emoji look like `<:name:id>`: type `\:name:` in Discord and send it to see the id.
- **Wishlists are the bot's own lists**, not synced from Steam's wishlist (Steam doesn't offer a reliable API for that).
- **Scheduler**: posts are claimed before sending so they never double-post; if the bot was offline at post time
  it still posts up to 3 hours late, then skips that period.
- Data lives in `data/bot.db` (SQLite). Back that file up.

## Test

`python tests/smoke_test.py` loads every cog, validates the command tree against Discord's limits, and
tests scheduling, import parsing, matching rules, wishlist/follow logic and the SSRF guard. No network or token needed.
