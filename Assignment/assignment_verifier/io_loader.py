"""Batch input loader (CSV and JSON), cross-run state store, and output writers."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .models import PatientInput, VerificationResult
from .parsers import parse_date


def _parse_opt_bool(val: Any) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if not s:
        return None
    if s in {"1", "true", "yes", "y"}:
        return True
    if s in {"0", "false", "no", "n"}:
        return False
    return None


def _clean_opt_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _dict_to_patient(raw: dict[str, Any], index: int) -> PatientInput:
    """Convert a flexible CSV/JSON row from TAB export or fixture into `PatientInput`."""
    norm = {str(k).strip().lower().replace(" ", "_"): v for k, v in raw.items()}

    first_name = _clean_opt_str(
        norm.get("first_name") or norm.get("firstname") or norm.get("first")
    )
    last_name = _clean_opt_str(
        norm.get("last_name") or norm.get("lastname") or norm.get("last")
    )

    if (not first_name or not last_name) and norm.get("patient"):
        parts = str(norm["patient"]).split(",", 1)
        if len(parts) == 2:
            last_name = last_name or parts[0].strip()
            first_name = first_name or parts[1].strip()

    dob_raw = norm.get("dob") or norm.get("date_of_birth") or norm.get("birth_date")
    dob = parse_date(str(dob_raw)) if dob_raw is not None and str(dob_raw).strip() else None

    if not first_name or not last_name or dob is None:
        raise ValueError(
            f"Patient record #{index + 1} missing required first_name, last_name, or dob: {raw!r}"
        )

    appt_raw = (
        norm.get("appointment_date")
        or norm.get("date_of_service")
        or norm.get("dos")
    )
    appt_date = (
        parse_date(str(appt_raw))
        if appt_raw is not None and str(appt_raw).strip()
        else None
    )

    sub_dob_raw = norm.get("subscriber_dob") or norm.get("primary_dob")
    sub_dob = (
        parse_date(str(sub_dob_raw))
        if sub_dob_raw is not None and str(sub_dob_raw).strip()
        else None
    )

    sub_first = _clean_opt_str(
        norm.get("subscriber_first_name") or norm.get("primary_first_name")
    )
    sub_last = _clean_opt_str(
        norm.get("subscriber_last_name") or norm.get("primary_last_name")
    )
    if (not sub_first or not sub_last) and norm.get("subscriber"):
        sub_str = str(norm["subscriber"]).strip()
        if sub_str and sub_str.lower() != "self":
            if "," in sub_str:
                sl, sf = sub_str.split(",", 1)
                sub_last = sub_last or sl.strip()
                sub_first = sub_first or sf.strip()
            else:
                toks = sub_str.split()
                if len(toks) >= 2:
                    sub_first = sub_first or " ".join(toks[:-1])
                    sub_last = sub_last or toks[-1]

    carrier = _clean_opt_str(
        norm.get("carrier") or norm.get("tab_insurer") or norm.get("insurer")
    )
    primary_ins = _clean_opt_str(
        norm.get("primary_insurance_name") or norm.get("insurance") or norm.get("primary_insurance")
    )

    return PatientInput(
        first_name=first_name,
        last_name=last_name,
        dob=dob,
        carrier=carrier,
        appointment_date=appt_date,
        member_id=_clean_opt_str(
            norm.get("member_id") or norm.get("member_number") or norm.get("memberid") or norm.get("id")
        ),
        ssn_last4=_clean_opt_str(norm.get("ssn_last4") or norm.get("last4") or norm.get("ssn_last_4")),
        subscriber_ssn_last4=_clean_opt_str(
            norm.get("subscriber_ssn_last4") or norm.get("primary_ssn_last4")
        ),
        primary_insurance_name=primary_ins,
        group_number=_clean_opt_str(norm.get("group_number") or norm.get("group")),
        patient_notes=_clean_opt_str(norm.get("patient_notes")),
        symptoms=_clean_opt_str(norm.get("symptoms")),
        prior_appointment_notes=_clean_opt_str(
            norm.get("prior_appointment_notes")
            or norm.get("history_notes")
            or norm.get("prior_appointments")
        ),
        subscriber_first_name=sub_first,
        subscriber_last_name=sub_last,
        subscriber_dob=sub_dob,
        subscriber_employer=_clean_opt_str(
            norm.get("subscriber_employer") or norm.get("employer")
        ),
        existing_tab_status=_clean_opt_str(
            norm.get("existing_tab_status") or norm.get("tab_status")
        ),
        existing_note=_clean_opt_str(
            norm.get("existing_note") or norm.get("current_note")
        ),
        previous_run_status=_clean_opt_str(norm.get("previous_run_status")),
        tab_changed_since_last_check=_parse_opt_bool(norm.get("tab_changed_since_last_check")),
        previous_tab_fingerprint=_clean_opt_str(norm.get("previous_tab_fingerprint")),
        pending_submission_id=_clean_opt_str(norm.get("pending_submission_id")),
        pending_submitted_at=_clean_opt_str(norm.get("pending_submitted_at")),
        pending_date_span=_clean_opt_str(norm.get("pending_date_span")),
        initials_override=_clean_opt_str(norm.get("initials")),
    )


def load_patients(path: str | Path) -> list[PatientInput]:
    """Load patient inputs from either a `.json` or `.csv` file."""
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


def write_filing_extract(results: list[VerificationResult], path: str | Path) -> None:
    """Write slim one-line-per-patient filing extract (§4.1 & §4.4 Example 2)."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r.filing_line for r in results if r.filing_line]
    out_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


class RunStateStore:
    """Local state persistence for pending VCP submissions (§2.4/§3.3) & not-found fingerprints (§3.8).

    Stored in git-ignored `runs/state.json` (never committed). Keys use a SHA-256 patient key so
    no plain PHI has to be indexed when matching across runs.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self.records: dict[str, dict[str, Any]] = {}
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.records = data
            except Exception:
                self.records = {}

    @staticmethod
    def patient_key(patient: PatientInput) -> str:
        import hashlib

        raw = f"{patient.last_name.strip().lower()}|{patient.first_name.strip().lower()}|{patient.dob_iso}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def hydrate_patient(self, patient: PatientInput) -> None:
        rec = self.records.get(self.patient_key(patient))
        if not rec:
            return
        if not patient.pending_submission_id and rec.get("status") == "pending":
            patient.pending_submission_id = rec.get("submission_id")
            patient.pending_submitted_at = rec.get("submitted_at")
            patient.pending_date_span = rec.get("date_span")
        if not patient.previous_run_status and rec.get("status") == "not_found":
            patient.previous_run_status = "not_found"
            patient.previous_tab_fingerprint = rec.get("tab_fingerprint")

    def update_from_result(self, patient: PatientInput, result: VerificationResult) -> None:
        key = self.patient_key(patient)
        if result.status == "pending" and result.vcp_submission:
            self.records[key] = {
                "status": "pending",
                "submission_id": result.vcp_submission.submission_id,
                "submitted_at": result.vcp_submission.submitted_at,
                "date_span": result.vcp_submission.date_span,
                "tab_fingerprint": patient.compute_tab_fingerprint(),
            }
        elif result.status == "not_found":
            self.records[key] = {
                "status": "not_found",
                "tab_fingerprint": patient.compute_tab_fingerprint(),
            }
        else:
            self.records.pop(key, None)

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.records, indent=2) + "\n", encoding="utf-8")
