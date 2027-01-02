"""🔗 Pairs in /run hub: organizers say which two players should be in one party, before the solver runs.

A pair belongs to one event and counts on every day both signed up for, unless it names days. The solver tries hard to
seat the two together (its README, `pairs`) but never drops a party for it, and ignores the pair when either disliked
the other. Dislikes are confidential, so nothing here or in the draft may say that was why.
Like helper grants, pairs are not frozen at the cutoff: they can be made until the solver runs.
"""
import discord

from . import handlers
from .config import role_label
from .db import split_roles
from .paged_select import PagedSelect
from .services import clip_message, day_label

PAGE = 25                                            # players per page when adding
SHOWN = 10                                           # pairs per page


# ---------------------------------------------------------------- reading

def on_day(pair, day):
    return not pair["days"] or day in pair["days"].split(",")


def signed_up(ctx, run):
    """{discord id: {"name", "days": {day: {"roles", "prog", "slots"}}}} of everyone with a tick."""
    out = {}
    for r in ctx.db.tick_rows(run["id"]):
        day = r["slot_key"][:10]
        who = out.setdefault(r["discord_id"], {"name": r["display_name"], "days": {}})
        who["days"].setdefault(day, {"roles": set(split_roles(r["roles"])), "prog": r["prog_index"],
                                     "slots": set()})["slots"].add(r["slot_key"])
    return out


def counting(ctx, run, day):
    """The pairs the solver gets for a day: both signed up for it."""
    people = signed_up(ctx, run)
    return [p for p in ctx.db.pairs(run["id"]) if on_day(p, day)
            and all(day in people.get(p[x], {"days": {}})["days"] for x in ("a_id", "b_id"))]


def problem(ctx, run, people, a, b, day, prog=True):
    """Why these two cannot share a party on a day they both signed up for, or ''. `prog=False` skips the check that
    reads each player's limits."""
    x, y = people[a]["days"][day], people[b]["days"][day]
    for did, who in ((a, x), (b, y)):
        if not who["roles"] or who["prog"] is None:
            return f"{_name(people, did)} has no roles or prog yet"
    if not x["slots"] & y["slots"]:
        return "no time in common"
    if not any(r != s or ctx.cfg["party"].get(r, 0) > 1 for r in x["roles"] for s in y["roles"]):
        return "they only play the same role"
    if prog:
        helpers = ctx.db.helper_ids(run["fight_id"], run["guild_id"]) | handlers.role_helper_ids(ctx, run)
        low = [0 if did in helpers else who["prog"] - ctx.db.get_limits(run["id"], did, ctx.cfg)["drop_checkpoints"]
               for did, who in ((a, x), (b, y))]
        if max(low) > min(x["prog"], y["prog"]):
            return "their progs are too far apart"
    return ""


def _name(people, did):
    return discord.utils.escape_markdown(people[did]["name"])


def pair_line(ctx, run, people, pair):
    """'Totty + Sheila · Mon 02 Nov, Tue 03 Nov · ⚠ no time in common on Tue 03 Nov'"""
    a, b = pair["a_id"], pair["b_id"]
    names = [_name(people, d) if d in people else discord.utils.escape_markdown(ctx.db.player_display_name(d) or d)
             for d in (a, b)]
    gone = [n for n, d in zip(names, (a, b)) if d not in people]
    days = [d["day"] for d in ctx.db.run_days(run["id"]) if on_day(pair, d["day"])]
    both = [d for d in days if not gone and d in people[a]["days"] and d in people[b]["days"]]
    parts = [f"**{names[0]}** + **{names[1]}**"]
    if gone:
        parts.append(f"⚠ {' and '.join(gone)} {'is' if len(gone) == 1 else 'are'} not signed up")
    elif not both:
        parts.append("⚠ no day in common")
    else:
        parts.append(", ".join(day_label(d) for d in both))
        parts += [f"⚠ {why} on {day_label(d)}" for d in both if (why := problem(ctx, run, people, a, b, d))]
    return " · ".join(parts)


def late_days(ctx, run, days):
    """What a change means for days that are already past the solver."""
    out = []
    for d in ctx.db.run_days(run["id"]):
        if d["day"] not in days or d["cancelled_utc"]:
            continue
        drafts, approved = ctx.db.day_party_counts(run["id"], d["day"])
        if approved:
            out.append(f"ℹ {day_label(d['day'])} is already approved, so this changes nothing there.")
        elif drafts or d["exported_utc"]:
            out.append(f"⚠ {day_label(d['day'])} already went to the solver. Use `/draft export` and solve it again for this to count.")
    return out


