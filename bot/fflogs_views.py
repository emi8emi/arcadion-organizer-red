"""Buttons on the organizers' FFLogs message for a party (bot/prog_queue.post_notices).

✅ Correct / ❌ Wrong store whether what FFLogs found was right (the latest press counts, with who and when);
📎 Add log link stores a link an organizer found by hand, marked as added by hand. Organizers only. They keep
working after a restart (registered in RaidBot.setup_hook).
"""
import re

import discord

from .prog_queue import check_report, notice_text, queue_report

LINK = re.compile(r"^https?://(?:[a-z]{2,3}\.)?fflogs\.com/reports/([A-Za-z0-9]+)\S*$")


def notice_view(row):
    """The buttons for a party_fflogs row: check a found result, add a link (always)."""
    view = discord.ui.View(timeout=None)
    if row["status"] == "checked":
        view.add_item(FFLogsCorrectButton(row["party_id"]))
        view.add_item(FFLogsWrongButton(row["party_id"]))
    view.add_item(FFLogsLinkButton(row["party_id"]))
    return view


def _is_organizer(ctx, user):
    from .handlers import is_organizer
    return is_organizer(ctx, user)


def may_check(ctx, user, party_id):
    """Organizers check every result; a player checks the result of their own /fflogs test."""
    test = ctx.db.fflogs_test(party_id)
    return bool(test and str(test["tester_id"]) == str(user.id)) or _is_organizer(ctx, user)


async def _refused(interaction):
    await interaction.response.send_message("Only organizers can check FFLogs results.", ephemeral=True)


async def _show(ctx, interaction, party_id):
    await interaction.response.edit_message(content=notice_text(ctx, party_id),
                                            view=notice_view(ctx.db.party_fflogs(party_id)),
                                            allowed_mentions=discord.AllowedMentions.none())


async def set_verdict(ctx, interaction, party_id, verdict):
    if not may_check(ctx, interaction.user, party_id):
        return await _refused(interaction)
    if not ctx.db.set_party_fflogs_verdict(party_id, verdict, interaction.user.id, ctx.now()):
        return await interaction.response.send_message("That result is gone (the party was reopened).", ephemeral=True)
    await _show(ctx, interaction, party_id)


async def add_link(ctx, interaction, party_id, url):
    """Check a log link against FFLogs before it is kept: refused when the report can't be opened or has no pulls of
    the fight during the party. The linked characters in it are then read from that report (the party's result is
    recomputed and posted again); with none of them in it, the link is kept as unconfirmed."""
    if not may_check(ctx, interaction.user, party_id):
        return await _refused(interaction)
    url = (url or "").strip()
    match = LINK.match(url)
    if not match:
        return await interaction.response.send_message(
            "That doesn't look like a log link. It should look like https://www.fflogs.com/reports/AbC123.",
            ephemeral=True)
    if ctx.db.party_fflogs(party_id) is None:
        return await interaction.response.send_message("That result is gone (the party was reopened).", ephemeral=True)
    await interaction.response.defer()                              # FFLogs can take longer than Discord waits
    if ctx.fflogs is None:
        problem, present, note = None, [], "FFLogs isn't set up on this bot, so I couldn't check it; kept as unconfirmed."
    else:
        problem, present = await check_report(ctx, party_id, match.group(1))
        note = None
    if problem:
        return await interaction.followup.send(f"Not saved. {problem}", ephemeral=True)
    queued = queue_report(ctx, party_id, match.group(1), present) if present else 0
    ctx.db.set_party_fflogs_link(party_id, url[:300], interaction.user.id, ctx.now(),
                                 "checking" if queued else "unconfirmed")
    await interaction.edit_original_response(content=notice_text(ctx, party_id),
                                             view=notice_view(ctx.db.party_fflogs(party_id)),
                                             allowed_mentions=discord.AllowedMentions.none())
    if note is None:
        note = (f"Saved. {len(present)} of the party's linked characters are in it: I'm reading their pulls now and "
                "will post the new result here." if queued else
                "Saved as unconfirmed: none of the party's linked characters are in that report, so I can't read it "
                "for them.")
    await interaction.followup.send(note, ephemeral=True)


class LinkModal(discord.ui.Modal, title="Add an FFLogs link"):
    url = discord.ui.TextInput(label="Log link", placeholder="https://www.fflogs.com/reports/AbC123", max_length=300)

    def __init__(self, ctx, party_id):
        super().__init__()
        self.ctx, self.party_id = ctx, party_id

    async def on_submit(self, interaction):
        await add_link(self.ctx, interaction, self.party_id, self.url.value)


class FFLogsCorrectButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ffok:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="✅ Correct", style=discord.ButtonStyle.success,
                                           custom_id=f"ffok:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await set_verdict(interaction.client.ctx, interaction, self.party_id, "correct")


class FFLogsWrongButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ffbad:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="❌ Wrong", style=discord.ButtonStyle.danger,
                                           custom_id=f"ffbad:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await set_verdict(interaction.client.ctx, interaction, self.party_id, "wrong")


class FFLogsLinkButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fflink:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="📎 Add log link", style=discord.ButtonStyle.secondary,
                                           custom_id=f"fflink:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        ctx = interaction.client.ctx
        if not may_check(ctx, interaction.user, self.party_id):
            return await _refused(interaction)
        await interaction.response.send_modal(LinkModal(ctx, self.party_id))
