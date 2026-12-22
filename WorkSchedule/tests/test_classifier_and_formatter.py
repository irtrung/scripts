"""Unit tests for TAB schedule classification, flags, fill check, sweep, state store, and formatting (§1–§4)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from work_schedule.classifier import (
    build_day_schedule,
    classify_appointment_type,
    classify_cell_color,
    compute_open_blue_slots,
    diff_roster,
    evaluate_fill_status,
    evaluate_same_day_removals,
    find_related_patients,
    has_first_patient,
    is_appointment_confirmed,
    is_completed_readonly,
    is_work_day,
    next_work_days,
    parse_tab_cell_text,
    removal_note_target_slot,
)
from work_schedule.formatter import (
    format_first_patient_alert,
    format_nightly_summary,
    format_removal_note_title_and_body,
    format_same_day_removal_alert,
    validate_summary_text,
)
from work_schedule.models import (
    AppointmentDetail,
    AuditRecord,
    FillStatus,
    GridCell,
    RosterChange,
    SameDayRemoval,
    ScheduledVisit,
)
from work_schedule.state_store import ScheduleStateStore


class TestCalendarAndTypes(unittest.TestCase):
    def test_exam_type_with_cl_modifier_is_still_an_exam(self) -> None:
        for raw in (
            "Rivera, Alex NP CL",
            "Rivera, Alex (EP CL)",
            "Rivera, Alex - EEX/CL",
            "Rivera, Alex EEX\nCL",
        ):
            name, appt_type = parse_tab_cell_text(raw)
            self.assertEqual(name, "Rivera, Alex", raw)
            self.assertEqual(classify_appointment_type(appt_type), "exam", raw)
        name, appt_type = parse_tab_cell_text("Rivera, Alex CL CK")
        self.assertEqual(classify_appointment_type(appt_type), "check")

    def test_trailing_markers_and_descriptive_types_count_as_exams(self) -> None:
        for raw, expected_type in (
            ("Rivera, Alex EP *", "EP"),
            ("Rivera, Alex EP (O)", "EP"),
            ("Rivera, Alex NP CL (O)", "NP"),
        ):
            name, appt_type = parse_tab_cell_text(raw)
            self.assertIsNotNone(name, raw)
            self.assertEqual(appt_type, expected_type, raw)
            self.assertEqual(classify_appointment_type(appt_type), "exam", raw)

        self.assertEqual(classify_appointment_type("EP - Established Patient"), "exam")
        self.assertEqual(classify_appointment_type("NP CL"), "exam")
        self.assertEqual(classify_appointment_type("CL CK - Contact Lens Check"), "check")

        cells = [
            GridCell("10:10 AM", "exam", patient_name="One, Pat", appointment_type="EEX", color_token="a5"),
            GridCell("10:30 AM", "exam", patient_name="Two, Pat", appointment_type="EEX", color_token="a5"),
            GridCell("11:00 AM", "exam", patient_name="Three, Pat", appointment_type="EEX", color_token="a5"),
            GridCell("11:50 AM", "exam", patient_name="Four, Pat", appointment_type="EP - Established Patient", color_token="a5"),
            GridCell("12:10 PM", "exam", patient_name="Five, Pat", appointment_type="NP CL", color_token="a5"),
        ]
        result = build_day_schedule(date(2026, 12, 24), cells)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.appointments), 5)
        self.assertEqual(len(result.checks), 0)
        self.assertEqual(result.first_visit, "10:10 AM")
        self.assertEqual(result.last_visit, "12:10 PM")

    def test_work_days_mon_thu_fri_sat_only(self) -> None:
        # 2026-12-07 is Monday
        self.assertTrue(is_work_day(date(2026, 12, 7)))   # Mon
        self.assertFalse(is_work_day(date(2026, 12, 8)))  # Tue
        self.assertFalse(is_work_day(date(2026, 12, 9)))  # Wed
        self.assertTrue(is_work_day(date(2026, 12, 10)))  # Thu
        self.assertTrue(is_work_day(date(2026, 12, 11)))  # Fri
        self.assertTrue(is_work_day(date(2026, 12, 12)))  # Sat
        self.assertFalse(is_work_day(date(2026, 12, 13))) # Sun

    def test_next_3_work_days_excludes_today(self) -> None:
        # From Sunday Dec 6, next 3 work days are Mon Dec 7, Thu Dec 10, Fri Dec 11
        self.assertEqual(
            next_work_days(date(2026, 12, 6), 3),
            [date(2026, 12, 7), date(2026, 12, 10), date(2026, 12, 11)],
        )
        # From Thursday Dec 10, next 3 work days are Fri Dec 11, Sat Dec 12, Mon Dec 14
        self.assertEqual(
            next_work_days(date(2026, 12, 10), 3),
            [date(2026, 12, 11), date(2026, 12, 12), date(2026, 12, 14)],
        )

    def test_exam_vs_check_by_type_not_column(self) -> None:
        self.assertEqual(classify_appointment_type("NP"), "exam")
        self.assertEqual(classify_appointment_type("EP"), "exam")
        self.assertEqual(classify_appointment_type("EEX"), "exam")
        self.assertEqual(classify_appointment_type("CL FIT"), "exam")
        self.assertEqual(classify_appointment_type("ORTHO CS"), "exam")
        self.assertEqual(classify_appointment_type("OV"), "exam")
        self.assertEqual(classify_appointment_type("CL CK"), "check")
        self.assertEqual(classify_appointment_type("CL CK 14"), "check")
        self.assertEqual(classify_appointment_type("CL CK 6M"), "check")
        self.assertEqual(classify_appointment_type("ORTHO CK"), "check")
        self.assertEqual(classify_appointment_type("RX CK"), "check")
        self.assertEqual(classify_appointment_type("EP_MED_CK"), "check")
        self.assertEqual(classify_appointment_type("DFE"), "check")
        self.assertEqual(classify_appointment_type("IOP"), "check")

    def test_status_color_mapping(self) -> None:
        self.assertEqual(classify_cell_color("bright red"), "unconfirmed")
        self.assertEqual(classify_cell_color("dark red"), "confirmed")
        self.assertEqual(classify_cell_color("bright green"), "online_unconfirmed")
        self.assertEqual(classify_cell_color("very dark green"), "online_confirmed")
        self.assertEqual(classify_cell_color("purple"), "checked_in")
        self.assertEqual(classify_cell_color("blue", has_patient=True), "checked_out")
        self.assertEqual(classify_cell_color("yellow"), "event_block")
        self.assertEqual(classify_cell_color("blue", column="exam", has_patient=False), "open_blue_slot")
        self.assertEqual(classify_cell_color("light blue (ck)", column="check", has_patient=False), "open_check_slot")
        # Confirmed live TAB CSS classes & computed rgb() values (task-105)
        self.assertEqual(classify_cell_color("a0"), "unconfirmed")
        self.assertEqual(classify_cell_color("a1"), "confirmed")
        self.assertEqual(classify_cell_color("a5"), "online_unconfirmed")
        self.assertEqual(classify_cell_color("ev"), "event_block")
        self.assertEqual(classify_cell_color("t0", column="exam", has_patient=False), "open_blue_slot")
        self.assertEqual(classify_cell_color("t0", column="check", has_patient=False), "open_check_slot")
        self.assertIsNone(classify_cell_color("em", column="exam", has_patient=False))
        self.assertEqual(classify_cell_color("rgb(255, 0, 0)"), "unconfirmed")
        self.assertEqual(classify_cell_color("rgb(153, 0, 0)"), "confirmed")
        self.assertEqual(classify_cell_color("rgb(0, 204, 0)"), "online_unconfirmed")
        self.assertEqual(classify_cell_color("rgb(255, 255, 102)"), "event_block")
        self.assertEqual(classify_cell_color("rgb(193, 222, 251)", column="exam", has_patient=False), "open_blue_slot")
        self.assertIsNone(classify_cell_color("rgb(255, 255, 255)", column="exam", has_patient=False))

    def test_parse_tab_cell_text_variants(self) -> None:
        self.assertEqual(parse_tab_cell_text("Rivera, Alex (EP)"), ("Rivera, Alex", "EP"))
        self.assertEqual(parse_tab_cell_text("Nair, Priya - NP"), ("Nair, Priya", "NP"))
        self.assertEqual(parse_tab_cell_text("Chen, Sam\nCL CK"), ("Chen, Sam", "CL CK"))
        self.assertEqual(parse_tab_cell_text("ORTHO CK - Fox, Jordan"), ("Fox, Jordan", "ORTHO CK"))
        self.assertEqual(parse_tab_cell_text("(a) (e)"), (None, None))

    def test_confirmed_requires_status_and_24h_call(self) -> None:
        # §2.2 & §3.12: "Online Appointment Confirmed" label alone is NOT sufficient
        d_unconfirmed = AppointmentDetail(
            patient_name="Rivera, Alex",
            status_field="Active",
            call_24h_checked=False,
            has_online_confirmed_label=True,
        )
        self.assertFalse(is_appointment_confirmed(d_unconfirmed))

        d_no_call = AppointmentDetail(
            patient_name="Rivera, Alex",
            status_field="Confirmed",
            call_24h_checked=False,
            has_online_confirmed_label=True,
        )
        self.assertFalse(is_appointment_confirmed(d_no_call))

        d_confirmed = AppointmentDetail(
            patient_name="Rivera, Alex",
            status_field="Confirmed",
            call_24h_checked=True,
        )
        self.assertTrue(is_appointment_confirmed(d_confirmed))

    def test_completed_appointment_readonly_guard(self) -> None:
        # §3.4 Status Complete + no Finished button => read-only
        d = AppointmentDetail(
            patient_name="Fox, Jordan",
            status_field="Complete",
            has_finished_button=False,
        )
        self.assertTrue(is_completed_readonly(d))


class TestOpenSlotsAndFillCheck(unittest.TestCase):
    def test_single_10min_gaps_and_preopen_excluded(self) -> None:
        # §2.3 real-world example: 10-min buffers and pre-open 8:00-8:50 AM yield 0 open slots
        cells = [
            GridCell("8:00 AM", "exam", is_open_blue=True),
            GridCell("8:10 AM", "exam", is_open_blue=True),
            GridCell("8:20 AM", "exam", is_open_blue=True),
            GridCell("10:50 AM", "exam", is_open_blue=True),
            GridCell("11:40 AM", "exam", is_open_blue=True),
            GridCell("12:30 PM", "exam", is_open_blue=True),
            GridCell("1:20 PM", "exam", is_open_blue=True),
            GridCell("2:10 PM", "exam", is_open_blue=True),
            GridCell("2:30 PM", "exam", is_open_blue=True),
            GridCell("3:00 PM", "exam", is_open_blue=True),
            GridCell("3:50 PM", "exam", is_open_blue=True),
            GridCell("4:10 PM", "exam", is_open_blue=True),
            GridCell("4:40 PM", "exam", is_open_blue=True),
            # (ck) open slots in check column must never count
            GridCell("11:00 AM", "check", is_open_ck=True),
            GridCell("11:10 AM", "check", is_open_ck=True),
        ]
        self.assertEqual(compute_open_blue_slots(cells), [])

    def test_20min_and_30min_and_40min_open_blue_slots(self) -> None:
        cells = [
            # 20-min open -> 1 slot (11:20 AM)
            GridCell("11:20 AM", "exam", is_open_blue=True),
            GridCell("11:30 AM", "exam", is_open_blue=True),
            # 30-min open -> 1 slot (2:00 PM; 2:20 is a 10-min buffer)
            GridCell("2:00 PM", "exam", is_open_blue=True),
            GridCell("2:10 PM", "exam", is_open_blue=True),
            GridCell("2:20 PM", "exam", is_open_blue=True),
            # 40-min open -> 2 slots (3:00 PM, 3:20 PM)
            GridCell("3:00 PM", "exam", is_open_blue=True),
            GridCell("3:10 PM", "exam", is_open_blue=True),
            GridCell("3:20 PM", "exam", is_open_blue=True),
            GridCell("3:30 PM", "exam", is_open_blue=True),
        ]
        self.assertEqual(
            compute_open_blue_slots(cells),
            ["11:20 AM", "2:00 PM", "3:00 PM", "3:20 PM"],
        )

    def test_tab_t0_plus_em_open_slots_vs_isolated_em_buffers(self) -> None:
        cells = [
            # Pre-open 8:00 AM t0 + 8:10 AM em -> excluded
            GridCell("8:00 AM", "exam", color_token="t0", is_open_blue=True),
            GridCell("8:10 AM", "exam", color_token="em", is_empty_buffer=True),
            # Isolated 10:50 AM em buffer -> NOT an open slot
            GridCell("10:50 AM", "exam", color_token="em", is_empty_buffer=True),
            # Real TAB 20-min open slot: 11:20 AM t0 + 11:30 AM em -> 1 open slot
            GridCell("11:20 AM", "exam", color_token="t0", is_open_blue=True),
            GridCell("11:30 AM", "exam", color_token="em", is_empty_buffer=True),
            # Isolated 10-min t0 at 1:50 PM followed by booked appointment at 2:00 PM -> NOT an open slot
            GridCell("1:50 PM", "exam", color_token="t0", is_open_blue=True),
            GridCell("2:00 PM", "exam", patient_name="Park, Leo", appointment_type="EP", color_token="a1"),
        ]
        self.assertEqual(compute_open_blue_slots(cells), ["11:20 AM"])

    def test_fill_status_and_state_store_dedup_and_reopen(self) -> None:
        appts = [
            ScheduledVisit("2:30 PM", "Hart, Liam", "EP", "exam", "confirmed"),
            ScheduledVisit("3:00 PM", "Lane, Zoe", "NP", "exam", "confirmed"),
            ScheduledVisit("3:20 PM", "Ford, Max", "NP", "exam", "confirmed"),
        ]
        fill = evaluate_fill_status(appts, open_blue_slots=[])
        self.assertTrue(fill.fully_booked)
        self.assertTrue(fill.last3_full)
        self.assertEqual(fill.last3_slot_times, ["2:30 PM", "3:00 PM", "3:20 PM"])

        with tempfile.TemporaryDirectory() as tmp:
            store = ScheduleStateStore(tmp)
            # First time: newly triggered
            trig1 = store.update_fill_state("2026-12-12", fill)
            self.assertEqual(trig1, ["fully_booked", "last3_full"])

            # Second time same state: deduped -> nothing newly triggered
            trig2 = store.update_fill_state("2026-12-12", fill)
            self.assertEqual(trig2, [])

            # §3.18 Day opens back up -> removed from reported lists
            open_fill = evaluate_fill_status(appts, open_blue_slots=["11:20 AM"])
            self.assertFalse(open_fill.fully_booked)
            self.assertTrue(open_fill.last3_full)
            store.update_fill_state("2026-12-12", open_fill)
            state = store.load_fill_state()
            self.assertNotIn("2026-12-12", state["reported"])
            self.assertIn("2026-12-12", state["last3_reported"])

            # Fills again -> re-notifies fully_booked only
            trig3 = store.update_fill_state("2026-12-12", fill)
            self.assertEqual(trig3, ["fully_booked"])


class TestRelatedFlagsAndSweep(unittest.TestCase):
    def test_related_confirmed_and_likely_relatives_with_ethnicity_filter(self) -> None:
        sched_date = date(2026, 12, 7)
        v1 = ScheduledVisit(
            "10:10 AM", "Rivera, Alex", "EP", "exam", "confirmed",
            detail=AppointmentDetail("Rivera, Alex", phone="408-555-0101", address="100 Demo Ln"),
        )
        v2 = ScheduledVisit(
            "4:50 PM", "Nair, Priya", "NP", "exam", "confirmed",
            detail=AppointmentDetail("Nair, Priya", phone="4085550101", address="100 Demo Ln"),
        )
        # Likely relatives (no shared contact info, booked 20 min apart, parent/child age gap)
        v3 = ScheduledVisit(
            "1:00 PM", "Park, Leo", "EP", "exam", "confirmed",
            detail=AppointmentDetail("Park, Leo", dob=date(1985, 1, 1)),
        )
        v4 = ScheduledVisit(
            "1:20 PM", "Park, Mia", "NP", "exam", "confirmed",
            detail=AppointmentDetail("Park, Mia", dob=date(2012, 1, 1)),
        )
        groups = find_related_patients([v1, v2, v3, v4], sched_date)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0].matched_on, "shared phone and address")
        self.assertTrue(groups[0].confirmed)
        # Never leaks actual phone/address!
        self.assertNotIn("555", groups[0].matched_on)
        self.assertNotIn("Demo", groups[0].matched_on)
        self.assertFalse(groups[1].confirmed)

        # Ethnicity filter suppresses likely-relative pair ONLY (never confirmed group)
        groups_filtered = find_related_patients(
            [v1, v2, v3, v4],
            sched_date,
            ethnicity_compatible_fn=lambda a, b: False,
        )
        self.assertEqual(len(groups_filtered), 1)
        self.assertTrue(groups_filtered[0].confirmed)

    def test_flags_ns_rs_minor_double_book_stale_with_discrepancy_and_blocks(self) -> None:
        sched_date = date(2026, 12, 7)
        cells = [
            # Other provider column must be ignored (§1.4)
            GridCell("10:00 AM", "exam", patient_name="Other, DocPatient", appointment_type="NP", color_token="dark red", provider="Dr. Other"),
            # No Doctor block must be ignored completely (§2.3, §2.9)
            GridCell("9:00 AM", "exam", raw_text="No Doctor", color_token="yellow", is_event_block=True),
            # Unreadable one-time block -> needs_review (§2.3, §3.16)
            GridCell("12:00 PM", "exam", end_time_label="12:30 PM", raw_text="", color_token="yellow", is_event_block=True, block_unreadable=True),
            # Note-only cell in check column must be skipped (§3.7)
            GridCell("10:30 AM", "check", raw_text="Call lab about trial lenses", color_token=""),
            # Double-booked exams at 11:40 AM (one in check column -> still counts as exam, §3.5)
            GridCell("11:40 AM", "exam", patient_name="Brooks, Avery", appointment_type="EP", color_token="bright green"),
            GridCell("11:40 AM", "check", patient_name="Shaw, Quinn", appointment_type="NP", color_token="dark red"),
            # Check in exam column -> still counts as check (§3.6)
            GridCell("1:00 PM", "exam", patient_name="Chen, Sam", appointment_type="CL CK", color_token="dark red"),
        ]
        details = {
            "Brooks, Avery": AppointmentDetail(
                patient_name="Brooks, Avery",
                status_field="Confirmed",  # Discrepancy with bright green (online_unconfirmed) §3.13
                call_24h_checked=False,
                symptoms="With ZZ 2:00 PM; no optos",
                patient_notes="10/12/26 Mon NS unconfirmed",
                rev_duplicate_asterisk=True,
            ),
            "Shaw, Quinn": AppointmentDetail(
                patient_name="Shaw, Quinn",
                dob=date(2016, 4, 1),
                guardian_name="",  # blank guardian info
                # Old NS followed by later completed visit -> MUST NOT flag NS (§2.5)
                patient_notes="01/05/26 Mon NS",
                last_completed_visit_date=date(2026, 6, 1),
            ),
        }
        res = build_day_schedule(sched_date, cells, details, raw_grid_text="RAW GRID")
        self.assertEqual(res.status, "needs_review")
        self.assertEqual(res.raw_grid_text, "RAW GRID")
        self.assertEqual(len(res.appointments), 2)  # Quinn Shaw NP in check column counts as exam!
        self.assertEqual(len(res.checks), 1)  # Sam Chen CL CK in exam column counts as check!
        self.assertEqual(len(res.one_time_blocks), 1)
        self.assertEqual(res.one_time_blocks[0].title, "block_unreadable")

        joined_notes = "\n".join(res.notes)
        self.assertIn("double-booked slot", joined_notes)
        self.assertIn("10/12/26 Mon NS, unconfirmed.", joined_notes)
        self.assertNotIn("01/05/26", joined_notes)  # Suppressed because later visit occurred
        self.assertIn("no optos", joined_notes)
        self.assertIn("Rev duplicate?", joined_notes)
        self.assertIn("stale 'With ZZ 2:00 PM' note", joined_notes)
        self.assertIn("status discrepancy", joined_notes)
        self.assertIn("guardian info blank", joined_notes)

        summary = format_nightly_summary(res)
        self.assertIn("Quinn Shaw, NP (check column)", summary)
        self.assertEqual(validate_summary_text(summary), [])

    def test_first_patient_check(self) -> None:
        # No exam in 9:10-9:50 AM
        appts_late = [ScheduledVisit("10:10 AM", "Rivera, Alex", "EP", "exam", "confirmed")]
        self.assertFalse(has_first_patient(appts_late))
        self.assertEqual(
            format_first_patient_alert(),
            "No first patient booked today (no exam booked 9:10–9:50 AM).",
        )
        # Booked exam at 9:10 AM
        appts_early = [ScheduledVisit("9:10 AM", "Fox, Jordan", "EP", "exam", "confirmed")]
        self.assertTrue(has_first_patient(appts_early))

    def test_same_day_removal_sweep_rules_and_formatting(self) -> None:
        sched_date = date(2026, 12, 7)
        prev_snapshot = [
            {"patient": "Rivera, Alex", "time": "9:10 AM", "type": "EP", "status": "confirmed"},
            {"patient": "Becker, Tom", "time": "10:10 AM", "type": "EP", "status": "confirmed"},
            {"patient": "Cole, Dan", "time": "11:10 AM", "type": "EP", "status": "checked_in"},
            {"patient": "Nair, Priya", "time": "1:00 PM", "type": "NP", "status": "confirmed"},
        ]
        # Only Priya remains (moved to check column -> NOT a removal)
        current_visits = [
            ScheduledVisit("1:00 PM", "Nair, Priya", "NP", "check", "confirmed"),
        ]
        changes = diff_roster(prev_snapshot, current_visits)
        audit_records = [
            # Valid: same-day cancel by PATIENT@ ONLINE
            AuditRecord(
                patient_name="Rivera, Alex",
                appointment_date=sched_date,
                appointment_time="9:10 AM",
                action="cancel",
                event_timestamp=datetime(2026, 12, 7, 16, 9),
                user_id="PATIENT@",
                role="ONLINE",
            ),
            # Invalid: staff change (SJDOC) -> must NOT alert
            AuditRecord(
                patient_name="Becker, Tom",
                appointment_date=sched_date,
                appointment_time="10:10 AM",
                action="cancel",
                event_timestamp=datetime(2026, 12, 7, 11, 0),
                user_id="SJDOC",
                role="STAFF",
            ),
            # Invalid: already checked_in -> must NOT alert
            AuditRecord(
                patient_name="Cole, Dan",
                appointment_date=sched_date,
                appointment_time="11:10 AM",
                action="cancel",
                event_timestamp=datetime(2026, 12, 7, 12, 0),
                user_id="PATIENT#",
                role="ONLINE",
            ),
        ]
        removals = evaluate_same_day_removals(
            sched_date, changes, prev_snapshot, audit_records, already_reported=set()
        )
        self.assertEqual(len(removals), 1)
        self.assertEqual(
            format_same_day_removal_alert(removals[0]),
            "9:10AM Rivera, Alex cancel @ 4:09PM",
        )
        # Weekday removal note slot = 9:00 AM; Saturday = 5:30 PM (§2.7)
        self.assertEqual(removal_note_target_slot(date(2026, 12, 7)), "9:00 AM")
        self.assertEqual(removal_note_target_slot(date(2026, 12, 12)), "5:30 PM")

        # Long name fallback to initials in title (§2.7)
        long_rem = SameDayRemoval(
            patient="Bartholomew-Montgomery, Alexandria",
            appointment_time="9:10 AM",
            action="reschedule",
            at="4:09 PM",
            rescheduled_to="2026-12-17",
        )
        title, body = format_removal_note_title_and_body(long_rem, max_title_len=40)
        self.assertEqual(title, "9:10AM AB RS to 12/17 @ 4:09PM")
        self.assertIn("Bartholomew-Montgomery, Alexandria", body)


if __name__ == "__main__":
    unittest.main()
