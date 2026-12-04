#!/usr/bin/env python3
"""CLI entry point for Contact Lens Trial Ordering (Luna Partner Order Portal + SJ Trials sheet)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from cl_trials_orderer.io_loader import (
    load_orders_json,
    load_stock_order_csv,
    write_results_json,
)
from cl_trials_orderer.models import (
    ExpandedOrderLine,
    LunaOrderLineResult,
    OrderHistoryRecord,
    TrialOrderRequest,
    TrialOrderResult,
)
from cl_trials_orderer.run_logger import RunLogger
from cl_trials_orderer.runner import (
    PlaywrightLunaBackend,
    TrialOrderBatchRunner,
    run_supervised_discovery,
)
from cl_trials_orderer.selectors import DEFAULT_LIVE_SELECTORS
from cl_trials_orderer.sheet_client import (
    GoogleSheetsApiClient,
    GSheetsCliClient,
    InMemorySheetClient,
    JsonFileSheetClient,
    SjTrialsSheetClient,
)

DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "browser_state" / "luna"


class _OfflineDemoBackend:
    """Offline mock Luna backend for running the fictitious §4.4 examples with zero network."""

    def __init__(self) -> None:
        self._seq = 0

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"is_retry": is_retry, "demo": True}

    def restart_from_internal_site(self) -> dict[str, Any]:
        return {"is_retry": True, "demo": True}

    def check_order_history(
        self, request: TrialOrderRequest, lines: list[ExpandedOrderLine]
    ) -> list[OrderHistoryRecord]:
        return []

    def enter_order_line(self, line: ExpandedOrderLine) -> LunaOrderLineResult:
        # Simulate low-stock on Example 1 OD line just to demonstrate §3.4 reporting
        is_low_stock = line.eye == "OD" and line.sph == -4.0 and line.quantity_lenses == 12
        return LunaOrderLineResult(
            product_luna=line.product_luna,
            product_rx=line.product_rx,
            eye=line.eye,
            sph=line.sph,
            cyl=line.cyl,
            axis=line.axis,
            add=line.add,
            bc=line.bc,
            dia=line.dia,
            quantity_lenses=line.quantity_lenses,
            comments=line.comments,
            status="low_stock" if is_low_stock else "ordered",
            note=(
                "flagged Low Stock at ordering, ships when available, does not delay the rest"
                if is_low_stock
                else None
            ),
        )

    def submit_order(
        self,
        request: TrialOrderRequest,
        *,
        confirmation_pdf_path: Path | None = None,
    ) -> tuple[str, str | None]:
        self._seq += 1
        return f"PV{self._seq:08d}", None

    def capture_raw_page_text(self) -> str:
        return "DEMO PORTAL"


def _print_human_summary(results: list[TrialOrderResult]) -> None:
    print("\n" + "=" * 78)
    print(f"CL Trial Ordering Summary ({len(results)} order(s))")
    print("=" * 78)
    for idx, res in enumerate(results, start=1):
        who = res.patient or "(stock order)"
        print(
            f"\n[{idx}] {res.order_type.upper()} — {who} -> status={res.status} "
            f"| confirmation={res.confirmation or '(none)'} "
            f"| lines={res.lines_ordered}/{len(res.lines)} ({res.lenses_total} lenses)"
        )
        if res.sheet_row_added:
            print(f"    SJ Trials sheet: row {res.sheet_row} added & verified")
        if res.flags:
            print(f"    Flags: {', '.join(res.flags)}")
        if res.confirmation_message:
            print("    Message to David (§4.3):")
            for line in res.confirmation_message.splitlines():
                print(f"      {line}")
    print("\n" + "=" * 78)


def _run_offline_demo() -> int:
    """Run the fictitious §4.4 examples offline to demonstrate output, sheet rows, and messages."""
    fixtures_path = Path(__file__).resolve().parent / "fixtures" / "dummy_orders.json"
    requests = load_orders_json(fixtures_path)
    sheet = InMemorySheetClient(start_row_if_empty=252)
    runner = TrialOrderBatchRunner(
        _OfflineDemoBackend(),
        sheet_client=sheet,
        human_delay_sec=0.0,
        default_order_date=date(2026, 12, 1),
    )
    results = runner.run_batch(requests)
    _print_human_summary(results)
    print("\nJSON Output (§4.1):")
    print(json.dumps([r.to_dict() for r in results], indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Contact Lens Trial Ordering script (Luna Partner Order Portal + SJ Trials sheet)."
    )
    parser.add_argument(
        "--input",
        "-i",
        help="Path to trial order JSON file (or stock order CSV with --instruction-source).",
    )
    parser.add_argument(
        "--instruction-source",
        help="Required when loading a CSV stock table: David's chat/WhatsApp source + timestamp (§0).",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Output JSON path (defaults to runs/orders_<timestamp>.json).",
    )
    parser.add_argument(
        "--log-file",
        help="Run log JSONL path (defaults to runs/run_<timestamp>.jsonl).",
    )
    parser.add_argument(
        "--confirmations-dir",
        default="runs/confirmations",
        help="Directory to save Luna confirmation PDF/HTML snapshots (§5).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Human-pace pause in seconds between orders (default: 1.5s).",
    )
    parser.add_argument(
        "--stop-at-review",
        action="store_true",
        help="Safety mode: stop on Luna Order Review (/StoreOrder/Review) without clicking Place Order.",
    )
    parser.add_argument(
        "--confirm-before-submit",
        action="store_true",
        help="Interactive safety gate: pause on Luna Order Review and require typing 'place' before clicking Place Order.",
    )
    parser.add_argument(
        "--allow-pack-sizes",
        default="1",
        help="Comma-separated allowed pack sizes (e.g. '1' or '1,5' for MyDay 5pk). Default: '1'.",
    )
    parser.add_argument(
        "--sheet-mode",
        choices=("none", "gsheets", "google", "file"),
        default="none",
        help=(
            "SJ Trials sheet backend for patient trials: 'none' (default), "
            "'gsheets' (Antigravity gsheets CLI), 'google' (service-account API), or 'file'."
        ),
    )
    parser.add_argument(
        "--sheet-credentials",
        help="Path to Google service-account JSON for --sheet-mode google (or set GOOGLE_APPLICATION_CREDENTIALS).",
    )
    parser.add_argument(
        "--sheet-tab",
        help="Optional worksheet tab name for --sheet-mode google (defaults to first sheet).",
    )
    parser.add_argument(
        "--sheet-file",
        default="runs/sj_trials_sheet.json",
        help="Local JSON sheet path when --sheet-mode file (default: runs/sj_trials_sheet.json).",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help=(
            "Persistent Chromium profile directory to save Luxottica cookies/logins "
            f"(default: {DEFAULT_PROFILE_DIR})."
        ),
    )
    parser.add_argument(
        "--fresh-session",
        action="store_true",
        help="Use a temporary non-persistent browser session instead of --profile-dir.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Supervised first-live-run mode: inspect [TO CONFIRM] Luna selectors with zero orders submitted.",
    )
    parser.add_argument(
        "--dry-run-demo",
        action="store_true",
        help="Run offline demo with fictitious §4.4 orders (no browser/network).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run_demo:
        return _run_offline_demo()

    if args.discover:
        run_supervised_discovery(profile_dir=None if args.fresh_session else args.profile_dir)
        return 0

    if not args.input:
        parser.print_help()
        return 2

    input_path = Path(args.input)
    if input_path.suffix.lower() == ".csv":
        requests = [
            load_stock_order_csv(
                input_path,
                instruction_source=args.instruction_source or "",
            )
        ]
    else:
        requests = load_orders_json(input_path)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.output or f"runs/orders_{ts}.json")
    log_path = Path(args.log_file or f"runs/run_{ts}.jsonl")
    logger = RunLogger(log_path)

    allowed_pack_sizes = {
        int(tok.strip()) for tok in str(args.allow_pack_sizes).split(",") if tok.strip()
    } or {1}

    sheet_client: SjTrialsSheetClient | None = None
    if args.sheet_mode == "gsheets":
        sheet_client = GSheetsCliClient(
            sheet_name=args.sheet_tab or "Sheet1",
        )
    elif args.sheet_mode == "google":
        sheet_client = GoogleSheetsApiClient(
            credentials_path=args.sheet_credentials,
            worksheet_name=args.sheet_tab,
        )
    elif args.sheet_mode == "file":
        sheet_client = JsonFileSheetClient(args.sheet_file)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        # Headed browser so operator can sign in via Luxottica vault & handle pause points (§0 & §1.2)
        if args.fresh_session:
            browser = pw.chromium.launch(headless=False)
            context = browser.new_context()
            page = context.new_page()
            close_target: Any = browser
        else:
            profile_path = Path(args.profile_dir)
            profile_path.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(str(profile_path), headless=False)
            page = context.pages[0] if context.pages else context.new_page()
            close_target = context

        try:
            backend = PlaywrightLunaBackend(
                page,
                selectors=DEFAULT_LIVE_SELECTORS,
                stop_at_review=args.stop_at_review,
                confirm_before_submit=args.confirm_before_submit,
                allowed_pack_sizes=allowed_pack_sizes,
                interactive_pack_confirm=True,
            )
            runner = TrialOrderBatchRunner(
                backend,
                sheet_client=sheet_client,
                logger=logger,
                human_delay_sec=args.delay,
                confirmations_dir=args.confirmations_dir,
            )
            results = runner.run_batch(requests)
        finally:
            close_target.close()

    write_results_json(results, out_path)
    _print_human_summary(results)
    print(f"Saved JSON results: {out_path}")
    print(f"Saved run log:      {log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
