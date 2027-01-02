"""/helper: the helpers hub. Everyone who helps, with the fights they help with, and the players who need support; a page
per helper to edit their fights, and a page per fight for the players who need support and for the helper role.

The functions at the top do the work and return the text to show; the views below call them. A helper is someone
granted by an organizer here or a holder of the fight's helper role (see `handlers.role_helper_ids`). A player who
needs support is seated with that many helpers or higher-prog players (see the README and the solver's needs_support).
"""
import discord

from . import handlers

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


def role_text(ctx, fight, guild_id):
    db, role_id = ctx.db, ctx.db.helper_role(fight["id"], guild_id)
    lines = [f"**Helper role · {fight['name']}**"]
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
    lines.append("-# Everyone with the role counts as a helper for this fight.")
    return "\n".join(lines)


def need_text(did, need):
    return f"<@{did}> ×{need['helpers']}" + (" (required)" if need["required"] else "")


def needs_text(ctx, fight, guild_id):
    needs = ctx.db.support_needs(fight["id"], guild_id)
    return "\n".join([f"**Needs support · {fight['name']}**",
                      ", ".join(need_text(d, n) for d, n in sorted(needs.items())) or "Nobody.",
                      "-# The solver seats them with that many helpers, or players with a higher prog."])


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
        self.button("🆘 Needs support", self.needs, 2)
        self.button("⚙ Helper role", self.role, 2)
        if self.last:
            self.button("◀", self.back, 3, disabled=self.at == 0)
            self.button("▶", self.forward, 3, disabled=self.at == self.last)

    def text(self):
        db, gid = self.ctx.db, self.guild_id
        fights = db.fights()
        what = f" · {db.fight(self.fight_id)['name']}" if self.fight_id else ""
        lines = [f"**Helpers{what}** · {len(self.people)} {'person' if len(self.people) == 1 else 'people'}"
                 + (f" · page {self.at + 1} of {self.last + 1}" if self.last else "")]
        for did, fs in self.shown:
            mine = [f for f in fights if f["id"] in fs and self.fight_id in (None, f["id"])]
            lines.append(f"<@{did}> · " + ", ".join(short(f) + (" (role)" if fs[f["id"]] == "role" else "") for f in mine))
            unready = [short(f) for f in mine if not_ready(self.ctx, did, f["id"])]
            if unready:
                lines.append(f"-# ⚠ no roles or prog yet for {', '.join(unready)}, so they can't be seated")
        if not self.people:
            lines.append("Nobody yet. Press **➕ Add helpers**.")
        tail = ""
        for f in fights:
            needs = sorted(db.support_needs(f["id"], gid).items()) if self.fight_id in (None, f["id"]) else []
            if needs and len(tail) < 500:
                more = f" and {len(needs) - 8} more" if len(needs) > 8 else ""
                tail += f"\n**Needs support in {short(f)}:** " + ", ".join(need_text(d, n) for d, n in needs[:8]) + more
        tail = (f"\n{tail}" if tail else "") + (f"\n\n{self.notice}" if self.notice else "")
        out = ""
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

    async def needs(self, interaction):
        await self.go(interaction, NeedsSupportPage(self.ctx, interaction, self.fight_id))

    async def role(self, interaction):
        await self.go(interaction, HelperRolePage(self.ctx, interaction, self.fight_id))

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
    """One helper: the fights they help with."""
    def __init__(self, ctx, interaction, did, fight_id=None, at=0, notice=""):
        super().__init__(ctx, interaction.user.id, interaction.guild_id)
        self.did, self.fight_id, self.at, self.notice = did, fight_id, at, notice
        self.all = ctx.db.fights()[:25]
        self.helps = helper_fights(ctx, self.guild_id).get(did, {})
        self.fights = discord.ui.Select(placeholder="Fights they help with", row=0, min_values=0, max_values=len(self.all), options=[
            discord.SelectOption(label=f["name"][:100], value=str(f["id"]), default=self.helps.get(f["id"]) == "granted",
                                 description="Already a helper through the helper role" if self.helps.get(f["id"]) == "role" else None)
            for f in self.all])
        self.fights.callback = self.fights_picked
        self.add_item(self.fights)
        self.button("← Helpers", self.back, 2, discord.ButtonStyle.primary)
        self.button("Remove as helper", self.remove, 2, discord.ButtonStyle.danger, disabled="granted" not in self.helps.values())

    def text(self):
        lines = [f"**Helper** <@{self.did}>"]
        for f in self.all:
            if f["id"] in self.helps:
                lines.append(f"**{short(f)}**" + (" (through the helper role)" if self.helps[f["id"]] == "role" else "")
                             + (" · ⚠ no roles or prog yet" if not_ready(self.ctx, self.did, f["id"]) else ""))
        if not self.helps:
            lines.append("Not a helper for any fight.")
        if "role" in self.helps.values():
            lines.append("-# Someone with the helper role stays a helper until they lose the role.")
        if self.notice:
            lines.append("\n" + self.notice)
        return "\n".join(lines)[:1990]

    async def fights_picked(self, interaction):
        offered = {f["id"] for f in self.all}
        other = {f["id"] for f in self.ctx.db.fights() if f["id"] not in offered
                 and self.did in self.ctx.db.helper_ids(f["id"], self.guild_id)}          # not in the dropdown: untouched
        set_fights(self.ctx, self.guild_id, self.did, {int(v) for v in self.fights.values} | other, interaction.user.id)
        await self.go(interaction, HelperPage(self.ctx, interaction, self.did, self.fight_id, self.at, "✅ Saved."))

    async def remove(self, interaction):
        set_fights(self.ctx, self.guild_id, self.did, (), interaction.user.id)
        await self.go(interaction, HelpersHub(self.ctx, interaction, self.fight_id, self.at,
                                              f"<@{self.did}> was removed as a helper from every fight."))

    async def back(self, interaction):
        await self.go(interaction, HelpersHub(self.ctx, interaction, self.fight_id, self.at))


