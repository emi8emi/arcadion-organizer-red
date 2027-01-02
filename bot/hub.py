"""/run hub: one private panel per event for organizers.

It shows where each day stands (open, closed, exported, draft, approved), who signed up for the chosen slot (prog,
roles, helpers, players who need support) and what to do next, and it opens the other panels (edit composition,
dashboard, edit event, helpers, pairs) so an organizer does not have to remember the commands. The text is built by pure
functions (`slot_rows`, `overview_text`, `signup_text`); the view only moves between them.
"""
import logging
from collections import defaultdict

import discord

from . import dashboard, handlers, helper_panel, pairs, run_edit, slot_editor, support
from .config import ROLES, ROLE_SHORT, role_label
from .paged_select import PagedSelect
from .db import split_roles
from .heatmap import estimate_parties
from .services import (SHARED_TZ, et_clock, et_msg, et_plain, offset_line, checkpoint_label, status_label, checkpoint_name, clip_message, day_label, day_state, day_summary_lines,
                       fflogs_mark, parse_iso, role_icons, split_for_embeds, user_tz)

log = logging.getLogger("raidbot")


def helpers_of(ctx, run):
    """Everyone who counts as a helper for the event's fight: granted by an organizer or holding the helper role."""
    return set(ctx.db.helper_ids(run["fight_id"], run["guild_id"])) | handlers.role_helper_ids(ctx, run)


def slot_rows(ctx, run, day):
    """One dict per slot of the day: the ticks (tick_rows: roles and prog as of the day's snapshot) and the parties."""
    db = ctx.db
    ticks = defaultdict(list)
    for r in db.tick_rows(run["id"]):
        if r["slot_key"][:10] == day:
            ticks[r["slot_key"]].append(r)
    out = []
    for slot in db.slots_on(run["id"], day):
        parties = db.parties_of_slot(slot["id"])
        role_sets = [set(split_roles(r["roles"])) for r in ticks.get(slot["slot_key"], [])]
        out.append({"slot": slot, "ticks": ticks.get(slot["slot_key"], []),
                    "roles": {r: sum(r in rs for rs in role_sets) for r in ROLES},
                    "fill": estimate_parties(role_sets, ctx.cfg["party"]) if role_sets else 0,
                    "draft": sum(p["status"] == "draft" for p in parties),
                    "approved": sum(p["status"] != "draft" for p in parties)})
    return out


def row_label(row, tz=None):
    """'5:00 PM ET · yours 2:00 PM · 3 ticked' with the viewer's `tz` (a dropdown), else '5:00 PM ET · 3 ticked' (a list
    in message text, whose header says how the reader's clock differs)."""
    bits = [f"{len(row['ticks'])} ticked"]
    if row["approved"]:
        bits.append(f"{row['approved']} approved")
    if row["draft"]:
        bits.append(f"{row['draft']} draft")
    slot = row["slot"]
    when = et_plain(parse_iso(slot["start_utc"]), tz) if tz else et_clock(parse_iso(slot["start_utc"]))
    return f"{when} · " + ", ".join(bits)




def next_step(ctx, run, day, rows):
    """What the organizer should do next for this day, in one line."""
    state = day_state(ctx, run, ctx.db.run_day(run["id"], day))
    draft, approved = sum(r["draft"] for r in rows), sum(r["approved"] for r in rows)
    if state == "draft":
        return "Open the event first (Edit event)."
    if approved and not draft:
        return "Parties are approved. Use Dashboard for confirmations, Edit parties to change who plays."
    if draft:
        return "A draft is waiting: check it with /draft view, then /draft approve (it posts the parties)."
    if state == "open":
        return "Signups are open. Check the slots that are short, then wait for signups to close."
    if state == "closed":
        return "Signups are closed. /draft export for the solver, or build parties by hand with Edit parties."
    return "Exported. /draft import the solver's draft, or build parties by hand with Edit parties."


