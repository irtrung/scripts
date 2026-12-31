"""Pure deterministic business rules for EyeMed assignment claims, Rev auth, and payments (§0–§3)."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from .io_loader import names_match, parse_flexible_date
from .models import (
    EyeMedClaimRecord,
    FilingExtractRow,
    IgnoreEntry,
    PaymentBatchPlan,
    ProviderInfo,
    RevInvoice,
)

_TEN_DOLLARS = Decimal("10.00")
_EXAM_CHARGE = Decimal("100.00")
_ASSIGNMENT_PAYOUT_DAYS = 14
_DETAIL_CHECK_PREFIXES = ("99",)
_DETAIL_CHECK_CODES = {"92250", "92310", "92311", "92312", "92313", "CL", "CLFIT"}

_EYEMED_CARRIERS = ("eyemed", "humana", "anthem blue view", "microsoft general")
_OTHER_PORTAL_CARRIERS = ("always vision", "alwaysvision", "alwayscare")
_ASSIGNMENT_CARRIERS = (
    "vsp",
    "spectera",
    "united healthcare",
    "uhc",
    "davis",
    "metlife",
    "superior",
    "fep",
    "blue cross",
    "bcbs",
    "avesis",
    "nva",
    "vba",
)

_DUMMY_NAME_MARKERS = {
    ("jane", "doe"),
    ("john", "smith"),
    ("alice", "roe"),
    ("bob", "baker"),
    ("jane", "roe"),
    ("tom", "baker"),
    ("test", "patient"),
    ("fake", "patient"),
}
_DUMMY_STRING_MARKERS = ("fake", "dummy", "9001000000", "2001000000", "34400000", "1840999")


def is_dummy_test_data(
    *,
    patient_name: str = "",
    member_id: str = "",
    group_id: str = "",
    invoice_number: str = "",
) -> bool:
    """Detect fictitious/dummy test data so live runs never submit a test claim (§3 hard stop)."""
    from .io_loader import parse_name_parts

    first, last = parse_name_parts(patient_name)
    if (first, last) in _DUMMY_NAME_MARKERS:
        return True
    combined = " ".join([patient_name, member_id, group_id, invoice_number]).lower()
    return any(marker in combined for marker in _DUMMY_STRING_MARKERS)


def match_ignore_list(
    ignore_entries: list[IgnoreEntry],
    *,
    patient_name: str = "",
    dos: date | None = None,
    rev_invoice: str = "",
) -> IgnoreEntry | None:
    """Return matching private ignore entry (§3.1), or None.

    Blank placeholder entries (patient, dos, and rev_invoice all empty) never match.
    """
    inv_clean = (rev_invoice or "").strip()
    for entry in ignore_entries:
        if not entry.is_active_matcher():
            continue

        entry_inv = entry.rev_invoice.strip()
        entry_pat = entry.patient.strip()
        entry_dos = parse_flexible_date(entry.dos) if entry.dos.strip() else None

        if entry_inv:
            if inv_clean and entry_inv == inv_clean:
                if entry_dos is not None and dos is not None and entry_dos != dos:
                    continue
                return entry
            # If entry specifies a specific invoice number, don't match an unrelated invoice
            if inv_clean:
                continue

        if entry_pat and patient_name:
            if not names_match(entry_pat, patient_name):
                continue
            if entry_dos is not None:
                if dos is None or entry_dos != dos:
                    continue
            if entry_inv and entry_inv != inv_clean:
                continue
            return entry

    return None


def classify_plan_category(payer_or_plan: str, *, aetna_id_required: bool = False) -> str:
    """Classify plan as 'eyemed', 'aetna', 'other_portal', or 'assignment' (§0)."""
    text = (payer_or_plan or "").strip().lower()
    if any(tok in text for tok in _OTHER_PORTAL_CARRIERS):
        return "other_portal"
    if "aetna" in text:
        return "aetna" if aetna_id_required else "eyemed"
    if any(tok in text for tok in _EYEMED_CARRIERS):
        return "eyemed"
    if any(tok in text for tok in _ASSIGNMENT_CARRIERS):
        return "assignment"
    return "assignment"


def resolve_metlife_fallback(plan_name: str, metlife_found: bool, vsp_plan: str) -> str:
    """If MetLife is requested and no MetLife plan is found, fall back to VSP (§0)."""
    if "metlife" in (plan_name or "").lower() and not metlife_found:
        return vsp_plan or "VSP"
    return plan_name


def select_rev_invoice_for_auth(
    invoices: list[RevInvoice],
    patient_name: str,
    dos: date,
    exam_code: str = "",
) -> tuple[RevInvoice | None, str]:
    """Match a Rev invoice strictly by patient name + DOS, using exam code as tiebreaker (§1.4, §3)."""
    matches = [
        inv
        for inv in invoices
        if inv.active and inv.dos == dos and names_match(inv.patient_name, patient_name)
    ]
    if not matches:
        return (None, "no_rev_invoice")
    if len(matches) == 1:
        return (matches[0], "ok")

    if exam_code:
        by_code = [inv for inv in matches if inv.exam_code == exam_code]
        if len(by_code) == 1:
            return (by_code[0], "ok")
    return (None, "ambiguous_duplicate_invoice")


def build_filing_payload(
    invoice: RevInvoice,
    extract: FilingExtractRow | None,
    vcp_detail: FilingExtractRow | None,
    *,
    provider: ProviderInfo,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate filing prerequisites and build the exact EyeMed assignment claim payload (§2.2, §3).

    Returns (payload_or_None, reasons_or_flags).
    """
    flags: list[str] = []

    if invoice.has_secondary_insurance:
        return (None, ["secondary_insurance_hold"])

    if invoice.exam_code not in ("92004", "92014"):
        return (None, ["missing_or_invalid_rev_exam_code"])

    if invoice.other_codes:
        return (None, [f"other_cpt_codes_hold:{','.join(invoice.other_codes)}"])

    source = vcp_detail or extract
    if source is None:
        return (None, ["vcp_not_found"])

    if source.vcp_eligible is False:
        return (None, ["vcp_not_eligible"])

    if source.benefits_unclear:
        flags.append("needs_assignment_group_search")

    # DOB from VCP detail page (preferred); live TAB fallback sets vcp_detail.dob directly
    dob = vcp_detail.dob if (vcp_detail and vcp_detail.dob) else None
    if dob is None and extract and extract.dob and extract.dob_source == "vcp":
        dob = extract.dob
    if dob is None:
        return (None, ["missing_vcp_dob"])

    plan_name = (vcp_detail.plan_name if vcp_detail and vcp_detail.plan_name else source.plan_name)
    group_id = (vcp_detail.plan_id if vcp_detail and vcp_detail.plan_id else source.plan_id)
    if not plan_name or not group_id:
        return (None, ["missing_vcp_plan_or_group_id"])
    if (
        "vsp" in plan_name.lower()
        and re.search(r"\bcontacts?\b", plan_name, re.IGNORECASE)
        and not re.search(r"\bexam\b", plan_name, re.IGNORECASE)
    ):
        return (None, ["non_exam_plan_hold"])

    carrier = (vcp_detail.carrier if vcp_detail and vcp_detail.carrier else source.carrier) or plan_name
    carrier_lower = carrier.lower()
    if "vsp" in carrier_lower or "vsp" in plan_name.lower():
        auth = "1"
    else:
        auth = (vcp_detail.auth if vcp_detail and vcp_detail.auth else source.auth).strip()
        if not auth:
            if "spectera" in carrier_lower:
                return (None, ["missing_spectera_auth"])
            return (None, ["missing_assignment_auth"])

    member_id = (vcp_detail.member_id if vcp_detail and vcp_detail.member_id else source.member_id).strip()
    if not member_id:
        return (None, ["missing_member_id"])

    if source.tab_member_id and source.tab_member_id != member_id:
        flags.append(f"tab_member_id_mismatch:{source.tab_member_id}!={member_id}")

    gender = invoice.gender.strip() if invoice.gender.strip() else "Female"
    subscriber = source.subscriber_name or invoice.subscriber_name
    if source.is_dependent and subscriber:
        relation = "Dependent"
    else:
        relation = "Self"
        subscriber = ""

    payload = {
        "provider_name": provider.name,
        "provider_address": provider.address,
        "patient_name": invoice.patient_name,
        "dos": invoice.dos,
        "dob": dob,
        "exam_code": invoice.exam_code,
        "exam_charge": _EXAM_CHARGE,
        "usual_charge": _EXAM_CHARGE,
        "diagnosis": "H52.13",
        "gender": gender,
        "relation": relation,
        "subscriber_name": subscriber,
        "auth": auth,
        "member_id": member_id,
        "plan_name": plan_name,
        "group_id": group_id,
        "carrier": carrier,
        "rev_invoice_number": invoice.invoice_number,
    }
    return (payload, flags)


