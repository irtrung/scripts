"""Zero-PHI DOM redaction, screenshot capture, and Gmail SMTP delivery for TAB schedules."""

from __future__ import annotations

from datetime import date
from email.message import EmailMessage
import os
from pathlib import Path
import re
import smtplib
import ssl
from typing import Any

from .classifier import CHECK_TYPES, EXAM_TYPES
from .models import DayScheduleResult
from .selectors import DEFAULT_LIVE_SELECTORS, TabSelectors


SAFE_APPT_TYPES: frozenset[str] = EXAM_TYPES | CHECK_TYPES
SAFE_BLOCK_TITLES: frozenset[str] = frozenset({"No Doctor", "Lunch", "Break", "Meeting"})
SAFE_UI_TOKENS: frozenset[str] = frozenset(
    {
        "(a)",
        "(ck)",
        "(e)",
        "(a) (e)",
        "(ck) (e)",
        "Booked",
        "[Note]",
        "[Event]",
        "[Redacted]",
    }
)
DEFAULT_GMAIL_ADDRESS = "davidqnguyenod@gmail.com"

_TIME_TEXT_RE = re.compile(r"^\d{1,2}:\d{2}\s*[AP]M$", re.IGNORECASE)
_TYPE_ALT = "|".join(re.escape(t) for t in sorted(SAFE_APPT_TYPES, key=len, reverse=True))
_APPT_WITH_CL_AND_AGE_RE = re.compile(
    rf"^(?:(?:{_TYPE_ALT})(?:\s+CL)?|Booked)(?:\s+\(\d{{1,3}}\))?$"
)


def load_env_file(env_path: Path) -> None:
    """Load key=value pairs from ``.env`` if present without overriding existing env vars."""
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(dotenv_path=env_path, override=False)
        return
    except ImportError:
        pass

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def _normalize_scrub_tokens(patient_names_to_scrub: list[str] | None) -> list[str]:
    """Return deduplicated name tokens (len >= 3) sorted longest-first for safe scrubbing."""
    if not patient_names_to_scrub:
        return []
    tokens: set[str] = set()
    for raw in patient_names_to_scrub:
        for part in re.split(r"[\s,;/()]+", str(raw)):
            cleaned = part.strip()
            if len(cleaned) >= 3:
                tokens.add(cleaned)
    return sorted(tokens, key=len, reverse=True)


