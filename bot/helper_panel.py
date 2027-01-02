"""/helper: the helpers hub. Everyone who helps, with the fights they help with and who they'd like to support; one
page per helper to edit that; and each fight's settings (helper role, players who need support, support picks on/off).

The functions at the top do the work and return the text to show; the views below call them. A helper is someone
granted by an organizer here or a holder of the fight's helper role (see `handlers.role_helper_ids`). A player who
needs support is seated with that many helpers or higher-prog players (see the README and the solver's needs_support).
"""
import discord

from . import handlers
from .db import parse_iso

MAX_NEED = 4
PAGE = 10                                            # helpers per page of the hub


# ---------------------------------------------------------------- who helps with what

def short(fight):
    return fight["short_name"] or fight["name"]


def helper_fights(ctx, guild_id):
    """{discord id: {fight id: "granted" or "role"}} for everyone who counts as a helper in this server."""
    out = {}
    for f in ctx.db.fights():
        role = ctx.db.helper_role(f["id"], guild_id)
        holders = (ctx.role_members(guild_id, role) or ()) if role is not None and ctx.role_members else ()
        for did in holders:
            out.setdefault(str(did), {})[f["id"]] = "role"
        for did in ctx.db.helper_ids(f["id"], guild_id):
            out.setdefault(did, {})[f["id"]] = "granted"
    return out


def pick_text(ctx, pick, ignored, on):
    """'🤝 supports @Totty (picked 12 days ago)', and whether it counts."""
    when = discord.utils.format_dt(parse_iso(pick["picked_utc"]), "R")
    state = " · **ignored**" if ignored else " · picks are off for this fight" if not on else ""
    return f"🤝 supports <@{pick['player']}> (picked {when}){state}"


def not_ready(ctx, did, fight_id):
    """A helper without roles or prog for a fight is left out of its exports."""
    p = ctx.db.get_player(did, fight_id)
    return p is None or not p["roles"] or p["prog_index"] is None


def set_fights(ctx, guild_id, did, fight_ids, by):
    """Make `did` a granted helper of exactly these fights."""
    have = {f["id"] for f in ctx.db.fights() if did in ctx.db.helper_ids(f["id"], guild_id)}
    for fid in set(fight_ids) - have:
        ctx.db.grant_helper(fid, guild_id, did, by, ctx.now())
    for fid in have - set(fight_ids):
        ctx.db.revoke_helper(fid, guild_id, did)


# ---------------------------------------------------------------- a fight's settings (text out)


def flag(ctx, fight, guild_id, member, helpers, required, by):
    if not 1 <= helpers <= 7:
        return "Helpers must be between 1 and 7."
    ctx.db.set_support_need(fight["id"], guild_id, member.id, helpers, required, by, ctx.now())
    cap = ctx.cfg.get("max_helpers_per_party")
    note = (f" The solver caps helpers per party at {cap}, so the rest has to come from players with a higher prog."
            if cap is not None and helpers > cap else "")
    return (f"<@{member.id}> will be seated with {helpers} helper(s) or higher-prog player(s) "
            f"({'required: left out if it cannot be met' if required else 'preferred: the solver tries its best'})."
            + note + " Export again to send it to the solver.")


def unflag(ctx, fight, guild_id, did):
    return (f"<@{did}> no longer needs support." if ctx.db.clear_support_need(fight["id"], guild_id, did)
            else f"<@{did}> had no support need.")


def set_role(ctx, fight, guild_id, role, by):
    ctx.db.set_helper_role(fight["id"], guild_id, role.id, by, ctx.now())
    return f"Everyone with {role.mention} now counts as a helper for {fight['name']}."


def clear_role(ctx, fight, guild_id):
    return ("The helper role is cleared." if ctx.db.clear_helper_role(fight["id"], guild_id)
            else "No helper role was set.")