def support_suggestion_lines(ctx, run, limit=3):
    """Players several others said fell short of a party's expectations for a support reason (or who said so themselves) and who are not
    flagged for support yet. Only a hint: organizers decide in /helper."""
    from .votes import support_suggestions
    flagged = ctx.db.support_needs(run["fight_id"], run["guild_id"])
    todo = [(p, n, me) for p, (n, me) in support_suggestions(ctx.db, ctx.cfg, ctx.now()).items() if p not in flagged]
    todo.sort(key=lambda x: (-x[1], x[0]))
    lines = [f"💡 Consider flagging <@{p}> as needing support ("
             + (f"{n} player(s) said they fell short of what the party expected" if n else "they said so themselves")
             + (", and they agree" if n and me else "") + ")." for p, n, me in todo[:limit]]
    if len(todo) > limit:
        lines.append(f"💡 {len(todo) - limit} more suggested: /feedback summary.")
    return lines


def demotion_lines(ctx, run, limit=3):
    """Players the export places one checkpoint below their prog because of reports (see votes.demoted_players)."""
    from .votes import demoted_players
    helpers = ctx.db.helper_ids(run["fight_id"], run["guild_id"])
    found = {p: d for p, d in demoted_players(ctx.db, ctx.cfg, ctx.now(), run["fight_id"]).items() if p not in helpers}
    lines = [f"⬇ <@{p}> is placed one checkpoint below their prog ({d['reporters']} reporters in {d['parties']} "
             f"part{'y' if d['parties'] == 1 else 'ies'}; clean parties {d['clean']}/{d['need']}). /feedback prog to check."
             for p, d in sorted(found.items())[:limit]]
    if len(found) > limit:
        lines.append(f"⬇ {len(found) - limit} more placed lower: /feedback summary.")
    return lines


def fflogs_queue_lines(ctx, run):
    """FFLogs lookups still waiting for the event's players: what the sign-up list marks may change."""
    ids = sorted({r["discord_id"] for r in ctx.db.tick_rows(run["id"])})
    n = sum(ctx.db.fflogs_checks_queued(run["fight_id"], ids).values())
    return [f"⏳ {n} FFLogs check(s) queued for this event's players."] if n else []


def overview_text(ctx, run, day, rows, slot_id=None, tz=None):
    lines = [f"**{run['name']}** ({status_label(run['status'])}) · {day_label(day)}"]
    lines += day_summary_lines(ctx, run, day)
    lines += offset_line(rows, tz)
    lines.append("➡ " + next_step(ctx, run, day, rows))
    cps_need = ctx.cfg["party"]
    short = [r for r in rows if r["ticks"] and r["fill"] == 0 and not r["approved"]]
    for r in rows:
        if not r["ticks"] and not r["approved"] and not r["draft"]:
            continue
        mark = "▶ " if r["slot"]["id"] == slot_id else ""
        roles = " ".join(f"{ROLE_SHORT[x]}{r['roles'][x]}" for x in ROLES)
        fill = f"~{r['fill']} full" if r["fill"] else "short"
        lines.append(f"{mark}{row_label(r)} · {roles} · {fill}")
    for r in rows:
        for p in ctx.db.parties_of_slot(r["slot"]["id"]):
            if p["help_requested_utc"]:
                lines.append(f"🚩 {et_msg(parse_iso(r['slot']['start_utc']), dated=False)} Party {p['party_index'] + 1}: help requested by "
                             f"<@{p['help_by']}>" + (f" ({p['help_note']})" if p["help_note"] else ""))
    lines += support_suggestion_lines(ctx, run)
    lines += demotion_lines(ctx, run)
    lines += fflogs_queue_lines(ctx, run)
    if slot_id is not None:
        lines += support.gap_lines(ctx, run, support.slot_gaps(ctx, run, slot_id))[:6]
    if short:
        lines.append(f"⚠ {len(short)} slot(s) cannot fill a party of {sum(cps_need.values())} from the role mix alone.")
    if not any(r["ticks"] or r["approved"] or r["draft"] for r in rows):
        lines.append("Nobody has ticked a slot on this day yet.")
    return clip_message("\n".join(lines))


