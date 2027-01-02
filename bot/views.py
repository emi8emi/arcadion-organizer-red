"""The /availability menu: roles, prog checkpoint, day, slots, limits. Every click saves at once."""
import logging

import discord

from . import characters as ch
from .config import ROLES, role_label
from .db import parse_iso, split_roles
from .votes import (HOLDBACK_REASONS, MAX_NOTE, check_rater, submit_furthest, submit_holdbacks, submit_nobody,
                    time_reason, run_cleanup_days)
from .snapshots import freeze_closed_days
from .services import (et_dated, et_msg, key_clock, checkpoint_label, clip_message, day_accepts_signups, day_label, day_state, cutoff_of,
                       profile_text, signup_open, snapshot_note, tick_lines, slot_option, local_clock, tz_display,
                       user_tz, SHARED_TZ,
                       validate_limits)


NO_SLOTS_WARNING = ("⚠ **No time slots ticked yet.** Open the slots list below and tick every time you can make. "
                    "With none ticked, you won't be placed in any party.")
NO_ROLES_WARNING = ("⚠ **No roles selected yet.** Press **Roles** and pick every role you can play. "
                    "Until you do, you will not be placed in any party.")


log = logging.getLogger("raidbot")


class AvailabilityView(discord.ui.View):
    def __init__(self, ctx, run, user_id, display_name):
        super().__init__(timeout=900)
        self.ctx, self.run_id = ctx, run["id"]
        self.user_id, self.display_name = str(user_id), display_name
        self.fight_id = run["fight_id"]                 # prog is per fight
        self.checkpoints = ctx.db.checkpoints(run["fight_id"])
        self.slots = ctx.db.run_slots(run["id"])
        self.days = sorted({s["slot_key"][:10] for s in self.slots})
        self.day = next((d["day"] for d in ctx.db.run_days(run["id"])
                         if day_accepts_signups(ctx, run, d)), self.days[0])     # first day still open
        self.simple = run["mode"] == "availability"      # only days and slots: no roles, prog, limits, characters

        # Dropdowns occupy rows 0 to 3
        self.prog_select = ProgSelect()          # row=0
        self.day_select = DaySelect()            # row=1
        self.character_select = CharacterSelect() # row=2
        self.slot_select = SlotSelect()          # row=3
        
        # Action buttons grouped together on row 4 (the bottom)
        self.roles_button = RolesButton()        # row=4
        self.limits_button = LimitsButton()      # row=4
        self.done_button = DoneButton()          # row=4
        self.tz_button = TimezoneButton()        # row=4

        items = (self.day_select, self.slot_select, self.done_button, self.tz_button) if self.simple else (
            self.prog_select, self.day_select, self.character_select, self.slot_select,
            self.roles_button, self.limits_button, self.done_button, self.tz_button)
        for item in items:
            self.add_item(item)
        if not self.simple and can_pick_support(ctx, run, self.user_id):
            self.add_item(SupportButton())       # row=4, helpers only
        self.sync()

    # --- state -> components

    @property
    def run(self):
        return self.ctx.db.run(self.run_id)

    def sync(self):
        """Rebuild every select's options so the defaults match what is saved."""
        db = self.ctx.db
        player = db.get_player(self.user_id, self.fight_id)
        roles = split_roles(player["roles"]) if player else []
        prog = player["prog_index"] if player else None
        ticked = set(db.ticked_keys(self.run_id, self.user_id))

        if not self.simple:
            self.roles_button.label = f"Roles ({len(roles)})" if roles else "Roles ⚠ none"
            self.roles_button.style = discord.ButtonStyle.success if roles else discord.ButtonStyle.danger
            if prog is None:                                   # the lowest checkpoint is relative to the prog
                self.limits_button.label, self.limits_button.disabled = "⚙ Limits (pick prog first)", True
                self.limits_button.style = discord.ButtonStyle.secondary
            else:
                per_day = db.get_limits(self.run_id, self.user_id, self.ctx.cfg)["max_per_day"]
                self.limits_button.label, self.limits_button.disabled = f"⚙ Limits: {per_day}/day", False
                self.limits_button.style = discord.ButtonStyle.success
            self.prog_select.options = [
                discord.SelectOption(label=checkpoint_label(self.checkpoints, c["idx"])[:100], value=str(c["idx"]),
                                     default=(c["idx"] == prog)) for c in self.checkpoints[:25]]
        per_day = {d: sum(k[:10] == d for k in ticked) for d in self.days}
        run = self.run
        rows = {r["day"]: r for r in db.run_days(self.run_id)}
        self.day_select.options = [
            discord.SelectOption(label=day_label(d), value=d, description=self._day_description(run, rows[d], per_day[d]),
                                 default=(d == self.day))
            for d in self.days[:25]]
        tz_name = self._tz()
        day_slots = self.menu_slots()
        self.slot_select.options = []
        for s in day_slots:
            label, under = slot_option(parse_iso(s["start_utc"]), self.day, tz_name)
            self.slot_select.options.append(discord.SelectOption(label=label, description=under, value=s["slot_key"],
                                                                 default=(s["slot_key"] in ticked)))
        if not self.slot_select.options:                     # every slot of the day has started: Discord refuses
            self.slot_select.options = [discord.SelectOption(label="Every slot of this day has started", value="-")]
        self.slot_select.max_values = max(1, len(day_slots))
        day_open = day_accepts_signups(self.ctx, run, rows[self.day])
        self.slot_select.disabled = not day_open                  # a closed day keeps its ticks, read-only
        yours = "" if tz_name == SHARED_TZ else f", your time ({tz_display(tz_name)}) under each"
        self.slot_select.placeholder = (f"Tick every slot you can make on {day_label(self.day)} · ET{yours}"[:150]
                                        if day_open
                                        else f"{day_label(self.day)} (locked)")
        if not self.simple:
            self._sync_character(day_open)

    def menu_slots(self):
        """The slots of the picked day the menu lists: at most 25, and for an availability event only those that
        haven't started (each slot stays open until it starts). Ticks on the others are kept."""
        day_slots = [s for s in self.slots if s["slot_key"][:10] == self.day]
        if self.simple:
            now = self.ctx.now()
            day_slots = [s for s in day_slots if parse_iso(s["start_utc"]) > now]
        return day_slots[:25]

    def _sync_character(self, day_open):
        """The character dropdown shows the player's verified characters, with the one used on the edited day selected."""
        mine = ch.list_characters(self.ctx.db, self.user_id)
        if not mine:
            self.character_select.options = [discord.SelectOption(
                label="No verified character", value="-", description="Use /character add")]
            self.character_select.disabled = True
            self.character_select.placeholder = "Character (none)"
            return
        picked = self.ctx.db.chosen_character(self.run_id, self.day, self.user_id)
        self.character_select.options = [
            discord.SelectOption(label=ch.label(c)[:100], value=str(c["id"]),
                                 default=bool(picked) and picked["id"] == c["id"]) for c in mine]
        self.character_select.disabled = not day_open               # a closed day keeps its frozen character
        self.character_select.placeholder = (f"Character for {day_label(self.day)}" if day_open
                                             else f"{day_label(self.day)} character (locked)")

    def _character_line(self):
        char = self.ctx.db.chosen_character(self.run_id, self.day, self.user_id)
        if char:
            return f"Char ({day_label(self.day)}): **{ch.label(char)}**"
        if not ch.list_characters(self.ctx.db, self.user_id):
            return "Char: None verified (/character add)"
        return f"Char: Not set for {day_label(self.day)}"

    def _day_description(self, run, day_row, n_ticked):
        """Plain text for the day dropdown (Discord timestamps do not render inside dropdowns)."""
        state = day_state(self.ctx, run, day_row)
        if state == "open":
            cut = cutoff_of(day_row)
            text = f"{n_ticked} ticked · closes {local_clock(cut, SHARED_TZ, '')} ET"
            if self._tz() != SHARED_TZ:
                text += f" · yours {local_clock(cut, self._tz(), '')}"
            return text[:100]
        return f"{n_ticked} ticked · {state}"

    def _tz(self):
        return user_tz(self.ctx, self.user_id, self.run["guild_id"])

    def render(self, limit=1990):
        run = self.run
        db = self.ctx.db
        rows = db.run_days(self.run_id)
        picked = next(r for r in rows if r["day"] == self.day)
        player = db.get_player(self.user_id, self.fight_id)
        prog = player["prog_index"] if player else None
        keys = db.ticked_keys(self.run_id, self.user_id)

        day_lines = []
        for r in rows:
            if day_accepts_signups(self.ctx, run, r):
                day_lines.append(f"{day_label(r['day'])}: {discord.utils.format_dt(cutoff_of(r), 'R')}")
            else:
                day_lines.append(f"{day_label(r['day'])}: closed")
        closes = (f"closes {discord.utils.format_dt(cutoff_of(picked), 'R')}"
                  if day_accepts_signups(self.ctx, run, picked) else "closed")
        closes += f") · {sum(k[:10] == self.day for k in keys)} ticked"
        if self.simple:
            parts = [f"**{run['name']}** | Editing **{day_label(self.day)}** ({closes}",
                     f"Tick every slot you can make. Looking for groups of {run['party_size']}.",
                     f"Ticked: {len(keys)} slots | Cutoffs: " + " | ".join(day_lines)]
        else:
            parts = [] if split_roles(player["roles"] if player else "") else [NO_ROLES_WARNING]
            parts += [
                f"**{run['name']}** | Editing **{day_label(self.day)}** ({closes}",
                f"Prog: **{checkpoint_label(self.checkpoints, prog)}** | {self._character_line()}",
                f"Ticked: {len(keys)} slots | Cutoffs: " + " | ".join(day_lines)
            ]
        if not keys:
            parts.insert(0, NO_SLOTS_WARNING)
        parts += double_booking_lines(db.double_bookings(self.run_id, self.user_id, self.ctx.now()))
        parts += tick_lines(self.ctx, run, keys, limit=18) or ["• none"]
        return clip_message("\n".join(parts), limit)

    async def refresh(self, interaction, extra=""):
        self.sync()
        await interaction.response.edit_message(content=self.render(1990 - len(extra)) + extra, view=self)

    async def refresh_after_edit(self, interaction):
        """After a change to roles, prog or limits: tell the player if some of their days are already frozen."""
        note = snapshot_note(self.ctx, self.run, self.user_id)
        await self.refresh(interaction, extra=f"\nℹ {note}" if note else "")

    async def guard(self, interaction):
        """Stop edits once every day has closed (the menu can stay open for a while)."""
        ok, why = signup_open(self.ctx, self.run)
        if not ok:
            await interaction.response.edit_message(content=why, view=None)
            self.stop()
        else:
            freeze_closed_days(self.ctx)
        return ok

    async def guard_day(self, interaction):
        """Like guard, but also refuses the day being edited when that day alone has closed."""
        if not await self.guard(interaction):
            return False
        ok, why = signup_open(self.ctx, self.run, self.day)
        if not ok:
            await self.refresh(interaction, extra=f"\n⚠ {why}")
        return ok

    def reload_days(self):
        """Follow the event while the menu stays open: False when it was deleted (or lost every day), otherwise the
        day list is refreshed (days can be added or removed in /run edit) and a vanished current day is replaced."""
        db = self.ctx.db
        run = db.run(self.run_id)
        rows = db.run_days(self.run_id) if run else []
        if run is None or not rows:
            return False
        have = {r["day"] for r in rows}
        self.slots = db.run_slots(self.run_id)
        self.days = sorted({s["slot_key"][:10] for s in self.slots} & have)
        if not self.days:
            return False
        if self.day not in self.days:
            self.day = next((r["day"] for r in rows if r["day"] in self.days and day_accepts_signups(self.ctx, run, r)),
                            self.days[0])
        return True

    async def interaction_check(self, interaction):
        if str(interaction.user.id) != self.user_id:
            return False
        if not self.reload_days():
            await interaction.response.edit_message(content="This event no longer exists. Use /availability to see "
                                                            "what is open.", view=None)
            self.stop()
            return False
        return True


class ProgSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Prog checkpoint", min_values=1, max_values=1,
                         options=[discord.SelectOption(label="loading", value="0")], row=0)

    async def callback(self, interaction):
        v = self.view
        if await v.guard(interaction):
            v.ctx.db.upsert_player(v.user_id, v.display_name, prog_index=int(self.values[0]),
                                   fight_id=v.fight_id, now=v.ctx.now())
            await v.refresh_after_edit(interaction)


class DaySelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Day to edit", min_values=1, max_values=1,
                         options=[discord.SelectOption(label="loading", value="0")], row=1)

    async def callback(self, interaction):
        v = self.view
        v.day = self.values[0]
        await v.refresh(interaction)


class CharacterSelect(discord.ui.Select):
    """Which verified character the player brings on the day being edited (saved per day)."""

    def __init__(self):
        super().__init__(placeholder="Character", min_values=1, max_values=1,
                         options=[discord.SelectOption(label="loading", value="0")], row=2)

    async def callback(self, interaction):
        v = self.view
        if await v.guard_day(interaction):
            char = ch.get_character(v.ctx.db, v.user_id, int(self.values[0]))
            if char is None:
                return await v.refresh(interaction, extra="\n⚠ Invalid character.")
            v.ctx.db.upsert_player(v.user_id, v.display_name, now=v.ctx.now())
            v.ctx.db.set_signup_character(v.run_id, [v.day], v.user_id, char["id"])
            await v.refresh(interaction)


class SlotSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Slots", min_values=0, max_values=1,
                         options=[discord.SelectOption(label="loading", value="0")], row=3)

    async def callback(self, interaction):
        v = self.view
        if await v.guard_day(interaction):
            v.ctx.db.upsert_player(v.user_id, v.display_name, now=v.ctx.now())
            shown = {s["slot_key"] for s in v.menu_slots()}
            day = {s["slot_key"] for s in v.slots if s["slot_key"][:10] == v.day}
            kept = [k for k in v.ctx.db.ticked_keys(v.run_id, v.user_id) if k in day - shown]   # not in the menu: kept
            v.ctx.db.set_day_availability(v.run_id, v.user_id, v.day, list(self.values) + kept)
            await v.refresh(interaction)


class RolesButton(discord.ui.Button):
    """Turns the menu into the Roles page (toggle buttons, same message)."""
    def __init__(self):
        super().__init__(label="Roles", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        v = self.view
        if await v.guard(interaction):
            page = RolesPage(v)
            await interaction.response.edit_message(content=page.text(), view=page)


ROLES_PAGE_TEXT = ("**Roles you can play.** Click a role to turn it on (green) or off; every click is saved at once. "
                   "Pick every role you're willing to play, then press **← Back**.")


class RoleToggle(discord.ui.Button):
    def __init__(self, role, on, row):
        super().__init__(label=("✓ " if on else "") + role_label(role),
                         style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary, row=row)
        self.role = role

    async def callback(self, interaction):
        await self.view.toggle(interaction, self.role)


class RolesBackButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="← Back", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction):
        page = self.view
        page.stop()
        owner = page.owner
        if owner.is_finished():              # the menu timed out while the player was on this page: build it again
            day = owner.day
            owner = AvailabilityView(owner.ctx, owner.ctx.db.run(owner.run_id), owner.user_id, owner.display_name)
            if day in owner.days:
                owner.day = day
        await owner.refresh_after_edit(interaction)