def redact_schedule_table_dom(
    page: Any,
    target_date: date,
    selectors: TabSelectors = DEFAULT_LIVE_SELECTORS,
    *,
    age_by_appt_id: dict[str, int] | None = None,
    patient_names_to_scrub: list[str] | None = None,
) -> dict[str, Any]:
    """Redact patient names in TAB schedule grid while keeping exam types (+CL, +age) and N. Notes text."""
    caption_text = (
        f"{selectors.provider_name} — {target_date.strftime('%a, %b %d, %Y')} "
        "(Redacted)"
    )
    safe_types_sorted = sorted(SAFE_APPT_TYPES, key=len, reverse=True)
    safe_block_titles_sorted = sorted(SAFE_BLOCK_TITLES)
    scrub_tokens = _normalize_scrub_tokens(patient_names_to_scrub)
    age_map = {
        str(k): int(v)
        for k, v in (age_by_appt_id or {}).items()
        if isinstance(v, int) and 0 <= v <= 130
    }

    result = page.evaluate(
        """({ providerName, captionText, safeTypes, safeBlockTitles, ageByApptId, scrubTokens }) => {
            const tables = Array.from(document.querySelectorAll('table.schedule-table'));
            const table = tables.find(t => t.querySelector('tr.fixed-header')) || tables[0] || null;
            if (!table) {
                return {
                    found: false,
                    caption: '',
                    non_notes_cell_texts: [],
                    notes_cell_texts: [],
                    redacted_count: 0,
                };
            }

            const headerRow = table.querySelector('tr.fixed-header') || table.querySelector('tr');
            let examCol = null;
            let checkCol = null;
            let notesCol = null;
            if (headerRow) {
                Array.from(headerRow.children).forEach((cell, idx) => {
                    const txt = (cell.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    if (txt === providerName.toLowerCase()) {
                        if (examCol === null) examCol = idx;
                        else if (checkCol === null) checkCol = idx;
                    } else if (notesCol === null && txt.includes('notes')) {
                        notesCol = idx;
                    }
                });
            }

            let caption = table.querySelector('caption');
            if (!caption) {
                caption = document.createElement('caption');
                table.insertBefore(caption, table.firstChild);
            }
            caption.textContent = captionText;
            caption.style.captionSide = 'top';
            caption.style.textAlign = 'left';
            caption.style.fontFamily = 'Arial, sans-serif';
            caption.style.fontSize = '14px';
            caption.style.fontWeight = 'bold';
            caption.style.padding = '8px 10px';
            caption.style.backgroundColor = '#1f2937';
            caption.style.color = '#ffffff';

            const escapeRe = (s) => s.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
            const typePatterns = safeTypes.map((code) => ({
                code,
                parenRe: new RegExp('\\\\(\\\\s*' + escapeRe(code) + '\\\\s*\\\\)', 'i'),
                wordRe: new RegExp('\\\\b' + escapeRe(code) + '\\\\b', 'i'),
            }));
            const scrubPatterns = scrubTokens.map(
                (tok) => new RegExp('\\\\b' + escapeRe(tok) + '\\\\b', 'gi')
            );

            const blockTitleMap = new Map(
                safeBlockTitles.map((title) => [title.toLowerCase(), title])
            );
            const allowedUiTokens = new Set(['(a)', '(ck)', '(e)', '(a) (e)', '(ck) (e)']);
            const bookedClassTokens = new Set(['a0', 'a1', 'a2', 'a3', 'a4', 'a5']);
            const timeRe = /^\\d{1,2}:\\d{2}\\s*[AP]M$/i;
            const clTokenRe = /\\bCL\\b/i;

            const nonNotesCellTexts = [];
            const notesCellTexts = [];
            let redactedCount = 0;

            for (const tr of table.querySelectorAll('tr')) {
                if (tr.classList.contains('fixed-header')) continue;
                const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                tds.forEach((td, colIdx) => {
                    const rawText = (td.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (
                        td.classList.contains('header')
                        || td.classList.contains('time')
                        || timeRe.test(rawText)
                    ) {
                        return;
                    }

                    if (rawText === '') {
                        td.textContent = '';
                        return;
                    }

                    const clsStr = (typeof td.className === 'string' ? td.className : '').toLowerCase();
                    const clsTokens = new Set(clsStr.split(/\\s+/).filter(Boolean));
                    const anchor = td.querySelector('a');
                    const color = window.getComputedStyle(anchor || td).color;
                    const hrefs = Array.from(td.querySelectorAll('a')).map(
                        a => (a.getAttribute('href') || '').toLowerCase()
                    );
                    let editApptId = null;
                    for (const h of hrefs) {
                        const m = /javascript:edit\\(\\s*'a'\\s*,\\s*(\\d+)\\s*\\)/.exec(h);
                        if (m) {
                            editApptId = 'a:' + m[1];
                            break;
                        }
                    }
                    const hasEditAppt = editApptId !== null;
                    const hasEditEvent = hrefs.some(h => /javascript:edit\\(\\s*'[er]'/.test(h));
                    const lowerText = rawText.toLowerCase();

                    const isOpenClass = clsTokens.has('t0') || clsTokens.has('em');
                    const isBookedClass = Array.from(clsTokens).some(t => bookedClassTokens.has(t));
                    const isEventClass = clsTokens.has('ev');
                    const isTargetProviderCol = (colIdx === examCol || colIdx === checkCol);
                    const isNotesCol = (notesCol !== null && colIdx === notesCol);

                    let replacement = '[Redacted]';

                    if (isOpenClass && allowedUiTokens.has(lowerText)) {
                        replacement = lowerText;
                    } else if (blockTitleMap.has(lowerText)) {
                        replacement = blockTitleMap.get(lowerText);
                    } else if (isNotesCol) {
                        let cleaned = rawText;
                        for (const sp of scrubPatterns) {
                            cleaned = cleaned.replace(sp, '[Name]');
                        }
                        replacement = cleaned;
                    } else if (
                        hasEditAppt
                        || isBookedClass
                        || (isTargetProviderCol && !isEventClass && !isOpenClass)
                    ) {
                        let matchedCode = null;
                        for (const tp of typePatterns) {
                            if (tp.parenRe.test(rawText) || tp.wordRe.test(rawText)) {
                                matchedCode = tp.code;
                                break;
                            }
                        }
                        if (matchedCode) {
                            if (!matchedCode.toUpperCase().startsWith('CL') && clTokenRe.test(rawText)) {
                                matchedCode = matchedCode + ' CL';
                            }
                            replacement = matchedCode;
                        } else {
                            replacement = 'Booked';
                        }
                        if (editApptId && Object.prototype.hasOwnProperty.call(ageByApptId, editApptId)) {
                            replacement = replacement + ' (' + ageByApptId[editApptId] + ')';
                        }
                    } else if (isEventClass || hasEditEvent) {
                        replacement = '[Event]';
                    } else {
                        replacement = '[Redacted]';
                    }

                    td.textContent = replacement;
                    td.style.color = color;
                    if (isNotesCol) {
                        notesCellTexts.push(replacement);
                    } else {
                        nonNotesCellTexts.push(replacement);
                    }
                    if (replacement !== rawText) {
                        redactedCount += 1;
                    }
                });
            }

            return {
                found: true,
                caption: captionText,
                non_notes_cell_texts: nonNotesCellTexts,
                notes_cell_texts: notesCellTexts,
                redacted_count: redactedCount,
            };
        }""",
        {
            "providerName": selectors.provider_name,
            "captionText": caption_text,
            "safeTypes": safe_types_sorted,
            "safeBlockTitles": safe_block_titles_sorted,
            "ageByApptId": age_map,
            "scrubTokens": scrub_tokens,
        },
    )
    return dict(result)


