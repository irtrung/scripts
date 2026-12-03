"""Structured JSONL run logger per §5."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import DayScheduleResult


class RunLogger:
    """Appends structured session events and per-day schedule records to a JSONL file (§5)."""

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.events: list[dict[str, Any]] = []
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log_event(self, event_type: str, **details: Any) -> None:
        record = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "record_type": "session_event",
            "event_type": event_type,
            **details,
        }
        self.events.append(record)
        self._append(record)

    def log_day(
        self,
        result: DayScheduleResult,
        *,
        grid_load_ms: int = 0,
        elapsed_ms: int = 0,
        sign_in_outcome: str = "ok",
        state_updates: dict[str, Any] | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "record_type": "day_schedule",
            "date": result.date,
            "sign_in_outcome": sign_in_outcome,
            "grid_load_ms": grid_load_ms,
            "elapsed_ms": elapsed_ms,
            "status": result.status,
            "patients": {
                "total": result.total_patients,
                "exams": len(result.appointments),
                "checks": len(result.checks),
            },
            "open_blue_slots": list(result.open_blue_slots),
            "related_count": len(result.related),
            "notes_count": len(result.notes),
            "fill": result.fill.to_dict(),
            "roster_changes_count": len(result.roster_changes),
            "same_day_removals_reported": [r.to_dict() for r in result.same_day_removals],
            "never_checked_in": list(result.never_checked_in),
        }
        if state_updates:
            record["state_updates"] = state_updates
        if result.status == "needs_review" and result.raw_grid_text is not None:
            record["raw_grid_text"] = result.raw_grid_text
        self.events.append(record)
        self._append(record)

    def _append(self, record: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
