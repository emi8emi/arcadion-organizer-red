"""/trust: organizers see a player's trust per fight (docs/feedback-and-scoring.md) and can override the band."""
from . import handlers, trust

LEVELS = ("high", "low", "auto")


async def trust_command(ctx, interaction, player, content=None, level=None):
    if not await handlers.require_organizer(ctx, interaction):
        return
    db = ctx.db
    if content:
        fight = db.find_fight(content)
        if fight is None:
            return await handlers.say(interaction, f"No fight called '{content}'.")
        fights = [fight]
    else:
        fights = db.fights()
    if not fights:
        return await handlers.say(interaction, "No fights are set up yet.")
    did, name = str(player.id), player.display_name
    if level:
        if level not in LEVELS:
            return await handlers.say(interaction, "Pick high, low or auto.")
        if len(fights) > 1:
            return await handlers.say(interaction, "Name the fight (content:) to change the trust for.")
        fight = fights[0]
        if level == "auto":
            had = db.clear_trust_override(did, fight["id"])
            note = (f"{name}'s trust on {fight['name']} follows their track record again." if had else
                    f"{name} had no override on {fight['name']}; their trust follows their track record.")
        else:
            db.set_trust_override(did, fight["id"], level, interaction.user.id, ctx.now())
            note = f"{name}'s trust on {fight['name']} is now **{level}** (override). `level:auto` undoes it."
        return await handlers.say(interaction, note + " It applies from the next export.")
    lines = [f"**Trust of {name}** (the next export uses it):"]
    every = trust.trust_many(db, ctx.cfg, [did], [f["id"] for f in fights], ctx.now())   # one read for all fights
    for f in fights:
        t = every[f["id"]][did]
        lines.append(f"• {f['name']}: **{t.band}** ({t.value:.2f}, {t.events} event{'' if t.events == 1 else 's'})"
                     + (f" · override: {t.override}" if t.override else ""))
    await handlers.say(interaction, "\n".join(lines)[:1990])
