"""Pure scheduling, input, and display rules."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from discord.utils import snowflake_time

MUTABLE_STATES = {"draft", "ready", "disabled"}
PAGE_SIZE = 10
MAX_QUESTION_IMPORT_BYTES = 1024 * 1024
MAX_QUESTION_IMPORT_COUNT = 500


class RuleError(ValueError):
    """A safe, actionable error suitable for a private Discord response."""


class MissingDiscord(Exception):
    """Discord confirmed the resource no longer exists."""


class SendRejected(Exception):
    """Discord definitively rejected the starter before creating a message."""


def utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("A timezone-aware datetime is required")
    return value.astimezone(UTC)


MAX_TIMER_SECONDS = 365 * 24 * 60 * 60


def check_cadence(seconds: int) -> None:
    if type(seconds) is not int or not 1 <= seconds <= MAX_TIMER_SECONDS:
        raise RuleError(f"Cadence must be a whole number from 1 to {MAX_TIMER_SECONDS:,} seconds.")


def parse_start_utc(value: str) -> datetime:
    error = "Enter a UTC date and time such as 2026-11-25 18:30:00 (UTC+00:00)."
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|\+00:00)?",
        value.strip(),
    ):
        raise RuleError(error)
    try:
        return datetime.fromisoformat(value.strip()).replace(tzinfo=UTC)
    except ValueError as exc:
        raise RuleError(error) from exc


def message_second(identifier: str) -> int:
    """UTC Unix second in which Discord created the starter, including an adopted one."""
    return int(snowflake_time(int(identifier)).timestamp())


@dataclass(frozen=True)
class Schedule:
    first_due: datetime
    cadence_seconds: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "first_due", utc(self.first_due))
        check_cadence(self.cadence_seconds)

    @property
    def interval(self) -> timedelta:
        return timedelta(seconds=self.cadence_seconds)

    def slot(self, now: datetime) -> datetime | None:
        elapsed = utc(now) - self.first_due
        if elapsed < timedelta(0):
            return None
        return self.first_due + (elapsed // self.interval) * self.interval

    def next_due(self, now: datetime) -> datetime:
        slot = self.slot(now)
        return self.first_due if slot is None else slot + self.interval


def window_state(now: datetime, previous: datetime, archive: datetime) -> str:
    if now >= archive:
        return "archived"
    return "previous" if now >= previous else "current"


def snowflake(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or len(value) > 20
        or value.startswith("0")
        or int(value) >= 2**64
    ):
        raise RuleError("Expected a Discord ID.")
    return value


def question_input(body: str, status: str = "ready") -> tuple[str, str]:
    body = body.strip()
    if not body:
        raise RuleError("Question text is required.")
    # Check the lowercased text we publish while preserving the saved casing.
    # The 4,096 UTF-16 code unit limit is 8,192 bytes in this encoding.
    if len(body.lower().encode("utf-16-le")) > 8192:
        raise RuleError("The displayed question is too long for a Discord embed.")
    if status not in MUTABLE_STATES:
        raise RuleError("Question status must be draft, ready, or disabled.")
    return body, status


def question_import(data: bytes) -> list[str]:
    if len(data) > MAX_QUESTION_IMPORT_BYTES:
        raise RuleError("The JSON attachment must be at most 1 MiB.")
    try:
        questions = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise RuleError("Provide a valid UTF-8 JSON file.") from exc
    if not isinstance(questions, list):
        raise RuleError("The JSON file must contain an array of question strings.")
    if not 1 <= len(questions) <= MAX_QUESTION_IMPORT_COUNT:
        raise RuleError(f"Include 1–{MAX_QUESTION_IMPORT_COUNT} questions in the JSON array.")
    for index, body in enumerate(questions, start=1):
        if not isinstance(body, str):
            raise RuleError(f"Question #{index} must be a string.")
    return questions


def allowed(
    *,
    owner: bool,
    administrator: bool,
    manage_guild: bool,
    roles: set[str],
    allowed_roles: set[str],
) -> bool:
    return owner or administrator or manage_guild or bool(roles & allowed_roles)


def page_number(page: int, count: int, delta: int = 0) -> tuple[int, int]:
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    return min(max(0, page + delta), pages - 1), pages
