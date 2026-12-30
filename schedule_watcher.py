#!/usr/bin/env python3
"""Lightweight Playwright watcher for Total Recall (TAB) new-appointment triggers.

Scans every calendar day from today through today + 6 days (so occasional Tue/Wed/Sun
clinic days with booked patients are covered automatically), detects newly added
appointments against ``seen_appointments.json``, and sends a zero-PHI Gmail SMTP
trigger (``NEW MM/DD``) to Muse Mail while pulling VCP as needed.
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
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
WORK_SCHEDULE_ROOT = SCRIPT_DIR / "WorkSchedule"
ASSIGNMENT_ROOT = SCRIPT_DIR / "Assignment"
EYEMED_ROOT = SCRIPT_DIR / "Eyemed"
if str(WORK_SCHEDULE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORK_SCHEDULE_ROOT))
if str(ASSIGNMENT_ROOT) not in sys.path:
    sys.path.insert(0, str(ASSIGNMENT_ROOT))
if str(EYEMED_ROOT) not in sys.path:
    sys.path.insert(0, str(EYEMED_ROOT))

from work_schedule.classifier import is_work_day  # noqa: E402
from work_schedule.models import AppointmentDetail, GridCell  # noqa: E402
from work_schedule.runner import (  # noqa: E402
    PlaywrightTabBackend,
    TabSessionExpiredError,
    TabSessionStalledError,
)
from work_schedule.selectors import DEFAULT_LIVE_SELECTORS, TabSelectors  # noqa: E402

from assignment_verifier.models import PatientInput  # noqa: E402
from assignment_verifier.parsers import (  # noqa: E402
    check_already_verified_state,
    classify_carrier,
    parse_date,
)

from eyemed_verifier.models import PatientInput as EyeMedPatientInput  # noqa: E402
from eyemed_verifier.parsers import (  # noqa: E402
    classify_tab_insurer,
    is_already_verified,
)

CARRIER_KEYWORD_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\banthem\b|\bblue\s+view\b", "Anthem Blue View Vision"),
    (r"\bfep\b", "FEP Blue"),
    (r"\beyemed\b|\beye\s+med\b|\bem\b", "EyeMed"),
    (r"\bcigna\b", "Cigna"),
    (r"\baetna\b", "Aetna"),
    (r"\bhumana\b", "Humana Vision"),
    (r"\bbcbs\b|\bblue\s*cross\b|\bblue\s*shield\b", "BCBS"),
    (r"\bspectera\b|\buhc\b|\bunited\s*health", "SPECTERA"),
    (r"\bsuperior\b", "Superior Vision"),
    (r"\bdavis\b", "Davis Vision"),
    (r"\bmetlife\b|\bmet\s*life\b", "MetLife"),
    (r"\bvsp\b", "VSP"),
)


DEFAULT_STATE_FILE = SCRIPT_DIR / "seen_appointments.json"
DEFAULT_SAMPLE_HTML = SCRIPT_DIR / "sample_schedule.html"
DEFAULT_PROFILE_DIR = SCRIPT_DIR / "browser_profile"
DEFAULT_STORAGE_STATE_FILE = SCRIPT_DIR / "playwright_state.json"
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
    """Return every calendar day from ``today`` through ``today + horizon_days``."""
    return [today + timedelta(days=offset) for offset in range(horizon_days + 1)]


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


def _restore_session_cookies(context: Any, storage_state_file: Path) -> int:
    """Restore saved Playwright session cookies into ``context`` if present."""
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

    context.add_cookies(cookies)
    return len(cookies)


def _save_storage_state(context: Any, storage_state_file: Path) -> None:
    """Atomically persist Playwright cookies/storage state to ``storage_state_file``."""
    storage_state_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{storage_state_file.name}.",
        suffix=".tmp",
        dir=str(storage_state_file.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        context.storage_state(path=str(tmp_path))
        os.replace(tmp_path, storage_state_file)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


_EXAM_TYPE_PART = r"(?:NP|EP|CL|CK|FU|F/U|RC|R/C|OV|DV|MED)"
_EXAM_TYPE_COMBO = rf"{_EXAM_TYPE_PART}(?:\s*[/\-]\s*{_EXAM_TYPE_PART})*"
_LEADING_EXAM_TYPE_RE = re.compile(
    rf"^\s*(?:\(\s*{_EXAM_TYPE_COMBO}\s*\)|{_EXAM_TYPE_COMBO})\s*(?:[-:/]+\s*|\s+)",
    re.IGNORECASE,
)
_TRAILING_EXAM_TYPE_RE = re.compile(
    rf"(?:\s+[-:/]+\s*|\s+)(?:\(\s*{_EXAM_TYPE_COMBO}\s*\)|{_EXAM_TYPE_COMBO})\s*$",
    re.IGNORECASE,
)


def _strip_exam_type_markers(raw_name: str | None) -> str:
    """Strip leading or trailing TAB exam-type prefixes/suffixes (NP, EP, CL, CK, etc.) from a patient name."""
    cleaned = " ".join((raw_name or "").strip().split())
    if not cleaned:
        return ""
    while True:
        updated = _LEADING_EXAM_TYPE_RE.sub("", cleaned)
        updated = _TRAILING_EXAM_TYPE_RE.sub("", updated)
        updated = updated.strip(" -:/")
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _split_person_name(raw_name: str | None) -> tuple[str, str]:
    """Split 'Last, First' or 'First Last' into (first_name, last_name), stripping exam-type tokens."""
    cleaned = _strip_exam_type_markers(raw_name)
    if not cleaned:
        return "", ""
    if "," in cleaned:
        last_part, first_part = cleaned.split(",", 1)
        return _strip_exam_type_markers(first_part), _strip_exam_type_markers(last_part)
    tokens = cleaned.split(" ")
    if len(tokens) == 1:
        return tokens[0], ""
    return " ".join(tokens[:-1]), tokens[-1]


def _infer_carrier_from_text(*texts: str | None) -> str:
    """Infer carrier name from TAB insurance/notes text when insurance_plan is empty."""
    for raw in texts:
        text = (raw or "").strip()
        if not text:
            continue
        for pat, label in CARRIER_KEYWORD_PATTERNS:
            if re.search(pat, text, re.IGNORECASE):
                return label
    return ""


def build_assignment_patient_from_detail(
    workday: date,
    cell: GridCell,
    detail: AppointmentDetail,
    *,
    ins_status: str | None = None,
    first_name_override: str | None = None,
    last_name_override: str | None = None,
    will_use_insurance: str | None = None,
) -> dict[str, Any]:
    """Convert a TAB Update Appointment detail into an Assignment verifier JSON dict."""
    ov_first = _strip_exam_type_markers(first_name_override)
    ov_last = _strip_exam_type_markers(last_name_override)
    if ov_first and ov_last:
        first_name, last_name = ov_first, ov_last
    else:
        raw_patient = (detail.patient_name or cell.patient_name or "").strip()
        first_name, last_name = _split_person_name(raw_patient)

    primary_ins = (detail.insurance_plan or "").strip() or None
    carrier = primary_ins or _infer_carrier_from_text(detail.symptoms, detail.patient_notes)

    sub_first: str | None = None
    sub_last: str | None = None
    if detail.insurance_subscriber and detail.insurance_subscriber.strip():
        sf, sl = _split_person_name(detail.insurance_subscriber)
        if sf and sl and (
            sf.strip().lower() != first_name.lower() or sl.strip().lower() != last_name.lower()
        ):
            sub_first, sub_last = sf, sl

    return {
        "first_name": first_name,
        "last_name": last_name,
        "dob": detail.dob.isoformat() if detail.dob else "",
        "carrier": carrier,
        "primary_insurance_name": primary_ins,
        "appointment_date": workday.isoformat(),
        "appointment_time": cell.time_label.strip(),
        "member_id": (detail.insurance_member_id or "").strip() or None,
        "subscriber_first_name": sub_first,
        "subscriber_last_name": sub_last,
        "symptoms": detail.symptoms or "",
        "patient_notes": detail.patient_notes or "",
        "existing_tab_status": (ins_status or "").strip() or None,
        "existing_note": (detail.patient_notes or "").strip() or None,
        "will_use_insurance": (will_use_insurance or "").strip() or None,
    }


def filter_vcp_eligible_patients(raw_patients: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only unverified patients routed to VCP with valid name + DOB."""
    eligible: list[dict[str, Any]] = []
    for rec in raw_patients:
        fn = str(rec.get("first_name") or "").strip()
        ln = str(rec.get("last_name") or "").strip()
        dob_raw = str(rec.get("dob") or "").strip()
        dob_parsed = parse_date(dob_raw) if dob_raw else None
        if not fn or not ln or dob_parsed is None:
            continue

        carrier = str(rec.get("carrier") or "").strip()
        primary_ins = rec.get("primary_insurance_name")
        if not carrier and not primary_ins:
            using_ins = str(rec.get("will_use_insurance") or "").strip().lower() in {
                "yes",
                "y",
                "true",
                "1",
            }
            missing_id = not str(rec.get("member_id") or "").strip()
            if using_ins and missing_id:
                rec = dict(rec)
                rec["carrier"] = "VSP"
                carrier = "VSP"
            else:
                continue

        routing = classify_carrier(carrier, str(primary_ins) if primary_ins else None)
        if routing.route != "vcp":
            continue

        pat_obj = PatientInput(
            first_name=fn,
            last_name=ln,
            dob=dob_parsed,
            carrier=carrier or str(primary_ins or ""),
            primary_insurance_name=str(primary_ins) if primary_ins else None,
            existing_tab_status=rec.get("existing_tab_status"),
            existing_note=rec.get("existing_note"),
        )
        skip_verified, _reason = check_already_verified_state(pat_obj)
        if skip_verified:
            continue

        eligible.append(rec)
    return eligible


