"""Core TAB Notes decision engine, validator, and note lifecycle rules (§2 & §3)."""

from __future__ import annotations

import re
from datetime import date, datetime

from .models import (
    NotePlan,
    PatientFlags,
    SameDayCancelFlag,
    TabNoteInput,
    TabState,
    TextSentRecord,
    VerificationRecord,
)

# §2.1 Line caps
TEXT_BOX_LINE_CAP = 100
NOTES_COLUMN_CAP = 50

# §2.2.25 Alert phrases
ALERT_PHRASES: tuple[str, ...] = (
    "2x book",
    "2xbook",
    "double book",
    "book w/",
    "booked w/",
    "together",
    "book fam",
    "family in",
    "no optos",
    "no optomap",
)

# Regexes for existing practice-format lines (matches both Muse -D and Antigravity -A)
DATED_BENEFITS_LINE_RE = re.compile(
    r"^\d{1,2}/\d{1,2}/\d{2}\s+(?:EM|VSP|OOP|SPECTERA|SUPERIOR|DAVIS|METLIFE|VBA|AVESIS|HUMANA|AETNA|CIGNA|UHC|ANTHEM|BCBS|[A-Za-z0-9/& ]+?)\s+.*-[AD]\s*$",
    re.IGNORECASE,
)
NEED_ID_LINE_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{2}\s+\S+\s+need ID\.?\s*-[AD]\s*$", re.IGNORECASE)
OBSOLETE_INS_NOT_FOUND_RE = re.compile(
    r"^(?:\d{1,2}/\d{1,2}/\d{2,4}\s+)?"
    r"(?:[A-Za-z0-9/& -]+?\s+)?"
    r"(?:need\s+(?:id|last\s*4(?:\s*ssn)?|ssn|member\s*id)|not\s+found|missing\s+(?:ins(?:urance)?\s+)?(?:info|id|information))"
    r"(?:\s*[.,;:]|\s+Tried\s+ID\b|\s+-[AD]|\s*$)",
    re.IGNORECASE,
)
TOGETHER_LINE_RE = re.compile(r"^Together:\s+.*-[AD]\s*$", re.IGNORECASE)
TEXT_SENT_SYMPTOMS_LINE_RE = re.compile(
    r"^(?:(?:2D|1/2D|SD|Ins)\s+text\s+[^.]+\.\s*)+$", re.IGNORECASE
)
BOTTOM_BOX_TEXTING_LINE_RE = re.compile(
    r"^(?:\d{1,2}/\d{1,2}(?:/\d{2,4})?\s+)?(?:(?:2D|1/2D|SD|Ins)\s+text\b.*|text(?:ed|\s+sent)\s+(?:pt|patient)\b.*)$",
    re.IGNORECASE,
)
NOTES_COL_TEXT_FRAGMENT_RE = re.compile(
    r"\s*\|\s*(?:(?:2DT|1/2DT|SDT|InsT)\b.*)$", re.IGNORECASE
)
WITH_FRAGMENT_RE = re.compile(
    r"\s*With\s+[A-Za-z]{2,4}\s+\d{3,4}\s*(?:AM|PM)\??\.?", re.IGNORECASE
)
REV_DUPLICATE_RE = re.compile(r"\s*Rev duplicate\?", re.IGNORECASE)

# Staff-dated OOP confirmation in TAB (§2.2.10)
STAFF_DATED_OOP_RE = re.compile(
    r"\b\d{1,2}/\d{1,2}/\d{2,4}\b[^\n]*\b(?:oop|out of pocket|self[\s-]?pay|not using insurance|paying cash)\b",
    re.IGNORECASE,
)

# Allowed uppercase tokens in TAB notes (§2.1: normal sentence case, no all caps)
ALLOWED_UPPER_TOKENS = {
    "EM", "CLE", "F", "SV", "CLS", "VSP", "OOP", "DIF", "ID", "LEE", "VCP",
    "FN", "LN", "DOB", "NS", "RS", "AM", "PM", "SDT", "2DT", "1/2DT", "E", "D",
    "IM", "PPO", "HMO", "OON", "NP", "EP", "NA", "N/A", "SPECTERA", "SUPERIOR",
    "DAVIS", "METLIFE", "VBA", "AVESIS", "UHC", "BCBS", "AETNA", "CIGNA", "HUMANA",
    "A",
}

SINGLE_PLAN_EM_VALID_NEXT_RE = re.compile(
    r"^\d{1,2}/\d{1,2}/\d{2}\s+EM\s+(?:"
    r"E(?:\d|/)|Optos\b|CLE\b|F(?:\d|/)|SV(?:\d|/)|CLS(?:\d|%)|"
    r"not\s+eligible\b|not\s+found\b|exam\b|materials\b|eligible\b|"
    r"need\b|pending\b|OOP\b|Medical\b|ID\b)",
    re.IGNORECASE,
)

PORTAL_EXPLANATORY_SENTENCE_RE = re.compile(
    r"\b(?:member is eligible|patient is eligible|benefits are available|"
    r"copay applies|subject to eligibility|please verify|coverage includes|"
    r"this benefit provides|covered in full after)\b",
    re.IGNORECASE,
)


def format_mmddyy(iso_or_date: str | date) -> str:
    """Format a date as MM/DD/YY (e.g. '12/01/26')."""
    dt = _parse_date(iso_or_date)
    return dt.strftime("%m/%d/%y")


def format_day_abbr(iso_or_date: str | date) -> str:
    """Return 3-letter weekday abbreviation (Mon, Tue, ..., Sat, Sun)."""
    dt = _parse_date(iso_or_date)
    return dt.strftime("%a")


def _parse_date(val: str | date) -> date:
    if isinstance(val, date):
        return val
    raw = val.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {val!r}")


def _compact_time(t: str) -> str:
    """Convert '9:10 AM' or '09:10 AM' -> '9:10AM'."""
    s = t.strip().upper().replace(" ", "")
    if s.startswith("0") and len(s) > 1 and s[1] != ":":
        s = s[1:]
    return s


