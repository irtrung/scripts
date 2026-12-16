#!/usr/bin/env python3
"""CLI entry point for Assignment / VSP Insurance Verification (read-only VCP + Eyefinity verifier)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from assignment_verifier.formatter import evaluate_verification
from assignment_verifier.io_loader import (
    RunStateStore,
    load_patients,
    write_filing_extract,
    write_results_json,
)
from assignment_verifier.models import (
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SvBenefit,
    VcpSubmissionInfo,
    VerificationResult,
)
from assignment_verifier.parsers import parse_date
from assignment_verifier.run_logger import RunLogger
from assignment_verifier.runner import (
    AssignmentBatchRunner,
    PlaywrightEyefinityBackend,
    PlaywrightVcpBackend,
    run_supervised_detail_discovery,
    run_supervised_discovery,
)
from assignment_verifier.selectors import DEFAULT_EYEFINITY_SELECTORS, DEFAULT_VCP_SELECTORS
from assignment_verifier.vault import default_credential_vault, prompt_and_save_credentials

SCRIPT_DIR = Path(__file__).resolve().parent


def _print_human_summary(results: list[VerificationResult]) -> None:
    print("\n" + "=" * 82)
    print(f"Assignment / VSP Verification Summary ({len(results)} patient(s))")
    print("=" * 82)
    for idx, res in enumerate(results, start=1):
        print(
            f"\n[{idx}] {res.patient} (DOB {res.dob}) [{res.carrier}] -> "
            f"status={res.status} | TAB={res.tab_status or '(leave as-is)'}"
        )
        if res.vcp_submission:
            print(
                f"    VCP Submit:  status={res.vcp_submission.status} | span={res.vcp_submission.date_span}"
            )
        if res.flags:
            print(f"    Flags:       {', '.join(res.flags)}")
        if res.appointment_note:
            lines = res.appointment_note.splitlines()
            print(f"    Appointment: {lines[0]}")
            for extra in lines[1:]:
                print(f"                 {extra}")
        if res.notes_column_note:
            print(f"    Notes col:   {res.notes_column_note}")
        if res.filing_line:
            print(f"    Filing:      {res.filing_line}")
    print("\n" + "=" * 82)


def _run_offline_demo() -> int:
    """Run the fictitious §4.4 examples offline to demonstrate output, note shorthand, and filing extract."""
    verif_dt = date(2026, 12, 1)

    # Example 1 (§4.4 — ALL DATA FICTITIOUS): VSP eligible, single plan
    p1 = PatientInput(
        first_name="Jordan",
        last_name="Ellis",
        dob=date(1988, 6, 14),
        carrier="VSP",
        appointment_date=verif_dt,
        ssn_last4="5678",
    )
    sub1 = VcpSubmissionInfo(
        submission_id="VCP-DEMO-001",
        submitted_at="2026-12-01T08:15:00Z",
        status="Completed",
        date_span="2026-11-25 to 2026-12-01",
    )
    plan1 = PlanBenefit(
        plan_name="VSP Choice Plan",
        member_id="5678",
        auth_id="99887766",  # Recorded in JSON & filing, NEVER printed in VSP note (§2.5 & §4.2)
        subscriber="Jordan Ellis",
        subscriber_dob=date(1988, 6, 14),
        exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
        frame=FrameBenefit(allowance=70),
        sv=SvBenefit(copay=50),
        contacts=ContactsBenefit(allowance=105),
        verified_via="VCP",
        vcp_patient_dob=date(1988, 6, 14),
    )
    r1 = evaluate_verification(p1, [plan1], verification_date=verif_dt, vcp_submission=sub1)

    # Example 2 (§4.4 — ALL DATA FICTITIOUS): Spectera eligible, with Auth and specific plan name
    p2 = PatientInput(
        first_name="Priya",
        last_name="Nair",
        dob=date(1992, 3, 15),
        carrier="SPECTERA",
        appointment_date=verif_dt,
        member_id="987654321",
    )
    sub2 = VcpSubmissionInfo(
        submission_id="VCP-DEMO-002",
        submitted_at="2026-12-01T08:16:00Z",
        status="Completed",
        date_span="2026-11-25 to 2026-12-01",
    )
    plan2 = PlanBenefit(
        plan_name="SPECTERA IM",
        member_id="987654321",
        auth_id="123456789",
        subscriber="Priya Nair (self)",
        subscriber_dob=date(1992, 3, 15),
        exam=ExamBenefit(eligible=True, copay=10),
        frame=FrameBenefit(allowance=200),
        sv=SvBenefit(copay=20),
        contacts=ContactsBenefit(allowance=150),
        verified_via="VCP",
        vcp_patient_dob=date(1992, 3, 15),
    )
    r2 = evaluate_verification(p2, [plan2], verification_date=verif_dt, vcp_submission=sub2)

    # Example 3 (§4.4 — ALL DATA FICTITIOUS): VSP, VCP miss / Eyefinity hit, dependent patient (exam copay only)
    p3 = PatientInput(
        first_name="David",
        last_name="Chen",
        dob=date(1979, 9, 20),
        carrier="VSP",
        appointment_date=verif_dt,
        subscriber_first_name="Maria",
        subscriber_last_name="Chen",
        subscriber_dob=date(1980, 5, 4),
        subscriber_ssn_last4="4321",
    )
    sub3 = VcpSubmissionInfo(
        submission_id="VCP-DEMO-003",
        submitted_at="2026-12-01T08:17:00Z",
        status="Completed",
        date_span="2026-11-25 to 2026-12-01",
    )
    plan3 = PlanBenefit(
        plan_name="VSP Choice Plan",
        member_id="4321",
        auth_id=None,
        subscriber="Chen, Maria",
        subscriber_dob=date(1980, 5, 4),
        exam=ExamBenefit(eligible=True, copay=0, reimbursement=None),
        frame=None,
        sv=None,
        contacts=None,
        verified_via="Eyefinity",
    )
    r3 = evaluate_verification(
        p3,
        [plan3],
        verification_date=verif_dt,
        vcp_submission=sub3,
        pre_flags=["eyefinity_checked"],
    )

    demo_results = [r1, r2, r3]
    _print_human_summary(demo_results)
    print("\nJSON Output (§4.1):")
    print(json.dumps([r.to_dict() for r in demo_results], indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Assignment & VSP insurance benefits verifier via VCP + Eyefinity fallback (Playwright)."
    )
    parser.add_argument("--input", "-i", help="Path to patient batch file (.csv or .json).")
    parser.add_argument("--first-name", help="Single-patient lookup: patient first name.")
    parser.add_argument("--last-name", help="Single-patient lookup: patient last name.")
    parser.add_argument("--dob", help="Single-patient lookup: patient DOB (MM/DD/YYYY or YYYY-MM-DD).")
    parser.add_argument("--carrier", help="Single-patient lookup: carrier (VSP, SPECTERA, Superior, Davis, MetLife, etc.).")
    parser.add_argument("--member-id", help="Single-patient lookup: member ID or SSN last 4.")
    parser.add_argument("--appointment-date", help="Appointment date / DOS (defaults to today).")
    parser.add_argument("--subscriber-first-name", help="Primary subscriber first name (when dependent).")
    parser.add_argument("--subscriber-last-name", help="Primary subscriber last name (when dependent).")
    parser.add_argument("--subscriber-dob", help="Primary subscriber DOB (when dependent).")
    parser.add_argument("--subscriber-employer", help="Subscriber employer (defaults per §2.3 if omitted).")

    parser.add_argument("--output", "-o", help="Output JSON path (defaults to runs/results_<timestamp>.json).")
    parser.add_argument("--filing-output", help="Slim filing extract path (defaults to runs/filing_<timestamp>.txt).")
    parser.add_argument("--log-file", help="Run log JSONL path (defaults to runs/run_<timestamp>.jsonl).")
    parser.add_argument(
        "--state-file",
        default=str(SCRIPT_DIR / "runs" / "state.json"),
        help="Local state file for pending VCP requests & not-found fingerprints (default: Assignment/runs/state.json).",
    )
    parser.add_argument(
        "--store-header",
        default=os.environ.get("VCP_EXPECTED_STORE_HEADER", "TARGET OPTICAL - 9669"),
        help="Expected post-login VCP header text (§1.1, default: 'TARGET OPTICAL - 9669').",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=120.0,
        help="Seconds between Submitted Requests refresh clicks (§2.4, default: 120s).",
    )
    parser.add_argument(
        "--poll-timeout",
        type=float,
        default=14_400.0,
        help="Maximum seconds to poll Submitted Requests before returning status=pending (§2.4, default: 14400s / 4h).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Human-pace pause in seconds between VCP submissions (default: 1.5s).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Supervised first-live-run mode: confirm VCP & Eyefinity [TO CONFIRM] selectors with zero patient queries.",
    )
    parser.add_argument(
        "--discover-detail",
        action="store_true",
        help="Phase 2 PHI-safe structure discovery: capture #carrierCombo options, Submitted Request anatomy, VCP detail & Eyefinity exam selectors.",
    )
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="Run offline demo with fictitious §4.4 patients (no browser/network).",
    )
    parser.add_argument(
        "--save-login",
        action="store_true",
        help=(
            "Interactively save VCP (and optional Eyefinity) credentials in OS credential vault "
            "(macOS Keychain or Windows Credential Manager) via terminal prompt and exit."
        ),
    )
    parser.add_argument(
        "--clear-login",
        action="store_true",
        help="Remove saved VCP and Eyefinity credentials from OS credential vault and exit.",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(Path(__file__).resolve().parent / "browser_state" / "profile"),
        help="Persistent Chromium profile directory for reusing login sessions/cookies across runs (git-ignored).",
    )
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="Disable the persistent browser profile and use a fresh temporary Chromium context for this run.",
    )
    parser.add_argument(
        "--no-keychain",
        action="store_true",
        help="Disable OS credential vault auto-login fallback and always prompt manually if session is expired.",
    )
    parser.add_argument(
        "--read-only-submitted",
        action="store_true",
        help="Read existing VCP Submitted Requests rows only without submitting new searches (§2.4 ownership guard).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.save_login:
        vault = default_credential_vault()
        prompt_and_save_credentials(vault)
        return 0

    if args.clear_login:
        vault = default_credential_vault()
        vcp_removed = vault.clear_vcp()
        ef_removed = vault.clear_eyefinity()
        print(
            f"Credential vault cleanup complete (VCP removed: {vcp_removed}, Eyefinity removed: {ef_removed})."
        )
        return 0

    if args.dry_run_demo:
        return _run_offline_demo()

    if args.discover:
        run_supervised_discovery(profile_dir=args.profile_dir)
        return 0

    if args.discover_detail:
        run_supervised_detail_discovery(profile_dir=args.profile_dir)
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
                carrier=args.carrier or "VSP",
                appointment_date=parse_date(args.appointment_date) if args.appointment_date else None,
                member_id=args.member_id,
                subscriber_first_name=args.subscriber_first_name,
                subscriber_last_name=args.subscriber_last_name,
                subscriber_dob=parse_date(args.subscriber_dob) if args.subscriber_dob else None,
                subscriber_employer=args.subscriber_employer,
            )
        ]
    else:
        parser.print_help()
        return 2

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    runs_dir = SCRIPT_DIR / "runs"
    out_path = Path(args.output) if args.output else runs_dir / f"results_{ts}.json"
    filing_path = Path(args.filing_output) if args.filing_output else runs_dir / f"filing_{ts}.txt"
    log_path = Path(args.log_file) if args.log_file else runs_dir / f"run_{ts}.jsonl"
    logger = RunLogger(log_path)
    state_store = RunStateStore(args.state_file) if args.state_file else None

    from playwright.sync_api import sync_playwright

    vault = None if args.no_keychain else default_credential_vault()

    with sync_playwright() as pw:
        # Headed browser so operator can sign in manually or reuse persistent session / Keychain (§0 & §1.2)
        if args.ephemeral:
            browser = pw.chromium.launch(headless=False)
            context = browser.new_context()
            closer = browser.close
            vcp_page = context.new_page()
        else:
            profile_path = Path(args.profile_dir)
            profile_path.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(str(profile_path), headless=False)
            closer = context.close
            vcp_page = context.pages[0] if context.pages else context.new_page()
        eyefinity_page = context.new_page()
        try:
            vcp_backend = PlaywrightVcpBackend(
                vcp_page,
                selectors=DEFAULT_VCP_SELECTORS,
                expected_store_header=args.store_header,
                vault=vault,
            )
            eyefinity_backend = PlaywrightEyefinityBackend(
                eyefinity_page,
                selectors=DEFAULT_EYEFINITY_SELECTORS,
                vault=vault,
            )
            runner = AssignmentBatchRunner(
                vcp_backend,
                eyefinity_backend=eyefinity_backend,
                logger=logger,
                state_store=state_store,
                poll_interval_sec=args.poll_interval,
                poll_timeout_sec=args.poll_timeout,
                human_delay_sec=args.delay,
                allow_submit=not args.read_only_submitted,
            )
            results = runner.run_batch(patients)
        finally:
            closer()

    write_results_json(results, out_path)
    write_filing_extract(results, filing_path)
    _print_human_summary(results)
    print(f"Saved JSON results:   {out_path}")
    print(f"Saved filing extract: {filing_path}")
    print(f"Saved run log:        {log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
