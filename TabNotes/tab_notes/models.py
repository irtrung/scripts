"""Data models for TAB Notes input (§4.1), planning, and output (§4.2)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class VerificationRecord:
    """Consumed from EyeMed (§4.1) or Assignment/VSP (§4.1) verifier output."""

    status: str  # eligible | not_eligible | not_found | materials_only | need_id | needs_review | none
    carrier: str | None = None
    appointment_note: str | None = None
    notes_column_note: str | None = None
    tab_status: str | None = None  # Approved | Declined | Pending | None
    source: str | None = None  # eyemed | vcp | eyefinity_fallback | None
    materials_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class TabState:
    """Live or pre-read state of a patient's TAB appointment (§1.3 & §4.1)."""

    appointment_status: str = "Confirmed"  # Confirmed | Active | Complete | Completed | ...
    birth_date: str | None = None
    symptoms_text: str = ""
    patient_notes_text: str = ""
    notes_column_text: str | None = None
    notes_column_body: str | None = None
    middle_column_note: str | None = None
    primary_insurance_name: str | None = None
    member_number: str | None = None
    group_number: str | None = None
    ssn_last4: str | None = None
    intake_forms: str | None = None  # Completed | Incomplete | None
    text_pref: str | None = None  # Yes | No | None
    text_number: str | None = None
    phone_number: str | None = None
    two_way_text: str | None = None  # Yes | No | None
    mail: str | None = None  # Yes | No | None
    street_address: str | None = None
    will_use_insurance: str | None = None  # Yes | No | None
    insurance_status: str | None = None  # Approved | Declined | Pending | None
    in_check_column: bool = False
    has_finished_button: bool = True
    dif_email_available: bool = True
    dif_text_available: bool = True
    audit_history: list[str] = field(default_factory=list)
    last_audit_timestamp: str | None = None
    raw_page_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class WithPatientFlag:
    initials: str
    time: str  # HHMM AM/PM (no colon)
    unsure: bool = False


@dataclass(slots=True)
class TextSentRecord:
    code: str  # 2DT | 1/2DT | SDT | InsT
    date: str | None  # M/D (omitted for SDT)
    time: str  # H:MM AM/PM


@dataclass(slots=True)
class SameDayCancelFlag:
    action: str  # cancel | RS
    at_time: str  # H:MM AM/PM
    new_date: str | None = None  # M/D for RS
    cancel_date: str | None = None  # YYYY-MM-DD (must equal appointment_date per §3.11)


@dataclass(slots=True)
class NsRsFlag:
    type: str  # NS | RS
    confirmed: bool = True
    came_in_since: bool = False
    move_immediately: bool = False
    from_staff_notes: bool = True
    date: str | None = None  # YYYY-MM-DD or M/D/YY


@dataclass(slots=True)
class PatientFlags:
    rev_duplicate: bool = False
    duplicate_file_names: list[str] = field(default_factory=list)
    id_mismatch: bool = False  # Deprecated no-op (Dec 4-5: ID mismatch produces no note/flag)
    tab_member_id: str | None = None
    portal_member_id: str | None = None
    check_dob_copay: bool = False  # Name/DOB/benefits/copay mismatch -> 'Check DOB, copay.' in N. Notes
    out_of_state_address: bool = False  # Deprecated no-op (Dec 10: flag dropped completely)
    eyemed_checked: bool = False  # Dec 14 gate: EyeMed name/DOB check ran before VSP need_id/not_found
    materials_only: bool = False  # Dec 11: EM materials-only exam not covered
    needs_exam_oop_confirmation: bool = False  # Dec 17: exam-OOP confirmation flag for materials-only
    lee: str | None = None
    needs_lee_check: bool = False
    together_group: list[str] | None = None
    with_patient: WithPatientFlag | None = None
    texts_sent: list[TextSentRecord] = field(default_factory=list)
    same_day_cancel: SameDayCancelFlag | None = None
    ns_rs: NsRsFlag | None = None
    oop_confirmed_by_text: bool = False
    subscriber_dob_default_1900: bool = False
    portal_first_name_note: str | None = None
    is_medi_cal: bool = False
    is_recheck: bool = False
    extra_flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class TabNoteInput:
    """Single patient input record per §4.1."""

    patient: str  # "Last, First" as in TAB
    dob: str  # YYYY-MM-DD
    appointment_date: str  # YYYY-MM-DD
    appointment_time: str = ""  # HH:MM AM/PM (optional on flat portal JSON; resolved via TAB schedule)
    exam_type: str = ""  # NP | EP (optional on flat portal JSON; resolved via TAB schedule)
    verification: VerificationRecord | None = None
    tab_state: TabState | None = None
    flags: PatientFlags = field(default_factory=PatientFlags)
    verification_date: str | None = None  # YYYY-MM-DD; defaults to today or note date

    @property
    def initials(self) -> str:
        """Compute patient First+Last initials (e.g. 'Reyes, Jordan' -> 'JR')."""
        raw = self.patient.strip()
        if "," in raw:
            last, first = [part.strip() for part in raw.split(",", 1)]
        else:
            parts = raw.split()
            if len(parts) >= 2:
                first, last = parts[0], parts[-1]
            else:
                return raw[:2].upper()
        f_init = first[0].upper() if first else ""
        l_init = last[0].upper() if last else ""
        return f"{f_init}{l_init}"


