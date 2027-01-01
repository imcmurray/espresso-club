"""Slack bot: top-up amount parsing and the /espresso slash command.

slack_bolt and apscheduler are replaced with stand-ins, and no test makes a
network call.
"""

from __future__ import annotations

import importlib.util
import itertools
import logging
import sys
import types
from pathlib import Path

import httpx
import pytest

BOT_PATH = Path(__file__).resolve().parent.parent / "slack_bot" / "bot.py"
BOT_TOKEN = "dummy-bot-token"
APP_TOKEN = "dummy-app-token"
APP_URL = "http://espresso.test"
_names = itertools.count()

USAGE = "/espresso topup 25"
NOT_REGISTERED = "You're not registered yet — type `/espresso join`."
REGISTERED = {"found": True, "id": 7, "name": "Ann", "balance_usd": 3.5}
BOARD = [{"name": "Ann", "drinks": 4, "usd": 2.5},
         {"name": "Bob", "drinks": 1, "usd": 0.4}]


@pytest.fixture
def bot(monkeypatch):
    class App:
        def __init__(self, token=None, **kwargs):
            self.client = None

        def command(self, name):
            return lambda function: function

    stubs = {name: types.ModuleType(name) for name in (
        "slack_bolt", "slack_bolt.adapter", "slack_bolt.adapter.socket_mode",
        "apscheduler", "apscheduler.schedulers",
        "apscheduler.schedulers.background")}
    stubs["slack_bolt"].App = App
    stubs["slack_bolt.adapter.socket_mode"].SocketModeHandler = object
    stubs["apscheduler.schedulers.background"].BackgroundScheduler = object
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)

    monkeypatch.setenv("SLACK_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("SLACK_APP_TOKEN", APP_TOKEN)
    monkeypatch.setenv("ESPRESSO_APP_URL", APP_URL)
    monkeypatch.delenv("LOW_BALANCE_THRESHOLD_USD", raising=False)
    monkeypatch.delenv("LEADERBOARD_CHANNEL", raising=False)

    spec = importlib.util.spec_from_file_location(
        f"espresso_bot_under_test_{next(_names)}", BOT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_app(monkeypatch, bot, answer):
    """Replace call_app; `answer` is returned, or raised if an exception."""
    calls = []

    def call_app(method, path, **kwargs):
        calls.append((method, path))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(bot, "call_app", call_app)
    return calls


def _command(bot, text):
    """Run the slash command and return the replies."""
    events = []
    replies = []

    def ack(*args, **kwargs):
        events.append("ack")

    def respond(message, *args, **kwargs):
        events.append("respond")
        replies.append(message)

    bot.handle_espresso(ack=ack, body={"text": text, "user_id": "U1"},
                        respond=respond, client=None)
    assert events[:1] == ["ack"] and events.count("ack") == 1
    return replies


# ---- parse_topup_amount (AC 1, 2) ------------------------------------------

@pytest.mark.parametrize("text,expected", [
    (None, 10.0), ("25", 25.0), ("$25", 25.0), ("12.50", 12.5),
    ("$12.5", 12.5), ("12.349", 12.35),
    # Outside the app's limits: the bot does not know them.
    ("0.5", 0.5), ("100000", 100000.0)])
def test_parse_amount(bot, text, expected):
    assert bot.parse_topup_amount(text) == expected


@pytest.mark.parametrize("text", [
    "", "$", "$$5", "abc", "$abc", "1,000", "nan", "inf", "-inf", "$inf",
    "$nan", "1e999", "0", "0.001", "-5", "$-5"])
def test_parse_unusable_amount(bot, text):
    assert bot.parse_topup_amount(text) is None


# ---- topup command (AC 3, 4) -----------------------------------------------

@pytest.mark.parametrize("word", [
    "abc", "nan", "inf", "0", "-5", "$", "0.001"])
def test_bad_amount_gets_usage_reply(bot, monkeypatch, word):
    calls = _fake_app(monkeypatch, bot, REGISTERED)
    [reply] = _command(bot, f"topup {word}")
    assert USAGE in reply
    assert calls == []


def test_usage_reply_does_not_echo_input(bot, monkeypatch):
    _fake_app(monkeypatch, bot, REGISTERED)
    [reply] = _command(bot, "topup <!channel>")
    assert "<!channel>" not in reply


@pytest.mark.parametrize("text,amount", [
    ("topup 25", "25.00"), ("topup $25", "25.00"), ("topup", "10.00"),
    ("  TopUp   25  ", "25.00"), ("topup 25 please", "25.00"),
    ("topup 12.349", "12.35")])
def test_topup_reply_has_amount_in_link(bot, monkeypatch, text, amount):
    calls = _fake_app(monkeypatch, bot, REGISTERED)
    [reply] = _command(bot, text)
    assert reply == (
        f"Tap to top up *${amount}*: {APP_URL}/topup/7?amount={amount}")
    assert calls == [("GET", "/api/slack/user/U1")]


# ---- working app (AC 5) ----------------------------------------------------

def test_balance_reply(bot, monkeypatch):
    _fake_app(monkeypatch, bot, REGISTERED)
    [reply] = _command(bot, "balance")
    assert "Ann" in reply and "$3.50" in reply


def test_leaderboard_reply(bot, monkeypatch):
    _fake_app(monkeypatch, bot, BOARD)
    [reply] = _command(bot, "leaderboard")
    assert "1. Ann — 4 drinks, $2.50\n2. Bob — 1 drinks, $0.40" in reply


def test_empty_leaderboard_reply(bot, monkeypatch):
    _fake_app(monkeypatch, bot, [])
    assert _command(bot, "leaderboard") == [
        "Leaderboard is empty — go drink some coffee!"]


@pytest.mark.parametrize("text", ["balance", "topup", "topup 25"])
def test_unregistered_user(bot, monkeypatch, text):
    _fake_app(monkeypatch, bot, {"found": False})
    assert _command(bot, text) == [NOT_REGISTERED]


@pytest.mark.parametrize("text", ["join", "", "help", "whatever"])
def test_join_and_help_make_no_app_call(bot, monkeypatch, text):
    calls = _fake_app(monkeypatch, bot, httpx.ConnectError("down"))
    [reply] = _command(bot, text)
    assert "onboard" in reply
    assert calls == []


# ---- app errors (AC 6, 7) --------------------------------------------------

SECRET = f"failed {APP_URL}/x?token={BOT_TOKEN}&app={APP_TOKEN}"


def _status_error():
    request = httpx.Request("GET", f"{APP_URL}/x?token={BOT_TOKEN}",
                            headers={"Authorization": f"Bearer {APP_TOKEN}"})
    return httpx.HTTPStatusError(
        SECRET, request=request,
        response=httpx.Response(500, request=request, text=SECRET))


ERRORS = {
    "ConnectError": lambda: httpx.ConnectError(SECRET),
    "ReadTimeout": lambda: httpx.ReadTimeout(SECRET),
    "HTTPStatusError": _status_error,
    "InvalidURL": lambda: httpx.InvalidURL(SECRET),
}


@pytest.mark.parametrize("sub", ["balance", "topup", "leaderboard"])
@pytest.mark.parametrize("error", list(ERRORS))
def test_app_error_replies_and_logs_once(bot, monkeypatch, caplog, sub, error):
    calls = _fake_app(monkeypatch, bot, ERRORS[error]())
    caplog.set_level(logging.DEBUG)
    [reply] = _command(bot, sub)
    assert len(calls) == 1
    assert "try again in a minute" in reply

    [record] = [r for r in caplog.records if r.name == "espresso-bot"]
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert sub in message and error in message
    if error == "HTTPStatusError":
        assert "500" in message
    assert record.exc_info is None and record.stack_info is None

    for secret in (BOT_TOKEN, APP_TOKEN, APP_URL):
        assert secret not in caplog.text
        assert secret not in reply


# ---- call_app itself keeps raising (behaviour 12) --------------------------

def _transport(monkeypatch, handler):
    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def _refuse(request):
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize("handler,error", [
    (_refuse, httpx.ConnectError),
    (lambda request: httpx.Response(500), httpx.HTTPStatusError)])
def test_call_app_and_scheduled_jobs_still_raise(bot, monkeypatch,
                                                 handler, error):
    _transport(monkeypatch, handler)
    monkeypatch.setattr(bot, "LEADERBOARD_CHANNEL", "C1")
    with pytest.raises(error):
        bot.call_app("GET", "/api/leaderboard")
    with pytest.raises(error):
        bot.daily_low_balance_pings()
    with pytest.raises(error):
        bot.weekly_leaderboard()


def test_command_handles_a_real_error_status(bot, monkeypatch):
    _transport(monkeypatch, lambda request: httpx.Response(503))
    [reply] = _command(bot, "balance")
    assert "try again in a minute" in reply
