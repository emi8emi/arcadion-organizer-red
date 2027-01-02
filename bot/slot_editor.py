"""The organizer's slot editor: change the parties of one slot, stage the changes, apply them together.

Opened by "Edit composition" under a party message. It shows every approved party of the slot and the standby pool.
The organizer picks an action, who it is about and what to do (Stage queues it as one operation, see party_edit.py),
looks at the preview and the warnings, and presses Apply: one write, one message per affected player.
"""
import io
import json
import logging
from types import SimpleNamespace

import discord

from .paged_select import chunks
from . import party_edit, support
from .config import ROLES, ROLE_SHORT, role_label
from .db import parse_iso, split_roles
from .parties import REASONS, dumps, name_of, party_json, swap_checks_many
from .services import (et_msg, checkpoint_name, day_label, fflogs_mark, find_channel, role_icons, server_setting,
                       split_for_embeds)

log = logging.getLogger("raidbot")

ACTIONS = {
    "swap": "Swap a player for someone else",
    "move": "Move a player to another party",
    "trade": "Trade two players between parties",
    "remove": "Remove a player",
    "add": "Add a player",
    "role": "Change a player's role",
    "pf_add": "Fill a seat from Party Finder",
    "pf_remove": "Free a Party Finder seat",
    "delete_party": "Delete a party",
}
NEEDS_REASON = ("swap", "remove")
ANYONE = "?"
MORE = "__more__"                                   # the last option of a long list turns its page


def _is_organizer(ctx, user):
    from .handlers import is_organizer
    return is_organizer(ctx, user)


