import unittest
from datetime import date, datetime, timezone

from services.events.parser import (
    Event,
    active_week_start,
    build_announcement,
    event_departure_datetime,
    event_time_options,
    most_recent_due_week_start,
    normalize_zulu_time,
    parse_sheet_tabs,
    thread_title,
    week_identifier,
    week_title,
)


class EventParserTests(unittest.TestCase):
    def test_reads_month_tabs_and_skips_blank_event_names(self):
        tabs = {
            "November 2026": [
                ["Events"],
                ["Day", "Date", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
                ["Monday", "30", "Late November event", "OTHH-OMDB", "Qatar A350", "Ahmed", "0900Z"],
                ["Tuesday", "31", "", "", "", "", ""],
            ],
            "December 2026": [
                ["Day", "Date", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
                ["Tuesday", "1", "December event", "", "", "", "1500z"],
                ["Wednesday", "2", "", "FAKE-ROUTE", "", "", ""],
            ],
        }

        events = parse_sheet_tabs(tabs, date(2026, 11, 30))

        self.assertEqual([event.name for event in events], [
            "Late November event",
            "December event",
        ])
        self.assertEqual(events[0].route, "OTHH-OMDB")
        self.assertEqual(events[1].route, "")
        self.assertEqual(events[1].event_time, "1500z")
        self.assertEqual(events[0].row_reference, "November 2026!3")

    def test_accepts_legacy_header_with_day_and_implicit_date_column(self):
        tabs = {
            "November 2026": [
                ["Day", "", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
                ["Monday", "30", "Event", "", "", "", ""],
            ],
            "December 2026": [
                ["Day", "", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
            ],
        }

        events = parse_sheet_tabs(tabs, date(2026, 11, 30))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_date, date(2026, 11, 30))

    def test_accepts_month_sheet_layout_with_blank_day_header_and_optional_cells(self):
        tabs = {
            "November 2026": [
                ["", "", "", "", "", "", ""],
                ["", "", "", "", "", "", ""],
                ["", "", "", "", "", "", ""],
                ["", "", "", "", "", "", ""],
                ["", "", "", "", "", "", ""],
                ["", "", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
                ["", "2", "Event with blank fields", "OTHH-OMDB", "", "", ""],
                ["", "3", "", "IGNORED-ROUTE", "", "", ""],
            ]
        }

        events = parse_sheet_tabs(tabs, date(2026, 11, 2))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_date, date(2026, 11, 2))
        self.assertEqual(events[0].route, "OTHH-OMDB")
        self.assertEqual(events[0].aircraft, "")
        self.assertEqual(events[0].lead, "")
        self.assertEqual(events[0].event_time, "")

    def test_detects_aircraft_livery_header_and_formats_its_value(self):
        tabs = {
            "November 2026": [
                ["Date", "Event Name", "Aircraft/Livery", "Route", "Event Time", "Leader"],
                ["23", "Doha to London", "Qatar Airways A350", "OTHH-EGLL", "1800Z", "Mina"],
            ]
        }

        events = parse_sheet_tabs(tabs, date(2026, 11, 23))
        content = build_announcement(events, date(2026, 11, 23), 101, 202)

        self.assertEqual(events[0].aircraft, "Qatar Airways A350")
        self.assertIn("> Aircraft/Livery: Qatar Airways A350", content)

    def test_blank_aircraft_is_not_invented_or_displayed(self):
        tabs = {
            "November 2026": [
                ["Date", "Event Name", "Aircraft/Livery", "Route"],
                ["23", "Aircraft not assigned", "", "OTHH-EGLL"],
            ]
        }

        events = parse_sheet_tabs(tabs, date(2026, 11, 23))
        content = build_announcement(events, date(2026, 11, 23), 101, 202)

        self.assertEqual(events[0].aircraft, "")
        self.assertNotIn("Aircraft/Livery:", content)

    def test_missing_month_tab_is_an_error_not_an_empty_schedule(self):
        with self.assertRaisesRegex(ValueError, "missing month tab"):
            parse_sheet_tabs({"November 2026": []}, date(2026, 11, 30))

    def test_only_event_start_time_is_used_for_time_ranges(self):
        self.assertEqual(event_time_options("0900Z - 1900Z"), ("0900Z",))
        self.assertEqual(event_time_options("09:00Z - 19:00Z"), ("0900Z",))
        self.assertEqual(event_time_options("1500z-1615z"), ("1500Z",))
        self.assertEqual(event_time_options("0900Z, 1200z"), ("0900Z", "1200Z"))
        self.assertEqual(event_time_options("leader choice"), ())
        self.assertIsNone(event_departure_datetime(date(2026, 11, 26), "leader choice"))
        self.assertEqual(
            event_departure_datetime(date(2026, 11, 26), "1800z"),
            datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(normalize_zulu_time("18:00z"), "1800Z")
        self.assertEqual(normalize_zulu_time("1800Z"), "1800Z")
        self.assertIsNone(normalize_zulu_time("18:60Z"))
        self.assertIsNone(normalize_zulu_time("18:00"))

    def test_week_identifiers_and_titles_use_monday_week(self):
        monday = date(2026, 11, 23)

        self.assertEqual(week_identifier(monday), "2026-W48")
        self.assertEqual(week_title(monday), "**EVENTS November 23rd - November 29th**")
        self.assertEqual(
            thread_title(monday),
            "Events from 23rd of November to 29th of November",
        )

    def test_schedule_changes_to_next_monday_at_sunday_1600_utc(self):
        before = datetime(2026, 11, 22, 15, 59, tzinfo=timezone.utc)
        at = datetime(2026, 11, 22, 16, 0, tzinfo=timezone.utc)

        self.assertEqual(active_week_start(before), date(2026, 11, 16))
        self.assertEqual(active_week_start(at), date(2026, 11, 23))
        self.assertEqual(most_recent_due_week_start(before), date(2026, 11, 16))
        self.assertEqual(most_recent_due_week_start(at), date(2026, 11, 23))

    def test_announcement_contains_all_seven_days_and_only_two_role_pings(self):
        monday = date(2026, 11, 23)
        event = Event(
            event_id="event-id",
            row_reference="November 2026!2",
            name="Tropic to Thames",
            event_date=monday,
            route="TPBP-EGLL",
            aircraft="British Airways A35K",
            event_time="1800Z",
            lead="Ahmed",
        )

        content = build_announcement([event], monday, 101, 202)

        for day in (
            "Monday 23/11",
            "Tuesday 24/11",
            "Wednesday 25/11",
            "Thursday 26/11",
            "Friday 27/11",
            "Saturday 28/11",
            "Sunday 29/11",
        ):
            self.assertIn(day, content)
        self.assertIn("> **Tropic to Thames**\n> TPBP-EGLL", content)
        self.assertIn("> Aircraft/Livery: British Airways A35K", content)
        self.assertIn("> Time: 1800Z\nLead: Ahmed", content)
        self.assertEqual(content.count("<@&101>"), 1)
        self.assertEqual(content.count("<@&202>"), 1)
        self.assertIn("> Time:\nLead:", content)

        without_pings = build_announcement(
            [event], monday, 101, 202, include_role_pings=False
        )
        self.assertNotIn("<@&", without_pings)


if __name__ == "__main__":
    unittest.main()
