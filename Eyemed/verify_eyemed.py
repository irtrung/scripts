#!/usr/bin/env python3
"""CLI entry point for EyeMed Insurance Verification (read-only portal benefits verifier)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

from eyemed_verifier.formatter import evaluate_verification
from eyemed_verifier.io_loader import load_patients, write_results_json
from eyemed_verifier.models import (
    ClFitBenefit,
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SvBenefit,
    VerificationResult,
)
from eyemed_verifier.parsers import parse_date
from eyemed_verifier.run_logger import RunLogger
from eyemed_verifier.runner import (
    AccountLockedError,
    PlaywrightEyeMedBackend,
    SignInFailedError,
    VerificationBatchRunner,
    run_supervised_detail_discovery,
    run_supervised_discovery,
)
from eyemed_verifier.selectors import DEFAULT_LIVE_SELECTORS
from eyemed_verifier.vault import (
    clear_keychain_credentials,
    load_keychain_credentials,
    prompt_and_save_credentials,
)

DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "browser_state" / "eyemed_profile"


def _print_human_summary(results: list[VerificationResult]) -> None:
    print("\n" + "=" * 78)
    print(f"EyeMed Verification Summary ({len(results)} patient(s))")
    print("=" * 78)
    for idx, res in enumerate(results, start=1):
        print(f"\n[{idx}] {res.patient} (DOB {res.dob}) -> status={res.status} | TAB={res.tab_status or '(leave as-is)'}")
        if res.flags:
            print(f"    Flags:       {', '.join(res.flags)}")
        if res.appointment_note:
            lines = res.appointment_note.splitlines()
            print(f"    Appointment: {lines[0]}")
            for extra in lines[1:]:
                print(f"                 {extra}")
        if res.notes_column_note:
            print(f"    Notes col:   {res.notes_column_note}")
    print("\n" + "=" * 78)


def _run_offline_demo() -> int:
    """Run the fictitious §4.4 examples offline to demonstrate output & note formatting."""
    verif_dt = date(2026, 12, 1)

    # Example 1 (§4.4 — ALL FICTITIOUS)
    p1 = PatientInput(
        first_name="Jane",
        last_name="Roe",
        dob=date(1985, 4, 12),
        member_id="12345678901",
    )
    plan1 = PlanBenefit(
        plan_name="Acme Corp Standard",
        member_id="12345678901",
        group="555111",
        exam=ExamBenefit(eligible=True, copay=10, frequency="every 12 months"),
        cl_fit=ClFitBenefit(standard_copay=0, premium_pct=90, premium_allowance=55),
        frame=FrameBenefit(allowance=200, copay=0),
        sv=SvBenefit(copay=10),
        contacts=ContactsBenefit(allowance=150, copay=0),
        retinal_imaging=39,
        medical_tab_present=True,
    )
    r1 = evaluate_verification(
        p1,
        [plan1],
        verification_date=verif_dt,
        search_by_id="12345678901",
    )

    # Example 2 (§4.4 — ALL FICTITIOUS)
    p2 = PatientInput(
        first_name="Tom",
        last_name="Baker",
        dob=date(1990, 8, 22),
        member_id="12345678902",
    )
    plan2 = PlanBenefit(
        plan_name="Metro Vision",
        member_id="12345678902",
        exam=ExamBenefit(
            eligible=False,
            copay=0,
            frequency="once every calendar year",
            next_eligible=date(2027, 1, 1),
        ),
        cl_fit=ClFitBenefit(standard_copay=40, premium_pct=90),
        frame=FrameBenefit(allowance=150, eligible=False, next_eligible=date(2028, 7, 28)),
        sv=SvBenefit(copay=0, eligible=False, next_eligible=date(2027, 7, 28)),
        contacts=ContactsBenefit(allowance=150, eligible=False, next_eligible=date(2027, 7, 28)),
        retinal_imaging=39,
        medical_tab_present=False,
    )
    r2 = evaluate_verification(
        p2,
        [plan2],
        verification_date=verif_dt,
        search_by_id="12345678902",
    )

    # Example 3 (§4.4 — ALL FICTITIOUS)
    p3 = PatientInput(
        first_name="Mei",
        last_name="Lin",
        dob=date(1978, 11, 3),
        member_id="12345678903",
    )
    plan3a = PlanBenefit(
        plan_name="Northgate PPO",
        member_id="12345678903",
        exam=ExamBenefit(eligible=True, copay=20),
        cl_fit=ClFitBenefit(standard_copay=55, premium_pct=90),
        frame=FrameBenefit(allowance=None, discount_only_text="35% off retail"),
        sv=SvBenefit(copay=50),
        contacts=ContactsBenefit(allowance=None, conventional="15% off retail"),
    )
    plan3b = PlanBenefit(
        plan_name="Harbor Access Plan",
        member_id="12345678904",
        exam=ExamBenefit(eligible=False, copay=10, next_eligible=date(2027, 11, 28)),
        cl_fit=ClFitBenefit(standard_copay=0, premium_copay=0),
        frame=FrameBenefit(allowance=130),
        sv=SvBenefit(copay=10),
        contacts=ContactsBenefit(allowance=130),
    )
    r3 = evaluate_verification(
        p3,
        [plan3a, plan3b],
        verification_date=verif_dt,
        search_by_id="12345678903",
    )

    demo_results = [r1, r2, r3]
    _print_human_summary(demo_results)
    print("\nJSON Output (§4.1):")
    print(json.dumps([r.to_dict() for r in demo_results], indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only EyeMed vision insurance benefits verifier (Playwright)."
    )
    parser.add_argument(
        "--input",
        "-i",
        help="Path to patient batch file (.csv or .json).",
    )
    parser.add_argument(
        "--first-name",
        help="Single-patient lookup: patient first name.",
    )
    parser.add_argument(
        "--last-name",
        help="Single-patient lookup: patient last name.",
    )
    parser.add_argument(
        "--dob",
        help="Single-patient lookup: date of birth (MM/DD/YYYY or YYYY-MM-DD).",
    )
    parser.add_argument(
        "--member-id",
        help="Single-patient lookup: optional TAB member ID for Search A.",
    )
    parser.add_argument(
        "--insurer",
        help="Single-patient lookup: optional TAB insurer label (e.g. EyeMed, Aetna, Humana Vision).",
    )
    parser.add_argument(
        "--returning",
        action="store_true",
        help="Single-patient lookup: mark patient as a returning patient (sets needs_lee_check if not eligible).",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Output JSON path (defaults to runs/results_<timestamp>.json).",
    )
    parser.add_argument(
        "--log-file",
        help="Run log JSONL path (defaults to runs/run_<timestamp>.jsonl).",
    )
    parser.add_argument(
        "--operator-greeting",
        default=os.environ.get("EYEMED_OPERATOR_GREETING", "Welcome"),
        help="Expected signed-in greeting text on portal home (or set EYEMED_OPERATOR_GREETING).",
    )
    parser.add_argument(
        "--provider",
        default=os.environ.get("EYEMED_PROVIDER"),
        help="Optional provider name substring for the Provider dropdown (#selectedPal), or set EYEMED_PROVIDER.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=6.0,
        help="Human-pace pause in seconds between patients (default: 6.0s to avoid EyeMed volume lock).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Supervised first-live-run mode: inspect login/2FA and record [TO CONFIRM] selectors with zero patient queries.",
    )
    parser.add_argument(
        "--discover-detail",
        action="store_true",
        help="Phase-2 supervised discovery: capture Member ID tab inputs and sanitized Results/Detail DOM structure.",
    )
    parser.add_argument(
        "--start-url",
        help="Override portal starting URL (useful during --discover or if EyeMed login URL changed).",
    )
    parser.add_argument(
        "--save-login",
        action="store_true",
        help=(
            "Store EyeMed username/password securely in your OS credential vault "
            "(macOS Keychain or Windows Credential Manager) for automatic sign-in."
        ),
    )
    parser.add_argument(
        "--clear-login",
        action="store_true",
        help=(
            "Remove stored EyeMed login from OS credential vault "
            "(macOS Keychain or Windows Credential Manager) and delete the saved Chromium profile."
        ),
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help=f"Persistent Chromium profile directory (default: {DEFAULT_PROFILE_DIR}).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chromium headless (unattended mode; fails fast if manual sign-in / 2FA is required).",
    )
    parser.add_argument(
        "--write-tab-notes",
        action="store_true",
        help="After verifying EyeMed benefits, invoke TabNotes/run_tab_notes.py to write verified notes into TAB.",
    )
    parser.add_argument(
        "--tab-notes-root",
        default=str(Path(__file__).resolve().parent.parent / "TabNotes"),
        help="Path to TabNotes project directory (used with --write-tab-notes).",
    )
    parser.add_argument(
        "--no-persistent-profile",
        action="store_true",
        help="Use a fresh ephemeral Chromium session instead of the persistent browser profile.",
    )
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="Run offline demo with fictitious §4.4 patients (no browser/network).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.save_login:
        prompt_and_save_credentials()
        return 0

    if args.clear_login:
        removed_kc = clear_keychain_credentials()
        profile_path = Path(args.profile_dir)
        removed_profile = False
        if profile_path.exists():
            shutil.rmtree(profile_path)
            removed_profile = True
        print(
            f"Cleared saved login (keychain_removed={removed_kc}, browser_profile_removed={removed_profile})."
        )
        return 0

    if args.dry_run_demo:
        return _run_offline_demo()

    profile_dir = None if args.no_persistent_profile else args.profile_dir

    if args.discover:
        run_supervised_discovery(start_url=args.start_url, profile_dir=profile_dir)
        return 0

    if args.discover_detail:
        run_supervised_detail_discovery(start_url=args.start_url, profile_dir=profile_dir)
        return 0

    patients: list[PatientInput]
    if args.input:
        patients = load_patients(args.input)
    elif args.first_name and args.last_name and args.dob:
        dob_parsed = parse_date(args.dob)
        assert dob_parsed is not None
        patients = [
            PatientInput(
                first_name=args.first_name,
                last_name=args.last_name,
                dob=dob_parsed,
                member_id=args.member_id,
                tab_insurer=args.insurer,
                is_returning_patient=args.returning,
            )
        ]
    else:
        parser.print_help()
        return 2

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.output or f"runs/results_{ts}.json")
    log_path = Path(args.log_file or f"runs/run_{ts}.jsonl")
    logger = RunLogger(log_path)

    from playwright.sync_api import sync_playwright

    def _unattended_pause(_message: str) -> None:
        raise SignInFailedError(
            "EyeMed manual sign-in / 2FA required in headless mode; "
            "run verify_eyemed.py interactively to refresh login."
        )

    lock_path = Path(__file__).resolve().parent / "runs" / ".eyemed.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists():
        try:
            old_pid = int((lock_path.read_text(encoding="utf-8") or "").strip())
            os.kill(old_pid, 0)
            print(
                f"[STOP] Another EyeMed session (PID {old_pid}) is already running; "
                "skipping to avoid rate-limit lockout."
            )
            return 0
        except (ValueError, OSError):
            try:
                lock_path.unlink()
            except OSError:
                pass
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except FileExistsError:
        print("[STOP] Another EyeMed session is already running; skipping to avoid rate-limit lockout.")
        return 0

    try:
        with sync_playwright() as pw:
            # Browser with persistent profile + OS credential vault autofill (§0 & §1.2)
            if args.no_persistent_profile:
                browser = pw.chromium.launch(headless=args.headless)
                context = browser.new_context()
                page = context.new_page()
                close_target = browser
            else:
                profile_path = Path(args.profile_dir)
                profile_path.mkdir(parents=True, exist_ok=True)
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_path),
                    headless=args.headless,
                )
                page = context.pages[0] if context.pages else context.new_page()
                close_target = context

            try:
                backend = PlaywrightEyeMedBackend(
                    page,
                    selectors=DEFAULT_LIVE_SELECTORS,
                    operator_greeting=args.operator_greeting,
                    provider_name=args.provider,
                    credential_provider=load_keychain_credentials,
                    pause_prompt_fn=_unattended_pause if args.headless else None,
                )
                runner = VerificationBatchRunner(
                    backend,
                    logger=logger,
                    human_delay_sec=args.delay,
                )
                try:
                    results = runner.run_batch(patients)
                except AccountLockedError as exc:
                    logger.log_session_event("account_locked", detail=str(exc))
                    print(f"\n[STOP] {exc}")
                    print("Wait for the temporary lock to clear before retrying.")
                    return 2
            finally:
                close_target.close()
    finally:
        try:
            lock_path.unlink()
        except OSError:
            pass

    write_results_json(results, out_path)
    _print_human_summary(results)
    print(f"Saved JSON results: {out_path}")
    print(f"Saved run log:      {log_path}")

    if args.write_tab_notes:
        writable = [
            r
            for r in results
            if r.status in {"eligible", "not_eligible", "materials_only", "not_found"}
            and r.appointment_note
        ]
        if not writable:
            print("No writable EyeMed results to pass to TabNotes.")
            return 0
        tab_root = Path(args.tab_notes_root)
        tab_inputs = tab_root / "inputs"
        tab_runs = tab_root / "runs"
        tab_inputs.mkdir(parents=True, exist_ok=True)
        tab_runs.mkdir(parents=True, exist_ok=True)
        tab_input_path = tab_inputs / f"eyemed_{ts}.json"
        tab_out_path = tab_runs / f"tab_results_eyemed_{ts}.json"
        tab_log_path = tab_runs / f"tab_run_eyemed_{ts}.jsonl"
        tab_input_path.write_text(
            json.dumps([r.to_dict() for r in writable], indent=2),
            encoding="utf-8",
        )
        tab_cmd = [
            sys.executable,
            str(tab_root / "run_tab_notes.py"),
            "--input",
            str(tab_input_path),
            "--output",
            str(tab_out_path),
            "--log-file",
            str(tab_log_path),
        ]
        if args.headless:
            tab_cmd.append("--headless")
        print(
            f"Writing {len(writable)} verified EyeMed result(s) to TAB via "
            f"{tab_root.name}/run_tab_notes.py..."
        )
        proc = subprocess.run(tab_cmd, cwd=str(tab_root), stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            print(
                f"ERROR: TabNotes exited with code {proc.returncode}.",
                file=sys.stderr,
            )
            return proc.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