class SlotEditView(discord.ui.View):
    def __init__(self, ctx, slot_id, user_id, guild_id):
        super().__init__(timeout=900)
        self.ctx, self.slot_id, self.user_id, self.guild_id = ctx, slot_id, str(user_id), guild_id
        self.ops, self.notice = [], ""
        self.action, self.subject, self.object = "swap", None, None
        self.reason_code = "no_show"
        self.anyone = None                                  # (discord_id, display name) picked with "Someone else"
        self.f_role, self.f_min, self.f_max, self.f_scope = None, None, None, "slot"   # who the pickers list
        self.f_party = None                                 # only the players of this party (id) in the member lists
        self.role_pick = None                               # role the next swap/add puts the player in (None = automatic)
        self.page, self.pages = 0, 1                        # Discord lists hold 25 options: the button turns pages
        self._plans, self._players = {}, {}                 # per-click caches (see fresh): Discord wants an answer in 3 s
        self.action_select = ActionSelect()
        self.subject_select = SubjectSelect()
        self.object_select = ObjectSelect()
        for item in (self.action_select, self.subject_select, self.object_select, FilterButton(), NewPartyButton(), RoleButton(), FillButton(), ClearButton(),
                     StageButton(), UndoButton(), ApplyButton(), ExportButton(), CloseButton()):
            self.add_item(item)
        self.refresh()

    # ------------------------------------------------------------ state

    def fresh(self):
        """Forget the per-click caches: the next read sees the database as it is now."""
        self._plans, self._players = {}, {}

    def preview(self):
        """The plan of the staged ops, computed once per click and set of ops."""
        key = json.dumps(self.ops, sort_keys=True, default=str)
        if key not in self._plans:
            self._plans[key] = party_edit.plan(self.ctx, self.slot_id, self.ops)
        return self._plans[key]

    def player(self, did):
        """The players row (cached for this click; players() fills the cache for many at once)."""
        if did not in self._players:
            self._players[did] = self.ctx.db.get_player(did, self.fight_id())
        return self._players[did]

    def players(self, ids):
        missing = [d for d in ids if d not in self._players]
        if missing:
            found = self.ctx.db.players_by_ids(missing, self.fight_id())
            self._players.update({d: found.get(d) for d in missing})
        return {d: self._players[d] for d in ids}

    def name(self, did):
        row = self.player(did)
        return row["display_name"] if row and row["display_name"] else str(did)

    def members(self, state, filtered=False):
        """[(party_id, discord_id, role)] of a plan state, in party order. With `filtered`, only those the filters
        let through (party, seat role, prog of the player); whoever is already picked always stays listed."""
        order = {r: i for i, r in enumerate(ROLES)}                  # party order, then seats like the party text
        out = [(pid, did, m["role"]) for pid, st in sorted(state.items(), key=lambda kv: kv[1]["index"])
               for did, m in sorted(st["members"].items(), key=lambda kv: (order[kv[1]["role"]], kv[0]))]
        if not filtered:
            return out
        keep = []
        self.players([did for _, did, _ in out])
        for pid, did, role in out:
            row = self.player(did)
            prog = row["prog_index"] if row else None
            ok = ((self.f_party is None or pid == self.f_party) and (not self.f_role or role == self.f_role)
                  and (self.f_min is None or (prog is not None and prog >= self.f_min))
                  and (self.f_max is None or (prog is not None and prog <= self.f_max)))
            if ok or did in (self.subject, self.object):
                keep.append((pid, did, role))
        return keep

    def standby(self):
        db = self.ctx.db
        taken = {did for st in party_edit.load(self.ctx, self.slot_id).values() for did in st["members"]}
        return [d for d in db.standby_pool(self.slot_id) if d not in taken]

    def run_id(self):
        return self.ctx.db.slot(self.slot_id)["run_id"]

    def fight_id(self):
        """The event's fight: prog is per fight."""
        return self.ctx.db.run(self.run_id())["fight_id"]

    def facts(self, ids):
        """{discord_id: (prog idx or None, roles, FFLogs mark text)} for the text and pickers; two queries for
        the FFLogs part however many players."""
        db = self.ctx.db
        fight = db.run(self.run_id())["fight_id"]
        state, queued = db.fflogs_state_of_players(fight, ids), db.fflogs_checks_queued(fight, ids)
        out = {}
        self.players(ids)
        for d in ids:
            row = self.player(d)
            prog = row["prog_index"] if row else None
            out[d] = (prog, split_roles(row["roles"]) if row and row["roles"] else [],
                      fflogs_mark(prog, state.get(d), queued.get(d)))
        return out

    def target_party(self):
        """The party a swap or add puts someone into (id), or None."""
        state = self.preview().after
        if self.action == "swap" and self.subject:
            return party_of(state, self.subject)
        if self.action == "add" and self.subject and self.subject.isdigit() and int(self.subject) in state:
            return int(self.subject)
        return None

    def flags(self, party_id, ids, role):
        """{discord_id: short warnings ('below target', 'day max')} for seating each as `role`, in a few queries;
        the role itself is shown apart."""
        party = self.ctx.db.party(party_id) if party_id else None
        if party is None or role is None or not ids:
            return {d: [] for d in ids}
        checks = swap_checks_many(self.ctx, party, ids, role)
        return {d: [tag for tag, _ in checks[d] if tag != "not their role"] for d in ids}

    def ranked(self, cands, seat, party_id):
        """Candidates in picker order: who can play the seat first, clean before flagged, each best prog first.
        Returns [(discord_id, prog, roles, flags)]."""
        fl = self.flags(party_id, [d for d, _, _ in cands], seat)
        out = [(d, g, rs, fl[d]) for d, g, rs in cands]
        return sorted(out, key=lambda c: (seat is not None and seat not in c[2], bool(c[3])))   # stable: prog order kept

    async def fill(self, interaction):
        """Stage an Add for every open seat of the picked short party (or of every short party). The seat with the
        fewest candidates goes first; each gets a standby player who can play its role, ranked: no warnings, then
        (when the party has an unmet required support need) someone who counts as support, then at or above the
        party's target, then fewer parties this event, then prog closest to the target. Nothing is applied."""
        await interaction.response.defer()          # many checks: answer Discord within 3 s first
        self.fresh()
        state = self.preview().after
        if self.action == "add" and self.subject and self.subject.isdigit() and int(self.subject) in state:
            targets = [int(self.subject)]
        else:
            targets = [pid for pid, st in sorted(state.items(), key=lambda kv: kv[1]["index"])
                       if party_edit.short_by(self.ctx, st) > 0]
        if not targets:
            return await self.redraw_deferred(interaction, "Every party is full: nothing to fill.")
        db = self.ctx.db
        run = db.run(self.run_id())
        want, done, missing = self.ctx.cfg["party"], [], []
        cands = self.candidates()
        progs = {d: g for d, g, _ in cands}
        busy = {d: len(rows) for d, rows in db.player_parties_many(run["id"], list(progs)).items()}
        helpers = set(db.helper_ids(run["fight_id"], run["guild_id"]))
        needs = {d: n for d, n in db.support_needs(run["fight_id"], run["guild_id"]).items() if n["required"]}
        targets_of = {pid: ((db.party(pid) or {})["target_idx"] or 0) for pid in targets}
        flagged = {}                                        # (party, role) -> {id: warnings}, checked once

        def open_seats():
            st = self.preview().after
            out = []
            for pid in targets:
                have = {r: sum(x == r for x in party_edit.roles_of(st[pid])) for r in ROLES}
                out += [(pid, r) for r in ROLES for _ in range(max(0, want.get(r, 0) - have[r]))]
            return out

        def support_gap(pid):
            """Prog of each member whose required support is not met yet (helpers and higher prog count)."""
            members = self.preview().after[pid]["members"]
            prog = {d: (self.player(d) or {"prog_index": None})["prog_index"] for d in members}
            prog = {d: -1 if g is None else g for d, g in prog.items()}
            return [prog[d] for d, m in members.items() if d in needs and not m["is_helper"]
                    and sum(1 for o, om in members.items() if o != d and (om["is_helper"] or prog[o] > prog[d]))
                    < needs[d]["helpers"]]

        skipped = set()
        while True:
            seated = {d for x in self.preview().after.values() for d in x["members"]}
            seats = [(pid, r) for pid, r in open_seats() if (pid, r) not in skipped]
            if not seats:
                break
            pools = {seat: [c for c in cands if seat[1] in c[2] and c[0] not in seated] for seat in set(seats)}
            pid, role = min(seats, key=lambda seat: len(pools[seat]))         # scarcest seat first (stable order)
            if (pid, role) not in flagged:
                flagged[pid, role] = self.flags(pid, [c[0] for c in cands if role in c[2]], role)
            gap, target = support_gap(pid), targets_of[pid]

            def rank(c):
                d, g = c[0], c[1]
                helps = d in helpers or (g is not None and any(g > need for need in gap))
                return (bool(flagged[pid, role][d]), bool(gap) and not helps, g is None or g < target,
                        busy.get(d, 0), abs((g if g is not None else -99) - target))
            index = self.preview().after[pid]["index"]
            for d, g, rs in sorted(pools[pid, role], key=rank):
                self.ops.append({"op": "add", "party": pid, "player": d, "role": role})
                if self.preview().errors:
                    self.ops.pop()
                    continue
                fl = flagged[pid, role][d]
                done.append(f"<@{d}> as {role_label(role)} (party {index + 1})" + (f" ⚠ {', '.join(fl)}" if fl else ""))
                break
            else:
                missing.append(f"party {index + 1} {role_label(role)}")
                skipped.add((pid, role))
        note = (f"✅ Staged {len(done)} from standby: " + ", ".join(done) + ". Check them, then Apply." if done
                else "Nothing staged.")
        if missing:
            note += f"\n⚠ Still open, nobody on standby can play it: {', '.join(missing)}."
        self.subject = self.object = self.role_pick = None
        await self.redraw_deferred(interaction, note)

    async def redraw_deferred(self, interaction, notice=""):
        """redraw for a click already answered with defer()."""
        self.notice = notice
        self.refresh()
        content, embeds = self.render_parts()
        await interaction.edit_original_response(content=content, embeds=embeds, view=self)

    def seat_role(self):
        """The role a swap or add fills (to list who can play it first), or None."""
        state = self.preview().after
        if self.action == "swap" and self.subject:
            pid = party_of(state, self.subject)
            return state[pid]["members"][self.subject]["role"] if pid else None
        if self.action == "add" and self.subject and self.subject.isdigit() and int(self.subject) in state:
            return self.role_pick or self.open_role(int(self.subject))
        return None

    def candidates(self):
        """Players the pickers offer, after the filters: [(discord_id, prog index or None, roles)], best prog first.
        Scope 'slot' = ticked this slot or on its standby list; 'run' = anyone who signed up for the event."""
        db = self.ctx.db
        ids = self.standby()
        if self.f_scope == "run":
            taken = {did for st in party_edit.load(self.ctx, self.slot_id).values() for did in st["members"]}
            ids = sorted(db.signup_ids(self.run_id()) - taken)
        out = []
        self.players(ids)
        for d in ids:
            row = self.player(d)
            roles = split_roles(row["roles"]) if row and row["roles"] else []
            prog = row["prog_index"] if row else None
            if self.f_role and self.f_role not in roles:
                continue
            if (self.f_min is not None or self.f_max is not None) and prog is None:
                continue
            if self.f_min is not None and prog < self.f_min:
                continue
            if self.f_max is not None and prog > self.f_max:
                continue
            out.append((d, prog, roles))
        out.sort(key=lambda c: (-(c[1] if c[1] is not None else -1), self.name(c[0]).lower()))
        return out

    def filter_text(self):
        bits = []
        if self.f_role:
            bits.append(role_label(self.f_role))
        if self.f_min is not None or self.f_max is not None:
            cps = self.ctx.db.checkpoints(self.ctx.db.run(self.run_id())["fight_id"])
        if self.f_min is not None:
            bits.append(f"prog ≥ {checkpoint_name(cps, self.f_min)}")
        if self.f_max is not None:
            bits.append(f"prog ≤ {checkpoint_name(cps, self.f_max)}")
        if self.f_party is not None:
            st = party_edit.load(self.ctx, self.slot_id).get(self.f_party)
            bits.append(f"Party {st['index'] + 1}" if st else "a deleted party")
        if self.f_scope == "run":
            bits.append("whole event")
        return ", ".join(bits)

    def refresh(self):
        """Rebuild every dropdown for the current action and the staged edits."""
        ctx, db = self.ctx, self.ctx.db
        self.fresh()                                        # after Apply / Delete / New party the slot changed
        plan = self.preview()
        state = plan.after
        label = lambda pid: f"Party {state[pid]['index'] + 1}"                                   # noqa: E731
        name = lambda d: self.name(d)[:40]                                                        # noqa: E731
        a = self.action
        for o in self.action_select.options:
            o.default = o.value == a
        pages = 1
        long_lists = set()

        def paged(options, size=24, key="who"):
            nonlocal pages
            n = max(1, -(-len(options) // size))
            pages = max(pages, n)
            if n > 1:
                long_lists.add(key)
            at = min(self.page, n - 1)
            return options[at * size:(at + 1) * size]

        cps = db.checkpoints(db.run(self.run_id())["fight_id"])
        prog_of = lambda g: checkpoint_name(cps, g) if g is not None else "no prog"               # noqa: E731
        listed = self.members(state, True)
        facts = self.facts([d for _, d, _ in listed] + [d for d, _, _ in self.candidates()])

        def icon(role):
            from .config import ROLE_EMOJI
            e = self.ctx.emojis.get(ROLE_EMOJI.get(role, ""))
            return discord.PartialEmoji.from_str(e) if e else None

        def member_option(p, d, r, chosen):
            prog, _, mark = facts[d]
            return discord.SelectOption(label=f"{label(p)} · {name(d)} · {role_label(r)}"[:100], value=d,
                                        default=d == chosen, emoji=icon(r),
                                        description=(prog_of(prog) + mark)[:100])
        who = paged([member_option(p, d, r, self.subject) for p, d, r in listed])
        if a == "delete_party":
            who = paged([discord.SelectOption(label=f"{label(pid)} · {party_edit.seats(st)} player(s)", value=str(pid),
                                              default=str(pid) == self.subject)
                         for pid, st in sorted(state.items(), key=lambda kv: kv[1]["index"])])
        elif a in ("add", "pf_add"):
            who = paged([discord.SelectOption(label=f"{label(pid)} · short by {party_edit.short_by(ctx, st)}"[:100],
                                              value=str(pid), default=str(pid) == self.subject)
                         for pid, st in sorted(state.items(), key=lambda kv: kv[1]["index"])
                         if party_edit.short_by(ctx, st) > 0])
        elif a == "pf_remove":
            who = paged([discord.SelectOption(label=f"{label(pid)} · {role_label(x['role'])}"
                                              + (f" · {x['name']}" if x.get("name") else ""), value=f"{pid}:{i}",
                                              default=f"{pid}:{i}" == self.subject)
                         for pid, st in state.items() for i, x in enumerate(st["pf"])])
        self._set(self.subject_select, who, {
            "add": "Which party needs someone?", "pf_add": "Which party needs a seat filled?",
            "pf_remove": "Which Party Finder seat?", "delete_party": "Which party?"}.get(a, "Who is this about?"))
        obj, hint, off = [], "Nothing more to pick", False
        if a in ("swap", "add"):
            seat = self.seat_role()
            cands = self.ranked(self.candidates(), seat, self.target_party())
            obj = paged([discord.SelectOption(
                label=f"{name(d)} · {prog_of(g)}"[:100], value=d, default=d == self.object,
                emoji=icon(seat) if seat in rs else None,
                description=((f"⚠ {', '.join(fl)} · " if fl else "")
                             + ("/".join(ROLE_SHORT[r] for r in rs) or "no roles")
                             + (f" · can play {role_label(seat)}" if seat in rs else "") + facts[d][2])[:100])
                for d, g, rs, fl in cands], 22, "obj")
            if self.anyone and self.anyone[0] not in {o.value for o in obj}:     # Discord rejects repeated values
                obj.append(discord.SelectOption(label=f"{self.anyone[1][:90]} (picked)", value=self.anyone[0],
                                                default=self.object == self.anyone[0]))
            obj.append(discord.SelectOption(label="Someone else from the server…", value=ANYONE))
            hint = "Replace with / add whom?" if a == "swap" else "Who joins?"
        elif a == "move":
            obj = paged([discord.SelectOption(label=f"{label(pid)}"[:100], value=str(pid), default=str(pid) == self.object)
                         for pid in state if not self.subject or pid != party_of(state, self.subject)])
            hint = "Move to which party?"
        elif a == "trade":
            mine = party_of(state, self.subject)
            obj = paged([member_option(p, d, r, self.object) for p, d, r in listed if p != mine])
            hint = "Trade with whom?"
        elif a in ("role", "pf_add"):
            obj = [discord.SelectOption(label=role_label(r), value=r, default=r == self.object) for r in ROLES]
            hint = "Which role?"
        else:
            off = True
        self._set(self.object_select, obj, hint, disabled=off)
        self.pages = pages
        self.page = min(self.page, pages - 1)
        for key, select in (("who", self.subject_select), ("obj", self.object_select)):
            if key in long_lists and not select.disabled:
                select.options.append(discord.SelectOption(label=f"More… (page {self.page + 1}/{pages})", value=MORE))
        clear = next(c for c in self.children if isinstance(c, ClearButton))
        clear.disabled = not self.ops

    @staticmethod
    def _set(select, options, placeholder, disabled=False):
        select.placeholder = placeholder
        select.options = options or [discord.SelectOption(label="Nothing to pick", value="-")]
        select.disabled = disabled or not options

    # ------------------------------------------------------------ text

    def render(self):
        """The whole editor text (render_parts splits it for Discord)."""
        ctx, db = self.ctx, self.ctx.db
        plan = self.preview()
        slot = db.slot(self.slot_id)
        run = db.run(slot["run_id"])
        cps = db.checkpoints(run["fight_id"])
        prog_of = lambda g: checkpoint_name(cps, g) if g is not None else "no prog"               # noqa: E731
        lines = [f"**Edit slot** · {day_label(slot['slot_key'][:10])} {et_msg(parse_iso(slot['start_utc']), dated=False)}"
                 + (f" · {len(self.ops)} staged change(s), nothing applied yet" if self.ops else "")]
        parties = {p["id"]: p for p in db.active_slot_parties(self.slot_id)}
        needs = db.support_needs(run["fight_id"], run["guild_id"])
        pool = self.standby()
        facts = self.facts([d for st in plan.after.values() for d in st["members"]] + pool)
        order = {r: i for i, r in enumerate(ROLES)}
        no_char = 0
        for pid, st in sorted(plan.after.items(), key=lambda kv: kv[1]["index"]):
            mark = "✏ " if pid in plan.changed else ""
            ended = " (ended)" if parties[pid]["ended_utc"] else ""
            lines.append(f"**{mark}Party {st['index'] + 1}** · {prog_of(parties[pid]['target_idx'])}{ended}")
            for did, m in sorted(st["members"].items(), key=lambda kv: (order[kv[1]["role"]], kv[0])):
                prog, _, fl = facts[did]
                if fl == " · no character":                 # summed up once below the parties
                    fl, no_char = "", no_char + 1
                tags = (" ⭐" if m.get("is_helper") else "") + (f" 🆘{needs[did]['helpers']}" if did in needs else "")
                lines.append(f"• {role_icons(ctx, [m['role']])} <@{did}> · {prog_of(prog)}{fl}{tags}")
            for x in st["pf"]:
                lines.append(f"• {role_icons(ctx, [x['role']])} Party Finder · {role_label(x['role'])}"
                             + (f" · {x['name']}" if x.get("name") else ""))
            gap = party_edit.short_by(ctx, st)
            if gap:
                lines.append(f"⚠ Short by {gap}: {party_edit.open_roles(ctx, st)}")
        if no_char:
            lines.append(f"ℹ {no_char} members have no verified character, so FFLogs cannot check them.")
        ranked = sorted(pool, key=lambda d: -(facts[d][0] if facts[d][0] is not None else -1))
        lines.append("Standby: " + (", ".join(f"<@{d}> {prog_of(facts[d][0])} {role_icons(ctx, facts[d][1])}".rstrip()
                                              for d in ranked[:15])
                                    + (f" and {len(pool) - 15} more" if len(pool) > 15 else "") if pool else "nobody"))
        lines += support.gap_lines(self.ctx, run, support.slot_gaps(self.ctx, run, self.slot_id))[:4]
        if self.action in ("swap", "add"):
            lines.append("Seat: " + (f"**{role_label(self.role_pick)}**" if self.role_pick else
                                     ("automatic, the role of who leaves" if self.action == "swap" else
                                      "automatic, the first role the party is short of")) + " (Role… to change)")
        if self.filter_text() and self.action not in ("swap", "add"):
            lines.append(f"**Filter: {self.filter_text()}** (the lists below only show these players)")
        if self.action in ("swap", "add") and (self.filter_text() or self.f_scope == "run"):
            cand = self.candidates()
            shown = ", ".join(f"<@{d}> {prog_of(g)} {role_icons(ctx, rs)}".rstrip() for d, g, rs in cand[:10])
            lines.append(f"**Filter: {self.filter_text()}** · {len(cand)} match" + (f": {shown}" if cand else "")
                         + (f" and {len(cand) - 10} more (turn the page button for the rest)" if len(cand) > 10 else ""))
        if plan.lines:
            lines.append("**Staged:**")
            lines += [f"{n}. {t}" for n, t in enumerate(plan.lines, 1)]
        lines += ["⚠ " + e for e in plan.errors] + ["⚠ " + w for w in plan.warnings]
        if self.notice:
            lines.append(self.notice)
        if self.action in NEEDS_REASON or self.action == "delete_party":
            lines.append("Removed or swapped players are warned and can read the reason, so keep it polite.")
        return "\n".join(lines)

    def render_parts(self):
        """(content, embeds): a text too long for one message spills into embeds (role emojis are long)."""
        content, parts = split_for_embeds(self.render())
        return content, [discord.Embed(description=p) for p in parts]

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.user_id and _is_organizer(self.ctx, interaction.user)

    async def redraw(self, interaction, notice=""):
        self.fresh()
        self.notice = notice
        self.refresh()
        content, embeds = self.render_parts()
        await interaction.response.edit_message(content=content, embeds=embeds, view=self)

    # ------------------------------------------------------------ staging and applying

    def build_op(self, text="", name=None):
        """The operation for the current picks, or (None, why not)."""
        a, s, o = self.action, self.subject, self.object
        state = self.preview().after
        reason = {"code": self.reason_code, "text": text}
        if a == "delete_party":
            return None, "Pick the party to delete."
        if a == "swap":
            if not (s and o and o != ANYONE):
                return None, "Pick who goes out and who comes in."
            op = {"op": "swap", "party": party_of(state, s), "out": s, "in": o, "reason": reason}
            return (op | {"role": self.role_pick} if self.role_pick else op), ""
        if a == "remove":
            if not s:
                return None, "Pick who is taken out."
            return {"op": "remove", "party": party_of(state, s), "player": s, "reason": reason}, ""
        if a == "move":
            if not (s and o):
                return None, "Pick the player and the party they move to."
            return {"op": "move", "player": s, "to": int(o)}, ""
        if a == "trade":
            if not (s and o):
                return None, "Pick the two players to trade."
            return {"op": "trade", "a": s, "b": o}, ""
        if a == "role":
            if not (s and o):
                return None, "Pick the player and their new role."
            return {"op": "role", "party": party_of(state, s), "player": s, "role": o}, ""
        if a == "add":
            if not (s and o and o != ANYONE):
                return None, "Pick the short party and who joins."
            role = self.role_pick or self.open_role(int(s))
            return {"op": "add", "party": int(s), "player": o, "role": role}, ""
        if a == "pf_add":
            if not (s and o):
                return None, "Pick the party and the role of the Party Finder player."
            return {"op": "pf_add", "party": int(s), "role": o, "name": name}, ""
        if a == "pf_remove":
            if not s:
                return None, "Pick the Party Finder seat."
            pid, idx = s.split(":")
            return {"op": "pf_remove", "party": int(pid), "pf": int(idx)}, ""
        return None, "Pick an action."

    def open_role(self, party_id):
        """The role an added player takes: the first role the party is short of (else the first role)."""
        st = self.preview().after[party_id]
        want = self.ctx.cfg["party"]
        have = {r: sum(x == r for x in party_edit.roles_of(st)) for r in ROLES}
        return next((r for r in ROLES if want.get(r, 0) > have[r]), ROLES[0])

    async def stage(self, interaction, text="", name=None):
        op, why = self.build_op(text, name)
        if op is None:
            return await self.redraw(interaction, "⚠ " + why)
        self.ops.append(op)
        check = self.preview()
        if check.errors:
            self.ops.pop()
            return await self.redraw(interaction, "⚠ Not staged: " + " ".join(check.errors))
        self.subject = self.object = self.role_pick = None
        await self.redraw(interaction)

    async def make_party(self, interaction, target_idx):
        """Create an empty approved party now (nothing to stage: an empty party changes nobody) and announce it."""
        from .posting import post_day_parties
        await interaction.response.defer()
        ctx = self.ctx
        pid = ctx.db.create_manual_party(self.slot_id, interaction.user.id, ctx.now(), target_idx)
        party = ctx.db.party(pid)
        run = ctx.db.run(party["run_id"])
        note = f"✅ Created party {party['party_index'] + 1}. Fill it with Add a player."
        channel_id = server_setting(ctx, self.guild_id, "parties_channel_id")
        channel = await find_channel(ctx, channel_id) if channel_id else None
        if channel is None:
            note += " ⚠ No parties channel found (use /settings set), so it was not posted."
        else:
            try:
                _, errors = await post_day_parties(ctx, run, party["slot_key"][:10], channel)
            except Exception as e:
                log.exception("could not post the new party")
                errors = [str(e)]
            note += "".join(f"\n⚠ {e}" for e in errors[:3])
        self.action, self.subject, self.object = "add", str(pid), None
        self.notice = note
        self.refresh()
        content, embeds = self.render_parts()
        await interaction.edit_original_response(content=content, embeds=embeds, view=self)

    async def delete_press(self, interaction):
        """Delete the party picked: an empty one goes at once, one with players asks why first (they are told)."""
        if self.ops:
            return await self.redraw(interaction, "⚠ Apply or undo the staged changes first.")
        if not self.subject:
            return await self.redraw(interaction, "⚠ Pick the party to delete.")
        state = party_edit.load(self.ctx, self.slot_id).get(int(self.subject))
        if state is None:
            return await self.redraw(interaction, "⚠ That party no longer exists.")
        if party_edit.seats(state) or state["pf"]:
            return await interaction.response.send_modal(ReasonModal(self, title="Delete this party and tell everyone?"))
        await self.disband(interaction, "other", "")

    async def disband(self, interaction, code, text):
        await interaction.response.defer()
        pid = int(self.subject)
        index = (party_edit.load(self.ctx, self.slot_id).get(pid) or {}).get("index", 0) + 1
        problems, error = await party_edit.disband(self.ctx, self.guild_id, self.slot_id, pid, interaction.user.id,
                                                   reason_code=code, reason_text=text)
        self.subject = None
        self.notice = (f"⚠ {error}" if error else f"✅ Deleted party {index}." + "".join(f"\n⚠ {p}" for p in problems))
        self.refresh()
        content, embeds = self.render_parts()
        await interaction.edit_original_response(content=content, embeds=embeds, view=self)

    async def run_apply(self, interaction, warnings=None):
        await interaction.response.defer()          # the edit makes several Discord calls: answer within 3 s first
        result, _, problems = await party_edit.apply(self.ctx, self.guild_id, self.slot_id, self.ops, interaction.user.id,
                                                     warnings=warnings)
        if result.errors:
            self.notice = "⚠ Nothing was applied: " + " ".join(result.errors)
        else:
            self.ops = []
            self.notice = "\n".join(result.lines + ["⚠ " + p for p in problems])
        self.refresh()
        content, embeds = self.render_parts()
        await interaction.edit_original_response(content=content, embeds=embeds, view=self)


def party_of(state, did):
    for pid, st in state.items():
        if did in st["members"]:
            return pid
    return None


# ---------------------------------------------------------------- controls

class ActionSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="What do you want to do?", min_values=1, max_values=1, row=0,
                         options=[discord.SelectOption(label=text, value=code) for code, text in ACTIONS.items()])

    async def callback(self, interaction):
        v = self.view
        v.action, v.subject, v.object, v.page, v.role_pick = self.values[0], None, None, 0, None
        await v.redraw(interaction)


class SubjectSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Who is this about?", min_values=1, max_values=1, row=1,
                         options=[discord.SelectOption(label="loading", value="-")])

    async def callback(self, interaction):
        v = self.view
        if self.values[0] == MORE:
            v.page = (v.page + 1) % max(1, v.pages)
            return await v.redraw(interaction)
        v.subject = None if self.values[0] == "-" else self.values[0]
        v.object = None
        await v.redraw(interaction)


class ObjectSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Then pick…", min_values=1, max_values=1, row=2,
                         options=[discord.SelectOption(label="loading", value="-")])

    async def callback(self, interaction):
        v, value = self.view, self.values[0]
        if value == ANYONE:
            return await interaction.response.send_modal(AnyoneModal(v))
        if value == MORE:
            v.page = (v.page + 1) % max(1, v.pages)
            return await v.redraw(interaction)
        v.object = None if value == "-" else value
        await v.redraw(interaction)


class FilterButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Filter players…", style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction):
        await interaction.response.send_modal(FilterModal(self.view))


class ClearButton(discord.ui.Button):
    """Drop every staged change at once (Undo last drops one)."""
    def __init__(self):
        super().__init__(label="Clear staged", style=discord.ButtonStyle.secondary, row=3, disabled=True)

    async def callback(self, interaction):
        v = self.view
        n, v.ops = len(v.ops), []
        await v.redraw(interaction, f"Cleared {n} staged change(s). Nothing was applied.")


class RoleButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Role…", style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction):
        await interaction.response.send_modal(RoleModal(self.view))


class RoleModal(discord.ui.Modal):
    """Choose the role the player sits for the next swap or add."""

    def __init__(self, view):
        super().__init__(title="Role they sit")
        self.owner = view
        self.role = discord.ui.Select(options=[discord.SelectOption(label="Automatic", value=ANY, default=view.role_pick is None)]
                                      + [discord.SelectOption(label=role_label(r), value=r, default=view.role_pick == r)
                                         for r in ROLES])
        self.add_item(discord.ui.Label(text="Role", component=self.role))

    async def on_submit(self, interaction):
        v = self.owner
        if self.role.values:
            v.role_pick = None if self.role.values[0] == ANY else self.role.values[0]
        await v.redraw(interaction)


