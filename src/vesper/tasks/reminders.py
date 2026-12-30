"""Reminder times: parsing, formatting and plain-language requests."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import ModelConfig
from ..llm import OllamaClient

MAX_TEXT = 500
MAX_AHEAD = timedelta(days=366)
USAGE = "Use /remind 30m call client, or /remind 18:30 gym"

_DURATION = re.compile(r"(?:(\d{1,4})d)?(?:(\d{1,5})h)?(?:(\d{1,6})m)?", re.IGNORECASE)
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


class ReminderError(ValueError):
    """The request could not be understood. The message is shown to the owner."""


def next_clock_time(at: time, now: datetime, tz: ZoneInfo, days: int | None = None) -> datetime:
    """The next time the clock shows `at`, or that time `days` days from today."""
    local = now.astimezone(tz)
    due = datetime.combine(local.date() + timedelta(days=days or 0), at, tz)
    if days is None and due <= local:
        due = datetime.combine(local.date() + timedelta(days=1), at, tz)
    return due.astimezone(UTC)


def parse_remind(args: str, now: datetime, tz: ZoneInfo) -> tuple[datetime, str]:
    """Parse '<when> <text>' from /remind. Returns the UTC due time and the text."""
    when, _, text = args.strip().partition(" ")
    text = text.strip()
    if not when or not text:
        raise ReminderError(USAGE)
    if len(text) > MAX_TEXT:
        raise ReminderError(f"Please keep the reminder under {MAX_TEXT} characters.")

    if clock := _CLOCK.fullmatch(when):
        hour, minute = int(clock[1]), int(clock[2])
        if hour > 23 or minute > 59:
            raise ReminderError(f"{when} is not a valid 24-hour time.")
        return next_clock_time(time(hour, minute), now, tz), text

    duration = _DURATION.fullmatch(when)
    if not duration:
        raise ReminderError(f"I did not understand the time {when!r}. {USAGE}")
    days, hours, minutes = (int(part or 0) for part in duration.groups())
    delta = timedelta(days=days, hours=hours, minutes=minutes)
    if not timedelta(0) < delta <= MAX_AHEAD:
        raise ReminderError("The time must be between 1 minute and 1 year from now.")
    return now + delta, text


def format_time(value: datetime, now: datetime, tz: ZoneInfo) -> str:
    local, today = value.astimezone(tz), now.astimezone(tz).date()
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(
        (local.date() - today).days, f"{local:%a} {local.day} {local:%b}"
    )
    return f"{day} at {local:%H:%M}"


# Plain-language requests. The model only fills in this form. Python does the date arithmetic,
# checks the result, and the owner confirms before anything is saved.

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class ReminderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create_reminder", "none"]
    text: str = Field(default="", max_length=MAX_TEXT)
    in_minutes: int | None = Field(default=None, ge=1, le=60 * 24 * 366)
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int | None = Field(default=None, ge=0, le=59)
    day: (
        Literal[
            "today",
            "tomorrow",
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        ]
        | None
    ) = None


_PROMPT = """Turn the user's message into JSON. Reply with JSON only.
- action: "create_reminder" if they ask to be reminded of something, otherwise "none".
- text: what to remind them about, short, in their words, without the time.
- in_minutes: only for a delay such as "in 2 hours" (120). Otherwise null.
- hour, minute: only for a clock time, in 24-hour form. "6:30 pm" is hour 18, minute 30.
  If am or pm is not stated, copy the hour as written. Otherwise null.
- day: today, tomorrow or a weekday, only if they say one. Otherwise null.
Use null for anything they did not say. Never guess a time."""

_MAYBE_REMINDER = re.compile(r"\bremind(er|ers)?\b", re.IGNORECASE)
_PM = re.compile(r"\d\s*p\.?m\b|\b(afternoon|evening|tonight|night|noon)\b", re.IGNORECASE)
_AM = re.compile(r"\d\s*a\.?m\b|\b(morning|midnight)\b", re.IGNORECASE)


def looks_like_reminder(text: str) -> bool:
    """A cheap check, so that ordinary chat never pays for a model switch."""
    return bool(_MAYBE_REMINDER.search(text))


async def read_request(llm: OllamaClient, model: ModelConfig, message: str) -> ReminderRequest:
    """Ask the fast model to fill in the form. Raises ReminderError if it is not valid."""
    answer = await llm.chat(
        model,
        [{"role": "system", "content": _PROMPT}, {"role": "user", "content": message}],
        schema=ReminderRequest.model_json_schema(),
    )
    try:
        return ReminderRequest.model_validate_json(answer)
    except ValidationError:
        raise ReminderError(f"I could not work out that reminder. {USAGE}") from None


def due_options(
    request: ReminderRequest, message: str, now: datetime, tz: ZoneInfo
) -> list[datetime]:
    """Possible due times. Two results mean the owner must choose between am and pm."""
    if not request.text.strip():
        raise ReminderError(f"What should I remind you about? {USAGE}")
    if request.in_minutes is not None:
        if request.hour is not None:
            raise ReminderError(f"I found two different times in that. {USAGE}")
        return [now + timedelta(minutes=request.in_minutes)]
    if request.hour is None:
        raise ReminderError(f"When should I remind you? {USAGE}")

    hours = [request.hour]
    # Do not trust the model's am or pm unless the owner's own words settle it.
    is_24h = request.hour == 0 or re.search(
        rf"\b(0{request.hour}|{request.hour if request.hour > 12 else 'x'}):\d\d", message
    )
    if not is_24h:
        base, am, pm = request.hour % 12, _AM.search(message), _PM.search(message)
        if am and not pm or (base == 0 and re.search(r"\bnight\b", message, re.IGNORECASE)):
            hours = [base]
        elif pm and not am:
            hours = [base + 12]
        else:
            hours = [base, base + 12]

    days: int | None = None
    today = now.astimezone(tz).weekday()
    if request.day == "today":
        days = 0
    elif request.day == "tomorrow":
        days = 1
    elif request.day:
        days = (DAYS.index(request.day) - today) % 7

    options = []
    for hour in hours:
        due = next_clock_time(time(hour, request.minute or 0), now, tz, days)
        if due <= now and request.day in DAYS:
            due = next_clock_time(time(hour, request.minute or 0), now, tz, 7)
        if due > now:
            options.append(due)
    if not options:
        raise ReminderError("That time has already passed today. Please give a later one.")
    return sorted(options)
