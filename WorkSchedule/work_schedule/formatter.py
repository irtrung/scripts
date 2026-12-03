"""Exact summary, alert, and note formatting per §2.7, §2.8, §2.9, and §4.2."""

from __future__ import annotations

import re
from datetime import date, datetime

from .classifier import (
    format_minutes_12h,
    parse_time_to_minutes,
    patient_initials,
    to_first_last,
    to_last_first,
)
from .models import DayScheduleResult, RelatedGroup, RosterChange, SameDayRemoval, ScheduledVisit

# §2.9 Allowed uppercase abbreviations in summary text
ALLOWED_UPPER_CODES: frozenset[str] = frozenset(
    {
        "EM", "CLE", "F", "SV", "CLS", "VSP", "OOP", "DIF",
        "NP", "EP", "EEX", "CL", "CK", "NW", "OV", "RX", "FIT",
        "ORTHO", "CS", "NS", "RS", "AM", "PM", "PT", "TAB", "II", "III",
    }
)

# §2.9 Prohibited insurance/payment terms in the work schedule summary
_INSURANCE_PAYMENT_RE = re.compile(
    r"\b(?:copay|allowance|self-pay|self\s+pay|materials\s+eligibility|eligibility|"
    r"vsp\s+approved|em\s+approved|eyemed|declined|out\s+of\s+pocket)\b|\$\d+",
    re.IGNORECASE,
)


def format_day_heading(iso_date: str) -> str:
    """Format 'YYYY-MM-DD' as 'Monday, Dec 7' (no leading zero on day)."""
    dt = date.fromisoformat(iso_date)
    return f"{dt.strftime('%A')}, {dt.strftime('%b')} {dt.day}"


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    word = singular if n == 1 else (plural or f"{singular}s")
    return f"{n} {word}"


def _format_last3_times(times: list[str]) -> str:
    """Format ['2:30 PM', '3:00 PM', '3:20 PM'] as '2:30, 3:00, 3:20 PM' when sharing AM/PM."""
    if not times:
        return ""
    parsed: list[tuple[str, str]] = []
    for t in times:
        parts = t.strip().split()
        if len(parts) == 2:
            parsed.append((parts[0], parts[1].upper()))
        else:
            parsed.append((t.strip(), ""))
    suffixes = {suf for _, suf in parsed if suf}
    if len(suffixes) == 1:
        suf = next(iter(suffixes))
        return ", ".join(hm for hm, _ in parsed) + f" {suf}"
    return ", ".join(times)


def _format_visit_cell(visit: ScheduledVisit) -> str:
    name = to_first_last(visit.patient)
    base = f"{visit.time} — {name}, {visit.type}"
    # §4.2: An exam sitting in the check column is marked (check column)
    if not visit.is_check and visit.column == "check":
        base += " (check column)"
    return base


def _format_related_bullet(group: RelatedGroup) -> str:
    names = [to_first_last(p) for p in group.patients]
    if len(names) == 2:
        joined = f"{names[0]} and {names[1]}"
    elif len(names) > 2:
        joined = ", ".join(names[:-1]) + f", and {names[-1]}"
    else:
        joined = names[0] if names else ""
    return f"- {joined} — {group.matched_on}."


def _format_roster_change_bullet(change: RosterChange) -> str | None:
    """Format intraday added/moved roster change for Notes (§2.5, §3.9). Removals go via §2.7."""
    name = to_first_last(change.patient)
    if change.change == "added":
        type_part = f"{change.visit_type}, " if change.visit_type else ""
        return f"Added since last check: {name} ({type_part}{change.to_time})."
    if change.change == "moved":
        return f"Moved: {name} ({change.from_time} → {change.to_time})."
    return None