class FillButton(discord.ui.Button):
    """Stage standby players into the open seats (the picked short party, or every short one)."""
    def __init__(self):
        super().__init__(label="Fill from standby", style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction):
        await self.view.fill(interaction)


class NewPartyButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="New party…", style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction):
        if self.view.ops:
            return await self.view.redraw(interaction, "⚠ Apply or undo the staged changes before creating a party.")
        await interaction.response.send_modal(NewPartyModal(self.view))


class StageButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Stage", style=discord.ButtonStyle.primary, row=4)

    async def callback(self, interaction):
        v = self.view
        if v.action == "delete_party":
            return await v.delete_press(interaction)
        if v.action == "pf_add":
            return await interaction.response.send_modal(PfModal(v))
        if v.action in NEEDS_REASON:
            return await interaction.response.send_modal(ReasonModal(v))
        await v.stage(interaction)


class UndoButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Undo last", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        v = self.view
        if v.ops:
            v.ops.pop()
        await v.redraw(interaction)


class ApplyButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Apply", style=discord.ButtonStyle.success, row=4)

    async def callback(self, interaction):
        v = self.view
        if not v.ops:
            return await v.redraw(interaction, "⚠ Nothing staged yet.")
        plan = v.preview()
        if plan.errors:
            return await v.redraw(interaction, "⚠ Fix the problems first.")
        if plan.warnings:
            force = ForceApplyView(v, plan.warnings)
            return await interaction.response.send_message(
                "⚠ **Warnings**:\n" + "\n".join("• " + w for w in plan.warnings)[:1800]
                + "\nYou can still apply the changes.", view=force, ephemeral=True)
        await v.run_apply(interaction)


class ExportButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Export JSON", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        v = self.view
        parties = v.ctx.db.active_slot_parties(v.slot_id)
        files = [discord.File(io.BytesIO(dumps(party_json(v.ctx, p["id"]))), filename=f"party-{p['id']}.json")
                 for p in parties][:10]
        await interaction.response.send_message(
            "Edit the members (and add `reasons` for removed players), then run **/party import** with the file. "
            "The solver's original party is included for reference.", files=files, ephemeral=True)


class CloseButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Close", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        self.view.stop()
        await interaction.response.edit_message(content="Closed.", view=None)


class ForceApplyView(discord.ui.View):
    def __init__(self, owner, warnings):
        super().__init__(timeout=300)
        self.owner, self.warnings = owner, warnings

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.owner.user_id

    @discord.ui.button(label="Apply anyway", style=discord.ButtonStyle.danger)
    async def force(self, interaction, button):
        self.stop()
        await self.owner.run_apply(interaction, warnings=self.warnings)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing changed.", view=None)


class ReasonModal(discord.ui.Modal):
    def __init__(self, view, title="Why?"):
        super().__init__(title=title)
        self.owner = view
        self.code = discord.ui.Select(options=[discord.SelectOption(label=label, value=code, default=code == view.reason_code)
                                               for code, label in REASONS.items()])
        self.text = discord.ui.TextInput(required=False, max_length=300,
                                         style=discord.TextStyle.paragraph,
                                         placeholder="Needed when the reason is Other. Be kind: they will see it.")
        self.add_item(discord.ui.Label(text="Why is this needed?", component=self.code))
        self.add_item(discord.ui.Label(text="Details (the player can read this)", component=self.text))

    async def on_submit(self, interaction):
        v = self.owner
        if self.code.values:
            v.reason_code = self.code.values[0]
        text = (self.text.value or "").strip()
        if v.reason_code == "other" and not text:
            return await v.redraw(interaction, "⚠ 'Other' needs a written reason. Nothing was staged.")
        if v.action == "delete_party":
            return await v.disband(interaction, v.reason_code, text)
        await v.stage(interaction, text=text)


