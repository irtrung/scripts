"""Parsers and classifiers for portal text, dates, addresses, insurers, and search rows."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from .models import (
    ClFitBenefit,
    ContactsBenefit,
    DecliningBalance,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SearchRowSummary,
    SvBenefit,
)

# Abbreviations allowed to remain uppercase per §4.2 ("no all caps anywhere")
ALLOWED_ACRONYMS = frozenset(
    {
        "EM",
        "CLE",
        "F",
        "SV",
        "CLS",
        "OPT",
        "OOP",
        "DIF",
        "ID",
        "PPO",
        "HMO",
        "EPO",
        "POS",
        "BVV",
        "FS",
        "EP",
        "CUST",
        "EMB",
        "EX",
        "FI",
        "CDI",
        "ASO",
        "LG",
        "VOL",
        "HP",
        "BCBS",
        "IBM",
        "J&J",
        "II",
        "III",
        "IV",
        "USA",
        "US",
        "CA",
        "LLC",
        "INC",
        "LLP",
    }
)

OUT_OF_SCOPE_ASSIGNMENT_INSURERS = (
    "vsp",
    "eyefinity",
    "spectera",
    "superior",
    "davis",
    "metlife",
)

OCCUPATIONAL_KEYWORDS_RE = re.compile(
    r"\b(?:occupational|safety)\b",
    re.IGNORECASE,
)

ALREADY_VERIFIED_NOTE_RE = re.compile(
    r"(?:^|\n)\s*\d{1,2}/\d{1,2}/\d{2,4}\s+EM\b.+?-[AD]\s*(?:$|\n)",
    re.IGNORECASE,
)

US_STATE_ABBREVS = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
        "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
        "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
        "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
        "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
        "DC",
    }
)

US_STATE_NAMES_NON_CA = frozenset(
    {
        "ALABAMA", "ALASKA", "ARIZONA", "ARKANSAS", "COLORADO", "CONNECTICUT",
        "DELAWARE", "FLORIDA", "GEORGIA", "HAWAII", "IDAHO", "ILLINOIS",
        "INDIANA", "IOWA", "KANSAS", "KENTUCKY", "LOUISIANA", "MAINE",
        "MARYLAND", "MASSACHUSETTS", "MICHIGAN", "MINNESOTA", "MISSISSIPPI",
        "MISSOURI", "MONTANA", "NEBRASKA", "NEVADA", "NEW HAMPSHIRE",
        "NEW JERSEY", "NEW MEXICO", "NEW YORK", "NORTH CAROLINA",
        "NORTH DAKOTA", "OHIO", "OKLAHOMA", "OREGON", "PENNSYLVANIA",
        "RHODE ISLAND", "SOUTH CAROLINA", "SOUTH DAKOTA", "TENNESSEE",
        "TEXAS", "UTAH", "VERMONT", "VIRGINIA", "WASHINGTON",
        "WEST VIRGINIA", "WISCONSIN", "WYOMING", "DISTRICT OF COLUMBIA",
    }
)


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


def format_verification_date(d: date) -> str:
    """Format leading note verification date as MM/DD/YY (matches §4.2 templates & §4.4 examples)."""
    return d.strftime("%m/%d/%y")


def format_future_eligible_date(d: date) -> str:
    """Format inline future eligibility date as M/D/YY without leading zeros (§4.2 & §4.4)."""
    return f"{d.month}/{d.day}/{d.strftime('%y')}"


def normalize_plan_name_case(name: str) -> str:
    """Strip trailing group IDs and normalize ALL-CAPS plan words while preserving acronyms (§4.2)."""
    cleaned = " ".join(name.strip().split())
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned).strip()
    if not cleaned:
        return ""
    tokens = cleaned.split(" ")
    out: list[str] = []
    for tok in tokens:
        stripped = tok.strip("(),-/")
        if stripped.upper() in ALLOWED_ACRONYMS:
            # Preserve punctuation around acronym
            out.append(re.sub(re.escape(stripped), stripped.upper(), tok, count=1))
        elif stripped.isupper() and len(stripped) > 1:
            out.append(tok.title())
        else:
            out.append(tok)
    return " ".join(out)


def classify_tab_insurer(tab_insurer: str | None) -> str:
    """Classify input insurer per §0 routing rules.

    Returns:
      - 'eyemed': EyeMed, Humana Vision, Anthem Blue View, Microsoft General, or blank
      - 'aetna_check_eyemed_first': TAB says Aetna (check EyeMed first; if not found -> out of scope)
      - 'cigna_check_eyemed_first': TAB says Cigna (check EyeMed first; if not found -> out of scope)
      - 'out_of_scope': VSP, Spectera, Superior, Davis, MetLife, Eyefinity
    """
    if not tab_insurer or not tab_insurer.strip():
        return "eyemed"
    lowered = tab_insurer.strip().lower()
    if "aetna" in lowered:
        return "aetna_check_eyemed_first"
    if "cigna" in lowered:
        return "cigna_check_eyemed_first"
    for keyword in OUT_OF_SCOPE_ASSIGNMENT_INSURERS:
        if keyword in lowered:
            return "out_of_scope"
    return "eyemed"


def is_already_verified(patient: PatientInput) -> bool:
    """Detect §3.17: patient is already Approved in TAB with a dated EM note."""
    if not patient.existing_tab_status or not patient.existing_note:
        return False
    if patient.existing_tab_status.strip().lower() != "approved":
        return False
    return bool(ALREADY_VERIFIED_NOTE_RE.search(patient.existing_note))


def is_occupational_plan(plan_name: str, benefit_level: str | None = None) -> bool:
    """Detect §2.4 / §3.18 occupational or VDT computer-vision plans to ignore completely."""
    combined = f"{plan_name or ''} {benefit_level or ''}"
    return bool(OCCUPATIONAL_KEYWORDS_RE.search(combined))


def is_out_of_state_address(address: str | None, home_state: str = "CA") -> bool:
    """Return True if member address is outside California (§2.3, §3.15)."""
    if not address or not address.strip():
        return False
    upper = address.strip().upper()
    home = home_state.upper()

    # Match ', ST 12345' or ' ST 12345' or trailing ', ST' / ' ST'
    state_zip_match = re.search(
        r"(?:,\s*|\s+)([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?\b|\s*$)", upper
    )
    if state_zip_match:
        st = state_zip_match.group(1)
        if st in US_STATE_ABBREVS:
            return st != home

    if "CALIFORNIA" in upper and home == "CA":
        return False
    for state_name in US_STATE_NAMES_NON_CA:
        if re.search(rf"\b{re.escape(state_name)}\b", upper):
            return True
    return False


def _extract_first_dollar(text: str) -> int | float | None:
    if re.search(r"\bcovered\s+in\s+full\b|\bno\s+copay\b", text, re.IGNORECASE):
        return 0
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)", text)
    if not m:
        return None
    val = float(m.group(1))
    return int(val) if val.is_integer() else val


def parse_exam_text(
    text: str,
    eligible: bool | None = None,
    frequency: str | None = None,
    next_eligible: str | date | None = None,
) -> ExamBenefit:
    """Parse raw Exam benefit text from the EyeMed Routine tab."""
    lower = text.lower()
    if eligible is None:
        eligible = not bool(
            re.search(
                r"\bnot\s+eligible\b|\bineligible\b|\binactive\b|\bnot\s+covered\b|\bnot\s+offered\b|\bno\s+coverage\b|\bmaterials\s+only\b|\bno\s+exam\b",
                lower,
            )
        )
    next_dt = parse_date(next_eligible)
    if next_dt is None and not eligible:
        m_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", text)
        if m_dt:
            next_dt = parse_date(m_dt.group(1))
    copay = _extract_first_dollar(text)
    copay_is_pct = False
    not_covered = False
    if copay is None:
        m_off = re.search(r"(\d+(?:\.\d+)?)\s*%\s*off\b", text, re.IGNORECASE)
        m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
        if m_off:
            pct_val = 100.0 - float(m_off.group(1))
            copay = int(pct_val) if pct_val.is_integer() else pct_val
            copay_is_pct = True
        elif m_pct:
            pct_val = float(m_pct.group(1))
            copay = int(pct_val) if pct_val.is_integer() else pct_val
            copay_is_pct = True
        elif not eligible and next_dt is None and re.search(
            r"\b(?:not\s+covered|not\s+offered|no\s+coverage|materials\s+only|no\s+exam)\b",
            lower,
        ):
            not_covered = True
    return ExamBenefit(
        eligible=eligible,
        copay=copay,
        frequency=frequency,
        next_eligible=next_dt,
        copay_is_pct=copay_is_pct,
        not_covered=not_covered,
    )


def parse_cle_text(standard_text: str, premium_text: str) -> ClFitBenefit:
    """Parse Contact Lens Fit (CLE) standard and premium strings per §2.4.

    Crucial rule (§2.4):
      - '10% off retail' means the patient pays 90% -> premium_pct = 90 (NEVER 10).
      - '10% off retail less $55 allowance' -> premium_pct = 90, premium_allowance = 55.
      - '$0' / 'Covered in full' on premium -> premium_copay = 0, premium_pct = None ('0/0').
      - 'Not covered' / '100% of retail' on standard -> standard_copay = 100, standard_is_pct = True ('100%/...').
    """
    std_copay = _extract_first_dollar(standard_text)
    std_is_pct = False
    if std_copay is None:
        std_low = standard_text.lower()
        m_std_off = re.search(r"(\d+(?:\.\d+)?)\s*%\s*off\b", standard_text, re.IGNORECASE)
        m_std_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", standard_text)
        if re.search(r"\b(?:not\s+covered|no\s+coverage)\b|\bn/a\b", std_low):
            std_copay = 100
            std_is_pct = True
        elif m_std_off:
            pct_v = 100.0 - float(m_std_off.group(1))
            std_copay = int(pct_v) if pct_v.is_integer() else pct_v
            std_is_pct = True
        elif m_std_pct:
            pct_v = float(m_std_pct.group(1))
            std_copay = int(pct_v) if pct_v.is_integer() else pct_v
            std_is_pct = True
        else:
            m_num = re.search(r"\b(\d+(?:\.\d+)?)\b", standard_text)
            if m_num:
                v = float(m_num.group(1))
                std_copay = int(v) if v.is_integer() else v

    prem_pct: int | float | None = None
    prem_allowance: int | float | None = None
    prem_copay: int | float | None = None
    prem_uc_allowance: int | float | None = None

    # Check '<X>% off retail' -> patient pays (100 - X)%
    m_off = re.search(r"(\d+(?:\.\d+)?)\s*%\s*off\b", premium_text, re.IGNORECASE)
    m_of_retail = re.search(
        r"(\d+(?:\.\d+)?)\s*%\s*of\s+(?:retail|balance)", premium_text, re.IGNORECASE
    )

    if m_off:
        discount = float(m_off.group(1))
        patient_pays = 100.0 - discount
        prem_pct = int(patient_pays) if patient_pays.is_integer() else patient_pays
        m_less = re.search(
            r"(?:less|minus|-)\s*\$\s*(\d+(?:\.\d+)?)", premium_text, re.IGNORECASE
        )
        if not m_less:
            m_less = re.search(
                r"\$\s*(\d+(?:\.\d+)?)\s*allowance", premium_text, re.IGNORECASE
            )
        if m_less:
            allow_v = float(m_less.group(1))
            prem_allowance = int(allow_v) if allow_v.is_integer() else allow_v
    elif m_of_retail:
        pct_v = float(m_of_retail.group(1))
        prem_pct = int(pct_v) if pct_v.is_integer() else pct_v
        m_less = re.search(
            r"(?:less|minus|-)\s*\$\s*(\d+(?:\.\d+)?)", premium_text, re.IGNORECASE
        )
        if m_less:
            allow_v = float(m_less.group(1))
            prem_allowance = int(allow_v) if allow_v.is_integer() else allow_v
    else:
        m_uc = re.search(
            r"(?:usual\s*(?:&|and)\s*customary|u\s*&\s*c)\s*(?:less|minus|-)\s*\$\s*(\d+(?:\.\d+)?)"
            r"|balance\s+over\s*\$\s*(\d+(?:\.\d+)?)"
            r"|up\s+to\s*\$\s*(\d+(?:\.\d+)?)\s*(?:allowance)?",
            premium_text,
            re.IGNORECASE,
        )
        m_allow_only = None
        if not m_uc and not re.search(r"\bcopay\b", premium_text, re.IGNORECASE):
            m_allow_only = re.search(
                r"\$\s*(\d+(?:\.\d+)?)\s*allowance|allowance\s*(?:of\s*)?\$\s*(\d+(?:\.\d+)?)",
                premium_text,
                re.IGNORECASE,
            )
        if m_uc:
            uc_raw = next(g for g in m_uc.groups() if g is not None)
            uc_v = float(uc_raw)
            prem_uc_allowance = int(uc_v) if uc_v.is_integer() else uc_v
        elif m_allow_only:
            uc_raw = next(g for g in m_allow_only.groups() if g is not None)
            uc_v = float(uc_raw)
            prem_uc_allowance = int(uc_v) if uc_v.is_integer() else uc_v
        else:
            prem_copay = _extract_first_dollar(premium_text)

    return ClFitBenefit(
        standard_copay=std_copay,
        premium_pct=prem_pct,
        premium_allowance=prem_allowance,
        premium_copay=prem_copay,
        premium_uc_allowance=prem_uc_allowance,
        standard_is_pct=std_is_pct,
    )


def parse_frame_text(
    text: str,
    eligible: bool = True,
    next_eligible: str | date | None = None,
) -> FrameBenefit:
    """Parse Frame benefit text (§2.3 & §2.4)."""
    next_dt = parse_date(next_eligible)
    m_allow = re.search(
        r"\$\s*(\d+(?:\.\d+)?)\s*allowance|allowance\s*(?:of\s*)?\$\s*(\d+(?:\.\d+)?)|up\s+to\s*\$\s*(\d+(?:\.\d+)?)",
        text,
        re.IGNORECASE,
    )
    m_copay = re.search(r"\$\s*(\d+(?:\.\d+)?)\s*copay", text, re.IGNORECASE)
    m_over = re.search(
        r"(\d+(?:\.\d+)?)\s*%\s*off\s+balance", text, re.IGNORECASE
    )

    allowance: int | float | None = None
    if m_allow:
        v = float(next(g for g in m_allow.groups() if g is not None))
        allowance = int(v) if v.is_integer() else v

    copay: int | float | None = 0
    if m_copay:
        v = float(m_copay.group(1))
        copay = int(v) if v.is_integer() else v

    over_pct: int | float | None = None
    if m_over:
        v = float(m_over.group(1))
        over_pct = int(v) if v.is_integer() else v

    discount_only: str | None = None
    if allowance is None:
        m_disc = re.search(r"(\d+\s*%\s*off\s+retail)", text, re.IGNORECASE)
        if m_disc:
            discount_only = m_disc.group(1).lower()

    return FrameBenefit(
        allowance=allowance,
        copay=copay,
        over_allowance_pct=over_pct,
        discount_only_text=discount_only,
        eligible=eligible,
        next_eligible=next_dt,
    )


def parse_sv_text(
    text: str,
    eligible: bool = True,
    next_eligible: str | date | None = None,
) -> SvBenefit:
    """Parse Single Vision (SV) lens benefit text."""
    copay = _extract_first_dollar(text)
    discount_only: str | None = None
    if copay is None:
        m_disc = re.search(r"(\d+\s*%\s*off\s+retail)", text, re.IGNORECASE)
        if m_disc:
            discount_only = m_disc.group(1).lower()
    return SvBenefit(
        copay=copay,
        discount_only_text=discount_only,
        eligible=eligible,
        next_eligible=parse_date(next_eligible),
    )


def parse_contacts_text(
    text: str,
    conventional: str | None = None,
    disposable: str | None = None,
    medically_necessary: str | None = None,
    eligible: bool = True,
    next_eligible: str | date | None = None,
) -> ContactsBenefit:
    """Parse Contact Lenses (CLS) benefit text (§2.3 & §2.4)."""
    combined = " ".join(
        part for part in (text, conventional, disposable) if part
    )
    jnj = bool(
        re.search(
            r"\b(?:j\s*&\s*j|johnson\s*&\s*johnson)\b.*\bcovered\b|\bannual\s+supply\s+of\s+j\s*&\s*j\b",
            combined,
            re.IGNORECASE,
        )
    )
    m_allow = re.search(
        r"\$\s*(\d+(?:\.\d+)?)\s*allowance|allowance\s*(?:of\s*)?\$\s*(\d+(?:\.\d+)?)|up\s+to\s*\$\s*(\d+(?:\.\d+)?)",
        combined,
        re.IGNORECASE,
    )
    allowance: int | float | None = None
    if m_allow:
        v = float(next(g for g in m_allow.groups() if g is not None))
        allowance = int(v) if v.is_integer() else v

    m_copay = re.search(r"\$\s*(\d+(?:\.\d+)?)\s*copay", combined, re.IGNORECASE)
    copay: int | float | None = 0
    if m_copay:
        v = float(m_copay.group(1))
        copay = int(v) if v.is_integer() else v

    return ContactsBenefit(
        allowance=allowance,
        copay=copay,
        conventional=conventional,
        disposable=disposable,
        medically_necessary=medically_necessary,
        jnj_covered=jnj,
        eligible=eligible,
        next_eligible=parse_date(next_eligible),
    )


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", s.strip().lower())


def _first_name_compatible(tab_first: str, portal_first: str) -> bool:
    """Check if portal first name matches TAB first name, accounting for §3.11 two first names.

    Example (§3.11): TAB has 'Tiffany', portal has 'TIFFANY UYEN' -> True.
    Family twin case: TAB has 'Tiffany', portal has 'BRIAN' -> False.
    """
    tf = _norm_name(tab_first)
    pf = _norm_name(portal_first)
    if not tf or not pf:
        return False
    if tf == pf:
        return True
    tf_tokens = tf.split()
    pf_tokens = pf.split()
    # First token matches, or one full string is a token-prefix of the other
    if tf_tokens[0] == pf_tokens[0]:
        return True
    if pf.startswith(tf + " ") or tf.startswith(pf + " "):
        return True
    return False


_SPACE_SUFFIXES = ("jr", "sr", "iii", "ii", "iv", "v")
_CONCAT_SUFFIXES = ("iii", "ii", "iv", "jr", "sr")


def _strip_last_name_suffix(norm_last: str) -> str:
    """Strip common generational suffixes (space-separated or concatenated like 'davisiii')."""
    s = " ".join(norm_last.split())
    if not s:
        return ""
    tokens = s.split(" ")
    if len(tokens) > 1 and tokens[-1] in _SPACE_SUFFIXES:
        return " ".join(tokens[:-1]).strip()
    if len(tokens) == 1:
        for suf in _CONCAT_SUFFIXES:
            if s.endswith(suf) and len(s) - len(suf) >= 2:
                return s[: -len(suf)]
    return s


def _last_names_match(target_last: str, row_last: str) -> bool:
    """Return True if normalized last names match directly or after stripping generational suffixes."""
    if not target_last or not row_last:
        return False
    if target_last == row_last:
        return True
    t_stem = _strip_last_name_suffix(target_last)
    r_stem = _strip_last_name_suffix(row_last)
    return bool(t_stem and r_stem and t_stem == r_stem)


def build_name_search_permutations(
    first_name: str,
    last_name: str,
    max_candidates: int = 12,
) -> list[tuple[str, str]]:
    """Build prioritized (first, last) search permutations for 3+ token names.

    Returns [] for standard 2-token (or shorter) names so normal searches stay unchanged.
    """
    first_tokens = [t for t in (first_name or "").strip().split() if t]
    last_tokens = [t for t in (last_name or "").strip().split() if t]
    all_tokens = first_tokens + last_tokens
    if len(all_tokens) <= 2 or max_candidates <= 0:
        return []

    candidates: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(cand_first: str, cand_last: str) -> None:
        cf = " ".join(cand_first.split()).strip()
        cl = " ".join(cand_last.split()).strip()
        if not cf or not cl:
            return
        key = (_norm_name(cf), _norm_name(cl))
        if key in seen:
            return
        seen.add(key)
        candidates.append((cf, cl))

    # 1. First single token + last single token (and first token of multi-word last name)
    _add(all_tokens[0], all_tokens[-1])
    if len(last_tokens) > 1:
        _add(all_tokens[0], last_tokens[0])

    # 2. First single token + trailing 2-token last name
    if len(all_tokens) >= 3:
        _add(all_tokens[0], f"{all_tokens[-2]} {all_tokens[-1]}")

    # 3. First single token + each other single token from right to left
    for idx in range(len(all_tokens) - 2, 0, -1):
        _add(all_tokens[0], all_tokens[idx])

    # 4. Other single tokens as first name paired with trailing 1-token / 2-token last name
    for idx in range(1, len(all_tokens) - 1):
        _add(all_tokens[idx], all_tokens[-1])
        if len(all_tokens) >= 3 and idx < len(all_tokens) - 2:
            _add(all_tokens[idx], f"{all_tokens[-2]} {all_tokens[-1]}")

    return candidates[:max_candidates]


def _edit_distance_le_1(a: str, b: str) -> bool:
    """Return True iff Levenshtein edit distance between a and b is <= 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    # Ensure a is shorter
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


