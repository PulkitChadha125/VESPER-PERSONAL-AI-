import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from vesper.tasks.reminders import (
    ReminderError,
    ReminderRequest,
    due_options,
    looks_like_reminder,
    parse_remind,
)

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2027, 1, 6, 3, 30, tzinfo=UTC)  # Wednesday 09:00 in India


def local(value):
    return value.astimezone(IST).strftime("%d %H:%M")


@pytest.mark.parametrize(
    ("args", "due", "text"),
    [
        ("30m call client", "06 09:30", "call client"),
        ("2h x", "06 11:00", "x"),
        ("1h30m x", "06 10:30", "x"),
        ("1d x", "07 09:00", "x"),
        ("18:30 gym", "06 18:30", "gym"),
        ("08:00 late today", "07 08:00", "late today"),
        ("09:00 exactly now", "07 09:00", "exactly now"),
        ("9:05 soon", "06 09:05", "soon"),
    ],
)
def test_parse(args, due, text):
    result = parse_remind(args, NOW, IST)
    assert (local(result[0]), result[1]) == (due, text)


@pytest.mark.parametrize(
    "args",
    [
        "",
        "30m",
        "18:30",
        "25:00 x",
        "12:60 x",
        "0m x",
        "soon x",
        "9999d x",
        "-5m x",
        "30m " + "x" * 501,
    ],
)
def test_parse_rejects(args):
    with pytest.raises(ReminderError):
        parse_remind(args, NOW, IST)


# Delivery


async def test_reminder_is_sent_once_and_on_time(v):
    assert "today at 09:30" in (await v.say("/remind 30m call client"))[0]
    assert await v.tick() == []
    v.clock.advance(minutes=30)
    assert await v.tick() == ["Reminder: call client"]
    assert await v.tick() == []


async def test_reminders_survive_restart_and_late_ones_are_marked(v):
    await v.say("/remind 30m early")
    await v.say("/remind 5h later")
    await v.restart()
    v.clock.advance(hours=2)
    sent = await v.tick()
    assert len(sent) == 1
    assert sent[0].startswith("Reminder: early\n(Late: this was due today at 09:30")
    await v.restart()
    assert await v.tick() == []
    v.clock.advance(hours=3)
    assert await v.tick() == ["Reminder: later"]


async def test_failed_delivery_is_retried(v):
    await v.say("/remind 1m x")
    v.clock.advance(minutes=1)
    v.telegram.offline = True
    assert await v.tick() == []
    v.telegram.offline = False
    v.clock.advance(minutes=2)
    assert (await v.tick())[0].startswith("Reminder: x")


async def test_list_and_cancel(v):
    assert await v.say("/reminders") == ["No reminders."]
    await v.say("/remind 18:30 gym")
    assert "1. today at 18:30: gym" in (await v.say("/reminders"))[0]
    assert "cancelled" in (await v.say("/cancel 1"))[0]
    assert "no waiting" in (await v.say("/cancel 1"))[0]
    assert "Use /cancel" in (await v.say("/cancel abc"))[0]
    v.clock.advance(days=1)
    assert not any("gym" in text for text in await v.tick())


# Plain language


def request(**fields):
    return ReminderRequest(action="create_reminder", **{"text": "call", **fields})


@pytest.mark.parametrize(
    ("message", "fields", "expected"),
    [
        ("remind me in 2 hours", {"in_minutes": 120}, ["06 11:00"]),
        ("remind me at 6 to call", {"hour": 6}, ["06 18:00", "07 06:00"]),
        # The model invented "pm": the owner's words do not say it, so ask.
        ("remind me at 6 to call", {"hour": 18}, ["06 18:00", "07 06:00"]),
        ("remind me at 6pm", {"hour": 18}, ["06 18:00"]),
        ("remind me at 6 pm", {"hour": 6}, ["06 18:00"]),
        ("remind me at 6 in the morning", {"hour": 6}, ["07 06:00"]),
        ("remind me at 18:30", {"hour": 18, "minute": 30}, ["06 18:30"]),
        ("remind me at 6 that I am late", {"hour": 6}, ["06 18:00", "07 06:00"]),
        ("remind me at 12 at night", {"hour": 12}, ["07 00:00"]),
        ("remind me tomorrow at 7 am", {"hour": 7, "day": "tomorrow"}, ["07 07:00"]),
        ("remind me friday 5 pm", {"hour": 17, "day": "friday"}, ["08 17:00"]),
        ("remind me wednesday 8 am", {"hour": 8, "day": "wednesday"}, ["13 08:00"]),
        # Only the evening is left today, so there is nothing to ask.
        ("remind me today at 8", {"hour": 8, "day": "today"}, ["06 20:00"]),
    ],
)
def test_due_options(message, fields, expected):
    assert [local(d) for d in due_options(request(**fields), message, NOW, IST)] == expected


