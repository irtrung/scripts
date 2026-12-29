"""Data models for Assignment / VSP verification inputs, VCP submissions, benefits, and JSON output (§2 & §4.1)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any


def _fmt_num(val: int | float | None) -> int | float | None:
    if val is None:
        return None
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val


@dataclass(slots=True)
class PatientInput:
    """Single patient input from TAB batch export (CSV/JSON) or CLI (§2.1, §2.2, §3.8, §3.18)."""

    first_name: str
    last_name: str
    dob: date
    carrier: str | None = None
    appointment_date: date | None = None

    # §2.2 VSP member-ID hunt fields across TAB
    member_id: str | None = None
    ssn_last4: str | None = None
    subscriber_ssn_last4: str | None = None
    primary_insurance_name: str | None = None
    group_number: str | None = None
    patient_notes: str | None = None
    symptoms: str | None = None
    prior_appointment_notes: str | None = None

    # §2.1 / §2.3 Subscriber & dependent fields
    subscriber_first_name: str | None = None
    subscriber_last_name: str | None = None
    subscriber_dob: date | None = None
    subscriber_employer: str | None = None

    # §3.8 & §3.18 Prior TAB / verification state
    existing_tab_status: str | None = None
    existing_note: str | None = None
    previous_run_status: str | None = None
    tab_changed_since_last_check: bool | None = None
    previous_tab_fingerprint: str | None = None

    # §2.4 / §3.3 Resume pending VCP submission from prior run
    pending_submission_id: str | None = None
    pending_submitted_at: str | None = None
    pending_date_span: str | None = None

    initials_override: str | None = None

    @property
    def tab_display_name(self) -> str:
        return f"{self.last_name.strip()}, {self.first_name.strip()}"

    @property
    def first_last_name(self) -> str:
        return f"{self.first_name.strip()} {self.last_name.strip()}"

    @property
    def initials(self) -> str:
        if self.initials_override and self.initials_override.strip():
            return self.initials_override.strip().upper()
        f_toks = [t for t in re.split(r"[\s-]+", self.first_name.strip()) if t]
        l_toks = [t for t in re.split(r"[\s-]+", self.last_name.strip()) if t]
        f_init = f_toks[0][0].upper() if f_toks else ""
        l_inits = "".join(t[0].upper() for t in l_toks)
        return f"{f_init}{l_inits}"

    @property
    def dob_mmddyyyy(self) -> str:
        return self.dob.strftime("%m/%d/%Y")

    @property
    def dob_iso(self) -> str:
        return self.dob.isoformat()

    @property
    def has_distinct_subscriber_in_input(self) -> bool:
        """True if input explicitly names a subscriber different from the patient."""
        if not self.subscriber_first_name and not self.subscriber_last_name:
            return False
        sub_f = (self.subscriber_first_name or "").strip().lower()
        sub_l = (self.subscriber_last_name or "").strip().lower()
        if sub_f == "self" or sub_l == "self":
            return False
        pat_f = self.first_name.strip().lower()
        pat_l = self.last_name.strip().lower()
        return (sub_f, sub_l) != (pat_f, pat_l)

    def compute_tab_fingerprint(self) -> str:
        """Deterministic hash of TAB fields relevant to §3.8 not-found re-checks."""
        payload = {
            "dob": self.dob_iso,
            "appointment_date": self.appointment_date.isoformat() if self.appointment_date else None,
            "carrier": (self.carrier or "").strip().lower(),
            "primary_insurance_name": (self.primary_insurance_name or "").strip(),
            "member_id": (self.member_id or "").strip(),
            "ssn_last4": (self.ssn_last4 or "").strip(),
            "subscriber_ssn_last4": (self.subscriber_ssn_last4 or "").strip(),
            "group_number": (self.group_number or "").strip(),
            "subscriber_first_name": (self.subscriber_first_name or "").strip().lower(),
            "subscriber_last_name": (self.subscriber_last_name or "").strip().lower(),
            "subscriber_dob": self.subscriber_dob.isoformat() if self.subscriber_dob else None,
            "subscriber_employer": (self.subscriber_employer or "").strip().lower(),
            "existing_tab_status": (self.existing_tab_status or "").strip().lower(),
            "existing_note": (self.existing_note or "").strip(),
            "patient_notes": (self.patient_notes or "").strip(),
            "symptoms": (self.symptoms or "").strip(),
            "prior_appointment_notes": (self.prior_appointment_notes or "").strip(),
        }
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]


@dataclass(slots=True)
class ExamBenefit:
    eligible: bool
    copay: int | float | None = None
    reimbursement: int | float | None = None  # §2.5 VSP only (from VCP; None on Eyefinity or non-VSP)
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "copay": _fmt_num(self.copay),
            "reimbursement": _fmt_num(self.reimbursement),
            "next_eligible": self.next_eligible.isoformat() if self.next_eligible else None,
        }


@dataclass(slots=True)
class ClFitBenefit:
    """Contact lens evaluation (CLE) benefit for VCP / assignment plans."""

    standard_copay: int | float | None = None
    premium_pct: int | float | None = None
    premium_allowance: int | float | None = None
    premium_copay: int | float | None = None
    premium_uc_allowance: int | float | None = None
    flat_allowance: int | float | None = None
    standard_is_pct: bool = False
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "standard_copay": _fmt_num(self.standard_copay),
            "premium_pct": _fmt_num(self.premium_pct),
            "premium_allowance": _fmt_num(self.premium_allowance),
        }
        if self.standard_is_pct:
            data["standard_is_pct"] = True
        if self.premium_uc_allowance is not None and self.premium_pct is None:
            data["premium_uc_allowance"] = _fmt_num(self.premium_uc_allowance)
        if (
            self.premium_copay is not None
            and self.premium_pct is None
            and self.premium_uc_allowance is None
        ):
            data["premium_copay"] = _fmt_num(self.premium_copay)
        if self.flat_allowance is not None:
            data["flat_allowance"] = _fmt_num(self.flat_allowance)
        if not self.eligible or self.next_eligible is not None:
            data["eligible"] = self.eligible
            data["next_eligible"] = self.next_eligible.isoformat() if self.next_eligible else None
        return data


@dataclass(slots=True)
class FrameBenefit:
    allowance: int | float | None = None
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowance": _fmt_num(self.allowance),
            "next_eligible": self.next_eligible.isoformat() if self.next_eligible else None,
        }


@dataclass(slots=True)
class SvBenefit:
    copay: int | float | None = None
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "copay": _fmt_num(self.copay),
            "next_eligible": self.next_eligible.isoformat() if self.next_eligible else None,
        }


@dataclass(slots=True)
class ContactsBenefit:
    allowance: int | float | None = None
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowance": _fmt_num(self.allowance),
            "next_eligible": self.next_eligible.isoformat() if self.next_eligible else None,
        }


@dataclass(slots=True)
class VcpSubmissionInfo:
    """Tracks asynchronous VCP search submission & polling lifecycle (§2.4, §4.1, §5)."""

    submission_id: str | None = None
    submitted_at: str | None = None
    status: str = "Pending"  # Completed | Pending | Incomplete
    date_span: str | None = None
    vcp_carrier_selected: str | None = None
    patient_first_name: str | None = None
    patient_last_name: str | None = None
    status_transitions: list[dict[str, str]] = field(default_factory=list)

    def record_status(self, new_status: str, timestamp_iso: str) -> None:
        if not self.status_transitions or self.status_transitions[-1]["status"] != new_status:
            self.status_transitions.append({"status": new_status, "at": timestamp_iso})
        self.status = new_status

    def to_dict(self) -> dict[str, Any]:
        return {
            "submitted_at": self.submitted_at,
            "status": self.status,
            "date_span": self.date_span,
        }


@dataclass(slots=True)
class PlanBenefit:
    """Extracted plan record from VCP detail page or Eyefinity fallback (§2.5, §2.6, §4.1)."""

    plan_name: str
    member_id: str
    exam: ExamBenefit
    auth_id: str | None = None
    subscriber: str | None = None
    subscriber_dob: date | None = None
    subscriber_dob_is_default_1900: bool = False
    cl_fit: ClFitBenefit | None = None
    frame: FrameBenefit | None = None
    sv: SvBenefit | None = None
    contacts: ContactsBenefit | None = None
    verified_via: str = "VCP"  # "VCP" | "Eyefinity"

    # §2.5 DOB strictly from VCP detail page for filing extract (never guessed!)
    vcp_patient_dob: date | None = None
    portal_first_name: str | None = None
    portal_last_name: str | None = None
    benefit_level: str | None = None
    assignment_details_unclear: bool = False

    def effective_subscriber_dob_iso(self) -> str | None:
        """§2.5 / §3.11 / §4.1: 01/01/1900 is a system default -> output null."""
        if self.subscriber_dob_is_default_1900:
            return None
        if self.subscriber_dob is None:
            return None
        if self.subscriber_dob == date(1900, 1, 1):
            return None
        return self.subscriber_dob.isoformat()

    def build_filing_dict(self, *, do_not_file: bool = False) -> dict[str, Any]:
        """§2.5 & §4.1: DOB from VCP detail page ONLY (never guessed); mark not-eligible do_not_file."""
        filing_dob: str | None = None
        if (
            self.verified_via == "VCP"
            and self.vcp_patient_dob is not None
            and self.vcp_patient_dob != date(1900, 1, 1)
        ):
            filing_dob = self.vcp_patient_dob.isoformat()

        data: dict[str, Any] = {
            "member_id": self.member_id,
            "auth_id": self.auth_id,
            "dob": filing_dob,
        }
        if do_not_file or not self.exam.eligible:
            data["do_not_file"] = True
        return data

    def to_dict(self, *, do_not_file: bool = False) -> dict[str, Any]:
        return {
            "plan_name": self.plan_name,
            "member_id": self.member_id,
            "auth_id": self.auth_id,
            "subscriber": self.subscriber,
            "subscriber_dob": self.effective_subscriber_dob_iso(),
            "exam": self.exam.to_dict(),
            "cl_fit": self.cl_fit.to_dict() if self.cl_fit else None,
            "frame": self.frame.to_dict() if self.frame else None,
            "sv": self.sv.to_dict() if self.sv else None,
            "contacts": self.contacts.to_dict() if self.contacts else None,
            "verified_via": self.verified_via,
            "filing": self.build_filing_dict(do_not_file=do_not_file),
        }


@dataclass(slots=True)
class SubmittedRequestSummary:
    """Row in VCP's Submitted Requests table (§2.4)."""

    submission_id: str
    status: str  # "Completed" | "Pending" | "Incomplete" | other raw portal text
    patient_first_name: str = ""
    patient_last_name: str = ""
    carrier: str = ""
    submitted_at_text: str = ""
    raw_text: str = ""


