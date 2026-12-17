"""Event specs: the validator, the stored spec, announcing and opening on schedule, and the guided form."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

from bot import event_form, events, handlers, openings
from conftest import NOW, FakeAttachment, organizer, player, run_async

UTC = timezone.utc
FIGHT = "Ultima Weapon (Ultimate)"


def spec(**kw):
    base = {"name": "UWU week 1", "content": FIGHT, "days": ["2026-11-02", "2026-11-04"]}
    base.update(kw)
    return base


def resolve(ctx, s, now=NOW):
    return events.resolve(s, ctx.cfg, ctx.grid, ctx.db, now)


# ---------------------------------------------------------------- the validator

def test_defaults_come_from_config_and_the_plan_is_canonical(ctx):
    plan, errors = resolve(ctx, spec(days=["2026-11-04", {"date": "2026-11-02"}]))
    assert errors == [] and [d.day.isoformat() for d in plan.days] == ["2026-11-02", "2026-11-04"]   # sorted
    assert len(plan.days[0].slots) == 11 and plan.days[0].slots[0].key == "2026-11-02T08:00"
    assert plan.spec["version"] == 1 and plan.spec["content"] == FIGHT
    assert [d["date"] for d in plan.spec["days"]] == ["2026-11-02", "2026-11-04"]
    assert plan.cutoffs["2026-11-02"] == datetime(2026, 11, 2, 4, 59, tzinfo=UTC)          # 23:59 the evening before, EST


def test_a_range_expands_and_strings_are_shorthand(ctx):
    plan, _ = resolve(ctx, spec(days={"from": "2026-11-02", "to": "2026-11-05"}))
    assert [d.day.day for d in plan.days] == [2, 3, 4, 5]
    plan, _ = resolve(ctx, spec(days=["2026-11-02", {"date": "2026-11-03"}]))
    assert len(plan.days) == 2


def test_a_day_can_have_its_own_window_slot_length_and_cutoff(ctx):
    plan, errors = resolve(ctx, spec(first_start="17:00", last_start="20:00", days=[
        "2026-11-02",
        {"date": "2026-11-04", "first_start": "19:00", "last_start": "21:00", "slot_minutes": 120,
         "cutoff_at": "2026-11-03 18:00"}]))
    assert errors == []
    mon, wed = plan.days
    assert [s.key[11:] for s in mon.slots] == ["17:00", "18:30", "20:00"] and mon.slots[0].minutes == 90
    assert [s.key[11:] for s in wed.slots] == ["19:00", "21:00"] and wed.slots[0].minutes == 120
    assert wed.cutoff_utc == datetime(2026, 11, 3, 23, 0, tzinfo=UTC)                     # 18:00 EST
    assert len(plan.slots) == 5 and set(plan.cutoffs) == {"2026-11-02", "2026-11-04"}


def test_slots_do_not_have_to_sit_on_the_old_grid(ctx):
    plan, _ = resolve(ctx, spec(first_start="19:00", last_start="21:00", slot_minutes=60, days=["2026-11-02"]))
    assert [s.key[11:] for s in plan.slots] == ["19:00", "20:00", "21:00"]


def test_cutoff_timezone_and_explicit_cutoff_are_read_in_that_timezone(ctx):
    plan, errors = resolve(ctx, spec(cutoff_timezone="America/Sao_Paulo", days=[
        {"date": "2026-11-04", "cutoff_at": "2026-11-03T12:00"}]))
    assert errors == [] and plan.days[0].cutoff_utc == datetime(2026, 11, 3, 15, 0, tzinfo=UTC)   # BRT is UTC-3
    assert plan.spec["cutoff_timezone"] == "America/Sao_Paulo"
    assert "not a timezone" in resolve(ctx, spec(cutoff_timezone="Mars/Base"))[1][0]


def test_every_problem_is_reported(ctx):
    _, errors = resolve(ctx, spec(name="", content="Nope", first_start="x", slot_minutes=3, colour="red",
                                  cutoff={"time": "99:99", "days_before": 12}))
    joined = " ".join(errors)
    for part in ("name of 1 to 60", "know the content", "(first_start) must look like", "between 15 and 480",
                 "Unknown field", "(cutoff.time) must look like", "days_before"):
        assert part in joined, part
    assert resolve(ctx, "not an object")[1] == ["The event must be a JSON object."]
    assert "must be a date" in " ".join(resolve(ctx, spec(days=["Nov 2"]))[1])
    assert "Day 1 must be" in " ".join(resolve(ctx, spec(days=[5]))[1])
    assert "(cutoff_at) must look like" in " ".join(resolve(ctx, spec(days=[{"date": "2026-11-02", "cutoff_at": "tomorrow"}]))[1])
    assert "Unknown field(s) in day 1: when" in " ".join(resolve(ctx, spec(days=[{"date": "2026-11-02", "when": 1}]))[1])


def test_a_cutoff_after_the_first_slot_is_refused(ctx):
    _, errors = resolve(ctx, spec(days=[{"date": "2026-11-02", "cutoff_at": "2026-11-02 12:00"}]))
    assert "before its first party" in errors[0]


def test_announce_and_open_at_rules(ctx):
    plan, errors = resolve(ctx, spec(announce={"channel_id": "123", "ping_role_id": 456, "message": "Hi",
                                                "open_at": "2026-10-28 12:00"}))
    assert errors == [] and plan.open_at_utc == datetime(2026, 10, 28, 16, 0, tzinfo=UTC)   # EDT
    assert plan.announce == {"channel_id": "123", "ping_role_id": 456, "message": "Hi", "open_at": "2026-10-28 12:00"}
    bad = lambda **a: " ".join(resolve(ctx, spec(announce=a))[1])                              # noqa: E731
    assert "already in the past" in bad(open_at="2026-10-20 12:00")
    assert "before the first day's signups close" in bad(open_at="2026-11-05 12:00")
    assert "(announce.open_at) must look like" in bad(open_at="soon")
    assert "Discord id" in bad(channel_id="general") and "Discord id" in bad(ping_role_id="@everyone")
    assert "at most 500" in bad(message="x" * 501)
    assert "Unknown field(s) in announce" in bad(colour="red")


def test_describe_lists_every_day(ctx):
    plan, _ = resolve(ctx, spec(announce={"channel_id": "123", "ping_role_id": "456"}))
    text = events.describe(plan)
    assert "UWU week 1" in text and "Mon 02 Nov" in text and "Wed 04 Nov" in text and "11 party times, 8:00 AM–11:00 PM ET, 90 min each" in text
    assert "<#123>" in text and "<@&456>" in text and "/run edit" in text
    with_open, _ = resolve(ctx, spec(announce={"open_at": "2026-10-28 12:00"}))
    assert "Opens by itself" in events.describe(with_open)


# ---------------------------------------------------------------- the stored spec and /run spec

def test_a_run_made_before_specs_gets_a_rebuilt_spec(ctx, make_run):
    run = make_run(per_day=True)
    assert run["spec"] is None
    rebuilt = events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)
    assert rebuilt["name"] == "UWU week 1" and rebuilt["content"] == FIGHT
    assert [d["date"] for d in rebuilt["days"]] == ["2026-11-01", "2026-11-02", "2026-11-03"]
    first = rebuilt["days"][1]
    assert (first["first_start"], first["last_start"], first["slot_minutes"]) == ("08:00", "23:00", 90)
    assert first["cutoff_at"] == "2026-11-01 23:59"
    plan, errors = events.resolve(dict(rebuilt, name="Copy"), ctx.cfg, ctx.grid, ctx.db, NOW)
    assert errors == [] and len(plan.slots) == len(ctx.db.run_slots(run["id"]))             # the rebuilt spec is valid


def test_run_spec_sends_a_file_that_creates_the_same_event(ctx):
    run_async(handlers.submit_event(ctx, organizer(), spec(first_start="17:00", last_start="20:00")))
    it = organizer()
    run_async(handlers.run_spec(ctx, it, "uwu week 1"))
    [sent] = it.response.sent
    assert "uwu-week-1.event.json" == sent["file"].filename
    stored = json.loads(sent["file"].fp.read().decode())
    assert stored["name"] == "UWU week 1" and stored["first_start"] == "17:00"
    stored["name"] = "Copy"
    again = organizer()
    run_async(handlers.run_create(ctx, again, FakeAttachment(json.dumps(stored).encode())))
    assert "Created" in again.text
    a, b = (ctx.db.get_run(100, n) for n in ("uwu week 1", "copy"))
    assert [s["slot_key"] for s in ctx.db.run_slots(a["id"])] == [s["slot_key"] for s in ctx.db.run_slots(b["id"])]
    nope = organizer()
    run_async(handlers.run_spec(ctx, nope, "missing"))
    assert "No run called" in nope.text


# ---------------------------------------------------------------- announcing and opening

class FakeChannel:
    def __init__(self, id, fail=False):
        self.id, self.fail, self.sent = id, fail, []

    async def send(self, content=None, **kwargs):
        if self.fail:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
        self.sent.append({"content": content, **kwargs})
        return SimpleNamespace(id=9000 + len(self.sent))


@pytest.fixture
def channels(ctx):
    chans = {11: FakeChannel(11), 22: FakeChannel(22)}

    async def get_channel(cid):
        return chans[cid]
    ctx.get_channel = get_channel
    return chans


def created(ctx, **kw):
    run_async(handlers.submit_event(ctx, organizer(), spec(**kw)))
    return ctx.db.get_run(100, "uwu week 1")


def test_opening_posts_the_announcement_with_the_role_ping_once(ctx, channels):
    run = created(ctx, announce={"channel_id": "11", "ping_role_id": "456", "message": "Bring snacks"})
    it = organizer()
    run_async(handlers.run_open(ctx, it, "uwu week 1"))
    assert "is open" in it.text and "Announced in <#11>" in it.text
    [post] = channels[11].sent
    assert post["content"] == "<@&456>"                                    # the ping stays outside the card
    dates, card = post["embeds"]                                          # the dates card above the message card
    assert dates.title == "UWU week 1 — signups are open!" and dates.description is None
    assert [f.name for f in dates.fields] == ["📅 Mon 02 Nov", "📅 Wed 04 Nov"]
    assert "closes Sun 01 Nov, 11:59 PM ET (your time: <t:" in dates.fields[0].value and ":R>" in dates.fields[0].value
    assert "Bring snacks" in card.description and not card.fields and not card.title
    assert "/availability" in card.description and card.footer.text is None   # no lyrics source set
    assert post["allowed_mentions"].roles is True and post["allowed_mentions"].everyone is False
    assert ctx.db.run(run["id"])["announce_message_id"] == "9001"
    ctx.db.set_run_status(run["id"], "draft")                                    # reopening does not post again
    run_async(handlers.run_open(ctx, organizer(), "uwu week 1"))
    assert len(channels[11].sent) == 1


def test_no_channel_means_no_announcement_and_a_failed_post_warns(ctx, channels):
    created(ctx)
    it = organizer()
    run_async(handlers.run_open(ctx, it, "uwu week 1"))
    assert "is open" in it.text and "Announced" not in it.text and not channels[11].sent
    channels[22].fail = True
    run_async(handlers.submit_event(ctx, organizer(), spec(name="Second", announce={"channel_id": "22"})))
    ctx.db.set_run_status(ctx.db.get_run(100, "uwu week 1")["id"], "closed")
    it = organizer()
    run_async(handlers.run_open(ctx, it, "second"))
    assert "is open" in it.text and "could not post the announcement" in it.text
    assert ctx.db.run(ctx.db.get_run(100, "second")["id"])["status"] == "open"             # opening still worked


def test_an_event_opens_by_itself_at_open_at(ctx, channels, clock):
    run = created(ctx, announce={"channel_id": "11", "open_at": "2026-10-28 12:00"})        # 16:00 UTC
    assert run["open_at_utc"] == "2026-10-28T16:00:00+00:00" and run["status"] == "draft"
    assert run_async(openings.open_scheduled(ctx)) == 0                                    # too early
    clock["now"] = datetime(2026, 10, 28, 16, 0, tzinfo=UTC)
    assert run_async(openings.open_scheduled(ctx)) == 1
    done = ctx.db.run(run["id"])
    assert done["status"] == "open" and done["open_at_utc"] is None and len(channels[11].sent) == 1
    assert run_async(openings.open_scheduled(ctx)) == 0                                    # once only


def test_a_scheduled_opening_that_cannot_happen_tells_the_reminder_channel_once(ctx, channels, clock, make_run):
    ctx.cfg["reminder_channel_id"] = 22
    run = created(ctx, announce={"open_at": "2026-10-28 12:00"})
    clock["now"] = datetime(2027, 1, 1, tzinfo=UTC)                  # every day is past its cutoff by then
    assert run_async(openings.open_scheduled(ctx)) == 0
    assert ctx.db.run(run["id"])["status"] == "draft" and ctx.db.run(run["id"])["open_at_utc"] is None
    [note] = channels[22].sent
    assert "could not open **UWU week 1**" in note["content"] and "has already closed" in note["content"]
    assert run_async(openings.open_scheduled(ctx)) == 0 and len(channels[22].sent) == 1    # not retried


# ---------------------------------------------------------------- the guided form

def fill(modal, **values):
    for key, value in values.items():
        item = getattr(modal, key)
        if isinstance(item, discord.ui.TextInput):
            item._value = value
        else:
            item._values = value if isinstance(value, list) else [value]


def open_form(ctx):
    it = organizer()
    run_async(handlers.run_create(ctx, it))
    sent = it.response.sent[0]
    return sent["view"], sent["content"]


async def press(view, item, user=None):
    it = user or organizer()
    await item.callback(it)
    return it


def test_the_form_builds_the_event_step_by_step(ctx, channels):
    view, text = open_form(ctx)
    assert "1 ⬜ Basics" in text and view.create_button.disabled and view.days_select not in view.children

    async def scenario():
        basics = await press(view, next(c for c in view.children if getattr(c, "label", "") == "1 Basics"))
        modal = basics.response.modals[0]
        fill(modal, name="  UWU week 1 ", content=FIGHT, dates="2026-11-02 to 2026-11-05")
        sub = organizer()
        await modal.on_submit(sub)
        assert "4 days" in sub.response.edits[-1]["content"] and not view.create_button.disabled
        assert [o.value for o in view.days_select.options if o.default] == ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"]
        view.days_select._values = ["2026-11-02", "2026-11-04"]                      # untick two days
        await press(view, view.days_select)
        assert view.draft.days == ["2026-11-02", "2026-11-04"]

        times = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "2 Times"))).response.modals[0]
        fill(times, first="17:00", last="20:00", minutes="")
        await times.on_submit(organizer())
        cutoff = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "3 Signups close"))).response.modals[0]
        fill(cutoff, time="20:00", before="2", tz="America/Sao_Paulo")
        await cutoff.on_submit(organizer())

        view.day_edit._values = ["2026-11-04"]                                       # one day differs
        day = (await press(view, view.day_edit)).response.modals[0]
        day.items["first_start"]._value, day.items["slot_minutes"]._value = "19:00", "120"
        await day.on_submit(organizer())
        assert "✎" in [o.label for o in view.day_edit.options][1]

        ann = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "4 When & where it opens"))).response.modals[0]
        ann.channel._values = [SimpleNamespace(id=11)]
        ann.role._values = [SimpleNamespace(id=456)]
        ann.message._value, ann.open_at._value = "Let's go", "2026-10-28 12:00"
        await ann.on_submit(organizer())
        assert "posted in <#11>, pinging <@&456>, opens by itself Wed 28 Oct, 11:00 AM ET" in view.render()

        done = organizer()
        await press(view, view.create_button, done)
        return done
    done = run_async(scenario())
    assert "Created the event" in done.text and done.response.edits[-1]["view"] is None
    run = ctx.db.get_run(100, "uwu week 1")
    assert [d["day"] for d in ctx.db.run_days(run["id"])] == ["2026-11-02", "2026-11-04"]
    s = run["spec"]
    assert s["first_start"] == "17:00" and s["cutoff"] == {"time": "20:00", "days_before": 2}
    assert s["cutoff_timezone"] == "America/Sao_Paulo" and s["days"][1] == {"first_start": "19:00", "slot_minutes": 120,
                                                                            "date": "2026-11-04"}
    assert s["announce"] == {"channel_id": "11", "ping_role_id": "456", "message": "Let's go", "open_at": "2026-10-28 12:00"}
    assert run["open_at_utc"] == "2026-10-28T15:00:00+00:00"                          # 12:00 in Sao Paulo (UTC-3)


def test_the_form_shows_problems_and_blocks_create(ctx):
    view, _ = open_form(ctx)

    async def scenario():
        modal = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "1 Basics"))).response.modals[0]
        fill(modal, name="X", content=FIGHT, dates="2026-11-02")
        await modal.on_submit(organizer())
        assert not view.create_button.disabled
        times = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "2 Times"))).response.modals[0]
        fill(times, first="25:00", last="", minutes="")
        sub = organizer()
        await times.on_submit(sub)
        assert view.create_button.disabled and "Fix these" in sub.response.edits[-1]["content"]
        assert "(first_start) must look like" in sub.response.edits[-1]["content"]
        bad = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "1 Basics"))).response.modals[0]
        fill(bad, name="X", content=FIGHT, dates="next week")
        sub = organizer()
        await bad.on_submit(sub)
        assert "Dates:" in sub.response.edits[-1]["content"] and view.draft.days == ["2026-11-02"]   # unchanged
        far = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "1 Basics"))).response.modals[0]
        fill(far, name="X", content=FIGHT, dates="2026-11-02 to 2026-12-30")
        sub = organizer()
        await far.on_submit(sub)
        assert "at most 14 days" in sub.response.edits[-1]["content"]
    run_async(scenario())
    assert ctx.db.get_run(100) is None


def test_only_the_organizer_who_opened_the_form_can_use_it_and_cancel_creates_nothing(ctx):
    view, _ = open_form(ctx)
    assert run_async(view.interaction_check(organizer())) is True
    stranger = organizer()
    stranger.user.id = 77
    assert run_async(view.interaction_check(stranger)) is False
    it = organizer()
    run_async(view.cancel(it))
    assert "Cancelled" in it.response.edits[-1]["content"] and ctx.db.get_run(100) is None


def test_form_widgets_respect_discords_limits(ctx):
    view, text = open_form(ctx)
    assert len(text) <= 2000 and len(view.children) <= 25
    assert {c.row for c in view.children} <= {0, 1, 2, 3}

    async def scenario():
        for label in ("1 Basics", "2 Times", "3 Signups close", "4 When & where it opens"):
            m = (await press(view, next(c for c in view.children if getattr(c, "label", "") == label))).response.modals[0]
            assert len(m.title) <= 45 and 1 <= len(m.children) <= 5
            for child in m.children:
                assert len(child.text) <= 45 and len(child.description or "") <= 100
        basics = (await press(view, next(c for c in view.children if getattr(c, "label", "") == "1 Basics"))).response.modals[0]
        assert len(basics.content.options) <= 25
    run_async(scenario())


def test_parse_range():
    from datetime import date
    assert event_form.parse_range("2026-11-02 to 2026-11-08") == (date(2026, 11, 2), date(2026, 11, 8))
    assert event_form.parse_range("2026-11-02") == (date(2026, 11, 2), date(2026, 11, 2))
    assert event_form.parse_range("2026-11-02 – 2026-11-03")[1] == date(2026, 11, 3)
    with pytest.raises(ValueError):
        event_form.parse_range("2026-11-05 to 2026-11-02")
    with pytest.raises(ValueError):
        event_form.parse_range("whenever")


def test_no_text_box_inside_a_label_has_a_label_of_its_own(ctx):
    """Discord answers 400 'Cannot set label on a TextInput in a Label component' otherwise (it did, live)."""
    view, _ = open_form(ctx)

    async def scenario():
        modals = []
        for label in ("1 Basics", "2 Times", "3 Signups close", "4 When & where it opens"):
            modals.append((await press(view, next(c for c in view.children if getattr(c, "label", "") == label))).response.modals[0])
        from datetime import date
        view.draft.days, view.draft.first, view.draft.last = ["2026-11-02"], date(2026, 11, 2), date(2026, 11, 2)
        view.sync()
        view.day_edit._values = ["2026-11-02"]
        modals.append((await press(view, view.day_edit)).response.modals[0])
        return modals
    for modal in run_async(scenario()):
        payload = modal.to_components()
        for top in payload:
            inner = top.get("component", {})
            if inner.get("type") == 4:                                            # a text input inside a Label
                assert inner.get("label") is None, (modal.title, inner)             # null is fine, any text is refused


def test_a_refused_announcement_is_posted_once_the_permission_is_there(ctx, channels, clock):
    from datetime import timedelta
    from bot import retries
    channels[11].fail = True
    run = created(ctx, announce={"channel_id": "11"})
    it = organizer()
    run_async(handlers.run_open(ctx, it, "uwu week 1"))
    assert "is open" in it.text and "post it by myself" in it.text
    [row] = ctx.db.retries_of(100)
    assert row["kind"] == "announce" and row["channel_id"] == "11"
    channels[11].fail = False
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([row["what"]], [])
    assert len(channels[11].sent) == 1 and ctx.db.run(run["id"])["announce_message_id"]
    assert run_async(retries.run_due(ctx, 100, force=True)) == ([], [])     # posted once only


def test_a_day_with_more_slots_than_the_menu_holds_is_refused(ctx):
    _, errors = resolve(ctx, spec(days=[{"date": "2026-11-02", "first_start": "08:00", "last_start": "23:00",
                                         "slot_minutes": 30}]))
    assert any("31 party times" in e and "25" in e for e in errors)
    plan, errors = resolve(ctx, spec(days=[{"date": "2026-11-02", "first_start": "08:00", "last_start": "20:00",
                                            "slot_minutes": 30}]))
    assert errors == [] and len(plan.days[0].slots) == 25


def test_an_older_event_with_long_days_can_still_get_days_added(ctx):
    """Adding days re-reads the event's stored layout (stored=True); the limit is for new events only."""
    plan, errors = events.resolve(spec(days=[{"date": "2026-11-02", "first_start": "08:00", "last_start": "23:00",
                                              "slot_minutes": 30}]), ctx.cfg, ctx.grid, ctx.db, NOW, stored=True)
    assert errors == [] and len(plan.days[0].slots) == 31


