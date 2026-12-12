"""Who in a party needs support and whether the party gives it, for drafts and approved parties alike.

A player flagged in /helper needs `helpers` company: seated helpers, or players with a higher prog than theirs
(the same rule the solver uses). `required` needs make a miss an error for the organizer to fix; preferred ones are notes.
"""


def party_gaps(ctx, run, party_id):
    """[(discord_id, needed, have, required)] for the players of one party who do not get the support they need."""
    db = ctx.db
    needs = db.support_needs(run["fight_id"], run["guild_id"])
    members = db.party_members(party_id)
    if not needs or not members:
        return []
    prog = {}
    for m in members:
        row = db.get_player(m["discord_id"], run["fight_id"])
        prog[m["discord_id"]] = row["prog_index"] if row and row["prog_index"] is not None else -1
    out = []
    for m in members:
        did = m["discord_id"]
        need = needs.get(did)
        if not need or m["is_helper"]:
            continue                      # a helper in the seat is not the one being supported
        have = sum(1 for o in members if o["discord_id"] != did and (o["is_helper"] or prog[o["discord_id"]] > prog[did]))
        if have < need["helpers"]:
            out.append((did, need["helpers"], have, need["required"]))
    return out


def slot_gaps(ctx, run, slot_id):
    """{party_index (1-based): gaps} for the slot's parties that have any, drafts and approved ones."""
    out = {}
    for p in ctx.db.parties_of_slot(slot_id):
        gaps = party_gaps(ctx, run, p["id"])
        if gaps:
            out[p["party_index"] + 1] = gaps
    return out


def gap_lines(ctx, run, gaps_by_party):
    def name(d):
        row = ctx.db.get_player(d)
        return row["display_name"] if row else d
    lines = []
    for idx, gaps in sorted(gaps_by_party.items()):
        for did, need, have, required in gaps:
            lines.append(f"{'⚠' if required else 'ℹ'} Party {idx}: {name(did)} needs {need} helper(s) and has {have}"
                         + (" (required)" if required else ""))
    return lines