class RolesPage(discord.ui.View):
    """The roles of /availability as toggle buttons in the menu's own message: nothing to submit, nothing that a click
    elsewhere cancels. At least one role stays on once the player has any."""

    def __init__(self, owner):
        super().__init__(timeout=owner.timeout)
        self.owner = owner
        player = owner.ctx.db.get_player(owner.user_id, owner.fight_id)
        have = set(split_roles(player["roles"])) if player else set()
        self.role_buttons = [RoleToggle(r, r in have, row=0 if i < 4 else 1) for i, r in enumerate(ROLES)]
        for b in self.role_buttons:
            self.add_item(b)
        self.back = RolesBackButton()
        self.add_item(self.back)

    def text(self, note=""):
        return ROLES_PAGE_TEXT + (f"\n{note}" if note else "")

    async def interaction_check(self, interaction):
        return await self.owner.interaction_check(interaction)

    async def toggle(self, interaction, role):
        v = self.owner
        if not await v.guard(interaction):
            return
        player = v.ctx.db.get_player(v.user_id, v.fight_id)
        have = set(split_roles(player["roles"])) if player else set()
        if role in have and len(have) == 1:
            return await interaction.response.edit_message(content=self.text("⚠ Keep at least one role on."), view=self)
        have ^= {role}
        v.ctx.db.upsert_player(v.user_id, v.display_name, roles=sorted(have), now=v.ctx.now())
        self.stop()                          # the new page takes over this message
        page = RolesPage(v)
        await interaction.response.edit_message(content=page.text(), view=page)


def can_pick_support(ctx, run, user_id):
    """Helpers of the event's fight may say who they'd like to support, unless organizers switched that off."""
    from .hub import helpers_of
    return str(user_id) in helpers_of(ctx, run) and ctx.db.support_picks_on(run["fight_id"], run["guild_id"])


class SupportButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="🤝 Support", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        v = self.view
        if await v.guard(interaction):
            page = SupportPage(v)
            await interaction.response.edit_message(content=page.text(), view=page)