def days_of(ctx, run, pairs):
    return {d["day"] for d in ctx.db.run_days(run["id"]) if any(on_day(p, d["day"]) for p in pairs)}


# ---------------------------------------------------------------- the screens

class _Page(discord.ui.View):
    def __init__(self, ctx, run_id, user_id):
        super().__init__(timeout=900)
        self.ctx, self.run_id, self.user_id = ctx, run_id, user_id

    @property
    def run(self):
        return self.ctx.db.run(self.run_id)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id or not handlers.is_organizer(self.ctx, interaction.user):
            await interaction.response.send_message("This panel belongs to the organizer who opened it.", ephemeral=True)
            return False
        if self.run is None:
            await interaction.response.edit_message(content="This event no longer exists.", view=None)
            return False
        return True

    async def go(self, interaction, page):
        self.stop()
        await interaction.response.edit_message(content=page.text(), view=page)

    def button(self, label, callback, row, style=discord.ButtonStyle.secondary, disabled=False):
        b = discord.ui.Button(label=label, row=row, style=style, disabled=disabled)
        b.callback = callback
        self.add_item(b)


class PairsView(_Page):
    """The event's pairs, each with its days and what stands in its way."""
    def __init__(self, ctx, run_id, user_id, notice="", at=0):
        super().__init__(ctx, run_id, user_id)
        self.notice, self.pairs, self.remove = notice, ctx.db.pairs(run_id), None
        self.last = max(len(self.pairs) - 1, 0) // SHOWN
        self.at = min(max(at, 0), self.last)
        shown = self.pairs[self.at * SHOWN:(self.at + 1) * SHOWN]
        people = signed_up(ctx, self.run)
        self.lines = [pair_line(ctx, self.run, people, p) for p in shown]
        if shown:
            name = lambda d: people[d]["name"] if d in people else ctx.db.player_display_name(d) or d      # noqa: E731
            self.remove = discord.ui.Select(placeholder="Remove a pair", row=0, options=[
                discord.SelectOption(label=f"{name(p['a_id'])} + {name(p['b_id'])}"[:100], value=str(p["id"])) for p in shown])
            self.remove.callback = self.removed
            self.add_item(self.remove)
        self.button("➕ Add a pair", self.add, 1, discord.ButtonStyle.primary)
        self.button("Clear all pairs", self.clear, 1, discord.ButtonStyle.danger, disabled=not self.pairs)
        if self.last:
            self.button("◀", self.earlier, 1, disabled=self.at == 0)
            self.button("▶", self.later, 1, disabled=self.at == self.last)

    def text(self):
        pages = f" · page {self.at + 1} of {self.last + 1}" if self.last else ""
        return clip_message("\n".join([
            f"**Pairs** · {self.run['name']}" + (f" · {len(self.pairs)}" if self.pairs else "") + pages,
            *([self.notice] if self.notice else []),
            *(self.lines or ["None yet."]),
            "-# The solver tries hard to seat a pair together, but never drops a party for it."]))

    async def again(self, interaction, notice="", at=None):
        await self.go(interaction, PairsView(self.ctx, self.run_id, self.user_id, notice, self.at if at is None else at))

    async def earlier(self, interaction):
        await self.again(interaction, at=self.at - 1)

    async def later(self, interaction):
        await self.again(interaction, at=self.at + 1)

    async def add(self, interaction):
        await self.go(interaction, AddPairView(self.ctx, self.run_id, self.user_id))

    async def clear(self, interaction):
        await self.go(interaction, ClearPairsView(self.ctx, self.run_id, self.user_id, self.pairs))

    async def removed(self, interaction):
        pair = next(p for p in self.pairs if str(p["id"]) == self.remove.values[0])
        self.ctx.db.remove_pair(self.run_id, pair["id"])
        await self.again(interaction, "\n".join(["✅ Removed.", *late_days(self.ctx, self.run, days_of(self.ctx, self.run, [pair]))]))


class ClearPairsView(_Page):
    """Are you sure? Removes the pairs that were on the screen, not ones another organizer adds meanwhile."""
    def __init__(self, ctx, run_id, user_id, pairs):
        super().__init__(ctx, run_id, user_id)
        self.pairs = pairs
        self.button("Yes, remove them", self.yes, 0, discord.ButtonStyle.danger)
        self.button("Keep them", self.no, 0)

    def text(self):
        n = len(self.pairs)
        return f"Remove {'the only pair' if n == 1 else f'all {n} pairs'} of **{self.run['name']}**? This can't be undone."

    async def yes(self, interaction):
        n = self.ctx.db.remove_pairs(self.run_id, [p["id"] for p in self.pairs])
        late = late_days(self.ctx, self.run, days_of(self.ctx, self.run, self.pairs))
        await self.go(interaction, PairsView(self.ctx, self.run_id, self.user_id,
                                             "\n".join([f"✅ Removed {n} pair{'s' * (n != 1)}.", *late])))

    async def no(self, interaction):
        await self.go(interaction, PairsView(self.ctx, self.run_id, self.user_id))