ANY = "-"


class FilterModal(discord.ui.Modal):
    """Narrow the player lists by role and prog point, and choose who can be listed."""

    def __init__(self, view):
        super().__init__(title="Filter players")
        self.owner = view
        cps = view.ctx.db.checkpoints(view.ctx.db.run(view.run_id())["fight_id"])
        self.cps = cps
        points = lambda cur: [discord.SelectOption(label="Any", value=ANY, default=cur is None)] + [         # noqa: E731
            discord.SelectOption(label=checkpoint_name(cps, c["idx"])[:100], value=str(c["idx"]),
                                 default=cur == c["idx"]) for c in cps]
        self.role = discord.ui.Select(options=[discord.SelectOption(label="Any role", value=ANY, default=view.f_role is None)]
                                      + [discord.SelectOption(label=role_label(r), value=r, default=view.f_role == r)
                                         for r in ROLES])
        # a dropdown holds 25 options and a form has no pages: past that, type the prog point's place in the fight
        self.typed_prog = len(cps) > 24
        place = lambda cur: next((str(i) for i, c in enumerate(cps, 1) if c["idx"] == cur), None)              # noqa: E731
        field = lambda cur: (discord.ui.TextInput(required=False, max_length=3, default=place(cur),             # noqa: E731
                                                  placeholder=f"1 to {len(cps)} in the fight's order, empty = any")
                             if self.typed_prog else discord.ui.Select(options=points(cur)))
        self.lo, self.hi = field(view.f_min), field(view.f_max)
        self.scope = discord.ui.Select(options=[
            discord.SelectOption(label="Ticked this slot, or on its standby", value="slot", default=view.f_scope == "slot"),
            discord.SelectOption(label="Anyone who signed up for the event", value="run", default=view.f_scope == "run")])
        state = party_edit.load(view.ctx, view.slot_id)
        ordered = sorted(state.items(), key=lambda kv: kv[1]["index"])
        self.by_number = len(ordered) > 24                  # a dropdown holds 25 options: past that, type the number
        if self.by_number:
            now = state.get(view.f_party)
            self.party = discord.ui.TextInput(required=False, max_length=3, placeholder=f"1 to {len(ordered)}, empty = any",
                                              default=str(now["index"] + 1) if now else None)
        else:
            self.party = discord.ui.Select(options=[discord.SelectOption(label="Any party", value=ANY,
                                                                         default=view.f_party is None)]
                                           + [discord.SelectOption(label=f"Party {st['index'] + 1}", value=str(pid),
                                                                   default=view.f_party == pid) for pid, st in ordered])
        for text, comp in (("Role", self.role), ("Prog at least", self.lo), ("Prog at most", self.hi),
                           ("Party (for lists of seated players)", self.party), ("Who to list", self.scope)):
            self.add_item(discord.ui.Label(text=text, component=comp))

    async def on_submit(self, interaction):
        v = self.owner
        one = lambda sel, cur: cur if not sel.values else (None if sel.values[0] == ANY else sel.values[0])   # noqa: E731
        v.f_role = one(self.role, v.f_role)
        if self.typed_prog:
            by_place = {str(i): c["idx"] for i, c in enumerate(self.cps, 1)}
            lo, hi = (by_place.get((f.value or "").strip()) for f in (self.lo, self.hi))
        else:
            lo, hi = one(self.lo, v.f_min), one(self.hi, v.f_max)
        v.f_min = None if lo is None else int(lo)
        v.f_max = None if hi is None else int(hi)
        notice = ""
        if self.by_number:
            typed = (self.party.value or "").strip()
            by_index = {st["index"] + 1: pid for pid, st in party_edit.load(v.ctx, v.slot_id).items()}
            v.f_party = by_index.get(int(typed)) if typed.isdigit() else None
            if typed and v.f_party is None:
                notice = f"⚠ There is no party {typed}, so the party filter was cleared. "
        else:
            pick = one(self.party, None if v.f_party is None else str(v.f_party))
            v.f_party = None if pick is None else int(pick)
        if self.scope.values:
            v.f_scope = self.scope.values[0]
        if v.f_min is not None and v.f_max is not None and v.f_min > v.f_max:
            v.f_min = v.f_max = None
            notice += "⚠ 'At least' was above 'at most', so the prog filter was cleared."
        v.object, v.page = None, 0
        await v.redraw(interaction, notice)