@dataclass(slots=True)
class VerificationResult:
    """Exact JSON output structure per patient (§4.1)."""

    patient: str
    dob: str
    date_of_service: str
    carrier: str
    vcp_submission: VcpSubmissionInfo | None
    plans: list[PlanBenefit]
    status: str
    tab_status: str | None
    appointment_note: str | None
    notes_column_note: str | None
    flags: list[str] = field(default_factory=list)
    do_not_file: bool = False
    filing_line: str | None = None
    id_mismatch_detail: dict[str, Any] | None = None
    raw_portal_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        mark_dnf = self.do_not_file or self.status in {"not_eligible", "not_found"}
        record: dict[str, Any] = {
            "patient": self.patient,
            "dob": self.dob,
            "date_of_service": self.date_of_service,
            "carrier": self.carrier,
            "vcp_submission": self.vcp_submission.to_dict() if self.vcp_submission else None,
            "plans": [p.to_dict(do_not_file=mark_dnf) for p in self.plans],
            "status": self.status,
            "tab_status": self.tab_status,
            "appointment_note": self.appointment_note,
            "notes_column_note": self.notes_column_note,
            "flags": list(self.flags),
        }
        if mark_dnf:
            record["do_not_file"] = True
        if self.filing_line is not None:
            record["filing_extract"] = self.filing_line
        if self.id_mismatch_detail is not None:
            record["id_mismatch_detail"] = self.id_mismatch_detail
        if self.raw_portal_text is not None:
            record["raw_portal_text"] = self.raw_portal_text
        return record