def verify_zero_phi_grid_text(
    cell_texts: list[str],
    *,
    notes_cell_texts: list[str] | None = None,
    patient_names_to_scrub: list[str] | None = None,
) -> list[str]:
    """Return any cell strings that violate the zero-PHI allowlist or still contain patient names."""
    allowed_exact = SAFE_APPT_TYPES | SAFE_BLOCK_TITLES | SAFE_UI_TOKENS
    offending: list[str] = []
    for raw in cell_texts:
        text = " ".join(str(raw).split()).strip()
        if not text:
            continue
        if _TIME_TEXT_RE.match(text):
            continue
        if text in allowed_exact:
            continue
        if _APPT_WITH_CL_AND_AGE_RE.match(text):
            continue
        offending.append(text)

    if notes_cell_texts and patient_names_to_scrub:
        scrub_tokens = _normalize_scrub_tokens(patient_names_to_scrub)
        patterns = [re.compile(rf"\b{re.escape(tok)}\b", re.IGNORECASE) for tok in scrub_tokens]
        for raw_note in notes_cell_texts:
            note_text = " ".join(str(raw_note).split()).strip()
            if not note_text:
                continue
            if any(pat.search(note_text) for pat in patterns):
                offending.append("[unscrubbed_note_name]")

    return offending