def test_the_announce_channel_and_role_can_be_removed_again(ctx):
    """The pickers start on the current choice; emptying one removes it."""
    from types import SimpleNamespace
    from conftest import run_async
    draft = SimpleNamespace(channel_id="11", role_id="22", message="", open_at="", cutoff_timezone=None)

    async def redraw(it):
        pass
    owner = SimpleNamespace(draft=draft, ctx=ctx, notice="", redraw=redraw, visited=set())
    modal = event_form.AnnounceModal(owner)
    assert [o.id for o in modal.channel.default_values] == [11] and [o.id for o in modal.role.default_values] == [22]
    modal.channel._values, modal.role._values = [], []
    modal.message._value, modal.open_at._value = "", ""
    run_async(modal.on_submit(None))
    assert draft.channel_id is None and draft.role_id is None


# ---------------------------------------------------------------- plain wording (organizer screens)

def test_the_summary_says_party_times_not_candidate_slots(ctx):
    plan, errors = resolve(ctx, spec(days=["2026-11-02"]))
    text = events.describe(plan)
    assert not errors and "candidate" not in text and "party times" in text and "Cutoff" not in text
    first = events.day_lines(plan)[0]
    assert first.startswith("Mon 02 Nov: ") and "signups close Sun 01 Nov, 11:59 PM ET" in first


