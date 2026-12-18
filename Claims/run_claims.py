#!/usr/bin/env python3
"""CLI entry point for EyeMed assignment claims filing, Rev authorization, and payment recording."""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from claims_workflow.formatter import render_claims_report
from claims_workflow.io_loader import (
    CsvSchemaError,
    discover_input_files,
    load_filing_extract,
    load_ignore_list,
    load_prior_run_claims,
    load_rev_csv,
)
from claims_workflow.models import (
    ClaimsRunReport,
    EyeMedClaimRecord,
    FilingExtractRow,
    ProviderInfo,
    RevInvoice,
)
from claims_workflow.run_logger import RunLogger
from claims_workflow.runner import (
    ClaimsWorkflowRunner,
    PlaywrightClaimsBackend,
    UnconfirmedSelectorsError,
    run_supervised_discovery,
)

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_INPUTS_DIR = PROJECT_ROOT / "inputs"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "runs"
DEFAULT_IGNORE_LIST = PROJECT_ROOT / "ignore-list.json"
DEFAULT_PROFILE_DIR = PROJECT_ROOT / "browser_state" / "chromium_profile"


class _OfflineDemoBackend:
    """In-memory backend for --dry-run-demo using strictly fictitious §4 examples."""

    def __init__(self) -> None:
        self._claims_by_patient: dict[str, list[EyeMedClaimRecord]] = {
            "Roe, Alice": [
                EyeMedClaimRecord(
                    claim_number="200100000099",
                    ref_number="900100000099",
                    patient_name="Roe, Alice",
                    dos=date(2026, 11, 18),
                    member_id="FAKE-ID-03",
                    plan_type="assignment",
                    group_id="1840999",
                    status="Pending Payment",
                    entry_date=date(2026, 11, 20),
                )
            ]
        }

    def ensure_eyemed_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"demo": True}

    def logout_and_reset_eyemed(self) -> None:
        return None

    def ensure_vcp_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"demo": True}

    def ensure_rev_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"demo": True}

    def ensure_tab_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"demo": True}

    def close_tab_session(self) -> None:
        return None

    def search_eyemed_submitted_and_pending(
        self, patient_name: str, dos: date
    ) -> list[EyeMedClaimRecord]:
        return [
            c
            for c in self._claims_by_patient.get(patient_name, [])
            if c.dos == dos
        ]

    def search_eyemed_paid_assignment_claims(
        self, prefix: str = ""
    ) -> tuple[list[EyeMedClaimRecord], int]:
        return ([], 12)

    def search_eyemed_claim_number_tab(self, status_filter: str = "Paid") -> dict[str, Any]:
        paid = [
            EyeMedClaimRecord(
                claim_number="124600000001",
                patient_name="Doe, Jane",
                dos=date(2026, 11, 24),
                plan_type="eyemed",
                status="Paid",
                payment_date=date(2026, 11, 30),
                eyemed_paid=Decimal("35.00"),
                member_resp=Decimal("10.00"),
            ),
            EyeMedClaimRecord(
                claim_number="124600000002",
                patient_name="Smith, John",
                dos=date(2026, 11, 24),
                plan_type="eyemed",
                status="Paid",
                payment_date=date(2026, 11, 30),
                eyemed_paid=Decimal("45.00"),
                member_resp=Decimal("0.00"),
            ),
            EyeMedClaimRecord(
                claim_number="124600000003",
                patient_name="Unmatched, Patient",
                dos=date(2026, 11, 15),
                plan_type="eyemed",
                status="Paid",
                payment_date=date(2026, 11, 30),
                eyemed_paid=Decimal("40.00"),
            ),
        ]
        return {"claims": paid, "paid_count": 3, "pending_count": 2, "adjusted_count": 1}

    def search_eyemed_provider_location(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> list[EyeMedClaimRecord]:
        return []

    def lookup_vcp_detail(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> FilingExtractRow | None:
        return None

    def lookup_assignment_group_search(self, plan_name: str) -> dict[str, Any]:
        return {"resolved": True, "plan_id": "1840999"}

    def submit_assignment_claim(self, payload: dict[str, Any]) -> EyeMedClaimRecord:
        idx = 1 if "Doe" in payload["patient_name"] else 2
        return EyeMedClaimRecord(
            claim_number=f"20010000000{idx}",
            ref_number=f"90010000000{idx}",
            patient_name=payload["patient_name"],
            dos=payload["dos"],
            member_id=payload["member_id"],
            plan_type="assignment",
            group_id=payload["group_id"],
            status="Pending Payment",
            eyemed_paid=Decimal("45.00"),
            member_resp=Decimal("10.00"),
            discount=Decimal("45.00"),
        )

    def void_eyemed_claim(self, claim_number: str) -> bool:
        return True

    def authorize_rev_invoice(
        self,
        invoice_number: str,
        patient_name: str,
        dos: date,
        exam_code: str = "",
    ) -> bool:
        return True

    def record_rev_payment(
        self,
        invoice: RevInvoice,
        amount: Decimal,
        payment_date: date,
        payer: str = "Eyemed",
    ) -> tuple[bool, Decimal]:
        return (True, Decimal("0.00"))


def _run_dry_demo(output_dir: Path) -> int:
    fixtures_dir = PROJECT_ROOT / "fixtures"
    pending = load_rev_csv(fixtures_dir / "dummy_pending_invoices.csv", default_year=2026)
    authorized = load_rev_csv(fixtures_dir / "dummy_authorized_invoices.csv", default_year=2026)
    extract = load_filing_extract(fixtures_dir / "dummy_filing_extract.md", default_year=2026)
    ignores = load_ignore_list(fixtures_dir / "dummy_ignore_list.json")

    run_dt = date(2026, 12, 1)
    report = ClaimsRunReport(
        run_date=run_dt,
        run_type="Offline dry-run demo (fictitious §4 data)",
        time_window="demo",
        provider=ProviderInfo(),
        pass1_dos_range="Nov 20",
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    logger = RunLogger(output_dir / "demo_run.jsonl")
    runner = ClaimsWorkflowRunner(
        _OfflineDemoBackend(),
        logger=logger,
        ignore_entries=ignores,
        as_of_date=run_dt,
        is_live_mode=False,
    )
    runner.run_filing(pending, pending + authorized, extract, report, pass_number=1)
    runner.run_payments(authorized, report)

    markdown = render_claims_report(report)
    out_file = output_dir / f"claims-filed-{run_dt.isoformat()}.md"
    out_file.write_text(markdown, encoding="utf-8")
    print(markdown)
    print(f"[demo] Report written to: {out_file}")
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="EyeMed assignment claims filing, Rev authorization, and payment recording."
    )
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="Run offline demo with fictitious §4 data (no live portals touched).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Supervised read-only browser discovery for §5 [TO CONFIRM] selectors.",
    )
    parser.add_argument(
        "--discover-profile",
        choices=("default", "rev-and-sub", "final-4", "final-3", "final-gaps"),
        default="default",
        help="Which checkpoint sequence --discover runs (default, rev-and-sub, final-4, final-3, or final-gaps).",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_PROFILE_DIR,
        help=f"Persistent Chromium profile dir for saved logins/cookies (default: {DEFAULT_PROFILE_DIR}).",
    )
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="Use a temporary fresh browser session instead of --profile-dir.",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "void-check", "file", "payments"),
        default="all",
        help="Workflow stage(s) to execute.",
    )
    parser.add_argument(
        "--inputs-dir",
        type=Path,
        default=DEFAULT_INPUTS_DIR,
        help=f"Input directory for CSVs and filing extract (default: {DEFAULT_INPUTS_DIR}).",
    )
    parser.add_argument("--pending-csv", type=Path, default=None, help="Explicit Rev Pending CSV path.")
    parser.add_argument("--authorized-csv", type=Path, default=None, help="Explicit Rev Authorized CSV path.")
    parser.add_argument("--extract", type=Path, default=None, help="Explicit filing-extract markdown/JSON path.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for claims-filed-YYYY-MM-DD.md and logs (default: {DEFAULT_OUTPUT_DIR}).",
    )
    parser.add_argument(
        "--ignore-list",
        type=Path,
        default=DEFAULT_IGNORE_LIST,
        help=f"Path to private ignore-list.json (default: {DEFAULT_IGNORE_LIST}).",
    )
    parser.add_argument(
        "--dry-run-live",
        action="store_true",
        help="Read-only live shadow run: query portals and log planned actions with zero writes.",
    )
    parser.add_argument(
        "--supervised",
        action="store_true",
        help="Prompt [y/N] before every live portal write (void, submit, authorize, payment).",
    )
    parser.add_argument(
        "--no-auto-export",
        action="store_true",
        help="Skip automated RevolutionEHR CSV export and read CSVs from --inputs-dir / explicit flags.",
    )
    parser.add_argument(
        "--prior-runs-dir",
        type=Path,
        default=None,
        help="Directory of prior claims-filed-*.md / run-*.jsonl reports for §2.5 void-check (default: --output-dir).",
    )
    parser.add_argument(
        "--max-provider-location",
        type=int,
        default=10,
        help="Max EyeMed Provider Location fallback lookups per payment run (0 disables; default: 10).",
    )
    parser.add_argument(
        "--max-detail-lookups",
        type=int,
        default=None,
        help="Optional cap on EyeMed claim detail lookups during payments (default: unlimited).",
    )
    parser.add_argument(
        "--max-filings",
        type=int,
        default=None,
        help="Optional cap on live claims filed in this run (useful for supervised 1-claim spot-checks).",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="Run date override (YYYY-MM-DD, default: today).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run_demo:
        return _run_dry_demo(args.output_dir)

    if args.discover:
        run_supervised_discovery(
            output_dir=args.output_dir,
            profile=args.discover_profile,
            user_data_dir=None if args.ephemeral else args.profile_dir,
            persistent=not args.ephemeral,
        )
        return 0

    run_dt = date.fromisoformat(args.as_of) if args.as_of else date.today()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    logger = RunLogger(args.output_dir / f"run-{ts}.jsonl")
    backend = PlaywrightClaimsBackend(
        headless=False,
        user_data_dir=None if args.ephemeral else args.profile_dir,
        dry_run=args.dry_run_live,
    )
    run_type = "Dry-run live (read-only shadow)" if args.dry_run_live else (
        "Supervised live run" if args.supervised else "One-off run"
    )
    report = ClaimsRunReport(
        run_date=run_dt,
        run_type=run_type,
        provider=ProviderInfo(),
        is_dry_run=args.dry_run_live,
    )
    runner = ClaimsWorkflowRunner(
        backend,
        logger=logger,
        ignore_entries=load_ignore_list(args.ignore_list),
        as_of_date=run_dt,
        is_live_mode=True,
        dry_run=args.dry_run_live,
        supervised=args.supervised,
    )

    pending_path = args.pending_csv
    authorized_path = args.authorized_csv
    try:
        if not args.no_auto_export:
            need_pending = pending_path is None and args.mode in ("all", "void-check", "file")
            need_authorized = authorized_path is None and args.mode in ("all", "void-check", "payments")
            if need_pending or need_authorized:
                try:
                    runner.ensure_rev_ready()
                    if need_pending:
                        pending_path = backend.export_rev_csv("pending", args.inputs_dir)
                    if need_authorized:
                        authorized_path = backend.export_rev_csv("authorized", args.inputs_dir)
                except UnconfirmedSelectorsError:
                    raise
                except Exception as exc:
                    print(
                        f"[auto-export] Rev CSV export unavailable ({exc}); falling back to {args.inputs_dir}",
                        file=sys.stderr,
                    )

        discovered = discover_input_files(args.inputs_dir)
        pending_path = pending_path or discovered["pending_csv"]
        authorized_path = authorized_path or discovered["authorized_csv"]
        extract_path = args.extract or discovered["extract"]

        try:
            pending_invoices = (
                load_rev_csv(pending_path, default_year=run_dt.year) if pending_path else []
            )
            authorized_invoices = (
                load_rev_csv(authorized_path, default_year=run_dt.year) if authorized_path else []
            )
        except CsvSchemaError as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 2

        extract_rows = (
            load_filing_extract(extract_path, default_year=run_dt.year) if extract_path else []
        )
        prior_runs_dir = args.prior_runs_dir or args.output_dir
        prior_run_claims = load_prior_run_claims(prior_runs_dir, default_year=run_dt.year)

        if args.mode in ("all", "void-check"):
            runner.run_void_and_resubmit_check(
                prior_run_claims,
                pending_invoices + authorized_invoices,
                extract_rows,
                report,
            )
        if args.mode in ("all", "file"):
            runner.run_filing(
                pending_invoices,
                pending_invoices + authorized_invoices,
                extract_rows,
                report,
                max_filings=args.max_filings,
            )
        if args.mode in ("all", "payments"):
            runner.run_payments(
                authorized_invoices,
                report,
                prior_assignment_claims=prior_run_claims,
                max_provider_location_lookups=args.max_provider_location,
                max_detail_lookups=args.max_detail_lookups,
            )
    finally:
        backend.close()

    report_text = render_claims_report(report)
    report_path = args.output_dir / f"claims-filed-{run_dt.isoformat()}.md"
    report_path.write_text(report_text, encoding="utf-8")
    print(f"Report written to: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
