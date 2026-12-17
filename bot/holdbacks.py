"""Organizer review of "fell short of expectations" reports: who was named for what, and dismissing a report that looks
like misuse. Reporters are never shown. A dismissed report stays on record but no longer counts towards scores or
support suggestions; it can be restored."""
import logging
from datetime import timedelta

import discord

from .db import parse_iso
from .services import day_label, et_msg, key_clock
from .votes import HOLDBACK_REASONS

log = logging.getLogger("raidbot")

MAX_ROWS = 25


def _name(ctx, pid):
    row = ctx.db.get_player(pid)
    return row["display_name"] if row else str(pid)


def report_rows(ctx, target=None):
    """Live and dismissed reports inside the expiry window, newest first, optionally about one player."""
    now = ctx.now()
    since = now - timedelta(days=ctx.cfg["vote_expiry_days"])
    rows = ctx.db.holdback_rows(now, since, include_dismissed=True)
    return [r for r in rows if target is None or r["target_id"] == str(target)][::-1]


def report_line(ctx, r, number=None):
    me = r["reporter_id"] == r["target_id"]
    lead = f"**{number}.** " if number else "• "
    when = (et_msg(parse_iso(r["start_utc"]), dated=False) if "start_utc" in r.keys() and r["start_utc"]
            else key_clock(r["slot_key"]))
    where = f"{day_label(r['slot_key'][:10])} {when}" + (
        f" party {r['party_index'] + 1}" if r["party_index"] is not None else " (party deleted)")
    text = (f"{lead}{_name(ctx, r['target_id'])} · {HOLDBACK_REASONS[r['reason']][0]}"
            f"{' · said it themselves' if me else ''} · {where}" + (f" · {r['note']}" if r["note"] else ""))
    if r["dismissed_utc"]:
        text = f"~~{text}~~ · dismissed"
    return text[:300]


def summary_lines(ctx):
    """Per player: how many different players named them for each reason, plus self-reports."""
    from .votes import holdback_counts
    counts = holdback_counts(ctx.db, ctx.cfg, ctx.now())
    out = []
    for pid in sorted(counts, key=lambda p: _name(ctx, p).lower()):
        parts = []
        for reason, c in sorted(counts[pid].items(), key=lambda kv: -kv[1]["others"]):
            bit = HOLDBACK_REASONS[reason][0].lower()
            if c["others"]:
                bit += f" ×{c['others']}"
            if c["self"]:
                bit += " (they said so too)" if c["others"] else " (said by themselves)"
            parts.append(bit)
        out.append(f"**{_name(ctx, pid)}**: " + ", ".join(parts))
    return out


class ReviewView(discord.ui.View):
    """Ephemeral list of reports with a picker to dismiss or restore one."""

    def __init__(self, ctx, user_id, target=None):
        super().__init__(timeout=900)
        self.ctx, self.user_id, self.target = ctx, user_id, target
        self.selected = None
        self.rows = []
        self.refresh()

    def refresh(self):
        self.rows = report_rows(self.ctx, self.target)[:MAX_ROWS]
        self.clear_items()
        if self.rows:
            self.add_item(ReportSelect(self.rows, self.selected, self.ctx))
            row = next((r for r in self.rows if r["id"] == self.selected), None)
            self.add_item(DismissButton(restore=bool(row and row["dismissed_utc"]), disabled=row is None))
            if self.target:
                self.add_item(FlagSupportButton(self.flagged()))

    def fight_id(self):
        run = self.ctx.db.run(self.rows[0]["run_id"]) if self.rows else None
        return run["fight_id"] if run else None

    def guild_id(self):
        run = self.ctx.db.run(self.rows[0]["run_id"]) if self.rows else None
        return run["guild_id"] if run else None

    def flagged(self):
        fid = self.fight_id()
        return fid is not None and str(self.target) in self.ctx.db.support_needs(fid, self.guild_id())

    def text(self):
        who = f" about {_name(self.ctx, self.target)}" if self.target else ""
        if not self.rows:
            return f"No expectation reports{who} in the last {self.ctx.cfg['vote_expiry_days']} days."
        lines = [f"**Expectation reports{who}**, newest first. Reporters are not shown. Pick one to dismiss it "
                 "if it looks like misuse (it stops counting, and you can restore it)."]
        lines += [report_line(self.ctx, r, i) for i, r in enumerate(self.rows, 1)]
        if len(report_rows(self.ctx, self.target)) > MAX_ROWS:
            lines.append(f"(showing the newest {MAX_ROWS})")
        return "\n".join(lines)[:1990]

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This list belongs to the organizer who opened it.", ephemeral=True)
            return False
        return True

    async def redraw(self, interaction):
        self.refresh()
        await interaction.response.edit_message(content=self.text(), view=self)


class ReportSelect(discord.ui.Select):
    def __init__(self, rows, selected, ctx):
        super().__init__(placeholder="Pick a report", options=[
            discord.SelectOption(label=f"{i}. {_name(ctx, r['target_id'])} · {HOLDBACK_REASONS[r['reason']][0]}"[:100],
                                 value=str(r["id"]), default=r["id"] == selected) for i, r in enumerate(rows, 1)])

    async def callback(self, interaction):
        self.view.selected = int(self.values[0])
        await self.view.redraw(interaction)


class DismissButton(discord.ui.Button):
    def __init__(self, restore, disabled):
        super().__init__(label="Restore report" if restore else "Dismiss report", disabled=disabled,
                         style=discord.ButtonStyle.secondary if restore else discord.ButtonStyle.danger)
        self.restore = restore

    async def callback(self, interaction):
        v = self.view
        if self.restore:
            v.ctx.db.restore_holdback(v.selected)
        else:
            v.ctx.db.dismiss_holdback(v.selected, interaction.user.id, v.ctx.now())
        await v.redraw(interaction)


class FlagSupportButton(discord.ui.Button):
    """The organizer's decision: reports only suggest it. Flags the player as needing one supporter (not required)."""

    def __init__(self, flagged):
        super().__init__(label="Already flagged for support" if flagged else "Flag as needing support",
                         disabled=flagged, style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        v = self.view
        v.ctx.db.set_support_need(v.fight_id(), v.guild_id(), v.target, 1, False, interaction.user.id, v.ctx.now())
        await v.redraw(interaction)