def check_wrong_plan(filed_claim: EyeMedClaimRecord, vcp_detail: FilingExtractRow) -> bool:
    """Return True if an already-filed claim used a different group/Plan ID than VCP (§2.5)."""
    filed_group = (filed_claim.group_id or "").strip()
    vcp_group = (vcp_detail.plan_id or "").strip()
    if not filed_group or not vcp_group:
        return False
    return filed_group != vcp_group


def invoice_requires_detail_check(invoice: RevInvoice) -> bool:
    """Return True if invoice has CL fitting, 99xxx, or 92250 codes (§2.4)."""
    for code in invoice.other_codes:
        upper = code.strip().upper()
        if upper in _DETAIL_CHECK_CODES or any(upper.startswith(p) for p in _DETAIL_CHECK_PREFIXES):
            return True
    return False


def evaluate_payment_match(
    claim: EyeMedClaimRecord,
    authorized_invoices: list[RevInvoice],
) -> dict[str, Any]:
    """Evaluate a Claim Search record against active Authorized Rev invoices (§2.4, §3).

    Applies the $10.00 variance rule uniformly to all invoices (exam-only and multi-code):
    |EyeMed paid - Rev balance| <= $10.00 posts full Rev balance; > $10.00 holds.
    Dec 16 finding: claims listed as 'Pending Payment' that carry a non-empty
    disbursement_id on detail view are treated as Paid.
    """
    status_norm = claim.status.strip().lower()
    if status_norm in ("denied", "rejected"):
        return {"action": "hold_denied_or_rejected", "claim": claim}
    effectively_paid = status_norm == "paid" or (
        status_norm == "pending payment" and bool(claim.disbursement_id.strip())
    )
    if not effectively_paid:
        return {"action": "skip_not_paid", "claim": claim}

    if claim.dos is None:
        return {"action": "no_matching_invoice", "claim": claim}

    matches = [
        inv
        for inv in authorized_invoices
        if inv.active
        and inv.status.strip().lower() == "authorized"
        and inv.dos == claim.dos
        and names_match(inv.patient_name, claim.patient_name)
    ]
    if not matches:
        return {"action": "no_matching_invoice", "claim": claim}

    if len(matches) > 1:
        return {"action": "hold_ambiguous_invoice", "claim": claim, "matches": matches}

    invoice = matches[0]
    if invoice.has_secondary_insurance:
        return {"action": "hold_secondary", "claim": claim, "invoice": invoice}

    needs_detail = invoice_requires_detail_check(invoice)
    diff = abs(claim.eyemed_paid - invoice.balance_due)
    signed_diff = invoice.balance_due - claim.eyemed_paid

    if diff > _TEN_DOLLARS:
        return {
            "action": "hold_variance_over_10",
            "claim": claim,
            "invoice": invoice,
            "diff": diff,
            "needs_detail_check": needs_detail,
        }

    note = ""
    if diff > Decimal("0.00"):
        direction = "below" if signed_diff > Decimal("0.00") else "above"
        note = (
            f"{invoice.patient_name.split(',')[0]}: EyeMed paid was ${diff:.2f} {direction} "
            f"the Rev balance — within the $10 rule, so the full Rev balance was posted."
        )

    return {
        "action": "post_rev_balance",
        "claim": claim,
        "invoice": invoice,
        "amount_to_post": invoice.balance_due,
        "within_ten_dollar_note": note,
        "needs_detail_check": needs_detail,
    }


