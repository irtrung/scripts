"""Batch input loader (CSV and JSON) and output writer."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .models import PatientInput, VerificationResult
from .parsers import parse_date


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in {"1", "true", "yes", "y"}


def _clean_opt_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _dict_to_patient(raw: dict[str, Any], index: int) -> PatientInput:
    # Support flexible column names from TAB exports or JSON fixtures
    norm = {str(k).strip().lower().replace(" ", "_"): v for k, v in raw.items()}

    first_name = _clean_opt_str(
        norm.get("first_name") or norm.get("firstname") or norm.get("first")
    )
    last_name = _clean_opt_str(
        norm.get("last_name") or norm.get("lastname") or norm.get("last")
    )

    # Also allow combined 'patient' = 'Last, First' if separate fields aren't provided
    if (not first_name or not last_name) and norm.get("patient"):
        parts = str(norm["patient"]).split(",", 1)
        if len(parts) == 2:
            last_name = last_name or parts[0].strip()
            first_name = first_name or parts[1].strip()

    dob_raw = norm.get("dob") or norm.get("date_of_birth") or norm.get("birth_date")
    dob = parse_date(str(dob_raw)) if dob_raw is not None else None

    if not first_name or not last_name or dob is None:
        raise ValueError(
            f"Patient record #{index + 1} missing required first_name, last_name, or dob: {raw!r}"
        )

    member_id = _clean_opt_str(
        norm.get("member_id") or norm.get("memberid") or norm.get("id")
    )
    tab_insurer = _clean_opt_str(
        norm.get("tab_insurer") or norm.get("insurer") or norm.get("insurance")
    )
    is_returning = _parse_bool(
        norm.get("is_returning_patient") or norm.get("returning")
    )
    existing_tab_status = _clean_opt_str(
        norm.get("existing_tab_status") or norm.get("tab_status")
    )
    existing_note = _clean_opt_str(
        norm.get("existing_note") or norm.get("current_note")
    )
    initials_override = _clean_opt_str(norm.get("initials"))
    appointment_date = _clean_opt_str(norm.get("appointment_date"))
    appointment_time = _clean_opt_str(norm.get("appointment_time"))

    return PatientInput(
        first_name=first_name,
        last_name=last_name,
        dob=dob,
        member_id=member_id,
        tab_insurer=tab_insurer,
        is_returning_patient=is_returning,
        existing_tab_status=existing_tab_status,
        existing_note=existing_note,
        initials_override=initials_override,
        appointment_date=appointment_date,
        appointment_time=appointment_time,
    )


def load_patients(path: str | Path) -> list[PatientInput]:
    """Load patient inputs from either a .json or .csv file."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Input file not found: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix == ".json":
        payload = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "patients" in payload:
            rows = payload["patients"]
        elif isinstance(payload, list):
            rows = payload
        else:
            raise ValueError("JSON input must be a list of patient objects or {'patients': [...]}")
        return [_dict_to_patient(r, i) for i, r in enumerate(rows)]

    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            return [_dict_to_patient(row, i) for i, row in enumerate(reader)]

    raise ValueError(f"Unsupported input file extension {suffix!r}; use .json or .csv")


def write_results_json(results: list[VerificationResult], path: str | Path) -> None:
    """Write patient verification records as JSON matching §4.1."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = [r.to_dict() for r in results]
    out_path.write_text(json.dumps(serialized, indent=2) + "\n", encoding="utf-8")