def test_event_check_errors_name_the_form_field_then_the_key(ctx):
    _, errors = resolve(ctx, spec(days=["2026-11-02"], first_start="25:00", announce={"open_at": "soon"}))
    assert any(e.startswith("First party starts at (first_start) must look like") for e in errors), errors
    assert any("Open signups at (announce.open_at) must look like 2026-12-31 20:00" in e for e in errors), errors


def test_a_closing_time_after_the_first_party_is_explained_plainly(ctx):
    _, errors = resolve(ctx, spec(days=["2026-11-02"], cutoff={"time": "23:00", "days_before": 0}, first_start="17:00"))
    assert any("closing time for Mon 02 Nov must be before its first party (17:00)" in e for e in errors), errors


def test_a_json_spec_upload_still_names_the_spec_key(ctx):
    it = organizer()
    run_async(handlers.submit_event(ctx, it, spec(days=["2026-11-02"], first_start="25:00")))
    assert "(first_start)" in it.text


# ---------------------------------------------------------------- the checklist form

def button(view, label):
    return next(c for c in view.children if getattr(c, "label", None) == label)


def step_labels(view):
    return [c.label for c in view.children if isinstance(c, discord.ui.Button)][:-3]      # without Create, Cancel and 🕒


async def submit(view, label, **values):
    modal = (await press(view, button(view, label))).response.modals[0]
    fill(modal, **values)
    it = organizer()
    await modal.on_submit(it)
    return it.response.edits[-1]["content"]


