"""A dropdown for any number of options. Discord allows 25, so a longer list gets "▶ More" and "◀ Back" as its own
last options, which need no extra buttons or rows. Modals cannot change while open: `chunks` splits a list over several
dropdowns there."""
import discord

MOST = 25                                            # Discord's limit per dropdown
ROOM = MOST - 2                                      # options per page once there are several
NEXT, BACK = "page:next", "page:back"


def chunks(items):
    return [items[i:i + MOST] for i in range(0, len(items), MOST)]


class PagedSelect(discord.ui.Select):
    """Give it every option; options marked `default` are the choice so far. `on_pick(interaction)` runs on a real
    choice and reads `picked` (not `values`): all chosen values, those on other pages included when `multi`."""
    def __init__(self, options, on_pick, *, placeholder, multi=False, row=None):
        super().__init__(placeholder=placeholder[:150], row=row)
        self.title, self.on_pick, self.multi = placeholder, on_pick, multi
        self.fill(options)

    def fill(self, options):
        self.every, self.picked = list(options), [o.value for o in options if o.default]
        size = len(self.every) if len(self.every) <= MOST else ROOM
        self.pages = [self.every[i:i + size] for i in range(0, len(self.every), size)] if self.every else [[]]
        self.at = next((i for i, page in enumerate(self.pages) if any(o.value in self.picked for o in page)), 0)
        self.show()

    def show(self):
        page, last = self.pages[self.at], len(self.pages) - 1
        for o in page:
            o.default = o.value in self.picked
        self.options = [*page,
                        *([discord.SelectOption(label="More", value=NEXT, emoji="▶")] if self.at < last else []),
                        *([discord.SelectOption(label="Back", value=BACK, emoji="◀")] if self.at else [])]
        self.min_values, self.max_values = (0, max(len(self.options), 1)) if self.multi else (1, 1)
        self.placeholder = (self.title + (f" (page {self.at + 1} of {last + 1})" if last else ""))[:150]

    async def callback(self, interaction):
        chosen = [v for v in self.values if v not in (NEXT, BACK)]
        turn = (NEXT in self.values) - (BACK in self.values)
        if self.multi:                               # what other pages hold stays chosen
            here = {o.value for o in self.pages[self.at]}
            wanted = {v for v in self.picked if v not in here} | set(chosen)
            self.picked = [o.value for o in self.every if o.value in wanted]
        elif chosen:
            self.picked = chosen
        if NEXT in self.values or BACK in self.values:
            self.at = min(max(self.at + turn, 0), len(self.pages) - 1)
            self.show()
            return await interaction.response.edit_message(view=self.view)
        await self.on_pick(interaction)
