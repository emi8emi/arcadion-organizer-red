"""Buttons on the organizers' FFLogs message for a party (bot/prog_queue.post_notices).

✅ Correct / ❌ Wrong store whether what FFLogs found was right (the latest press counts, with who and when);
📎 Add log link stores a link an organizer found by hand, marked as added by hand. Organizers only. They keep
working after a restart (registered in RaidBot.setup_hook).
"""
import re

import discord

from .prog_queue import notice_text

LINK = re.compile(r"^https?://(?:[a-z]{2,3}\.)?fflogs\.com/reports/[A-Za-z0-9]+\S*$")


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


async def _refused(interaction):
    await interaction.response.send_message("Only organizers can check FFLogs results.", ephemeral=True)


async def _show(ctx, interaction, party_id):
    await interaction.response.edit_message(content=notice_text(ctx, party_id),
                                            view=notice_view(ctx.db.party_fflogs(party_id)),
                                            allowed_mentions=discord.AllowedMentions.none())


async def set_verdict(ctx, interaction, party_id, verdict):
    if not _is_organizer(ctx, interaction.user):
        return await _refused(interaction)
    if not ctx.db.set_party_fflogs_verdict(party_id, verdict, interaction.user.id, ctx.now()):
        return await interaction.response.send_message("That result is gone (the party was reopened).", ephemeral=True)
    await _show(ctx, interaction, party_id)


async def add_link(ctx, interaction, party_id, url):
    if not _is_organizer(ctx, interaction.user):
        return await _refused(interaction)
    url = (url or "").strip()
    if not LINK.match(url):
        return await interaction.response.send_message(
            "That doesn't look like a log link. It should look like https://www.fflogs.com/reports/AbC123.",
            ephemeral=True)
    if not ctx.db.set_party_fflogs_link(party_id, url[:300], interaction.user.id, ctx.now()):
        return await interaction.response.send_message("That result is gone (the party was reopened).", ephemeral=True)
    await _show(ctx, interaction, party_id)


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
        if not _is_organizer(ctx, interaction.user):
            return await _refused(interaction)
        await interaction.response.send_modal(LinkModal(ctx, self.party_id))