def is_assignment_claim_overdue(claim: EyeMedClaimRecord, as_of: date) -> bool:
    """Assignment claims take ~2 weeks; do not flag overdue before 14 days (§0)."""
    if claim.plan_type != "assignment":
        return False
    if claim.status.strip().lower() == "paid":
        return False
    ref_date = claim.entry_date or claim.dos
    if ref_date is None:
        return False
    return (as_of - ref_date).days >= _ASSIGNMENT_PAYOUT_DAYS


def compute_assignment_detail_totals(
    usual: Decimal,
    discount: Decimal,
    eyemed_reimbursement: Decimal,
) -> dict[str, Decimal]:
    """Compute Assignment detail totals (§1.6 step 5)."""
    total_payment_to_provider = (usual - discount).quantize(Decimal("0.01"))
    calculated_member_payment = (total_payment_to_provider - eyemed_reimbursement).quantize(
        Decimal("0.01")
    )
    return {
        "total_payment_to_provider": total_payment_to_provider,
        "calculated_member_payment": calculated_member_payment,
    }


def find_extract_no_shows(
    extract_rows: list[FilingExtractRow],
    rev_invoices: list[RevInvoice],
) -> list[FilingExtractRow]:
    """Identify patients in extract/printouts who have NO Rev CSV invoice (never bill, §1.9, §3)."""
    no_shows: list[FilingExtractRow] = []
    for row in extract_rows:
        has_inv = any(
            inv.dos == row.dos and names_match(inv.patient_name, row.patient_name)
            for inv in rev_invoices
        )
        if not has_inv:
            no_shows.append(row)
    return no_shows


