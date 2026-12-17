"""The user panel: one pinned message per server with buttons for what players do most.

The channel is set with /settings set user_panel_channel; the bot posts the message, pins it and remembers its id
(user_panel_message_id) so it can replace or delete its own message later. The buttons are DynamicItems with fixed
custom ids, so they keep working after a restart. Each press runs the same function as the slash command, so the
two can never drift apart. Logic is in plain async functions that take `ctx`, like the other views.
"""
import logging

import discord

from .db import parse_iso
from .services import clock12, notice_above, tz_display

from . import handlers, retries
from .character_menu import open_menu as open_character_menu

log = logging.getLogger("raidbot")

PANEL_COLOR = 0x8E6CEF


def panel_card():
    """The pinned panel: what each button does, one line each."""
    card = discord.Embed(title="Raid signup", color=PANEL_COLOR,
                         description="Everything you press here is private to you.")
    card.add_field(name="📅 Availability", value="Your roles, prog and the slots you can play in the open event.",
                   inline=False)
    card.add_field(name="🧙 Characters", value="Add, verify or remove the characters you play.", inline=False)
    card.add_field(name="🗓 My schedule", value="Your parties and the slots you ticked.", inline=False)
    card.add_field(name="🕒 Timezone", value="Times you see show in your own timezone.", inline=False)
    return card


# action -> (label, style, row); the order is the button order
BUTTONS = {"avail": ("📅 Availability", discord.ButtonStyle.primary, 0),
           "chars": ("🧙 Characters", discord.ButtonStyle.secondary, 0),
           "sched": ("🗓 My schedule", discord.ButtonStyle.secondary, 1),
           "tz": ("🕒 Timezone", discord.ButtonStyle.secondary, 1)}
OLD_ACTIONS = ("add", "verify", "remove", "list")      # buttons of panels posted before the rework

# Common timezones for the Timezone button (a dropdown holds 25); anything else is typed in with "Other…".
COMMON_TZ = ["Pacific/Honolulu", "America/Anchorage", "America/Los_Angeles", "America/Denver", "America/Chicago",
             "America/New_York", "America/Halifax", "America/Sao_Paulo", "Europe/London", "Europe/Paris",
             "Europe/Helsinki", "Europe/Moscow", "Asia/Dubai", "Asia/Kolkata", "Asia/Bangkok", "Asia/Singapore",
             "Asia/Tokyo", "Australia/Perth", "Australia/Brisbane", "Australia/Adelaide", "Australia/Sydney",
             "Pacific/Auckland"]


class PanelButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"panel:(?P<action>avail|chars|sched|tz|add|verify|remove|list)"):
    def __init__(self, action):
        label, style, row = BUTTONS.get(action, (action, discord.ButtonStyle.secondary, 0))
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"panel:{action}", row=row))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["action"])

    async def callback(self, interaction):
        await press(interaction.client.ctx, interaction, self.action)


class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for action in BUTTONS:
            self.add_item(PanelButton(action))


def timezone_text(ctx, interaction):
    from .services import user_tz
    player = ctx.db.get_player(str(interaction.user.id))
    tz = user_tz(ctx, interaction.user.id, interaction.guild_id)
    whose = "your own" if player is not None and player["tz"] else "the server's default"
    return (f"🕒 Your timezone: **{tz_display(tz)}** ({whose}). Slots show in ET with your time under each. "
            "Pick yours below, or **Other…** to type one like America/Bogota.")


FIRST_TZ_QUESTION = "🕒 Before you sign up: which of these matches your clock right now?"


def needs_tz_question(ctx, user_id):
    """Ask the timezone before a first signup: the player has none and was never asked (keeping the default counts)."""
    if not ctx.cfg.get("ask_timezone_first", True):
        return False
    player = ctx.db.get_player(str(user_id))
    return player is None or (not player["tz"] and not player["tz_asked_utc"])