@dataclass(slots=True)
class DifSentResult:
    email: bool = False
    text: bool = False


@dataclass(slots=True)
class ActionsTaken:
    symptoms_written: bool = False
    patient_notes_written: bool = False
    notes_column_written: bool = False
    old_note_replaced: bool = False
    old_note_removed: bool = False
    status_set: str | None = None
    will_use_insurance_set: str | None = None
    text_pref_set: bool = False
    mail_set: bool = False
    dif_sent: DifSentResult = field(default_factory=DifSentResult)
    save_fallback: str | None = None  # "notes_column" | None
    moved_to_check_column: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "symptoms_written": self.symptoms_written,
            "patient_notes_written": self.patient_notes_written,
            "notes_column_written": self.notes_column_written,
            "old_note_replaced": self.old_note_replaced,
            "old_note_removed": self.old_note_removed,
            "status_set": self.status_set,
            "will_use_insurance_set": self.will_use_insurance_set,
            "text_pref_set": self.text_pref_set,
            "mail_set": self.mail_set,
            "dif_sent": {"email": self.dif_sent.email, "text": self.dif_sent.text},
            "save_fallback": self.save_fallback,
        }


@dataclass(slots=True)
class TabNoteOutput:
    """Per-patient output record matching §4.2 schema."""

    patient: str
    appointment_date: str
    appointment_time: str
    actions: ActionsTaken = field(default_factory=ActionsTaken)
    symptoms_after: str = ""
    patient_notes_after: str = ""
    notes_column_after: str | None = None
    read_back_verified: bool = False
    tab_edit_skipped: str | None = None  # "completed" | "non_exam" | "check_column" | None
    flags: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    status: str = "done"  # done | skipped_completed | save_fallback | needs_review
    note_for_clinical_record: str | None = None
    raw_page_text: str | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "patient": self.patient,
            "appointment_date": self.appointment_date,
            "appointment_time": self.appointment_time,
            "actions": self.actions.to_dict(),
            "symptoms_after": self.symptoms_after,
            "patient_notes_after": self.patient_notes_after,
            "notes_column_after": self.notes_column_after,
            "read_back_verified": self.read_back_verified,
            "tab_edit_skipped": self.tab_edit_skipped,
            "flags": list(self.flags),
            "alerts": list(self.alerts),
            "status": self.status,
            "note_for_clinical_record": self.note_for_clinical_record,
        }
        if self.warnings:
            data["warnings"] = list(self.warnings)
        if self.raw_page_text:
            data["raw_page_text"] = self.raw_page_text
        return data


@dataclass(slots=True)
class NotePlan:
    """Computed target state for a single patient before executing Playwright writes."""

    should_edit_tab: bool = True
    skip_reason: str | None = None  # "completed" | "non_exam" | "already_approved" | "leave_alone" | "check_column"
    needs_review_reason: str | None = None

    target_symptoms: str | None = None
    target_patient_notes: str | None = None
    target_notes_column: str | None = None
    notes_column_slot_override: str | None = None  # e.g. "9:00 AM" or "5:30 PM" for same-day cancel
    clear_notes_column: bool = False

    old_note_replaced: bool = False
    old_note_removed: bool = False
    symptoms_case_only_workaround: bool = False

    target_insurance_status: str | None = None  # Approved | Declined | Pending
    target_will_use_insurance: str | None = None  # Yes | No
    set_text_pref: bool = False
    text_phone_to_fill: str | None = None
    set_mail_pref: bool = False
    send_dif_email: bool = False
    send_dif_text: bool = False
    move_to_check_column: bool = False

    flags: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    note_for_clinical_record: str | None = None