SIGNUP_ROOM = 5800          # the list may spill into embeds (split_for_embeds): emojis are ~28 characters each


def signup_pages(ctx, run, row, role=None, room=SIGNUP_ROOM):
    """Who ticked the slot: prog, roles, helper and support marks, best prog first; only players who can play
    `role` when given. Returns the pages (each a full text with its header), cut so each fits `room`."""
    db = ctx.db
    cps = db.checkpoints(run["fight_id"])
    helpers, needs = helpers_of(ctx, run), db.support_needs(run["fight_id"], run["guild_id"])
    slot = row["slot"]
    ticks = sorted(row["ticks"], key=lambda r: (-(r["prog_index"] if r["prog_index"] is not None else -1),
                                                r["display_name"].lower()))
    head = (f"**{run['name']}** · {day_label(slot['slot_key'][:10])} {et_msg(parse_iso(slot['start_utc']), dated=False)} · "
            f"{len(ticks)} ticked")
    shown = [r for r in ticks if role is None or role in split_roles(r["roles"])]
    if role is not None:
        head += f" · {len(shown)} can play {role_label(role)}"
    foot = []
    if not ticks:
        foot.append("Nobody ticked this slot.")
    elif not shown:
        foot.append(f"Nobody who ticked this slot can play {role_label(role)}.")
    held = [h for h in helpers if h not in {r["discord_id"] for r in ticks}]
    if held and ticks:
        foot.append(f"{len(held)} helper(s) did not tick this slot.")
    ids = [r["discord_id"] for r in shown]
    fflogs = db.fflogs_state_of_players(run["fight_id"], ids)
    queued = db.fflogs_checks_queued(run["fight_id"], ids)
    body = []
    for r in shown:
        roles = split_roles(r["roles"])
        did = r["discord_id"]
        marks = ""
        if did in helpers:
            marks += " ⭐ helper"
        if did in needs:
            marks += f" 🆘 needs {needs[did]['helpers']}" + (" (required)" if needs[did]["required"] else "")
        prog = checkpoint_name(cps, r["prog_index"]) if r["prog_index"] is not None else "⚠ no prog"
        if r["prog_index"] is not None:
            drop = db.get_limits(run["id"], did, ctx.cfg)["drop_checkpoints"]
            low = max(0, r["prog_index"] - drop)
            prog += f" (down to {checkpoint_name(cps, low)})" if drop and low < r["prog_index"] else " (no drop)"
        body.append(f"<@{did}> · {prog} · "                       # a mention: Discord shows the current name
                    + (role_icons(ctx, roles) if roles else "⚠ no roles") + marks
                    + fflogs_mark(r["prog_index"], fflogs.get(did), queued.get(did)))
    space = room - len(head) - len(" · page 999/999") - sum(len(x) + 1 for x in foot) - 1
    chunks, cur, used = [], [], 0
    for line in body:
        if cur and used + len(line) + 1 > space:
            chunks.append(cur)
            cur, used = [], 0
        cur.append(line)
        used += len(line) + 1
    chunks.append(cur)
    n = len(chunks)
    return ["\n".join([head + (f" · page {i + 1}/{n}" if n > 1 else ""), *c, *foot]) for i, c in enumerate(chunks)]


def signup_text(ctx, run, row, room=SIGNUP_ROOM):
    """The first page of signup_pages, with every role."""
    return signup_pages(ctx, run, row, room=room)[0]


# ---------------------------------------------------------------- the view

