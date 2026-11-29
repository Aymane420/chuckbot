"""Offline smoke test: python tests/smoke_test.py   (no Discord connection needed)"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
import discord  # noqa: E402

import main as botmain  # noqa: E402
from cogs import follows, freegames, rotation, triggers, wishlist  # noqa: E402
from db import Database  # noqa: E402
from services import spotify, steam, web  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def walk(cmds, depth=0):
    for c in cmds:
        yield c, depth
        if isinstance(c, discord.app_commands.Group):
            yield from walk(c.commands, depth + 1)


async def test_load_all():
    bot = botmain.Bot()
    tmp = tempfile.mkdtemp()
    bot.db = Database(Path(tmp) / "t.db")
    await bot.db.connect()
    bot.session = aiohttp.ClientSession()
    for ext in botmain.EXTENSIONS:
        await bot.load_extension(ext)
    check("all extensions load", len(bot.extensions) == len(botmain.EXTENSIONS))

    top = {c.name: c for c in bot.tree.get_commands()}
    for name in ["config", "starboard", "song", "movie", "quote", "suggestion", "suggest", "wishlist", "follow", "steam", "trigger", "link", "alias", "debug"]:
        check(f"/{name} registered", name in top)
    ctx = {c.name for c in bot.tree.get_commands(type=discord.AppCommandType.message)}
    check("context menus registered", {"Save as quote", "Archive link(s)"} <= ctx, str(ctx))

    total = sum(1 for _ in walk(bot.tree.get_commands()))
    print(f"     ({total} commands/groups in tree)")
    # Discord limit: 100 global top-level commands, 25 options per command, 25 subcommands per group
    for c, _ in walk(bot.tree.get_commands()):
        if isinstance(c, discord.app_commands.Command):
            check(f"/{c.qualified_name} <=25 options", len(c.parameters) <= 25)
            check(f"/{c.qualified_name} has description", bool(c.description) and c.description != "…")
    payload = [c.to_dict(bot.tree) for c in bot.tree.get_commands()]
    check("tree serialises", len(payload) > 0)
    sub_counts_ok = all(len(p.get("options", [])) <= 25 for p in payload)
    check("<=25 subcommands per group", sub_counts_ok)

    # every gated command has the staff check
    cfgs = [c for c, _ in walk(bot.tree.get_commands()) if getattr(c, "name", "") == "config" and isinstance(c, discord.app_commands.Command)]
    check("every feature has a config command", len(cfgs) >= 10, str(len(cfgs)))
    check("config commands are staff-gated", all(len(c.checks) >= 1 for c in cfgs))

    # DB layer
    n1 = await bot.db.insert_numbered("quotes", 1, {"content": "a", "author_name": "x"})
    n2 = await bot.db.insert_numbered("quotes", 1, {"content": "b", "author_name": "x"})
    n3 = await bot.db.insert_numbered("quotes", 2, {"content": "c", "author_name": "x"})
    check("per-guild numbering", (n1, n2, n3) == (1, 2, 1), str((n1, n2, n3)))
    s1 = await bot.db.insert_numbered("pool_items", 1, {"title": "t"}, scope={"kind": "song"})
    m1 = await bot.db.insert_numbered("pool_items", 1, {"title": "t"}, scope={"kind": "movie"})
    check("numbering scoped by kind", (s1, m1) == (1, 1))
    await bot.db.set(1, "k", True)
    check("bool setting", await bot.db.get_bool(1, "k") is True)
    await bot.db.set(1, "k", None)
    check("setting delete", await bot.db.get(1, "k") is None)
    await bot.db.set_json(1, "j", [1, 2])
    check("json setting", await bot.db.get_json(1, "j") == [1, 2])
    await bot.db.set(1, "song_channel", 5)
    await bot.db.set(1, "starboard_channel", 6)
    removed = await bot.db.reset_prefix(1, "song_")
    check("reset_prefix only touches that feature", removed == 1 and await bot.db.get_int(1, "starboard_channel") == 6)

    # rotation pick: no repeats until cycle completes
    cog = bot.get_cog("Rotation")
    await bot.db.execute("DELETE FROM pool_items")
    await cog.add_items(7, "song", [{"title": f"s{i}", "subtitle": "a", "url": None, "meta": {}} for i in range(5)], 1)
    seen = []
    for _ in range(5):
        it = await cog.pick(7, "song")
        seen.append(it["id"])
        await bot.db.execute("UPDATE pool_items SET used=1 WHERE id=?", (it["id"],))
        await bot.db.set(7, "song_last_item", it["id"])
    check("pick: 5 distinct before any repeat", len(set(seen)) == 5, str(seen))
    nxt = await cog.pick(7, "song")
    left = await bot.db.fetchone("SELECT COUNT(*) c FROM pool_items WHERE guild_id=7 AND used=0")["c"] if False else (await bot.db.fetchone("SELECT COUNT(*) c FROM pool_items WHERE guild_id=7 AND used=0"))["c"]
    check("pick: new cycle after exhaustion, not same as last", nxt is not None and nxt["id"] != seen[-1] and left == 5)
    added, skipped = await cog.add_items(7, "song", [{"title": "s1", "subtitle": "a", "url": None, "meta": {}}], 1)
    check("duplicate songs are skipped", (added, skipped) == (0, 1))

    await bot.session.close()
    await bot.db.close()


def test_pure():
    # --- import parsing
    exportify = 'Track URI,Track Name,Album Name,Artist Name(s),Release Date\nspotify:track:abc123,Blinding Lights,After Hours,The Weeknd,2020\nspotify:track:def456,"Hello, World",X,"A;B",2021\n'
    items = rotation.parse_import_text("song", exportify)
    check("exportify csv parsed", len(items) == 2 and items[0]["title"] == "Blinding Lights" and items[0]["subtitle"] == "The Weeknd")
    check("exportify uri -> url", items[0]["url"] == "https://open.spotify.com/track/abc123", str(items[0]["url"]))
    check("exportify quoted comma + multi artist", items[1]["title"] == "Hello, World" and items[1]["subtitle"] == "A, B")
    lb = "Date,Name,Year,Letterboxd URI\n2020-01-01,Parasite,2019,https://boxd.it/abc\n2020-01-02,Heat,1995,https://boxd.it/def\n"
    movies = rotation.parse_import_text("movie", lb)
    check("letterboxd csv parsed", [m["title"] for m in movies] == ["Parasite", "Heat"] and movies[0]["meta"]["year"] == 2019)
    plain = rotation.parse_import_text("movie", "Alien (1979)\nThe Thing, 1982\nNo Year\n# comment\n\n")
    check("plain movie list", [(m["title"], m["meta"].get("year")) for m in plain] == [("Alien", 1979), ("The Thing", 1982), ("No Year", None)], str(plain))
    songs = rotation.parse_import_text("song", "Daft Punk - One More Time\nhttps://open.spotify.com/track/xyz\n")
    check("plain song list", songs[0]["subtitle"] == "Daft Punk" and songs[0]["title"] == "One More Time" and songs[1]["meta"].get("needs_lookup"))
    check("empty import", rotation.parse_import_text("song", "  \n") == [])

    # --- scheduling
    tz = "Africa/Casablanca"
    cfg = {"tz": tz, "time": "18:30", "freq": "daily", "weekday": 0}
    mk = lambda *a: datetime(*a, tzinfo=ZoneInfo(tz))
    check("due: before time", rotation.due_period(cfg, mk(2026, 11, 28, 18, 29)) is None)
    check("due: at time", rotation.due_period(cfg, mk(2026, 11, 28, 18, 30)) == "2026-11-28")
    check("due: catch-up window", rotation.due_period(cfg, mk(2026, 11, 28, 20, 0)) == "2026-11-28")
    check("due: after window", rotation.due_period(cfg, mk(2026, 11, 28, 22, 0)) is None)
    wk = {**cfg, "freq": "weekly", "weekday": 5}  # Saturday; 2026-11-28 is a Saturday
    check("weekly: right day", rotation.due_period(wk, mk(2026, 11, 28, 18, 31)) is not None)
    check("weekly: wrong day", rotation.due_period({**wk, "weekday": 2}, mk(2026, 11, 28, 18, 31)) is None)
    # UTC instant converts to the configured zone
    utc_now = datetime(2026, 11, 28, 17, 45, tzinfo=ZoneInfo("UTC"))
    check("due: tz conversion", rotation.due_period({**cfg, "tz": "Asia/Tokyo", "time": "02:30"}, utc_now) == "2026-11-29")
    nr = rotation.next_run(cfg, mk(2026, 11, 28, 19, 0))
    check("next_run rolls to tomorrow", nr.day == 29 and nr.hour == 18 and nr.minute == 30)
    nrw = rotation.next_run({**cfg, "freq": "weekly", "weekday": 0}, mk(2026, 11, 28, 19, 0))
    check("next_run weekly -> Monday", nrw.weekday() == 0 and nrw.day == 30)

    # --- triggers
    m = triggers.matches
    check("trigger contains", m("contains", "gg", "that was GG man"))
    check("trigger word (positive)", m("word", "cat", "my cat is here"))
    check("trigger word (no substring)", not m("word", "cat", "category"))
    check("trigger exact", m("exact", "hi", " Hi ") and not m("exact", "hi", "hi there"))
    check("trigger starts", m("starts", "good", "Good morning") and not m("starts", "good", "not good"))
    check("trigger empty phrase never fires", not m("contains", "", "anything"))
    check("trigger regex chars are literal", m("word", "c++", "i love c++ a lot"))
    check("random response pick", triggers.pick_response("a || b || c") in {"a", "b", "c"} and triggers.pick_response("solo") == "solo")

    # --- wishlist rules
    row = lambda md=None, mp=None: {"min_discount": md, "max_price": mp}
    p = lambda d, f: {"discount_percent": d, "final": f}
    check("wishlist default: any sale", wishlist.is_hit(row(), p(10, 1000), 1) and not wishlist.is_hit(row(), p(0, 1000), 1))
    check("wishlist min_discount", wishlist.is_hit(row(md=50), p(60, 500), 1) and not wishlist.is_hit(row(md=50), p(30, 500), 1))
    check("wishlist max_price (even w/o sale)", wishlist.is_hit(row(mp=10), p(0, 999), 1) and not wishlist.is_hit(row(mp=10), p(0, 1500), 1))

    # --- follows
    c = follows.classify_transition
    check("follow: unreleased -> released", c("unreleased", "released", True, False) == "released")
    check("follow: unreleased -> EA only if wanted", c("unreleased", "early_access", True, True) == "early_access" and c("unreleased", "early_access", True, False) is None)
    check("follow: EA -> full release", c("early_access", "released", True, True) == "full_release")
    check("follow: no change", c("released", "released", True, True) is None)
    kw = ["update", "patch", "dlc"]
    check("major: keyword", follows.is_major({"title": "Big DLC announced"}, kw) and not follows.is_major({"title": "Weekend sale", "tags": []}, kw))
    check("major: patchnotes tag", follows.is_major({"title": "x", "tags": ["patchnotes"]}, kw))

    # --- freegames
    check("platform mapping", freegames.platform_key("PC, Steam") == "steam" and freegames.platform_key("Epic Games Store, PC") == "epic" and freegames.platform_key("DRM-Free, PC") == "other")

    # --- steam/spotify parsing
    check("steam input: profile url", steam.parse_steam_input("https://steamcommunity.com/profiles/76561198000000000/") == ("id", "76561198000000000"))
    check("steam input: vanity url", steam.parse_steam_input("https://steamcommunity.com/id/gaben") == ("vanity", "gaben"))
    check("steam input: raw id / vanity", steam.parse_steam_input("76561198000000000")[0] == "id" and steam.parse_steam_input("gaben") == ("vanity", "gaben"))
    check("spotify playlist id parse", spotify.parse_playlist_id("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc") == "37i9dQZF1DXcBWIGoYBM5M" and spotify.parse_playlist_id("junk") is None)
    check("spotify uri -> url", spotify.uri_to_url("spotify:track:abc") == "https://open.spotify.com/track/abc")
    st = steam.state_from_details
    check("steam state", st({"release_date": {"coming_soon": True}}) == "unreleased" and st({"release_date": {"coming_soon": False}, "genres": [{"id": "70"}]}) == "early_access" and st({"release_date": {}}) == "released")

    # --- web title extraction
    check("title: og preferred", web.extract_title('<title>Plain</title><meta property="og:title" content="OG &amp; Co">') == "OG & Co")
    check("title: fallback", web.extract_title("<html><title>\n  Hello  World </title>") == "Hello World")


async def test_ssrf_guard():
    check("SSRF: loopback blocked", not await web.is_public_host("127.0.0.1"))
    check("SSRF: private blocked", not await web.is_public_host("192.168.1.1") and not await web.is_public_host("10.0.0.5"))
    check("SSRF: metadata IP blocked", not await web.is_public_host("169.254.169.254"))
    check("SSRF: bad host blocked", not await web.is_public_host("this-host-does-not-exist.invalid"))


class FakeMsg:
    def __init__(self, **kw):
        self.kw, self.reactions, self.id, self.jump_url = kw, [], 99, "http://jump"

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)


class FakeChannel:
    id, mention = 111, "<#111>"

    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        m = FakeMsg(**kw)
        self.sent.append(m)
        return m


class FakeGuild:
    id, name, filesize_limit = 42, "TestGuild", 8 * 1024 * 1024

    def __init__(self, ch):
        self.ch = ch

    def get_channel_or_thread(self, i):
        return self.ch if i == self.ch.id else None

    def get_member(self, i):
        return None


class FakeResponse:
    def __init__(self):
        self.args = None

    async def send_message(self, *a, **kw):
        self.args = (a, kw)


class FakeInteraction:
    def __init__(self, guild):
        self.guild, self.guild_id, self.response = guild, guild.id, FakeResponse()
        self.original = FakeMsg()

    async def original_response(self):
        return self.original


async def test_new_features():
    from types import SimpleNamespace

    import utils
    from cogs import starboard
    from services import steam as steam_svc

    # ---- emoji parsing
    class B:
        def get_emoji(self, i):
            return object() if i == 1576617844408324298 else None

    emojis, problems = utils.parse_emojis(B(), "<:bluebruh:1576617844408324298> ⭐ hello <:ghost:5>")
    check("parse_emojis keeps valid custom + unicode", emojis == ["<:bluebruh:1576617844408324298>", "⭐"], str(emojis))
    check("parse_emojis flags unknown custom + words", len(problems) == 2, str(problems))

    # ---- starboard media helpers
    gif = [SimpleNamespace(url="https://tenor.com/view/x", type="gifv"), SimpleNamespace(url=None, type="rich")]
    urls = starboard.media_urls("lol https://tenor.com/view/x", gif)
    check("starboard: gif link re-posted once", urls == ["https://tenor.com/view/x"], str(urls))
    check("starboard: link stripped from text", starboard.strip_urls("lol https://tenor.com/view/x", urls) == "lol")
    check("starboard: suppressed preview respected", starboard.media_urls("<https://a.com/x>", []) == [])
    check("starboard: video-only message", starboard.media_urls("https://youtu.be/abc", [SimpleNamespace(url="https://youtu.be/abc", type="video")]) == ["https://youtu.be/abc"])

    bot = botmain.Bot()
    bot.db = Database(Path(tempfile.mkdtemp()) / "n.db")
    await bot.db.connect()
    bot.session = aiohttp.ClientSession()
    for ext in botmain.EXTENSIONS:
        await bot.load_extension(ext)
    ch = FakeChannel()
    guild = FakeGuild(ch)
    db = bot.db
    check("free games not loaded", "cogs.freegames" not in bot.extensions)

    # ---- forced scheduled post (song) + reactions
    rot = bot.get_cog("Rotation")
    await db.set(42, "song_channel", 111)
    await db.set_json(42, "song_reactions", ["<:steamhappy:1>", "<:steambored:2>"])
    await rot.add_items(42, "song", [{"title": "T", "subtitle": "A", "url": None, "meta": {}}], 1)
    check("scheduled run respects 'disabled'", await rot.run_scheduled(guild, "song") == "disabled")
    result = await rot.run_scheduled(guild, "song", force=True)
    check("forced run posts", result.startswith("posted") and len(ch.sent) == 1, result)
    check("song post gets reactions in order", ch.sent[0].reactions == ["<:steamhappy:1>", "<:steambored:2>"], str(ch.sent[0].reactions))
    used = (await db.fetchone("SELECT used FROM pool_items WHERE guild_id=42 AND kind='song'"))["used"]
    check("forced run counts towards the cycle", used == 1)
    check("forced run, no channel set", await rot.run_scheduled(guild, "movie", force=True) == "no channel is set")
    await db.set(42, "movie_channel", 111)
    check("forced run, empty pool", "pool is empty" in await rot.run_scheduled(guild, "movie", force=True))

    # ---- fake sale
    async def fake_prices(session, appids, cc="us"):
        return {a: {"initial": 2000, "final": 2000, "currency": "USD", "discount_percent": 0} for a in appids}

    steam_svc.app_prices = fake_prices
    await db.execute("INSERT INTO wishlists (guild_id,user_id,appid,name,min_discount) VALUES (42,1,440,'TF2',NULL)")
    await db.execute("INSERT INTO wishlists (guild_id,user_id,appid,name,min_discount) VALUES (42,2,440,'TF2',70)")
    await db.set(42, "wishlist_channel", 111)
    await db.set(42, "wishlist_mode", "channel")
    wl = bot.get_cog("Wishlist")
    ch.sent.clear()
    res = await wl.simulate_sale(guild, 440, 50)
    check("fake sale: rules applied per user", res and res["wishlisted"] == 2 and res["matched"] == 1, str(res))
    content = ch.sent[-1].kw["content"]
    check("fake sale: pings only matching user", "<@1>" in content and "<@2>" not in content, content)
    res = await wl.simulate_sale(guild, 440, 80)
    check("fake sale: bigger discount reaches both", res["matched"] == 2)
    ch.sent.clear()
    res = await wl.simulate_sale(guild, 440, 50, only_user=2)
    check("fake sale: only_me", res["sent"] == 1 and "<@2>" in ch.sent[-1].kw["content"] and "<@1>" not in ch.sent[-1].kw["content"])
    check("fake sale: unknown game", await wl.simulate_sale(guild, 999, 50) is None)

    # ---- quotes publish
    quotes = bot.get_cog("Quotes")
    await db.insert_numbered("quotes", 42, {"content": "hi", "author_name": "x", "saved_by_name": "y"})
    row = await db.fetchone("SELECT * FROM quotes WHERE guild_id=42")
    await db.set(42, "quotes_log_channel", 111)
    await db.set_json(42, "quotes_reactions", ["<:bluebruh:1>", "<:omgblue:2>", "<:lmfoblue:3>"])
    ch.sent.clear()
    inter = FakeInteraction(guild)
    await quotes._publish(inter, row)
    check("quote posted to quotes channel", len(ch.sent) == 1 and ch.sent[0].kw["embed"] is not None)
    check("quote gets 3 reactions in order", ch.sent[0].reactions == ["<:bluebruh:1>", "<:omgblue:2>", "<:lmfoblue:3>"], str(ch.sent[0].reactions))
    check("saver gets a private confirmation", inter.response.args[1]["ephemeral"] is True)
    await db.set(42, "quotes_log_channel", None)
    ch.sent.clear()
    inter = FakeInteraction(guild)
    await quotes._publish(inter, row)
    check("no quotes channel: shown publicly + reacted", inter.response.args[1]["ephemeral"] is False and len(inter.original.reactions) == 3 and not ch.sent)

    # ---- built-in default reactions (work with no setup) and turning them off
    check("default quote reactions", await utils.get_reactions(db, 777, "quotes") == utils.DEFAULT_REACTIONS["quotes"] and len(utils.DEFAULT_REACTIONS["quotes"]) == 3)
    check("default song reactions", await utils.get_reactions(db, 777, "song") == utils.DEFAULT_REACTIONS["song"] and len(utils.DEFAULT_REACTIONS["song"]) == 2)
    check("no default movie reactions", await utils.get_reactions(db, 777, "movie") == [])
    await db.set_json(777, "quotes_reactions", [])
    check("reactions can be turned off", await utils.get_reactions(db, 777, "quotes") == [])
    await db.set_json(777, "quotes_reactions", ["⭐"])
    check("custom reactions override defaults", await utils.get_reactions(db, 777, "quotes") == ["⭐"])

    # ---- reaction failures are reported, not swallowed
    class DenyMsg(FakeMsg):
        async def add_reaction(self, emoji):
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")

    class MissingMsg(FakeMsg):
        async def add_reaction(self, emoji):
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Emoji")

    p1 = await utils.add_reactions(DenyMsg(), ["⭐"])
    p2 = await utils.add_reactions(MissingMsg(), ["<:x:1>"])
    check("missing permission is reported", bool(p1) and "Add Reactions" in p1, str(p1))
    check("unknown emoji is reported", bool(p2) and "doesn't exist" in p2, str(p2))
    check("success returns None", await utils.add_reactions(FakeMsg(), ["⭐"]) is None)

    # ---- starboard: GIF link goes in its own message so Discord unfurls it
    from datetime import timezone

    sb = bot.get_cog("Starboard")
    msg = SimpleNamespace(
        content="lol https://tenor.com/view/x",
        embeds=[SimpleNamespace(url="https://tenor.com/view/x", type="gifv")],
        attachments=[],
        author=SimpleNamespace(display_name="Bob", display_avatar=SimpleNamespace(url="http://a/b.png")),
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        jump_url="http://jump",
    )
    ch.sent.clear()
    first = await sb._forward(guild, ch, SimpleNamespace(mention="<#5>"), msg, "⭐", 1)
    check("starboard: two messages for a GIF post", len(ch.sent) == 2 and first is ch.sent[0], str(len(ch.sent)))
    check("starboard: first message is the embed card, no link in it", "embeds" in ch.sent[0].kw and "tenor" not in ch.sent[0].kw["content"])
    check("starboard: second message is just the link (so it unfurls)", ch.sent[1].kw["content"] == "https://tenor.com/view/x" and "embeds" not in ch.sent[1].kw)
    plain = SimpleNamespace(**{**msg.__dict__, "content": "just text", "embeds": []})
    ch.sent.clear()
    await sb._forward(guild, ch, SimpleNamespace(mention="<#5>"), plain, "⭐", 1)
    check("starboard: plain text stays one message", len(ch.sent) == 1)

    await bot.session.close()
    await bot.db.close()


if __name__ == "__main__":
    os.environ.setdefault("SYNC_COMMANDS", "0")
    test_pure()
    asyncio.run(test_ssrf_guard())
    asyncio.run(test_load_all())
    asyncio.run(test_new_features())
    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("ALL PASSED")
