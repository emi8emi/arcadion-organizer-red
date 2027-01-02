"""Looking at a day's draft in Discord before approving it: 👀 See the draft, ✅ Approve and 📎 Files, under "Draft
ready", in the host's result DM, and behind `/draft view`.

Organizers of the run's server can use them, and the bot's host (also in DMs). Everything is read from the database, so
it also works for an imported draft. The solver's own `reason` for a player can mention dislikes, which are
confidential: the screen and the files word the reason with no_party.short_text instead.

Below the parties the screen lists the almost-full ones the solver suggests (`draft_almost_full`), with a dropdown that
adds them to the draft. Players hear nothing before Approve; the thread then says which seat is still open.
"""
import io
import json
import re

import discord

from . import confirmations as cf
from . import no_party
from . import pairs as made
from .config import ROLES, role_label
from .paged_select import PagedSelect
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
    if not (drafts or ctx.db.no_party_rows(run["id"], day) or _slot_notes(ctx, run, day) or ctx.db.almost_full(run["id"], day)):
        return f"{_what(run, day)} has no draft right now."
    return None


# ---------------------------------------------------------------- the screen

def _member(ctx, m, player, target, checkpoints, mates):
    """(role, name, prog, note) of one seat. `mates`: who the organizers paired them with, in this party."""
    role = role_label(m["role"])
    if player is None:                              # not in the signups any more (an open day was exported early)
        row = ctx.db.get_player(m["discord_id"])
        return role, row["display_name"] if row else m["discord_id"], "", "⚠ no longer signed up"
    note = ("helper" if m["is_helper"] else "placed below their prog" if m["placed_down"] else
            "placed above their prog" if target is not None and target > player["prog"] else "")
    if mates:
        note += f"{' · ' if note else ''}🔗 with {', '.join(mates)}"
    return role, player["name"], checkpoint_name(checkpoints, player["prog"]), note


def _apart(ctx, run, day):
    """['Totty + Sheila'] the organizers' pairs that share no party of the draft. Never why: it can be a dislike."""
    parties = [{m["discord_id"] for m in members} for _, _, members in _draft_parties(ctx, run, day)]
    return [f"{ctx.db.player_display_name(p['a_id'])} + {ctx.db.player_display_name(p['b_id'])}"
            for p in made.counting(ctx, run, day) if not any({p["a_id"], p["b_id"]} <= ids for ids in parties)]


def _suggested(ctx, run, day):
    """[(draft_almost_full row, [members like party_members rows], [open roles])]"""
    return [(a, [{**m, "is_helper": m["helper"]} for m in json.loads(a["members"])], a["open_roles"].split(","))
            for a in ctx.db.almost_full(run["id"], day)]


def _lacking(ctx, members):
    return no_party.open_roles(ctx.cfg["party"], [m["role"] for m in members])


def _seats(ctx, members, lacking):
    """'7 of 8, needs a caster', '' for a full party."""
    return f"{len(members)} of {sum(ctx.cfg['party'].values())}, needs {no_party.needs_text(lacking)}" if lacking else ""


def content(ctx, run, day, signups=None):
    """(parties, almost-full ones, who has no party, times without one): twice [(title, details, [member tuples])],
    then [line], [line]."""
    drafts, short = _draft_parties(ctx, run, day), _suggested(ctx, run, day)
    checkpoints = ctx.db.checkpoints(run["fight_id"])
    signups = signups or (_signups(ctx, run, day) if drafts or short else {"players": []})
    players, order = {p["id"]: p for p in signups["players"]}, {r: i for i, r in enumerate(ROLES)}

    paired = [(p["a_id"], p["b_id"]) for p in made.counting(ctx, run, day)]

    def mates(did, ids):
        return [players[o]["name"] for p in paired if did in p for o in p if o != did and o in ids and o in players]

    def entry(start, title, target, members, lacking):
        ids = {m["discord_id"] for m in members}
        seats = _seats(ctx, members, lacking)
        return (et_clock(parse_iso(start)) + title,
                f"target {checkpoint_name(checkpoints, target)}" + (f" · {seats}" if seats else ""),
                [_member(ctx, m, players.get(m["discord_id"]), target, checkpoints, mates(m["discord_id"], ids))
                 for m in sorted(members, key=lambda m: (order[m["role"]], m["discord_id"]))])
    parties = [entry(slot["start_utc"], f" · Party {party['party_index'] + 1}", party["target_idx"], members,
                     _lacking(ctx, members)) for slot, party, members in drafts]
    almost = [entry(a["start_utc"], "", a["target_idx"], members, lacking) for a, members, lacking in short]
    starts = {s["slot_key"]: parse_iso(s["start_utc"]) for s in ctx.db.slots_on(run["id"], day)}
    empty = [f"• {et_clock(starts[key])}" + (f": {text}" if text else "")
             for key, text in _slot_notes(ctx, run, day) if key in starts]
    return parties, almost, no_party.organizer_lines(ctx.db, run["id"], day, limit=1000), empty