class _FightPage(_Panel):
    """A page about one fight, with a dropdown to switch fights. `came_from`: the hub's filter, for the way back."""
    def __init__(self, ctx, interaction, came_from=None):
        super().__init__(ctx, interaction.user.id, interaction.guild_id)
        fights = ctx.db.fights()
        self.came_from, self.fight_id, self.notice, self.fight_select = came_from, came_from or fights[0]["id"], "", None
        if len(fights) > 1:
            self.fight_select = discord.ui.Select(placeholder="Fight", row=0, options=[
                discord.SelectOption(label=f["name"][:100], value=str(f["id"])) for f in fights[:25]])
            self.fight_select.callback = self.fight_picked
            self.add_item(self.fight_select)
        self.build()
        self.button("← Helpers", self.back, 3)
        self.sync()

    @property
    def fight(self):
        return self.ctx.db.fight(self.fight_id)

    def sync(self):
        for o in self.fight_select.options if self.fight_select else ():
            o.default = o.value == str(self.fight_id)
        self.refill()

    def text(self):
        return (self.body() + (f"\n\n{self.notice}" if self.notice else ""))[:1990]

    async def redraw(self, interaction, notice=""):
        self.notice = notice
        self.sync()
        await interaction.response.edit_message(content=self.text(), view=self, allowed_mentions=discord.AllowedMentions.none())

    async def back(self, interaction):
        await self.go(interaction, HelpersHub(self.ctx, interaction, self.came_from))

    async def fight_picked(self, interaction):
        self.fight_id = int(self.fight_select.values[0])
        await self.redraw(interaction)


class HelperRolePage(_FightPage):
    def build(self):
        self.role_select = discord.ui.RoleSelect(placeholder="Helper role: everyone with it is a helper", row=1)
        self.role_select.callback = self.role_picked
        self.add_item(self.role_select)
        self.clear_role_button = self.button("Clear helper role", self.clear_the_role, 3)

    def refill(self):
        self.clear_role_button.disabled = self.ctx.db.helper_role(self.fight_id, self.guild_id) is None

    def body(self):
        return role_text(self.ctx, self.fight, self.guild_id)

    async def role_picked(self, interaction):
        await self.redraw(interaction, set_role(self.ctx, self.fight, self.guild_id, self.role_select.values[0],
                                                interaction.user.id))

    async def clear_the_role(self, interaction):
        await self.redraw(interaction, clear_role(self.ctx, self.fight, self.guild_id))


class NeedsSupportPage(_FightPage):
    def build(self):
        self.remove = discord.ui.Select(placeholder="No longer needs support", row=1,
                                        options=[discord.SelectOption(label="loading", value="-")])
        self.remove.callback = self.remove_picked
        self.add_item(self.remove)
        self.button("➕ Add a player", self.open_flag, 3, discord.ButtonStyle.primary)

    def refill(self):
        options = [discord.SelectOption(label=f"{name_of(self.ctx, d)} · needs {n['helpers']}"[:100], value=d)
                   for d, n in sorted(self.ctx.db.support_needs(self.fight_id, self.guild_id).items())]
        self.remove.options = options[:25] or [discord.SelectOption(label="Nobody needs support", value="-")]
        self.remove.disabled = not options

    def body(self):
        return needs_text(self.ctx, self.fight, self.guild_id)

    async def remove_picked(self, interaction):
        did = self.remove.values[0]
        await self.redraw(interaction, unflag(self.ctx, self.fight, self.guild_id, did) if did != "-" else "")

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
