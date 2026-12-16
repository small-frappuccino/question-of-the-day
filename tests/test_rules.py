import unittest
from datetime import UTC, datetime, timedelta, timezone

from qotd.__main__ import guild_list
from qotd.rules import (
    MAX_TIMER_SECONDS,
    RuleError,
    Schedule,
    allowed,
    check_cadence,
    page_number,
    parse_start_utc,
    question_input,
    snowflake,
    window_state,
)


class RuleTests(unittest.TestCase):
    def test_no_slot_before_exact_first_boundary(self):
        first = datetime(2024, 2, 29, 19, 15, 41, 123456, UTC)
        schedule = Schedule(first, 60)
        before = first - timedelta(microseconds=1)
        self.assertIsNone(schedule.slot(before))
        self.assertEqual(schedule.next_due(before), first)
        self.assertEqual(schedule.slot(first), first)
        self.assertEqual(schedule.slot(first + timedelta(seconds=59)), first)
        self.assertEqual(schedule.slot(first + timedelta(minutes=1)), first + timedelta(minutes=1))

    def test_daily_cadence_uses_absolute_time_across_year_end(self):
        sao_paulo = timezone(-timedelta(hours=3))
        first = datetime(2026, 12, 31, 22, 30, tzinfo=sao_paulo)
        schedule = Schedule(first, 86400)
        self.assertEqual(schedule.first_due, datetime(2027, 1, 1, 1, 30, tzinfo=UTC))
        now = datetime(2027, 1, 3, 1, 29, tzinfo=UTC)
        self.assertEqual(schedule.slot(now), datetime(2027, 1, 2, 1, 30, tzinfo=UTC))
        self.assertEqual(schedule.next_due(now), datetime(2027, 1, 3, 1, 30, tzinfo=UTC))

    def test_naive_time_rejected(self):
        with self.assertRaises(ValueError):
            Schedule(datetime(2026, 1, 1), 1)
        with self.assertRaises(ValueError):
            Schedule(datetime(2026, 1, 1, tzinfo=UTC), 1).slot(datetime(2026, 1, 1))

    def test_absolute_start_requires_a_real_utc_date_and_time(self):
        when = datetime(2028, 2, 29, 18, 30, tzinfo=UTC)
        for value in (
            "2028-02-29 18:30",
            "2028-02-29 18:30:00",
            "2028-02-29T18:30:00Z",
            "2028-02-29T18:30+00:00",
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_start_utc(value), when)
        for value in (
            40,
            "",
            "2028-02-29",
            "2027-02-29 12:00",
            "2028-02-29 24:00",
            "2028-02-29 18:30:00.5",
            "2028-02-29T18:30-03:00",
            "tomorrow",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(RuleError, "UTC"):
                parse_start_utc(value)

    def test_discussion_window_transitions_at_exact_deadlines(self):
        first = datetime(2026, 12, 31, 1, 2, tzinfo=UTC)
        previous, archived = first + timedelta(hours=24), first + timedelta(hours=48)
        self.assertEqual(
            window_state(previous - timedelta(microseconds=1), previous, archived), "current"
        )
        self.assertEqual(window_state(previous, previous, archived), "previous")
        self.assertEqual(window_state(archived, previous, archived), "archived")

    def test_cadence_accepts_whole_seconds_up_to_one_year(self):
        for value in (0, -1, True, 0.5, "40", MAX_TIMER_SECONDS + 1):
            with self.subTest(value=value), self.assertRaisesRegex(RuleError, "seconds"):
                check_cadence(value)
        first = datetime(2026, 12, 31, 1, 2, tzinfo=UTC)
        for seconds in (1, 40, 41, MAX_TIMER_SECONDS):
            self.assertEqual(
                Schedule(first, seconds).next_due(first), first + timedelta(seconds=seconds)
            )

    def test_ids_and_guild_scope(self):
        self.assertEqual(guild_list("1, 18446744073709551615"), ("1", "18446744073709551615"))
        for bad in ("", "0", "-1", "01", "１", "1_0", "1,1", "1,", "18446744073709551616"):
            with self.subTest(bad=bad), self.assertRaises(RuleError):
                guild_list(bad)
        self.assertEqual(snowflake("300"), "300")

    def test_question_defaults_and_illegal_states(self):
        self.assertEqual(question_input("  HELLO?\n "), ("HELLO?", "ready"))
        for body, status in [
            ("", "ready"),
            ("\t\n ", "draft"),
            ("hello", "used"),
            ("hello", "reserved"),
        ]:
            with self.subTest(body=body, status=status), self.assertRaises(RuleError):
                question_input(body, status)

    def test_question_limit_after_lowercase_and_with_astral_chars(self):
        self.assertEqual(len(question_input("😀" * 2048)[0]), 2048)
        for oversized in ("😀" * 2049, "İ" * 2049):
            with self.assertRaises(RuleError):
                question_input(oversized)

    def test_permission_matrix(self):
        baseline = dict(
            owner=False, administrator=False, manage_guild=False, roles={"4"}, allowed_roles={"7"}
        )
        self.assertFalse(allowed(**baseline))
        for key in ("owner", "administrator", "manage_guild"):
            self.assertTrue(allowed(**(baseline | {key: True})))
        self.assertTrue(allowed(**(baseline | {"roles": {"4", "7"}})))

    def test_pagination_jumps_and_clamps_after_shrink(self):
        for page, count, delta, expected in [
            (0, 0, 1, (0, 1)),
            (2, 210, 10, (12, 21)),
            (12, 210, -10, (2, 21)),
            (8, 11, 0, (1, 2)),
            (1, 11, 10, (1, 2)),
            (1, 11, -10, (0, 2)),
        ]:
            self.assertEqual(page_number(page, count, delta), expected)