def render(ctx, fight, guild_id, notice=""):
    db = ctx.db
    role_id, needs = db.helper_role(fight["id"], guild_id), db.support_needs(fight["id"], guild_id)
    lines = [f"**Helper settings · {fight['name']}**"]
    if role_id is None:
        lines.append("Helper role: not set")
    else:
        members = ctx.role_members(guild_id, role_id) if ctx.role_members else None
        lines.append(f"Helper role: <@&{role_id}> · " + (f"{len(members)} member(s)" if members is not None else
                     "⚠ the bot cannot read role members; turn on the Server Members Intent (MEMBERS_INTENT=1)"))
    if role_id is not None and ctx.role_members:
        holders = {str(d) for d in (ctx.role_members(guild_id, role_id) or ())}
        granted = db.helper_ids(fight["id"], guild_id)
        lacking = sorted(granted - holders)
        if lacking:
            lines.append("⚠ Granted but without the role (they still count): " + ", ".join(f"<@{d}>" for d in lacking))
        if holders - granted:
            lines.append(f"{len(holders - granted)} role holder(s) are not granted by hand; they count as helpers anyway.")
    lines.append("Needs support: " + (", ".join(f"<@{d}> ×{n['helpers']}" + (" (required)" if n["required"] else "")
                                               for d, n in sorted(needs.items())) or "nobody"))
    lines.append("Support picks: " + ("on, helpers can say who they'd like to support" if db.support_picks_on(fight["id"], guild_id)
                                      else "**off**, every pick for this fight is ignored"))
    if notice:
        lines.append("\n" + notice)
    lines.append("\nA helper, or anyone with a higher prog, counts as company for a player who needs support.")
    return "\n".join(lines)[:1990]


# ---------------------------------------------------------------- the hub

class _Panel(discord.ui.View):
    """A page of /helper: belongs to the organizer who opened it; `go` swaps the message to another page."""
    def __init__(self, ctx, user_id, guild_id):
        super().__init__(timeout=900)
        self.ctx, self.user_id, self.guild_id = ctx, user_id, guild_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This panel is not yours. Use /helper.", ephemeral=True)
            return False
        return True

    async def go(self, interaction, page):
        self.stop()
        await interaction.response.edit_message(content=page.text(), view=page, allowed_mentions=discord.AllowedMentions.none())

    def button(self, label, callback, row, style=discord.ButtonStyle.secondary, disabled=False):
        b = discord.ui.Button(label=label, row=row, style=style, disabled=disabled)
        b.callback = callback
        self.add_item(b)
        return b


class HelpersHub(_Panel):
    """Everyone who helps, by name; `fight_id` shows one fight only."""
    def __init__(self, ctx, interaction, fight_id=None, at=0, notice=""):
        super().__init__(ctx, interaction.user.id, interaction.guild_id)
        self.fight_id, self.notice, self.names = fight_id, notice, Names(ctx, interaction)
        everyone = helper_fights(ctx, self.guild_id)
        self.people = sorted(((d, f) for d, f in everyone.items() if fight_id is None or fight_id in f),
                             key=lambda p: (self.names(p[0]).lower(), p[0]))
        self.last = max(len(self.people) - 1, 0) // PAGE
        self.at = min(max(at, 0), self.last)
        self.shown = self.people[self.at * PAGE:(self.at + 1) * PAGE]
        fights = ctx.db.fights()
        self.pick = self.filter = None
        if self.shown:
            self.pick = discord.ui.Select(placeholder="Pick a helper to edit", row=0, options=[
                discord.SelectOption(label=self.names(d)[:100], value=d,
                                     description=", ".join(short(f) for f in fights if f["id"] in fs)[:100])
                for d, fs in self.shown])
            self.pick.callback = self.picked
            self.add_item(self.pick)
        if len(fights) > 1:
            self.filter = discord.ui.Select(placeholder="Filter by fight", row=1, options=[
                discord.SelectOption(label="Every fight", value="0", default=fight_id is None),
                *(discord.SelectOption(label=f["name"][:100], value=str(f["id"]), default=f["id"] == fight_id)
                  for f in fights[:24])])
            self.filter.callback = self.filtered
            self.add_item(self.filter)
        self.button("➕ Add helpers", self.add, 2, discord.ButtonStyle.primary)
        self.button("⚙ Fight settings", self.settings, 2)
        if self.last:
            self.button("◀", self.back, 2, disabled=self.at == 0)
            self.button("▶", self.forward, 2, disabled=self.at == self.last)

    def text(self):
        db, gid = self.ctx.db, self.guild_id
        fights = db.fights()
        picks = {f["id"]: (db.support_picks(f["id"], gid), db.ignored_pickers(f["id"], gid), db.support_picks_on(f["id"], gid))
                 for f in fights}
        what = f" · {db.fight(self.fight_id)['name']}" if self.fight_id else ""
        lines = [f"**Helpers{what}** · {len(self.people)} {'person' if len(self.people) == 1 else 'people'}"
                 + (f" · page {self.at + 1} of {self.last + 1}" if self.last else "")]
        for did, fs in self.shown:
            mine = [f for f in fights if f["id"] in fs and self.fight_id in (None, f["id"])]
            lines.append(f"<@{did}> · " + ", ".join(short(f) + (" (role)" if fs[f["id"]] == "role" else "") for f in mine))
            for f in mine[:6]:                                             # a message holds 2000 characters
                chosen, ignored, on = picks[f["id"]]
                if did in chosen:
                    lines.append(f"-# {short(f)}: {pick_text(self.ctx, chosen[did], did in ignored, on)}")
            unready = [short(f) for f in mine if not_ready(self.ctx, did, f["id"])]
            if unready:
                lines.append(f"-# ⚠ no roles or prog yet for {', '.join(unready)}, so they can't be seated")
        if not self.people:
            lines.append("Nobody yet. Press **➕ Add helpers**.")
        out, tail = "", f"\n\n{self.notice}" if self.notice else ""
        for i, line in enumerate(lines):                                   # whole lines only, so no mention is cut in half
            if len(out) + len(line) + len(tail) > 1900:
                out += "\n… pick a helper below to see the rest"
                break
            out += ("\n" if i else "") + line
        return out + tail

    async def turn(self, interaction, step):
        await self.go(interaction, HelpersHub(self.ctx, interaction, self.fight_id, self.at + step))

    async def back(self, interaction):
        await self.turn(interaction, -1)

    async def forward(self, interaction):
        await self.turn(interaction, 1)

    async def filtered(self, interaction):
        await self.go(interaction, HelpersHub(self.ctx, interaction, int(self.filter.values[0]) or None))

    async def picked(self, interaction):
        await self.go(interaction, HelperPage(self.ctx, interaction, self.pick.values[0], self.fight_id, self.at))

    async def settings(self, interaction):
        fid = self.fight_id or self.ctx.db.fights()[0]["id"]
        await self.go(interaction, FightSettings(self.ctx, fid, interaction.user.id, interaction.guild_id))

    async def add(self, interaction):
        await interaction.response.send_modal(AddHelpersModal(self))


