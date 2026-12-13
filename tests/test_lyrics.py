"""Lyrics in the opening announcement (luneby, one source per server via /settings set lyrics)."""
import asyncio
from types import SimpleNamespace

from bot import handlers, lyrics, openings
from conftest import organizer, run_async
from test_events import channels, created  # noqa: F401  (fixture)


class FakeLyrics:
    """Stands in for luneby: a pool per (server, source); `slow` makes a snippet take too long."""

    def __init__(self, slow=False, missing=()):
        self.pools, self.slow, self.missing = {}, slow, set(missing)

    async def register(self, pool, source):
        if source in self.missing:
            raise lyrics.LyricsError(f"I couldn't find {source}")
        self.pools[pool] = source
        return 12

    async def snippet(self, pool):
        if self.slow:
            await asyncio.sleep(1)
        if pool not in self.pools:
            return None
        return SimpleNamespace(text="we're running out of time\nso hold on", credit=lambda: "— Artist, Title")


def set_lyrics(ctx, source):
    it = organizer()
    it.guild = SimpleNamespace(me=None)
    run_async(handlers.settings_set(ctx, it, lyrics=source))
    return it


def test_setting_a_source_registers_it_and_shows_it(ctx):
    ctx.lyrics = FakeLyrics()
    it = set_lyrics(ctx, "Linkin Park")
    assert "Saved" in it.text and "Linkin Park" in it.text
    assert ctx.db.guild_lyrics(100) == "Linkin Park"
    assert list(ctx.lyrics.pools) == [lyrics.pool_of(100, "Linkin Park")]


def test_a_source_luneby_cannot_find_is_not_saved(ctx):
    ctx.lyrics = FakeLyrics(missing={"Nobody At All"})
    it = set_lyrics(ctx, "Nobody At All")
    assert "couldn't find" in it.text and ctx.db.guild_lyrics(100) is None


def test_the_announcement_has_a_lyric_footer(ctx, channels):
    ctx.lyrics = FakeLyrics()
    set_lyrics(ctx, "https://open.spotify.com/playlist/abc")
    created(ctx, announce={"channel_id": "11"})
    run_async(handlers.run_open(ctx, organizer(), "uwu week 1"))
    dates, card = channels[11].sent[0]["embeds"]
    assert dates.footer.text is None and card.footer.text == "♪ we're running out of time\nso hold on"


def test_a_slow_lyric_is_skipped_not_waited_for(ctx, channels):
    ctx.lyrics = FakeLyrics(slow=True)
    ctx.cfg["lyrics_timeout_seconds"] = 0.05
    set_lyrics(ctx, "Linkin Park")
    created(ctx, announce={"channel_id": "11"})
    it = organizer()
    run_async(handlers.run_open(ctx, it, "uwu week 1"))
    assert "Announced" in it.text and channels[11].sent[0]["embeds"][-1].footer.text is None


def test_without_luneby_settings_say_so(ctx):
    ctx.lyrics = None
    it = set_lyrics(ctx, "Linkin Park")
    assert "lyrics are not available" in it.text and ctx.db.guild_lyrics(100) is None


def test_clearing_the_source(ctx):
    ctx.lyrics = FakeLyrics()
    set_lyrics(ctx, "Linkin Park")
    it = organizer()
    run_async(handlers.settings_clear(ctx, it, "lyrics_source"))
    assert ctx.db.guild_lyrics(100) is None


def test_startup_registers_every_servers_source_again(ctx):
    ctx.db.set_guild_lyrics(100, "Linkin Park")
    ctx.db.set_guild_lyrics(200, "https://www.youtube.com/playlist?list=x")
    ctx.lyrics = FakeLyrics()
    assert run_async(lyrics.register_all(ctx)) == 2
    assert set(ctx.lyrics.pools) == {lyrics.pool_of(100, "Linkin Park"),
                                      lyrics.pool_of(200, "https://www.youtube.com/playlist?list=x")}


def test_an_artist_name_on_a_luneby_without_artists_is_refused_clearly(monkeypatch):
    lyr = lyrics.Lyrics("unused.db")
    added = []

    async def add_playlist(url, pool):
        added.append(url)
        return 3

    async def fake():
        return SimpleNamespace(add_playlist=add_playlist)                 # luneby 0.1.0: playlists only
    monkeypatch.setattr(lyr, "_luneby", fake)
    try:
        run_async(lyr.register("p", "Linkin Park"))
        assert False, "an artist name should be refused"
    except lyrics.LyricsError as e:
        assert "playlist URL" in str(e)
    assert run_async(lyr.register("p", "https://www.youtube.com/playlist?list=x")) == 3


def test_registering_prefetches_the_lyrics_in_the_background(monkeypatch):
    lyr = lyrics.Lyrics("unused.db")
    warmed = []

    async def add_playlist(url, pool):
        return 3

    async def warm_up(pool):
        warmed.append(pool)

    async def fake():
        return SimpleNamespace(add_playlist=add_playlist, warm_up=warm_up)
    monkeypatch.setattr(lyr, "_luneby", fake)

    async def go():
        await lyr.register("p", "https://www.youtube.com/playlist?list=x")
        await asyncio.sleep(0)                                           # the prefetch runs after the reply
        return warmed
    assert run_async(go()) == ["p"]
