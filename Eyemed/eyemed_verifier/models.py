"""Data models for EyeMed verification inputs, extracted benefits, and JSON output (§2 & §4.1)."""

from __future__ import annotations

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
    """Single patient input from TAB batch export (CSV/JSON) or CLI."""

    first_name: str
    last_name: str
    dob: date
    member_id: str | None = None
    tab_insurer: str | None = None
    is_returning_patient: bool = False
    existing_tab_status: str | None = None
    existing_note: str | None = None
    initials_override: str | None = None
    appointment_date: str | None = None
    appointment_time: str | None = None

    @property
    def tab_display_name(self) -> str:
        return f"{self.last_name.strip()}, {self.first_name.strip()}"

    @property
    def initials(self) -> str:
        if self.initials_override and self.initials_override.strip():
            return self.initials_override.strip().upper()
        f = self.first_name.strip()
        f_init = f[0].upper() if f else ""
        raw_tokens = [
            re.sub(r"[^a-zA-Z0-9]", "", tok)
            for tok in re.split(r"[\s-]+", self.last_name.strip())
        ]
        suffixes = {"jr", "sr", "ii", "iii", "iv", "v"}
        last_tokens = [t for t in raw_tokens if t and t.lower() not in suffixes]
        if not last_tokens and raw_tokens:
            last_tokens = [t for t in raw_tokens if t]
        l_inits = "".join(t[0].upper() for t in last_tokens)
        return f"{f_init}{l_inits}"

    @property
    def dob_mmddyyyy(self) -> str:
        return self.dob.strftime("%m/%d/%Y")

    @property
    def dob_iso(self) -> str:
        return self.dob.isoformat()

    @property
    def first_prefix_2(self) -> str:
        return self.first_name.strip()[:2]

    @property
    def last_prefix_2(self) -> str:
        return self.last_name.strip()[:2]


@dataclass(slots=True)
class ExamBenefit:
    eligible: bool
    copay: int | float | None = None
    frequency: str | None = None
    next_eligible: date | None = None
    copay_is_pct: bool = False
    not_covered: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "eligible": self.eligible,
            "copay": _fmt_num(self.copay),
            "frequency": self.frequency,
            "next_eligible": self.next_eligible.isoformat() if self.next_eligible else None,
        }
        if self.copay_is_pct:
            data["copay_is_pct"] = True
        if self.not_covered:
            data["not_covered"] = True
        return data


@dataclass(slots=True)
class ClFitBenefit:
    """Contact lens evaluation (CLE) benefit.

    Note (§2.4): `premium_pct` is ALWAYS what the patient pays (e.g., 90 when portal
    says '10% off retail'). If the premium fit is a flat dollar copay (e.g. $0/$0),
    `premium_copay` holds that dollar figure and `premium_pct` is None.
    """

    standard_copay: int | float | None = None
    premium_pct: int | float | None = None
    premium_allowance: int | float | None = None
    premium_copay: int | float | None = None
    premium_uc_allowance: int | float | None = None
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
        if not self.eligible or self.next_eligible is not None:
            data["eligible"] = self.eligible
            data["next_eligible"] = (
                self.next_eligible.isoformat() if self.next_eligible else None
            )
        return data


@dataclass(slots=True)
class FrameBenefit:
    allowance: int | float | None = None
    copay: int | float | None = 0
    over_allowance_pct: int | float | None = None
    discount_only_text: str | None = None
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "allowance": _fmt_num(self.allowance),
            "copay": _fmt_num(self.copay),
            "over_allowance_pct": _fmt_num(self.over_allowance_pct),
        }
        if self.discount_only_text:
            data["discount_only_text"] = self.discount_only_text
        if not self.eligible or self.next_eligible is not None:
            data["eligible"] = self.eligible
            data["next_eligible"] = (
                self.next_eligible.isoformat() if self.next_eligible else None
            )
        return data


@dataclass(slots=True)
class SvBenefit:
    copay: int | float | None = None
    discount_only_text: str | None = None
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "copay": _fmt_num(self.copay),
        }
        if self.discount_only_text:
            data["discount_only_text"] = self.discount_only_text
        if not self.eligible or self.next_eligible is not None:
            data["eligible"] = self.eligible
            data["next_eligible"] = (
                self.next_eligible.isoformat() if self.next_eligible else None
            )
        return data