def test_the_form_starts_as_a_checklist_with_only_basics_highlighted(ctx):
    view, text = open_form(ctx)
    assert "1 ⬜ Basics" in text and "Nothing is saved until you press **Create event**" in text
    assert "4 ⬜ When & where it opens: not set" in text and "stays hidden from players" in text
    assert step_labels(view) == ["1 Basics", "2 Times", "3 Signups close", "4 When & where it opens"]
    assert button(view, "1 Basics").style == discord.ButtonStyle.primary
    assert {button(view, b).style for b in step_labels(view)[1:]} == {discord.ButtonStyle.secondary}
    assert view.days_select not in view.children and view.day_edit not in view.children


def test_the_checklist_ticks_each_step_and_moves_the_highlight(ctx):
    view, _ = open_form(ctx)

    async def scenario():
        text = await submit(view, "1 Basics", name="UWU week 1", content=FIGHT, dates="2026-11-02 to 2026-11-05")
        assert f"1 ✅ Basics: UWU week 1 · {FIGHT} · Mon 02 Nov – Thu 05 Nov (4 days)" in text
        assert "2 ⬜ Times: parties start from 8:00 AM to 11:00 PM ET, 90 minutes each (default)" in text
        assert "3 ⬜ Signups close: 11:59 PM the day before each day, ET (default)" in text
        assert view.days_select in view.children and view.day_edit in view.children
        assert button(view, "2 Times").style == discord.ButtonStyle.primary
        assert button(view, "1 Basics").style == discord.ButtonStyle.secondary
        text = await submit(view, "2 Times", first="17:00", last="20:00", minutes="")
        assert "2 ✅ Times: parties start from 5:00 PM to 8:00 PM ET, 90 minutes each" in text
        assert button(view, "3 Signups close").style == discord.ButtonStyle.primary
        assert view.days_select in view.children                                       # menus stay
        assert "Mon 02 Nov: 3 party times, 5:00 PM–8:00 PM ET, 90 min each · signups close Sun 01 Nov, 11:59 PM ET" in text
    run_async(scenario())


