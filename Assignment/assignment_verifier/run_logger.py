"""Structured JSONL run logger per §5."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import VerificationResult
from .selectors import ASSIGNMENT_GROUP_LOOKUP_URL


@dataclass(slots=True)
class PatientRunLogEntry:
    """Per-patient structured audit entry (§5)."""

    timestamp_utc: str
    patient: str
    carrier: str
    search_inputs: dict[str, Any]
    submission_id: str | None
    submitted_at: str | None
    status_transitions: list[dict[str, str]]
    occupational_plans_ignored: list[str]
    eyefinity_fallback_used: bool
    result: VerificationResult
    elapsed_ms: int
    line_length_warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "timestamp_utc": self.timestamp_utc,
            "patient": self.patient,
            "carrier": self.carrier,
            "search_inputs": self.search_inputs,
            "submission_id": self.submission_id,
            "submitted_at": self.submitted_at,
            "status_transitions": self.status_transitions,
            "occupational_plans_ignored": self.occupational_plans_ignored,
            "eyefinity_fallback_used": self.eyefinity_fallback_used,
            "status": self.result.status,
            "tab_status": self.result.tab_status,
            "appointment_note": self.result.appointment_note,
            "notes_column_note": self.result.notes_column_note,
            "filing_extract": self.result.filing_line,
            "flags": self.result.flags,
            "elapsed_ms": self.elapsed_ms,
            "line_length_warnings": self.line_length_warnings,
            "detail_values_captured": [
                p.to_dict(do_not_file=self.result.do_not_file) for p in self.result.plans
            ],
        }
        if "assignment_lookup_needed" in self.result.flags:
            payload["assignment_group_lookup_aid"] = {
                "url": ASSIGNMENT_GROUP_LOOKUP_URL,
                "group_names_to_search": [p.plan_name for p in self.result.plans],
            }
        if self.result.raw_portal_text:
            payload["raw_vcp_result_text"] = self.result.raw_portal_text
        return payload


class RunLogger:
    """Appends structured per-patient and session events to a JSONL file in `runs/` (§5)."""

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.entries: list[PatientRunLogEntry] = []
        self.session_events: list[dict[str, Any]] = []
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log_session_event(self, event_type: str, **details: Any) -> None:
        record = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "record_type": "session_event",
            "event_type": event_type,
            **details,
        }
        self.session_events.append(record)
        self._append_jsonl(record)

    def log_patient(self, entry: PatientRunLogEntry) -> None:
        if entry.result.appointment_note:
            for idx, line in enumerate(entry.result.appointment_note.splitlines(), start=1):
                if len(line) > 100:
                    entry.line_length_warnings.append(
                        f"Line {idx} is {len(line)} chars (TAB line cap is ~100 chars)"
                    )
        self.entries.append(entry)
        record = {"record_type": "patient_verification", **entry.to_dict()}
        self._append_jsonl(record)

    def _append_jsonl(self, obj: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")