def is_ascii(text: str) -> bool:
    try:
        text.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


BARE_OR_INCOMPLETE_CLE_RE = re.compile(
    r"\bCLE(?:\s*$|\s*[.,;])"
    r"|\bCLE\s+(?:[0-9%$A-Za-z-]+/+(?:\s*$|\s*[.,;])|/+[0-9%$A-Za-z-]+)",
    re.IGNORECASE,
)
EM_CLE_TOKEN_RE = re.compile(
    r"\bCLE\s+([^.,;]+)",
    re.IGNORECASE,
)


def _strip_plan_header_for_caps_check(text: str) -> str:
    """Strip verbatim VCP/assignment plan header before checking remaining prose for ALL CAPS."""
    # Appointment note: '<date> <PLAN HEADER> E10. ...' / 'exam eligible' / 'not eligible' / 'not found' / 'need ID'
    m_appt = re.match(
        r"^\s*\d{1,2}/\d{1,2}/\d{2}\s+(.+?)\s+(?=(?:E(?:\d|/)|exam\s+eligible\b|not\s+eligible\b|not\s+found\b|need\s+ID\b|materials\s+only\b))",
        text,
        re.IGNORECASE,
    )
    if m_appt:
        return text[m_appt.end():]
    # Notes column: '<INITIALS> <PLAN HEADER> <copay>.' / 'not eligible' / 'not found' / 'need ID'
    m_col = re.match(
        r"^\s*(?:\[DIF\]\s+)?[A-Z]{2,4}\s+(.+?)\s+(?=(?:\d+\.|exam\s+eligible\b|not\s+eligible\b|not\s+found\b|need\s+ID\b|OOP\b))",
        text,
        re.IGNORECASE,
    )
    if m_col:
        return text[m_col.end():]
    return text


def has_disallowed_all_caps(text: str) -> bool:
    """Detect all-caps prose sentences (§2.1: normal sentence case — no all caps).

    Allows verbatim VCP assignment plan names (e.g. '2HX AFLAC DAVIS CL 180') in the header slot.
    """
    prose_lines = [_strip_plan_header_for_caps_check(ln) for ln in text.splitlines() if ln.strip()]
    checked = " ".join(prose_lines)
    words = re.findall(r"[A-Za-z]{3,}", checked)
    if len(words) < 3:
        return False
    disallowed_caps = [w for w in words if w.isupper() and w not in ALLOWED_UPPER_TOKENS]
    return len(disallowed_caps) >= 3


def _normalize_signoff_to_a(line: str) -> str:
    """Rewrite trailing Muse sign-off '-D' to Antigravity sign-off '-A'."""
    return re.sub(r"-D\s*$", "-A", line.rstrip())