def test_step_4_says_when_and_where_once_it_is_set(ctx, channels):
    view, _ = open_form(ctx)

    async def scenario():
        await submit(view, "1 Basics", name="X", content=FIGHT, dates="2026-11-02")
        modal = (await press(view, button(view, "4 When & where it opens"))).response.modals[0]
        assert modal.title == "When and where signups open"
        modal.channel._values = [SimpleNamespace(id=11)]
        modal.open_at._value = "2026-10-28 12:00"
        it = organizer()
        await modal.on_submit(it)
        return it.response.edits[-1]["content"]
    text = run_async(scenario())
    assert "4 ✅ When & where it opens: posted in <#11>, opens by itself Wed 28 Oct, 12:00 PM ET" in text
    assert "stays hidden" not in text


def test_an_availability_event_has_three_steps_and_switching_back_restores_four(ctx):
    view, _ = open_form(ctx)

    async def scenario():
        await submit(view, "1 Basics", name="X", content="", kind="availability", dates="2026-11-02")
        assert step_labels(view) == ["1 Basics", "2 Times", "3 When & where it opens"]
        assert "Signups close" not in view.render() and button(view, "2 Times").style == discord.ButtonStyle.primary
        await submit(view, "1 Basics", name="X", content=FIGHT, kind="roles", dates="2026-11-02")
        assert step_labels(view) == ["1 Basics", "2 Times", "3 Signups close", "4 When & where it opens"]
        assert view.days_select in view.children
    run_async(scenario())


