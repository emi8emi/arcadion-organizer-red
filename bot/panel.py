"""The user panel: one pinned message per server with buttons for what players do most.

The channel is set with /settings set user_panel_channel; the bot posts the message, pins it and remembers its id
(user_panel_message_id) so it can replace or delete its own message later. The buttons are DynamicItems with fixed
custom ids, so they keep working after a restart. Each press runs the same function as the slash command, so the
two can never drift apart. Logic is in plain async functions that take `ctx`, like the other views.
"""
import logging

import discord

from . import character_handlers as chh
from . import characters as ch
from . import handlers, retries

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


class AddCharacterModal(discord.ui.Modal):
    def __init__(self, ctx):
        super().__init__(title="Add a character")
        self.ctx = ctx
        self.name = discord.ui.TextInput(label="Character name", placeholder="Y'shtola Rhul", max_length=40)
        self.world = discord.ui.TextInput(label="World", placeholder="Exodus", max_length=20)
        self.add_item(self.name)
        self.add_item(self.world)

    async def on_submit(self, interaction):
        await chh.character_add(self.ctx, interaction, self.name.value, self.world.value)


class CharactersView(discord.ui.View):
    """Ephemeral, from the panel's Characters button: the player's characters with Add / Verify / Remove."""

    def __init__(self, ctx):
        super().__init__(timeout=600)
        self.ctx = ctx
        for label, action, style in (("➕ Add", "add", discord.ButtonStyle.primary),
                                     ("✅ Verify", "verify", discord.ButtonStyle.success),
                                     ("🗑 Remove", "remove", discord.ButtonStyle.danger)):
            button = discord.ui.Button(label=label, style=style)
            button.callback = (lambda a: lambda interaction: press(self.ctx, interaction, a))(action)
            self.add_item(button)


class RemoveCharacterView(discord.ui.View):
    """Ephemeral: the player's own characters in a select; choosing one removes it."""

    def __init__(self, ctx, rows):
        super().__init__(timeout=180)
        self.ctx = ctx
        self.select = discord.ui.Select(placeholder="Character to remove",
                                        options=[discord.SelectOption(label=label[:100], value=str(cid))
                                                 for label, cid in rows[:25]])
        self.select.callback = self.chosen
        self.add_item(self.select)

    async def chosen(self, interaction):
        await interaction.response.edit_message(content="Removing...", view=None)
        await chh.character_remove(self.ctx, interaction, int(self.select.values[0]))


def timezone_text(ctx, interaction):
    from .services import user_tz
    player = ctx.db.get_player(str(interaction.user.id))
    tz = user_tz(ctx, interaction.user.id, interaction.guild_id)
    whose = "your own" if player is not None and player["tz"] else "the server's default"
    return f"🕒 Times show in **{tz}** ({whose}). Pick yours below, or **Other…** to type one like America/Bogota."


class TimezoneView(discord.ui.View):
    """Ephemeral: common timezones with their time right now, the server's default, or Other… (a form)."""

    def __init__(self, ctx, user_id, guild_id):
        super().__init__(timeout=300)
        from zoneinfo import ZoneInfo
        self.ctx, self.guild_id = ctx, guild_id
        player = ctx.db.get_player(str(user_id))
        mine = player["tz"] if player is not None else None
        now = ctx.now()
        options = [discord.SelectOption(label=f"{tz} · now {now.astimezone(ZoneInfo(tz)):%H:%M}"[:100], value=tz,
                                        default=(tz == mine)) for tz in COMMON_TZ]
        options.append(discord.SelectOption(label="Use the server's default", value="-",
                                            default=bool(player) and not mine))
        options.append(discord.SelectOption(label="Other… (type a timezone)", value="other"))
        self.select = discord.ui.Select(placeholder="Your timezone", options=options[:25])
        self.select.callback = self.chosen
        self.add_item(self.select)

    async def chosen(self, interaction):
        value = self.select.values[0]
        if value == "other":
            return await interaction.response.send_modal(TimezoneModal(self.ctx))
        await save_timezone(self.ctx, interaction, None if value == "-" else value)


class TimezoneModal(discord.ui.Modal):
    def __init__(self, ctx):
        super().__init__(title="Your timezone")
        self.ctx = ctx
        self.name = discord.ui.TextInput(label="Timezone", placeholder="America/Bogota", max_length=40)
        self.add_item(self.name)

    async def on_submit(self, interaction):
        from .services import valid_timezone
        tz = (self.name.value or "").strip()
        if not valid_timezone(tz):
            return await handlers.say(interaction, f"'{tz}' is not a timezone name. Use Region/City, like "
                                                   "America/Bogota or Europe/Madrid (/availability timezone: "
                                                   "can search the list).")
        await save_timezone(self.ctx, interaction, tz)


async def save_timezone(ctx, interaction, tz):
    from .services import user_tz
    ctx.db.set_player_tz(interaction.user.id, tz)
    now = user_tz(ctx, interaction.user.id, interaction.guild_id)
    text = (f"🕒 Saved: times show in **{now}** now." if tz else
            f"🕒 Done: you follow the server's default, **{now}**.")
    await handlers.say(interaction, text)


async def refresh_panels(ctx):
    """At start-up: give every posted panel the current text and buttons (a new button doesn't appear on an old
    message by itself). Returns how many were updated; a missing message or channel is skipped."""
    done = 0
    for row in ctx.db.conn.execute("SELECT guild_id FROM guild_settings WHERE user_panel_message_id IS NOT NULL"):
        try:
            message = await _old_message(ctx, row["guild_id"])
            if message is not None:
                await message.edit(content=None, embed=panel_card(), view=PanelView())
                done += 1
        except Exception:
            log.warning("could not update the panel of server %s", row["guild_id"], exc_info=True)
    return done


async def press(ctx, interaction, action):
    """What each panel button does."""
    if action == "avail":
        return await handlers.availability(ctx, interaction)
    if action == "chars":
        return await interaction.response.send_message(ch.characters_line(ctx.db, interaction.user.id),
                                                       view=CharactersView(ctx), ephemeral=True)
    if action == "sched":
        return await handlers.myschedule(ctx, interaction)
    if action == "add":
        return await interaction.response.send_modal(AddCharacterModal(ctx))
    if action == "verify":
        return await chh.character_verify(ctx, interaction)
    if action == "list":
        return await chh.character_list(ctx, interaction)
    if action == "tz":
        return await interaction.response.send_message(timezone_text(ctx, interaction), ephemeral=True,
                                                       view=TimezoneView(ctx, interaction.user.id, interaction.guild_id))
    if action == "remove":
        rows = chh.character_choices(ctx, interaction.user.id)
        if not rows:
            return await handlers.say(interaction, "You have no verified characters to remove.")
        return await interaction.response.send_message("Which character should I remove?",
                                                       view=RemoveCharacterView(ctx, rows), ephemeral=True)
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
                                          what="post and pin the player panel (I need View Channel, Send Messages "
                                               "and Pin Messages)"):
            return [f"⚠ I could not post the panel in {channel.mention}. I need View Channel and Send Messages "
                    "there; I'll post it by myself once I have them."]
        return [f"⚠ I could not post the panel in {channel.mention}. I need View Channel and Send Messages there; "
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