VSP_EXAM_GROUP_MAP: dict[tuple[int, int], tuple[str, str]] = {
    (50, 0): ("1840183", "VSP EXAM $50 ALLOW $0 CPY TARGET"),
    (45, 0): ("1840325", "VSP EXAM $45 ALLOW $0 CPY TARGET"),
    (50, 5): ("1840186", "VSP EXAM $50 ALLOW $5 CPY TARGET"),
    (45, 10): ("1840328", "VSP EXAM $45 ALLOW $10 CPY TARGET"),
    (50, 10): ("1840189", "VSP EXAM $50 ALLOW $10 CPY TARGET"),
    (55, 10): ("1840327", "VSP EXAM $55 ALLOW $10 CPY TARGET"),
    (45, 15): ("1840330", "VSP EXAM $45 ALLOW $15 CPY TARGET"),
    (40, 20): ("1840256", "VSP EXAM $40 ALLOW $20 CPY TARGET"),
    (50, 20): ("1840198", "VSP EXAM $50 ALLOW $20 CPY TARGET"),
    (45, 25): ("1840181", "VSP EXAM $45 ALLOW $25 CPY TARGET"),
    (50, 25): ("1840207", "VSP EXAM $50 ALLOW $25 CPY TARGET"),
}

SPECTERA_GROUP_MAP: dict[str, tuple[str, str]] = {
    "7P": ("1814130", "SPECTERA 7P"),
}


