# A richer opening announcement, and the real start and end of a party

Status: approved by Emi on 2026-12-07 (answers in the session). This is a short design; the builder's calls are marked.

## Why

- The opening announcement is plain text and "looks pretty bland".
- The automatic end of a party assumes the lockout started at the slot's start. Parties often start late or run over,
  so the auto-close timer, the rating window and the FFLogs lookup window are off. Emi wants each party to store the
  times that are known:
  - when it should have ended naturally (the slot's end);
  - when it ended through the "started" timer;
  - one corrected real end.

  With these, finding the party's logs in FFLogs is a lot more accurate.

## Announcement

- **An embed card.** It holds:
  - the title "**<run>** — signups are open!";
  - the organizer's message;
  - one field per day: "closes <F>" and "(<R>)";
  - "➜ Sign up with /availability".

  The role ping stays in the message content, so it still notifies.
- **A lyric footer from luneby (PyPI `luneby`).**
  - **Source:** one per server, set with `/settings set lyrics:<playlist URL or artist name>` and removed with
    `/settings clear`.
  - **Snippet:** at most 2 lines, without the artist or song title (Emi). It is skipped when no source is set, when nothing usable is
    found, or when luneby takes longer than 3 s. The announcement is never blocked by it.
  - **Pools:** each server uses the pool `<guild>:<sha1(source)[:8]>`. Changing the source starts a fresh pool, so
    nothing has to be removed from luneby.
  - **Cache:** luneby's cache is `data/luneby.db` (config `lyrics_cache`), on a `botdata` volume in Docker.
    *Builder's call:* each server's source is registered again in the background at startup, so a lost cache refills
    itself.
- **Approaches considered.** Styled text was offered; Emi picked the embed card. Per-event and bot-wide lyric sources
  were also offered; Emi picked one source per server.

## Party times (migration 0022)

- **New columns:**
  - `parties.started_utc`: set by the 🎮 **We started** button;
  - `parties.finished_utc`: set by the 🏁 **We actually finished** button;
  - `parties.scheduled_end_utc`: the slot's end, written when the party ends (the natural end);
  - `guild_settings.lyrics_source`.
- **The timer end:** `ended_utc` with `ended_by = 'auto'` when the party was started.
- **🎮 We started.**
  - **Who:** party members or organizers, once.
  - **When:** from 30 minutes before the slot's start until its end.
  - **Effect:** the automatic end becomes `started_utc` + the slot's length, even past the scheduled end. The rating
    prompt, the rating window and thread cleanup all follow that end.
- **🏁 We actually finished.**
  - **When it shows:** only after a party ended automatically.
  - **Who:** party members or organizers, once.
  - **Deadline:** refused when pressed more than 1 hour after the automatic end (Emi).
  - **Effect:**
    - it sets `finished_utc`;
    - play time becomes the real end minus the real start (`started_utc`, else the slot's start);
    - the FFLogs lookup window becomes [real start − margin, real end + margin], and queued lookups for that party are
      widened.
- **The "Party ended" button** (ending early) is unchanged.
- **Approaches considered.** For a late start, capping the automatic end at the scheduled slot end was offered; Emi
  picked start + length. Letting players pick a time for the real end was offered; Emi picked "press when finished".