def _fuzzy_typo_match(a: str, b: str) -> bool:
    """Allow a 1-letter typo when both tokens are >= 4 chars and share their 2-letter prefix."""
    if min(len(a), len(b)) < 4:
        return False
    if a[:2] != b[:2]:
        return False
    return _edit_distance_le_1(a, b)


def filter_matching_rows(
    patient: PatientInput,
    rows: list[SearchRowSummary],
) -> tuple[list[SearchRowSummary], list[str]]:
    """Filter portal search rows for this patient (§2.1, §2.2, §2.4, §3.7, §3.10, §3.11).

    Rules enforced:
      - Last name on portal record MUST match patient's TAB last name (§2.1, §2.4, §3.11).
      - Filter out family members with different DOBs or different first names (§3.7).
      - If a row matches first+last name (or member ID) with a DIFFERENT DOB and no row
        matches TAB DOB -> report 'dob_mismatch' (§3.10).
    """
    target_last = _norm_name(patient.last_name)
    all_patient_tokens = _norm_name(patient.first_name).split() + target_last.split()
    multi_token_tail = set(all_patient_tokens[1:]) if len(all_patient_tokens) > 2 else set()
    multi_token_all = set(all_patient_tokens) if len(all_patient_tokens) > 2 else set()
    exact_matches: list[SearchRowSummary] = []
    dob_mismatch_candidates: list[SearchRowSummary] = []
    last_name_mismatch_seen = False

    for row in rows:
        row_last = _norm_name(row.last_name)
        if not _last_names_match(target_last, row_last):
            if row.dob == patient.dob and _last_names_match(
                _norm_name(patient.first_name), row_last
            ) and _first_name_compatible(patient.last_name, row.first_name):
                exact_matches.append(row)
                continue
            if (
                row.dob == patient.dob
                and _first_name_compatible(patient.first_name, row.first_name)
                and _fuzzy_typo_match(
                    _strip_last_name_suffix(target_last),
                    _strip_last_name_suffix(row_last),
                )
            ):
                exact_matches.append(row)
                continue
            if multi_token_tail and row.dob == patient.dob:
                row_last_tokens = row_last.split()
                row_first_tokens = _norm_name(row.first_name).split()
                if (
                    row_last_tokens
                    and all(t in multi_token_tail for t in row_last_tokens)
                    and any(t in multi_token_all for t in row_first_tokens)
                    and row_first_tokens != row_last_tokens
                ):
                    exact_matches.append(row)
                    continue
            if (
                patient.member_id
                and row.member_id
                and row.member_id.strip() == patient.member_id.strip()
            ):
                last_name_mismatch_seen = True
            continue

        # Last name matches. Check DOB and first name (against family members / twins).
        first_ok = _first_name_compatible(patient.first_name, row.first_name)
        if row.dob == patient.dob:
            if first_ok:
                exact_matches.append(row)
            else:
                p_first_tok = (_norm_name(patient.first_name).split() or [""])[0]
                r_first_tok = (_norm_name(row.first_name).split() or [""])[0]
                if _fuzzy_typo_match(p_first_tok, r_first_tok):
                    exact_matches.append(row)
        else:
            # Different DOB: if first name ALSO matches (same person, wrong DOB in TAB/portal),
            # record as potential DOB mismatch (§3.10); otherwise it's a family member (§3.7).
            if first_ok:
                dob_mismatch_candidates.append(row)

    flags: list[str] = []
    if exact_matches:
        return exact_matches, flags

    if dob_mismatch_candidates:
        flags.append("dob_mismatch")
        return [], flags

    if last_name_mismatch_seen:
        flags.append("last_name_mismatch")

    return [], flags