@pytest.mark.parametrize(
    ("message", "fields"),
    [
        ("remind me to call", {}),
        ("remind me at 6 pm", {"hour": 18, "text": " "}),
        ("remind me today at 8 am", {"hour": 8, "day": "today"}),
        ("remind me", {"hour": 8, "in_minutes": 5}),
    ],
)
def test_unclear_requests_are_not_guessed(message, fields):
    with pytest.raises(ReminderError):
        due_options(request(**fields), message, NOW, IST)


def test_ordinary_chat_does_not_look_like_a_reminder():
    assert looks_like_reminder("Remind me at 6 to call")
    assert not looks_like_reminder("What is the capital of France?")


def form(**fields):
    return json.dumps({"action": "create_reminder", "text": "call the client", **fields})


async def test_confirm_creates_one_reminder(v):
    v.web.replies = [form(hour=18)]
    question = (await v.say("remind me at 6 pm to call the client"))[0]
    assert "Set this reminder?" in question and "today at 18:00" in question
    assert v.web.requests[0]["model"] == "qwen3.5:2b-q4_K_M"
    assert v.web.requests[0]["format"]["type"] == "object"
    assert v.storage.pending_reminders() == []
    data = v.telegram.buttons[0]["callback_data"]
    assert "Reminder 1 set" in (await v.press(data))[0]
    assert "expired" in (await v.press(data))[0]
    assert len(v.storage.pending_reminders()) == 1


async def test_ambiguous_time_asks(v):
    v.web.replies = [form(hour=6)]
    await v.say("remind me at 6 to call the client")
    labels = [b["text"] for b in v.telegram.buttons]
    assert labels == ["today at 18:00", "tomorrow at 06:00", "Cancel"]
    await v.press(v.telegram.buttons[1]["callback_data"])
    assert local(v.storage.pending_reminders()[0].due_at) == "07 06:00"


async def test_cancel_button_and_stranger_press(v):
    v.web.replies = [form(in_minutes=5)]
    await v.say("remind me in 5 minutes to call the client")
    create, cancel = (b["callback_data"] for b in v.telegram.buttons)
    assert await v.press(create, user=999, replies=0) == []
    assert "Nothing was saved" in (await v.press(cancel))[0]
    assert v.storage.pending_reminders() == []


async def test_confirming_too_late_saves_nothing(v):
    v.web.replies = [form(in_minutes=5)]
    await v.say("remind me in 5 minutes to call the client")
    data = v.telegram.buttons[0]["callback_data"]
    v.clock.advance(minutes=10)
    assert "already passed" in (await v.press(data))[0]
    assert v.storage.pending_reminders() == []


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        '{"action": "run_shell"}',
        '{"action": "create_reminder", "hour": 99}',
        '{"action": "create_reminder", "text": "x", "extra": 1}',
    ],
)
async def test_invalid_json_asks_instead_of_guessing(v, reply):
    v.web.replies = [reply]
    assert "/remind" in (await v.say("remind me about stuff"))[0]
    assert v.telegram.buttons == []
    assert v.storage.pending_reminders() == []


async def test_not_a_reminder_becomes_chat(v):
    v.web.replies = ['{"action": "none"}', "It was in 1999."]
    assert await v.say("remind me what year that film came out?") == ["It was in 1999."]


async def test_offline_during_plain_language(v):
    v.web.replies = [httpx.ConnectError("x")]
    assert "offline" in (await v.say("remind me at 6 pm to call"))[0]
