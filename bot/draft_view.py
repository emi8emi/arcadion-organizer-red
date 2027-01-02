"""Looking at a day's draft in Discord before approving it: 👀 See the draft, ✅ Approve and 📎 Files, under "Draft
ready", in the host's result DM, and behind `/draft view`.

Organizers of the run's server can use them, and the bot's host (also in DMs). Everything is read from the database, so
it also works for an imported draft. The solver's own `reason` for a player can mention dislikes, which are
confidential: the screen and the files word the reason with no_party.short_text instead.
"""
import io
import json
import re

import discord

from . import confirmations as cf
from . import no_party
from .config import ROLES, role_label
from .db import parse_iso
from .services import checkpoint_name, day_label, et_clock, server_setting
from .solver_io import build_signups, fingerprint

PAGE = 1800                                         # characters per message, below Discord's 2000


def _what(run, day):
    return f"**{run['name']}** · {day_label(day)}"


def _draft_parties(ctx, run, day):
    """[(slot row, party row, [member rows])] of the day's draft, in time order."""
    return [(slot, party, members) for slot in ctx.db.slots_on(run["id"], day)
            for party, members in cf.slot_parties(ctx.db, slot["id"], ("draft",))]


def _slot_notes(ctx, run, day):
    return [(n["ref"], n["text"]) for n in ctx.db.draft_notes(run["id"]) if n["kind"] == "slot" and n["ref"][:10] == day]


def _signups(ctx, run, day):
    from .handlers import export_role_helpers
    return build_signups(ctx.db, run, ctx.cfg, day, ctx.now(), export_role_helpers(ctx, run, day))[0]


def problem(ctx, run, day):
    """Why there is no draft to look at, or None."""
    from .handlers import _cancelled
    if run is None or ctx.db.run_day(run["id"], day) is None:
        return "That event or day is gone."
    if _cancelled(ctx, run, day):
        return _cancelled(ctx, run, day)
    drafts, approved = ctx.db.day_party_counts(run["id"], day)
    if approved and not drafts:
        return f"{_what(run, day)} is already approved. `/party dashboard` shows its parties."
    if not drafts and not ctx.db.no_party_rows(run["id"], day) and not _slot_notes(ctx, run, day):
        return f"{_what(run, day)} has no draft right now."
    return None


# ---------------------------------------------------------------- the screen

def _member_line(ctx, m, player, target, checkpoints):
    if player is None:                              # not in the signups any more (an open day was exported early)
        row = ctx.db.get_player(m["discord_id"])
        return f"{role_label(m['role'])}: {row['display_name'] if row else m['discord_id']} · ⚠ no longer signed up"
    note = ""
    if m["is_helper"]:
        note = " · helper"
    elif m["placed_down"]:
        note = " · placed below their prog"
    elif target is not None and target > player["prog"]:
        note = " · placed above their prog"
    return f"{role_label(m['role'])}: {player['name']} ({checkpoint_name(checkpoints, player['prog'])}){note}"


def pages(ctx, run, day):
    """The draft as message texts: every party with its target and members, who has no party, times without one."""
    parties, checkpoints = _draft_parties(ctx, run, day), ctx.db.checkpoints(run["fight_id"])
    players = {p["id"]: p for p in _signups(ctx, run, day)["players"]} if parties else {}
    order, blocks = {r: i for i, r in enumerate(ROLES)}, []
    for slot, party, members in parties:
        lines = [f"**{et_clock(parse_iso(slot['start_utc']))} · Party {party['party_index'] + 1}** · "
                 f"target {checkpoint_name(checkpoints, party['target_idx'])}"]
        lines += [_member_line(ctx, m, players.get(m["discord_id"]), party["target_idx"], checkpoints)
                  for m in sorted(members, key=lambda m: (order[m["role"]], m["discord_id"]))]
        blocks.append("\n".join(lines))
    left = no_party.organizer_lines(ctx.db, run["id"], day, limit=1000)
    if left:
        blocks += _split(["**No party:**", *left])
    starts = {s["slot_key"]: parse_iso(s["start_utc"]) for s in ctx.db.slots_on(run["id"], day)}
    empty = [f"• {et_clock(starts[key])}" + (f": {text}" if text else "")
             for key, text in _slot_notes(ctx, run, day) if key in starts]
    if empty:
        blocks += _split(["**Times that didn't fill:**", *empty])

    head = f"{_what(run, day)} · {len(parties)} part{'y' if len(parties) == 1 else 'ies'}"
    out, cur = [], ""
    for block in blocks:
        if cur and len(cur) + len(block) + 2 > PAGE:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + block
    out.append(cur)
    return [f"{head}{f' · page {i} of {len(out)}' if len(out) > 1 else ''}\n\n{text}"[:1990]
            for i, text in enumerate(out, 1)]