class TimezoneView(discord.ui.View):
    """Ephemeral: common timezones with their time right now, the server's default, or Other… (a form).

    `then(interaction, notice)` (the first-signup question) carries on into the signup once answered; `owner` (the
    Timezone button of an open signup view) redraws that signup in the new times; `back(interaction, notice)` (an
    organizer screen the picker replaced) redraws that screen, and adds a ← Back button that changes nothing."""

    def __init__(self, ctx, user_id, guild_id, then=None, owner=None, back=None):
        super().__init__(timeout=300)
        from zoneinfo import ZoneInfo
        from .services import tz_display, user_tz
        self.ctx, self.guild_id, self.then, self.owner, self.back = ctx, guild_id, then, owner, back
        player = ctx.db.get_player(str(user_id))
        mine = player["tz"] if player is not None else None
        now = ctx.now()
        options = [discord.SelectOption(label=f"{tz_display(tz)} · now {clock12(now.astimezone(ZoneInfo(tz)))}"[:100],
                                        description=tz, value=tz, default=(tz == mine)) for tz in COMMON_TZ]
        server = user_tz(ctx, None, guild_id)
        options.append(discord.SelectOption(label=f"Keep {tz_display(server)}" if then else "Use the server's default", value="-",
                                            default=bool(player) and not mine and not then))
        options.append(discord.SelectOption(label="Other… (type a timezone)", value="other"))
        self.select = discord.ui.Select(placeholder="Your timezone", options=options[:25])
        self.select.callback = self.chosen
        self.add_item(self.select)
        if back is not None:
            button = discord.ui.Button(label="← Back", style=discord.ButtonStyle.secondary)
            button.callback = lambda interaction: back(interaction, "")
            self.add_item(button)

    async def chosen(self, interaction):
        value = self.select.values[0]
        if value == "other":
            return await interaction.response.send_modal(TimezoneModal(self.ctx, self.then, self.owner, self.back))
        await save_timezone(self.ctx, interaction, None if value == "-" else value, owner=self.owner, then=self.then,
                            back=self.back)


class TimezoneModal(discord.ui.Modal):
    def __init__(self, ctx, then=None, owner=None, back=None):
        super().__init__(title="Your timezone")
        self.ctx, self.then, self.owner, self.back = ctx, then, owner, back
        self.name = discord.ui.TextInput(label="Timezone", placeholder="America/Bogota", max_length=40)
        self.add_item(self.name)

    async def on_submit(self, interaction):
        from .services import valid_timezone
        tz = (self.name.value or "").strip()
        if not valid_timezone(tz):
            return await handlers.say(interaction, f"'{tz}' is not a timezone name. Use Region/City, like "
                                                   "America/Bogota or Europe/Madrid (/availability timezone: "
                                                   "can search the list).")
        await save_timezone(self.ctx, interaction, tz, owner=self.owner, then=self.then, back=self.back)


async def organizer_timezone_picker(ctx, interaction, back):
    """An organizer screen's 🕒 Your timezone: the picker takes the screen's place; choosing (or ← Back) calls
    `back(interaction, notice)`, which redraws the screen."""
    from .services import tz_display, user_tz
    player = ctx.db.get_player(str(interaction.user.id))
    tz = user_tz(ctx, interaction.user.id, interaction.guild_id)
    whose = "your own" if player is not None and player["tz"] else "the server's default"
    text = (f"🕒 Your timezone: **{tz_display(tz)}** ({whose}). Organizer screens show ET first, then your time, and "
            "the closing and opening times you type are read in it. Pick yours below, or **Other…** to type one.")
    await interaction.response.edit_message(content=text, view=TimezoneView(ctx, interaction.user.id,
                                                                            interaction.guild_id, back=back))


def open_tick_labels(ctx, run_id, user_id, tz):
    """The player's ticks on days still taking signups, as 'Tue 10:00 PM' in `tz` (ticks are fixed slots; only
    their times in `tz` change)."""
    from zoneinfo import ZoneInfo
    from .services import day_accepts_signups
    run = ctx.db.run(run_id)
    open_days = {d["day"] for d in ctx.db.run_days(run_id) if day_accepts_signups(ctx, run, d)}
    start = {s["slot_key"]: parse_iso(s["start_utc"]) for s in ctx.db.run_slots(run_id)}
    zone = ZoneInfo(tz)
    return [f"{start[k].astimezone(zone):%a} {clock12(start[k].astimezone(zone))}" for k in ctx.db.ticked_keys(run_id, user_id)
            if k[:10] in open_days and k in start]


async def save_timezone(ctx, interaction, tz, owner=None, then=None, back=None):
    from .services import tz_named, user_tz
    ctx.db.upsert_player(interaction.user.id, interaction.user.display_name, now=ctx.now())
    ctx.db.set_player_tz(interaction.user.id, tz)
    ctx.db.mark_tz_asked(interaction.user.id, ctx.now())
    now = user_tz(ctx, interaction.user.id, interaction.guild_id)
    text = (f"🕒 Saved: your timezone is **{tz_named(now)}**." if tz else
            f"🕒 Done: you follow the server's default, **{tz_named(now)}**.")
    if then is not None:
        return await then(interaction, text)
    if back is not None:
        return await back(interaction, text)
    if owner is not None:
        from .views import AvailabilityView
        run = ctx.db.run(owner.run_id)
        ticks = open_tick_labels(ctx, owner.run_id, interaction.user.id, now)
        if ticks:
            shown = ", ".join(ticks[:12]) + (f" and {len(ticks) - 12} more" if len(ticks) > 12 else "")
            text += (" Your ticked slots, in your time: " + shown
                     + ". Still the times you meant? If not, fix them below.")
        view = AvailabilityView(ctx, run, interaction.user.id, interaction.user.display_name)
        return await interaction.response.edit_message(content=notice_above(text, view.render()), view=view)
    await handlers.say(interaction, text)


