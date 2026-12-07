"""Song-lyric flavor for the opening announcement, from luneby (PyPI `luneby`).

Each server has at most one source, set with /settings set lyrics: a Spotify/YouTube playlist URL or an artist name.
Its songs live in the luneby pool `<guild>:<hash of the source>`, so changing the source starts a fresh pool. A
snippet that is missing or slow is skipped: the announcement never waits for it.

`ctx.lyrics` is a `Lyrics` (or None when luneby is not installed); tests put a fake with the same two methods there.
"""
import asyncio
import hashlib
import logging

log = logging.getLogger("raidbot")


class LyricsError(Exception):
    """A source luneby cannot use (unknown artist, unsupported or private playlist)."""


def pool_of(guild_id, source):
    return f"{guild_id}:{hashlib.sha1(source.encode()).hexdigest()[:8]}"


def is_url(source):
    return source.startswith(("http://", "https://"))


class Lyrics:
    """The bot's luneby, opened on first use (its SQLite cache at `path`)."""

    def __init__(self, path):
        self.path, self._lun, self._warming = path, None, set()

    @staticmethod
    def available():
        try:
            import luneby  # noqa: F401
            return True
        except ImportError:
            return False

    async def _luneby(self):
        if self._lun is None:
            from pathlib import Path
            from luneby import Luneby
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._lun = Luneby(self.path)
            await self._lun.open()
        return self._lun

    async def register(self, pool, source):
        """Add the source's songs to the pool. Returns the track count; raises LyricsError when it can't be used."""
        lun = await self._luneby()
        if not is_url(source) and not hasattr(lun, "add_artist"):          # luneby 0.1.0: playlists only
            raise LyricsError("artist names need a newer luneby; use a Spotify or YouTube playlist URL for now")
        try:
            if is_url(source):
                n = await lun.add_playlist(source, pool=pool)
            else:
                n = await lun.add_artist(source, pool=pool)
        except Exception as e:                       # luneby's own errors, and network errors from its lookups
            raise LyricsError(f"I couldn't find {source} ({e})") from e
        self._warm(lun, pool)
        return n

    def _warm(self, lun, pool):
        """Fetch every song's lyrics in the background, so the first announcement has a lyric in time and luneby
        has more than one song to pick from (it prefers songs it already has)."""
        async def run():
            try:
                await lun.warm_up(pool)
            except Exception:
                log.warning("prefetching lyrics for pool %s failed", pool, exc_info=True)
        task = asyncio.get_running_loop().create_task(run())
        self._warming.add(task)                      # keep a reference until it is done
        task.add_done_callback(self._warming.discard)

    async def snippet(self, pool):
        return await (await self._luneby()).snippet(pool=pool)

    async def close(self):
        for task in list(self._warming):
            task.cancel()
        if self._lun is not None:
            await self._lun.close()
            self._lun = None


async def register(ctx, guild_id, source):
    """Check and register a server's source (for /settings set). Returns the track count; raises LyricsError."""
    if ctx.lyrics is None:
        raise LyricsError("lyrics are not available on this bot (the luneby package is not installed)")
    try:
        return await asyncio.wait_for(ctx.lyrics.register(pool_of(guild_id, source), source),
                                      ctx.cfg.get("lyrics_register_seconds", 60))
    except asyncio.TimeoutError:
        raise LyricsError(f"looking up {source} took too long; try again in a moment") from None


async def footer(ctx, guild_id):
    """'♪ lines' (no artist or title) for the server's announcement, or None (no source, nothing found, or too slow)."""
    source = ctx.db.guild_lyrics(guild_id)
    if not source or ctx.lyrics is None:
        return None
    try:
        snip = await asyncio.wait_for(ctx.lyrics.snippet(pool_of(guild_id, source)),
                                      ctx.cfg.get("lyrics_timeout_seconds", 3))
    except Exception:
        log.info("no lyric for the announcement in server %s", guild_id, exc_info=True)
        return None
    if snip is None:
        return None
    return f"♪ {snip.text}"[:2048]


async def register_all(ctx):
    """At start-up: register every server's source again, so a lost luneby cache refills. Returns how many worked."""
    if ctx.lyrics is None:
        return 0
    done = 0
    for guild_id, source in ctx.db.all_guild_lyrics():
        try:
            await ctx.lyrics.register(pool_of(guild_id, source), source)
            done += 1
        except Exception:
            log.warning("could not register the lyrics source of server %s", guild_id, exc_info=True)
    return done
