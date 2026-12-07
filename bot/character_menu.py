"""The characters menu (the panel's 🧙 Characters): one private message that updates in place.

It lists the player's characters and the one waiting to be verified (with its code and steps), and every action
(add, verify, remove) edits this same message instead of posting new ones. The logic is shared with the /character
commands (character_handlers: add_claim, verify_claim, remove_character).
"""
import discord

from . import character_handlers as chh
from . import characters as ch
from .db import parse_iso


def menu_text(ctx, user_id, note="", confirm=None):
    chars = ch.list_characters(ctx.db, user_id)
    claim = ch.get_claim(ctx.db, user_id)
    lines = [f"**Your characters** ({len(chars)}/{ch.MAX_CHARACTERS})"]
    lines += [f"✅ {ch.label(c)}" for c in chars]
    if claim is not None:
        expires = int((parse_iso(claim["token_utc"]) + ch.TOKEN_TTL).timestamp())
        if ch.claim_fresh(claim, ctx.now()):
            lines.append(f"⏳ Pending: **{claim['name']} @ {claim['world']}**, code `{claim['token']}` "
                         f"(expires <t:{expires}:R>)")
        else:
            lines.append(f"⏳ Pending: **{claim['name']} @ {claim['world']}**, the code expired: press **Verify** "
                         "for a new one")
    if not chars and claim is None:
        lines.append("None yet. Press **➕ Add character** to link the character you raid on.")
    if claim is not None and not note:
        lines.append("\nPut the code in your Lodestone Character Profile (Edit Profile → Character Profile), save, "
                     "then press **✅ Verify**.")
    if note:
        lines.append("\n" + note)
    if confirm is not None:
        lines.append(f"\nRemove **{ch.label(confirm)}**? Its FFLogs progress stops counting for you.")
    return "\n".join(lines)[:1990]


class CharacterMenu(discord.ui.View):
    def __init__(self, ctx, user_id, note="", confirm_id=None):
        super().__init__(timeout=900)
        self.ctx, self.user_id = ctx, user_id
        self.note, self.confirm_id = note, confirm_id
        self._build()

    def _build(self):
        self.clear_items()
        chars = ch.list_characters(self.ctx.db, self.user_id)
        claim = ch.get_claim(self.ctx.db, self.user_id)
        confirm = next((c for c in chars if c["id"] == self.confirm_id), None)
        if confirm is not None:
            yes = discord.ui.Button(label="🗑 Yes, remove", style=discord.ButtonStyle.danger, row=0)
            no = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=0)
            yes.callback, no.callback = self.remove_confirmed, self.cancel
            self.add_item(yes)
            self.add_item(no)
            return
        add = discord.ui.Button(label="➕ Add character", style=discord.ButtonStyle.primary, row=0,
                                disabled=len(chars) >= ch.MAX_CHARACTERS)
        verify = discord.ui.Button(label="✅ Verify", style=discord.ButtonStyle.success, row=0, disabled=claim is None)
        add.callback, verify.callback = self.add, self.verify
        self.add_item(add)
        self.add_item(verify)
        if chars:
            select = discord.ui.Select(placeholder="Remove a character…", row=1, options=[
                discord.SelectOption(label=ch.label(c)[:100], value=str(c["id"])) for c in chars[:25]])
            select.callback = lambda interaction, s=select: self.remove_chosen(interaction, s)
            self.add_item(select)

    def text(self):
        confirm = next((c for c in ch.list_characters(self.ctx.db, self.user_id) if c["id"] == self.confirm_id), None)
        return menu_text(self.ctx, self.user_id, self.note, confirm)

    async def show(self, interaction, note="", confirm_id=None):
        self.note, self.confirm_id = note, confirm_id
        self._build()
        await interaction.response.edit_message(content=self.text(), view=self)

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == str(self.user_id)

    # ------------------------------------------------------------ actions

    async def add(self, interaction):
        await interaction.response.send_modal(AddModal(self))

    async def verify(self, interaction):
        async def checking():
            claim = ch.get_claim(self.ctx.db, self.user_id)
            busy = CharacterMenu(self.ctx, self.user_id)          # the same buttons, greyed out while we look
            busy.stop()
            for item in busy.children:
                item.disabled = True
            await interaction.response.edit_message(
                content=menu_text(self.ctx, self.user_id, f"🔎 Checking Lodestone for **{claim['name']} @ "
                                                          f"{claim['world']}**…"), view=busy)
        note = await chh.verify_claim(self.ctx, interaction.user, checking)
        self.note, self.confirm_id = note, None
        self._build()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=self.text(), view=self)
        else:
            await interaction.response.edit_message(content=self.text(), view=self)

    async def remove_chosen(self, interaction, select):
        await self.show(interaction, confirm_id=int(select.values[0]))

    async def remove_confirmed(self, interaction):
        await self.show(interaction, note=chh.remove_character(self.ctx, interaction.user, self.confirm_id))

    async def cancel(self, interaction):
        await self.show(interaction)


class AddModal(discord.ui.Modal):
    def __init__(self, menu):
        super().__init__(title="Add a character")
        self.menu = menu
        self.name = discord.ui.TextInput(label="Character name", placeholder="Y'shtola Rhul", max_length=40)
        self.world = discord.ui.TextInput(label="World", placeholder="Exodus", max_length=20)
        self.add_item(self.name)
        self.add_item(self.world)

    async def on_submit(self, interaction):
        note = chh.add_claim(self.menu.ctx, interaction.user, self.name.value, self.world.value)
        await self.menu.show(interaction, note=note)


async def open_menu(ctx, interaction):
    menu = CharacterMenu(ctx, str(interaction.user.id))
    await interaction.response.send_message(menu.text(), view=menu, ephemeral=True)