def capture_redacted_schedule_screenshot(
    page: Any,
    target_date: date,
    output_path: Path,
    selectors: TabSelectors = DEFAULT_LIVE_SELECTORS,
    *,
    age_by_appt_id: dict[str, int] | None = None,
    patient_names_to_scrub: list[str] | None = None,
) -> dict[str, Any]:
    """Redact the schedule grid in-place, verify zero patient names, and save a PNG screenshot."""
    info = redact_schedule_table_dom(
        page,
        target_date,
        selectors=selectors,
        age_by_appt_id=age_by_appt_id,
        patient_names_to_scrub=patient_names_to_scrub,
    )
    if not info.get("found"):
        raise RuntimeError("Schedule grid table not found for redacted screenshot capture.")

    offending = verify_zero_phi_grid_text(
        list(info.get("non_notes_cell_texts", [])),
        notes_cell_texts=list(info.get("notes_cell_texts", [])),
        patient_names_to_scrub=patient_names_to_scrub,
    )
    if offending:
        raise ValueError("Zero-PHI verification failed; refusing to capture/email screenshot.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    locator = page.locator(selectors.grid_container_selector).first
    locator.screenshot(path=str(output_path))
    return {
        "path": str(output_path),
        "redacted_count": int(info.get("redacted_count", 0)),
    }


def format_zero_phi_stats(day_result: DayScheduleResult) -> str:
    """Format a strictly zero-PHI plain-text schedule summary (counts, times, open slots, fill)."""
    parsed_date = date.fromisoformat(day_result.date)
    header_date = parsed_date.strftime("%a, %b %d, %Y")
    exams = len(day_result.appointments)
    checks = len(day_result.checks)
    total = day_result.total_patients

    first_visit = day_result.first_visit or "None"
    last_visit = day_result.last_visit or "None"
    open_slots = day_result.open_blue_slots
    open_slots_text = ", ".join(open_slots) if open_slots else "None"

    lines = [
        f"Date: {header_date}",
        f"Patients: {total} ({exams} exams, {checks} checks)",
        f"First visit: {first_visit}",
        f"Last visit: {last_visit}",
        f"Open blue slots ({len(open_slots)}): {open_slots_text}",
    ]

    fill_flags: list[str] = []
    if day_result.fill.fully_booked:
        fill_flags.append("Fully booked")
    if day_result.fill.last3_full:
        fill_flags.append("Last 3 full")
    if fill_flags:
        lines.append(f"Fill status: {', '.join(fill_flags)}")

    return "\n".join(lines)


def send_redacted_screenshot_email(
    target_date: date,
    screenshot_path: Path,
    *,
    gmail_address: str,
    gmail_app_password: str,
    recipient_email: str,
    zero_phi_summary: str | None = None,
) -> str:
    """Email the redacted PNG schedule screenshot via Gmail SMTP SSL."""
    if not gmail_app_password.strip():
        raise RuntimeError(
            "GMAIL_APP_PASSWORD is missing. Set it in .env before sending emails."
        )
    if not screenshot_path.exists():
        raise FileNotFoundError(f"Redacted screenshot not found: {screenshot_path}")

    subject = f"Schedule {target_date.strftime('%a %m/%d')} (Zero-PHI Redacted)"
    body_parts: list[str] = []
    if zero_phi_summary and zero_phi_summary.strip():
        body_parts.append(zero_phi_summary.strip())
    body_parts.append(
        "Attached is the redacted schedule screenshot with patient names removed, "
        "exam types/ages shown, and Notes column text preserved."
    )

    msg = EmailMessage()
    msg["From"] = gmail_address
    msg["To"] = recipient_email
    msg["Subject"] = subject
    msg.set_content("\n\n".join(body_parts))

    attachment_name = f"schedule_{target_date.isoformat()}_redacted.png"
    msg.add_attachment(
        screenshot_path.read_bytes(),
        maintype="image",
        subtype="png",
        filename=attachment_name,
    )

    ssl_context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl_context, timeout=30) as server:
        server.login(gmail_address, gmail_app_password)
        server.send_message(msg)

    return subject
