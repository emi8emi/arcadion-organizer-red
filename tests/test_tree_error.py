"""The slash-command error handler must never raise itself: when Discord is unreachable or the interaction expired,
the apology cannot be sent either, and that is only worth a log line."""
from types import SimpleNamespace

import discord

from bot.app import RaidBot
from conftest import run_async


class Response:
    def __init__(self, error):
        self.error = error

    def is_done(self):
        return False

    async def send_message(self, *a, **kw):
        raise self.error


def test_the_error_handler_survives_an_expired_interaction_and_a_network_failure(caplog):
    expired = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown interaction"})
    for error in (expired, OSError("Name or service not known")):
        it = SimpleNamespace(response=Response(error), followup=None)
        run_async(RaidBot.on_tree_error(None, it, RuntimeError("boom")))      # must not raise
