"""A dropdown with more options than Discord's 25: pages inside the dropdown itself."""
import discord
import pytest

from bot.paged_select import BACK, NEXT, PagedSelect
from conftest import organizer, run_async


def make(n, multi=False, chosen=()):
    done = []

    async def on_pick(interaction):
        done.append(list(select.picked))
    select = PagedSelect([discord.SelectOption(label=f"o{i}", value=str(i), default=i in chosen) for i in range(n)], on_pick,
                         placeholder="Pick", multi=multi)
    return select, done


def choose(select, *values):
    select._values = list(values)
    run_async(select.callback(organizer()))


@pytest.mark.parametrize("n,pages", [(0, 1), (1, 1), (25, 1), (26, 2), (46, 2), (47, 3), (160, 7)])
def test_every_option_is_on_some_page_and_none_has_over_25(n, pages):
    select, done = make(n)
    seen = []
    for i in range(pages):
        assert len(select.options) <= 25
        seen += [o.value for o in select.options if o.value not in (NEXT, BACK)]
        assert (NEXT in [o.value for o in select.options]) == (i < pages - 1)
        if i < pages - 1:
            choose(select, NEXT)
    assert seen == [str(i) for i in range(n)] and done == []


def test_it_opens_on_the_page_of_the_choice():
    select, done = make(60, chosen=(50,))
    assert select.at == 2 and [o.value for o in select.options if o.default] == ["50"]
    choose(select, BACK)
    choose(select, "30")
    assert done == [["30"]]


def test_several_choices_add_up_over_pages():
    select, done = make(60, multi=True, chosen=(1, 30))
    choose(select, "2", NEXT)                                          # 1 unticked, 2 ticked, and on to the next page
    assert [o.value for o in select.options if o.default] == ["30"]
    choose(select, "30", "31")
    assert done == [["2", "30", "31"]]