def _split(lines):
    """A long list as blocks that each fit on a page."""
    out, cur = [], ""
    for line in lines:
        line = line[:500]
        if cur and len(cur) + len(line) + 1 > PAGE:
            out.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    return [*out, cur]


class DraftPages(discord.ui.View):
    """The private screen: ◀ ▶ when there are several pages, then Approve and Files."""
    def __init__(self, texts, run_id, day, can_approve):
        super().__init__(timeout=900)
        self.texts, self.at = texts, 0
        self.back, self.next = TurnButton("◀", -1), TurnButton("▶", 1)
        if len(texts) > 1:
            self.add_item(self.back)
            self.add_item(self.next)
        for item in buttons(run_id, day, (("approve",) if can_approve else ()) + ("files",)).children:
            self.add_item(item)
        self.turn(0)

    def turn(self, step):
        self.at = min(max(self.at + step, 0), len(self.texts) - 1)
        self.back.disabled, self.next.disabled = self.at == 0, self.at == len(self.texts) - 1


class TurnButton(discord.ui.Button):
    def __init__(self, emoji, step):
        super().__init__(emoji=emoji, style=discord.ButtonStyle.secondary)
        self.step = step

    async def callback(self, interaction):
        self.view.turn(self.step)
        await interaction.response.edit_message(content=self.view.texts[self.view.at], view=self.view)


async def show(ctx, interaction, run, day):
    from .handlers import say
    await interaction.response.defer(ephemeral=True, thinking=True)
    why = problem(ctx, run, day)
    if why:
        return await say(interaction, why)
    texts = pages(ctx, run, day)
    await say(interaction, texts[0], view=DraftPages(texts, run["id"], day, bool(_draft_parties(ctx, run, day))))


# ---------------------------------------------------------------- the files

def draft_file(ctx, run, day, signups):
    """The stored draft in the solver's format, for edit_draft.html and `/draft import`."""
    names, by_idx = {p["id"]: p for p in signups["players"]}, signups["fight"]["checkpoints"]
    target_name = {c["index"]: f"{c['phase']} {c['name']}" for c in by_idx}
    return {
        "version": 1,
        "input_fingerprint": fingerprint(signups),
        "parties": [{"slot": slot["slot_key"], "party": party["party_index"],
                     "target": {"index": party["target_idx"], "name": target_name.get(party["target_idx"], "")},
                     "members": [{"player": m["discord_id"], "name": names.get(m["discord_id"], {}).get("name", ""),
                                  "role": m["role"], "helper": bool(m["is_helper"]),
                                  "placed_down": bool(m["placed_down"]), "distance": m["distance"]}
                                 for m in members]}
                    for slot, party, members in _draft_parties(ctx, run, day)],
        "unfilled_slots": [{"slot": key, "reason": text} for key, text in _slot_notes(ctx, run, day)],
        "unmatched_players": [{"player": r["discord_id"], "reason": no_party.short_text(r),
                               "why": {"code": r["code"], "roles": [x for x in r["roles"].split(",") if x]}}
                              for r in ctx.db.no_party_rows(run["id"], day)],
    }


async def files(ctx, interaction, run, day):
    from .handlers import say, slug
    await interaction.response.defer(ephemeral=True, thinking=True)
    why = problem(ctx, run, day)
    if why:
        return await say(interaction, why)
    signups = _signups(ctx, run, day)
    draft, name = draft_file(ctx, run, day, signups), f"{slug(run['name'])}-{day}"
    text = f"{_what(run, day)}: the signups and the draft. To change it by hand, edit the draft and `/draft import` it."
    known = {p["id"] for p in signups["players"]}
    if any(m["player"] not in known for pa in draft["parties"] for m in pa["members"]):
        text += "\n⚠ Signups changed since this draft was made, so some of its players aren't in the signups file."
    await say(interaction, text, files=[discord.File(io.BytesIO(json.dumps(data, indent=1).encode()), f"{name}-{kind}.json")
                                        for kind, data in (("signups", signups), ("draft", draft))])