def test_a_step_filled_with_its_default_counts_as_set(ctx):
    view, _ = open_form(ctx)
    g = ctx.grid

    async def scenario():
        await submit(view, "1 Basics", name="X", content=FIGHT, dates="2026-11-02")
        return await submit(view, "2 Times", first=g.day_start, last=g.last_start, minutes=str(g.slot_minutes))
    text = run_async(scenario())
    assert "2 ✅ Times" in text and "Fix these" not in text and not view.create_button.disabled


def test_the_organizers_own_timezone_does_not_tick_signups_close(ctx):
    from bot import event_form
    ctx.db.upsert_player(500, "Org", tz="Europe/Berlin")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    assert "3 ⬜ Signups close: 11:59 PM the day before each day, Europe/Berlin time (default)" in it.response.sent[0]["content"]


def test_form_examples_use_dates_that_cant_be_misread(ctx):
    import re
    view, _ = open_form(ctx)
    view.draft.days = ["2026-11-02"]
    modals = [event_form.BasicsModal(view), event_form.TimesModal(view), event_form.CutoffModal(view),
              event_form.DayModal(view, "2026-11-02"), event_form.AnnounceModal(view)]
    for m in modals:
        for label in m.children:
            texts = [label.description or "", getattr(label.component, "placeholder", None) or ""]
            for text in texts:
                for day in re.findall(r"\b\d{4}-\d\d-(\d\d)\b", text):
                    assert int(day) > 12, (m.title, text)
    described = {label.text: label.description or "" for label in event_form.BasicsModal(view).children}
    assert "YYYY-MM-DD" in described["Dates"]
    described = {label.text: label.description or "" for label in event_form.AnnounceModal(view).children}
    assert "YYYY-MM-DD HH:MM" in described["Open signups at"]