def parse_portal_member_name(full_name: str) -> tuple[str, str]:
    """Parse EyeMed portal display name into `(first_name, last_name)`.

    Handles `'LAST, FIRST'`, `'LAST, FIRST MIDDLE'` (e.g. `'TRAN, TIFFANY UYEN'` ->
    `('TIFFANY UYEN', 'TRAN')` per §3.11), and space-separated `'FIRST LAST'`.
    """
    cleaned = " ".join((full_name or "").strip().split())
    if not cleaned:
        return "", ""
    if "," in cleaned:
        last_part, first_part = cleaned.split(",", 1)
        return first_part.strip(), last_part.strip()
    parts = cleaned.split(" ")
    if len(parts) == 1:
        return parts[0], ""
    return " ".join(parts[:-1]), parts[-1]


def _parse_elig_flag(text: str) -> bool | None:
    low = " ".join((text or "").strip().lower().split())
    if not low:
        return None
    if low in {"yes", "eligible", "true", "active", "y"}:
        return True
    if low in {"no", "not eligible", "ineligible", "false", "inactive", "n"}:
        return False
    if "not eligible" in low or "ineligible" in low or "inactive" in low:
        return False
    if "eligible" in low or low.startswith("yes"):
        return True
    return None


def _parse_optional_portal_date(text: str | None) -> date | None:
    if not text:
        return None
    cleaned = " ".join(text.strip().split())
    if not cleaned or cleaned.lower() in {"n/a", "na", "none", "-", "--"}:
        return None
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", cleaned)
    if not m:
        return None
    return parse_date(m.group(1))


