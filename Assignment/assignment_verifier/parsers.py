"""Parsers, VSP member-ID hunter, carrier/employer routers, and edge-case classifiers (§1.3, §2, §3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .models import (
    ClFitBenefit,
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    SvBenefit,
)

OCCUPATIONAL_KEYWORDS_RE = re.compile(
    r"\b(?:occupational|vdt|computer\s+vision|computer\s+glasses|video\s+display)\b",
    re.IGNORECASE,
)

# Practice-format dated note ending in -D or -A (§3.18 & §4.2)
PRACTICE_VERIFIED_NOTE_RE = re.compile(
    r"(?:^|\n)\s*\d{1,2}/\d{1,2}/\d{2,4}\s+.+?-[AD]\s*(?:$|\n)",
    re.IGNORECASE,
)

# Explicit ID / SSN patterns inside free-text TAB notes/symptoms/insurance name (§2.2)
LABELED_ID_PATTERNS = (
    re.compile(r"\b(?:member\s*(?:id|#|no\.?|number)|id)\s*[:#-]?\s*([A-Za-z0-9]{4,20})\b", re.IGNORECASE),
    re.compile(r"\b(?:ssn|last\s*4|last4)\s*[:#-]?\s*(\d{4})\b", re.IGNORECASE),
    re.compile(
        r"\b(?:vsp|spectera|uhc|superior|davis|metlife|avesis|nva|vba|gvs|heritage|nations|aflac)"
        r"(?:\s+vision|\s+choice|\s+signature)?\s*[:#-]?\s*(\d{4,15})\b",
        re.IGNORECASE,
    ),
)

# Tokens inside notes that look like benefit codes, dates, phones, or store ID and must NOT be mistaken for IDs
NOTE_SHORTHAND_TOKEN_RE = re.compile(
    r"^(?:E\d+|F\d+|SV\d+|CLS\d+|CLE\d+|OPT\d+|9669)$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class CarrierRouting:
    route: str  # "vcp" | "no_portal" | "out_of_scope"
    canonical_carrier: str  # JSON "carrier" field, e.g. "VSP", "SPECTERA", "Superior"
    vcp_carrier_option: str | None  # VCP dropdown label (§1.3)
    notes_col_label: str  # Notes column carrier label (§4.2 & §4.4)
    is_vsp: bool = False
    is_versant: bool = False  # §1.3 / §3.10 Davis & Superior run on Versant


def parse_date(value: str | date | None) -> date | None:
    """Parse common portal and input date strings into a date object."""
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = value.strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {value!r}")


def parse_subscriber_dob(value: str | date | None) -> tuple[date | None, bool]:
    """Parse subscriber DOB while detecting VCP's 01/01/1900 ('1/1/00') system default (§2.5 & §3.11).

    Returns `(parsed_date_or_none, is_default_1900)`.
    """
    if value is None:
        return None, False
    if isinstance(value, date):
        if value == date(1900, 1, 1):
            return None, True
        return value, False

    cleaned = value.strip()
    if not cleaned:
        return None, False

    if cleaned in {"01/01/1900", "1/1/1900", "1900-01-01", "01/01/00", "1/1/00"}:
        return None, True

    parsed = parse_date(cleaned)
    if parsed == date(1900, 1, 1):
        return None, True
    return parsed, False


def format_verification_date(d: date) -> str:
    """Format leading note verification date as MM/DD/YY (matches §4.2 templates & §4.4 examples)."""
    return d.strftime("%m/%d/%y")


def format_future_eligible_date(d: date) -> str:
    """Format inline future eligibility date as M/D/YY without leading zeros (§4.2)."""
    return f"{d.month}/{d.day}/{d.strftime('%y')}"


def format_primary_dob(d: date, *, four_digit_year: bool = False) -> str:
    """Format Primary subscriber DOB (default M/D/YY e.g. 5/4/80 per Dec 14 rule; 4-digit optional)."""
    yr = str(d.year) if four_digit_year else d.strftime("%y")
    return f"{d.month}/{d.day}/{yr}"


def compute_vcp_date_span(end_date: date) -> tuple[date, date]:
    """Compute VCP 6-day search window ending with `end_date` (§2.4).

    Example from §2.4: Nov 6–12 works (`Nov 12 - 6 days = Nov 6`), Nov 6–13 is rejected (`7 days`).
    """
    start_date = end_date - timedelta(days=6)
    return start_date, end_date


def format_date_span_iso(start_date: date, end_date: date) -> str:
    return f"{start_date.isoformat()} to {end_date.isoformat()}"


def classify_carrier(
    carrier: str | None,
    primary_insurance_name: str | None = None,
) -> CarrierRouting:
    """Route carrier per §0, §1.3, and §3.9."""
    combined = " ".join(p.strip() for p in (carrier, primary_insurance_name) if p and p.strip())
    low = combined.lower()

    if not low:
        # Default to VSP only if explicitly empty? Better: treat blank as needing review unless named,
        # or VSP if caller passed nothing. Let's check keywords carefully:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="VSP",
            vcp_carrier_option="VSP (TARGET OPTICAL)",
            notes_col_label="VSP",
            is_vsp=True,
        )

    # FEP Blue is Davis (§1.3 & Dec 14 rule — must check BEFORE BCBS / Blue)
    if "fep" in low and ("blue" in low or "davis" in low):
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Davis",
            vcp_carrier_option="FEP (Davis TO)",
            notes_col_label="Davis",
            is_versant=True,
        )

    # §0, §1.3 & Dec 14 rule: EyeMed / Humana / Aetna / Cigna / Anthem Blue View check EyeMed first
    if any(k in low for k in ("eyemed", "humana", "aetna", "cigna", "blue view", "anthem")):
        if "humana" in low:
            label = "Humana Vision"
        elif "aetna" in low:
            label = "Aetna"
        elif "cigna" in low:
            label = "Cigna"
        else:
            label = "EyeMed"
        return CarrierRouting(
            route="out_of_scope",
            canonical_carrier=label,
            vcp_carrier_option=None,
            notes_col_label=label,
        )

    # §1.3 & §3.9 Non-FEP, non-Blue-View BCBS has no portal -> status: no_portal, flag: verify_by_phone
    if any(k in low for k in ("bcbs", "blue cross", "blue shield", "bluecross", "blueshield")):
        return CarrierRouting(
            route="no_portal",
            canonical_carrier="BCBS",
            vcp_carrier_option=None,
            notes_col_label="BCBS",
        )

    # §1.3 VCP Carriers (exact #carrierCombo labels confirmed Dec 1, 2026)
    if "vsp" in low or "eyefinity" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="VSP",
            vcp_carrier_option="VSP (TARGET OPTICAL)",
            notes_col_label="VSP",
            is_vsp=True,
        )
    if any(k in low for k in ("spectera", "united healthcare", "unitedhealthcare", "uhc")):
        return CarrierRouting(
            route="vcp",
            canonical_carrier="SPECTERA",
            vcp_carrier_option="UNITED HEALTH CARE (SPECTERA)",
            notes_col_label="Spectera",
        )
    if "superior" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Superior",
            vcp_carrier_option="Superior Vision",
            notes_col_label="Superior",
            is_versant=True,
        )
    if "davis" in low:
        davis_opt = "FEP (Davis TO)" if "fep" in low else "DAVIS (NON FEP TO)"
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Davis",
            vcp_carrier_option=davis_opt,
            notes_col_label="Davis",
            is_versant=True,
        )
    if "metlife" in low or "met life" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="MetLife",
            vcp_carrier_option="METLIFE (Target)",
            notes_col_label="MetLife",
        )
    if "aflac" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Aflac Savings",
            vcp_carrier_option="Aflac Savings",
            notes_col_label="Aflac",
        )
    if "avesis" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Avesis",
            vcp_carrier_option="Avesis",
            notes_col_label="Avesis",
        )
    if "community eyecare" in low or re.search(r"\bcec\b", low):
        return CarrierRouting(
            route="vcp",
            canonical_carrier="CEC",
            vcp_carrier_option="Community Eyecare (CEC)",
            notes_col_label="CEC",
        )
    if "gvs" in low or "general vision" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="GVS",
            vcp_carrier_option="GVS DIRECT",
            notes_col_label="GVS",
        )
    if "heritage" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Heritage Vision",
            vcp_carrier_option="HERITAGE VISION",
            notes_col_label="Heritage",
        )
    if "nations" in low:
        return CarrierRouting(
            route="vcp",
            canonical_carrier="Nations",
            vcp_carrier_option="NATIONS BENEFITS",
            notes_col_label="Nations",
        )
    if re.search(r"\bnva\b|national\s+vision\s+administrators", low):
        return CarrierRouting(
            route="vcp",
            canonical_carrier="NVA",
            vcp_carrier_option="NVA (CIAO ONLY)",
            notes_col_label="NVA",
        )
    if re.search(r"\bvba\b|vision\s+benefits\s+of\s+america", low):
        return CarrierRouting(
            route="vcp",
            canonical_carrier="VBA",
            vcp_carrier_option="VBA (Routine Vision)",
            notes_col_label="VBA",
        )

    raw_clean = (carrier or primary_insurance_name or "Unknown").strip()
    return CarrierRouting(
        route="vcp",
        canonical_carrier=raw_clean,
        vcp_carrier_option=raw_clean,
        notes_col_label=raw_clean,
    )


def _is_all_zeros(token: str) -> bool:
    stripped = re.sub(r"[\s-]+", "", token)
    return bool(stripped) and set(stripped) == {"0"}


def _clean_direct_id(raw: str | None, *, allow_zeros: bool) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    # Strip trailing/leading punctuation
    cleaned = cleaned.strip("#:;,. ")
    if not cleaned:
        return None
    if not any(ch.isdigit() for ch in cleaned):
        return None
    if _is_all_zeros(cleaned):
        return cleaned if allow_zeros else None
    # If full SSN XXX-XX-1234 was entered, keep last 4 for SSN fields or full alphanumeric ID
    ssn_match = re.fullmatch(r"\d{3}-\d{2}-(\d{4})", cleaned)
    if ssn_match:
        last4 = ssn_match.group(1)
        return None if (_is_all_zeros(last4) and not allow_zeros) else last4
    return cleaned


def _extract_id_from_free_text(
    text: str | None,
    *,
    allow_bare_trailing_digits: bool = False,
) -> str | None:
    """Extract an embedded member ID or SSN last-4 from Primary Insurance Name, Notes, or Symptoms (§2.2)."""
    if not text or not text.strip():
        return None

    # Scrub dates (e.g. 12/01/26, 5/4/1980) and phone numbers (e.g. 408-555-1234) first so their digits aren't matched
    scrubbed = re.sub(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", " ", text)
    scrubbed = re.sub(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b", " ", scrubbed)

    for pattern in LABELED_ID_PATTERNS:
        for m in pattern.finditer(scrubbed):
            cand = m.group(1).strip()
            if _is_all_zeros(cand):
                continue
            if NOTE_SHORTHAND_TOKEN_RE.match(cand):
                continue
            return cand

    if allow_bare_trailing_digits:
        # Scrub benefit shorthand tokens (e.g. E10/50, SV50, F70, CLS105) before matching trailing/bare IDs
        clean_scrub = re.sub(r"\b(?:E|F|SV|CLS|CLE|OPT)\d+(?:/\d+)?\b", " ", scrubbed, flags=re.IGNORECASE)
        for m in re.finditer(r"(\d{4,15})\b", clean_scrub):
            cand = m.group(1).strip()
            if _is_all_zeros(cand) or cand == "9669":
                continue
            return cand

    return None


def hunt_member_id(
    patient: PatientInput,
    routing: CarrierRouting,
) -> tuple[str | None, str]:
    """Hunt across ALL TAB fields for a member ID or SSN last-4 (§2.2 & §3.1).

    Checks: Member Number, Subscriber/Patient SSN last 4, Primary Insurance Name
    (e.g. 'VSP 5231'), Group Number, Patient Notes (and existing_note), Symptoms.

     Rules:
      - For VSP dependents, subscriber's SSN last 4 takes priority when present (§2.2).
      - For VSP: NEVER use 0000 (§2.2 & §3.1). Returns `(None, "missing")` if nothing valid is found.
      - For non-VSP plans: if no ID is found anywhere, returns `("0000", "zeros_fallback")` (§2.2 & §2.3).
    """
    allow_zeros = not routing.is_vsp

    # 1. §2.2 & live VCP: For VSP, prefer valid 4-digit SSN last-4 (subscriber first, then patient)
    # because VCP's VSP (TARGET OPTICAL) form requires Last 4 of SSN *.
    if routing.is_vsp:
        sub_ssn = _clean_direct_id(patient.subscriber_ssn_last4, allow_zeros=False)
        if sub_ssn and len(sub_ssn) == 4 and sub_ssn.isdigit():
            return sub_ssn, "subscriber_ssn_last4"
        pat_ssn = _clean_direct_id(patient.ssn_last4, allow_zeros=False)
        if pat_ssn and len(pat_ssn) == 4 and pat_ssn.isdigit():
            return pat_ssn, "ssn_last4"

    # 2. Direct Member Number
    mem = _clean_direct_id(patient.member_id, allow_zeros=allow_zeros)
    if mem:
        return mem, "member_id"

    # 3. Subscriber SSN last 4 / Patient SSN last 4
    sub_ssn = _clean_direct_id(patient.subscriber_ssn_last4, allow_zeros=allow_zeros)
    if sub_ssn:
        return sub_ssn, "subscriber_ssn_last4"

    pat_ssn = _clean_direct_id(patient.ssn_last4, allow_zeros=allow_zeros)
    if pat_ssn:
        return pat_ssn, "ssn_last4"

    # 4. Primary Insurance Name (e.g. "VSP 5231", "VSP5231", trailing digits)
    ins_id = _extract_id_from_free_text(
        patient.primary_insurance_name, allow_bare_trailing_digits=True
    )
    if ins_id:
        return ins_id, "primary_insurance_name"

    # 5. Group Number (staff occasionally enter member ID / last 4 in Group Number)
    grp = _clean_direct_id(patient.group_number, allow_zeros=False)
    if grp:
        return grp, "group_number"

    # 6. Patient Notes & existing TAB note
    for field_name, note_txt in (
        ("patient_notes", patient.patient_notes),
        ("existing_note", patient.existing_note),
    ):
        found = _extract_id_from_free_text(note_txt)
        if found:
            return found, field_name

    # 7. Symptoms box
    sym_id = _extract_id_from_free_text(patient.symptoms)
    if sym_id:
        return sym_id, "symptoms"

    # 7b. Prior appointments / history notes (Dec 14 rule: check before need_id)
    prior_id = _extract_id_from_free_text(
        patient.prior_appointment_notes, allow_bare_trailing_digits=True
    )
    if prior_id:
        return prior_id, "prior_appointment_notes"

    # 8. Non-VSP plans may try zeros (§2.2 & §2.3); VSP MUST NEVER search with 0000 (§2.2 & §3.1)
    if not routing.is_vsp:
        return "0000", "zeros_fallback"

    return None, "missing"


def resolve_subscriber_employer(patient: PatientInput, routing: CarrierRouting) -> str:
    """Resolve required VCP Subscriber Employer field (§2.3).

    - If TAB / intake provides an employer, use it.
    - Superior Vision: default to 'work'.
    - Other carriers: default to 'Unknown'.
    """
    if patient.subscriber_employer and patient.subscriber_employer.strip():
        return patient.subscriber_employer.strip()
    if routing.canonical_carrier == "Superior":
        return "work"
    return "Unknown"


def normalize_assignment_plan_name(plan_name: str, routing: CarrierRouting) -> str:
    """Format assignment plan name per §2.5 & §4.2.

    - Keep specific VCP plan name verbatim (e.g. 'SPECTERA IM', 'SPECTERA U6', 'SPECTERA 7P').
    - Spectera is labelled 'SPECTERA' only, never 'UHC/SPECTERA' or 'United Healthcare (Spectera)'.
    """
    cleaned = " ".join(plan_name.strip().split())
    if routing.canonical_carrier == "SPECTERA":
        cleaned = re.sub(
            r"^(?:uhc\s*/\s*spectera|uhc\s+spectera|united\s+healthcare\s*\(\s*spectera\s*\)|"
            r"united\s+healthcare\s*[-/]?\s*spectera)\b",
            "SPECTERA",
            cleaned,
            flags=re.IGNORECASE,
        )
        if not cleaned:
            return "SPECTERA"
    return cleaned


def normalize_person_name_case(raw: str) -> str:
    """Convert ALL-CAPS or all-lowercase portal/TAB names like 'TIFFANY UYEN' or 'chen, maria' into title case."""
    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        return ""

    def _fix_part(seg: str) -> str:
        return "-".join(p.title() if (p.isupper() or p.islower()) else p for p in seg.split("-"))

    parts: list[str] = []
    for token in cleaned.split(" "):
        if token.endswith(","):
            parts.append(_fix_part(token[:-1]) + ",")
        else:
            parts.append(_fix_part(token))
    return " ".join(parts)


def format_subscriber_last_first(
    subscriber_raw: str | None,
    *,
    fallback_first: str | None = None,
    fallback_last: str | None = None,
) -> str | None:
    """Format subscriber name as '<Last>, <First>' in normal case (§4.2 & §4.4 Example 3)."""
    if subscriber_raw and subscriber_raw.strip():
        cleaned = re.sub(r"\(\s*self\s*\)", "", subscriber_raw, flags=re.IGNORECASE).strip()
        if cleaned.lower() == "self" or not cleaned:
            return None
        if "," in cleaned:
            last_p, first_p = [p.strip() for p in cleaned.split(",", 1)]
            return f"{normalize_person_name_case(last_p)}, {normalize_person_name_case(first_p)}"
        tokens = cleaned.split()
        if len(tokens) >= 2:
            first_p = " ".join(tokens[:-1])
            last_p = tokens[-1]
            return f"{normalize_person_name_case(last_p)}, {normalize_person_name_case(first_p)}"
        return normalize_person_name_case(cleaned)

    if fallback_first and fallback_last:
        return f"{normalize_person_name_case(fallback_last)}, {normalize_person_name_case(fallback_first)}"
    return None


def is_subscriber_different_from_patient(
    patient: PatientInput,
    plan_subscriber: str | None,
) -> bool:
    """Determine if the plan subscriber is a different primary member (dependent patient, §2.1 & §4.2)."""
    if plan_subscriber and plan_subscriber.strip():
        cleaned = plan_subscriber.strip()
        if re.search(r"\bself\b", cleaned, re.IGNORECASE):
            return False
        pat_first = _norm_alpha(patient.first_name)
        pat_last = _norm_alpha(patient.last_name)
        if "," in cleaned:
            sub_last_raw, sub_first_raw = cleaned.split(",", 1)
            sub_first = _norm_alpha(sub_first_raw)
            sub_last = _norm_alpha(sub_last_raw)
        else:
            toks = cleaned.split()
            sub_first = _norm_alpha(" ".join(toks[:-1])) if len(toks) >= 2 else _norm_alpha(cleaned)
            sub_last = _norm_alpha(toks[-1]) if len(toks) >= 2 else ""

        if sub_last == pat_last and first_name_compatible(patient.first_name, sub_first):
            return False
        return True

    return patient.has_distinct_subscriber_in_input


def check_already_verified_state(patient: PatientInput) -> tuple[bool, bool]:
    """Check §3.18 already-verified state.

    Returns `(skip_already_verified, approved_with_old_staff_note)`.
    """
    if not patient.existing_tab_status:
        return False, False
    if patient.existing_tab_status.strip().lower() != "approved":
        return False, False

    if patient.existing_note and PRACTICE_VERIFIED_NOTE_RE.search(patient.existing_note):
        return True, False

    if patient.existing_note and patient.existing_note.strip():
        return False, True
    return False, False


def should_skip_not_found_recheck(patient: PatientInput) -> bool:
    """Check §3.8: if patient was `not_found` on a previous run, re-check ONLY if something changed in TAB."""
    if not patient.previous_run_status:
        return False
    if patient.previous_run_status.strip().lower() != "not_found":
        return False

    if patient.tab_changed_since_last_check is not None:
        return not patient.tab_changed_since_last_check

    if patient.previous_tab_fingerprint:
        return patient.compute_tab_fingerprint() == patient.previous_tab_fingerprint

    return True


def is_occupational_plan(plan_name: str, benefit_level: str | None = None) -> bool:
    """Detect §3.15 occupational / VDT / computer-vision plan to ignore completely."""
    combined = f"{plan_name or ''} {benefit_level or ''}"
    return bool(OCCUPATIONAL_KEYWORDS_RE.search(combined))


def _norm_alpha(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", s.strip().lower())


def first_name_compatible(tab_first: str, portal_first: str) -> bool:
    """Handle §2.5 & §3.13 two-first-names portal quirk (e.g. TAB 'Tiffany' vs VCP 'TIFFANY UYEN')."""
    tf = _norm_alpha(tab_first)
    pf = _norm_alpha(portal_first)
    if not tf or not pf:
        return True
    if tf == pf:
        return True
    tf_tokens = tf.split()
    pf_tokens = pf.split()
    if tf_tokens[0] == pf_tokens[0]:
        return True
    if pf.startswith(tf + " ") or tf.startswith(pf + " "):
        return True
    return False


def has_extra_portal_first_name(tab_first: str, portal_first: str | None) -> bool:
    """True when portal first name carries an extra given name beyond TAB (e.g. 'TIFFANY UYEN' vs 'Tiffany')."""
    if not portal_first or not portal_first.strip():
        return False
    tf = _norm_alpha(tab_first)
    pf = _norm_alpha(portal_first)
    return bool(pf and tf and pf != tf and len(pf.split()) > len(tf.split()))


def _to_num(raw: str) -> int | float:
    val = float(raw)
    return int(val) if val.is_integer() else val


def _extract_number(text: str | None) -> int | float | None:
    if not text:
        return None
    if re.search(r"\bcovered\s+in\s+full\b|\bno\s+copay\b", text, re.IGNORECASE):
        return 0
    m = re.search(r"\$?\s*(\d+(?:\.\d+)?)", text)
    if not m:
        return None
    return _to_num(m.group(1))


def _extract_copay_dollar(text: str | None) -> int | float | None:
    """Extract a dollar copay while ignoring percentage discounts (e.g. '15% off')."""
    if not text:
        return None
    if re.search(r"\bcovered\s+in\s+full\b|\bno\s+copay\b", text, re.IGNORECASE):
        return 0
    m_labeled = re.search(
        r"\$\s*(\d+(?:\.\d+)?)\s*(?:copay|cpy)\b|(?:copay|cpy)\s*:?\s*\$?\s*(\d+(?:\.\d+)?)(?!\s*%)",
        text,
        re.IGNORECASE,
    )
    if m_labeled:
        return _to_num(next(g for g in m_labeled.groups() if g is not None))
    m_dollar = re.search(r"\$\s*(\d+(?:\.\d+)?)(?!\s*%)", text)
    if m_dollar:
        return _to_num(m_dollar.group(1))
    scrubbed = re.sub(r"\b(?:after\s+)?\d+(?:\.\d+)?\s*%(?:\s*(?:off|discount))?", " ", text, flags=re.IGNORECASE)
    m_bare = re.search(r"\b(\d+(?:\.\d+)?)\b", scrubbed)
    return _to_num(m_bare.group(1)) if m_bare else None


def _extract_allowance_dollar(text: str | None) -> int | float | None:
    """Extract a dollar allowance ONLY, ignoring '% discount' / 'after 15%' text."""
    if not text:
        return None
    m_allow = re.search(
        r"\$\s*(\d+(?:\.\d+)?)\s*allow(?:ance)?\b|allow(?:ance)?\s*(?:of\s*)?\$\s*(\d+(?:\.\d+)?)",
        text,
        re.IGNORECASE,
    )
    if m_allow:
        return _to_num(next(g for g in m_allow.groups() if g is not None))
    # Any dollar amount NOT immediately preceded by 'copay'/'cpy' and NOT followed by '%'
    for m_dollar in re.finditer(r"(?:(copay|cpy)\s*:?\s*)?\$\s*(\d+(?:\.\d+)?)(?!\s*%)", text, re.IGNORECASE):
        if m_dollar.group(1):
            continue
        return _to_num(m_dollar.group(2))
    scrubbed = re.sub(r"\b(?:after\s+)?\d+(?:\.\d+)?\s*%(?:\s*(?:off|discount))?", " ", text, flags=re.IGNORECASE)
    scrubbed = re.sub(r"\b(?:copay|cpy)\s*:?\s*\d+(?:\.\d+)?", " ", scrubbed, flags=re.IGNORECASE)
    m_bare = re.search(r"\b(\d+(?:\.\d+)?)\b", scrubbed)
    return _to_num(m_bare.group(1)) if m_bare else None


def parse_vcp_exam_fields(
    *,
    eligible_text: str | None,
    copay_text: str | None,
    reimbursement_text: str | None = None,
    next_eligible_text: str | date | None = None,
    is_vsp: bool = False,
) -> ExamBenefit:
    """Parse VCP exam copay, VSP reimbursement (e.g. '$10 / $45' or separate fields), eligibility, and next date."""
    combined = " ".join(p for p in (eligible_text, copay_text) if p)
    low = combined.lower()

    eligible: bool
    future_elig_from_col: date | None = None
    if eligible_text and eligible_text.strip():
        el_low = eligible_text.strip().lower()
        positive_kw = bool(
            re.search(r"\b(?:yes|eligible|true|active|y|authorized|available)\b", el_low)
        )
        negative_kw = bool(
            re.search(r"\b(?:no|not\s+eligible|ineligible|false|inactive|n)\b", el_low)
        )
        m_el_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", el_low)
        if m_el_dt and not (positive_kw and not negative_kw):
            # VCP places a future eligibility date directly in the 'Member is Eligible?' column (e.g. '01/01/2027').
            eligible = False
            future_elig_from_col = parse_date(m_el_dt.group(1))
        elif el_low in {"yes", "eligible", "true", "active", "y", "authorized", "available"}:
            eligible = True
        elif el_low in {"no", "not eligible", "ineligible", "false", "inactive", "n"}:
            eligible = False
        else:
            eligible = not negative_kw
    else:
        eligible = not bool(re.search(r"\bnot\s+eligible\b|\bineligible\b|\binactive\b", low))

    copay: int | float | None = None
    reimbursement: int | float | None = None

    # Support VCP live detail formats & combined '$10 / $45':
    #   - "Copay $10 and $45 Allowance"
    #   - "VSP EXAM $45 ALLOW $10 CPY TARGET"
    #   - "$10 / $45" or "10/45"
    if copay_text:
        copay_and_allow_m = re.search(
            r"copay\s*\$?\s*(\d+(?:\.\d+)?)\s*(?:and|&|/)\s*\$?\s*(\d+(?:\.\d+)?)\s*allow(?:ance)?",
            copay_text,
            re.IGNORECASE,
        )
        allow_then_cpy_m = re.search(
            r"\$?\s*(\d+(?:\.\d+)?)\s*allow(?:ance)?\s*\$?\s*(\d+(?:\.\d+)?)\s*(?:cpy|copay)",
            copay_text,
            re.IGNORECASE,
        )
        slash_m = re.search(r"\$?\s*(\d+(?:\.\d+)?)\s*/\s*\$?\s*(\d+(?:\.\d+)?)", copay_text)
        if copay_and_allow_m:
            copay = _to_num(copay_and_allow_m.group(1))
            if is_vsp:
                reimbursement = _to_num(copay_and_allow_m.group(2))
        elif allow_then_cpy_m:
            copay = _to_num(allow_then_cpy_m.group(2))
            if is_vsp:
                reimbursement = _to_num(allow_then_cpy_m.group(1))
        elif slash_m and is_vsp:
            copay = _to_num(slash_m.group(1))
            reimbursement = _to_num(slash_m.group(2))
        else:
            copay = _extract_copay_dollar(copay_text)

    if is_vsp and reimbursement is None and reimbursement_text:
        reimbursement = _extract_allowance_dollar(reimbursement_text)

    next_dt = parse_date(next_eligible_text) or future_elig_from_col
    if next_dt is None and not eligible and combined:
        m_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", combined)
        if m_dt:
            next_dt = parse_date(m_dt.group(1))

    return ExamBenefit(
        eligible=eligible,
        copay=copay,
        reimbursement=reimbursement if is_vsp else None,
        next_eligible=next_dt,
    )


def parse_vcp_allowance_benefit(
    kind: str,
    amount_text: str | None,
    eligible_text: str | None = None,
    next_eligible_text: str | date | None = None,
) -> FrameBenefit | ContactsBenefit | None:
    """Parse VCP Frame or Contacts allowance + per-benefit eligibility/date (§2.5 & §3.17).

    Always extracts dollar allowance ONLY and ignores '% discount' text.
    """
    if not any((amount_text, eligible_text, next_eligible_text)):
        return None
    amt = _extract_allowance_dollar(amount_text)
    next_dt = parse_date(next_eligible_text)
    elig = True
    if eligible_text and eligible_text.strip():
        el_low = eligible_text.strip().lower()
        m_el_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", el_low)
        if el_low in {"no", "not eligible", "ineligible", "false", "n"}:
            elig = False
        elif m_el_dt and not re.search(r"\b(?:yes|eligible|true|active|y|authorized|available)\b", el_low):
            elig = False
            next_dt = next_dt or parse_date(m_el_dt.group(1))
    elif next_dt is not None:
        elig = False

    if kind == "frame":
        return FrameBenefit(allowance=amt, eligible=elig, next_eligible=next_dt)
    return ContactsBenefit(allowance=amt, eligible=elig, next_eligible=next_dt)


def parse_vcp_sv_benefit(
    copay_text: str | None,
    eligible_text: str | None = None,
    next_eligible_text: str | date | None = None,
) -> SvBenefit | None:
    """Parse VCP Single Vision (SV) lens copay + per-benefit eligibility/date (§2.5 & §3.17)."""
    if not any((copay_text, eligible_text, next_eligible_text)):
        return None
    copay = _extract_copay_dollar(copay_text)
    next_dt = parse_date(next_eligible_text)
    elig = True
    if eligible_text and eligible_text.strip():
        el_low = eligible_text.strip().lower()
        m_el_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", el_low)
        if el_low in {"no", "not eligible", "ineligible", "false", "n"}:
            elig = False
        elif m_el_dt and not re.search(r"\b(?:yes|eligible|true|active|y|authorized|available)\b", el_low):
            elig = False
            next_dt = next_dt or parse_date(m_el_dt.group(1))
    elif next_dt is not None:
        elig = False
    return SvBenefit(copay=copay, eligible=elig, next_eligible=next_dt)


def parse_vcp_cle_benefit(
    value_text: str | None,
    eligible_text: str | None = None,
    next_eligible_text: str | date | None = None,
) -> ClFitBenefit | None:
    """Parse VCP / assignment Contact Lens Fit & Follow-up (CLE) benefit.

    Handles:
      - Two-part standard/premium: '$55 / 10% off retail' -> 55/90%, '$0 / UC-$60', '$40 / $0'
      - Flat fit allowance on assignment plans: '$60 allowance' / 'Up to $60' -> flat_allowance=60
    Returns None when no numeric figure can be parsed (never emit bare 'CLE').
    """
    if not any((value_text, eligible_text, next_eligible_text)):
        return None

    next_dt = parse_date(next_eligible_text)
    elig = True
    if eligible_text and eligible_text.strip():
        el_low = eligible_text.strip().lower()
        m_el_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", el_low)
        if el_low in {"no", "not eligible", "ineligible", "false", "n"}:
            elig = False
        elif m_el_dt and not re.search(r"\b(?:yes|eligible|true|active|y|authorized|available)\b", el_low):
            elig = False
            next_dt = next_dt or parse_date(m_el_dt.group(1))
    elif next_dt is not None:
        elig = False

    raw = " ".join((value_text or "").strip().split())
    if not raw:
        return None

    # Two-part slash format: e.g. "$55 / 10% off retail", "$0 / UC-$60", "$40 / $0"
    if "/" in raw:
        std_part, prem_part = [p.strip() for p in raw.split("/", 1)]
        std_copay = _extract_copay_dollar(std_part)
        std_is_pct = False
        if std_copay is None:
            m_std_off = re.search(r"(\d+(?:\.\d+)?)\s*%\s*off\b", std_part, re.IGNORECASE)
            m_std_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", std_part)
            if re.search(r"\b(?:not\s+covered|no\s+coverage)\b|\bn/a\b", std_part, re.IGNORECASE):
                std_copay = 100
                std_is_pct = True
            elif m_std_off:
                std_copay = _to_num(str(100.0 - float(m_std_off.group(1))))
                std_is_pct = True
            elif m_std_pct:
                std_copay = _to_num(m_std_pct.group(1))
                std_is_pct = True

        prem_pct: int | float | None = None
        prem_allowance: int | float | None = None
        prem_copay: int | float | None = None
        prem_uc_allowance: int | float | None = None

        m_off = re.search(r"(\d+(?:\.\d+)?)\s*%\s*off\b", prem_part, re.IGNORECASE)
        m_of_ret = re.search(r"(\d+(?:\.\d+)?)\s*%\s*of\s+(?:retail|balance)", prem_part, re.IGNORECASE)
        m_uc = re.search(
            r"(?:uc|u\s*&\s*c|usual\s*(?:&|and)\s*customary)\s*-\s*\$?\s*(\d+(?:\.\d+)?)"
            r"|(?:usual\s*(?:&|and)\s*customary|u\s*&\s*c)\s*(?:less|minus)\s*\$?\s*(\d+(?:\.\d+)?)"
            r"|balance\s+over\s*\$?\s*(\d+(?:\.\d+)?)",
            prem_part,
            re.IGNORECASE,
        )
        if m_off:
            prem_pct = _to_num(str(100.0 - float(m_off.group(1))))
            m_less = re.search(r"(?:less|minus|-)\s*\$\s*(\d+(?:\.\d+)?)|\$\s*(\d+(?:\.\d+)?)\s*allow", prem_part, re.IGNORECASE)
            if m_less:
                prem_allowance = _to_num(next(g for g in m_less.groups() if g is not None))
        elif m_of_ret:
            prem_pct = _to_num(m_of_ret.group(1))
            m_less = re.search(r"(?:less|minus|-)\s*\$\s*(\d+(?:\.\d+)?)", prem_part, re.IGNORECASE)
            if m_less:
                prem_allowance = _to_num(m_less.group(1))
        elif m_uc:
            prem_uc_allowance = _to_num(next(g for g in m_uc.groups() if g is not None))
        else:
            prem_copay = _extract_copay_dollar(prem_part)

        if std_copay is not None and (
            prem_pct is not None or prem_uc_allowance is not None or prem_copay is not None
        ):
            return ClFitBenefit(
                standard_copay=std_copay,
                premium_pct=prem_pct,
                premium_allowance=prem_allowance,
                premium_copay=prem_copay,
                premium_uc_allowance=prem_uc_allowance,
                standard_is_pct=std_is_pct,
                eligible=elig,
                next_eligible=next_dt,
            )
        return None

    # Flat allowance on assignment plans (e.g. "$60 allowance" / "Up to $60")
    flat_amt = _extract_allowance_dollar(raw)
    if flat_amt is not None:
        return ClFitBenefit(
            flat_allowance=flat_amt,
            eligible=elig,
            next_eligible=next_dt,
        )
    return None