def filter_eyemed_eligible_patients(raw_patients: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only unverified patients routed to EyeMed (incl. Aetna/Cigna/blank check-first) with valid name + DOB."""
    eligible: list[dict[str, Any]] = []
    allowed_routes = {"eyemed", "aetna_check_eyemed_first", "cigna_check_eyemed_first"}
    for rec in raw_patients:
        fn = str(rec.get("first_name") or "").strip()
        ln = str(rec.get("last_name") or "").strip()
        dob_raw = str(rec.get("dob") or "").strip()
        dob_parsed = parse_date(dob_raw) if dob_raw else None
        if not fn or not ln or dob_parsed is None:
            continue

        tab_insurer = (
            str(rec.get("tab_insurer") or rec.get("primary_insurance_name") or rec.get("carrier") or "").strip()
            or None
        )
        route = classify_tab_insurer(tab_insurer)
        if route not in allowed_routes:
            continue

        member_id = str(rec.get("member_id") or "").strip() or None
        existing_status = str(rec.get("existing_tab_status") or "").strip() or None
        existing_note = str(rec.get("existing_note") or "").strip() or None

        em_pat = EyeMedPatientInput(
            first_name=fn,
            last_name=ln,
            dob=dob_parsed,
            member_id=member_id,
            tab_insurer=tab_insurer,
            existing_tab_status=existing_status,
            existing_note=existing_note,
        )
        if is_already_verified(em_pat):
            continue

        eligible.append(
            {
                "first_name": fn,
                "last_name": ln,
                "dob": dob_parsed.isoformat(),
                "member_id": member_id,
                "tab_insurer": tab_insurer,
                "existing_tab_status": existing_status,
                "existing_note": existing_note,
                "appointment_date": rec.get("appointment_date"),
                "appointment_time": rec.get("appointment_time"),
            }
        )
    return eligible


def launch_background_eyemed_verifier(
    eyemed_patients: list[dict[str, Any]],
    *,
    dry_run: bool = False,
    eyemed_root: Path | None = None,
    write_tab_notes: bool = True,
) -> Path | None:
    """Write a git-ignored EyeMed batch JSON and launch headless verify_eyemed.py detached."""
    if not eyemed_patients:
        return None
    if dry_run:
        mode = " + TAB note write" if write_tab_notes else " (read-only)"
        print(
            f"DRY RUN: Would trigger EyeMed{mode} for {len(eyemed_patients)} new EyeMed-eligible patient(s)."
        )
        return None

    root = eyemed_root or EYEMED_ROOT
    inputs_dir = root / "inputs"
    runs_dir = root / "runs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    batch_path = inputs_dir / f"watcher_{ts}.json"
    out_path = runs_dir / f"results_watcher_{ts}.json"
    run_log_path = runs_dir / f"run_watcher_{ts}.jsonl"
    log_path = runs_dir / f"watcher_eyemed_{ts}.log"

    batch_path.write_text(json.dumps(eyemed_patients, indent=2), encoding="utf-8")

    cmd = [
        sys.executable,
        str(root / "verify_eyemed.py"),
        "--input",
        str(batch_path),
        "--headless",
        "--output",
        str(out_path),
        "--log-file",
        str(run_log_path),
    ]
    if write_tab_notes:
        cmd.append("--write-tab-notes")

    sub_env = os.environ.copy()
    sub_env.setdefault("EYEMED_OPERATOR_GREETING", "Welcome")

    popen_kwargs: dict[str, Any] = {
        "cwd": str(root),
        "stdin": subprocess.DEVNULL,
        "env": sub_env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_path, "ab") as log_handle:
        popen_kwargs["stdout"] = log_handle
        popen_kwargs["stderr"] = subprocess.STDOUT
        subprocess.Popen(cmd, **popen_kwargs)

    print(
        f"Triggered background EyeMed verification for {len(eyemed_patients)} patient(s) "
        f"-> {batch_path.name} (results: {out_path.name}, log: {log_path.name})."
    )
    return batch_path


def launch_background_vcp_verifier(
    vcp_patients: list[dict[str, Any]],
    *,
    dry_run: bool = False,
    assignment_root: Path | None = None,
    notify_muse: bool = True,
    write_tab_notes: bool = True,
) -> Path | None:
    """Write a git-ignored Assignment batch JSON and launch headless verify_assignment.py detached."""
    if not vcp_patients:
        return None
    if dry_run:
        print(
            f"DRY RUN: Would trigger VCP for {len(vcp_patients)} new VCP-eligible patient(s)."
        )
        return None

    root = assignment_root or ASSIGNMENT_ROOT
    inputs_dir = root / "inputs"
    runs_dir = root / "runs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    batch_path = inputs_dir / f"watcher_{ts}.json"
    log_path = runs_dir / f"watcher_vcp_{ts}.log"
    state_path = runs_dir / "state.json"

    batch_path.write_text(json.dumps(vcp_patients, indent=2), encoding="utf-8")

    cmd = [
        sys.executable,
        str(root / "verify_assignment.py"),
        "--input",
        str(batch_path),
        "--headless",
        "--ephemeral",
        "--state-file",
        str(state_path),
        "--poll-interval",
        "120",
        "--poll-timeout",
        "14400",
    ]
    if write_tab_notes:
        cmd.append("--write-tab-notes")
    if notify_muse:
        cmd.append("--notify-muse-on-complete")

    popen_kwargs: dict[str, Any] = {
        "cwd": str(root),
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_path, "ab") as log_handle:
        popen_kwargs["stdout"] = log_handle
        popen_kwargs["stderr"] = subprocess.STDOUT
        subprocess.Popen(cmd, **popen_kwargs)

    print(
        f"Triggered background VCP verification for {len(vcp_patients)} patient(s) "
        f"-> {batch_path.name} (log: {log_path.name})."
    )
    return batch_path


def _read_new_appointment_detail(
    backend: PlaywrightTabBackend,
    workday: date,
    cell: GridCell,
) -> tuple[AppointmentDetail | None, str | None, str | None, str | None, str | None]:
    """Open one newly booked appointment detail page and return (detail, ins_status, form_first, form_last, will_use_ins)."""
    detail_url = cell.detail_url
    patient_name = cell.patient_name or ""
    if not detail_url:
        return None, None, None, None, None
    page = backend.page
    prev_url = page.url
    try:
        if detail_url.startswith("javascript:"):
            backend._navigate_to_date(workday)
            link = page.locator(f'a[href="{detail_url}"]').first
            if link.count() == 0:
                return None, None, None, None, None
            link.click()
        else:
            page.goto(detail_url, wait_until="domcontentloaded", timeout=backend.grid_timeout_ms)

        page.locator(backend.selectors.detail_container_selector).first.wait_for(
            state="visible", timeout=backend.grid_timeout_ms
        )
        detail = backend._extract_detail_fields_from_current_page(patient_name)

        def _input_val(sel: str) -> str | None:
            loc = page.locator(sel).first
            if loc.count() == 0:
                return None
            try:
                return (loc.input_value() or "").strip() or None
            except Exception:
                return None

        form_first = _input_val("input[name='firstName']")
        form_last = _input_val("input[name='lastName']")
        if not (form_first and form_last):
            form_full = _input_val("input[name='patientName']")
            if form_full:
                ff, fl = _split_person_name(form_full)
                form_first = form_first or ff or None
                form_last = form_last or fl or None

        ins_status = _input_val("select[name='insStatus']")
        will_use_ins = _input_val("select[name='cashPatient']")
        return detail, ins_status, form_first, form_last, will_use_ins
    finally:
        try:
            navigated_back = False
            if backend.selectors.detail_back_to_grid_selector:
                back = page.locator(backend.selectors.detail_back_to_grid_selector).first
                if back.count() > 0 and back.is_visible():
                    back.click()
                    backend._wait_for_grid_ready(retries=1)
                    navigated_back = True
            if not navigated_back and not detail_url.startswith("javascript:"):
                page.goto(prev_url, wait_until="domcontentloaded", timeout=backend.grid_timeout_ms)
                backend._wait_for_grid_ready(retries=1)
            elif not navigated_back:
                backend.escape_to_home()
        except Exception:
            backend.escape_to_home()


def _scan_dates_with_playwright(
    workdays: list[date],
    *,
    profile_dir: Path,
    storage_state_file: Path | None = None,
    sample_html: Path | None,
    headless: bool,
    login_only: bool,
    known_ids_by_date: dict[str, set[str]] | None = None,
    fetch_new_details: bool = False,
) -> tuple[dict[date, list[BookedSlot]], list[dict[str, Any]]]:
    """Open Total Recall (or a sample HTML file) and extract zero-PHI booked slots + optional new-patient details."""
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
    new_patient_records: list[dict[str, Any]] = []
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
                if (
                    not login_only
                    and storage_state_file is not None
                    and storage_state_file.exists()
                ):
                    _restore_session_cookies(context, storage_state_file)

            page = context.pages[0] if context.pages else context.new_page()
            backend = PlaywrightTabBackend(
                page,
                selectors=selectors,
                pause_handler=pause_handler,
            )

            outcome = backend.open_and_sign_in()
            if login_only:
                if storage_state_file is not None:
                    _save_storage_state(context, storage_state_file)
                    print(
                        f"Login verified ({outcome}). Saved session profile to {profile_dir} "
                        f"and session state to {storage_state_file}."
                    )
                else:
                    print(
                        f"Login verified ({outcome}). Saved session profile to {profile_dir}."
                    )
                return scanned, new_patient_records

            for workday in workdays:
                cells, _details, _raw_text, _load_ms = backend.read_day_grid(
                    workday,
                    include_details=False,
                )
                day_slots = extract_booked_slots(workday, cells)
                scanned[workday] = day_slots

                if fetch_new_details and known_ids_by_date is not None and sample_html is None:
                    d_iso = workday.isoformat()
                    known_ids = known_ids_by_date.get(d_iso, set())
                    new_ids = {slot.id for slot in day_slots if slot.id not in known_ids}
                    if new_ids:
                        cell_by_id: dict[str, GridCell] = {}
                        for cell in cells:
                            if cell.column not in {"exam", "check"} or not cell.detail_url:
                                continue
                            if cell.appointment_id and cell.appointment_id.startswith("a:"):
                                cid = str(cell.appointment_id)
                            else:
                                raw_sig = f"{d_iso}|{cell.time_label}|{cell.column}|{cell.raw_text}"
                                cid = f"slot:{hashlib.sha256(raw_sig.encode('utf-8')).hexdigest()[:16]}"
                            cell_by_id.setdefault(cid, cell)
                        for slot_id in sorted(new_ids):
                            target_cell = cell_by_id.get(slot_id)
                            if target_cell is None or not target_cell.detail_url:
                                continue
                            try:
                                detail, ins_status, form_first, form_last, will_use_ins = _read_new_appointment_detail(
                                    backend, workday, target_cell
                                )
                                if detail is not None:
                                    new_patient_records.append(
                                        build_assignment_patient_from_detail(
                                            workday,
                                            target_cell,
                                            detail,
                                            ins_status=ins_status,
                                            first_name_override=form_first,
                                            last_name_override=form_last,
                                            will_use_insurance=will_use_ins,
                                        )
                                    )
                            except Exception as exc:
                                print(
                                    f"WARNING: Detail read failed for new slot on {d_iso}: {exc}",
                                    file=sys.stderr,
                                )
                                backend.escape_to_home()

            if sample_html is None and storage_state_file is not None:
                _save_storage_state(context, storage_state_file)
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

    return scanned, new_patient_records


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
    parser.add_argument(
        "--storage-state-file",
        type=Path,
        help=(
            "Override Playwright storage state JSON file for Total Recall session cookies "
            f"(default: {DEFAULT_STORAGE_STATE_FILE.name})."
        ),
    )
    parser.add_argument(
        "--no-pull-vcp",
        action="store_true",
        help="Disable automatic background VCP verification when new VCP-eligible appointments are detected.",
    )
    parser.add_argument(
        "--no-pull-eyemed",
        action="store_true",
        help="Disable automatic background EyeMed verification when new EyeMed-eligible appointments are detected.",
    )
    parser.add_argument(
        "--no-write-tab-notes",
        action="store_true",
        help="Run EyeMed verification read-only without invoking TabNotes to write notes into TAB.",
    )
    parser.add_argument(
        "--pause-muse",
        "--no-email",
        dest="pause_muse",
        action="store_true",
        help="Skip sending NEW MM/DD emails to Muse Mail (and VCP completion emails) while still running background verifiers.",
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

    env_storage_state = os.environ.get("TOTAL_RECALL_STORAGE_STATE_FILE", "").strip()
    storage_state_file = args.storage_state_file or (
        Path(env_storage_state) if env_storage_state else DEFAULT_STORAGE_STATE_FILE
    )
    if not storage_state_file.is_absolute():
        storage_state_file = SCRIPT_DIR / storage_state_file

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
    elif (
        args.dry_run
        and not args.live
        and not profile_dir.exists()
        and not storage_state_file.exists()
        and DEFAULT_SAMPLE_HTML.exists()
    ):
        sample_html = DEFAULT_SAMPLE_HTML
        print(
            f"[dry-run] Using {DEFAULT_SAMPLE_HTML.name} (no saved browser profile at {profile_dir})."
        )

    if args.login:
        try:
            _scan_dates_with_playwright(
                workdays,
                profile_dir=profile_dir,
                storage_state_file=storage_state_file,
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

    env_pull_vcp = os.environ.get("SCHEDULE_WATCHER_PULL_VCP", "1").strip().lower()
    pull_vcp = (not args.no_pull_vcp) and env_pull_vcp not in {"0", "false", "no", "off"}

    env_pull_eyemed = os.environ.get("SCHEDULE_WATCHER_PULL_EYEMED", "1").strip().lower()
    pull_eyemed = (not args.no_pull_eyemed) and env_pull_eyemed not in {"0", "false", "no", "off"}

    env_write_tab = os.environ.get("SCHEDULE_WATCHER_WRITE_TAB_NOTES", "1").strip().lower()
    write_tab_notes = (not args.no_write_tab_notes) and env_write_tab not in {"0", "false", "no", "off"}

    env_send_email = os.environ.get("SCHEDULE_WATCHER_SEND_EMAIL", "1").strip().lower()
    send_email = (not args.pause_muse) and env_send_email not in {"0", "false", "no", "off"}

    seen_by_date, is_first_run = load_seen_state(state_file)
    known_ids_by_date = {
        d_iso: set(slot_map.keys()) for d_iso, slot_map in seen_by_date.items()
    }

    try:
        scanned, new_patient_records = _scan_dates_with_playwright(
            workdays,
            profile_dir=profile_dir,
            storage_state_file=storage_state_file,
            sample_html=sample_html,
            headless=not args.headed,
            login_only=False,
            known_ids_by_date=known_ids_by_date,
            fetch_new_details=(pull_vcp or pull_eyemed) and not is_first_run,
        )
    except (TabSessionExpiredError, TabSessionStalledError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    vcp_candidates = filter_vcp_eligible_patients(new_patient_records) if pull_vcp else []
    eyemed_candidates = filter_eyemed_eligible_patients(new_patient_records) if pull_eyemed else []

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
                if send_email:
                    print(f"DRY RUN: Would send NEW {workday.strftime('%m/%d')}")
                else:
                    print(f"DRY RUN: Muse Mail paused — would skip NEW {workday.strftime('%m/%d')}")
        if pull_vcp and vcp_candidates:
            launch_background_vcp_verifier(
                vcp_candidates,
                dry_run=True,
                notify_muse=send_email,
                write_tab_notes=write_tab_notes,
            )
        elif pull_vcp and any_new and not is_first_run and sample_html is None:
            print("DRY RUN: No new VCP-eligible patients found.")
        if pull_eyemed and eyemed_candidates:
            launch_background_eyemed_verifier(
                eyemed_candidates, dry_run=True, write_tab_notes=write_tab_notes
            )
        elif pull_eyemed and any_new and not is_first_run and sample_html is None:
            print("DRY RUN: No new EyeMed-eligible patients found.")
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
            if not send_email:
                print(
                    f"Muse Mail paused: skipping NEW {workday.strftime('%m/%d')} "
                    f"({len(new_slots)} new slot(s) on {d_iso})."
                )
            else:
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
    if pull_vcp and vcp_candidates:
        try:
            launch_background_vcp_verifier(
                vcp_candidates,
                dry_run=False,
                notify_muse=send_email,
                write_tab_notes=write_tab_notes,
            )
        except Exception as exc:
            print(
                f"ERROR launching background VCP verification: {exc}",
                file=sys.stderr,
            )
    if pull_eyemed and eyemed_candidates:
        try:
            launch_background_eyemed_verifier(
                eyemed_candidates, dry_run=False, write_tab_notes=write_tab_notes
            )
        except Exception as exc:
            print(
                f"ERROR launching background EyeMed verification: {exc}",
                file=sys.stderr,
            )
    if emails_sent == 0 and not had_send_error:
        print(f"No new appointments across {len(workdays)} workday(s).")
    return 1 if had_send_error else 0


if __name__ == "__main__":
    sys.exit(main())