class HubView(discord.ui.View):
    def __init__(self, ctx, run_id, user_id, guild_id):
        super().__init__(timeout=900)
        self.ctx, self.run_id, self.user_id, self.guild_id = ctx, run_id, str(user_id), guild_id
        run = ctx.db.run(run_id)
        days = ctx.db.run_days(run_id)
        busy = {r["slot_key"][:10] for r in ctx.db.tick_rows(run_id)} | {p["slot_key"][:10] for p in ctx.db.parties(run_id)}
        pending = [d["day"] for d in days if d["day"] in busy and day_state(ctx, run, d) != "exported"]
        self.day = (pending or [d["day"] for d in days if d["day"] in busy] or [days[0]["day"]])[0]   # first day with work
        self.slot_id, self.page, self.notice = None, "overview", ""
        self.list_page, self.role_filter, self.pages = 0, None, []
        self.rows = []
        self.reload()

    def run(self):
        return self.ctx.db.run(self.run_id)

    def reload(self):
        """Re-read everything from the database and rebuild the dropdowns (nothing is cached between presses)."""
        ctx = self.ctx
        run = self.run()
        days = ctx.db.run_days(self.run_id)
        if self.day not in [d["day"] for d in days]:
            self.day = days[0]["day"]
        self.rows = slot_rows(ctx, run, self.day)
        if self.slot_id not in [r["slot"]["id"] for r in self.rows]:
            first = next((r for r in self.rows if r["ticks"] or r["approved"] or r["draft"]), self.rows[0] if self.rows else None)
            self.slot_id = first["slot"]["id"] if first else None
        row = self.current()
        self.pages = (signup_pages(ctx, run, row, self.role_filter) if self.page == "signups" and row else [])
        self.list_page = max(0, min(self.list_page, len(self.pages) - 1))
        self.clear_items()
        self.add_item(DaySelect(days, self.day))
        if self.rows:
            self.add_item(SlotSelect(self.rows, self.slot_id, user_tz(self.ctx, self.user_id, self.guild_id)))
        for b in (PageButton(self.page), EditPartiesButton(), DashboardButton(), HelpersButton(), PairsButton(), EditEventButton(),
                  RefreshButton()):
            self.add_item(b)
        if self.pages:
            self.add_item(ListPageButton(-1, self.list_page > 0))
            self.add_item(ListPageButton(1, self.list_page < len(self.pages) - 1))
            self.add_item(RoleFilterSelect(ctx, self.role_filter))

    def current(self):
        return next((r for r in self.rows if r["slot"]["id"] == self.slot_id), None)

    def render(self):
        """(content, embeds) for the current page."""
        run, row = self.run(), self.current()
        note = f"\n{self.notice}" if self.notice else ""
        if self.page == "signups" and row and self.pages:
            content, parts = split_for_embeds(self.pages[self.list_page] + note)
            return content, [discord.Embed(description=p) for p in parts]
        return clip_message(overview_text(self.ctx, run, self.day, self.rows, self.slot_id,
                                          user_tz(self.ctx, self.user_id, self.guild_id)) + note), []

    def text(self):
        return self.render()[0]

    async def interaction_check(self, interaction):
        if str(interaction.user.id) != self.user_id or not handlers.is_organizer(self.ctx, interaction.user):
            await interaction.response.send_message("This panel belongs to the organizer who opened it.", ephemeral=True)
            return False
        if self.ctx.db.run(self.run_id) is None:
            await interaction.response.send_message("This event no longer exists. Use /run hub to pick another.",
                                                    ephemeral=True)
            return False
        return True

    async def show(self, interaction, notice=""):
        self.notice = notice
        self.reload()
        content, embeds = self.render()
        await interaction.response.edit_message(content=content, embeds=embeds, view=self)


class DaySelect(PagedSelect):
    def __init__(self, days, day):
        super().__init__(placeholder="Day", row=0, on_pick=self.chosen, options=[
            discord.SelectOption(label=day_label(d["day"]), value=d["day"], default=d["day"] == day) for d in days])

    async def chosen(self, interaction):
        self.view.day, self.view.slot_id, self.view.list_page = self.picked[0], None, 0
        await self.view.show(interaction)


class SlotSelect(PagedSelect):
    def __init__(self, rows, slot_id, tz):
        super().__init__(placeholder="Slot (ET" + ("" if tz == SHARED_TZ else ", then your time") + ")", row=1, on_pick=self.chosen, options=[
            discord.SelectOption(label=row_label(r, tz)[:100], value=str(r["slot"]["id"]),
                                 default=r["slot"]["id"] == slot_id) for r in rows])

    async def chosen(self, interaction):
        self.view.slot_id, self.view.list_page = int(self.picked[0]), 0
        await self.view.show(interaction)