def pages(ctx, run, day):
    """The draft as message texts: every party with its target and members, who has no party, times without one."""
    parties, almost, left, empty = content(ctx, run, day)
    blocks = ["\n".join([f"**{title}** · {details}",
                         *(f"{role}: {name}" + (f" ({prog})" if prog else "") + (f" · {note}" if note else "")
                           for role, name, prog, note in members)]) for title, details, members in parties + almost]
    if almost:
        blocks[len(parties)] = "**Almost full, not in the draft yet:**\n" + blocks[len(parties)]
    apart = _apart(ctx, run, day)
    if apart:
        blocks += _split(["**🔗 Pairs that couldn't be seated together:**", *(f"• {x}" for x in apart)])
    if left:
        blocks += _split(["**No party:**", *left])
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
    def __init__(self, ctx, run, day):
        super().__init__(timeout=900)
        self.ctx, self.run_id, self.day, self.at = ctx, run["id"], day, 0
        self.texts = pages(ctx, run, day)
        short, can_approve = _suggested(ctx, run, day), bool(_draft_parties(ctx, run, day))
        self.back, self.next = TurnButton("◀", -1), TurnButton("▶", 1)
        if len(self.texts) > 1:
            self.add_item(self.back)
            self.add_item(self.next)
        if short:
            self.add_item(AddSelect(ctx, run, short))
        for item in buttons(run["id"], day, (("approve",) if can_approve else ()) + ("files",)).children:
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


class AddSelect(PagedSelect):
    """Picked almost-full parties go into the draft."""
    def __init__(self, ctx, run, short):
        checkpoints = ctx.db.checkpoints(run["fight_id"])
        options = [discord.SelectOption(
            label=f"{et_clock(parse_iso(a['start_utc']))} · {checkpoint_name(checkpoints, a['target_idx'])}"[:100],
            description=_seats(ctx, members, lacking)[:100], value=str(a["id"])) for a, members, lacking in short]
        super().__init__(options, self.add, placeholder="➕ Add an almost-full party to the draft", multi=True)

    async def add(self, interaction):
        if not self.picked:                          # everything unticked: nothing to add
            return await interaction.response.defer()
        v = self.view
        ctx, run = v.ctx, v.ctx.db.run(v.run_id)
        why = problem(ctx, run, v.day) or (None if allowed(ctx, interaction, run) else NOT_ALLOWED)
        if why:
            return await interaction.response.edit_message(content=why, view=None)
        n = ctx.db.add_almost_full(run["id"], v.day, self.picked)
        fresh = DraftPages(ctx, run, v.day)
        note = (f"➕ Added {n} part{'y' if n == 1 else 'ies'} to the draft." if n else
                "Someone already added that, or there is a newer draft. This is how it looks now.")
        await interaction.response.edit_message(content=f"{note}\n{fresh.texts[0]}", view=fresh)


async def show(ctx, interaction, run, day):
    from .handlers import say
    await interaction.response.defer(ephemeral=True, thinking=True)
    why = problem(ctx, run, day)
    if why:
        return await say(interaction, why)
    view = DraftPages(ctx, run, day)
    await say(interaction, view.texts[0], view=view)


# ---------------------------------------------------------------- the files

