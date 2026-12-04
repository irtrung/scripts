#!/usr/bin/env python3
"""CLI entry point for Total Recall (TAB) Work Schedule Check (Playwright)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

from work_schedule.classifier import build_day_schedule
from work_schedule.formatter import (
    format_first_patient_alert,
    format_nightly_summary,
    format_same_day_removal_alert,
)
from work_schedule.models import AppointmentDetail, GridCell, RosterChange, SameDayRemoval
from work_schedule.run_logger import RunLogger
from work_schedule.runner import (
    PlaywrightTabBackend,
    WorkScheduleRunner,
    run_supervised_discovery,
)
from work_schedule.selectors import DEFAULT_LIVE_SELECTORS
from work_schedule.state_store import DEFAULT_STATE_DIR, ScheduleStateStore

DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "browser_state" / "tab_profile"


def _run_offline_demo() -> int:
    """Run the fictitious §4.4 examples offline (no browser or network)."""
    print("=" * 78)
    print("Work Schedule Check — Offline Demo (ALL DATA FICTITIOUS, §4.4)")
    print("=" * 78)

    # Example 1 — Monday, Dec 7, 2026: 12 patients (11 exams, 1 check), 1 open blue slot (11:20 AM)
    ex1_date = date(2026, 12, 7)
    ex1_cells = [
        GridCell("10:10 AM", "exam", patient_name="Rivera, Alex", appointment_type="EP", color_token="dark red"),
        GridCell("10:30 AM", "exam", patient_name="Nair, Priya", appointment_type="NP", color_token="dark red"),
        GridCell("10:50 AM", "check", patient_name="Chen, Sam", appointment_type="CL CK", color_token="dark red"),
        GridCell("11:00 AM", "exam", patient_name="Haddad, Omar", appointment_type="NP", color_token="dark red"),
        # 20-min open blue slot: 11:20 + 11:30 AM
        GridCell("11:20 AM", "exam", color_token="open blue", is_open_blue=True),
        GridCell("11:30 AM", "exam", color_token="open blue", is_open_blue=True),
        # Single 10-min buffer at 11:40 AM (must NOT count as open slot!)
        GridCell("11:40 AM", "exam", color_token="open blue", is_open_blue=True),
        GridCell("11:50 AM", "exam", patient_name="Liu, Grace", appointment_type="EP", color_token="dark red"),
        GridCell("12:10 PM", "exam", patient_name="Becker, Tom", appointment_type="EP", color_token="dark red"),
        GridCell("12:40 PM", "exam", patient_name="Ruiz, Ana", appointment_type="NP", color_token="dark red"),
        GridCell("1:00 PM", "exam", patient_name="Watanabe, Ken", appointment_type="EP", color_token="dark red"),
        GridCell("1:30 PM", "exam", patient_name="Torres, Mia", appointment_type="NP", color_token="dark red"),
        GridCell("2:20 PM", "exam", patient_name="Park, Leo", appointment_type="EP", color_token="dark red"),
        GridCell("3:10 PM", "exam", patient_name="Kim, Sara", appointment_type="NP", color_token="dark red"),
        GridCell("4:50 PM", "exam", patient_name="Cole, Dan", appointment_type="EP", color_token="dark red"),
    ]
    ex1_details = {
        "Rivera, Alex": AppointmentDetail(
            patient_name="Rivera, Alex",
            phone="408-555-0101",
            address="100 Demo Ln, San Jose, CA",
            status_field="Confirmed",
            call_24h_checked=True,
        ),
        "Nair, Priya": AppointmentDetail(
            patient_name="Nair, Priya",
            phone="(408) 555-0101",
            address="100 Demo Ln, San Jose, CA",
            status_field="Confirmed",
            call_24h_checked=True,
        ),
        "Becker, Tom": AppointmentDetail(
            patient_name="Becker, Tom",
            patient_notes="Mon NS 10/12/26",
            status_field="Confirmed",
            call_24h_checked=True,
        ),
        "Ruiz, Ana": AppointmentDetail(
            patient_name="Ruiz, Ana",
            dob=date(2015, 5, 10),
            guardian_name="Maria Ruiz",
            status_field="Confirmed",
            call_24h_checked=True,
        ),
    }
    res1 = build_day_schedule(ex1_date, ex1_cells, ex1_details)
    res1.roster_changes.append(
        RosterChange(patient="Park, Leo", change="added", to_time="2:20 PM", visit_type="EP")
    )
    print("\n--- Example 1 (§4.4) ---")
    print(format_nightly_summary(res1))

    # Example 2 — Saturday, Dec 12, 2026: 14 exams, 0 checks, fully booked + last-3-full + double-booked
    ex2_date = date(2026, 12, 12)
    ex2_cells = [
        GridCell("9:10 AM", "exam", patient_name="Fox, Jordan", appointment_type="EP", color_token="dark red"),
        GridCell("9:30 AM", "exam", patient_name="Dunn, Casey", appointment_type="NP", color_token="dark red"),
        GridCell("10:00 AM", "exam", patient_name="Moss, Riley", appointment_type="NP", color_token="dark red"),
        GridCell("10:20 AM", "exam", patient_name="Reed, Taylor", appointment_type="EP", color_token="dark red"),
        GridCell("10:50 AM", "exam", patient_name="Cole, Jamie", appointment_type="EP", color_token="dark red"),
        GridCell("11:10 AM", "exam", patient_name="Hale, Morgan", appointment_type="EP", color_token="dark red"),
        GridCell("11:40 AM", "exam", patient_name="Brooks, Avery", appointment_type="EP", color_token="dark red"),
        GridCell("11:40 AM", "check", patient_name="Shaw, Quinn", appointment_type="NP", color_token="dark red"),
        GridCell("12:00 PM", "exam", patient_name="Nash, Drew", appointment_type="EP", color_token="dark red"),
        GridCell("12:50 PM", "exam", patient_name="Grant, Noah", appointment_type="EP", color_token="dark red"),
        GridCell("1:20 PM", "exam", patient_name="Voss, Ella", appointment_type="NP", color_token="dark red"),
        GridCell("2:30 PM", "exam", patient_name="Hart, Liam", appointment_type="EP", color_token="dark red"),
        GridCell("3:00 PM", "exam", patient_name="Lane, Zoe", appointment_type="NP", color_token="dark red"),
        GridCell("3:20 PM", "exam", patient_name="Ford, Max", appointment_type="NP", color_token="dark red"),
    ]
    ex2_details = {
        "Voss, Ella": AppointmentDetail(
            patient_name="Voss, Ella",
            dob=date(2017, 6, 1),
            guardian_name="Nora Voss",
            status_field="Confirmed",
            call_24h_checked=True,
        ),
    }
    res2 = build_day_schedule(ex2_date, ex2_cells, ex2_details)
    res2.fill.newly_triggered = ["fully_booked", "last3_full"]
    print("\n--- Example 2 (§4.4) ---")
    print(format_nightly_summary(res2))

    # Example 3 — Alerts (§4.4)
    print("\n--- Example 3 (§4.4 Alerts) ---")
    rem = SameDayRemoval(
        patient="Rivera, Alex",
        appointment_time="9:10 AM",
        action="cancel",
        at="4:09 PM",
    )
    print("Work schedule check chat:", format_same_day_removal_alert(rem))
    print("Main chat:               ", format_first_patient_alert())

    print("\n--- JSON Output (§4.1, Example 1) ---")
    print(json.dumps(res1.to_dict(), indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Total Recall (TAB) Work Schedule Check (Playwright)."
    )
    parser.add_argument(
        "--mode",
        choices=("nightly", "first-patient", "intraday"),
        default="nightly",
        help="Run mode (§1.4): nightly summary+fill+EOD sweep, first-patient check, or intraday diff.",
    )
    parser.add_argument(
        "--date",
        help="Override 'today' date (YYYY-MM-DD, defaults to local today).",
    )
    parser.add_argument(
        "--slot-label",
        default="12pm",
        help="Intraday run label for working notes filename (e.g. 12pm, 3pm, 5pm).",
    )
    parser.add_argument(
        "--state-dir",
        default=str(DEFAULT_STATE_DIR),
        help="Directory for fully-booked-state.json, schedule-snapshots.json, and run notes (§5).",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Output JSON path (defaults to runs/schedule_<mode>_<timestamp>.json).",
    )
    parser.add_argument(
        "--log-file",
        help="Run log JSONL path (defaults to runs/schedule_<mode>_<timestamp>.jsonl).",
    )
    parser.add_argument(
        "--allow-removal-note-write",
        action="store_true",
        help="Enable the single permitted write (§2.7): Notes-column note for verified same-day removals.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Supervised first-live-run mode: inspect login/2FA and record [TO CONFIRM] selectors (§1.2, §1.3, §5).",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help=(
            "Persistent Chromium profile directory so Total Recall login/session persists "
            "across runs (git-ignored)."
        ),
    )
    parser.add_argument(
        "--fresh-session",
        action="store_true",
        help="Use a temporary non-persistent browser session instead of --profile-dir.",
    )
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="Run offline demo with fictitious §4.4 data (no browser/network).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run_demo:
        return _run_offline_demo()

    profile_dir = None if args.fresh_session else args.profile_dir

    if args.discover:
        run_supervised_discovery(profile_dir=profile_dir)
        return 0

    today = date.fromisoformat(args.date) if args.date else date.today()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.output or f"runs/schedule_{args.mode}_{ts}.json")
    log_path = Path(args.log_file or f"runs/schedule_{args.mode}_{ts}.jsonl")

    logger = RunLogger(log_path)
    state_store = ScheduleStateStore(args.state_dir)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        def _backend_factory() -> PlaywrightTabBackend:
            if profile_dir is None:
                browser = pw.chromium.launch(headless=False)
                context = browser.new_context()
                page = context.new_page()
            else:
                profile_path = Path(profile_dir)
                profile_path.mkdir(parents=True, exist_ok=True)
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_path),
                    headless=False,
                )
                page = context.pages[0] if context.pages else context.new_page()
            return PlaywrightTabBackend(
                page,
                selectors=DEFAULT_LIVE_SELECTORS,
                logger=logger,
            )

        runner = WorkScheduleRunner(
            _backend_factory,
            state_store=state_store,
            logger=logger,
            allow_removal_note_write=args.allow_removal_note_write,
        )

        if args.mode == "nightly":
            result = runner.run_nightly(today)
        elif args.mode == "first-patient":
            result = runner.run_first_patient(today)
        else:
            result = runner.run_intraday(today, slot_label=args.slot_label)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mode": result.mode,
        "run_date": result.run_date,
        "skipped": result.skipped,
        "skip_reason": result.skip_reason,
        "error": result.error,
        "days": [d.to_dict() for d in result.day_results],
        "nightly_summary_text": result.nightly_summary_text,
        "first_patient_alert_text": result.first_patient_alert_text,
        "same_day_removal_alerts": result.same_day_removal_alerts,
        "removal_notes_written": result.removal_notes_written,
        "working_notes_path": result.working_notes_path,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if result.error:
        print(f"ERROR: {result.error}", file=sys.stderr)
        return 1
    if result.skipped:
        return 0
    if result.nightly_summary_text:
        print(result.nightly_summary_text)
    if result.first_patient_alert_text:
        print(result.first_patient_alert_text)
    for alert in result.same_day_removal_alerts:
        print(alert)
    return 0


if __name__ == "__main__":
    sys.exit(main())
