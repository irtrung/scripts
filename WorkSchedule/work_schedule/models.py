"""Data models for Total Recall (TAB) work schedule reading, classification, and §4.1 JSON output."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass(slots=True)
class GridCell:
    """Raw cell extracted from the TAB schedule grid for the target provider (§1.4, §2.1, §2.2)."""

    time_label: str  # e.g. "10:10 AM"
    column: str  # "exam" | "check" | "notes"
    raw_text: str = ""
    color_token: str = ""  # normalized or raw CSS/class/color string
    patient_name: str | None = None  # "Last, First" or "First Last"
    appointment_type: str | None = None  # e.g. "NP", "EP", "CL CK"
    end_time_label: str | None = None
    duration_minutes: int | None = None
    is_open_blue: bool = False
    is_open_ck: bool = False
    is_empty_buffer: bool = False
    is_event_block: bool = False
    is_recurring_block: bool = False
    block_unreadable: bool = False
    appointment_id: str | None = None
    cell_id: str | None = None
    detail_url: str | None = None
    provider: str = "D. Nguyen"


@dataclass(slots=True)
class AppointmentDetail:
    """Details read from the TAB Update Appointment page (§2.1, §2.2, §2.4, §2.5, §3.4)."""

    patient_name: str
    appointment_type: str | None = None
    dob: date | None = None
    status_field: str = ""  # e.g. "Confirmed", "Active", "Complete", "Checked In", "Checked Out"
    call_24h_checked: bool = False
    has_online_confirmed_label: bool = False  # §3.12 unreliable label — never trust alone
    has_finished_button: bool = True  # §3.4 Status Complete + no Finished button => read-only
    symptoms: str = ""
    patient_notes: str = ""
    notes_column_text: str = ""
    guardian_name: str | None = None
    # Private demographic fields used ONLY for §2.4 matching — NEVER printed in outputs!
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    insurance_subscriber: str | None = None
    insurance_plan: str | None = None
    insurance_member_id: str | None = None
    # Optional cross-check metadata supplied by appointment history / RevolutionEHR
    last_completed_visit_date: date | None = None
    rev_duplicate_asterisk: bool = False


@dataclass(slots=True)
class AuditRecord:
    """Audit trail entry for same-day patient-initiated removal verification (§2.7, §3.11)."""

    patient_name: str
    appointment_date: date
    appointment_time: str  # e.g. "9:10 AM"
    action: str  # "cancel" | "reschedule" | "move" | "other"
    event_timestamp: datetime
    user_id: str = ""  # e.g. "PATIENT@", "PATIENT#", "SJDOC"
    role: str = ""  # e.g. "ONLINE"
    rescheduled_to: date | None = None


@dataclass(slots=True)
class ScheduledVisit:
    """Normalized booked exam or check in §4.1 format."""

    time: str  # "HH:MM AM/PM"
    patient: str  # "Last, First"
    type: str  # e.g. "NP", "EP", "CL CK"
    column: str  # "exam" | "check"
    status: str  # confirmed | unconfirmed | online_unconfirmed | online_confirmed | checked_in | checked_out
    end_time: str | None = None
    is_check: bool = False
    detail: AppointmentDetail | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "patient": self.patient,
            "type": self.type,
            "column": self.column,
            "status": self.status,
        }


@dataclass(slots=True)
class OneTimeBlock:
    """Non-recurring, non-'No Doctor' event block on the schedule (§2.3, §3.16)."""

    start: str
    end: str
    title: str  # or "block_unreadable"

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "title": self.title,
        }


@dataclass(slots=True)
class RelatedGroup:
    """Confirmed related group or likely-relative pair (§2.4). Never stores raw contact info."""

    patients: list[str]
    matched_on: str  # e.g. "shared phone and address", "likely relatives (booked close together, similar age)"
    confirmed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "patients": list(self.patients),
            "matched_on": self.matched_on,
        }


@dataclass(slots=True)
class RosterChange:
    """Intraday diff entry (§2.5, §3.9, §4.1)."""

    patient: str
    change: str  # "added" | "moved" | "removed"
    from_time: str | None = None
    to_time: str | None = None
    visit_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "patient": self.patient,
            "change": self.change,
            "from": self.from_time,
            "to": self.to_time,
        }


@dataclass(slots=True)
class SameDayRemoval:
    """Verified same-day patient-initiated cancel/reschedule (§2.7, §4.1)."""

    patient: str  # "Last, First"
    appointment_time: str  # "HH:MM AM/PM"
    action: str  # "cancel" | "reschedule"
    at: str  # "HH:MM AM/PM"
    rescheduled_to: str | None = None  # "YYYY-MM-DD" or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "patient": self.patient,
            "appointment_time": self.appointment_time,
            "action": self.action,
            "at": self.at,
            "rescheduled_to": self.rescheduled_to,
        }


@dataclass(slots=True)
class FillStatus:
    """Fully-booked / last-3-full evaluation (§2.6, §4.1)."""

    fully_booked: bool = False
    last3_full: bool = False
    last3_slot_times: list[str] = field(default_factory=list)
    newly_triggered: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fully_booked": self.fully_booked,
            "last3_full": self.last3_full,
            "newly_triggered": list(self.newly_triggered),
        }


@dataclass(slots=True)
class DayScheduleResult:
    """Exact JSON output record per day read (§4.1)."""

    date: str  # "YYYY-MM-DD"
    is_work_day: bool
    appointments: list[ScheduledVisit] = field(default_factory=list)
    checks: list[ScheduledVisit] = field(default_factory=list)
    first_visit: str | None = None
    last_visit: str | None = None
    last_visit_end: str | None = None
    open_blue_slots: list[str] = field(default_factory=list)
    one_time_blocks: list[OneTimeBlock] = field(default_factory=list)
    related: list[RelatedGroup] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    fill: FillStatus = field(default_factory=FillStatus)
    roster_changes: list[RosterChange] = field(default_factory=list)
    same_day_removals: list[SameDayRemoval] = field(default_factory=list)
    status: str = "ok"  # ok | needs_review | skipped_not_work_day | skipped_no_patients
    never_checked_in: list[str] = field(default_factory=list)  # §2.5 logged in run log only
    raw_grid_text: str | None = None  # §0 & §5 preserved for needs_review days

    @property
    def total_patients(self) -> int:
        return len(self.appointments) + len(self.checks)

    def to_dict(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "date": self.date,
            "is_work_day": self.is_work_day,
            "patients": {
                "total": self.total_patients,
                "exams": len(self.appointments),
                "checks": len(self.checks),
            },
            "first_visit": self.first_visit,
            "last_visit": self.last_visit,
            "open_blue_slots": list(self.open_blue_slots),
            "appointments": [a.to_dict() for a in self.appointments],
            "checks": [c.to_dict() for c in self.checks],
            "one_time_blocks": [b.to_dict() for b in self.one_time_blocks],
            "related": [r.to_dict() for r in self.related],
            "notes": list(self.notes),
            "fill": self.fill.to_dict(),
            "roster_changes": [rc.to_dict() for rc in self.roster_changes],
            "same_day_removals": [sr.to_dict() for sr in self.same_day_removals],
            "status": self.status,
        }
        if self.raw_grid_text is not None:
            record["raw_grid_text"] = self.raw_grid_text
        return record