def _classify_elig_service(service_name: str) -> str | None:
    low = " ".join((service_name or "").strip().lower().split())
    if not low:
        return None
    if "fit" in low or "follow" in low or "cle" in low:
        return "cle"
    if "contact" in low or "cls" in low:
        return "contacts"
    if "frame" in low:
        return "frame"
    if "single vision" in low or "lens" in low or "spectacle" in low:
        return "sv"
    if "exam" in low:
        return "exam"
    return None


def parse_eyemed_detail_tables(
    info_map: dict[str, str],
    elig_rows: list[dict[str, str]],
    benefits_rows: list[tuple[str, str]],
    declining_rows: list[dict[str, str]],
    *,
    medical_tab_present: bool,
    additional_purchase_tab_present: bool,
    fallback_member_id: str = "",
    fallback_plan_name: str = "",
) -> PlanBenefit:
    """Parse live EyeMed Member Details DOM tables into a PlanBenefit (§2.3, §2.4, §3).

    Raises ValueError if the Routine tab tables lack an identifiable Exam benefit
    and the plan is not inactive (so the caller records `needs_review` instead of guessing).
    """
    norm_info: dict[str, str] = {}
    for k, v in info_map.items():
        nk = " ".join(k.strip().rstrip(":").lower().split())
        if nk:
            norm_info[nk] = " ".join((v or "").strip().split())

    member_id = norm_info.get("member id") or fallback_member_id
    group = norm_info.get("group") or norm_info.get("group name") or None
    plan_name = (
        norm_info.get("plan name")
        or norm_info.get("plan")
        or group
        or fallback_plan_name
        or "EyeMed Plan"
    )
    network_access = norm_info.get("network") or norm_info.get("network access") or None
    benefit_level = norm_info.get("benefit level") or None
    subscriber = norm_info.get("responsible member") or norm_info.get("subscriber") or None
    member_address = norm_info.get("address") or norm_info.get("member address") or None
    status_val = norm_info.get("status") or norm_info.get("plan status") or ""

    # 1. Service Eligibility table (#facetsElig)
    elig_map: dict[str, dict[str, Any]] = {}
    inactive_markers = 0
    for row in elig_rows:
        cat = _classify_elig_service(row.get("service", ""))
        elig_str = row.get("eligible", "")
        if "inactive" in elig_str.lower():
            inactive_markers += 1
        if not cat:
            continue
        elig_bool = _parse_elig_flag(elig_str)
        next_dt = _parse_optional_portal_date(row.get("next_date"))
        freq = " ".join((row.get("frequency") or "").strip().split()) or None
        # Prefer first match (or overwrite only if existing had None eligibility)
        if cat not in elig_map or elig_map[cat]["eligible"] is None:
            elig_map[cat] = {
                "eligible": elig_bool,
                "next_date": next_dt,
                "frequency": freq,
                "raw": elig_str,
            }

    plan_inactive = (
        "inactive" in status_val.lower()
        or "inactive" in (benefit_level or "").lower()
        or (len(elig_rows) > 0 and inactive_markers == len(elig_rows))
    )

    # 2. Member Benefits tables (.member-benefits-table: Vision Care Services / In-Network Member Cost)
    exam_cost_text: str | None = None
    retinal_imaging: int | float | None = 39
    cle_std_text = ""
    cle_prem_text = ""
    frame_cost_text: str | None = None
    sv_cost_text: str | None = None
    cls_texts: list[str] = []
    cls_conventional: str | None = None
    cls_disposable: str | None = None
    cls_med_necessary: str | None = None

    for svc_label, cost_text in benefits_rows:
        lbl = " ".join((svc_label or "").strip().lower().split())
        cost = " ".join((cost_text or "").strip().split())
        if not lbl:
            continue

        if "retinal" in lbl or "optos" in lbl:
            optos_val = _extract_first_dollar(cost)
            if optos_val is not None:
                retinal_imaging = optos_val
            elif re.search(
                r"\b(?:covered\s+in\s+full|paid\s+in\s+full|no\s+charge|free)\b",
                cost,
                re.IGNORECASE,
            ):
                retinal_imaging = 0
            continue

        if "fit" in lbl or "follow" in lbl:
            if "standard" in lbl and not cle_std_text:
                cle_std_text = cost
            elif "premium" in lbl and not cle_prem_text:
                cle_prem_text = cost
            continue

        if "exam" in lbl and not any(
            ex in lbl for ex in ("dilation", "diabetic", "medical", "contact", "follow", "fit")
        ):
            if exam_cost_text is None:
                exam_cost_text = cost
            continue

        if ("frame" in lbl) and "contact" not in lbl:
            if frame_cost_text is None:
                frame_cost_text = cost
            continue

        if "single vision" in lbl and "contact" not in lbl:
            if sv_cost_text is None:
                sv_cost_text = cost
            continue

        if "conventional" in lbl:
            cls_conventional = cost
            cls_texts.append(cost)
            continue
        if "disposable" in lbl:
            cls_disposable = cost
            cls_texts.append(cost)
            continue
        if "medically necessary" in lbl:
            cls_med_necessary = cost
            continue
        if "contact lens" in lbl or "j&j" in lbl or "johnson & johnson" in lbl:
            cls_texts.append(cost)

    # 3. Declining Balance Package table
    declining_balance: DecliningBalance | None = None
    if declining_rows:
        drow = declining_rows[0]
        pkg_name = drow.get("package", "")
        starting = _extract_first_dollar(drow.get("starting", ""))
        remaining = _extract_first_dollar(drow.get("remaining", ""))
        db_date = _parse_optional_portal_date(drow.get("eligible_date"))
        if db_date is None and remaining is not None and remaining <= 0:
            for cat in ("frame", "sv", "contacts"):
                if cat in elig_map and elig_map[cat].get("next_date") is not None:
                    db_date = elig_map[cat]["next_date"]
                    break
        pkg_low = pkg_name.lower()
        shared_cle = bool(
            ("fit" in pkg_low or "cle" in pkg_low or "contact" in pkg_low)
            and ("material" in pkg_low or "frame" in pkg_low or "combined" in pkg_low or "all" in pkg_low)
        )
        if starting is not None or remaining is not None:
            declining_balance = DecliningBalance(
                starting=starting,
                remaining=remaining,
                eligible_date=db_date,
                shared_with_cle=shared_cle,
            )

    # 4. Validate and assemble ExamBenefit (never guess an exam value!)
    exam_elig_entry = elig_map.get("exam")
    if plan_inactive:
        exam = ExamBenefit(
            eligible=False,
            copay=_extract_first_dollar(exam_cost_text or ""),
            frequency=exam_elig_entry.get("frequency") if exam_elig_entry else None,
            next_eligible=None,
        )
    else:
        if exam_elig_entry is None and exam_cost_text is None:
            has_materials = any(
                [
                    frame_cost_text is not None,
                    sv_cost_text is not None,
                    bool(cls_texts),
                    bool(cls_conventional),
                    bool(cls_disposable),
                    bool(cls_med_necessary),
                    bool(declining_rows),
                    any(k in elig_map for k in ("frame", "sv", "contacts", "cle")),
                ]
            )
            if has_materials:
                exam = ExamBenefit(eligible=False, copay=None, not_covered=True)
            else:
                raise ValueError(
                    "Routine tab missing both Exam eligibility row and Exam benefit cost row."
                )
        else:
            exam_elig_bool = (
                exam_elig_entry["eligible"] if exam_elig_entry is not None else None
            )
            exam_freq = exam_elig_entry["frequency"] if exam_elig_entry else None
            exam_next = exam_elig_entry["next_date"] if exam_elig_entry else None
            exam = parse_exam_text(
                exam_cost_text or (exam_elig_entry["raw"] if exam_elig_entry else ""),
                eligible=exam_elig_bool,
                frequency=exam_freq,
                next_eligible=exam_next,
            )
            if exam.eligible and exam.copay is None:
                raise ValueError(
                    "Exam is marked eligible but copay could not be parsed from benefits table."
                )

    # 5. Assemble CLE, Frame, SV, Contacts
    cl_fit: ClFitBenefit | None = None
    if cle_std_text or cle_prem_text:
        cl_fit = parse_cle_text(cle_std_text, cle_prem_text)
        if "cle" in elig_map:
            if elig_map["cle"]["eligible"] is not None:
                cl_fit.eligible = elig_map["cle"]["eligible"]
            cl_fit.next_eligible = elig_map["cle"]["next_date"]

    frame: FrameBenefit | None = None
    if frame_cost_text is not None:
        f_info = elig_map.get("frame", {})
        f_elig = True if f_info.get("eligible") is None else bool(f_info["eligible"])
        frame = parse_frame_text(
            frame_cost_text,
            eligible=f_elig,
            next_eligible=f_info.get("next_date"),
        )

    sv: SvBenefit | None = None
    if sv_cost_text is not None:
        s_info = elig_map.get("sv", {})
        s_elig = True if s_info.get("eligible") is None else bool(s_info["eligible"])
        sv = parse_sv_text(
            sv_cost_text,
            eligible=s_elig,
            next_eligible=s_info.get("next_date"),
        )

    contacts: ContactsBenefit | None = None
    if cls_texts or cls_conventional or cls_disposable or cls_med_necessary:
        c_info = elig_map.get("contacts", {})
        c_elig = True if c_info.get("eligible") is None else bool(c_info["eligible"])
        contacts = parse_contacts_text(
            " ".join(cls_texts),
            conventional=cls_conventional,
            disposable=cls_disposable,
            medically_necessary=cls_med_necessary,
            eligible=c_elig,
            next_eligible=c_info.get("next_date"),
        )

    return PlanBenefit(
        plan_name=plan_name,
        member_id=member_id,
        group=group,
        network_access=network_access,
        benefit_level=benefit_level,
        subscriber=subscriber,
        member_address=member_address,
        plan_inactive=plan_inactive,
        exam=exam,
        cl_fit=cl_fit,
        frame=frame,
        sv=sv,
        contacts=contacts,
        retinal_imaging=retinal_imaging,
        declining_balance=declining_balance,
        medical_tab_present=medical_tab_present,
        additional_purchase_tab_present=additional_purchase_tab_present,
    )
