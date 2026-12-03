"""Persistent state store for fill-check dedup, schedule snapshots, and run working notes (§2.6, §2.7, §5)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from .classifier import canonical_patient_key
from .models import FillStatus, SameDayRemoval, ScheduledVisit

DEFAULT_STATE_DIR = Path("workspace/goals/work-schedule-fully-booked-watch/hidden_files")


class ScheduleStateStore:
    """Reads and writes fully-booked-state.json, schedule-snapshots.json, and run notes (§5)."""

    def __init__(self, state_dir: str | Path = DEFAULT_STATE_DIR) -> None:
        self.state_dir = Path(state_dir)
        self.fully_booked_path = self.state_dir / "fully-booked-state.json"
        self.snapshots_path = self.state_dir / "schedule-snapshots.json"

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # §2.6 Fully-booked & last-3-full dedup state
    # ------------------------------------------------------------------

    def load_fill_state(self) -> dict[str, list[str]]:
        if not self.fully_booked_path.exists():
            return {"reported": [], "last3_reported": []}
        raw = json.loads(self.fully_booked_path.read_text(encoding="utf-8"))
        return {
            "reported": list(raw.get("reported", [])),
            "last3_reported": list(raw.get("last3_reported", [])),
        }

    def save_fill_state(self, state: dict[str, list[str]]) -> None:
        self._ensure_dir()
        payload = {
            "reported": sorted(set(state.get("reported", []))),
            "last3_reported": sorted(set(state.get("last3_reported", []))),
        }
        self.fully_booked_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def update_fill_state(self, day_iso: str, fill: FillStatus) -> list[str]:
        """Update fill dedup lists for `day_iso` and return `newly_triggered` flags (§2.6, §3.18).

        - Newly full / newly last-3-full days are added to `reported` / `last3_reported`.
        - Days that open back up are removed so they can re-notify if they fill again (§3.18).
        """
        state = self.load_fill_state()
        reported = set(state["reported"])
        last3_reported = set(state["last3_reported"])
        newly_triggered: list[str] = []

        if fill.fully_booked:
            if day_iso not in reported:
                reported.add(day_iso)
                newly_triggered.append("fully_booked")
        else:
            reported.discard(day_iso)

        if fill.last3_full:
            if day_iso not in last3_reported:
                last3_reported.add(day_iso)
                newly_triggered.append("last3_full")
        else:
            last3_reported.discard(day_iso)

        self.save_fill_state({"reported": sorted(reported), "last3_reported": sorted(last3_reported)})
        fill.newly_triggered = newly_triggered
        return newly_triggered

    # ------------------------------------------------------------------
    # §2.7 Schedule snapshots & same-day removal dedup
    # ------------------------------------------------------------------

    def load_snapshots_raw(self) -> dict[str, Any]:
        if not self.snapshots_path.exists():
            return {"dates": {}, "removal_reported": []}
        raw = json.loads(self.snapshots_path.read_text(encoding="utf-8"))
        if "dates" in raw and isinstance(raw["dates"], dict):
            return {
                "dates": dict(raw["dates"]),
                "removal_reported": list(raw.get("removal_reported", [])),
            }
        # Support flat layout where date keys sit at top level alongside removal_reported
        dates_map: dict[str, Any] = {}
        for k, v in raw.items():
            if k != "removal_reported" and isinstance(v, list):
                dates_map[k] = v
        return {
            "dates": dates_map,
            "removal_reported": list(raw.get("removal_reported", [])),
        }

    def save_snapshots_raw(self, data: dict[str, Any]) -> None:
        self._ensure_dir()
        payload = {
            "dates": data.get("dates", {}),
            "removal_reported": sorted(set(data.get("removal_reported", []))),
        }
        self.snapshots_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def get_snapshot(self, day_iso: str) -> list[dict[str, str]]:
        raw = self.load_snapshots_raw()
        entries = raw["dates"].get(day_iso, [])
        normalized: list[dict[str, str]] = []
        for item in entries:
            if isinstance(item, str):
                normalized.append({"patient": item, "time": "", "type": "", "status": ""})
            elif isinstance(item, dict) and item.get("patient"):
                normalized.append(
                    {
                        "patient": str(item["patient"]),
                        "time": str(item.get("time", "")),
                        "type": str(item.get("type", "")),
                        "status": str(item.get("status", "")),
                    }
                )
        return normalized

    def save_snapshot(self, day_iso: str, visits: list[ScheduledVisit]) -> None:
        raw = self.load_snapshots_raw()
        raw["dates"][day_iso] = [
            {
                "patient": v.patient,
                "time": v.time,
                "type": v.type,
                "status": v.status,
            }
            for v in visits
        ]
        self.save_snapshots_raw(raw)

    def get_reported_removals(self) -> set[str]:
        return set(self.load_snapshots_raw().get("removal_reported", []))

    def mark_removals_reported(self, day_iso: str, removals: list[SameDayRemoval]) -> None:
        if not removals:
            return
        raw = self.load_snapshots_raw()
        reported = set(raw.get("removal_reported", []))
        for rem in removals:
            dedup_id = (
                f"{day_iso}|{canonical_patient_key(rem.patient)}|{rem.appointment_time}|{rem.action}"
            )
            reported.add(dedup_id)
        raw["removal_reported"] = sorted(reported)
        self.save_snapshots_raw(raw)

    # ------------------------------------------------------------------
    # §5 Working notes per run
    # ------------------------------------------------------------------

    def write_working_notes(self, run_prefix: str, run_date: date, content: str) -> Path:
        """Write working notes file (e.g. nightly-run-YYYY-MM-DD-notes.md, 12pm-run-...)."""
        self._ensure_dir()
        filename = f"{run_prefix}-{run_date.isoformat()}-notes.md"
        path = self.state_dir / filename
        path.write_text(content.rstrip() + "\n", encoding="utf-8")
        return path