class AddHelpersModal(discord.ui.Modal):
    def __init__(self, hub):
        super().__init__(title="Add helpers")
        self.hub = hub
        fights = hub.ctx.db.fights()[:25]
        self.who = discord.ui.UserSelect(min_values=1, max_values=10)
        self.fights = discord.ui.Select(min_values=1, max_values=len(fights), options=[
            discord.SelectOption(label=f["name"][:100], value=str(f["id"]), default=len(fights) == 1 or f["id"] == hub.fight_id)
            for f in fights])
        self.add_item(discord.ui.Label(text="Players", component=self.who))
        self.add_item(discord.ui.Label(text="Fights they help with", component=self.fights))

    async def on_submit(self, interaction):
        hub, ctx = self.hub, self.hub.ctx
        people = [m for m in self.who.values if not getattr(m, "bot", False)]
        for m in people:
            for fid in self.fights.values:
                ctx.db.grant_helper(int(fid), hub.guild_id, m.id, interaction.user.id, ctx.now())
        names = ", ".join(short(ctx.db.fight(int(f))) for f in self.fights.values)
        note = (f"✅ Added for {names}: " + ", ".join(f"<@{m.id}>" for m in people)) if people else "Bots cannot be helpers."
        await hub.go(interaction, HelpersHub(ctx, interaction, hub.fight_id, hub.at, note))