class NewPartyModal(discord.ui.Modal):
    """Create an empty approved party in this slot: pick the checkpoint it is built around."""

    def __init__(self, view):
        super().__init__(title="New party")
        self.owner = view
        db = view.ctx.db
        cps = db.checkpoints(view.fight_id())
        ticked = [db.get_player(d, view.fight_id()) for d in view.standby()]
        progs = sorted(p["prog_index"] for p in ticked if p and p["prog_index"] is not None)
        mid = progs[len(progs) // 2] if progs else (cps[0]["idx"] if cps else 0)
        self.mid = str(mid)
        options = [discord.SelectOption(label=checkpoint_name(cps, c["idx"])[:100], value=str(c["idx"]), default=c["idx"] == mid)
                   for c in cps] or [discord.SelectOption(label="not set", value="0")]
        parts = chunks(options)[:5]                          # a form has no pages: one dropdown per 25
        self.targets = [discord.ui.Select(options=part, min_values=int(len(parts) == 1), required=len(parts) == 1) for part in parts]
        for i, select in enumerate(self.targets):
            self.add_item(discord.ui.Label(text="Target checkpoint" + (" (later in the fight)" if i else ""), component=select))

    async def on_submit(self, interaction):
        v = self.owner
        picked = [value for select in self.targets for value in select.values]
        target = int(next((p for p in picked if p != self.mid), self.mid))      # the suggestion may still be ticked too
        await v.make_party(interaction, target)


class PfModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Party Finder player")
        self.owner = view
        self.name = discord.ui.TextInput(required=False, max_length=party_edit.MAX_PF_NAME,
                                         placeholder="Character name, to track them (optional)")
        self.add_item(discord.ui.Label(text="Name (optional)", component=self.name))

    async def on_submit(self, interaction):
        await self.owner.stage(interaction, name=(self.name.value or "").strip() or None)


class AnyoneModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Someone else")
        self.owner = view
        self.user = discord.ui.UserSelect(min_values=1, max_values=1, placeholder="Anyone in the server")
        self.add_item(discord.ui.Label(text="Player", component=self.user))

    async def on_submit(self, interaction):
        v, user = self.owner, self.user.values[0]
        if getattr(user, "bot", False):
            return await v.redraw(interaction, "⚠ Bots cannot join a party.")
        v.anyone = (str(user.id), user.display_name)
        v.object = str(user.id)
        v.ctx.db.upsert_player(user.id, user.display_name, now=v.ctx.now()) if v.ctx.db.get_player(user.id) is None else None
        await v.redraw(interaction)


async def open_edit_panel(ctx, interaction, party_id):
    if not _is_organizer(ctx, interaction.user):
        return await _reply(interaction, "Only organizers can edit a party.")
    party = ctx.db.party(party_id)
    if party is None or party["status"] not in ("confirmed", "done"):
        return await _reply(interaction, "That party is not active.")
    view = SlotEditView(ctx, party["slot_id"], interaction.user.id, interaction.guild_id)
    view.subject = None
    content, embeds = view.render_parts()
    await interaction.response.send_message(content, embeds=embeds, view=view, ephemeral=True)


async def open_slot_panel(ctx, interaction, slot_id):
    """The editor for one slot, whether or not it has parties yet (the organizer can create one from it)."""
    if not _is_organizer(ctx, interaction.user):
        return await _reply(interaction, "Only organizers can edit parties.")
    view = SlotEditView(ctx, slot_id, interaction.user.id, interaction.guild_id)
    short = any(party_edit.short_by(ctx, st) > 0 for st in party_edit.load(ctx, slot_id).values())
    view.action = "add" if short else "swap"                # start where there is something to do
    view.refresh()
    content, embeds = view.render_parts()
    await interaction.response.send_message(content, embeds=embeds, view=view, ephemeral=True)


async def _reply(interaction, text):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)