def parse_tab_plan_note(
    note_text: str,
    *,
    patient_name: str,
    dos: date,
    dob: date | None = None,
    carrier_hint: str = "",
) -> dict[str, Any]:
    """Parse read-only TAB appointment notes as a fallback when VCP is missing/ineligible.

    Returns {"vcp_alt_name": str, "dob": date | None, "extract_row": FilingExtractRow | None}.
    Never invents Auth "1" for non-VSP carriers.
    """
    text = " ".join((note_text or "").replace("\r", "\n").splitlines())
    raw_text = note_text or ""

    alt_match = re.search(r"VCP\s+name\s*:\s*([^\n.;]+)", raw_text, re.IGNORECASE)
    vcp_alt_name = alt_match.group(1).strip() if alt_match else ""

    id_match = re.search(r"\bID\s*[:=#]?\s*([A-Za-z0-9-]{4,})\b", text, re.IGNORECASE)
    member_id = id_match.group(1).strip() if id_match else ""

    auth_match = re.search(r"\bAuth\s*[:=#]?\s*([A-Za-z0-9-]{1,})\b", text, re.IGNORECASE)
    auth = auth_match.group(1).strip() if auth_match else ""

    sub_match = re.search(
        r"\bPrimary\s+([A-Za-z][A-Za-z' ,.-]+?)(?=\s+\d{1,2}/\d{1,2}/\d{2,4}|\.|;|\n|$)",
        raw_text,
        re.IGNORECASE,
    )
    subscriber_name = sub_match.group(1).strip(" ,.") if sub_match else ""
    is_dependent = bool(subscriber_name and not names_match(subscriber_name, patient_name))

    combined_carrier = f"{text} {carrier_hint}".lower()
    is_vsp = "vsp" in combined_carrier

    extract_row: FilingExtractRow | None = None
    if is_vsp:
        copay_val: int | None = None
        m_e = re.search(r"\bE(\d{1,3})\b", text, re.IGNORECASE)
        if m_e:
            copay_val = int(m_e.group(1))
        else:
            m_cpy = re.search(r"\$(\d{1,3})\s*(?:exam\s*)?copay\b", text, re.IGNORECASE)
            if m_cpy:
                copay_val = int(m_cpy.group(1))
        if copay_val is not None:
            allow = 55 - copay_val
            if (allow, copay_val) == (55, 0):
                allow = 50
            mapped = VSP_EXAM_GROUP_MAP.get((allow, copay_val))
            if mapped is not None:
                plan_id, plan_name = mapped
                benefits_unclear = False
            else:
                plan_id = ""
                plan_name = f"VSP EXAM ${allow} ALLOW ${copay_val} CPY TARGET"
                benefits_unclear = True
            extract_row = FilingExtractRow(
                patient_name=patient_name,
                dos=dos,
                carrier="VSP",
                plan_name=plan_name,
                plan_id=plan_id,
                member_id=member_id,
                auth="1",
                dob=dob,
                dob_source="tab" if dob is not None else "",
                subscriber_name=subscriber_name,
                is_dependent=is_dependent,
                vcp_eligible=True,
                benefits_unclear=benefits_unclear,
            )
    elif member_id and auth:
        carrier_label = (carrier_hint or "").strip() or "Assignment"
        plan_name = carrier_label
        plan_id = ""
        benefits_unclear = True
        if "spectera" in combined_carrier:
            matched_code = ""
            for code in SPECTERA_GROUP_MAP:
                if re.search(rf"\b{re.escape(code)}\b", text, re.IGNORECASE):
                    matched_code = code
                    break
            if matched_code:
                plan_id, plan_name = SPECTERA_GROUP_MAP[matched_code]
                benefits_unclear = False
            else:
                m_spec = re.search(
                    r"\bspectera\s+([0-9][A-Za-z]|[A-Za-z][0-9])\b",
                    text,
                    re.IGNORECASE,
                )
                if m_spec:
                    plan_name = f"SPECTERA {m_spec.group(1).upper()}"
        extract_row = FilingExtractRow(
            patient_name=patient_name,
            dos=dos,
            carrier=carrier_label,
            plan_name=plan_name,
            plan_id=plan_id,
            member_id=member_id,
            auth=auth,
            dob=dob,
            dob_source="tab" if dob is not None else "",
            subscriber_name=subscriber_name,
            is_dependent=is_dependent,
            vcp_eligible=True,
            benefits_unclear=benefits_unclear,
        )

    return {
        "vcp_alt_name": vcp_alt_name,
        "dob": dob,
        "extract_row": extract_row,
    }


def _normalize_payment_payer(raw_payer: str, default_payer: str = "Eyemed") -> str:
    cleaned = (raw_payer or "").strip()
    if not cleaned:
        return default_payer
    if "aetna" in cleaned.lower():
        return "Aetna"
    if classify_plan_category(cleaned) == "eyemed" or "eyemed" in cleaned.lower():
        return "Eyemed"
    return cleaned


def group_payments_into_batches(
    decisions: list[dict[str, Any]],
    *,
    as_of_date: date,
    default_payer: str = "Eyemed",
) -> list[PaymentBatchPlan]:
    """Group `post_rev_balance` payment decisions by `(payer, payment_date)` (§1.5, §2.4)."""
    batches: dict[tuple[str, date], PaymentBatchPlan] = {}
    for dec in decisions:
        if dec.get("action") != "post_rev_balance":
            continue
        claim: EyeMedClaimRecord = dec["claim"]
        inv: RevInvoice = dec["invoice"]
        amount: Decimal = dec["amount_to_post"]
        pay_date = claim.payment_date or as_of_date
        payer = _normalize_payment_payer(inv.payer, default_payer=default_payer)
        key = (payer, pay_date)
        if key not in batches:
            batches[key] = PaymentBatchPlan(payer=payer, payment_date=pay_date)
        batch = batches[key]
        batch.items.append(dec)
        batch.total_amount = (batch.total_amount + amount).quantize(Decimal("0.01"))
    return list(batches.values())