def draft_file(ctx, run, day, signups):
    """The stored draft in the solver's format, for edit_draft.html and `/draft import`. Parties with an open seat are
    under `almost_full`, also the ones already added: an import only takes full ones as parties."""
    names, by_idx = {p["id"]: p for p in signups["players"]}, signups["fight"]["checkpoints"]
    target_name = {c["index"]: f"{c['phase']} {c['name']}" for c in by_idx}

    def entry(slot_key, index, target, members):
        return {"slot": slot_key, "party": index, "target": {"index": target, "name": target_name.get(target, "")},
                "members": [{"player": m["discord_id"], "name": names.get(m["discord_id"], {}).get("name", ""),
                             "role": m["role"], "helper": bool(m["is_helper"]), "placed_down": bool(m["placed_down"]),
                             "distance": m["distance"]} for m in members]}
    full, short = [], []
    for slot, party, members in _draft_parties(ctx, run, day):
        (short if _lacking(ctx, members) else full).append((slot["slot_key"], party["party_index"], party["target_idx"], members))
    short += [(a["slot_key"], None, a["target_idx"], members) for a, members, _ in _suggested(ctx, run, day)]
    return {
        "version": 1,
        "input_fingerprint": fingerprint(signups),
        "parties": [entry(*pa) for pa in full],
        "almost_full": [{**entry(key, n, target, members), "open_roles": _lacking(ctx, members)}
                        for n, (key, _, target, members) in enumerate(short)],
        "unfilled_slots": [{"slot": key, "reason": text} for key, text in _slot_notes(ctx, run, day)],
        "unmatched_players": [{"player": r["discord_id"], "reason": no_party.short_text(r),
                               "why": {"code": r["code"], "roles": [x for x in r["roles"].split(",") if x]}}
                              for r in ctx.db.no_party_rows(run["id"], day)],
    }


def text_file(ctx, run, day, signups):
    """The whole draft as plain text, which Discord previews in the chat: easier to read and search than pages."""
    parties, almost, left, empty = content(ctx, run, day, signups)
    seats = [m for _, _, members in parties + almost for m in members]
    role_w, name_w, prog_w = (max((len(m[i]) for m in seats), default=0) + 2 for i in range(3))
    out = [f"{run['name']} · {day_label(day)} · {len(parties)} part{'y' if len(parties) == 1 else 'ies'} · "
           f"{len(left)} without one"]
    for n, (title, details, members) in enumerate(parties + almost):
        if n == len(parties):
            out += ["", f"ALMOST FULL, NOT IN THE DRAFT YET ({len(almost)})"]
        out += ["", f"{title} · {details}"]
        out += [f"  {role:<{role_w}}{name:<{name_w}}{prog:<{prog_w}}{note}".rstrip() for role, name, prog, note in members]
    for head, lines in (("PAIRS NOT SEATED TOGETHER", _apart(ctx, run, day)), (f"NO PARTY ({len(left)})", left), ("TIMES THAT DIDN'T FILL", empty)):
        if lines:
            out += ["", head, *(f"  {line.removeprefix('• ')}" for line in lines)]
    return "\n".join(out) + "\n"


async def files(ctx, interaction, run, day):
    from .handlers import say, slug
    await interaction.response.defer(ephemeral=True, thinking=True)
    why = problem(ctx, run, day)
    if why:
        return await say(interaction, why)
    signups = _signups(ctx, run, day)
    draft, name = draft_file(ctx, run, day, signups), f"{slug(run['name'])}-{day}"
    text = f"{_what(run, day)}: `draft.txt` is for reading. To change the draft by hand, edit `draft.json` and `/draft import` it."
    known = {p["id"] for p in signups["players"]}
    if any(m["player"] not in known for pa in draft["parties"] for m in pa["members"]):
        text += "\n⚠ Signups changed since this draft was made, so some of its players aren't in the signups file."
    made = (("draft.txt", text_file(ctx, run, day, signups)), ("draft.json", json.dumps(draft, indent=1)),
            ("signups.json", json.dumps(signups, indent=1)))
    await say(interaction, text, files=[discord.File(io.BytesIO(body.encode()), f"{name}-{kind}") for kind, body in made])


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
        # answer Discord first: from the checks to the approval nothing waits, so nobody can change the draft in between
        await interaction.response.edit_message(content="Approving…", view=None)
        run = self.ctx.db.run(self.run_id)
        why = problem(self.ctx, run, self.day)
        if why is None and {p["id"] for _, p, _ in _draft_parties(self.ctx, run, self.day)} != self.party_ids:
            why = "The draft changed in the meantime. Have another look at it first."
        if why is None and not allowed(self.ctx, interaction, run):
            why = NOT_ALLOWED
        if why:
            return await interaction.edit_original_response(content=why)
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