class HelperPage(_Panel):
    """One helper: the fights they help with, who they'd like to support, and ignoring that."""
    def __init__(self, ctx, interaction, did, fight_id=None, at=0, notice=""):
        super().__init__(ctx, interaction.user.id, interaction.guild_id)
        self.did, self.fight_id, self.at, self.notice = did, fight_id, at, notice
        self.all = ctx.db.fights()[:25]
        self.helps = helper_fights(ctx, self.guild_id).get(did, {})
        self.picks = {f["id"]: ctx.db.support_picks(f["id"], self.guild_id).get(did) for f in self.all}
        self.ignored = {f["id"] for f in self.all if did in ctx.db.ignored_pickers(f["id"], self.guild_id)}
        names = Names(ctx, interaction)
        self.fights = discord.ui.Select(placeholder="Fights they help with", row=0, min_values=0, max_values=len(self.all), options=[
            discord.SelectOption(label=f["name"][:100], value=str(f["id"]), default=self.helps.get(f["id"]) == "granted",
                                 description="Already a helper through the helper role" if self.helps.get(f["id"]) == "role" else None)
            for f in self.all])
        self.fights.callback = self.fights_picked
        self.add_item(self.fights)
        mine = [f for f in self.all if f["id"] in self.helps or self.picks[f["id"]] or f["id"] in self.ignored]
        self.ignore = None
        if mine:
            self.ignore = discord.ui.Select(
                placeholder="Ignore who they picked in…", row=1, min_values=0, max_values=len(mine), options=[
                    discord.SelectOption(label=f"Ignore their {short(f)} pick"[:100], value=str(f["id"]),
                                         default=f["id"] in self.ignored,
                                         description=(f"Now: {names(self.picks[f['id']]['player'])}" if self.picks[f["id"]]
                                                      else "Nobody picked")[:100]) for f in mine])
            self.ignore.callback = self.ignore_picked
            self.add_item(self.ignore)
        self.button("← Helpers", self.back, 2, discord.ButtonStyle.primary)
        self.button("Remove as helper", self.remove, 2, discord.ButtonStyle.danger, disabled="granted" not in self.helps.values())

    def text(self):
        db, lines = self.ctx.db, [f"**Helper** <@{self.did}>"]
        for f in self.all:
            fid, pick = f["id"], self.picks[f["id"]]
            if fid not in self.helps:
                continue
            line = f"**{short(f)}**" + (" (through the helper role)" if self.helps[fid] == "role" else "")
            line += " · " + (pick_text(self.ctx, pick, fid in self.ignored, db.support_picks_on(fid, self.guild_id)) if pick
                             else "nobody picked to support" + (" · **picks ignored**" if fid in self.ignored else ""))
            lines.append(line + (" · ⚠ no roles or prog yet" if not_ready(self.ctx, self.did, fid) else ""))
        if not self.helps:
            lines.append("Not a helper for any fight.")
        lines.append("-# An ignored pick stays ignored when they pick someone else. They are not told.")
        if "role" in self.helps.values():
            lines.append("-# Someone with the helper role stays a helper until they lose the role.")
        if self.notice:
            lines.append("\n" + self.notice)
        return "\n".join(lines)[:1990]

    async def again(self, interaction, notice):
        await self.go(interaction, HelperPage(self.ctx, interaction, self.did, self.fight_id, self.at, notice))

    async def fights_picked(self, interaction):
        offered = {f["id"] for f in self.all}
        other = {f["id"] for f in self.ctx.db.fights() if f["id"] not in offered
                 and self.did in self.ctx.db.helper_ids(f["id"], self.guild_id)}          # not in the dropdown: untouched
        set_fights(self.ctx, self.guild_id, self.did, {int(v) for v in self.fights.values} | other, interaction.user.id)
        await self.again(interaction, "✅ Saved.")

    async def ignore_picked(self, interaction):
        for o in self.ignore.options:
            self.ctx.db.ignore_picker(int(o.value), self.guild_id, self.did, o.value in self.ignore.values,
                                      interaction.user.id, self.ctx.now())
        await self.again(interaction, "✅ Saved.")

    async def remove(self, interaction):
        set_fights(self.ctx, self.guild_id, self.did, (), interaction.user.id)
        await self.go(interaction, HelpersHub(self.ctx, interaction, self.fight_id, self.at,
                                              f"<@{self.did}> was removed as a helper from every fight."))

    async def back(self, interaction):
        await self.go(interaction, HelpersHub(self.ctx, interaction, self.fight_id, self.at))


