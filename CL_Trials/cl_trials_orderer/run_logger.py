"""Structured JSONL run logger per §5."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import TrialOrderResult


@dataclass(slots=True)
class OrderRunLogEntry:
    timestamp_utc: str
    instruction_source: str
    order_type: str
    result: TrialOrderResult
    elapsed_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "instruction_source": self.instruction_source,
            "order_type": self.order_type,
            "patient": self.result.patient,
            "confirmation": self.result.confirmation,
            "status": self.result.status,
            "lines_ordered": self.result.lines_ordered,
            "lines_failed": self.result.lines_failed,
            "lenses_total": self.result.lenses_total,
            "sheet_row": self.result.sheet_row,
            "sheet_row_added": self.result.sheet_row_added,
            "flags": list(self.result.flags),
            "confirmation_pdf_path": self.result.confirmation_pdf_path,
            "elapsed_ms": self.elapsed_ms,
            "lines": [ln.to_dict() for ln in self.result.lines],
            "failed_lines": [
                ln.to_dict()
                for ln in self.result.lines
                if ln.status not in {"ordered", "low_stock"}
            ],
        }


class RunLogger:
    """Appends structured per-order and session events to a JSONL file in `runs/`."""

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.entries: list[OrderRunLogEntry] = []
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

    def log_order(self, entry: OrderRunLogEntry) -> None:
        self.entries.append(entry)
        record = {"record_type": "trial_order", **entry.to_dict()}
        self._append_jsonl(record)

    def _append_jsonl(self, obj: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")
