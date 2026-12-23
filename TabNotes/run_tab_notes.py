#!/usr/bin/env python3
"""CLI entry point for Total Recall (TAB) Notes placement script."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from tab_notes.io_loader import load_inputs, write_outputs_json
from tab_notes.models import DifSentResult, NotePlan, TabNoteInput, TabNoteOutput, TabState
from tab_notes.run_logger import RunLogger
from tab_notes.runner import (
    PlaywrightTabBackend,
    SignInStalledError,
    TabNotesBatchRunner,
    run_supervised_discovery,
    run_targeted_discovery,
)
from tab_notes.selectors import DEFAULT_LIVE_SELECTORS


class _OfflineDemoBackend:
    """In-memory backend for --dry-run-demo using fictitious §4.4 fixtures."""

    def __init__(self, initial_states: dict[str, TabState]) -> None:
        self._states = initial_states
        self._notes_col: dict[str, str] = {}

    def ensure_signed_in(self) -> None:
        return None

    def navigate_to_date(self, appointment_date: str) -> None:
        return None

    def read_patient_state(self, patient: TabNoteInput) -> TabState:
        return self._states[patient.patient]

    def write_appointment_form(
        self, patient: TabNoteInput, plan: NotePlan, current_state: TabState
    ) -> tuple[bool, DifSentResult]:
        st = self._states[patient.patient]
        if plan.target_symptoms is not None:
            st.symptoms_text = plan.target_symptoms
        if plan.target_patient_notes is not None:
            st.patient_notes_text = plan.target_patient_notes
        if plan.target_insurance_status:
            st.insurance_status = plan.target_insurance_status
        if plan.target_will_use_insurance:
            st.will_use_insurance = plan.target_will_use_insurance
        if plan.set_text_pref:
            st.text_pref = "Yes"
        if plan.set_mail_pref:
            st.mail = "Yes"
        return True, DifSentResult(email=plan.send_dif_email, text=plan.send_dif_text)

    def write_notes_column(
        self, patient: TabNoteInput, note_text: str, slot_time: str, body_text: str = ""
    ) -> tuple[bool, str | None]:
        self._notes_col[slot_time] = note_text
        self._states[patient.patient].notes_column_text = note_text
        self._states[patient.patient].notes_column_body = body_text or None
        return True, note_text

    def read_notes_column(self, slot_time: str) -> str | None:
        return self._notes_col.get(slot_time)

    def recover_to_home(self) -> None:
        return None


def _print_human_summary(outputs: list[TabNoteOutput]) -> None:
    print("\n" + "=" * 78)
    print(f"TAB Notes Summary ({len(outputs)} patient(s))")
    print("=" * 78)
    for idx, out in enumerate(outputs, start=1):
        print(
            f"\n[{idx}] {out.patient} ({out.appointment_date} {out.appointment_time}) "
            f"-> status={out.status} | read_back_verified={out.read_back_verified}"
        )
        if out.tab_edit_skipped:
            print(f"    Skipped:     {out.tab_edit_skipped}")
        if out.actions.status_set or out.actions.will_use_insurance_set:
            print(
                f"    Status/Ins:  status={out.actions.status_set} | "
                f"will_use_insurance={out.actions.will_use_insurance_set}"
            )
        if out.symptoms_after:
            lines = out.symptoms_after.splitlines()
            print(f"    Symptoms:    {lines[0]}")
            for extra in lines[1:]:
                print(f"                 {extra}")
        if out.notes_column_after:
            print(f"    Notes col:   {out.notes_column_after}")
        if out.alerts:
            print(f"    Alerts:      {'; '.join(out.alerts)}")
        if out.warnings:
            print(f"    Warnings:    {'; '.join(out.warnings)}")
    print("\n" + "=" * 78)


def _run_offline_demo() -> int:
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "dummy_patients.json"
    patients = load_inputs(fixture_path)
    initial_states = {p.patient: (p.tab_state or TabState()) for p in patients}
    backend = _OfflineDemoBackend(initial_states)
    runner = TabNotesBatchRunner(backend, human_delay_sec=0)
    results = runner.run_batch(patients)
    _print_human_summary(results)
    print("\nJSON Output (§4.2):")
    print(json.dumps([r.to_dict() for r in results], indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Total Recall (TAB) Notes placement script (Playwright)."
    )
    parser.add_argument(
        "--input",
        "-i",
        help="Path to §4.1 patient input JSON file.",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Output JSON path (defaults to runs/tab_results_<timestamp>.json).",
    )
    parser.add_argument(
        "--log-file",
        help="Run log JSONL path (defaults to runs/tab_run_<timestamp>.jsonl).",
    )
    parser.add_argument(
        "--expected-name",
        default=os.environ.get("TAB_EXPECTED_NAME", ""),
        help="Expected signed-in account name (or set TAB_EXPECTED_NAME).",
    )
    parser.add_argument(
        "--expected-user-id",
        default=os.environ.get("TAB_EXPECTED_USER_ID", ""),
        help="Expected signed-in user ID (or set TAB_EXPECTED_USER_ID).",
    )
    parser.add_argument(
        "--expected-office",
        default=os.environ.get("TAB_EXPECTED_OFFICE", ""),
        help="Expected signed-in office code (or set TAB_EXPECTED_OFFICE).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Human-pace pause in seconds between patients (default: 1.5s).",
    )
    parser.add_argument(
        "--signin-cooldown-sec",
        type=int,
        default=900,
        help="Idle cooldown with browser closed before the single retry after a sign-in stall (default: 900s = 15m per §1.1 & §3.17).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Supervised first-live-run discovery mode: inspect TAB DOM read-only without writing notes.",
    )
    parser.add_argument(
        "--discover-details",
        action="store_true",
        help="Targeted 2-step read-only probe for schedule grid, cashPatient label, status/intake text, and DIF links.",
    )
    parser.add_argument(
        "--supervised",
        action="store_true",
        help="Supervised live-run mode: allows unconfirmed selectors and pauses before every save or DIF click.",
    )
    parser.add_argument(
        "--storage-state-file",
        default=os.environ.get(
            "TOTAL_RECALL_STORAGE_STATE_FILE",
            str(Path(__file__).resolve().parent.parent / "playwright_state.json"),
        ),
        help="Optional Playwright storage state JSON (e.g. root playwright_state.json) to restore cookies.",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(Path(__file__).resolve().parent / "browser_state" / "tab_profile"),
        help="Persistent Chromium profile directory so TAB login/session persists across runs (git-ignored).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chromium headless (unattended mode; fails fast if manual sign-in is required).",
    )
    parser.add_argument(
        "--fresh-session",
        action="store_true",
        help="Use a clean temporary browser profile instead of --profile-dir (to verify a fresh sign-in per §1.1).",
    )
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="Run offline demo with fictitious §4.4 patients (no browser/network).",
    )
    parser.add_argument(
        "--dry-run-live",
        action="store_true",
        help="Read live TAB state and print Current vs. Planned diff without saving anything.",
    )
    parser.add_argument(
        "--date",
        default="",
        help="Override appointment_date (YYYY-MM-DD) for all loaded records (keeps verification_date as-is).",
    )
    return parser


def _restore_session_cookies(context: object, storage_state_file: Path) -> int:
    """Restore cookies from a Playwright storage-state JSON file (no-op if missing/unreadable)."""
    if not storage_state_file.exists():
        return 0
    try:
        data = json.loads(storage_state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(
            f"WARNING: Could not read storage state {storage_state_file}: {exc}",
            file=sys.stderr,
        )
        return 0
    cookies = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(cookies, list) or not cookies:
        return 0
    context.add_cookies(cookies)  # type: ignore[attr-defined]
    return len(cookies)


def _run_live_once(
    patients: list[TabNoteInput],
    logger: RunLogger,
    args: argparse.Namespace,
) -> list[TabNoteOutput]:
    from playwright.sync_api import sync_playwright

    def _unattended_pause(_message: str) -> None:
        raise SignInStalledError("TAB manual sign-in required in headless mode.")

    with sync_playwright() as pw:
        if args.fresh_session:
            browser = pw.chromium.launch(headless=args.headless)
            context = browser.new_context()
            page = context.new_page()
            closer = browser
        else:
            Path(args.profile_dir).mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(
                user_data_dir=args.profile_dir,
                headless=args.headless,
            )
            if args.storage_state_file:
                _restore_session_cookies(context, Path(args.storage_state_file))
            page = context.pages[0] if context.pages else context.new_page()
            closer = context
        try:
            backend = PlaywrightTabBackend(
                page,
                selectors=DEFAULT_LIVE_SELECTORS,
                expected_name=args.expected_name,
                expected_user_id=args.expected_user_id,
                expected_office=args.expected_office,
                pause_callback=_unattended_pause if args.headless else None,
                supervised_pause_before_save=args.supervised,
                allow_unconfirmed_supervised=args.supervised,
            )
            runner = TabNotesBatchRunner(
                backend,
                logger=logger,
                human_delay_sec=args.delay,
                dry_run=args.dry_run_live,
            )
            return runner.run_batch(patients)
        finally:
            closer.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run_demo:
        return _run_offline_demo()

    profile_dir = None if args.fresh_session else args.profile_dir

    if args.discover:
        run_supervised_discovery(cooldown_sec=args.signin_cooldown_sec, profile_dir=profile_dir)
        return 0

    if args.discover_details:
        run_targeted_discovery(cooldown_sec=args.signin_cooldown_sec, profile_dir=profile_dir)
        return 0

    if not args.input:
        parser.print_help()
        return 2

    patients = load_inputs(args.input)
    if args.date.strip():
        for p in patients:
            p.appointment_date = args.date.strip()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.output or f"runs/tab_results_{ts}.json")
    log_path = Path(args.log_file or f"runs/tab_run_{ts}.jsonl")
    logger = RunLogger(log_path)

    # §1.1 & §3.17: At most one fresh re-sign-in after closing browser and waiting 15 min idle
    results: list[TabNoteOutput] | None = None
    for attempt in (1, 2):
        try:
            results = _run_live_once(patients, logger, args)
            break
        except SignInStalledError as exc:
            logger.log_session_event("signin_stalled", attempt=attempt, error=str(exc))
            if attempt == 2:
                print(f"\n[STOP] TAB sign-in failed twice ({exc}). Stopping per §1.1 & §3.17.")
                return 1
            print(
                f"\n[STALL] {exc}. Browser closed. Waiting {args.signin_cooldown_sec}s idle "
                "before one fresh retry (§1.1 & §3.17)..."
            )
            time.sleep(args.signin_cooldown_sec)

    assert results is not None
    write_outputs_json(results, out_path)
    _print_human_summary(results)
    print(f"Saved JSON results: {out_path}")
    print(f"Saved run log:      {log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