async def refresh_panels(ctx):
    """At start-up: give every posted panel the current text and buttons (a new button doesn't appear on an old
    message by itself). Returns how many were updated; a missing message or channel is skipped."""
    done = 0
    for guild_id in ctx.db.panel_guilds():
        try:
            message = await _old_message(ctx, guild_id)
            if message is not None:
                await message.edit(content=None, embed=panel_card(), view=PanelView())
                done += 1
        except Exception:
            log.warning("could not update the panel of server %s", guild_id, exc_info=True)
    return done


async def press(ctx, interaction, action):
    """What each panel button does."""
    if action == "avail":
        return await handlers.availability(ctx, interaction)
    if action in ("chars", "add", "verify", "remove", "list"):     # the last four: buttons of older panels
        return await open_character_menu(ctx, interaction)
    if action == "sched":
        return await handlers.myschedule(ctx, interaction)
    if action == "tz":
        return await interaction.response.send_message(timezone_text(ctx, interaction), ephemeral=True,
                                                       view=TimezoneView(ctx, interaction.user.id, interaction.guild_id))
    await handlers.say(interaction, "That button is not in use any more.")


async def _old_message(ctx, guild_id):
    """The panel message we posted earlier, or None (never posted, or deleted by hand)."""
    chan_id = ctx.db.guild_setting(guild_id, "user_panel_channel_id")
    msg_id = ctx.db.guild_setting(guild_id, "user_panel_message_id")
    if not chan_id or not msg_id:
        return None
    try:
        channel = await ctx.get_channel(int(chan_id))
        return await channel.fetch_message(int(msg_id))
    except Exception:                                  # channel or message gone, or no access
        return None


async def remove_panel(ctx, guild_id):
    """Delete our panel message (best effort) and forget its id. The channel setting is left to the caller."""
    old = await _old_message(ctx, guild_id)
    if old is not None:
        try:
            await old.delete()
        except Exception:
            log.warning("could not delete the old user panel in guild %s", guild_id, exc_info=True)
    ctx.db.set_guild_setting(guild_id, "user_panel_message_id", None)


async def install_panel(ctx, guild_id, channel):
    """Make `channel` the panel channel: replace any earlier panel, post a new one and pin it.
    Returns warning lines for what did not work (the setting is saved either way)."""
    await remove_panel(ctx, guild_id)
    ctx.db.set_guild_setting(guild_id, "user_panel_channel_id", channel.id)
    try:
        message = await channel.send(embed=panel_card(), view=PanelView())
    except discord.HTTPException as e:
        if await retries.add_if_forbidden(ctx, e, "panel", guild_id, guild_id=guild_id, channel_id=channel.id,
                                          payload={"guild_id": str(guild_id), "channel_id": str(channel.id)},
                                          what="post and pin the player panel (I need View Channel, Send Messages, Embed Links "
                                               "and Pin Messages)"):
            return [f"⚠ I could not post the panel in {channel.mention}. I need View Channel, Send Messages and Embed Links "
                    "there; I'll post it by myself once I have them."]
        return [f"⚠ I could not post the panel in {channel.mention}. I need View Channel, Send Messages and Embed Links there; "
                "run /settings set user_panel_channel again once that is fixed."]
    ctx.db.set_guild_setting(guild_id, "user_panel_message_id", message.id)
    try:
        await message.pin()
    except discord.HTTPException:
        return [f"⚠ I posted the panel in {channel.mention} but could not pin it. Give me Pin Messages "
                "(or Manage Messages) there and pin it by hand, or set the channel again."]
    return []


@retries.runner("panel")
async def _retry_panel(ctx, payload):
    """Post the panel that was refused, unless the channel was changed or a panel was posted meanwhile."""
    guild_id, channel_id = payload["guild_id"], payload["channel_id"]
    if (str(ctx.db.guild_setting(guild_id, "user_panel_channel_id") or "") != str(channel_id)
            or ctx.db.guild_setting(guild_id, "user_panel_message_id")):
        return None
    channel = await ctx.get_channel(int(channel_id))
    message = await channel.send(embed=panel_card(), view=PanelView())
    ctx.db.set_guild_setting(guild_id, "user_panel_message_id", message.id)
    try:
        await message.pin()
    except discord.HTTPException:
        log.warning("posted the user panel in channel %s but could not pin it", channel_id, exc_info=True)
    return True