class PageButton(discord.ui.Button):
    def __init__(self, page):
        super().__init__(label="Overview" if page == "signups" else "Who signed up", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction):
        self.view.page = "overview" if self.view.page == "signups" else "signups"
        await self.view.show(interaction)


class ListPageButton(discord.ui.Button):
    """◀ / ▶ through a sign-up list too long for one message."""
    def __init__(self, step, enabled):
        super().__init__(label="◀" if step < 0 else "▶", style=discord.ButtonStyle.secondary, row=3,
                         disabled=not enabled)
        self.step = step

    async def callback(self, interaction):
        self.view.list_page += self.step
        await self.view.show(interaction)


class RoleFilterSelect(discord.ui.Select):
    """Only the players who can play one role (with the bot's role emojis)."""
    def __init__(self, ctx, role):
        from .config import ROLE_EMOJI
        options = [discord.SelectOption(label="All roles", value="all", default=role is None)]
        for r in ROLES:
            icon = ctx.emojis.get(ROLE_EMOJI.get(r, ""))
            options.append(discord.SelectOption(label=role_label(r), value=r, default=r == role,
                                                emoji=discord.PartialEmoji.from_str(icon) if icon else None))
        super().__init__(placeholder="Filter by role", row=4, options=options)

    async def callback(self, interaction):
        value = self.values[0]
        self.view.role_filter, self.view.list_page = (None if value == "all" else value), 0
        await self.view.show(interaction)


class EditPartiesButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Edit parties", style=discord.ButtonStyle.success, row=2)

    async def callback(self, interaction):
        v = self.view
        if v.slot_id is None:
            return await v.show(interaction, "⚠ This day has no slots.")
        await slot_editor.open_slot_panel(v.ctx, interaction, v.slot_id)


class DashboardButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Dashboard", style=discord.ButtonStyle.secondary, row=2)

    async def callback(self, interaction):
        v = self.view
        if not await dashboard.open_dashboard(v.ctx, interaction, v.run(), v.day):
            await v.show(interaction, "⚠ No parties yet, so there is nothing on the dashboard.")


class HelpersButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Helpers", style=discord.ButtonStyle.secondary, row=2)

    async def callback(self, interaction):
        v = self.view
        panel = helper_panel.HelpersHub(v.ctx, interaction, v.run()["fight_id"])
        await interaction.response.send_message(panel.text(), view=panel, ephemeral=True)


class PairsButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="🔗 Pairs", style=discord.ButtonStyle.secondary, row=2)

    async def callback(self, interaction):
        v = self.view
        panel = pairs.PairsView(v.ctx, v.run_id, interaction.user.id)
        await interaction.response.send_message(panel.text(), view=panel, ephemeral=True)


class EditEventButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Edit event", style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction):
        v = self.view
        panel = run_edit.RunEditView(v.ctx, v.run_id, interaction.user.id)
        await interaction.response.send_message(panel.text(), view=panel, ephemeral=True)


class RefreshButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Refresh", style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction):
        await self.view.show(interaction)


async def start(ctx, interaction, name=None):
    if not await handlers.require_organizer(ctx, interaction):
        return
    run = await handlers.find_run(ctx, interaction, name)
    if run is None:
        return
    if not await handlers.roles_only(ctx, interaction, run):
        return
    if not ctx.db.run_days(run["id"]):
        return await handlers.say(interaction, f"**{run['name']}** has no days yet.")
    handlers._ensure_snapshots(ctx, run, None)
    view = HubView(ctx, run["id"], interaction.user.id, interaction.guild_id)
    view.notice = handlers.organizer_channel_problem(ctx, interaction)     # my warnings may not reach them
    content, embeds = view.render()
    await interaction.response.send_message(content, embeds=embeds, view=view, ephemeral=True)