def test_a_long_event_with_problems_still_fits_one_message(ctx):
    view, _ = open_form(ctx)

    async def scenario():
        await submit(view, "1 Basics", name="X" * 60, content=FIGHT, dates="2026-11-02 to 2026-11-15")
        return await submit(view, "2 Times", first="25:00", last="", minutes="")
    text = run_async(scenario())
    assert "Fix these" in text and len(text) <= 1990 and len(view.render()) <= 1990


def test_keeping_a_steps_defaults_ticks_it_and_moves_on(ctx):
    view, _ = open_form(ctx)

    async def scenario():
        await submit(view, "1 Basics", name="X", content=FIGHT, dates="2026-11-02")
        text = await submit(view, "2 Times", first="", last="", minutes="")              # kept the defaults
        assert "2 ✅ Times: parties start from 8:00 AM to 11:00 PM ET, 90 minutes each (default)" in text
        assert button(view, "3 Signups close").style == discord.ButtonStyle.primary
        await submit(view, "3 Signups close", time="", before="", tz="")
        modal = (await press(view, button(view, "4 When & where it opens"))).response.modals[0]
        it = organizer()
        await modal.on_submit(it)                                                       # nothing: open by hand
        text = it.response.edits[-1]["content"]
        assert "4 ✅ When & where it opens: no sign-up post, you open it with /run edit" in text
        assert {button(view, b).style for b in step_labels(view)} == {discord.ButtonStyle.secondary}
    run_async(scenario())


def test_a_new_event_is_never_called_a_draft(ctx):
    it = organizer()
    run_async(handlers.submit_event(ctx, it, spec(days=["2026-11-02"])))
    assert "as a draft" not in it.text and "not open yet" in it.text


# ---------------------------------------------------------------- ET first, then the organizer's own time

def test_day_lines_show_et_then_the_organizers_own_time(ctx):
    plan, errors = resolve(ctx, spec(days=["2026-11-02"]))
    assert not errors
    line = events.day_lines(plan, "America/Los_Angeles")[0]
    assert line == ("Mon 02 Nov: 11 party times, 8:00 AM–11:00 PM ET · yours 5:00 AM–8:00 PM, 90 min each · "
                    "signups close Sun 01 Nov, 11:59 PM ET · yours 8:59 PM")


def test_a_new_york_organizer_sees_et_only(ctx):
    plan, _ = resolve(ctx, spec(days=["2026-11-02"]))
    line = events.day_lines(plan)[0]
    assert "8:00 AM–11:00 PM ET, 90 min each" in line and "yours" not in line
    assert line.endswith("signups close Sun 01 Nov, 11:59 PM ET")


def test_describe_shows_the_opening_time_in_et_and_yours(ctx):
    plan, _ = resolve(ctx, spec(announce={"open_at": "2026-10-28 12:00"}))
    text = events.describe(plan, "Asia/Tokyo")
    assert "Opens by itself Wed 28 Oct, 12:00 PM ET · yours Thu 1:00 AM." in text
    assert "Closing times are in" not in text


