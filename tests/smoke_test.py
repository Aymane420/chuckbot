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
    for name in ["config", "starboard", "song", "movie", "quote", "suggestion", "suggest", "wishlist", "freegames", "follow", "steam", "trigger", "link", "alias"]:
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


if __name__ == "__main__":
    os.environ.setdefault("SYNC_COMMANDS", "0")
    test_pure()
    asyncio.run(test_ssrf_guard())
    asyncio.run(test_load_all())
    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("ALL PASSED")
