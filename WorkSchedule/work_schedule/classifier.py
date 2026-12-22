"""Pure schedule parsing, classification, flag extraction, fill check, and sweep logic (§1.4–§3)."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Callable

from .models import (
    AppointmentDetail,
    AuditRecord,
    DayScheduleResult,
    FillStatus,
    GridCell,
    OneTimeBlock,
    RelatedGroup,
    RosterChange,
    SameDayRemoval,
    ScheduledVisit,
)

# §1.4 Work days: Monday (0), Thursday (3), Friday (4), Saturday (5) ONLY.
WORK_WEEKDAYS: frozenset[int] = frozenset({0, 3, 4, 5})

# §2.1 Appointment types — exam vs check is decided by TYPE, not column (§2.2, §3.5, §3.6).
EXAM_TYPES: frozenset[str] = frozenset(
    {"NP", "EP", "EEX", "CL FIT", "ORTHO CS", "OV"}
)
CHECK_TYPES: frozenset[str] = frozenset(
    {
        "CL CK",
        "ORTHO CK",
        "RX CK",
        "DFE",
        "DMV_TEST",
        "DRY_TREAT",
        "GLAUC_TEST",
        "IOP",
        "CAT FU",
    }
)

# §2.5 Keywords in Patient Notes / Symptoms for 2x book / no optos
SPECIAL_NOTE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("2x book", re.compile(r"\b(?:2x\s*book|double\s*book|book(?:ed)?\s*w/|together|book\s*fam|family\s*in)\b", re.IGNORECASE)),
    ("no optos", re.compile(r"\b(?:no\s*optos|no\s*optomap)\b", re.IGNORECASE)),
)

# §2.5 NS/RS history pattern (e.g. "10/12/26 Mon NS", "Mon NS 10/12/26", "10/12/2026 RS unconfirmed")
_NS_RS_DATE_FIRST = re.compile(
    r"\b(?P<date>\d{1,2}/\d{1,2}/\d{2,4})\s+(?:(?P<dow>Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+)?(?P<kind>NS|RS)\b(?P<tail>[^\n.;]*)",
    re.IGNORECASE,
)
_NS_RS_KIND_FIRST = re.compile(
    r"\b(?:(?P<dow>Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+)?(?P<kind>NS|RS)\s+(?P<date>\d{1,2}/\d{1,2}/\d{2,4})\b(?P<tail>[^\n.;]*)",
    re.IGNORECASE,
)

# §2.5 Stale "With [initials] [time]" pattern
_WITH_NOTE_RE = re.compile(
    r"\bWith\s+(?P<initials>[A-Z]{2,3})\s+(?P<time>\d{1,2}:\d{2}(?:\s*[AP]M)?)\b",
    re.IGNORECASE,
)

# §2.7 Valid patient-initiated online user IDs
PATIENT_ONLINE_USER_IDS: frozenset[str] = frozenset({"PATIENT@", "PATIENT#"})


# ---------------------------------------------------------------------------
# Date & time helpers
# ---------------------------------------------------------------------------


def is_work_day(d: date) -> bool:
    """Return True iff `d` is Monday, Thursday, Friday, or Saturday (§1.4)."""
    return d.weekday() in WORK_WEEKDAYS


def next_work_days(start_after: date, count: int = 3) -> list[date]:
    """Return the next `count` work days strictly after `start_after` (§1.4, §2.6)."""
    days: list[date] = []
    cur = start_after + timedelta(days=1)
    while len(days) < count:
        if is_work_day(cur):
            days.append(cur)
        cur += timedelta(days=1)
    return days


def parse_time_to_minutes(label: str | None) -> int | None:
    """Parse '9:10 AM', '10:30AM', '14:20', '2:30 PM' into minutes since midnight."""
    if not label:
        return None
    s = label.strip().upper()
    m = re.match(r"^(\d{1,2}):(\d{2})\s*([AP]M)?$", s)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = m.group(3)
    if ampm == "AM":
        if hour == 12:
            hour = 0
    elif ampm == "PM":
        if hour != 12:
            hour += 12
    else:
        # Ambiguous 12-hour clinic time without AM/PM (e.g. "With AB 2:30"):
        # Clinic hours are 8:00 AM–7:59 PM, so 1:00–7:59 without AM/PM is PM.
        if 1 <= hour <= 7:
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def format_minutes_12h(total_minutes: int, compact: bool = False) -> str:
    """Format minutes since midnight as '9:10 AM' (or '9:10AM' if compact=True)."""
    hour24, minute = divmod(total_minutes, 60)
    ampm = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12
    if hour12 == 0:
        hour12 = 12
    sep = "" if compact else " "
    return f"{hour12}:{minute:02d}{sep}{ampm}"


def normalize_time_label(label: str) -> str:
    """Normalize any valid time string to 'H:MM AM/PM'."""
    mins = parse_time_to_minutes(label)
    if mins is None:
        return label.strip()
    return format_minutes_12h(mins, compact=False)


def parse_short_date(text: str) -> date | None:
    """Parse MM/DD/YY, MM/DD/YYYY, or YYYY-MM-DD."""
    s = text.strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def compute_age(dob: date, on_date: date) -> int:
    """Compute whole-year age on `on_date`."""
    years = on_date.year - dob.year
    if (on_date.month, on_date.day) < (dob.month, dob.day):
        years -= 1
    return years


# ---------------------------------------------------------------------------
# Name normalization helpers
# ---------------------------------------------------------------------------


def to_last_first(name: str) -> str:
    """Normalize 'First Last' or 'Last, First' to 'Last, First' (§4.1)."""
    clean = " ".join(name.strip().split())
    if not clean:
        return ""
    if "," in clean:
        parts = [p.strip() for p in clean.split(",", 1)]
        return f"{parts[0]}, {parts[1]}" if parts[1] else parts[0]
    tokens = clean.split()
    if len(tokens) == 1:
        return tokens[0]
    return f"{tokens[-1]}, {' '.join(tokens[:-1])}"


def to_first_last(name: str) -> str:
    """Normalize 'Last, First' or 'First Last' to 'First Last' (§4.2)."""
    clean = " ".join(name.strip().split())
    if not clean:
        return ""
    if "," in clean:
        last, first = [p.strip() for p in clean.split(",", 1)]
        return f"{first} {last}".strip()
    return clean


def patient_initials(name: str) -> str:
    """Return 2-letter uppercase initials (First + Last) from either name format."""
    clean = " ".join(name.strip().split())
    if not clean:
        return ""
    if "," in clean:
        last, first = [p.strip() for p in clean.split(",", 1)]
        f_ch = first[0] if first else ""
        l_ch = last[0] if last else ""
        return f"{f_ch}{l_ch}".upper()
    tokens = clean.split()
    if len(tokens) == 1:
        return tokens[0][:2].upper()
    return f"{tokens[0][0]}{tokens[-1][0]}".upper()


def canonical_patient_key(name: str) -> str:
    """Case-insensitive canonical key for matching patients across snapshots and diffs."""
    return re.sub(r"\s+", " ", to_last_first(name).strip().lower())


# ---------------------------------------------------------------------------
# Cell status, color, and appointment type classification (§2.1 & §2.2)
# ---------------------------------------------------------------------------


_RGB_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)",
    re.IGNORECASE,
)

# Longest-first pattern for all known appointment type codes (§2.1)
_ALL_KNOWN_TYPES_SORTED: tuple[str, ...] = tuple(
    sorted(EXAM_TYPES | CHECK_TYPES, key=len, reverse=True)
)
_TYPE_CODE_ALTERNATION = "|".join(re.escape(t) for t in _ALL_KNOWN_TYPES_SORTED)
_TYPE_IN_PARENS_RE = re.compile(rf"\(\s*({_TYPE_CODE_ALTERNATION})\s*\)", re.IGNORECASE)
_TYPE_PREFIX_RE = re.compile(rf"^({_TYPE_CODE_ALTERNATION})(?:\s*[-–/:,]\s*|\s+)(.+)$", re.IGNORECASE)
_TYPE_SUFFIX_RE = re.compile(rf"^(.+?)(?:\s*[-–/:,]\s*|\s+)({_TYPE_CODE_ALTERNATION})$", re.IGNORECASE)
_TYPE_ANYWHERE_RE = re.compile(
    rf"(?<![A-Za-z])({_TYPE_CODE_ALTERNATION})(?![A-Za-z])",
    re.IGNORECASE,
)
_EXAM_CL_ALTERNATION = "|".join(
    re.escape(t) for t in sorted(EXAM_TYPES, key=len, reverse=True) if not t.startswith("CL")
)
_EXAM_CL_MODIFIER_RE = re.compile(
    rf"(?<![A-Za-z])({_EXAM_CL_ALTERNATION})(?:\s*[/+&-]\s*|\s+)CL(?![A-Za-z])",
    re.IGNORECASE,
)


def parse_tab_cell_text(raw_text: str) -> tuple[str | None, str | None]:
    """Extract (patient_name, appointment_type) from a TAB grid cell's inner text.

    Handles formats such as:
      'Rivera, Alex (EP)'
      'Rivera, Alex - NP'
      'Rivera, Alex\\nCL CK'
      'NP - Rivera, Alex'
    """
    if not raw_text:
        return None, None
    cleaned = re.sub(r"\(\s*(?:a|e|p|ck)\s*\)", " ", raw_text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None, None

    # Contact-lens modifier on an exam code (e.g. 'NP CL', 'EP/CL', '(EEX CL)'): keep the base
    # exam code so classification works; the CL suffix is still visible in the raw cell text.
    cleaned = _EXAM_CL_MODIFIER_RE.sub(lambda m: m.group(1), cleaned)

    # 1. Parenthesized code: e.g. 'Rivera, Alex (EP)'
    m_paren = _TYPE_IN_PARENS_RE.search(cleaned)
    if m_paren:
        appt_type = re.sub(r"\s+", " ", m_paren.group(1).upper())
        name_part = (cleaned[: m_paren.start()] + " " + cleaned[m_paren.end() :]).strip(" -–/:,")
        name_part = re.sub(r"\s+", " ", name_part)
        return (name_part or None), appt_type

    # 2. Trailing code: e.g. 'Rivera, Alex - NP' or 'Rivera, Alex CL CK'
    m_suf = _TYPE_SUFFIX_RE.match(cleaned)
    if m_suf:
        name_part = m_suf.group(1).strip(" -–/:,")
        appt_type = re.sub(r"\s+", " ", m_suf.group(2).upper())
        if name_part:
            return name_part, appt_type

    # 3. Leading code: e.g. 'NP - Rivera, Alex'
    m_pre = _TYPE_PREFIX_RE.match(cleaned)
    if m_pre:
        appt_type = re.sub(r"\s+", " ", m_pre.group(1).upper())
        name_part = m_pre.group(2).strip(" -–/:,")
        if name_part:
            return name_part, appt_type

    # 4. Fallback: known code anywhere in text (e.g. trailing markers like 'Rivera, Alex EP *' or '(O)')
    m_any = _TYPE_ANYWHERE_RE.search(cleaned)
    if m_any:
        appt_type = re.sub(r"\s+", " ", m_any.group(1).upper())
        name_part = (cleaned[: m_any.start()] + " " + cleaned[m_any.end() :]).strip(" -–/:,")
        name_part = re.sub(r"\s+", " ", name_part)
        return (name_part or None), appt_type

    return cleaned, None


def _classify_rgb_color(color_str: str, column: str, has_patient: bool) -> str | None:
    m = _RGB_RE.search(color_str)
    if not m:
        return None
    r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
    alpha = float(m.group(4)) if m.group(4) is not None else 1.0
    if alpha == 0.0 or (r >= 250 and g >= 250 and b >= 250):
        return None
    # TAB light-blue open slot: rgb(193, 222, 251)
    if not has_patient and 170 <= r <= 215 and 205 <= g <= 235 and b >= 240:
        return "open_blue_slot" if column == "exam" else "open_check_slot"
    if r >= 200 and g < 80 and b < 80:
        return "unconfirmed"
    if 80 <= r < 200 and g < 60 and b < 60:
        return "confirmed"
    if r < 80 and g >= 150 and b < 80:
        return "online_unconfirmed"
    if r < 60 and 40 <= g < 150 and b < 60:
        return "online_confirmed"
    if r >= 80 and g < 80 and b >= 80:
        return "checked_in"
    if has_patient and r < 120 and b >= 150:
        return "checked_out"
    if r >= 200 and g >= 200 and b < 150:
        return "event_block"
    return None


def classify_appointment_type(type_code: str | None) -> str | None:
    """Classify appointment type code into 'exam', 'check', or None if unknown (§2.1, §2.2)."""
    if not type_code:
        return None
    norm = re.sub(r"\s+", " ", type_code.strip().upper())
    if (
        norm in CHECK_TYPES
        or norm.startswith("CL CK")
        or norm.endswith(" CK")
        or norm.endswith("_CK")
        or norm == "CK"
    ):
        return "check"
    if norm in EXAM_TYPES:
        return "exam"
    m_any = _TYPE_ANYWHERE_RE.search(norm)
    if m_any:
        matched = re.sub(r"\s+", " ", m_any.group(1).upper())
        return "check" if matched in CHECK_TYPES else "exam"
    return None


def classify_cell_color(color_token: str, column: str = "exam", has_patient: bool = True) -> str | None:
    """Map TAB grid cell appearance/colour or CSS class to semantic status (§2.2).

    Returns one of:
      'unconfirmed', 'confirmed', 'online_unconfirmed', 'online_confirmed',
      'checked_in', 'checked_out', 'event_block', 'open_blue_slot', 'open_check_slot',
      or None if unclassifiable / white empty buffer ('em').
    """
    raw = (color_token or "").strip()
    if not raw:
        return None
    tok = re.sub(r"[\s_-]+", " ", raw.lower())
    word_tokens = set(raw.lower().split())

    # Confirmed TAB CSS classes (task-105)
    if "a0" in word_tokens:
        return "unconfirmed"
    if "a1" in word_tokens:
        return "confirmed"
    if "a5" in word_tokens:
        return "online_unconfirmed"
    if "ev" in word_tokens:
        return "event_block"
    if "t0" in word_tokens:
        if not has_patient:
            return "open_blue_slot" if column == "exam" else "open_check_slot"
    if word_tokens == {"em"} or ("em" in word_tokens and not (word_tokens & {"a0", "a1", "a5", "ev", "t0"})):
        return None

    # Exact / semantic tokens
    if "no doctor" in tok:
        return "event_block"
    if "open check" in tok or "(ck)" in tok or "light blue" in tok:
        return "open_check_slot"
    if "open blue" in tok or (not has_patient and "blue" in tok and column == "exam"):
        return "open_blue_slot"
    if "yellow" in tok or "event" in tok or "block" in tok:
        return "event_block"
    if "bright red" in tok or "light red" in tok or tok in {"red", "#ff0000", "#f44336", "unconfirmed"}:
        return "unconfirmed"
    if "dark red" in tok or "maroon" in tok or tok in {"#8b0000", "#990000", "#b71c1c", "confirmed"}:
        return "confirmed"
    if "very dark green" in tok or "dark green" in tok or tok in {"#004d00", "#006400", "#1b5e20", "online confirmed"}:
        return "online_confirmed"
    if "bright green" in tok or "light green" in tok or "lime" in tok or tok in {"green", "#00ff00", "#4caf50", "online unconfirmed"}:
        return "online_unconfirmed"
    if "purple" in tok or "violet" in tok or tok in {"#800080", "#6a1b9a", "checked in"}:
        return "checked_in"
    if "blue" in tok or tok in {"#0000ff", "#1976d2", "checked out"}:
        if not has_patient:
            return "open_blue_slot" if column == "exam" else "open_check_slot"
        return "checked_out"

    # Computed rgb(...) / rgba(...) fallback
    rgb_class = _classify_rgb_color(raw, column=column, has_patient=has_patient)
    if rgb_class is not None:
        return rgb_class

    return None


def is_no_doctor_block(text: str) -> bool:
    """Return True if a block label represents a 'No Doctor' block (§2.3, §2.9)."""
    return bool(re.search(r"\bno\s+doctor\b", text or "", re.IGNORECASE))


def is_appointment_confirmed(detail: AppointmentDetail) -> bool:
    """§2.2 & §3.12 strict confirmed test: Status == confirmed AND 24-hour call checked.

    Never trusts the 'Online Appointment Confirmed' label alone.
    """
    status_norm = (detail.status_field or "").strip().lower()
    is_status_confirmed = status_norm in {"confirmed", "online confirmed"}
    return is_status_confirmed and bool(detail.call_24h_checked)


def is_completed_readonly(detail: AppointmentDetail) -> bool:
    """§3.4 Completed appointment (Status Complete + no Finished button) is read-only."""
    status_norm = (detail.status_field or "").strip().lower()
    return status_norm in {"complete", "completed"} and not detail.has_finished_button


# ---------------------------------------------------------------------------
# Open blue slots & Fill check (§2.3 & §2.6)
# ---------------------------------------------------------------------------


def compute_open_blue_slots(cells: list[GridCell]) -> list[str]:
    """Compute start times of empty blue exam-column slots that can host a 20-min exam (§2.3).

    Rules:
    - Only empty blue cells (`td.t0` / `is_open_blue`) in the exam column count as open starts.
    - Pre-open rows (8:00–8:50 AM, i.e., < 9:00 AM) are NOT open slots.
    - `(ck)` slots and No Doctor blocks never count.
    - Single 10-minute gaps (whether isolated `td.em` buffers or isolated `td.t0`) are NOT open slots.
    - In TAB's real grid, a 20-minute open slot can be either two consecutive `td.t0` rows or
      a `td.t0` start row followed by an unscheduled white `td.em` (`is_empty_buffer`) second half;
      greedy 20-minute packing ensures a 30-minute gap counts as 1 slot (+ 10-min buffer)
      and a 40-minute gap counts as 2 slots.
    """
    open_mins: set[int] = set()
    empty_buffer_mins: set[int] = set()
    for cell in cells:
        if cell.column != "exam":
            continue
        if cell.patient_name or cell.is_event_block or cell.is_open_ck:
            continue
        if is_no_doctor_block(cell.raw_text):
            continue
        m = parse_time_to_minutes(cell.time_label)
        if m is None or m < 9 * 60:  # exclude pre-open 8:00–8:50 AM
            continue
        is_open = cell.is_open_blue or (
            classify_cell_color(cell.color_token, column="exam", has_patient=False) == "open_blue_slot"
        )
        if is_open:
            open_mins.add(m)
        elif cell.is_empty_buffer:
            empty_buffer_mins.add(m)

    if not open_mins:
        return []

    free_exam_mins = open_mins | empty_buffer_mins
    sorted_mins = sorted(open_mins)
    used: set[int] = set()
    result_mins: list[int] = []
    for m in sorted_mins:
        if m in used:
            continue
        # Needs m (blue open start) and m + 10 (blue open or white empty buffer) to host a 20-min exam
        if (m + 10) in free_exam_mins and (m + 10) not in used:
            result_mins.append(m)
            used.add(m)
            used.add(m + 10)

    return [format_minutes_12h(m) for m in result_mins]


def evaluate_fill_status(
    appointments: list[ScheduledVisit],
    open_blue_slots: list[str],
) -> FillStatus:
    """Evaluate fully-booked and last-3-full status (§2.6).

    - Fully-booked: 0 open blue slots.
    - Last-3-full: the last 3 template exam slots of the day are all booked.
      An exam in the check column counts as a booked exam; `(ck)` and No Doctor
      slots are already excluded; trailing 10-min buffers are excluded because
      `open_blue_slots` only contains 20-min bookable starts.
    """
    fully_booked = len(open_blue_slots) == 0

    # Build ordered list of template exam slots: (minutes, is_booked, time_label)
    # Deduplicate same-time double-booked exams so a double-book counts as 1 template slot.
    slot_map: dict[int, tuple[bool, str]] = {}
    for open_t in open_blue_slots:
        m = parse_time_to_minutes(open_t)
        if m is not None:
            slot_map[m] = (False, normalize_time_label(open_t))
    for appt in appointments:
        m = parse_time_to_minutes(appt.time)
        if m is not None:
            slot_map[m] = (True, normalize_time_label(appt.time))

    ordered_slots = [slot_map[k] for k in sorted(slot_map.keys())]
    if len(ordered_slots) >= 3:
        last3 = ordered_slots[-3:]
        last3_full = all(is_booked for is_booked, _ in last3)
        last3_times = [label for _, label in last3] if last3_full else []
    else:
        last3_full = False
        last3_times = []

    return FillStatus(
        fully_booked=fully_booked,
        last3_full=last3_full,
        last3_slot_times=last3_times,
    )


# ---------------------------------------------------------------------------
# Related patients detection (§2.4)
# ---------------------------------------------------------------------------


def _norm_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D+", "", phone)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) >= 7 else None


def _norm_str(val: str | None) -> str | None:
    if not val:
        return None
    clean = re.sub(r"\s+", " ", val.strip().lower())
    return clean if clean else None


def find_related_patients(
    visits: list[ScheduledVisit],
    schedule_date: date,
    *,
    ethnicity_compatible_fn: Callable[[str, str], bool] | None = None,
) -> list[RelatedGroup]:
    """Detect confirmed related groups and likely-relative pairs (§2.4).

    Never includes phone numbers, addresses, emails, or ethnicity labels in output.
    """
    # Deduplicate by canonical patient key (a patient with exam + check on same day is 1 person)
    by_key: dict[str, ScheduledVisit] = {}
    for v in visits:
        k = canonical_patient_key(v.patient)
        if k not in by_key or (by_key[k].detail is None and v.detail is not None):
            by_key[k] = v

    unique_visits = list(by_key.values())
    n = len(unique_visits)
    if n < 2:
        return []

    # Union-Find for confirmed demographic matches (any appointment times on same day)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    pair_reasons: dict[tuple[int, int], set[str]] = defaultdict(set)

    for i in range(n):
        di = unique_visits[i].detail
        if di is None:
            continue
        for j in range(i + 1, n):
            dj = unique_visits[j].detail
            if dj is None:
                continue
            reasons: set[str] = set()
            if _norm_phone(di.phone) and _norm_phone(di.phone) == _norm_phone(dj.phone):
                reasons.add("phone")
            if _norm_str(di.address) and _norm_str(di.address) == _norm_str(dj.address):
                reasons.add("address")
            if _norm_str(di.email) and _norm_str(di.email) == _norm_str(dj.email):
                reasons.add("email")
            same_member = (
                _norm_str(di.insurance_member_id)
                and _norm_str(di.insurance_member_id) == _norm_str(dj.insurance_member_id)
            )
            same_sub_plan = (
                _norm_str(di.insurance_subscriber)
                and _norm_str(di.insurance_subscriber) == _norm_str(dj.insurance_subscriber)
                and (
                    not _norm_str(di.insurance_plan)
                    or not _norm_str(dj.insurance_plan)
                    or _norm_str(di.insurance_plan) == _norm_str(dj.insurance_plan)
                )
            )
            if same_member or same_sub_plan:
                reasons.add("insurance")

            if reasons:
                union(i, j)
                pair_reasons[(i, j)].update(reasons)

    groups_by_root: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        groups_by_root[find(idx)].append(idx)

    related: list[RelatedGroup] = []
    confirmed_pairs: set[tuple[int, int]] = set()

    for members in groups_by_root.values():
        if len(members) < 2:
            continue
        all_reasons: set[str] = set()
        for a_idx in range(len(members)):
            for b_idx in range(a_idx + 1, len(members)):
                i, j = min(members[a_idx], members[b_idx]), max(members[a_idx], members[b_idx])
                confirmed_pairs.add((i, j))
                all_reasons.update(pair_reasons.get((i, j), set()))
        ordered_reasons = [r for r in ("phone", "address", "email", "insurance") if r in all_reasons]
        if len(ordered_reasons) == 1:
            matched_on = f"shared {ordered_reasons[0]}"
        elif len(ordered_reasons) == 2:
            matched_on = f"shared {ordered_reasons[0]} and {ordered_reasons[1]}"
        else:
            matched_on = "shared " + ", ".join(ordered_reasons[:-1]) + f", and {ordered_reasons[-1]}"
        related.append(
            RelatedGroup(
                patients=[unique_visits[i].patient for i in members],
                matched_on=matched_on,
                confirmed=True,
            )
        )

    # Fallback: likely relatives (ONLY when no confirmed demographic match between the pair)
    for i in range(n):
        di = unique_visits[i].detail
        ti = parse_time_to_minutes(unique_visits[i].time)
        if di is None or di.dob is None or ti is None:
            continue
        age_i = compute_age(di.dob, schedule_date)
        for j in range(i + 1, n):
            if (i, j) in confirmed_pairs:
                continue
            dj = unique_visits[j].detail
            tj = parse_time_to_minutes(unique_visits[j].time)
            if dj is None or dj.dob is None or tj is None:
                continue
            # Must be booked within a few minutes of each other (<= 30 min)
            if abs(ti - tj) > 30:
                continue
            age_j = compute_age(dj.dob, schedule_date)
            age_diff = abs(age_i - age_j)
            similar_age = age_diff <= 10
            parent_child = 20 <= age_diff <= 40
            if not (similar_age or parent_child):
                continue
            # Ethnicity filter applies ONLY to likely-relative fallback, never prints ethnicity labels
            if ethnicity_compatible_fn is not None:
                if not ethnicity_compatible_fn(unique_visits[i].patient, unique_visits[j].patient):
                    continue
            reason = "booked close together, similar age" if similar_age else "booked close together, parent/child age gap"
            related.append(
                RelatedGroup(
                    patients=[unique_visits[i].patient, unique_visits[j].patient],
                    matched_on=f"likely relatives ({reason})",
                    confirmed=False,
                )
            )

    return related


# ---------------------------------------------------------------------------
# Appointment flags (§2.5, §3.8, §3.13)
# ---------------------------------------------------------------------------


def extract_notes_and_flags(
    appointments: list[ScheduledVisit],
    checks: list[ScheduledVisit],
    schedule_date: date,
    *,
    is_end_of_day: bool = False,
) -> tuple[list[str], list[str]]:
    """Extract §2.5 Notes bullets and end-of-day never-checked-in list.

    Returns (notes_bullets, never_checked_in_patients).
    Never includes insurance/payment info (§2.9) or private contact details (§0).
    """
    notes: list[str] = []
    never_checked_in: list[str] = []
    all_visits = sorted(
        [*appointments, *checks],
        key=lambda v: (parse_time_to_minutes(v.time) or 0, v.patient),
    )

    # 1. Double-booked exam slots (§2.5, §3.8) — neutral Notes bullet only
    exams_by_time: dict[int, list[ScheduledVisit]] = defaultdict(list)
    for appt in appointments:
        m = parse_time_to_minutes(appt.time)
        if m is not None:
            exams_by_time[m].append(appt)
    for m in sorted(exams_by_time.keys()):
        group = exams_by_time[m]
        if len(group) >= 2:
            names = " and ".join(to_first_last(v.patient) for v in group)
            notes.append(f"{names} both booked {format_minutes_12h(m)} — double-booked slot.")

    # Build lookup for stale "With [initials] [time]" verification
    roster_initials_by_time: dict[int, set[str]] = defaultdict(set)
    for v in all_visits:
        vm = parse_time_to_minutes(v.time)
        if vm is not None:
            roster_initials_by_time[vm].add(patient_initials(v.patient))

    # 2. Per-visit flags from appointment detail records
    for v in all_visits:
        display_name = to_first_last(v.patient)
        detail = v.detail

        # End-of-day never checked in (§2.5)
        if is_end_of_day and v.status in {"confirmed", "online_confirmed"}:
            never_checked_in.append(v.patient)

        if detail is None:
            continue

        # 2a. Minor / guardian (§2.5)
        if detail.dob is not None:
            age = compute_age(detail.dob, schedule_date)
            if age < 18:
                if detail.guardian_name and detail.guardian_name.strip():
                    notes.append(
                        f"{display_name}, age {age} — minor, guardian {detail.guardian_name.strip()}."
                    )
                else:
                    notes.append(
                        f"{display_name}, age {age} — minor, guardian info blank."
                    )

        # 2b. NS / RS history — from Patient Notes / Symptoms ONLY, never Audit History (§2.5)
        combined_clinical_notes = f"{detail.symptoms}\n{detail.patient_notes}"
        ns_matches = list(_NS_RS_DATE_FIRST.finditer(combined_clinical_notes)) + list(
            _NS_RS_KIND_FIRST.finditer(combined_clinical_notes)
        )
        seen_ns_keys: set[tuple[str, str]] = set()
        for match in ns_matches:
            raw_dt = match.group("date")
            parsed_dt = parse_short_date(raw_dt)
            kind = match.group("kind").upper()
            tail = (match.group("tail") or "").lower()
            if parsed_dt is None:
                continue
            # Suppress if patient has come in since that NS/RS (§2.5)
            if (
                detail.last_completed_visit_date is not None
                and detail.last_completed_visit_date > parsed_dt
            ):
                continue
            key = (parsed_dt.isoformat(), kind)
            if key in seen_ns_keys:
                continue
            seen_ns_keys.add(key)
            dow_str = parsed_dt.strftime("%a")
            unconf_suffix = ", unconfirmed" if "unconfirmed" in tail else ""
            notes.append(
                f"{display_name} — {parsed_dt.strftime('%m/%d/%y')} {dow_str} {kind}{unconf_suffix}."
            )

        # 2c. 2x book / no optos (§2.5) — one short line per visit, once per appointment
        matched_tags: list[str] = []
        for label, pat in SPECIAL_NOTE_PATTERNS:
            if pat.search(combined_clinical_notes):
                matched_tags.append(label)
        if matched_tags:
            notes.append(f"{display_name} — {', '.join(matched_tags)} in notes.")

        # 2d. Rev duplicate? (§2.5)
        if detail.rev_duplicate_asterisk:
            notes.append(f"{display_name} — Rev duplicate?")

        # 2e. Stale "With [initials] [time]" note (§2.5) — Notes-column & Symptoms only
        with_source = f"{detail.notes_column_text}\n{detail.symptoms}"
        seen_with: set[tuple[str, int]] = set()
        for wm in _WITH_NOTE_RE.finditer(with_source):
            ref_initials = wm.group("initials").upper()
            ref_time_raw = wm.group("time").strip()
            ref_mins = parse_time_to_minutes(ref_time_raw)
            if ref_mins is None:
                continue
            if (ref_initials, ref_mins) in seen_with:
                continue
            seen_with.add((ref_initials, ref_mins))
            if ref_initials not in roster_initials_by_time.get(ref_mins, set()):
                notes.append(
                    f"{display_name} — stale 'With {ref_initials} {format_minutes_12h(ref_mins)}' note."
                )

        # 2f. Schedule cell vs appointment page status discrepancy (§2.2, §3.13)
        page_status_norm = (detail.status_field or "").strip().lower()
        if v.status == "online_unconfirmed" and page_status_norm in {"confirmed", "online confirmed"}:
            notes.append(
                f"{display_name} — status discrepancy (grid shows Online Unconfirmed, appointment page says Status Confirmed)."
            )
        elif v.status in {"confirmed", "online_confirmed"} and page_status_norm in {"active", "unconfirmed"}:
            notes.append(
                f"{display_name} — status discrepancy (grid shows {v.status.replace('_', ' ')}, appointment page says {detail.status_field})."
            )

    return notes, never_checked_in


# ---------------------------------------------------------------------------
# First-patient check (§2.8)
# ---------------------------------------------------------------------------


def has_first_patient(appointments: list[ScheduledVisit]) -> bool:
    """Return True iff there is a booked exam in 9:10–9:50 AM inclusive (§2.8).

    Counts booked exam slots only (excludes checks, No Doctor blocks, and open slots).
    """
    for appt in appointments:
        if appt.is_check:
            continue
        m = parse_time_to_minutes(appt.time)
        if m is not None and (9 * 60 + 10) <= m <= (9 * 60 + 50):
            return True
    return False


# ---------------------------------------------------------------------------
# Intraday roster diff & Same-day patient-initiated removal sweep (§2.5 & §2.7)
# ---------------------------------------------------------------------------


def diff_roster(
    previous_roster: list[dict[str, str]],
    current_visits: list[ScheduledVisit],
) -> list[RosterChange]:
    """Diff current day's roster against a prior snapshot (§2.5, §3.9).

    `previous_roster` entries have keys: {"patient": "Last, First", "time": "H:MM AM/PM", "type": "NP"}.
    A patient moved to the check column is still present in `current_visits` and is NOT a removal.
    """
    prev_by_key: dict[str, dict[str, str]] = {
        canonical_patient_key(item["patient"]): item for item in previous_roster
    }
    curr_by_key: dict[str, ScheduledVisit] = {
        canonical_patient_key(v.patient): v for v in current_visits
    }

    changes: list[RosterChange] = []

    # Added or moved
    for key, visit in curr_by_key.items():
        if key not in prev_by_key:
            changes.append(
                RosterChange(
                    patient=visit.patient,
                    change="added",
                    from_time=None,
                    to_time=visit.time,
                    visit_type=visit.type,
                )
            )
        else:
            prev_time = normalize_time_label(prev_by_key[key].get("time", ""))
            curr_time = normalize_time_label(visit.time)
            if prev_time and curr_time and prev_time != curr_time:
                changes.append(
                    RosterChange(
                        patient=visit.patient,
                        change="moved",
                        from_time=prev_time,
                        to_time=curr_time,
                        visit_type=visit.type,
                    )
                )

    # Removed
    for key, prev_item in prev_by_key.items():
        if key not in curr_by_key:
            changes.append(
                RosterChange(
                    patient=to_last_first(prev_item["patient"]),
                    change="removed",
                    from_time=normalize_time_label(prev_item.get("time", "")),
                    to_time=None,
                    visit_type=prev_item.get("type"),
                )
            )

    return changes


def evaluate_same_day_removals(
    schedule_date: date,
    roster_changes: list[RosterChange],
    previous_roster: list[dict[str, str]],
    audit_records: list[AuditRecord],
    already_reported: set[str],
    *,
    current_time: datetime | None = None,
) -> list[SameDayRemoval]:
    """Filter removed appointments through ALL §2.7 same-day removal rules.

    Alert ONLY when ALL of these hold:
    1. Cancelled or rescheduled ON the appointment day (audit timestamp date == schedule_date).
    2. Audit History clearly shows patient initiated it: User ID PATIENT@ or PATIENT#, Role ONLINE.
    3. Patient was not moved to the check column (already excluded by diff_roster),
       and was not already checked in or past their appointment time.
    4. Not already reported (dedup via `already_reported`).
    """
    prev_by_key: dict[str, dict[str, str]] = {
        canonical_patient_key(item["patient"]): item for item in previous_roster
    }
    removals: list[SameDayRemoval] = []

    for change in roster_changes:
        if change.change != "removed":
            continue
        key = canonical_patient_key(change.patient)
        prev_item = prev_by_key.get(key, {})

        # Rule 3a: ignore if previously checked in or checked out
        prev_status = (prev_item.get("status") or "").strip().lower()
        if prev_status in {"checked_in", "checked_out"}:
            continue

        appt_time_label = change.from_time or normalize_time_label(prev_item.get("time", ""))
        appt_mins = parse_time_to_minutes(appt_time_label)

        # Find matching patient-initiated same-day audit record
        matching_record: AuditRecord | None = None
        for rec in audit_records:
            if canonical_patient_key(rec.patient_name) != key:
                continue
            if rec.appointment_date != schedule_date:
                continue
            if rec.action.lower() not in {"cancel", "reschedule"}:
                continue
            # Rule 1: cancelled/rescheduled ON the appointment day
            if rec.event_timestamp.date() != schedule_date:
                continue
            # Rule 2: User ID PATIENT@ or PATIENT#, Role ONLINE
            if rec.user_id.strip().upper() not in PATIENT_ONLINE_USER_IDS:
                continue
            if rec.role.strip().upper() != "ONLINE":
                continue
            # Rule 3b: was not already past their appointment time when cancelled
            if appt_mins is not None:
                event_mins = rec.event_timestamp.hour * 60 + rec.event_timestamp.minute
                # Note: if current_time is checked before event, we compare event_mins vs appt_mins?
                # Wait: §4.4 Example 3 has "9:10AM Rivera, Alex cancel @ 4:09PM" — a patient may
                # cancel online or reschedule; the spec says "was not already checked in or past
                # their appointment time" when the patient is checked during the sweep. We only
                # skip if previously marked checked_in/checked_out or explicitly past_time in snapshot.
                if prev_item.get("past_time") is True:
                    continue
            matching_record = rec
            break

        if matching_record is None:
            continue

        at_label = format_minutes_12h(
            matching_record.event_timestamp.hour * 60 + matching_record.event_timestamp.minute
        )
        dedup_id = f"{schedule_date.isoformat()}|{key}|{appt_time_label}|{matching_record.action.lower()}"
        if dedup_id in already_reported:
            continue

        removals.append(
            SameDayRemoval(
                patient=to_last_first(change.patient),
                appointment_time=appt_time_label,
                action=matching_record.action.lower(),
                at=at_label,
                rescheduled_to=(
                    matching_record.rescheduled_to.isoformat()
                    if matching_record.rescheduled_to
                    else None
                ),
            )
        )

    return removals


def removal_note_target_slot(schedule_date: date) -> str:
    """Return the target Notes-column time slot for a §2.7 same-day removal note.

    Weekdays: 9:00 AM slot (typically empty).
    Saturdays: 5:30 PM slot (or later where there is space).
    """
    return "5:30 PM" if schedule_date.weekday() == 5 else "9:00 AM"


# ---------------------------------------------------------------------------
# Full day assembly from raw GridCells + AppointmentDetails
# ---------------------------------------------------------------------------


def build_day_schedule(
    schedule_date: date,
    cells: list[GridCell],
    details_by_patient: dict[str, AppointmentDetail] | None = None,
    *,
    provider_name: str = "D. Nguyen",
    is_end_of_day: bool = False,
    raw_grid_text: str | None = None,
    ethnicity_compatible_fn: Callable[[str, str], bool] | None = None,
) -> DayScheduleResult:
    """Classify a full day's raw TAB grid cells into a structured DayScheduleResult (§2, §4.1)."""
    if not is_work_day(schedule_date):
        return DayScheduleResult(
            date=schedule_date.isoformat(),
            is_work_day=False,
            status="skipped_not_work_day",
        )

    details_lookup: dict[str, AppointmentDetail] = {}
    if details_by_patient:
        for k, v in details_by_patient.items():
            details_lookup[canonical_patient_key(k)] = v

    # Filter strictly to the target provider column (§1.4)
    provider_cells = [
        c for c in cells if (c.provider or provider_name).strip().lower() == provider_name.strip().lower()
    ]

    appointments: list[ScheduledVisit] = []
    checks: list[ScheduledVisit] = []
    one_time_blocks: list[OneTimeBlock] = []
    needs_review = False

    for cell in provider_cells:
        # Note-only cells in Notes column (or check column without a patient) are skipped (§2.1, §3.7)
        if cell.column == "notes":
            continue
        if cell.is_open_ck:
            continue

        # Event / block cells (§2.3, §3.16)
        if cell.is_event_block or classify_cell_color(cell.color_token, cell.column, bool(cell.patient_name)) == "event_block":
            if is_no_doctor_block(cell.raw_text):
                continue  # Ignore No Doctor blocks entirely (§2.3, §2.9)
            if cell.is_recurring_block:
                continue  # Recurring blocks are excluded (§2.3)
            start_lbl = normalize_time_label(cell.time_label)
            end_lbl = normalize_time_label(cell.end_time_label) if cell.end_time_label else start_lbl
            title = "block_unreadable" if cell.block_unreadable else (cell.raw_text.strip() or "block_unreadable")
            if title == "block_unreadable":
                needs_review = True
            one_time_blocks.append(OneTimeBlock(start=start_lbl, end=end_lbl, title=title))
            continue

        # Empty / note-only cells without a patient name
        if not cell.patient_name or not cell.patient_name.strip():
            continue

        # Booked visit — classify by TYPE, not column (§2.2, §3.5, §3.6)
        kind = classify_appointment_type(cell.appointment_type)
        status = classify_cell_color(cell.color_token, column=cell.column, has_patient=True)
        if kind is None or status is None or status in {"open_blue_slot", "open_check_slot", "event_block"}:
            needs_review = True
            continue

        norm_patient = to_last_first(cell.patient_name)
        norm_time = normalize_time_label(cell.time_label)
        norm_end = normalize_time_label(cell.end_time_label) if cell.end_time_label else None
        detail = details_lookup.get(canonical_patient_key(norm_patient))

        visit = ScheduledVisit(
            time=norm_time,
            patient=norm_patient,
            type=re.sub(r"\s+", " ", (cell.appointment_type or "").strip().upper()),
            column=cell.column,
            status=status,
            end_time=norm_end,
            is_check=(kind == "check"),
            detail=detail,
        )
        if kind == "check":
            checks.append(visit)
        else:
            appointments.append(visit)

    appointments.sort(key=lambda v: (parse_time_to_minutes(v.time) or 0, v.patient))
    checks.sort(key=lambda v: (parse_time_to_minutes(v.time) or 0, v.patient))

    all_visits = sorted(
        [*appointments, *checks],
        key=lambda v: (parse_time_to_minutes(v.time) or 0, v.patient),
    )

    if not all_visits and not needs_review:
        return DayScheduleResult(
            date=schedule_date.isoformat(),
            is_work_day=True,
            open_blue_slots=compute_open_blue_slots(provider_cells),
            one_time_blocks=one_time_blocks,
            status="skipped_no_patients",
        )

    first_visit = all_visits[0].time if all_visits else None
    last_visit = all_visits[-1].time if all_visits else None
    last_visit_end = all_visits[-1].end_time if all_visits else None

    open_blue_slots = compute_open_blue_slots(provider_cells)
    fill = evaluate_fill_status(appointments, open_blue_slots)
    related = find_related_patients(
        all_visits,
        schedule_date,
        ethnicity_compatible_fn=ethnicity_compatible_fn,
    )
    notes, never_checked_in = extract_notes_and_flags(
        appointments,
        checks,
        schedule_date,
        is_end_of_day=is_end_of_day,
    )

    return DayScheduleResult(
        date=schedule_date.isoformat(),
        is_work_day=True,
        appointments=appointments,
        checks=checks,
        first_visit=first_visit,
        last_visit=last_visit,
        last_visit_end=last_visit_end,
        open_blue_slots=open_blue_slots,
        one_time_blocks=one_time_blocks,
        related=related,
        notes=notes,
        fill=fill,
        status="needs_review" if needs_review else "ok",
        never_checked_in=never_checked_in,
        raw_grid_text=raw_grid_text if needs_review else None,
    )