class SupportPage(discord.ui.View):
    """Who a helper would like to support in this fight; in the menu's own message, saved at once, like RolesPage."""

    def __init__(self, owner):
        super().__init__(timeout=owner.timeout)
        self.owner = owner
        now = self.picked()
        self.who = discord.ui.UserSelect(
            placeholder="Pick a player", min_values=1, max_values=1, row=0,
            default_values=[discord.SelectDefaultValue(id=int(now), type=discord.SelectDefaultValueType.user)] if now else [])
        self.who.callback = self.choose
        self.clear = discord.ui.Button(label="Clear", style=discord.ButtonStyle.secondary, row=2, disabled=not now)
        self.clear.callback = self.forget
        for item in (self.who, RolesBackButton(), self.clear):
            self.add_item(item)

    def picked(self):
        run = self.owner.run
        return self.owner.ctx.db.support_picks(run["fight_id"], run["guild_id"]).get(self.owner.user_id, {}).get("player")

    def text(self, note=""):
        v, now = self.owner, self.picked()
        return (f"**Who would you like to support in {v.ctx.db.fight(v.fight_id)['name']}?**\n"
                "It's a wish, not a promise: you both need a time in common and roles that fit one party. It stays until "
                "you change it, for every event of this fight here.\n"
                f"Now: {f'<@{now}>' if now else 'nobody'}" + (f"\n{note}" if note else ""))

    async def interaction_check(self, interaction):
        return await self.owner.interaction_check(interaction)

    async def save(self, interaction, player_id):
        v = self.owner
        if not await v.guard(interaction):
            return
        run, note = v.run, "✅ Saved."
        if not can_pick_support(v.ctx, run, v.user_id):
            note = "⚠ This is not available to you any more."
        else:
            v.ctx.db.set_support_pick(run["fight_id"], run["guild_id"], v.user_id, player_id, v.ctx.now())
        self.stop()                          # the new page takes over this message
        page = SupportPage(v)
        await interaction.response.edit_message(content=page.text(note), view=page)

    async def choose(self, interaction):
        who = self.who.values[0]
        if getattr(who, "bot", False) or str(who.id) == self.owner.user_id:
            return await interaction.response.edit_message(content=self.text("⚠ Pick another player."), view=self)
        await self.save(interaction, who.id)

    async def forget(self, interaction):
        await self.save(interaction, None)


class LimitsButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Limits", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        v = self.view
        if await v.guard(interaction):
            player = v.ctx.db.get_player(v.user_id, v.fight_id)
            if not player or player["prog_index"] is None:
                return await v.refresh(interaction, extra="\n⚠ Pick prog first.")
            await interaction.response.send_modal(LimitsModal(v))


class TimezoneButton(discord.ui.Button):
    """Change the timezone right where the slots are picked; the signup is redrawn in the new times."""

    def __init__(self):
        super().__init__(label="🕒 Timezone", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction):
        from .panel import TimezoneView, timezone_text
        v = self.view
        await interaction.response.send_message(timezone_text(v.ctx, interaction), ephemeral=True,
                                                view=TimezoneView(v.ctx, interaction.user.id, interaction.guild_id,
                                                                  owner=v))


class DoneButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Done", style=discord.ButtonStyle.primary, row=4)

    async def callback(self, interaction):
        v = self.view
        v.stop()
        player = v.ctx.db.get_player(v.user_id, v.fight_id)
        blocking, other = [], []
        if not v.ctx.db.ticked_keys(v.run_id, v.user_id):
            blocking.append("no time slots selected")
        if not v.simple:
            if not split_roles(player["roles"] if player else ""):
                blocking.append("no roles selected")
            if not player or player["prog_index"] is None:
                other.append("no prog point selected")
        if blocking or other:
            log.warning("availability Done with missing data: user=%s run=%s missing=%s", v.user_id, v.run_id,
                        blocking + other)
        if blocking:
            done = ("\n\n⚠ **You are NOT signed up yet:** " + " and ".join(blocking) + ". "
                    "You cannot be put in a party until this is fixed. Run /availability to fix it.")
            if other:
                done += "\n⚠ Also: " + ", ".join(other) + "."
        elif other:
            done = "\n\n⚠ Saved, but you still have " + ", ".join(other) + ". Run /availability to fix it."
        else:
            done = "\n\nSaved. Run /availability to edit."
        await interaction.response.edit_message(content=v.render(1990 - len(done)) + done, view=None)


class LimitsModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Limits and playing lower")
        self.owner = view
        db = view.ctx.db
        lim = db.get_limits(view.run_id, view.user_id, view.ctx.cfg)
        prog = db.get_player(view.user_id, view.fight_id)["prog_index"]

        self.per_day = discord.ui.TextInput(
            label="Max parties per day",
            default=str(lim["max_per_day"]),
            max_length=2
        )

        self.per_run = None
        if view.ctx.cfg.get("enable_per_run_limit", False):
            self.per_run = discord.ui.TextInput(
                label="Max parties per run",
                default=str(lim["max_per_run"]),
                max_length=2
            )

        reachable = [c for c in view.checkpoints if c["idx"] <= prog][-25:]
        # Nothing saved yet: offer the lowest checkpoint. Once saved, show the saved choice (even "no lower"),
        # so opening the form to change only the per-day limit does not change it.
        current_min = (reachable[0]["idx"] if lim["is_default"]
                       else max(prog - lim["drop_checkpoints"], reachable[0]["idx"]))

        self.min_select = discord.ui.Select(
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=(
                        checkpoint_label(view.checkpoints, c["idx"])
                        + (" (my prog: no lower)" if c["idx"] == prog else "")
                    )[:100],
                    value=str(c["idx"]),
                    default=c["idx"] == current_min
                )
                for c in reachable
            ]
        )

        self.add_item(self.per_day)

        if self.per_run is not None:
            self.add_item(self.per_run)

        self.add_item(
            discord.ui.Label(
                text="Lowest checkpoint you accept",
                component=self.min_select,
                description="Pick your own prog if you never want to play lower."
            )
        )

    async def on_submit(self, interaction):
        v = self.owner

        try:
            per_day = int(self.per_day.value)
            per_run = int(self.per_run.value) if self.per_run is not None else 99
        except ValueError:
            await interaction.response.send_message(
                "Those need to be whole numbers.",
                ephemeral=True
            )
            return

        player = v.ctx.db.get_player(v.user_id, v.fight_id)
        prog = player["prog_index"] if player else None

        if prog is None:
            await interaction.response.send_message(
                "Pick your prog checkpoint first, then set your limits.",
                ephemeral=True
            )
            return

        drop = max(0, prog - int(self.min_select.values[0]))

        err = validate_limits(per_day, per_run, drop, len(v.checkpoints))
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return

        if await v.guard(interaction):
            v.ctx.db.upsert_player(
                v.user_id,
                v.display_name,
                now=v.ctx.now()
            )
            v.ctx.db.set_limits(
                v.run_id,
                v.user_id,
                v.ctx.cfg,
                max_per_day=per_day,
                max_per_run=per_run,
                drop_checkpoints=drop
            )
            await v.refresh_after_edit(interaction)



# ---------------------------------------------------------------- rating (private, ephemeral only)

def party_title(party):
    """'Mon 02 Nov 5:00 PM ET · party 1' (New York time, the same for everyone; short enough for a button label)."""
    return f"{_party_day(party)} {key_clock(party['slot_key'])} · party {party['party_index'] + 1}"


def _party_day(party):
    from .services import day_label
    return day_label(party["slot_key"][:10])


class RatePartyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rate:(?P<party>[0-9]+)"):
    """The "Rate party N" button in a party's thread. It survives bot restarts (the id carries the party)."""

    def __init__(self, party_id, label="Rate your party"):
        super().__init__(discord.ui.Button(label=label[:80], style=discord.ButtonStyle.primary,
                                           custom_id=f"rate:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await open_rating(interaction.client.ctx, interaction, self.party_id)


class RatePromptView(discord.ui.View):
    """One "Rate party N" button per party of the slot (Discord allows 25 buttons in a message)."""

    def __init__(self, parties):
        super().__init__(timeout=None)
        for p in list(parties)[:25]:
            self.add_item(RatePartyButton(p["id"], f"Rate party {p['party_index'] + 1}"))


async def open_rating(ctx, interaction, party_id):
    """Open the private rating view for one party, if this player was in it and ratings are open."""
    party = ctx.db.party(party_id)
    me = str(interaction.user.id)
    members = ctx.db.party_members(party_id) if party else []
    if party is None or party["status"] not in ("confirmed", "done") or me not in {m["discord_id"] for m in members}:
        await interaction.response.send_message("You were not in that party.", ephemeral=True)
        return
    why = time_reason(party, ctx.cfg, ctx.now(), run_cleanup_days(ctx.db, ctx.cfg, party["run_id"]))
    if why:
        await interaction.response.send_message(why, ephemeral=True)
        return
    view = RateView(ctx, party_id, me)
    await interaction.response.send_message(view.render(), view=view, ephemeral=True)


RATE_TEXT = [
    "Click **All good** if everything went well and you have no notes.",
    "Click **I have notes** if there were things to note for future parties.",
    "",
    "This feedback should be related to gameplay not the vibes. Was anyone not at the prog point? Did anything hold "
    "the party back from reaching the prog point? Such as consistent early wipes (players not clean in mechs before "
    "the prog point), tiredness, IRL distractions or unpreparedness.",
    "",
    "These are not speed prog parties so we are only looking to verify that people are meeting the party "
    "expectations. This info is used specifically to make sure proggers are matched with other proggers at a "
    "similar prog point. All feedback given is confidential and anonymous unless you identify yourself. Only admin "
    "and organizers will read what you share.",
]


class RateView(discord.ui.View):
    """Ephemeral: one tap for "All good", or a form ("I have notes") naming who fell short and why, plus how far the
    party got (dropdown)."""

    def __init__(self, ctx, party_id, user_id):
        super().__init__(timeout=900)
        self.ctx, self.party_id, self.user_id = ctx, party_id, str(user_id)
        self.notice = ""
        self.title = party_title(ctx.db.party(party_id))
        self.reset_buttons()

    def reset_buttons(self):
        self.clear_items()
        self.add_item(NobodyButton())
        self.add_item(HoldbackButton())
        self.add_item(FurthestSelect(self.ctx, self.party_id, self.user_id))

    def confirm_replace(self, n):
        self.clear_items()
        self.add_item(ReplaceReportsButton())
        self.add_item(KeepReportsButton())
        self.notice = (f"⚠ You already left {n} note(s) for this party. Answering **All good** removes them. "
                       "Replace them?")

    async def save_nobody(self, interaction):
        ok, why = submit_nobody(self.ctx, self.user_id, self.party_id)
        self.reset_buttons()
        self.notice = ("✅ Saved: the party met your expectations. Thanks! You can still change your answer."
                       if ok else f"⚠ {why} Nothing was saved.")
        await self.redraw(interaction)

    def render(self):
        db = self.ctx.db
        lines = [f"**{self.title}**", *RATE_TEXT]
        mine = db.holdbacks_by(self.party_id, self.user_id)
        if mine:
            lines.append("Your answer: " + "; ".join(
                f"<@{r['target_id']}> ({'you' if r['target_id'] == self.user_id else 'them'}) · "
                f"{HOLDBACK_REASONS[r['reason']][0]}" for r in mine))
        w = db.wrapup(self.party_id, self.user_id)
        if not mine and w and w["nobody"]:
            lines.append("Your answer: it met your expectations (you can still change it)")
        if w and w["reached_target"] is not None:
            lines.append("Reached the target: " + ("yes 🎯" if w["reached_target"] else "no"))
        if w and w["reached_idx"] is not None:
            party = db.party(self.party_id)
            cps = db.checkpoints(db.run(party["run_id"])["fight_id"])
            lines.append(f"Furthest point you reported: {checkpoint_label(cps, w['reached_idx'])}")
        if self.notice:
            lines.append(self.notice)
        return "\n".join(lines)[:1990]

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.user_id

    async def redraw(self, interaction):
        await interaction.response.edit_message(content=self.render(), view=self)


class NobodyButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="All good", emoji="👍", style=discord.ButtonStyle.success)

    async def callback(self, interaction):
        v = self.view
        _, why = check_rater(v.ctx.db, v.ctx.cfg, v.ctx.now(), v.user_id, v.party_id)
        if why:
            v.notice = f"⚠ {why} Nothing was saved."
            return await v.redraw(interaction)
        earlier = v.ctx.db.holdbacks_by(v.party_id, v.user_id)
        if earlier:                                     # reports exist: ask before throwing them away
            v.confirm_replace(len(earlier))
            return await v.redraw(interaction)
        await v.save_nobody(interaction)


class ReplaceReportsButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Yes, replace my reports", style=discord.ButtonStyle.danger)

    async def callback(self, interaction):
        await self.view.save_nobody(interaction)


class KeepReportsButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Keep my reports", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction):
        v = self.view
        v.reset_buttons()
        v.notice = "Kept your reports. Nothing changed."
        await v.redraw(interaction)


class FurthestSelect(discord.ui.Select):
    """Optional: how far the party got. Used when FFLogs cannot say; marked as players' claim until it is checked."""

    def __init__(self, ctx, party_id, user_id):
        party = ctx.db.party(party_id)
        cps = sorted(ctx.db.checkpoints(ctx.db.run(party["run_id"])["fight_id"]), key=lambda c: c["idx"])
        if len(cps) > 25:                               # a select holds 25: the ones around the party's target
            at = next((i for i, c in enumerate(cps) if c["idx"] == party["target_idx"]), 0)
            start = max(0, min(at - 12, len(cps) - 25))
            cps = cps[start:start + 25]
        w = ctx.db.wrapup(party_id, user_id)
        mine = w["reached_idx"] if w else None
        super().__init__(placeholder="How far did the party get? (optional)", row=1, min_values=1, max_values=1,
                         options=[discord.SelectOption(label=checkpoint_label(cps, c["idx"])[:100], value=str(c["idx"]),
                                                       default=c["idx"] == mine) for c in cps])

    async def callback(self, interaction):
        v = self.view
        ok, why = submit_furthest(v.ctx, v.user_id, v.party_id, int(self.values[0]))
        v.notice = "✅ Saved." if ok else f"⚠ {why} Nothing was saved."
        v.reset_buttons()
        await v.redraw(interaction)


class HoldbackButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="I have notes", emoji="📝", style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        v = self.view
        _, why = check_rater(v.ctx.db, v.ctx.cfg, v.ctx.now(), v.user_id, v.party_id)
        if why:
            v.notice = f"⚠ {why}"
            return await v.redraw(interaction)
        await interaction.response.send_modal(HoldbackModal(v, v.ctx, v.party_id, v.user_id))


class HoldbackModal(discord.ui.Modal):
    """Who fell short (yourself included), why, and an optional note. Organizers see it without the reporter's name."""

    def __init__(self, view, ctx, party_id, user_id):
        super().__init__(title="What fell short?")
        self.view, self.ctx, self.party_id, self.user_id = view, ctx, party_id, str(user_id)
        members = ctx.db.party_members(party_id)[:25]
        before = ctx.db.holdbacks_by(party_id, user_id)
        named = {r["target_id"] for r in before}
        self.players = discord.ui.Select(
            min_values=1, max_values=max(1, len(members)),
            options=[discord.SelectOption(
                label=((ctx.db.get_player(m["discord_id"]) or {"display_name": "Player"})["display_name"]
                       + " · " + role_label(m["role"]) + (" (you)" if m["discord_id"] == self.user_id else ""))[:100],
                value=m["discord_id"], default=m["discord_id"] in named) for m in members])
        last = before[-1]["reason"] if before else None
        self.reason = discord.ui.Select(
            min_values=1, max_values=1,
            options=[discord.SelectOption(label=label, value=key, default=key == last)
                     for key, (label, _) in HOLDBACK_REASONS.items()])
        self.note = discord.ui.TextInput(style=discord.TextStyle.paragraph, required=False, max_length=MAX_NOTE,
                                         default=(before[-1]["note"] if before else None) or None,
                                         placeholder="Anything organizers should know?")
        self.add_item(discord.ui.Label(text="Who fell short?", component=self.players))
        self.add_item(discord.ui.Label(text="Why?", component=self.reason,
                                       description="One reason per submit. Submit again for another reason."))
        self.add_item(discord.ui.Label(text="Details (optional)", component=self.note))

    async def on_submit(self, interaction):
        ok, why = submit_holdbacks(self.ctx, self.user_id, self.party_id, self.players.values,
                                   self.reason.values[0], self.note.value)
        if ok:
            self.view.notice = "✅ Saved. Organizers see it without your name."
        await interaction.response.send_message(
            "Thanks. Naming the same player again replaces your earlier report on them."
            if ok else f"⚠ {why} Nothing was saved.", ephemeral=True)


class RateListView(discord.ui.View):
    """For /rate: one button per party the player can still rate."""

    def __init__(self, ctx, parties):
        super().__init__(timeout=900)
        self.ctx = ctx
        for p in parties[:20]:
            self.add_item(RateListButton(p["party_id"], party_title(p)))


class RateListButton(discord.ui.Button):
    def __init__(self, party_id, label):
        super().__init__(label=label[:80], style=discord.ButtonStyle.primary)
        self.party_id = party_id

    async def callback(self, interaction):
        await open_rating(self.view.ctx, interaction, self.party_id)

def double_booking_lines(clashes):
    """Warning lines for slots that overlap a slot the player ticked in another event."""
    if not clashes:
        return []
    shown = [f"{et_dated(parse_iso(start))} (also in **{name}**)" for start, name in clashes[:4]]
    more = f" and {len(clashes) - 4} more" if len(clashes) > 4 else ""
    return ["⚠ **Double-booked:** you ticked these at the same time as another event: " + "; ".join(shown) + more
            + ". You can only play one of them."]


class RunPickerView(discord.ui.View):
    """Several events take signups at once: the player picks which one this command is about."""

    def __init__(self, runs, user_id, on_pick):
        super().__init__(timeout=300)
        self.user_id, self.on_pick = user_id, on_pick
        self.by_id = {str(r["id"]): r for r in runs[:25]}
        select = discord.ui.Select(
            placeholder="Which event?", min_values=1, max_values=1,
            options=[discord.SelectOption(label=r["name"][:100], value=str(r["id"])) for r in runs[:25]])
        select.callback = self._picked
        self.add_item(select)
        self.select = select

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This picker is not yours.", ephemeral=True)
            return False
        return True

    async def _picked(self, interaction):
        run = self.by_id.get(self.select.values[0])
        self.stop()
        await self.on_pick(interaction, run)
