#!/usr/bin/env python3
"""Lightweight Playwright watcher for Total Recall (TAB) new-appointment triggers.

Scans clinic workdays (Monday, Thursday, Friday, Saturday) for today through
today + 6 days, detects newly added appointments against ``seen_appointments.json``,
and sends a zero-PHI Gmail SMTP trigger (``NEW MM/DD``) to Muse Mail.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import json
import os
from pathlib import Path
import smtplib
import ssl
import sys
import tempfile
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
WORK_SCHEDULE_ROOT = SCRIPT_DIR / "WorkSchedule"
if str(WORK_SCHEDULE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORK_SCHEDULE_ROOT))

from work_schedule.classifier import is_work_day  # noqa: E402
from work_schedule.models import GridCell  # noqa: E402
from work_schedule.runner import (  # noqa: E402
    PlaywrightTabBackend,
    TabSessionExpiredError,
    TabSessionStalledError,
)
from work_schedule.selectors import DEFAULT_LIVE_SELECTORS, TabSelectors  # noqa: E402


DEFAULT_STATE_FILE = SCRIPT_DIR / "seen_appointments.json"
DEFAULT_SAMPLE_HTML = SCRIPT_DIR / "sample_schedule.html"
DEFAULT_PROFILE_DIR = SCRIPT_DIR / "browser_profile"
DEFAULT_GMAIL_ADDRESS = "davidqnguyenod@gmail.com"
DEFAULT_MUSE_MAIL_ADDRESS = "to9669@muse.ai"
BOOKED_CLASS_TOKENS = frozenset({"a0", "a1", "a5"})
RETENTION_DAYS = 7


@dataclass(frozen=True, slots=True)
class BookedSlot:
    """Zero-PHI representation of a booked Total Recall slot."""

    date: str  # YYYY-MM-DD
    time: str  # e.g. "10:10 AM"
    id: str  # Stable identifier (e.g. "a:104822" or deterministic hash)

    def to_dict(self) -> dict[str, str]:
        return {
            "date": self.date,
            "time": self.time,
            "id": self.id,
        }


def load_env_file(env_path: Path) -> None:
    """Load key=value pairs from ``.env`` if present without overriding existing env vars."""
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(dotenv_path=env_path, override=False)
        return
    except ImportError:
        pass

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def get_target_workdays(today: date, horizon_days: int = 6) -> list[date]:
    """Return clinic workdays (Mon/Thu/Fri/Sat) from ``today`` through ``today + horizon_days``."""
    return [
        candidate
        for offset in range(horizon_days + 1)
        if is_work_day(candidate := today + timedelta(days=offset))
    ]


def extract_booked_slots(target_date: date, cells: list[GridCell]) -> list[BookedSlot]:
    """Extract zero-PHI booked appointment slots (date, time, stable id) from grid cells."""
    date_iso = target_date.isoformat()
    slots: list[BookedSlot] = []
    seen_ids: set[str] = set()

    for cell in cells:
        if cell.column not in {"exam", "check"}:
            continue
        if (
            cell.is_event_block
            or cell.is_open_blue
            or cell.is_open_ck
            or cell.is_empty_buffer
        ):
            continue

        cls_tokens = set((cell.color_token or "").lower().split())
        has_appt_id = bool(cell.appointment_id and cell.appointment_id.startswith("a:"))
        is_booked_class = bool(cls_tokens & BOOKED_CLASS_TOKENS)
        if not (has_appt_id or is_booked_class):
            continue

        if has_appt_id:
            stable_id = str(cell.appointment_id)
        else:
            raw_sig = f"{date_iso}|{cell.time_label}|{cell.column}|{cell.raw_text}"
            digest = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:16]
            stable_id = f"slot:{digest}"

        if stable_id in seen_ids:
            continue
        seen_ids.add(stable_id)
        slots.append(
            BookedSlot(
                date=date_iso,
                time=cell.time_label.strip(),
                id=stable_id,
            )
        )

    return slots


def load_seen_state(path: Path) -> tuple[dict[str, dict[str, dict[str, str]]], bool]:
    """Load ``seen_appointments.json`` and return ``(appointments_by_date, is_first_run)``."""
    if not path.exists():
        return {}, True

    data = json.loads(path.read_text(encoding="utf-8"))
    raw_appts = data.get("appointments", {})
    if not isinstance(raw_appts, dict):
        return {}, False

    normalized: dict[str, dict[str, dict[str, str]]] = {}
    for date_iso, slot_map in raw_appts.items():
        if not isinstance(slot_map, dict):
            continue
        cleaned_slots: dict[str, dict[str, str]] = {}
        for slot_id, slot_obj in slot_map.items():
            if not isinstance(slot_obj, dict):
                continue
            cleaned_slots[str(slot_id)] = {
                "date": str(slot_obj.get("date", date_iso)),
                "time": str(slot_obj.get("time", "")),
                "id": str(slot_obj.get("id", slot_id)),
            }
        normalized[str(date_iso)] = cleaned_slots

    return normalized, False


def save_seen_state(
    path: Path,
    appointments_by_date: dict[str, dict[str, dict[str, str]]],
    today: date,
) -> None:
    """Prune stale dates older than ``RETENTION_DAYS`` and atomically write state JSON."""
    cutoff_iso = (today - timedelta(days=RETENTION_DAYS)).isoformat()
    pruned: dict[str, dict[str, dict[str, str]]] = {
        date_iso: slot_map
        for date_iso, slot_map in sorted(appointments_by_date.items())
        if date_iso >= cutoff_iso
    }

    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "appointments": pruned,
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def send_trigger_email(
    target_date: date,
    gmail_address: str,
    gmail_app_password: str,
    muse_mail_address: str,
) -> str:
    """Send one zero-PHI trigger email (``NEW MM/DD``) via Gmail SMTP SSL."""
    if not gmail_app_password.strip():
        raise RuntimeError(
            "GMAIL_APP_PASSWORD is missing. Set it in .env before sending emails."
        )

    trigger = f"NEW {target_date.strftime('%m/%d')}"
    msg = EmailMessage()
    msg["From"] = gmail_address
    msg["To"] = muse_mail_address
    msg["Subject"] = trigger
    msg.set_content(trigger)

    ssl_context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl_context, timeout=30) as server:
        server.login(gmail_address, gmail_app_password)
        server.send_message(msg)

    return trigger


def _unattended_pause_handler(_message: str) -> None:
    raise TabSessionExpiredError(
        "Total Recall session expired or not signed in. "
        "Run 'python schedule_watcher.py --login' to sign in."
    )


def _interactive_pause_handler(message: str) -> None:
    print(f"\n[SIGN-IN REQUIRED] {message}")
    input("Press ENTER after Total Recall finishes loading the schedule grid...")


def _scan_dates_with_playwright(
    workdays: list[date],
    *,
    profile_dir: Path,
    sample_html: Path | None,
    headless: bool,
    login_only: bool,
) -> dict[date, list[BookedSlot]]:
    """Open Total Recall (or a sample HTML file) and extract zero-PHI booked slots."""
    from playwright.sync_api import sync_playwright

    if sample_html is not None:
        selectors = TabSelectors(start_url=sample_html.resolve().as_uri())
    else:
        selectors = DEFAULT_LIVE_SELECTORS

    pause_handler = (
        _interactive_pause_handler
        if (login_only or not headless)
        else _unattended_pause_handler
    )

    scanned: dict[date, list[BookedSlot]] = {}
    with sync_playwright() as pw:
        browser = None
        context = None
        try:
            if sample_html is not None:
                browser = pw.chromium.launch(headless=True)
                context = browser.new_context()
            else:
                profile_dir.mkdir(parents=True, exist_ok=True)
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=headless,
                )

            page = context.pages[0] if context.pages else context.new_page()
            backend = PlaywrightTabBackend(
                page,
                selectors=selectors,
                pause_handler=pause_handler,
            )

            outcome = backend.open_and_sign_in()
            if login_only:
                print(
                    f"Login verified ({outcome}). Saved session profile to {profile_dir}."
                )
                return scanned

            for workday in workdays:
                cells, _details, _raw_text, _load_ms = backend.read_day_grid(
                    workday,
                    include_details=False,
                )
                scanned[workday] = extract_booked_slots(workday, cells)
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass

    return scanned


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watch Total Recall for newly added appointments and send zero-PHI "
            "NEW MM/DD triggers to Muse Mail."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Check schedule (or sample HTML), print 'DRY RUN: Would send NEW MM/DD', "
            "and do NOT send emails or modify seen_appointments.json."
        ),
    )
    parser.add_argument(
        "--sample-html",
        type=Path,
        help="Path to a local sample schedule HTML file to inspect instead of live Total Recall.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Force live Total Recall even during --dry-run when no browser profile exists yet.",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Open headed Chromium to sign in to Total Recall and save the persistent session.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run the live browser visibly instead of headless.",
    )
    parser.add_argument(
        "--date",
        help="Override today's date (YYYY-MM-DD, defaults to local today).",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"Path to seen appointments JSON file (default: {DEFAULT_STATE_FILE.name}).",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        help="Override persistent Chromium profile directory for Total Recall cookies.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    load_env_file(SCRIPT_DIR / ".env")
    args = build_arg_parser().parse_args(argv)

    gmail_address = os.environ.get("GMAIL_ADDRESS", DEFAULT_GMAIL_ADDRESS).strip()
    gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    muse_mail_address = os.environ.get("MUSE_MAIL_ADDRESS", DEFAULT_MUSE_MAIL_ADDRESS).strip()

    env_profile = os.environ.get("TOTAL_RECALL_PROFILE_DIR", "").strip()
    profile_dir = args.profile_dir or (
        Path(env_profile) if env_profile else DEFAULT_PROFILE_DIR
    )
    if not profile_dir.is_absolute():
        profile_dir = SCRIPT_DIR / profile_dir

    state_file = args.state_file
    if not state_file.is_absolute():
        state_file = SCRIPT_DIR / state_file

    today = date.fromisoformat(args.date) if args.date else date.today()
    workdays = get_target_workdays(today, horizon_days=6)

    sample_html: Path | None = None
    if args.sample_html is not None:
        sample_html = args.sample_html
        if not sample_html.is_absolute():
            sample_html = Path.cwd() / sample_html
        if not sample_html.exists():
            print(f"ERROR: Sample HTML file not found: {sample_html}", file=sys.stderr)
            return 1
    elif args.dry_run and not args.live and not profile_dir.exists() and DEFAULT_SAMPLE_HTML.exists():
        sample_html = DEFAULT_SAMPLE_HTML
        print(
            f"[dry-run] Using {DEFAULT_SAMPLE_HTML.name} (no saved browser profile at {profile_dir})."
        )

    if args.login:
        try:
            _scan_dates_with_playwright(
                workdays,
                profile_dir=profile_dir,
                sample_html=None,
                headless=False,
                login_only=True,
            )
            return 0
        except (TabSessionExpiredError, TabSessionStalledError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if not workdays:
        print("No clinic workdays found in target 7-day window.")
        return 0

    try:
        scanned = _scan_dates_with_playwright(
            workdays,
            profile_dir=profile_dir,
            sample_html=sample_html,
            headless=not args.headed,
            login_only=False,
        )
    except (TabSessionExpiredError, TabSessionStalledError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    seen_by_date, is_first_run = load_seen_state(state_file)

    if args.dry_run:
        if is_first_run:
            print(
                "[dry-run] No seen_appointments.json found yet "
                "(a live first run records baseline without emailing). "
                "Simulating triggers against an empty baseline:"
            )
        any_new = False
        for workday in workdays:
            d_iso = workday.isoformat()
            slots = scanned.get(workday, [])
            known_ids = set(seen_by_date.get(d_iso, {}).keys())
            new_slots = [slot for slot in slots if slot.id not in known_ids]
            print(
                f"[dry-run] {d_iso} ({workday.strftime('%a')}): "
                f"{len(slots)} booked, {len(new_slots)} new"
            )
            if new_slots:
                any_new = True
                print(f"DRY RUN: Would send NEW {workday.strftime('%m/%d')}")
        if not any_new:
            print("DRY RUN: No new appointments found.")
        return 0

    if is_first_run:
        total_recorded = 0
        baseline: dict[str, dict[str, dict[str, str]]] = {}
        for workday in workdays:
            d_iso = workday.isoformat()
            slots = scanned.get(workday, [])
            baseline[d_iso] = {slot.id: slot.to_dict() for slot in slots}
            total_recorded += len(slots)
        save_seen_state(state_file, baseline, today)
        print(
            f"First run complete: recorded {total_recorded} baseline slot(s) "
            f"across {len(workdays)} workday(s) in {state_file.name}. No emails sent."
        )
        return 0

    emails_sent = 0
    had_send_error = False
    for workday in workdays:
        d_iso = workday.isoformat()
        slots = scanned.get(workday, [])
        existing_for_date = dict(seen_by_date.get(d_iso, {}))
        new_slots = [slot for slot in slots if slot.id not in existing_for_date]

        if new_slots:
            try:
                trigger = send_trigger_email(
                    workday,
                    gmail_address=gmail_address,
                    gmail_app_password=gmail_app_password,
                    muse_mail_address=muse_mail_address,
                )
            except Exception as exc:
                had_send_error = True
                print(
                    f"ERROR sending trigger for {d_iso}: {exc}",
                    file=sys.stderr,
                )
                continue
            emails_sent += 1
            print(f"Sent {trigger} ({len(new_slots)} new slot(s) on {d_iso}).")

        for slot in slots:
            existing_for_date[slot.id] = slot.to_dict()
        seen_by_date[d_iso] = existing_for_date

    save_seen_state(state_file, seen_by_date, today)
    if emails_sent == 0 and not had_send_error:
        print(f"No new appointments across {len(workdays)} workday(s).")
    return 1 if had_send_error else 0


if __name__ == "__main__":
    sys.exit(main())