def format_nightly_summary(
    day_result: DayScheduleResult,
    fill_window_results: list[DayScheduleResult] | None = None,
) -> str:
    """Format the exact §4.2 nightly schedule summary for the Work schedule check chat.

    Returns plain text (Markdown table + bullet sections), with NO insurance/payment info,
    NO all-caps prose, and NO No Doctor blocks (§2.9).
    """
    heading = format_day_heading(day_result.date)
    total_str = _plural(day_result.total_patients, "patient")
    exams_str = _plural(len(day_result.appointments), "exam")
    checks_str = _plural(len(day_result.checks), "check")

    first_str = day_result.first_visit or "none"
    last_str = day_result.last_visit or "none"

    open_count = len(day_result.open_blue_slots)
    if open_count == 0:
        open_part = "0 open blue slots."
    else:
        slot_word = "slot" if open_count == 1 else "slots"
        open_part = f"{open_count} open blue {slot_word}: {', '.join(day_result.open_blue_slots)}."

    header_line = (
        f"{heading} — {total_str}: {exams_str}, {checks_str}. "
        f"First {first_str}, last {last_str}. {open_part}"
    )

    lines: list[str] = [header_line, ""]

    # Two-column table: Appointments left, Checks right (§4.2)
    lines.append("| Appointments | Checks |")
    lines.append("|---|---|")
    row_count = max(len(day_result.appointments), len(day_result.checks), 1)
    for idx in range(row_count):
        left = _format_visit_cell(day_result.appointments[idx]) if idx < len(day_result.appointments) else ""
        if idx < len(day_result.checks):
            right = _format_visit_cell(day_result.checks[idx])
        elif len(day_result.checks) == 0 and idx == 0:
            right = "None"
        else:
            right = ""
        lines.append(f"| {left} | {right} |")

    # Related section (§4.2)
    lines.append("")
    lines.append("Related:")
    if day_result.related:
        for grp in day_result.related:
            lines.append(_format_related_bullet(grp))
    else:
        lines.append("- None.")

    # Notes section (§4.2)
    combined_notes: list[str] = list(day_result.notes)
    for block in day_result.one_time_blocks:
        if block.title == "block_unreadable":
            combined_notes.append(
                f"One-time block {block.start}–{block.end} — block_unreadable."
            )
    for rc in day_result.roster_changes:
        rc_line = _format_roster_change_bullet(rc)
        if rc_line:
            combined_notes.append(rc_line)

    lines.append("")
    lines.append("Notes:")
    if combined_notes:
        for note in combined_notes:
            lines.append(f"- {note}")
    else:
        lines.append("- None.")

    # Fill check section (§2.6 & §4.2) — omit entirely if nothing newly triggers!
    fill_candidates = fill_window_results if fill_window_results is not None else [day_result]
    fill_bullets: list[str] = []
    for fres in fill_candidates:
        triggers = fres.fill.newly_triggered
        if not triggers:
            continue
        f_heading = format_day_heading(fres.date)
        parts: list[str] = []
        if "fully_booked" in triggers:
            parts.append("fully booked")
        if "last3_full" in triggers:
            t_str = _format_last3_times(fres.fill.last3_slot_times)
            if t_str:
                parts.append(f"last 3 slots full ({t_str} all booked)")
            else:
                parts.append("last 3 slots full")
        if parts:
            fill_bullets.append(f"- {f_heading} — {', '.join(parts)}.")

    if fill_bullets:
        lines.append("")
        lines.append("Fill check:")
        lines.extend(fill_bullets)

    return "\n".join(lines)


def format_same_day_removal_alert(removal: SameDayRemoval) -> str:
    """Format §2.7 / §4.2 same-day patient-initiated removal alert.

    Examples:
      9:10AM Rivera, Alex cancel @ 4:09PM
      9:10AM Rivera, Alex RS to 11/17 @ 4:09PM
    """
    appt_mins = parse_time_to_minutes(removal.appointment_time)
    at_mins = parse_time_to_minutes(removal.at)
    appt_compact = format_minutes_12h(appt_mins, compact=True) if appt_mins is not None else removal.appointment_time
    at_compact = format_minutes_12h(at_mins, compact=True) if at_mins is not None else removal.at
    patient_lf = to_last_first(removal.patient)

    if removal.action == "reschedule":
        if removal.rescheduled_to:
            rs_dt = date.fromisoformat(removal.rescheduled_to)
            rs_label = f"{rs_dt.month}/{rs_dt.day}"
            return f"{appt_compact} {patient_lf} RS to {rs_label} @ {at_compact}"
        return f"{appt_compact} {patient_lf} RS @ {at_compact}"
    return f"{appt_compact} {patient_lf} cancel @ {at_compact}"


def format_removal_note_title_and_body(
    removal: SameDayRemoval,
    *,
    max_title_len: int = 45,
) -> tuple[str, str]:
    """Return (title, body) for the §2.7 permitted Notes-column write.

    If the full alert exceeds `max_title_len`, use initials in the title and write
    the full name in the note details (§2.7).
    """
    full_line = format_same_day_removal_alert(removal)
    if len(full_line) <= max_title_len:
        return full_line, full_line

    appt_mins = parse_time_to_minutes(removal.appointment_time)
    at_mins = parse_time_to_minutes(removal.at)
    appt_compact = format_minutes_12h(appt_mins, compact=True) if appt_mins is not None else removal.appointment_time
    at_compact = format_minutes_12h(at_mins, compact=True) if at_mins is not None else removal.at
    inits = patient_initials(removal.patient)

    if removal.action == "reschedule":
        if removal.rescheduled_to:
            rs_dt = date.fromisoformat(removal.rescheduled_to)
            rs_label = f"{rs_dt.month}/{rs_dt.day}"
            short_title = f"{appt_compact} {inits} RS to {rs_label} @ {at_compact}"
        else:
            short_title = f"{appt_compact} {inits} RS @ {at_compact}"
    else:
        short_title = f"{appt_compact} {inits} cancel @ {at_compact}"

    return short_title, full_line


def format_first_patient_alert() -> str:
    """Exact §2.8 / §4.2 main-chat ping when no exam is booked 9:10–9:50 AM."""
    return "No first patient booked today (no exam booked 9:10–9:50 AM)."


def validate_summary_text(text: str) -> list[str]:
    """Check §2.9 constraints: no insurance/payment info, no all-caps prose, no No Doctor blocks."""
    violations: list[str] = []
    if _INSURANCE_PAYMENT_RE.search(text):
        violations.append("Summary contains prohibited insurance/payment information (§2.9).")
    if re.search(r"\bno\s+doctor\b", text, re.IGNORECASE):
        violations.append("Summary mentions a No Doctor block (§2.3, §2.9).")
    # Strip legitimate "With XX <time>" patient initials before scanning for all-caps prose
    scrubbed = re.sub(r"\bWith\s+[A-Z]{2,3}\b", "With xx", text)
    for word in re.findall(r"\b[A-Z]{2,}\b", scrubbed):
        if word not in ALLOWED_UPPER_CODES:
            violations.append(f"Summary contains disallowed all-caps word '{word}' (§2.9).")
    return violations
