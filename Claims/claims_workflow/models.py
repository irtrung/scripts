"""Typed data models for the insurance claims workflow (§0–§4)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any


@dataclass(slots=True)
class ProviderInfo:
    """Provider and clinic metadata (§0, §1.7, §2.2)."""

    name: str = "David N. Nguyen"
    display_name: str = "Dr. David Nguyen, OD"
    store_id: str = "9669"
    address: str = "533 Coleman Ave, San Jose, CA 95110"


@dataclass(slots=True)
class RevInvoice:
    """One row from RevolutionEHR Accounting > Invoices (Pending or Authorized CSV)."""

    invoice_number: str
    patient_name: str
    dos: date
    status: str  # "Pending", "Authorized", "PAID"
    active: bool = True
    payer: str = ""
    exam_code: str = ""  # "92004", "92014", or ""
    other_codes: list[str] = field(default_factory=list)
    balance_due: Decimal = Decimal("0.00")
    write_off: Decimal = Decimal("0.00")
    total_charge: Decimal = Decimal("0.00")
    gender: str = ""
    subscriber_name: str = ""
    has_secondary_insurance: bool = False
    missing_fields: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["dos"] = self.dos.isoformat()
        data["balance_due"] = str(self.balance_due)
        data["write_off"] = str(self.write_off)
        data["total_charge"] = str(self.total_charge)
        return data


@dataclass(slots=True)
class FilingExtractRow:
    """Patient benefit/extract details from filing-extract markdown or VCP detail page (§1.8, §1.9)."""

    patient_name: str
    dos: date
    plan_name: str = ""
    plan_id: str = ""
    carrier: str = ""
    member_id: str = ""
    auth: str = ""
    dob: date | None = None
    dob_source: str = ""  # "vcp", "extract", "tab", "rev", ""
    exam_copay: Decimal | None = None
    exam_allowance: Decimal | None = None
    subscriber_name: str = ""
    is_dependent: bool = False
    tab_member_id: str = ""
    vcp_eligible: bool | None = True
    benefits_unclear: bool = False
    raw_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["dos"] = self.dos.isoformat()
        data["dob"] = self.dob.isoformat() if self.dob else None
        data["exam_copay"] = str(self.exam_copay) if self.exam_copay is not None else None
        data["exam_allowance"] = (
            str(self.exam_allowance) if self.exam_allowance is not None else None
        )
        return data


@dataclass(slots=True)
class IgnoreEntry:
    """Private ignore-list entry (§3.1, stored in git-ignored ignore-list.json)."""

    patient: str = ""
    dos: str = ""
    rev_invoice: str = ""
    reason: str = ""
    date: str = ""
    category: str = ""
    notes: str = ""

    def is_active_matcher(self) -> bool:
        """Blank placeholder rows (all identifying keys empty) must never match."""
        return bool(
            self.patient.strip() or self.dos.strip() or self.rev_invoice.strip()
        )


@dataclass(slots=True)
class EyeMedClaimRecord:
    """Claim record observed on EyeMed Claim Search, Submitted Requests, or Detail page."""

    claim_number: str
    ref_number: str = ""
    patient_name: str = ""
    dos: date | None = None
    member_id: str = ""
    plan_type: str = "assignment"  # "assignment" or "eyemed"
    group_id: str = ""
    group_label: str = ""
    status: str = ""  # Pending Payment, Paid, Not Submitted, Adjusted, Denied, Rejected, Voided
    entry_date: date | None = None
    payment_date: date | None = None
    usual_charge: Decimal = Decimal("0.00")
    discount: Decimal = Decimal("0.00")
    eyemed_paid: Decimal = Decimal("0.00")
    member_resp: Decimal = Decimal("0.00")
    disbursement_id: str = ""
    rev_invoice_number: str = ""
    raw_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["dos"] = self.dos.isoformat() if self.dos else None
        data["entry_date"] = self.entry_date.isoformat() if self.entry_date else None
        data["payment_date"] = self.payment_date.isoformat() if self.payment_date else None
        data["usual_charge"] = str(self.usual_charge)
        data["discount"] = str(self.discount)
        data["eyemed_paid"] = str(self.eyemed_paid)
        data["member_resp"] = str(self.member_resp)
        return data


@dataclass(slots=True)
class FiledClaimOutcome:
    """One filed (or voided-and-resubmitted) assignment claim in §4.3."""

    pass_number: int  # 1 or 2
    patient_name: str
    dos: date
    exam_code: str
    plan_carrier: str
    claim_number: str
    ref_number: str
    group_id: str
    group_label: str
    auth: str
    pos_insurance: Decimal = Decimal("0.00")
    pos_member: Decimal = Decimal("0.00")
    pos_write_off: Decimal = Decimal("0.00")
    rev_invoice_number: str = ""
    authorized_verified: bool = False
    voided_claim_number: str = ""


@dataclass(slots=True)
class PaymentPostingOutcome:
    """One recorded RevolutionEHR payment in §4.4."""

    claim_number: str
    patient_name: str
    dos: date
    eyemed_paid: Decimal
    member_resp: Decimal
    rev_invoice_number: str
    invoice_summary: str
    rev_payment_entered: Decimal
    balance_after: Decimal
    payment_date: date
    within_ten_dollar_note: str = ""
    verified_paid: bool = False


@dataclass(slots=True)
class FlagItem:
    """Flag section item (§4.6)."""

    title: str
    summary: str
    details: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ErrorItem:
    """Errored / not-filed claim item (§4.7)."""

    patient_name: str
    plan: str
    dos: date | None
    rev_invoice_number: str
    amount: Decimal
    group_id: str
    ref_number: str
    error_text: str
    step_name: str
    claim_status: str = "Not Submitted"
    rev_status: str = "Pending"


@dataclass(slots=True)
class DeviationItem:
    """Deviation / variance note (§4.8)."""

    patient_name: str
    claim_number: str
    message: str


@dataclass(slots=True)
class AlreadyFiledItem:
    """Verified already-filed claim (§4.9)."""

    patient_name: str
    dos: date | None
    claim_number: str
    member_id: str
    rev_invoice_number: str
    status: str = "Pending Payment"
    entry_date: date | None = None
    authorized_verified: bool = False


@dataclass(slots=True)
class StillOpenItem:
    """Remaining open/unfiled/skipped item (§4.10)."""

    message: str


@dataclass(slots=True)
class SkippedIgnoreItem:
    """Item skipped per private ignore-list.json (§3.1)."""

    patient_name: str
    dos: str
    rev_invoice_number: str
    reason: str
    context: str = ""


@dataclass(slots=True)
class PaidCheckSummary:
    """Summary of EyeMed Claim Search Paid checks (§4.5)."""

    assignment_paid_total: int = 0
    assignment_filter_prefix: str = ""
    assignment_filter_count: int = 0
    prior_assignment_date: str = ""
    prior_assignment_total: int = 0
    prior_assignment_paid_count: int = 0
    claim_number_paid_count: int = 0
    claim_number_pending_count: int = 0
    claim_number_adjusted_count: int = 0
    matched_posted_count: int = 0
    unmatched_paid_count: int = 0
    authorized_export_range: str = ""


@dataclass(slots=True)
class PaymentBatchPlan:
    """One combined RevolutionEHR payment batch grouped by (payer, payment_date) (§1.5, §2.4)."""

    payer: str
    payment_date: date
    items: list[dict[str, Any]] = field(default_factory=list)
    total_amount: Decimal = Decimal("0.00")


@dataclass(slots=True)
class PlannedAction:
    """One planned write action recorded during --dry-run-live without mutating portals."""

    stage: str
    action: str
    patient_name: str
    dos: date | None
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ClaimsRunReport:
    """Complete run output model rendered to claims-filed-YYYY-MM-DD.md (§4)."""

    run_date: date
    run_type: str = "One-off run"
    time_window: str = ""
    provider: ProviderInfo = field(default_factory=ProviderInfo)
    pass1_dos_range: str = ""
    pass2_dos_range: str = ""
    is_dry_run: bool = False
    filed_claims: list[FiledClaimOutcome] = field(default_factory=list)
    payments_recorded: list[PaymentPostingOutcome] = field(default_factory=list)
    paid_check: PaidCheckSummary = field(default_factory=PaidCheckSummary)
    flags: list[FlagItem] = field(default_factory=list)
    errors: list[ErrorItem] = field(default_factory=list)
    deviations: list[DeviationItem] = field(default_factory=list)
    already_filed: list[AlreadyFiledItem] = field(default_factory=list)
    still_open: list[StillOpenItem] = field(default_factory=list)
    skipped_ignore: list[SkippedIgnoreItem] = field(default_factory=list)
    dry_run_actions: list[PlannedAction] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