@dataclass(slots=True)
class ContactsBenefit:
    allowance: int | float | None = None
    copay: int | float | None = 0
    conventional: str | None = None
    disposable: str | None = None
    medically_necessary: str | None = None
    jnj_covered: bool = False
    eligible: bool = True
    next_eligible: date | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "allowance": _fmt_num(self.allowance),
            "copay": _fmt_num(self.copay),
            "conventional": self.conventional,
            "disposable": self.disposable,
            "medically_necessary": self.medically_necessary,
        }
        if self.jnj_covered:
            data["jnj_covered"] = True
        if not self.eligible or self.next_eligible is not None:
            data["eligible"] = self.eligible
            data["next_eligible"] = (
                self.next_eligible.isoformat() if self.next_eligible else None
            )
        return data


@dataclass(slots=True)
class DecliningBalance:
    starting: int | float | None = None
    remaining: int | float | None = None
    eligible_date: date | None = None
    shared_with_cle: bool = False
    member_pay_over_balance_pct: dict[str, int | float] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "starting": _fmt_num(self.starting),
            "remaining": _fmt_num(self.remaining),
            "eligible_date": (
                self.eligible_date.isoformat() if self.eligible_date else None
            ),
        }
        if self.shared_with_cle:
            data["shared_with_cle"] = True
        if self.member_pay_over_balance_pct:
            data["member_pay_over_balance_pct"] = self.member_pay_over_balance_pct
        return data


@dataclass(slots=True)
class PlanBenefit:
    plan_name: str
    member_id: str
    exam: ExamBenefit
    group: str | None = None
    network_access: str | None = None
    benefit_level: str | None = None
    subscriber: str | None = None
    subscriber_member_id: str | None = None
    member_address: str | None = None
    plan_inactive: bool = False
    cl_fit: ClFitBenefit | None = None
    frame: FrameBenefit | None = None
    sv: SvBenefit | None = None
    contacts: ContactsBenefit | None = None
    retinal_imaging: int | float | None = 39
    declining_balance: DecliningBalance | None = None
    medical_tab_present: bool = False
    additional_purchase_tab_present: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "plan_name": self.plan_name,
            "member_id": self.member_id,
            "group": self.group,
            "network_access": self.network_access,
            "benefit_level": self.benefit_level,
            "subscriber": self.subscriber,
            "exam": self.exam.to_dict(),
            "cl_fit": self.cl_fit.to_dict() if self.cl_fit else None,
            "frame": self.frame.to_dict() if self.frame else None,
            "sv": self.sv.to_dict() if self.sv else None,
            "contacts": self.contacts.to_dict() if self.contacts else None,
            "retinal_imaging": _fmt_num(self.retinal_imaging),
            "declining_balance": (
                self.declining_balance.to_dict() if self.declining_balance else None
            ),
            "medical_tab_present": self.medical_tab_present,
        }
        if self.plan_inactive:
            data["plan_inactive"] = True
        if self.additional_purchase_tab_present:
            data["additional_purchase_tab_present"] = True
        return data


@dataclass(slots=True)
class SearchRowSummary:
    """Summary of a row in the EyeMed member search results table."""

    row_index: int
    first_name: str
    last_name: str
    dob: date | None
    member_id: str
    plan_name: str = ""
    status_text: str = ""
    raw_text: str = ""
    detail_href: str | None = None
    already_on_detail: bool = False


@dataclass(slots=True)
class VerificationResult:
    """Exact JSON output structure per patient (§4.1)."""

    patient: str
    dob: str
    date_of_service: str
    search: dict[str, Any]
    plans: list[PlanBenefit]
    status: str
    tab_status: str | None
    appointment_note: str | None
    notes_column_note: str | None
    flags: list[str] = field(default_factory=list)
    carrier_label: str | None = None
    appointment_date: str | None = None
    appointment_time: str | None = None
    id_mismatch_detail: dict[str, Any] | None = None
    raw_portal_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "patient": self.patient,
            "dob": self.dob,
            "date_of_service": self.date_of_service,
            "search": self.search,
            "plans": [p.to_dict() for p in self.plans],
            "status": self.status,
            "tab_status": self.tab_status,
            "appointment_note": self.appointment_note,
            "notes_column_note": self.notes_column_note,
            "flags": list(self.flags),
        }
        if self.carrier_label is not None:
            record["carrier_label"] = self.carrier_label
        if self.appointment_date is not None:
            record["appointment_date"] = self.appointment_date
        if self.appointment_time is not None:
            record["appointment_time"] = self.appointment_time
        if self.id_mismatch_detail is not None:
            record["id_mismatch_detail"] = self.id_mismatch_detail
        if self.raw_portal_text is not None:
            record["raw_portal_text"] = self.raw_portal_text
        return record