class AddPairView(_Page):
    """Two steps in one message: the first player, then who with (who fits comes first) and, if wanted, the days."""
    def __init__(self, ctx, run_id, user_id, first=None, days=(), at=0):
        super().__init__(ctx, run_id, user_id)
        run = self.run
        self.people, self.days = signed_up(ctx, run), tuple(days)
        self.first = first if first in self.people else None
        self.run_days = [d["day"] for d in ctx.db.run_days(run_id) if not d["cancelled_utc"]]
        rows = sorted(((self._misfit(run, d), self.people[d]["name"].lower(), d) for d in self.people if d != self.first))
        self.last = max(len(rows) - 1, 0) // PAGE
        self.at = min(max(at, 0), self.last)
        shown = rows[self.at * PAGE:(self.at + 1) * PAGE]
        self.who = self.day_select = None
        if shown:
            span = f" ({self.people[shown[0][2]]['name'][:20]} … {self.people[shown[-1][2]]['name'][:20]})" if self.last else ""
            self.who = discord.ui.Select(placeholder=("Together with" if self.first else "First player") + span, row=0, options=[
                discord.SelectOption(label=self.people[d]["name"][:100], value=d,
                                     description=(f"⚠ {why}" if why else self._about(d))[:100]) for why, _, d in shown])
            self.who.callback = self.picked
            self.add_item(self.who)
        if self.first and len(self.run_days) > 1:
            self.day_select = PagedSelect(
                [discord.SelectOption(label=day_label(d), value=d, default=d in self.days) for d in self.run_days],
                self.days_picked, placeholder="Every day both signed up for", multi=True, row=1)
            self.add_item(self.day_select)
        self.button("← Back", self.back, 2)
        if self.last:
            self.button("◀", self.earlier, 2, disabled=self.at == 0)
            self.button("▶", self.later, 2, disabled=self.at == self.last)

    def _misfit(self, run, did):
        """'' when they can play with the first player on some day, else why not."""
        if self.first is None:
            return ""
        both = [d for d in self.people[did]["days"] if d in self.people[self.first]["days"] and (not self.days or d in self.days)]
        whys = [problem(self.ctx, run, self.people, self.first, did, d, prog=False) for d in sorted(both)]
        return "no day in common" if not both else "" if "" in whys else whys[0]

    def _about(self, did):
        days = self.people[did]["days"]
        roles = sorted({role_label(r) for d in days.values() for r in d["roles"]})
        return f"{', '.join(day_label(d) for d in sorted(days)[:3])} · {', '.join(roles) or 'no roles yet'}"

    def text(self):
        if not self.people:
            return "Nobody signed up yet."
        if self.first is None:
            return "**Add a pair** · pick the first player."
        return (f"**Add a pair** · who should be with **{_name(self.people, self.first)}**?"
                + ("\n-# Only some days? Pick them first." if self.day_select else ""))

    def same(self, **change):
        now = {"first": self.first, "days": self.days, "at": self.at, **change}
        return AddPairView(self.ctx, self.run_id, self.user_id, **now)

    async def back(self, interaction):
        await self.go(interaction, self.same(first=None, days=(), at=0) if self.first
                      else PairsView(self.ctx, self.run_id, self.user_id))

    async def earlier(self, interaction):
        await self.go(interaction, self.same(at=self.at - 1))

    async def later(self, interaction):
        await self.go(interaction, self.same(at=self.at + 1))

    async def days_picked(self, interaction):
        await self.go(interaction, self.same(days=tuple(self.day_select.picked), at=0))

    async def picked(self, interaction):
        who = self.who.values[0]
        if self.first is None:
            return await self.go(interaction, self.same(first=who, at=0))
        days = sorted(self.days) if set(self.days) != set(self.run_days) else []
        self.ctx.db.add_pair(self.run_id, self.first, who, days, interaction.user.id, self.ctx.now())
        pair = sorted((self.first, who))
        at = [[p["a_id"], p["b_id"]] for p in self.ctx.db.pairs(self.run_id)].index(pair) // SHOWN        # show the page it is on
        await self.go(interaction, PairsView(self.ctx, self.run_id, self.user_id, "\n".join(
            ["✅ Saved.", *late_days(self.ctx, self.run, days or self.run_days)]), at))