# ---------------------------------------------------------------- approving

async def ask_approve(ctx, interaction, run, day):
    parties = [] if problem(ctx, run, day) else _draft_parties(ctx, run, day)
    if not parties:
        return await interaction.response.send_message(
            problem(ctx, run, day) or f"{_what(run, day)} has no parties to approve.", ephemeral=True)
    channel_id, n = server_setting(ctx, run["guild_id"], "parties_channel_id"), len(parties)
    does = (f"I'll post {n} part{'y' if n == 1 else 'ies'} in <#{channel_id}> and ping the players." if channel_id else
            "No parties channel is set, so nothing gets posted. Players see their party in `/myschedule`.")
    await interaction.response.send_message(f"Approve {_what(run, day)}? {does}", ephemeral=True,
                                            view=ApproveView(ctx, run["id"], day, {p["id"] for _, p, _ in parties}))


class ApproveView(discord.ui.View):
    """Are you sure? `party_ids`: the draft that was asked about, so a newer one is never approved unseen."""
    def __init__(self, ctx, run_id, day, party_ids):
        super().__init__(timeout=300)
        self.ctx, self.run_id, self.day, self.party_ids = ctx, run_id, day, party_ids

    @discord.ui.button(label="Yes, approve", emoji="✅", style=discord.ButtonStyle.success)
    async def yes(self, interaction, _):
        from .handlers import approve_day
        run = self.ctx.db.run(self.run_id)
        why = problem(self.ctx, run, self.day)
        if why is None and {p["id"] for _, p, _ in _draft_parties(self.ctx, run, self.day)} != self.party_ids:
            why = "The draft changed in the meantime. Have another look at it first."
        if why is None and not allowed(self.ctx, interaction, run):
            why = NOT_ALLOWED
        await interaction.response.edit_message(content=why or f"Approving {_what(run, self.day)}…", view=None)
        if why is None:
            await approve_day(self.ctx, interaction, run, self.day)

    @discord.ui.button(label="Not yet", style=discord.ButtonStyle.secondary)
    async def no(self, interaction, _):
        await interaction.response.edit_message(content="Nothing was approved.", view=None)


# ---------------------------------------------------------------- the buttons

NOT_ALLOWED = "Only organizers can use this."
LABELS = {"view": ("See the draft", "👀", discord.ButtonStyle.primary),
          "approve": ("Approve", "✅", discord.ButtonStyle.success),
          "files": ("Files", "📎", discord.ButtonStyle.secondary)}
ACTIONS = {"view": show, "approve": ask_approve, "files": files}


def allowed(ctx, interaction, run):
    """The bot's host anywhere, or an organizer inside the run's own server."""
    from .handlers import is_organizer
    from .solver_run import host_id
    return str(interaction.user.id) == host_id(ctx) or (
        run is not None and str(interaction.guild_id) == str(run["guild_id"]) and is_organizer(ctx, interaction.user))


def buttons(run_id, day, actions=("view", "approve", "files")):
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(DraftButton(action, run_id, day))
    return view


class DraftButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"draft:(?P<action>view|approve|files):(?P<run>\d+):(?P<day>\d{4}-\d\d-\d\d)"):
    def __init__(self, action, run_id, day):
        label, emoji, style = LABELS[action]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style,
                                           custom_id=f"draft:{action}:{run_id}:{day}"))
        self.action, self.run_id, self.day = action, int(run_id), day

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match, /):
        return cls(match["action"], match["run"], match["day"])

    async def callback(self, interaction):
        await press(interaction.client.ctx, interaction, self.action, self.run_id, self.day)


async def press(ctx, interaction, action, run_id, day):
    run = ctx.db.run(run_id)
    if not allowed(ctx, interaction, run):
        return await interaction.response.send_message(NOT_ALLOWED, ephemeral=True)
    await ACTIONS[action](ctx, interaction, run, day)