class FightSettings(_Panel):
    """One fight: its helper role, the players who need support, and support picks on or off."""
    def __init__(self, ctx, fight_id, user_id, guild_id):
        super().__init__(ctx, user_id, guild_id)
        self.fight_id, self.notice = fight_id, ""
        fights = ctx.db.fights()
        self.fight_select = None
        if len(fights) > 1:
            self.fight_select = discord.ui.Select(
                placeholder="Fight", row=0, min_values=1, max_values=1,
                options=[discord.SelectOption(label=f["name"][:100], value=str(f["id"])) for f in fights[:25]])
            self.fight_select.callback = self.fight_picked
            self.add_item(self.fight_select)
        self.role_select = discord.ui.RoleSelect(placeholder="Helper role: everyone with it is a helper", row=1,
                                                 min_values=1, max_values=1)
        self.role_select.callback = self.role_picked
        self.remove = discord.ui.Select(placeholder="No longer needs support", row=2, min_values=1,
                                        max_values=1, options=[discord.SelectOption(label="loading", value="-")])
        self.remove.callback = self.remove_picked
        self.add_item(self.role_select)
        self.add_item(self.remove)
        self.button("← Helpers", self.back, 3, discord.ButtonStyle.primary)
        self.flag_button = self.button("Needs support…", self.open_flag, 3)
        self.clear_role_button = self.button("Clear helper role", self.clear_the_role, 3)
        self.picks_button = self.button("Support picks", self.switch_picks, 3)
        self.sync()

    @property
    def fight(self):
        return self.ctx.db.fight(self.fight_id)

    def sync(self):
        db, fid = self.ctx.db, self.fight_id
        if self.fight_select:
            for o in self.fight_select.options:
                o.default = o.value == str(fid)
        options = [discord.SelectOption(label=f"{name_of(self.ctx, d)} · needs {n['helpers']}"[:100], value=d)
                   for d, n in sorted(db.support_needs(fid, self.guild_id).items())]
        self.remove.options = options[:25] or [discord.SelectOption(label="Nobody needs support", value="-")]
        self.remove.disabled = not options
        self.clear_role_button.disabled = db.helper_role(fid, self.guild_id) is None
        self.picks_button.label = ("Turn support picks off" if db.support_picks_on(fid, self.guild_id) else "Turn support picks on")

    def text(self):
        return render(self.ctx, self.fight, self.guild_id, self.notice)

    async def redraw(self, interaction, notice=""):
        self.notice = notice
        self.sync()
        await interaction.response.edit_message(content=self.text(), view=self)

    async def back(self, interaction):
        await self.go(interaction, HelpersHub(self.ctx, interaction))

    async def fight_picked(self, interaction):
        self.fight_id = int(self.fight_select.values[0])
        await self.redraw(interaction)

    async def role_picked(self, interaction):
        await self.redraw(interaction, set_role(self.ctx, self.fight, self.guild_id, self.role_select.values[0],
                                                interaction.user.id))

    async def clear_the_role(self, interaction):
        await self.redraw(interaction, clear_role(self.ctx, self.fight, self.guild_id))

    async def remove_picked(self, interaction):
        did = self.remove.values[0]
        await self.redraw(interaction, unflag(self.ctx, self.fight, self.guild_id, did) if did != "-" else "")

    async def switch_picks(self, interaction):
        db, key = self.ctx.db, (self.fight_id, self.guild_id)
        db.switch_support_picks(*key, not db.support_picks_on(*key), interaction.user.id, self.ctx.now())
        await self.redraw(interaction, "✅ Saved.")

    async def open_flag(self, interaction):
        await interaction.response.send_modal(SupportModal(self))


def name_of(ctx, did):
    return ctx.db.player_display_name(did) or f"player {did}"


class Names:
    """Display names for dropdowns (which do not render mentions): the signup's, else the server's when known."""
    def __init__(self, ctx, interaction):
        self.ctx, self.guild, self.seen = ctx, getattr(interaction, "guild", None), {}

    def __call__(self, did):
        if did not in self.seen:
            member = self.guild.get_member(int(did)) if self.guild and not self.ctx.db.player_display_name(did) else None
            self.seen[did] = member.display_name if member else name_of(self.ctx, did)
        return self.seen[did]


class SupportModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Needs support")
        self.owner = view
        self.who = discord.ui.UserSelect(min_values=1, max_values=1)
        self.count = discord.ui.Select(min_values=1, max_values=1, options=[
            discord.SelectOption(label=f"{n} helper{'s' if n > 1 else ''}", value=str(n), default=n == 1)
            for n in range(1, MAX_NEED + 1)])
        self.mode = discord.ui.Select(min_values=1, max_values=1, options=[
            discord.SelectOption(label="Preferred", value="soft", default=True,
                                 description="The solver tries its best and still seats them without."),
            discord.SelectOption(label="Required", value="hard",
                                 description="Leave them out if the helpers cannot be found.")])
        self.add_item(discord.ui.Label(text="Player", component=self.who))
        self.add_item(discord.ui.Label(text="Seat them with", component=self.count,
                                       description="Helpers or players with a higher prog."))
        self.add_item(discord.ui.Label(text="How strict", component=self.mode))

    async def on_submit(self, interaction):
        v = self.owner
        member = self.who.values[0]
        if getattr(member, "bot", False):
            return await v.redraw(interaction, "Bots do not play.")
        note = flag(v.ctx, v.fight, v.guild_id, member, int(self.count.values[0]), self.mode.values[0] == "hard", interaction.user.id)
        await v.redraw(interaction, note)


# ---------------------------------------------------------------- /helper

async def start(ctx, interaction, content=None):
    if not await handlers.require_organizer(ctx, interaction):
        return
    if not ctx.db.fights():
        return await handlers.say(interaction, "No fights are set up yet.")
    fight = ctx.db.find_fight(content) if content else None
    if content and fight is None:
        return await handlers.say(interaction, f"No fight called '{content}'.")
    view = HelpersHub(ctx, interaction, fight["id"] if fight else None)
    await interaction.response.send_message(view.text(), view=view, ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())