def test_the_form_preview_uses_the_organizers_timezone(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    assert view.my_tz == "America/Los_Angeles"
    view.draft.name, view.draft.content = "UWU", FIGHT
    view.draft.first = view.draft.last = datetime(2026, 11, 2).date()
    view.draft.days = ["2026-11-02"]
    view.sync()
    text = view.render()
    assert "Times: parties start from 8:00 AM to 11:00 PM ET" in text
    assert "8:00 AM–11:00 PM ET · yours 5:00 AM–8:00 PM" in text


def test_the_form_says_which_clock_each_time_is_typed_on(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    labels = [label.text for label in event_form.TimesModal(view).children]
    assert labels[:2] == ["First party starts at (ET)", "Last party starts at (ET)"]
    described = {label.text: label.description or "" for label in event_form.AnnounceModal(view).children}
    assert "Pacific (US) time" in described["Open signups at"]
    assert "Signups close: 11:59 PM the day before each day, Pacific (US) time" in view.render()


def test_a_fourteen_day_preview_in_another_timezone_still_shows_every_day(ctx):
    ctx.db.upsert_player(500, "Org", tz="Asia/Tokyo")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    view.draft.name, view.draft.content = "UWU", FIGHT
    view.draft.message = "x" * 400
    view.draft.first, view.draft.last = datetime(2026, 11, 2).date(), datetime(2026, 11, 15).date()
    view.draft.days = view.draft.range_days()
    view.sync()
    text = view.render()
    assert len(text) <= 1990 and "Sun 15 Nov:" in text and "(Your time is ET +14h.)" in text


def test_the_created_message_fits_a_long_event_for_a_reader_far_from_et(ctx):
    ctx.db.upsert_player(500, "Org", tz="Pacific/Auckland")
    it = organizer(user_id=500)
    assert run_async(handlers.submit_event(ctx, it, spec(days={"from": "2026-11-02", "to": "2026-11-15"})))
    text = it.response.sent[-1]["content"]
    assert len(text) <= 1990 and "Sun 15 Nov:" in text and "(Your time is ET +18h.)" in text
    assert "Use /run edit to open it" in text and "No reminder channel" in text


# ---------------------------------------------------------------- the organizer's own timezone, from the form

def _form_tz_button(view):
    return next(c for c in view.children if getattr(c, "label", "") == "🕒 Your timezone")


def _pick_tz(picker, tz, user_id=500):
    picker.select._values = [tz]
    it = organizer(user_id=user_id)
    run_async(picker.chosen(it))
    return it


def test_the_form_changes_the_organizers_timezone_in_place(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    assert "Times show in ET, then yours (Pacific (US))" in view.render()
    press_it = organizer(user_id=500)
    run_async(_form_tz_button(view).callback(press_it))
    picker = press_it.response.edits[0]["view"]
    assert "Your timezone" in press_it.response.edits[0]["content"]
    back = _pick_tz(picker, "Asia/Tokyo")
    assert ctx.db.get_player("500")["tz"] == "Asia/Tokyo"
    assert back.response.edits[0]["view"] is view and view.my_tz == "Asia/Tokyo"
    assert view.draft.cutoff_timezone == "Asia/Tokyo"                     # it was the default: it follows
    assert "Saved: your timezone is **Japan & Korea" in back.response.edits[0]["content"]
    assert "Times show in ET, then yours (Japan & Korea)" in back.response.edits[0]["content"]


def test_a_closing_timezone_the_organizer_typed_stays(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    view.draft.cutoff_timezone = "Europe/London"
    press_it = organizer(user_id=500)
    run_async(_form_tz_button(view).callback(press_it))
    _pick_tz(press_it.response.edits[0]["view"], "Asia/Tokyo")
    assert view.draft.cutoff_timezone == "Europe/London"


def test_back_from_the_picker_changes_nothing(ctx):
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    press_it = organizer(user_id=500)
    run_async(_form_tz_button(view).callback(press_it))
    picker = press_it.response.edits[0]["view"]
    back_button = next(c for c in picker.children if getattr(c, "label", "") == "← Back")
    back = organizer(user_id=500)
    run_async(back_button.callback(back))
    assert back.response.edits[0]["view"] is view and ctx.db.get_player("500") is None


def _modal_hints(modal):
    return {label.text: label.description or "" for label in modal.children}


def test_the_party_times_hint_gives_the_organizers_own_time(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    view.draft.first = datetime(2026, 11, 2).date()
    hint = _modal_hints(event_form.TimesModal(view))["First party starts at (ET)"]
    assert "20:00 is 8:00 PM ET, 5:00 PM for you" in hint and len(hint) <= 100


def test_the_party_times_hint_says_when_its_another_day_for_the_organizer(ctx):
    ctx.db.upsert_player(500, "Org", tz="Asia/Tokyo")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    view.draft.first = datetime(2026, 11, 2).date()
    hint = _modal_hints(event_form.TimesModal(view))["First party starts at (ET)"]
    assert "20:00 is 8:00 PM ET, 10:00 AM the next day for you" in hint and len(hint) <= 100


def test_the_party_times_hint_stays_et_only_for_an_et_organizer(ctx):
    view, _ = open_form(ctx)
    hint = _modal_hints(event_form.TimesModal(view))["First party starts at (ET)"]
    assert "20:00 is 8:00 PM ET." in hint and "for you" not in hint


def test_the_closing_timezone_box_says_what_empty_means(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    modal = event_form.CutoffModal(view)
    hint = _modal_hints(modal)["Timezone"]
    assert hint == "Starts on yours, Pacific (US). Empty = ET. 🕒 Your timezone changes the default."
    assert modal.tz.default == "America/Los_Angeles"


def test_the_closing_timezone_box_for_an_et_organizer(ctx):
    view, _ = open_form(ctx)
    hint = _modal_hints(event_form.CutoffModal(view))["Timezone"]
    assert hint == "Empty = ET, your timezone. 🕒 Your timezone changes the default."


def test_one_days_modal_names_the_clock_of_each_time(ctx):
    ctx.db.upsert_player(500, "Org", tz="America/Los_Angeles")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    hints = _modal_hints(event_form.DayModal(view, "2026-11-02"))
    assert "First party starts at (ET)" in hints and "Last party starts at (ET)" in hints
    assert hints["Signups close at"] == "YYYY-MM-DD HH:MM, Pacific (US) time. Empty = same as the other days."
    view.draft.cutoff_timezone = ""
    hints = _modal_hints(event_form.DayModal(view, "2026-11-02"))
    assert hints["Signups close at"] == "YYYY-MM-DD HH:MM, ET. Empty = same as the other days."