def validate_verification_notes(verif: VerificationRecord) -> tuple[list[str], list[str]]:
    """Validate pre-composed verification notes against §2.1.

    Returns (errors, warnings). Fatal errors send the patient to needs_review.
    """
    errors: list[str] = []
    warnings: list[str] = []

    appt_note = (verif.appointment_note or "").strip()
    col_note = (verif.notes_column_note or "").strip()

    if appt_note:
        if not is_ascii(appt_note):
            errors.append("appointment_note contains non-ASCII characters (§2.1)")
        if has_disallowed_all_caps(appt_note):
            errors.append("appointment_note contains all-caps prose (§2.1)")
        if PORTAL_EXPLANATORY_SENTENCE_RE.search(appt_note):
            errors.append("appointment_note contains portal explanatory sentence (Dec 12 rule)")
        is_vsp_carrier = bool((verif.carrier or "").strip().upper().startswith("VSP"))
        non_empty_lines = [ln.strip() for ln in appt_note.splitlines() if ln.strip()]
        if len(non_empty_lines) == 1 and re.match(
            r"^\d{1,2}/\d{1,2}/\d{2}\s+EM\s+", non_empty_lines[0], re.IGNORECASE
        ):
            if not SINGLE_PLAN_EM_VALID_NEXT_RE.match(non_empty_lines[0]):
                errors.append(
                    "Single-plan EM appointment_note must not include plan name (Dec 12 rule)"
                )
        for idx, line in enumerate(appt_note.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            if not (stripped.endswith("-A") or stripped.endswith("-D")):
                errors.append(f"appointment_note line {idx} missing trailing ' -A'/' -D' (§2.1)")
            is_vsp_line = bool(re.match(r"^\d{1,2}/\d{1,2}/\d{2}\s+VSP\b", stripped, re.IGNORECASE))
            if (is_vsp_carrier or is_vsp_line) and re.search(r"\bAuth\b", stripped, re.IGNORECASE):
                errors.append(f"VSP appointment_note line {idx} must not contain 'Auth' (§2.1)")
            if BARE_OR_INCOMPLETE_CLE_RE.search(stripped):
                errors.append(f"appointment_note line {idx} has bare/incomplete CLE token (Rule 1)")
            is_em_line = bool(
                (verif.carrier or "").strip().upper() in {"EM", "EYEMED"}
                or re.match(r"^\d{1,2}/\d{1,2}/\d{2}\s+EM\b", stripped, re.IGNORECASE)
            )
            if is_em_line:
                for m_cle in EM_CLE_TOKEN_RE.finditer(stripped):
                    cle_body = m_cle.group(1).strip()
                    if "/" not in cle_body or re.match(r"^/|/$", cle_body):
                        errors.append(
                            f"EyeMed appointment_note line {idx} CLE token must include both standard and premium figures (got 'CLE {cle_body}')"
                        )
            if len(stripped) > TEXT_BOX_LINE_CAP:
                warnings.append(
                    f"appointment_note line {idx} is {len(stripped)} chars (TAB cap {TEXT_BOX_LINE_CAP})"
                )

    if col_note:
        if not is_ascii(col_note):
            errors.append("notes_column_note contains non-ASCII characters (§2.1)")
        if has_disallowed_all_caps(col_note):
            errors.append("notes_column_note contains all-caps prose (§2.1)")
        if BARE_OR_INCOMPLETE_CLE_RE.search(col_note):
            errors.append("notes_column_note has bare/incomplete CLE token (Rule 1)")
        if re.search(r"\b(?:F/CLS\d+|F\d+|SV\d+|CLS\d+)\b", col_note, re.IGNORECASE):
            errors.append("notes_column_note must contain exam-related copays only (no F/SV/CLS materials)")
        is_em_col = bool(
            (verif.carrier or "").strip().upper() in {"EM", "EYEMED"}
            or re.match(r"^(?:\[DIF\]\s+)?[A-Z]{2,4}\s+EM\b", col_note, re.IGNORECASE)
        )
        if is_em_col:
            for m_cle in EM_CLE_TOKEN_RE.finditer(col_note):
                cle_body = m_cle.group(1).strip()
                if "/" not in cle_body or re.match(r"^/|/$", cle_body):
                    errors.append(
                        f"EyeMed notes_column_note CLE token must include both standard and premium figures (got 'CLE {cle_body}')"
                    )
        if len(col_note) > NOTES_COLUMN_CAP:
            warnings.append(
                f"notes_column_note is {len(col_note)} chars (TAB event-name cap {NOTES_COLUMN_CAP})"
            )

    # Rule 4: For eligible notes, N. Notes must not drop CLE figures present in appointment_note
    if appt_note and col_note and verif.status == "eligible":
        m_appt_cle = EM_CLE_TOKEN_RE.search(appt_note)
        if m_appt_cle:
            appt_cle_val = m_appt_cle.group(1).strip()
            # Strip trailing 'eligible M/D/YY' when comparing core numeric figures
            appt_cle_core = re.sub(r"\s+eligible\s+\S+$", "", appt_cle_val, flags=re.IGNORECASE).strip()
            if not re.search(r"\bCLE\b", col_note, re.IGNORECASE):
                errors.append("notes_column_note dropped CLE details present in appointment_note (Rule 4)")
            elif appt_cle_core and appt_cle_core.lower() not in col_note.lower():
                errors.append(
                    f"notes_column_note CLE figures do not match appointment_note ('CLE {appt_cle_core}', Rule 4)"
                )

    if verif.status in {"not_eligible", "materials_only"} or verif.materials_only:
        if appt_note and re.search(r"\bOptos\b", appt_note, re.IGNORECASE):
            errors.append(
                "appointment_note must omit Optos when exam is not eligible or materials-only (Dec 17 rule)"
            )
        if col_note and re.search(r"\bOptos\b", col_note, re.IGNORECASE):
            errors.append(
                "notes_column_note must omit Optos when exam is not eligible or materials-only (Dec 17 rule)"
            )

    return errors, warnings


def hunt_vsp_member_id(tab: TabState) -> str | None:
    """Search all TAB ID sources for a VSP member ID or SSN last 4 (§2.2.9, §3.7)."""
    for direct in (tab.member_number, tab.ssn_last4, tab.group_number):
        if direct and re.search(r"\d{4,}", direct.strip()):
            cleaned = re.sub(r"[^0-9A-Za-z]", "", direct.strip())
            if cleaned and set(cleaned) != {"0"}:
                return cleaned

    # Primary Insurance Name often has last 4 appended (with or without space), e.g. "vsp 2278" or "VSP1302"
    if tab.primary_insurance_name:
        m = re.search(r"(?<!\d)(\d{4,})(?!\d)", tab.primary_insurance_name)
        if m and set(m.group(1)) != {"0"}:
            return m.group(1)

    # Check Patient Notes and Symptoms for historical ID / last 4
    for blob in (tab.patient_notes_text, tab.symptoms_text):
        if not blob:
            continue
        m = re.search(r"\b(?:ID|SSN|last\s*4|member\s*#?)\s*[:#]?\s*(\d{4,})\b", blob, re.IGNORECASE)
        if m and set(m.group(1)) != {"0"}:
            return m.group(1)

    return None


def _tab_listed_plan_is_em(tab: TabState) -> bool:
    low = (tab.primary_insurance_name or "").strip().lower()
    return any(
        k in low for k in ("eyemed", "eye med", "humana", "blue view", "anthem", "microsoft")
    ) or bool(re.search(r"\bem\b", low))


def _tab_listed_plan_is_vsp(tab: TabState) -> bool:
    low = (tab.primary_insurance_name or "").strip().lower()
    return "vsp" in low or "eyefinity" in low


def _is_vsp_plan(tab: TabState, verif: VerificationRecord | None) -> bool:
    if verif and verif.carrier and "VSP" in verif.carrier.upper():
        return True
    if tab.primary_insurance_name and "VSP" in tab.primary_insurance_name.upper():
        return True
    return False


def _is_eyemed_plan(tab: TabState, verif: VerificationRecord | None) -> bool:
    if verif and verif.carrier and verif.carrier.upper() in {"EM", "EYEMED"}:
        return True
    if tab.primary_insurance_name and any(
        k in tab.primary_insurance_name.upper() for k in ("EYEMED", "EYE MED", "EM ")
    ):
        return True
    return False


def _is_oop_confirmed(tab: TabState, flags: PatientFlags) -> bool:
    """§2.2.10: OOP is confirmed ONLY by staff dated note (with year) or patient text."""
    if flags.oop_confirmed_by_text:
        return True
    for blob in (tab.symptoms_text, tab.patient_notes_text):
        if blob and STAFF_DATED_OOP_RE.search(blob):
            return True
    return False


def _all_insurance_fields_blank(tab: TabState) -> bool:
    return not any(
        (v or "").strip()
        for v in (
            tab.primary_insurance_name,
            tab.member_number,
            tab.group_number,
            tab.ssn_last4,
        )
    )


def _audit_shows_patient_online_cancel(audit_history: list[str]) -> bool:
    """§2.2.20: Patient-initiated cancel/RS has User ID PATIENT@ or PATIENT# and Role ONLINE."""
    for entry in audit_history:
        upper = entry.upper()
        if ("PATIENT@" in upper or "PATIENT#" in upper) and "ONLINE" in upper:
            return True
    return False


def _audit_shows_dif_sent(audit_history: list[str], method: str) -> bool:
    """§1.3 & §1.4 step 6: Check whether DIF was already sent via 'email' or 'text'."""
    method_lower = method.lower()
    for entry in audit_history:
        low = entry.lower()
        if any(k in low for k in ("dif", "intake", "form", "reminder")):
            if method_lower == "email" and "email" in low:
                return True
            if method_lower == "text" and ("text" in low or "sms" in low):
                return True
    return False


def detect_alert_phrases(tab: TabState, patient_name: str, appt_time: str) -> list[str]:
    """§2.2.25: Scan TAB notes for alert phrases and return at most one short alert line."""
    combined = "\n".join(
        part for part in (tab.symptoms_text, tab.patient_notes_text, tab.notes_column_text or "") if part
    ).lower()
    matched = [phrase for phrase in ALERT_PHRASES if phrase in combined]
    if not matched:
        return []
    unique_matched = ", ".join(dict.fromkeys(matched))
    return [f"{_compact_time(appt_time)} {patient_name}: alert phrase ({unique_matched})"]


def format_together_line(names: list[str]) -> str:
    """§2.2.17: Together: <names>. -A"""
    cleaned = [n.strip() for n in names if n and n.strip()]
    return f"Together: {', '.join(cleaned)}. -A"


def format_with_fragment(initials: str, time_str: str, unsure: bool = False) -> str:
    """§2.2.18: With <initials> <HHMM AM/PM>[?] (time with no colon)."""
    clean_time = time_str.strip().replace(":", "")
    suffix = "?" if unsure else ""
    return f"With {initials.strip().upper()} {clean_time}{suffix}"


def format_texts_notes_column(records: list[TextSentRecord]) -> str:
    """§2.2.19: ' | <CODE> <M/D> <H:MM AM/PM>, ...' (SDT has time only, no date)."""
    parts: list[str] = []
    for rec in records:
        code = rec.code.strip()
        if code.upper() == "SDT" or not rec.date:
            parts.append(f"{code} {rec.time.strip()}")
        else:
            parts.append(f"{code} {rec.date.strip()} {rec.time.strip()}")
    return " | " + ", ".join(parts)


def format_texts_symptoms_line(records: list[TextSentRecord]) -> str:
    """§2.2.19: '2D text 11/21 9:00 AM. Ins text 11/22 10:00 AM.' (no -D)."""
    code_map = {
        "2DT": "2D",
        "1/2DT": "1/2D",
        "SDT": "SD",
        "INST": "Ins",
    }
    parts: list[str] = []
    for rec in records:
        label = code_map.get(rec.code.strip().upper(), rec.code.strip())
        if rec.code.strip().upper() == "SDT" or not rec.date:
            parts.append(f"{label} text {rec.time.strip()}.")
        else:
            parts.append(f"{label} text {rec.date.strip()} {rec.time.strip()}.")
    return " ".join(parts)


def _format_same_day_cancel_notes_col(
    patient_input: TabNoteInput, cancel: SameDayCancelFlag
) -> str:
    """§2.2.20: '9:10AM Torres, Elena cancel @ 8:05AM' or 'RS to 11/17 @ 4:09PM'."""
    appt_t = _compact_time(patient_input.appointment_time)
    at_t = _compact_time(cancel.at_time)
    if cancel.action.upper() == "RS" and cancel.new_date:
        action_str = f"RS to {cancel.new_date.strip()} @ {at_t}"
    else:
        action_str = f"cancel @ {at_t}"

    full = f"{appt_t} {patient_input.patient} {action_str}"
    if len(full) <= NOTES_COLUMN_CAP:
        return full
    # §2.2.20: If too long, initials in the title
    return f"{appt_t} {patient_input.initials} {action_str}"


def _notes_col_slot_for_cancel(appointment_date: str) -> str:
    """§2.2.20: 9am slot on weekdays; Saturdays 5:30pm slot or later."""
    dt = _parse_date(appointment_date)
    if dt.weekday() == 5:  # Saturday
        return "5:30 PM"
    return "9:00 AM"


def _strip_rev_duplicate(text: str) -> str:
    return REV_DUPLICATE_RE.sub("", text).strip()


def _append_rev_duplicate(text: str) -> str:
    base = _strip_rev_duplicate(text)
    if not base:
        return "Rev duplicate?"
    return f"{base} Rev duplicate?"


JAMMED_SIGNOFF_SPLIT_RE = re.compile(
    r"(?<=\s-[AD])(?=(?:Together:|(?:2D|1/2D|SD|Ins)\s+text\b|\d{1,2}/\d{1,2}/\d{2}\s+))",
    re.IGNORECASE,
)


def _split_jammed_note_lines(text: str) -> list[str]:
    """Split text on newlines and separate any '-A'/'-D' sign-off jammed against a following note."""
    lines: list[str] = []
    for raw in text.splitlines():
        stripped = raw.rstrip()
        if not stripped.strip():
            continue
        for part in JAMMED_SIGNOFF_SPLIT_RE.split(stripped):
            if part.strip():
                lines.append(part.rstrip())
    return lines


def _apply_note_lifecycle(
    existing_text: str,
    new_top_lines: list[str],
    *,
    replace_existing_dated: bool,
    remove_need_id: bool,
    remove_obsolete_missing: bool = False,
    together_line: str | None = None,
    texts_symptoms_line: str | None = None,
    with_fragment: str | None = None,
    strip_unverified_texts: bool = False,
    strip_all_texting_lines: bool = False,
    rev_duplicate: bool = False,
) -> tuple[str, bool, bool]:
    """Build updated Symptoms or Patient Notes text while preserving unrelated lines (§2.3, §3.16).

    Returns (updated_text, replaced_old, removed_old).
    """
    existing_lines = _split_jammed_note_lines(existing_text)
    kept_lines: list[str] = []
    replaced_old = False
    removed_old = False

    for line in existing_lines:
        # Remove obsolete Rev duplicate? markers on existing lines when fixed (§2.2.16)
        cleaned = _strip_rev_duplicate(line) if not rev_duplicate else line

        if remove_need_id and NEED_ID_LINE_RE.match(cleaned):
            removed_old = True
            continue
        if remove_obsolete_missing and OBSOLETE_INS_NOT_FOUND_RE.search(cleaned):
            removed_old = True
            continue
        if replace_existing_dated and DATED_BENEFITS_LINE_RE.match(cleaned):
            replaced_old = True
            continue
        if together_line is not None and TOGETHER_LINE_RE.match(cleaned):
            continue
        if (texts_symptoms_line is not None or strip_unverified_texts) and TEXT_SENT_SYMPTOMS_LINE_RE.match(cleaned):
            continue
        if strip_all_texting_lines and (
            TEXT_SENT_SYMPTOMS_LINE_RE.match(cleaned)
            or BOTTOM_BOX_TEXTING_LINE_RE.match(cleaned)
        ):
            continue
        if with_fragment is not None and WITH_FRAGMENT_RE.search(cleaned):
            cleaned = WITH_FRAGMENT_RE.sub("", cleaned).strip()
            if not cleaned:
                continue
        kept_lines.append(cleaned)

    out_lines: list[str] = []
    for idx, line in enumerate(new_top_lines):
        ln = line.strip()
        if idx == len(new_top_lines) - 1:
            if rev_duplicate:
                ln = _append_rev_duplicate(ln)
            if with_fragment:
                ln = f"{ln} {with_fragment}"
        out_lines.append(ln)

    # §2.2.17: Together note goes directly UNDER the benefits note
    if together_line:
        out_lines.append(together_line)
    # §2.2.19: Symptoms text-sent line goes directly under the benefits note
    if texts_symptoms_line:
        out_lines.append(texts_symptoms_line)

    out_lines.extend(kept_lines)
    return "\n".join(out_lines), replaced_old, removed_old


def _is_completed_status(tab: TabState) -> bool:
    return (
        tab.appointment_status.strip().lower() in {"complete", "completed", "checked out"}
        or not tab.has_finished_button
    )


def _has_eyemed_gate_passed(verif: VerificationRecord | None, flags: PatientFlags) -> bool:
    """Dec 14 gate: EyeMed name/DOB check ran before concluding VSP need_id / not_found."""
    if flags.eyemed_checked:
        return True
    if verif:
        if verif.source == "eyemed":
            return True
        if "em not found" in (verif.appointment_note or "").lower():
            return True
    return False


def _has_muse_signoff(text: str) -> bool:
    """Return True if any non-empty line ends with Muse's '-D' sign-off."""
    return any(ln.strip().endswith("-D") for ln in text.splitlines() if ln.strip())


def _canonical_note_for_muse_eq(text: str) -> str:
    """Normalize a note block by stripping leading M/D/YY date prefixes and trailing -A/-D."""
    norm_lines: list[str] = []
    for raw in text.splitlines():
        ln = " ".join(raw.strip().split())
        if not ln:
            continue
        ln = re.sub(r"^\d{1,2}/\d{1,2}/\d{2}\s+", "", ln)
        ln = re.sub(r"\s*-[AD]\s*$", "", ln)
        norm_lines.append(ln.strip())
    return "\n".join(norm_lines)


def _already_has_practice_note(text: str) -> bool:
    for line in _split_jammed_note_lines(text):
        if DATED_BENEFITS_LINE_RE.match(line.strip()):
            return True
    return False


def build_note_plan(inp: TabNoteInput, live_tab: TabState | None = None) -> NotePlan:
    """Compute the exact NotePlan for a patient from verification output + TAB state."""
    plan = NotePlan()
    tab = live_tab or inp.tab_state or TabState()
    flags = inp.flags
    verif = inp.verification
    verif_date_str = format_mmddyy(inp.verification_date or inp.appointment_date)

    # 1. Exam type filter (§1.4 step 1): NP and EP exams only
    if inp.exam_type.upper() not in {"NP", "EP"}:
        plan.should_edit_tab = False
        plan.skip_reason = "non_exam"
        return plan

    # 2. Check-column filter (§3.22): moved to check column -> skip, never flag
    if tab.in_check_column:
        plan.should_edit_tab = False
        plan.skip_reason = "check_column"
        return plan

    # 2b. Missing appointment block on schedule -> needs_review (never trigger §3.2 fallback)
    if (tab.appointment_status or "").strip().lower() == "unknown":
        plan.should_edit_tab = False
        plan.needs_review_reason = "Appointment block not found on TAB schedule"
        return plan

    # 3. Alert phrases (§2.2.25)
    plan.alerts.extend(detect_alert_phrases(tab, inp.patient, inp.appointment_time))

    # 4. Collect flags for output record (§4.2)
    # Note: id_mismatch (Dec 4-5) and out_of_state_address (Dec 10) emit no flag or note anywhere.
    if flags.check_dob_copay:
        plan.flags.append("check_dob_copay")
    if flags.rev_duplicate:
        plan.flags.append("rev_duplicate")
    if flags.needs_lee_check:
        plan.flags.append("needs_lee_check")
    if flags.needs_exam_oop_confirmation:
        plan.flags.append("needs_exam_oop_confirmation")
    for extra_flag in flags.extra_flags:
        if extra_flag not in plan.flags:
            plan.flags.append(extra_flag)
        warn_msg = f"Upstream flag: {extra_flag}"
        if warn_msg not in plan.warnings:
            plan.warnings.append(warn_msg)

    # 5. Same-day patient-initiated cancel / reschedule (§2.2.20 & §3.11)
    if flags.same_day_cancel is not None:
        cancel = flags.same_day_cancel
        same_day = (cancel.cancel_date is None) or (cancel.cancel_date == inp.appointment_date)
        patient_online = _audit_shows_patient_online_cancel(tab.audit_history)
        if same_day and patient_online:
            day_abbr = format_day_abbr(inp.appointment_date)
            appt_mmddyy = format_mmddyy(inp.appointment_date)
            if cancel.action.upper() == "RS":
                top_line = f"{appt_mmddyy} {day_abbr} same day RS via text."
            else:
                top_line = f"{appt_mmddyy} {day_abbr} same day cancel via text."

            sym_after, _, _ = _apply_note_lifecycle(
                tab.symptoms_text,
                [top_line],
                replace_existing_dated=False,
                remove_need_id=False,
            )
            pat_after, _, _ = _apply_note_lifecycle(
                tab.patient_notes_text,
                [top_line],
                replace_existing_dated=False,
                remove_need_id=False,
            )
            col_note = _format_same_day_cancel_notes_col(inp, cancel)
            plan.target_symptoms = sym_after
            plan.target_patient_notes = pat_after
            plan.target_notes_column = col_note
            plan.notes_column_slot_override = _notes_col_slot_for_cancel(inp.appointment_date)
            plan.alerts.append(col_note)
            if _is_completed_status(tab):
                plan.should_edit_tab = False
                plan.skip_reason = "completed"
                plan.note_for_clinical_record = top_line
            return plan

    # 6. NS/RS from staff notes (§2.2.21)
    if flags.ns_rs is not None and flags.ns_rs.from_staff_notes:
        ns = flags.ns_rs
        if ns.move_immediately:
            plan.move_to_check_column = True
        elif not ns.came_in_since:
            ns_date = ns.date or inp.appointment_date
            mmddyy = format_mmddyy(ns_date)
            day_abbr = format_day_abbr(ns_date)
            unconf = ", unconfirmed" if not ns.confirmed else ""
            ns_line = f"{mmddyy} {day_abbr} {ns.type.upper()}{unconf}."
            plan.target_notes_column = ns_line

    # 7. Determine base appointment note, Notes-column note, and status
    base_appt_lines: list[str] = []
    base_col_note: str | None = None
    is_benefits_update = False
    is_need_id_case = False

    # 7a. Medi-Cal (§2.2.11)
    if flags.is_medi_cal or (
        tab.primary_insurance_name
        and "medi-cal" in tab.primary_insurance_name.lower()
        and (verif is None or verif.status == "none")
    ):
        base_appt_lines = ["Medi-Cal -A"]
        base_col_note = None
        is_benefits_update = True

    # 7b. OOP Confirmed (§2.2.10)
    elif _is_oop_confirmed(tab, flags) and (verif is None or verif.status in {"none", "not_found"}):
        base_appt_lines = [f"{verif_date_str} OOP. -A"]
        base_col_note = f"{inp.initials} OOP"
        plan.target_will_use_insurance = "No"
        is_benefits_update = True

    # 7c. Verification record present
    elif verif is not None and verif.status != "none":
        if verif.status == "needs_review":
            plan.needs_review_reason = "Verification record status is needs_review"
            plan.should_edit_tab = False
            return plan

        # Dec 14 gate: non-EM need_id / not_found requires EyeMed name/DOB check unless OOP confirmed
        if (
            verif.status in {"need_id", "not_found"}
            and not _is_eyemed_plan(tab, verif)
            and not _is_oop_confirmed(tab, flags)
            and not _has_eyemed_gate_passed(verif, flags)
        ):
            plan.needs_review_reason = (
                f"EyeMed name/DOB check required before concluding {verif.status} (Dec 14 gate)"
            )
            plan.should_edit_tab = False
            return plan

        errors, warnings = validate_verification_notes(verif)
        plan.warnings.extend(warnings)
        if errors:
            plan.needs_review_reason = "; ".join(errors)
            plan.should_edit_tab = False
            return plan

        if not verif.appointment_note:
            plan.needs_review_reason = "Verification record missing appointment_note"
            plan.should_edit_tab = False
            return plan

        base_appt_lines = [
            _normalize_signoff_to_a(ln.strip())
            for ln in verif.appointment_note.strip().splitlines()
            if ln.strip()
        ]
        base_col_note = (verif.notes_column_note or "").strip() or None
        is_benefits_update = True
        is_materials_only = (
            (verif.status == "materials_only") or verif.materials_only or flags.materials_only
        )
        if verif.status == "need_id":
            is_need_id_case = True

        # Status & "Will patient be using insurance?" (§2.4, §3.23, Dec 17 materials-only)
        if is_materials_only:
            # Exam isn't covered on materials-only plans -> Approved status, leave cashPatient untouched, emit OOP flag
            plan.target_insurance_status = verif.tab_status or "Approved"
            plan.target_will_use_insurance = None
            if "needs_exam_oop_confirmation" not in plan.flags:
                plan.flags.append("needs_exam_oop_confirmation")
        elif verif.status == "eligible":
            plan.target_insurance_status = verif.tab_status or "Approved"
            plan.target_will_use_insurance = "Yes"
        elif verif.status == "not_eligible":
            plan.target_insurance_status = verif.tab_status or "Declined"
            if flags.lee and base_col_note and flags.lee not in base_col_note:
                # LEE goes in the Notes-column note only, never in appointment_note
                base_col_note = f"{base_col_note.rstrip('.')} . {flags.lee.rstrip('.')}.".replace(" . ", ". ")
        elif verif.status == "not_found":
            # §2.2.8: Leave status as-is; if marked not using ins with all ins fields blank (and unconfirmed OOP),
            # write '<initials> OOP unconfirmed' in N. Notes while keeping the 'EM not found.' appointment note.
            if (
                (tab.will_use_insurance or "").strip().lower() == "no"
                and _all_insurance_fields_blank(tab)
                and not _is_oop_confirmed(tab, flags)
            ):
                base_col_note = f"{inp.initials} OOP unconfirmed"
            elif (
                verif.source == "eyemed"
                or (verif.carrier or "").strip().upper() in {"EM", "EYEMED"}
                or re.search(r"\bEM\s+not\s+found\b", base_col_note or "", re.IGNORECASE)
            ):
                base_col_note = base_col_note if _tab_listed_plan_is_em(tab) else None
            elif (
                (verif.carrier or "").strip().upper().startswith("VSP")
                or re.search(r"\bVSP\s+not\s+found\b", base_col_note or "", re.IGNORECASE)
            ):
                base_col_note = base_col_note if _tab_listed_plan_is_vsp(tab) else None

    # 7d. No verification record: check VSP Need ID (§2.2.9, §3.7, §3.8) vs Leave Alone (§2.2.12)
    else:
        if _is_vsp_plan(tab, verif):
            found_id = hunt_vsp_member_id(tab)
            if found_id is None:
                if not _is_oop_confirmed(tab, flags) and not _has_eyemed_gate_passed(verif, flags):
                    plan.needs_review_reason = (
                        "EyeMed name/DOB check required before writing VSP need ID (Dec 14 gate)"
                    )
                    plan.should_edit_tab = False
                    return plan
                # §2.2.9 & §3.8: VSP with no ID anywhere -> VSP need ID
                base_appt_lines = [f"{verif_date_str} VSP need ID. -A"]
                base_col_note = f"{inp.initials} VSP need ID."
                is_need_id_case = True
                is_benefits_update = True
            else:
                plan.needs_review_reason = (
                    f"VSP member ID found in TAB ({found_id}) but verification record was not provided"
                )
                plan.should_edit_tab = False
                return plan
        elif _is_eyemed_plan(tab, verif):
            # §1.4 step 4: NEVER write Need ID for EyeMed
            plan.needs_review_reason = (
                "EyeMed plan missing verification record (never write Need ID for EyeMed)"
            )
            plan.should_edit_tab = False
            return plan
        elif (
            (tab.will_use_insurance or "").strip().lower() == "no"
            and _all_insurance_fields_blank(tab)
        ):
            # Dec 28 rule: not using insurance + blank ins fields (unconfirmed OOP) ->
            # write 'EM not found. -A' in appointment notes and '<initials> OOP unconfirmed' in N. Notes.
            base_appt_lines = [f"{verif_date_str} EM not found. -A"]
            base_col_note = f"{inp.initials} OOP unconfirmed"
            is_benefits_update = True
        else:
            plan.needs_review_reason = "Missing verification record and unclassifiable TAB insurance state"
            plan.should_edit_tab = False
            return plan

    # 8. Extra appointment-box notes (§2.2.14, §2.2.15, §2.2.17, §2.2.18, §2.2.19, §2.2.23)
    extra_both_lines: list[str] = []
    if flags.subscriber_dob_default_1900:
        extra_both_lines.append("Confirm primary DOB, VCP shows 1/1/00 likely a default. -A")
    if flags.portal_first_name_note:
        fn_note = _normalize_signoff_to_a(flags.portal_first_name_note.strip())
        if not fn_note.endswith("-A"):
            fn_note = f"{fn_note.rstrip('.')}. -A"
        extra_both_lines.append(fn_note)

    together_line = format_together_line(flags.together_group) if flags.together_group else None
    with_frag = (
        format_with_fragment(
            flags.with_patient.initials,
            flags.with_patient.time,
            flags.with_patient.unsure,
        )
        if flags.with_patient
        else None
    )
    texts_sym_line = format_texts_symptoms_line(flags.texts_sent) if flags.texts_sent else None

    # 9. Decorate Notes-column note (§2.2.13, §2.2.16, §2.2.18, §2.2.19, §2.2.22, §2.2.23)
    if base_col_note is not None:
        col = base_col_note
        # Remove any stale unverified text-sent fragment (§3.15)
        col = NOTES_COL_TEXT_FRAGMENT_RE.sub("", col).strip()
        # Remove stale Rev duplicate? if fixed (§2.2.16)
        if not flags.rev_duplicate:
            col = _strip_rev_duplicate(col)
        if flags.check_dob_copay and "Check DOB, copay." not in col:
            col = f"{col.rstrip('.')}. Check DOB, copay."
        if flags.rev_duplicate:
            col = _append_rev_duplicate(col)
        if with_frag:
            col = WITH_FRAGMENT_RE.sub("", col).strip()
            col = f"{col} {with_frag}"
        if flags.texts_sent:
            col = f"{col}{format_texts_notes_column(flags.texts_sent)}"
        if (tab.intake_forms or "").strip().lower() == "completed" and not col.startswith("[DIF]"):
            col = f"[DIF] {col}"
        col = _normalize_signoff_to_a(col)
        if not col.endswith("-A"):
            col = f"{col} -A"
        if len(col) > NOTES_COLUMN_CAP:
            plan.warnings.append(
                f"Final notes_column_note is {len(col)} chars (TAB cap {NOTES_COLUMN_CAP}): {col!r}"
            )
        plan.target_notes_column = col
    elif tab.middle_column_note and not tab.in_check_column and plan.target_notes_column is None:
        # Migrate stray middle-column note to N. Notes (§1.2)
        plan.target_notes_column = tab.middle_column_note.strip()[:NOTES_COLUMN_CAP]

    # 10. Check if already Approved with practice-format note in BOTH boxes (§2.3 & §3.21)
    both_have_practice_note = (
        _already_has_practice_note(tab.symptoms_text)
        and _already_has_practice_note(tab.patient_notes_text)
    )
    if (
        (tab.insurance_status or "").strip().lower() == "approved"
        and both_have_practice_note
        and not flags.is_recheck
        and not flags.texts_sent
        and not flags.with_patient
        and not flags.together_group
        and not flags.rev_duplicate
        and tab.notes_column_text
        and not NOTES_COL_TEXT_FRAGMENT_RE.search(tab.notes_column_text)
    ):
        plan.should_edit_tab = False
        plan.skip_reason = "already_approved"
        return plan

    # 11. Compose Symptoms & Patient Notes via lifecycle rules (§2.3)
    all_top_lines = base_appt_lines + extra_both_lines
    sym_replace_old = bool(flags.is_recheck or (is_benefits_update and _already_has_practice_note(tab.symptoms_text)))
    pat_replace_old = bool(flags.is_recheck or (is_benefits_update and _already_has_practice_note(tab.patient_notes_text)))
    remove_need_id = is_benefits_update and not is_need_id_case
    is_ins_found = bool(
        verif is not None and verif.status in {"eligible", "not_eligible", "materials_only"}
    )

    sym_text, sym_replaced, sym_removed = _apply_note_lifecycle(
        tab.symptoms_text,
        all_top_lines,
        replace_existing_dated=sym_replace_old,
        remove_need_id=remove_need_id,
        remove_obsolete_missing=is_ins_found,
        together_line=together_line,
        texts_symptoms_line=texts_sym_line,
        with_fragment=with_frag,  # §2.2.18: With goes in Symptoms, NEVER Patient Notes
        strip_unverified_texts=not bool(flags.texts_sent),
        rev_duplicate=flags.rev_duplicate,
    )

    pat_top_lines = list(all_top_lines)

    pat_text, pat_replaced, pat_removed = _apply_note_lifecycle(
        tab.patient_notes_text,
        pat_top_lines,
        replace_existing_dated=pat_replace_old,
        remove_need_id=remove_need_id,
        remove_obsolete_missing=is_ins_found,
        together_line=together_line,
        texts_symptoms_line=None,  # §2.2.19: text-sent line goes in Symptoms only
        with_fragment=None,  # §2.2.18: With NEVER goes in Patient Notes
        strip_unverified_texts=True,
        strip_all_texting_lines=True,  # Bottom box never keeps notes about texting patients
        rev_duplicate=flags.rev_duplicate,
    )

    sym_matches_muse = (
        _has_muse_signoff(tab.symptoms_text)
        and _canonical_note_for_muse_eq(sym_text) == _canonical_note_for_muse_eq(tab.symptoms_text)
    )
    pat_matches_muse = (
        _has_muse_signoff(tab.patient_notes_text)
        and _canonical_note_for_muse_eq(pat_text) == _canonical_note_for_muse_eq(tab.patient_notes_text)
    )

    # §3.3 Symptoms case-only change workaround
    if (
        not sym_matches_muse
        and sym_text != tab.symptoms_text
        and sym_text.lower() == tab.symptoms_text.lower()
    ):
        if ". -A" in sym_text:
            sym_text = sym_text.replace(". -A", " -A", 1)
            plan.symptoms_case_only_workaround = True
        elif ". -D" in sym_text:
            sym_text = sym_text.replace(". -D", " -D", 1)
            plan.symptoms_case_only_workaround = True

    plan.target_symptoms = None if sym_matches_muse else sym_text
    plan.target_patient_notes = None if pat_matches_muse else pat_text
    plan.old_note_replaced = (False if sym_matches_muse else sym_replaced) or (
        False if pat_matches_muse else pat_replaced
    )
    plan.old_note_removed = (False if sym_matches_muse else sym_removed) or (
        False if pat_matches_muse else pat_removed
    )

    # 12. Completed / checked-out appointment check (§3.1) — MUST NOT edit TAB
    if _is_completed_status(tab):
        plan.should_edit_tab = False
        plan.skip_reason = "completed"
        plan.note_for_clinical_record = "\n".join(all_top_lines)
        return plan

    # 13. Communication flags (§1.3, §2.4, §3.6)
    if (tab.text_pref or "").strip() == "" and (
        inp.exam_type.upper() == "NP" or (tab.text_number or "").strip() == ""
    ):
        phone = (tab.phone_number or tab.text_number or "").strip()
        if phone:
            plan.set_text_pref = True
            plan.text_phone_to_fill = phone

    if (
        (tab.intake_forms or "").strip().lower() == "completed"
        and (tab.mail or "").strip() == ""
    ):
        plan.set_mail_pref = True

    # 14. DIF sends (§1.4 step 6 & §3.20 — new patients only, guarded by Audit History)
    if inp.exam_type.upper() == "NP":
        if tab.dif_email_available and not _audit_shows_dif_sent(tab.audit_history, "email"):
            plan.send_dif_email = True
        if tab.dif_text_available and not _audit_shows_dif_sent(tab.audit_history, "text"):
            plan.send_dif_text = True

    # 15. Skip completely when TAB already has an identical Muse (-D) note and nothing else needs updating
    if sym_matches_muse and pat_matches_muse:
        notes_col_matches = (plan.target_notes_column is None) or (
            re.sub(r"\s*-[AD]\s*$", "", (tab.notes_column_text or "").strip())
            == re.sub(r"\s*-[AD]\s*$", "", plan.target_notes_column.strip())
        )
        ins_status_matches = (not plan.target_insurance_status) or (
            (tab.insurance_status or "").strip().lower()
            == plan.target_insurance_status.strip().lower()
        )
        will_use_matches = (not plan.target_will_use_insurance) or (
            (tab.will_use_insurance or "").strip().lower()
            == plan.target_will_use_insurance.strip().lower()
        )
        if (
            notes_col_matches
            and ins_status_matches
            and will_use_matches
            and not plan.move_to_check_column
            and not plan.set_text_pref
            and not plan.set_mail_pref
            and not plan.send_dif_email
            and not plan.send_dif_text
        ):
            plan.should_edit_tab = False
            plan.skip_reason = "identical_muse_note"

    return plan
