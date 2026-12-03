"""Structured JSONL run logger per §5."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import TabNoteOutput, TabState, VerificationRecord


@dataclass(slots=True)
class PatientRunLogEntry:
    timestamp_utc: str
    patient: str
    tab_state_before: TabState | None
    verification_consumed: VerificationRecord | None
    output: TabNoteOutput
    elapsed_ms: int
    extra_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "timestamp_utc": self.timestamp_utc,
            "patient": self.patient,
            "tab_state_before": self.tab_state_before.to_dict() if self.tab_state_before else None,
            "verification_consumed": (
                self.verification_consumed.to_dict() if self.verification_consumed else None
            ),
            "output": self.output.to_dict(),
            "elapsed_ms": self.elapsed_ms,
        }
        if self.extra_notes:
            payload["extra_notes"] = list(self.extra_notes)
        return payload


class RunLogger:
    """Appends structured per-patient and session events to a JSONL file in `runs/`."""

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
        self.entries.append(entry)
        record = {"record_type": "patient_tab_note", **entry.to_dict()}
        self._append_jsonl(record)

    def _append_jsonl(self, obj: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")
