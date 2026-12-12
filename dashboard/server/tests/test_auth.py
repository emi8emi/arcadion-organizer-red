"""Dashboard sessions: a login is re-checked against Discord, so losing the organizer role (or leaving the server)
ends the session within minutes instead of a week."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi", reason="dashboard env only: cd dashboard/server && uv run --with pytest python -m pytest")
from fastapi import HTTPException  # noqa: E402

for key, value in {"DISCORD_CLIENT_ID": "1", "DISCORD_CLIENT_SECRET": "x", "DISCORD_BOT_TOKEN": "x",
                   "DISCORD_GUILD_ID": "100", "ORGANIZER_ROLE_ID": "500", "SESSION_SECRET": "x",
                   "DATABASE_URL": "postgresql://unused/none"}.items():
    os.environ.setdefault(key, value)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import auth, config  # noqa: E402

NOW = 1_000_000.0


@pytest.fixture
def discord(monkeypatch):
    """What Discord says about the member: their roles, "gone" (left the server) or "error"."""
    state = {"member": ["500"], "settings_role": None, "asked": 0}

    async def member_roles(user_id):
        state["asked"] += 1
        return state["member"]
    monkeypatch.setattr(auth, "member_roles", member_roles)
    monkeypatch.setattr(auth, "settings_organizer_role", lambda: state["settings_role"])
    monkeypatch.setattr(auth, "_now", lambda: state.get("now", NOW))
    return state


def request(checked=NOW):
    return SimpleNamespace(session={"user": {"id": "7", "name": "Ann"}, "checked": checked})


def user(req):
    return asyncio.run(auth.current_user(req))


def test_a_recent_check_is_not_repeated(discord):
    req = request(checked=NOW - 60)
    assert user(req)["id"] == "7" and discord["asked"] == 0


def test_an_organizer_still_holding_the_role_stays_logged_in(discord):
    req = request(checked=NOW - auth.RECHECK_SECONDS - 1)
    assert user(req)["id"] == "7" and discord["asked"] == 1 and req.session["checked"] == NOW


@pytest.mark.parametrize("member", [["123"], auth.GONE])
def test_losing_the_role_or_leaving_the_server_ends_the_session(discord, member):
    discord["member"] = member
    req = request(checked=NOW - auth.RECHECK_SECONDS - 1)
    with pytest.raises(HTTPException) as e:
        user(req)
    assert e.value.status_code == 401 and req.session == {}


def test_discord_trouble_does_not_log_anyone_out(discord):
    discord["member"] = auth.ERROR
    req = request(checked=NOW - auth.RECHECK_SECONDS - 1)
    assert user(req)["id"] == "7" and req.session["checked"] == NOW - auth.RECHECK_SECONDS - 1


def test_the_organizer_role_set_with_settings_replaces_the_env_one_as_in_the_bot(discord):
    assert auth.is_organizer([config.ORGANIZER_ROLE_ID])
    discord["settings_role"] = "777"
    assert auth.is_organizer(["777"]) and not auth.is_organizer([config.ORGANIZER_ROLE_ID])


def test_a_session_from_before_the_checks_is_checked_at_once(discord):
    req = SimpleNamespace(session={"user": {"id": "7", "name": "Ann"}})
    assert user(req)["id"] == "7" and discord["asked"] == 1
