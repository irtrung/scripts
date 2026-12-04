"""Playwright backend, stall-rule session manager, and run orchestrator for Total Recall (TAB)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Protocol

from .classifier import (
    build_day_schedule,
    diff_roster,
    evaluate_same_day_removals,
    format_minutes_12h,
    has_first_patient,
    is_work_day,
    next_work_days,
    parse_tab_cell_text,
    parse_time_to_minutes,
    removal_note_target_slot,
)
from .formatter import (
    format_first_patient_alert,
    format_nightly_summary,
    format_removal_note_title_and_body,
    format_same_day_removal_alert,
)
from .models import AppointmentDetail, AuditRecord, DayScheduleResult, GridCell, SameDayRemoval
from .run_logger import RunLogger
from .selectors import DEFAULT_LIVE_SELECTORS, TabSelectors
from .state_store import ScheduleStateStore


class TabSessionStalledError(RuntimeError):
    """Raised when TAB stalls, sign-in fails, or the site reports 'in use' (§1.2, §3.1)."""


class TabSessionExpiredError(RuntimeError):
    """Raised when the TAB session redirects back to sign-in mid-run (§1.2, §3.15)."""


class ScheduleBackend(Protocol):
    """Abstract interface implemented by PlaywrightTabBackend and fake test backends."""

    def open_and_sign_in(self) -> str:
        """Open TAB, handle login/Jwt quirk/PAUSE POINT 1, and return sign-in outcome."""
        ...

    def close(self) -> None:
        """Close the browser session cleanly."""
        ...

    def read_day_grid(
        self,
        target_date: date,
        *,
        include_details: bool = True,
    ) -> tuple[list[GridCell], dict[str, AppointmentDetail], str, int]:
        """Return (cells, details_by_patient, raw_grid_text, grid_load_ms) for `target_date`."""
        ...

    def read_audit_records(self, target_date: date) -> list[AuditRecord]:
        """Read appointment-level / audit-history records for `target_date` (§2.7)."""
        ...

    def add_notes_column_note(
        self,
        target_date: date,
        slot_time: str,
        title: str,
        body: str,
    ) -> bool:
        """Single permitted write (§0, §2.7): add a note in the Notes column only."""
        ...


@dataclass(slots=True)
class RunOutput:
    """Structured output returned by any WorkScheduleRunner mode."""

    mode: str
    run_date: str
    skipped: bool = False
    skip_reason: str | None = None
    day_results: list[DayScheduleResult] = field(default_factory=list)
    nightly_summary_text: str | None = None  # Work schedule check chat
    first_patient_alert_text: str | None = None  # Main chat ONLY (§2.8)
    same_day_removal_alerts: list[str] = field(default_factory=list)  # Work schedule check chat ONLY (§2.7)
    removal_notes_written: list[dict[str, str]] = field(default_factory=list)
    working_notes_path: str | None = None
    error: str | None = None


def _default_pause_handler(message: str) -> None:
    print(f"\n[OPERATOR PAUSE] {message}")
    input("Press ENTER once ready to continue...")


class PlaywrightTabBackend:
    """Playwright-backed Total Recall (TAB) reader implementing §1–§3 safety rules."""

    def __init__(
        self,
        page: Any,
        *,
        selectors: TabSelectors = DEFAULT_LIVE_SELECTORS,
        pause_handler: Callable[[str], None] = _default_pause_handler,
        logger: RunLogger | None = None,
        grid_timeout_ms: int = 15_000,
        sign_in_settle_timeout_ms: int = 45_000,
    ) -> None:
        self.page = page
        self.selectors = selectors
        self.pause_handler = pause_handler
        self.logger = logger
        self.grid_timeout_ms = grid_timeout_ms
        self.sign_in_settle_timeout_ms = sign_in_settle_timeout_ms
        self._closed = False

    def _log(self, event_type: str, **details: Any) -> None:
        if self.logger is not None:
            self.logger.log_event(event_type, **details)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        ctx = getattr(self.page, "context", None)
        browser = getattr(ctx, "browser", None) if ctx else None
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if ctx is None and browser is None:
            try:
                self.page.close()
            except Exception:
                pass

    def _body_text(self) -> str:
        try:
            return self.page.locator("body").inner_text(timeout=3000)
        except Exception:
            return ""

    def _is_login_or_challenge_present(self) -> tuple[bool, bool]:
        """Return (has_login_form, has_2fa_challenge)."""
        if self.selectors.grid_container_selector:
            try:
                if self.page.locator(self.selectors.grid_container_selector).first.is_visible(timeout=300):
                    return False, False
            except Exception:
                pass
        url = (getattr(self.page, "url", "") or "").lower()
        has_2fa = False
        has_login = self.selectors.b2c_login_url_fragment.lower() in url
        try:
            if self.selectors.two_factor_selector:
                has_2fa = self.page.locator(self.selectors.two_factor_selector).first.is_visible(timeout=500)
        except Exception:
            has_2fa = False
        try:
            if not has_login and self.selectors.login_form_selector:
                has_login = self.page.locator(self.selectors.login_form_selector).first.is_visible(timeout=500)
        except Exception:
            pass
        return has_login, has_2fa

    def _handle_jwt_error_if_present(self) -> bool:
        """§1.2 & §3.2: handle Jwt Token redirect failure by clicking < Back To Home or reloading."""
        body = self._body_text()
        if (
            self.selectors.jwt_error_text.lower() in body.lower()
            or self.selectors.jwt_token_error_fragment.lower() in body.lower()
        ):
            self._log("jwt_token_redirect_recovery", url=getattr(self.page, "url", ""))
            try:
                back_btn = self.page.locator(self.selectors.back_to_home_selector).first
                if back_btn.is_visible(timeout=1500):
                    back_btn.click()
                    self.page.wait_for_load_state("domcontentloaded", timeout=self.sign_in_settle_timeout_ms)
                    return True
            except Exception:
                pass
            self.page.reload(wait_until="domcontentloaded", timeout=self.sign_in_settle_timeout_ms)
            return True
        return False

    def _check_in_use_or_stall(self) -> None:
        body = self._body_text().lower()
        if "in use" in body and ("session" in body or "another" in body or "total recall" in body or "already" in body):
            raise TabSessionStalledError("TAB reported session is in use.")

    def _wait_for_grid_ready(self, retries: int = 2) -> int:
        """§1.3 & §3.14: explicit wait on grid container + spinner clear, with bounded retry."""
        if not self.selectors.grid_container_selector:
            raise TabSessionStalledError(
                "grid_container_selector is not configured — run `--discover` first (§1.3 & §5)."
            )
        t0 = time.monotonic()
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            self._handle_jwt_error_if_present()
            self._check_in_use_or_stall()
            has_login, has_2fa = self._is_login_or_challenge_present()
            if has_login or has_2fa:
                raise TabSessionExpiredError("Session redirected to sign-in while waiting for grid.")
            try:
                self.page.locator(self.selectors.grid_container_selector).first.wait_for(
                    state="visible",
                    timeout=self.grid_timeout_ms,
                )
                # Wait for loading spinner to disappear if present (§3.14)
                if self.selectors.loading_spinner_selector:
                    try:
                        spinner = self.page.locator(self.selectors.loading_spinner_selector).first
                        if spinner.is_visible(timeout=300):
                            spinner.wait_for(state="hidden", timeout=self.grid_timeout_ms)
                    except Exception:
                        pass
                return int((time.monotonic() - t0) * 1000)
            except Exception as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(0.5)
        raise TabSessionStalledError(f"Schedule grid did not settle after retries: {last_err}")

    def open_and_sign_in(self) -> str:
        """Navigate to TAB start URL (§1.1), handle PAUSE POINT 1 & Jwt Token quirk (§1.2)."""
        self._log("navigate_start_url", url=self.selectors.start_url)
        try:
            self.page.goto(
                self.selectors.start_url,
                wait_until="domcontentloaded",
                timeout=self.sign_in_settle_timeout_ms,
            )
        except Exception as exc:
            raise TabSessionStalledError(f"Failed to load TAB start URL: {exc}") from exc

        self._handle_jwt_error_if_present()
        self._check_in_use_or_stall()

        has_login, has_2fa = self._is_login_or_challenge_present()
        if has_login and not has_2fa and _vault_autofill(self.page, "scripts.tab"):
            self._log("vault_autofill_submitted")
            self._handle_jwt_error_if_present()
            has_login, has_2fa = self._is_login_or_challenge_present()
        if has_login or has_2fa:
            self._log(
                "pause_point_1_sign_in",
                login_form_detected=has_login,
                two_factor_detected=has_2fa,
            )
            self.pause_handler(
                "PAUSE POINT 1 (§1.2): Complete TAB sign-in (b2clogin.com sjdoc login) in the browser window. "
                "Note: the first Sign In click may take ~30s — wait and do not click twice."
            )
            self._handle_jwt_error_if_present()
            self._check_in_use_or_stall()

        # Confirm grid loads after sign-in
        try:
            self._wait_for_grid_ready(retries=2)
        except TabSessionExpiredError as exc:
            raise TabSessionStalledError(f"Still on sign-in screen after PAUSE POINT 1: {exc}") from exc

        return "signed_in_2fa" if has_2fa else ("signed_in_manual" if has_login else "session_active")

    def escape_to_home(self) -> None:
        """§3.3 Escape hatch when stuck in a notes/appointment screen."""
        if not self.selectors.home_escape_selector:
            return
        try:
            btn = self.page.locator(self.selectors.home_escape_selector).first
            if btn.is_visible(timeout=1500):
                btn.click()
                self._wait_for_grid_ready(retries=1)
        except Exception:
            pass

    def _navigate_to_date(self, target_date: date) -> None:
        """Navigate the TAB grid to `target_date` using confirmed §1.3 date controls."""
        if self.selectors.date_input_selector:
            date_input = self.page.locator(self.selectors.date_input_selector).first
            if date_input.is_visible(timeout=2000):
                # TAB's input[name='appDate'] expects MM/DD/YYYY (observed 2026-12-01, task-105)
                if "appDate" in self.selectors.date_input_selector or self.selectors.date_go_button_selector:
                    target_str = target_date.strftime("%m/%d/%Y")
                else:
                    target_str = target_date.isoformat()
                try:
                    current_val = (date_input.input_value() or "").strip()
                except Exception:
                    current_val = ""
                if current_val == target_str:
                    return
                date_input.fill(target_str)
                if self.selectors.date_go_button_selector:
                    go_btn = self.page.locator(self.selectors.date_go_button_selector).first
                    if go_btn.count() > 0 and go_btn.is_visible(timeout=1000):
                        go_btn.click()
                    else:
                        date_input.press("Enter")
                else:
                    date_input.press("Enter")
                self._wait_for_grid_ready(retries=2)
                return

    def read_day_grid(
        self,
        target_date: date,
        *,
        include_details: bool = True,
    ) -> tuple[list[GridCell], dict[str, AppointmentDetail], str, int]:
        """Read D. Nguyen's exam/check/notes columns for `target_date` (§1.3, §2.1, §2.2)."""
        self._navigate_to_date(target_date)
        grid_load_ms = self._wait_for_grid_ready(retries=2)

        raw_grid_text = self.page.locator(self.selectors.grid_container_selector).first.inner_text()
        if not self.selectors.exam_cell_selector:
            cells = self._read_struts_schedule_table()
        else:
            cells = self._read_selector_grid_rows()

        details_by_patient: dict[str, AppointmentDetail] = {}
        if include_details and self.selectors.detail_container_selector:
            for cell in cells:
                if (
                    cell.patient_name
                    and cell.column in {"exam", "check"}
                    and cell.detail_url
                    and cell.patient_name not in details_by_patient
                ):
                    try:
                        if cell.detail_url.startswith("javascript:"):
                            self._navigate_to_date(target_date)
                            detail = self._read_appointment_detail_via_click(
                                cell.patient_name, cell.detail_url
                            )
                        else:
                            detail = self._read_appointment_detail(cell.patient_name, cell.detail_url)
                        if detail is not None:
                            details_by_patient[cell.patient_name] = detail
                            if not cell.appointment_type and detail.appointment_type:
                                cell.appointment_type = detail.appointment_type
                    except Exception as exc:
                        self._log(
                            "appointment_detail_error",
                            date=target_date.isoformat(),
                            error=str(exc),
                        )
                        self.escape_to_home()

        return cells, details_by_patient, raw_grid_text, grid_load_ms

    def _read_struts_schedule_table(self) -> list[GridCell]:
        """Parse TAB's live Struts `table.schedule-table` grid (confirmed 2026-12-01, task-105)."""
        payload = self.page.evaluate(
            """(providerName) => {
                const tables = Array.from(document.querySelectorAll('table.schedule-table'));
                const table = tables.find(t => t.querySelector('tr.fixed-header')) || tables[0] || null;
                if (!table) return { examCol: null, checkCol: null, notesCol: null, rows: [] };
                const headerRow = table.querySelector('tr.fixed-header') || table.querySelector('tr');
                let examCol = null;
                let checkCol = null;
                let notesCol = null;
                if (headerRow) {
                    const hCells = Array.from(headerRow.children);
                    hCells.forEach((cell, idx) => {
                        const txt = (cell.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        if (txt === providerName.toLowerCase()) {
                            if (examCol === null) examCol = idx;
                            else if (checkCol === null) checkCol = idx;
                        } else if (notesCol === null && txt.includes('notes')) {
                            notesCol = idx;
                        }
                    });
                }
                if (examCol === null) {
                    return { examCol: null, checkCol: null, notesCol: null, rows: [] };
                }
                const targetCols = [
                    ['exam', examCol],
                    ['check', checkCol],
                    ['notes', notesCol],
                ].filter(([, idx]) => idx !== null);

                const rows = [];
                for (const tr of table.querySelectorAll('tr')) {
                    if (tr.classList.contains('fixed-header')) continue;
                    const tds = Array.from(tr.children);
                    const timeEl = tr.querySelector('td.header') || tds[0];
                    const timeLabel = timeEl ? (timeEl.innerText || '').replace(/\\s+/g, ' ').trim() : '';
                    if (!/^\\d{1,2}:\\d{2}\\s*[AP]M$/i.test(timeLabel)) continue;
                    const rowCells = [];
                    for (const [colName, colIdx] of targetCols) {
                        const td = tds[colIdx];
                        if (!td) continue;
                        const cls = td.className || '';
                        const bg = window.getComputedStyle(td).backgroundColor || '';
                        const rawText = (td.innerText || '').trim();
                        const links = Array.from(td.querySelectorAll('a')).map(a => ({
                            href: a.getAttribute('href') || '',
                            text: (a.innerText || '').trim()
                        }));
                        rowCells.push({ colName, cls, bg, rawText, links });
                    }
                    rows.push({ timeLabel, rowCells });
                }
                return { examCol, checkCol, notesCol, rows };
            }""",
            self.selectors.provider_name,
        )

        cells: list[GridCell] = []
        seen_entries: dict[tuple[str, str], GridCell] = {}
        edit_re = re.compile(r"javascript:edit\(\s*'([aer])'\s*,\s*(\d+)\s*\)", re.IGNORECASE)

        for row in payload.get("rows", []):
            time_label = row["timeLabel"]
            row_mins = parse_time_to_minutes(time_label)
            end_plus_10 = format_minutes_12h(row_mins + 10) if row_mins is not None else None

            for c in row["rowCells"]:
                col_name = c["colName"]
                cls = c["cls"]
                cls_tokens = set(cls.lower().split())
                bg = c["bg"]
                raw_text = c["rawText"]
                links = c["links"]

                edit_kind: str | None = None
                edit_id: str | None = None
                edit_href: str | None = None
                has_a_link = False
                has_ck_link = False

                for lnk in links:
                    href = lnk["href"]
                    l_txt = lnk["text"].lower()
                    m_edit = edit_re.search(href)
                    if m_edit:
                        edit_kind = m_edit.group(1).lower()
                        edit_id = m_edit.group(2)
                        edit_href = href
                    elif href.lower().startswith("javascript:appt("):
                        if "(ck)" in l_txt:
                            has_ck_link = True
                        elif "(a)" in l_txt:
                            has_a_link = True

                # Deduplicate multi-row 20+ min appointments and multi-row event blocks
                if edit_kind and edit_id:
                    dedup_key = (col_name, f"{edit_kind}:{edit_id}")
                    if dedup_key in seen_entries:
                        prev_cell = seen_entries[dedup_key]
                        if end_plus_10:
                            prev_cell.end_time_label = end_plus_10
                        if not prev_cell.raw_text and raw_text:
                            prev_cell.raw_text = raw_text
                            if edit_kind == "a":
                                pname, atype = parse_tab_cell_text(raw_text)
                                prev_cell.patient_name = pname
                                prev_cell.appointment_type = atype
                        continue

                color_token = cls if (cls_tokens & {"a0", "a1", "a5", "ev", "t0", "em"}) else bg

                if edit_kind in {"r", "e"} or "ev" in cls_tokens:
                    gc = GridCell(
                        time_label=time_label,
                        column=col_name,
                        raw_text=raw_text,
                        color_token=color_token or "yellow",
                        end_time_label=end_plus_10,
                        is_event_block=True,
                        is_recurring_block=(edit_kind == "r"),
                        appointment_id=f"{edit_kind}:{edit_id}" if edit_id else None,
                        detail_url=edit_href,
                        provider=self.selectors.provider_name,
                    )
                    if edit_kind and edit_id:
                        seen_entries[(col_name, f"{edit_kind}:{edit_id}")] = gc
                    cells.append(gc)
                    continue

                if edit_kind == "a" or (cls_tokens & {"a0", "a1", "a5"}):
                    pname, atype = parse_tab_cell_text(raw_text)
                    gc = GridCell(
                        time_label=time_label,
                        column=col_name,
                        raw_text=raw_text,
                        color_token=color_token or bg,
                        patient_name=pname,
                        appointment_type=atype,
                        end_time_label=end_plus_10,
                        appointment_id=f"a:{edit_id}" if edit_id else None,
                        detail_url=edit_href,
                        provider=self.selectors.provider_name,
                    )
                    if edit_kind and edit_id:
                        seen_entries[(col_name, f"{edit_kind}:{edit_id}")] = gc
                    cells.append(gc)
                    continue

                is_open_blue = "t0" in cls_tokens and col_name == "exam" and not has_ck_link
                is_open_ck = ("t0" in cls_tokens and col_name == "check") or has_ck_link
                is_empty_buffer = "em" in cls_tokens and col_name == "exam" and not is_open_blue

                cells.append(
                    GridCell(
                        time_label=time_label,
                        column=col_name,
                        raw_text=raw_text,
                        color_token=color_token or bg,
                        is_open_blue=is_open_blue,
                        is_open_ck=is_open_ck,
                        is_empty_buffer=is_empty_buffer,
                        provider=self.selectors.provider_name,
                    )
                )

        return cells

    def _read_selector_grid_rows(self) -> list[GridCell]:
        """Read grid cells when explicit per-column cell selectors are configured."""
        cells: list[GridCell] = []
        if not self.selectors.time_row_selector:
            return cells

        rows = self.page.locator(self.selectors.time_row_selector)
        row_count = rows.count()
        for idx in range(row_count):
            row = rows.nth(idx)
            time_label = ""
            if self.selectors.time_label_selector:
                t_loc = row.locator(self.selectors.time_label_selector).first
                if t_loc.count() > 0:
                    time_label = t_loc.inner_text().strip()
            if not time_label:
                time_label = (row.get_attribute("data-time") or "").strip()

            for col_name, col_sel in (
                ("exam", self.selectors.exam_cell_selector),
                ("check", self.selectors.check_cell_selector),
                ("notes", self.selectors.notes_cell_selector),
            ):
                if not col_sel:
                    continue
                col_cells = row.locator(col_sel)
                for c_idx in range(col_cells.count()):
                    cell_loc = col_cells.nth(c_idx)
                    provider = (
                        cell_loc.get_attribute("data-provider")
                        or self.selectors.provider_name
                    ).strip()
                    color_token = (
                        cell_loc.get_attribute("data-status-color")
                        or cell_loc.get_attribute("data-color")
                        or cell_loc.get_attribute("class")
                        or ""
                    ).strip()
                    raw_text = cell_loc.inner_text().strip()
                    patient_name = cell_loc.get_attribute("data-patient")
                    appt_type = cell_loc.get_attribute("data-type")
                    end_time = cell_loc.get_attribute("data-end-time")
                    is_open_blue = (cell_loc.get_attribute("data-open-blue") or "").lower() == "true"
                    is_open_ck = (cell_loc.get_attribute("data-open-ck") or "").lower() == "true"
                    is_event_block = (cell_loc.get_attribute("data-event-block") or "").lower() == "true"
                    is_recurring = (cell_loc.get_attribute("data-recurring") or "").lower() == "true"
                    block_unreadable = (cell_loc.get_attribute("data-unreadable") or "").lower() == "true"
                    detail_url = cell_loc.get_attribute("data-detail-url")
                    cell_id = cell_loc.get_attribute("id")

                    cells.append(
                        GridCell(
                            time_label=time_label,
                            column=col_name,
                            raw_text=raw_text,
                            color_token=color_token,
                            patient_name=patient_name,
                            appointment_type=appt_type,
                            end_time_label=end_time,
                            is_open_blue=is_open_blue,
                            is_open_ck=is_open_ck,
                            is_event_block=is_event_block,
                            is_recurring_block=is_recurring,
                            block_unreadable=block_unreadable,
                            cell_id=cell_id,
                            detail_url=detail_url,
                            provider=provider,
                        )
                    )
        return cells

    def _extract_detail_fields_from_current_page(self, patient_name: str) -> AppointmentDetail:
        """Extract Update Appointment fields from the currently loaded detail page."""
        def _txt(sel: str) -> str:
            if not sel:
                return ""
            loc = self.page.locator(sel).first
            if loc.count() == 0:
                return ""
            tag = loc.evaluate("el => el.tagName.toLowerCase()")
            if tag in {"input", "textarea", "select"}:
                return (loc.input_value() or "").strip()
            return loc.inner_text().strip()

        status_field = _txt(self.selectors.detail_status_selector)
        call_24h = False
        if self.selectors.detail_call_24h_checkbox_selector:
            cb = self.page.locator(self.selectors.detail_call_24h_checkbox_selector).first
            if cb.count() > 0:
                call_24h = cb.is_checked()
        if not status_field:
            pc = _txt("input[name='patientConfirm']")
            if pc:
                status_field = pc
            elif call_24h:
                status_field = "Confirmed"
        has_online_label = False
        if self.selectors.detail_online_confirmed_label_selector:
            lbl = self.page.locator(self.selectors.detail_online_confirmed_label_selector).first
            has_online_label = lbl.count() > 0 and lbl.is_visible()
        has_finished = True
        if self.selectors.detail_finished_button_selector:
            fin = self.page.locator(self.selectors.detail_finished_button_selector).first
            has_finished = fin.count() > 0 and fin.is_visible()
        ro_loc = self.page.locator("input[name='readOnly']").first
        if ro_loc.count() > 0:
            ro_val = (ro_loc.input_value() or "").strip().lower()
            if ro_val in {"true", "1", "yes"}:
                has_finished = False

        dob_val = None
        raw_dob = _txt(self.selectors.detail_dob_selector)
        if raw_dob:
            for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
                try:
                    dob_val = datetime.strptime(raw_dob, fmt).date()
                    break
                except ValueError:
                    continue

        g_first = _txt(self.selectors.detail_guardian_selector)
        g_last = _txt(self.selectors.detail_guardian_last_selector)
        guardian_full = f"{g_first} {g_last}".strip() or None

        sub_first = _txt(self.selectors.detail_insurance_subscriber_selector)
        sub_last = _txt(self.selectors.detail_insurance_subscriber_last_selector)
        subscriber_full = f"{sub_first} {sub_last}".strip() or None

        addr_parts = [
            _txt(self.selectors.detail_address_selector),
            _txt("input[name='address2']"),
            _txt("input[name='city']"),
            _txt("input[name='state']"),
            _txt("input[name='zip']"),
        ]
        full_address = ", ".join(p for p in addr_parts if p) or None

        app_type_val = _txt("select[name='appType']")
        hidden_pname = _txt("input[name='patientName']")

        return AppointmentDetail(
            patient_name=patient_name or hidden_pname,
            appointment_type=app_type_val or None,
            dob=dob_val,
            status_field=status_field,
            call_24h_checked=call_24h,
            has_online_confirmed_label=has_online_label,
            has_finished_button=has_finished,
            symptoms=_txt(self.selectors.detail_symptoms_selector),
            patient_notes=_txt(self.selectors.detail_patient_notes_selector),
            guardian_name=guardian_full,
            phone=_txt(self.selectors.detail_phone_selector) or None,
            email=_txt(self.selectors.detail_email_selector) or None,
            address=full_address,
            insurance_subscriber=subscriber_full,
            insurance_plan=_txt(self.selectors.detail_insurance_plan_selector) or None,
            insurance_member_id=_txt(self.selectors.detail_insurance_member_id_selector) or None,
        )

    def _read_appointment_detail_via_click(
        self, patient_name: str, edit_href: str
    ) -> AppointmentDetail | None:
        """Click a Struts `javascript:edit('a', <id>)` link, read details, and click `< back`."""
        try:
            link = self.page.locator(f'a[href="{edit_href}"]').first
            if link.count() == 0:
                return None
            link.click()
            self.page.locator(self.selectors.detail_container_selector).first.wait_for(
                state="visible", timeout=self.grid_timeout_ms
            )
            return self._extract_detail_fields_from_current_page(patient_name)
        finally:
            try:
                if self.selectors.detail_back_to_grid_selector:
                    back = self.page.locator(self.selectors.detail_back_to_grid_selector).first
                    if back.count() > 0 and back.is_visible():
                        back.click()
                        self._wait_for_grid_ready(retries=1)
                    else:
                        self.escape_to_home()
                else:
                    self.escape_to_home()
            except Exception:
                self.escape_to_home()

    def _read_appointment_detail(self, patient_name: str, detail_url: str) -> AppointmentDetail | None:
        """Read Update Appointment page fields via direct URL (§2.1, §2.2, §2.4, §2.5, §3.4)."""
        prev_url = self.page.url
        try:
            self.page.goto(detail_url, wait_until="domcontentloaded", timeout=self.grid_timeout_ms)
            self.page.locator(self.selectors.detail_container_selector).first.wait_for(
                state="visible", timeout=self.grid_timeout_ms
            )
            return self._extract_detail_fields_from_current_page(patient_name)
        finally:
            try:
                navigated_back = False
                if self.selectors.detail_back_to_grid_selector:
                    back = self.page.locator(self.selectors.detail_back_to_grid_selector).first
                    if back.count() > 0 and back.is_visible():
                        back.click()
                        self._wait_for_grid_ready(retries=1)
                        navigated_back = True
                if not navigated_back:
                    self.page.goto(prev_url, wait_until="domcontentloaded", timeout=self.grid_timeout_ms)
                    self._wait_for_grid_ready(retries=1)
            except Exception:
                self.escape_to_home()

    def _read_current_page_audit_table(
        self,
        patient_name: str,
        appt_date: date,
        appt_time: str,
    ) -> list[AuditRecord]:
        """Parse the appointment-level Audit History table on Update Appointment (§2.7, task-185)."""
        if not self.selectors.detail_audit_table_selector:
            return []
        rows_data = self.page.evaluate(
            """(sel) => {
                const tbl = document.querySelector(sel);
                if (!tbl) return [];
                const out = [];
                for (const tr of tbl.querySelectorAll('tr')) {
                    const cells = Array.from(tr.children).map(c => (c.innerText || '').replace(/\\s+/g, ' ').trim());
                    if (cells.length >= 4 && !/^last\\s+update$/i.test(cells[0])) {
                        out.push(cells.slice(0, 4));
                    }
                }
                return out;
            }""",
            self.selectors.detail_audit_table_selector,
        )
        records: list[AuditRecord] = []
        for last_update_str, notif_type, user_id, user_role in rows_data:
            event_dt: datetime | None = None
            for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%m/%d/%Y"):
                try:
                    event_dt = datetime.strptime(last_update_str.strip(), fmt)
                    break
                except ValueError:
                    continue
            if event_dt is None:
                continue

            notif_upper = notif_type.upper()
            rescheduled_to: date | None = None
            if "CANCEL" in notif_upper or "CXL" in notif_upper or "DEL-APP" in notif_upper:
                action = "cancel"
            elif "RESCHED" in notif_upper or "MOVE" in notif_upper or re.search(r"\bRS\b", notif_upper):
                action = "reschedule"
                m_to = re.search(r"\bto\s+(\d{1,2}/\d{1,2}/\d{2,4})\b", notif_type, re.IGNORECASE)
                if m_to:
                    for dfmt in ("%m/%d/%Y", "%m/%d/%y"):
                        try:
                            rescheduled_to = datetime.strptime(m_to.group(1), dfmt).date()
                            break
                        except ValueError:
                            continue
            else:
                action = "other"

            records.append(
                AuditRecord(
                    patient_name=patient_name,
                    appointment_date=appt_date,
                    appointment_time=appt_time,
                    action=action,
                    event_timestamp=event_dt,
                    user_id=user_id.strip(),
                    role=user_role.strip(),
                    rescheduled_to=rescheduled_to,
                )
            )
        return records

    def read_audit_records(self, target_date: date) -> list[AuditRecord]:
        """Stub for live report-level audit trail extraction (§2.7)."""
        return []

    def add_notes_column_note(
        self,
        target_date: date,
        slot_time: str,
        title: str,
        body: str,
    ) -> bool:
        """Single permitted write (§0, §2.7): add a note in the Notes column ONLY."""
        if not (
            self.selectors.note_editor_title_selector
            and self.selectors.note_editor_save_selector
        ):
            return False

        target_mins = parse_time_to_minutes(slot_time)
        self._navigate_to_date(target_date)
        self._wait_for_grid_ready(retries=1)

        # Path A: Custom explicit notes_cell_selector (offline mock DOM tests)
        if self.selectors.notes_cell_selector:
            rows = self.page.locator(self.selectors.time_row_selector)
            for idx in range(rows.count()):
                row = rows.nth(idx)
                row_time = (row.get_attribute("data-time") or "").strip()
                if not row_time and self.selectors.time_label_selector:
                    row_time = row.locator(self.selectors.time_label_selector).first.inner_text().strip()
                row_mins = parse_time_to_minutes(row_time)
                matches_time = (
                    (target_mins is not None and row_mins == target_mins)
                    or row_time.lower() == slot_time.strip().lower()
                )
                if not matches_time:
                    continue
                notes_cell = row.locator(self.selectors.notes_cell_selector).first
                if notes_cell.count() == 0:
                    continue
                add_link = (
                    notes_cell.locator(self.selectors.add_link_selector).first
                    if self.selectors.add_link_selector
                    else notes_cell
                )
                add_link.click()
                self._fill_and_save_note_editor(title, body)
                return True
            return False

        # Path B: Real TAB Struts `table.schedule-table:has(tr.fixed-header)` -> N. Notes column (e) link
        if target_mins is None:
            return False
        event_href = self.page.evaluate(
            """(targetMins) => {
                const tables = Array.from(document.querySelectorAll('table.schedule-table'));
                const table = tables.find(t => t.querySelector('tr.fixed-header')) || tables[0] || null;
                if (!table) return null;
                const headerRow = table.querySelector('tr.fixed-header') || table.querySelector('tr');
                if (!headerRow) return null;
                const hCells = Array.from(headerRow.children);
                const notesCol = hCells.findIndex(c => (c.innerText || '').toLowerCase().includes('notes'));
                if (notesCol === -1) return null;

                const parseMins = (lbl) => {
                    const m = (lbl || '').trim().toUpperCase().match(/^(\\d{1,2}):(\\d{2})\\s*([AP]M)$/);
                    if (!m) return null;
                    let h = parseInt(m[1], 10);
                    const min = parseInt(m[2], 10);
                    if (m[3] === 'AM' && h === 12) h = 0;
                    else if (m[3] === 'PM' && h !== 12) h += 12;
                    return h * 60 + min;
                };

                for (const tr of table.querySelectorAll('tr')) {
                    if (tr.classList.contains('fixed-header')) continue;
                    const tds = Array.from(tr.children);
                    const timeEl = tr.querySelector('td.header') || tds[0];
                    const rowMins = parseMins(timeEl ? timeEl.innerText : '');
                    if (rowMins !== targetMins) continue;
                    const notesTd = tds[notesCol];
                    if (!notesTd) return null;
                    const link = notesTd.querySelector("a[href^='javascript:event(']");
                    return link ? link.getAttribute('href') : null;
                }
                return null;
            }""",
            target_mins,
        )
        if not event_href:
            return False

        self.page.locator(f'a[href="{event_href}"]').first.click()
        self._fill_and_save_note_editor(title, body)
        return True

    def _fill_and_save_note_editor(self, title: str, body: str) -> None:
        """Select 'Other' (if eventList exists), fill title & notes body, save, and wait for grid."""
        self.page.locator(self.selectors.note_editor_title_selector).first.wait_for(
            state="visible", timeout=self.grid_timeout_ms
        )
        if self.selectors.note_editor_event_list_selector:
            ev_sel = self.page.locator(self.selectors.note_editor_event_list_selector).first
            if ev_sel.count() > 0 and ev_sel.is_visible():
                ev_sel.select_option("Other")
        self.page.locator(self.selectors.note_editor_title_selector).first.fill(title)
        if self.selectors.note_editor_body_selector:
            body_loc = self.page.locator(self.selectors.note_editor_body_selector)
            vis_body = body_loc.locator("visible=true")
            (vis_body.first if vis_body.count() > 0 else body_loc.first).fill(body)
        self.page.locator(self.selectors.note_editor_save_selector).first.click()
        self._wait_for_grid_ready(retries=1)


class WorkScheduleRunner:
    """High-level orchestrator for nightly, first-patient, and intraday schedule runs (§1–§5)."""

    def __init__(
        self,
        backend_factory: Callable[[], ScheduleBackend],
        *,
        state_store: ScheduleStateStore | None = None,
        logger: RunLogger | None = None,
        stall_wait_seconds: float = 900.0,  # §1.2 / §3.1: 15 minutes idle with no browser open
        sleep_fn: Callable[[float], None] = time.sleep,
        human_delay_sec: float = 1.0,
        allow_removal_note_write: bool = False,
        pause_handler: Callable[[str], None] = _default_pause_handler,
    ) -> None:
        self.backend_factory = backend_factory
        self.state_store = state_store or ScheduleStateStore()
        self.logger = logger or RunLogger()
        self.stall_wait_seconds = stall_wait_seconds
        self.sleep_fn = sleep_fn
        self.human_delay_sec = human_delay_sec
        self.allow_removal_note_write = allow_removal_note_write
        self.pause_handler = pause_handler

    def _open_session_with_stall_rule(self) -> tuple[ScheduleBackend, str]:
        """§1.2 & §3.1 Stall Rule: close immediately on stall/fail, wait 15m idle, at most 1 retry."""
        last_err: Exception | None = None
        for attempt in (1, 2):
            backend = self.backend_factory()
            try:
                outcome = backend.open_and_sign_in()
                self.logger.log_event("sign_in_success", attempt=attempt, outcome=outcome)
                return backend, outcome
            except TabSessionStalledError as exc:
                last_err = exc
                self.logger.log_event(
                    "tab_stall_detected",
                    attempt=attempt,
                    error=str(exc),
                    action="close_immediately",
                )
                backend.close()
                if attempt == 1:
                    self.logger.log_event(
                        "stall_idle_wait",
                        wait_seconds=self.stall_wait_seconds,
                    )
                    if self.stall_wait_seconds > 0:
                        self.sleep_fn(self.stall_wait_seconds)
                else:
                    raise TabSessionStalledError(
                        f"TAB stalled twice (attempt 2 failed): {last_err}"
                    ) from exc
        raise TabSessionStalledError(str(last_err))

    def _read_day_with_expiry_resume(
        self,
        backend: ScheduleBackend,
        target_date: date,
        *,
        include_details: bool = True,
        is_end_of_day: bool = False,
        sign_in_outcome: str = "ok",
    ) -> DayScheduleResult:
        """Read one day; if session expires mid-run (PAUSE POINT 2), re-sign in once and retry."""
        t0 = time.monotonic()
        try:
            cells, details, raw_text, load_ms = backend.read_day_grid(
                target_date, include_details=include_details
            )
        except TabSessionExpiredError:
            self.logger.log_event("pause_point_2_session_expired", date=target_date.isoformat())
            self.pause_handler(
                f"PAUSE POINT 2 (§1.2, §3.15): Session expired before reading {target_date.isoformat()}. "
                "Re-sign in once in the browser window to resume."
            )
            backend.open_and_sign_in()
            cells, details, raw_text, load_ms = backend.read_day_grid(
                target_date, include_details=include_details
            )

        result = build_day_schedule(
            target_date,
            cells,
            details,
            is_end_of_day=is_end_of_day,
            raw_grid_text=raw_text,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        self.logger.log_day(
            result,
            grid_load_ms=load_ms,
            elapsed_ms=elapsed_ms,
            sign_in_outcome=sign_in_outcome,
        )
        return result

    def _run_same_day_removal_sweep(
        self,
        backend: ScheduleBackend,
        day_date: date,
        day_result: DayScheduleResult,
        output: RunOutput,
    ) -> None:
        """Diff `day_date` against snapshot, verify §2.7 removals, optionally write Notes-col note."""
        day_iso = day_date.isoformat()
        prev_snapshot = self.state_store.get_snapshot(day_iso)
        all_visits = [*day_result.appointments, *day_result.checks]
        if prev_snapshot:
            changes = diff_roster(prev_snapshot, all_visits)
            day_result.roster_changes = changes
            if any(c.change == "removed" for c in changes):
                audit_records = backend.read_audit_records(day_date)
                reported_set = self.state_store.get_reported_removals()
                removals = evaluate_same_day_removals(
                    day_date,
                    changes,
                    prev_snapshot,
                    audit_records,
                    reported_set,
                )
                day_result.same_day_removals = removals
                for rem in removals:
                    alert_text = format_same_day_removal_alert(rem)
                    output.same_day_removal_alerts.append(alert_text)
                    if self.allow_removal_note_write:
                        slot_time = removal_note_target_slot(day_date)
                        title, body = format_removal_note_title_and_body(rem)
                        written = backend.add_notes_column_note(day_date, slot_time, title, body)
                        output.removal_notes_written.append(
                            {
                                "date": day_iso,
                                "slot": slot_time,
                                "title": title,
                                "written": str(written),
                            }
                        )
                self.state_store.mark_removals_reported(day_iso, removals)
        # Update snapshot baseline
        self.state_store.save_snapshot(day_iso, all_visits)

    # ------------------------------------------------------------------
    # Mode 1: Nightly summary + 3-work-day fill check + today EOD sweep
    # ------------------------------------------------------------------

    def run_nightly(self, today: date) -> RunOutput:
        tomorrow = today + timedelta(days=1)
        output = RunOutput(mode="nightly", run_date=today.isoformat())

        # Step 0 — Tomorrow gate (§1.4, §3.17): skip silently if tomorrow is not a work day
        if not is_work_day(tomorrow):
            output.skipped = True
            output.skip_reason = "skipped_not_work_day"
            self.logger.log_event(
                "nightly_skipped",
                tomorrow=tomorrow.isoformat(),
                reason="not_work_day",
            )
            return output

        try:
            backend, sign_in_outcome = self._open_session_with_stall_rule()
        except TabSessionStalledError as exc:
            output.error = str(exc)
            return output

        try:
            # Read tomorrow first (completes Step 0 tomorrow gate)
            tomorrow_result = self._read_day_with_expiry_resume(
                backend,
                tomorrow,
                include_details=True,
                sign_in_outcome=sign_in_outcome,
            )
            output.day_results.append(tomorrow_result)

            if tomorrow_result.status == "skipped_no_patients":
                output.skipped = True
                output.skip_reason = "skipped_no_patients"
                self.logger.log_event(
                    "nightly_skipped",
                    tomorrow=tomorrow.isoformat(),
                    reason="no_patients",
                )
                return output

            # Fill check across next 3 work days starting tomorrow (§1.4, §2.6)
            fill_days = next_work_days(today, count=3)
            fill_results: list[DayScheduleResult] = []
            for d in fill_days:
                if d == tomorrow:
                    res = tomorrow_result
                else:
                    if self.human_delay_sec > 0:
                        self.sleep_fn(self.human_delay_sec)
                    res = self._read_day_with_expiry_resume(
                        backend,
                        d,
                        include_details=False,
                        sign_in_outcome=sign_in_outcome,
                    )
                    output.day_results.append(res)
                self.state_store.update_fill_state(d.isoformat(), res.fill)
                fill_results.append(res)

            # Seed tomorrow's snapshot baseline (and capture any adds/moves since intraday)
            prev_tomorrow_snap = self.state_store.get_snapshot(tomorrow.isoformat())
            tomorrow_visits = [*tomorrow_result.appointments, *tomorrow_result.checks]
            if prev_tomorrow_snap:
                tomorrow_result.roster_changes = diff_roster(prev_tomorrow_snap, tomorrow_visits)
            self.state_store.save_snapshot(tomorrow.isoformat(), tomorrow_visits)

            # End-of-day sweep on today (if today is a work day) (§1.4, §2.5, §2.7)
            if is_work_day(today):
                if self.human_delay_sec > 0:
                    self.sleep_fn(self.human_delay_sec)
                today_result = self._read_day_with_expiry_resume(
                    backend,
                    today,
                    include_details=False,
                    is_end_of_day=True,
                    sign_in_outcome=sign_in_outcome,
                )
                self._run_same_day_removal_sweep(backend, today, today_result, output)
                output.day_results.append(today_result)

            output.nightly_summary_text = format_nightly_summary(
                tomorrow_result,
                fill_window_results=fill_results,
            )
            notes_path = self.state_store.write_working_notes(
                "nightly-run",
                today,
                output.nightly_summary_text,
            )
            output.working_notes_path = str(notes_path)
            return output
        finally:
            backend.close()

    # ------------------------------------------------------------------
    # Mode 2: First-patient check (Mon/Thu/Fri/Sat 09:00 PT, today only)
    # ------------------------------------------------------------------

    def run_first_patient(self, today: date) -> RunOutput:
        output = RunOutput(mode="first_patient", run_date=today.isoformat())
        if not is_work_day(today):
            output.skipped = True
            output.skip_reason = "skipped_not_work_day"
            return output

        try:
            backend, sign_in_outcome = self._open_session_with_stall_rule()
        except TabSessionStalledError as exc:
            output.error = str(exc)
            return output

        try:
            today_result = self._read_day_with_expiry_resume(
                backend,
                today,
                include_details=False,
                sign_in_outcome=sign_in_outcome,
            )
            output.day_results.append(today_result)
            if not has_first_patient(today_result.appointments):
                output.first_patient_alert_text = format_first_patient_alert()
            return output
        finally:
            backend.close()

    # ------------------------------------------------------------------
    # Mode 3: Intraday schedule diff & same-day removal sweep (12/3/5 PM)
    # ------------------------------------------------------------------

    def run_intraday(self, today: date, slot_label: str = "12pm") -> RunOutput:
        tomorrow = today + timedelta(days=1)
        output = RunOutput(mode=f"intraday_{slot_label}", run_date=today.isoformat())

        target_dates = [d for d in (today, tomorrow) if is_work_day(d)]
        if not target_dates:
            output.skipped = True
            output.skip_reason = "skipped_not_work_day"
            return output

        try:
            backend, sign_in_outcome = self._open_session_with_stall_rule()
        except TabSessionStalledError as exc:
            output.error = str(exc)
            return output

        try:
            notes_lines: list[str] = [f"# Intraday Run ({slot_label}) — {today.isoformat()}", ""]
            for idx, d in enumerate(target_dates):
                if idx > 0 and self.human_delay_sec > 0:
                    self.sleep_fn(self.human_delay_sec)
                res = self._read_day_with_expiry_resume(
                    backend,
                    d,
                    include_details=False,
                    sign_in_outcome=sign_in_outcome,
                )
                if d == today:
                    self._run_same_day_removal_sweep(backend, d, res, output)
                else:
                    prev_snap = self.state_store.get_snapshot(d.isoformat())
                    visits = [*res.appointments, *res.checks]
                    if prev_snap:
                        res.roster_changes = diff_roster(prev_snap, visits)
                    self.state_store.save_snapshot(d.isoformat(), visits)
                output.day_results.append(res)
                notes_lines.append(f"## {d.isoformat()} ({res.total_patients} patients)")
                for rc in res.roster_changes:
                    notes_lines.append(f"- {rc.change}: {rc.patient} ({rc.from_time} -> {rc.to_time})")
                notes_lines.append("")

            notes_path = self.state_store.write_working_notes(
                f"{slot_label}-run",
                today,
                "\n".join(notes_lines),
            )
            output.working_notes_path = str(notes_path)
            return output
        finally:
            backend.close()


def run_supervised_discovery(
    selectors: TabSelectors = DEFAULT_LIVE_SELECTORS,
    profile_dir: str | Path | None = None,
) -> None:
    """Supervised first-live-run inspector (§1.2, §1.3, §5).

    Opens headed Chromium to `https://examappointments.com/totalrecall`, pauses for manual
    sign-in, and prints a PHI-redacted structural report of URLs, filter/date controls,
    schedule grid headers/cells, and optional Update Appointment form controls so all
    [TO CONFIRM] entries in `selectors.py` and `SPEC.md` can be filled in directly.
    Never modifies TAB and never prints patient names or values.
    """
    from playwright.sync_api import sync_playwright

    print("=" * 78)
    print("Total Recall (TAB) — Supervised First-Live-Run Discovery (§1.2, §1.3, §5)")
    print("=" * 78)
    with sync_playwright() as pw:
        if profile_dir:
            profile_path = Path(profile_dir)
            profile_path.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_path),
                headless=False,
            )
            page = context.pages[0] if context.pages else context.new_page()
            close_target: Any = context
        else:
            browser = pw.chromium.launch(headless=False)
            context = browser.new_context()
            page = context.new_page()
            close_target = browser
        try:
            page.goto(selectors.start_url, wait_until="domcontentloaded", timeout=45_000)
            print(f"Loaded: {page.url}")
            input(
                "\n[PAUSE POINT 1] Complete b2clogin.com sign-in (wait ~30s after clicking Sign In; "
                "click '< Back To Home' if Jwt Token error appears). Press ENTER once the schedule grid is visible..."
            )

            # Inspect candidate date controls & table/grid structure (read-only, PHI-redacted)
            summary = page.evaluate(
                """() => {
                    const locHref = window.location.href;
                    const redactUrl = (raw) => {
                        if (!raw) return null;
                        const qIdx = raw.indexOf('?');
                        if (qIdx === -1) return raw;
                        const base = raw.slice(0, qIdx);
                        const keys = Array.from(new URLSearchParams(raw.slice(qIdx + 1)).keys());
                        return keys.length ? `${base}?keys=[${keys.join(',')}]` : base;
                    };
                    const redactOnclick = (raw) => {
                        if (!raw) return null;
                        const m = raw.match(/^[a-zA-Z0-9_$.]+\\s*\\(/);
                        return m ? `${m[0]}...)` : 'inline_handler';
                    };

                    // 1. Controls inside table.filter-table
                    const filterTable = document.querySelector('table.filter-table');
                    const filterControls = filterTable
                        ? Array.from(filterTable.querySelectorAll('input, select, button, a')).map(el => {
                            const tag = el.tagName.toLowerCase();
                            const type = el.getAttribute('type') || null;
                            const name = el.getAttribute('name') || null;
                            const isSafeVal = tag === 'input' && (
                                ['button', 'submit', 'reset'].includes((type || '').toLowerCase()) ||
                                ['appDate', 'prev', 'next', 'today'].includes(name || '')
                            );
                            let safeValue = isSafeVal ? (el.value || null) : null;
                            let selectOptions = null;
                            if (tag === 'select') {
                                selectOptions = Array.from(el.options).slice(0, 12).map(o => ({
                                    value: o.value,
                                    text: (o.textContent || '').trim().slice(0, 40),
                                    selected: o.selected
                                }));
                            }
                            return {
                                tag,
                                id: el.id || null,
                                name,
                                type,
                                cls: el.className || null,
                                value: safeValue,
                                selectOptions,
                                text: tag === 'a' || tag === 'button' ? (el.innerText || '').trim().slice(0, 40) : null,
                                href: redactUrl(el.getAttribute('href')),
                                onclick: redactOnclick(el.getAttribute('onclick')),
                                onchange: redactOnclick(el.getAttribute('onchange'))
                            };
                        })
                        : [];

                    // 2. Date header / surrounding headings outside table body
                    const dateHeaderCandidates = Array.from(
                        document.querySelectorAll('.schedule-header, .date-header, h1, h2, h3, th, caption')
                    ).slice(0, 20).map(el => ({
                        tag: el.tagName.toLowerCase(),
                        cls: el.className || null,
                        text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60)
                    }));

                    // 3. Schedule table headers & deduplicated body cell structural catalog (NO PHI)
                    const schedTable = document.querySelector('table.schedule-table');
                    const allRows = schedTable ? Array.from(schedTable.querySelectorAll('tr')) : [];
                    const headerRows = [];
                    const firstTimeLabels = [];
                    const cellCatalogMap = new Map();

                    allRows.forEach((tr, rIdx) => {
                        const cells = Array.from(tr.children);
                        const hasTh = cells.some(c => c.tagName.toLowerCase() === 'th');
                        if (hasTh || rIdx < 3) {
                            headerRows.push({
                                rowIndex: rIdx,
                                rowClass: tr.className || null,
                                cells: cells.map((c, cIdx) => ({
                                    colIndex: cIdx,
                                    tag: c.tagName.toLowerCase(),
                                    cls: c.className || null,
                                    colspan: c.getAttribute('colspan'),
                                    rowspan: c.getAttribute('rowspan'),
                                    text: (c.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 50)
                                }))
                            });
                        }
                        if (!hasTh) {
                            const firstText = cells[0] ? (cells[0].innerText || '').trim().replace(/\\s+/g, ' ') : '';
                            if (/^\\d{1,2}:\\d{2}/.test(firstText) && firstTimeLabels.length < 3) {
                                firstTimeLabels.push(firstText);
                            }
                            cells.forEach((cell, cIdx) => {
                                const tag = cell.tagName.toLowerCase();
                                const cls = cell.className || '';
                                const inlineStyle = cell.getAttribute('style') || '';
                                const bg = window.getComputedStyle(cell).backgroundColor || '';
                                const rowspan = cell.getAttribute('rowspan') || '1';
                                const colspan = cell.getAttribute('colspan') || '1';
                                const links = Array.from(cell.querySelectorAll('a, input, button'));
                                const linkPatterns = links.slice(0, 4).map(l => {
                                    const lText = (l.innerText || l.value || '').trim();
                                    const marker = ['(a)', '(p)', '(ck)'].includes(lText.toLowerCase()) ? lText : (lText ? '<text>' : '');
                                    return {
                                        tag: l.tagName.toLowerCase(),
                                        cls: l.className || null,
                                        marker,
                                        href: redactUrl(l.getAttribute('href')),
                                        onclick: redactOnclick(l.getAttribute('onclick'))
                                    };
                                });
                                const rawCellText = (cell.innerText || '').trim();
                                const markerFlags = {
                                    has_a: /\\(a\\)/i.test(rawCellText),
                                    has_p: /\\(p\\)/i.test(rawCellText),
                                    has_ck: /\\(ck\\)/i.test(rawCellText),
                                    has_no_doctor: /no\\s+doctor/i.test(rawCellText)
                                };
                                const key = JSON.stringify([cIdx, tag, cls, inlineStyle, bg, rowspan, colspan, linkPatterns, markerFlags]);
                                if (!cellCatalogMap.has(key)) {
                                    cellCatalogMap.set(key, {
                                        colIndex: cIdx,
                                        tag,
                                        cls: cls || null,
                                        inlineStyle: inlineStyle || null,
                                        computedBg: bg,
                                        rowspan,
                                        colspan,
                                        linkPatterns,
                                        markerFlags,
                                        count: 0
                                    });
                                }
                                cellCatalogMap.get(key).count += 1;
                            });
                        }
                    });

                    return {
                        windowLocationHref: redactUrl(locHref),
                        title: document.title,
                        filterControls,
                        dateHeaderCandidates,
                        totalScheduleRows: allRows.length,
                        firstTimeLabels,
                        headerRows,
                        cellCatalog: Array.from(cellCatalogMap.values())
                    };
                }"""
            )

            print(f"\nPlaywright page.url:    {page.url.split('?')[0]}")
            print(f"window.location.href:   {summary['windowLocationHref']}")
            print(f"Page title:             {summary['title']}")
            print(f"Schedule table rows:    {summary['totalScheduleRows']}")
            print(f"First 3 time labels:    {summary['firstTimeLabels']}")

            print("\nFilter table controls (table.filter-table):")
            for ctrl in summary["filterControls"]:
                print(f"  {ctrl}")

            print("\nDate header candidates:")
            for hdr in summary["dateHeaderCandidates"]:
                print(f"  {hdr}")

            print("\nSchedule table header / top rows:")
            for hr in summary["headerRows"]:
                print(f"  row {hr['rowIndex']} (class={hr['rowClass']}):")
                for c in hr["cells"]:
                    print(f"    {c}")

            print("\nDeduplicated schedule cell structural catalog (PHI-redacted):")
            for entry in summary["cellCatalog"]:
                print(f"  {entry}")

            while True:
                choice = input(
                    "\n[SCREEN INSPECTOR] Navigate in the browser to any screen (e.g. Notes-column (e) Event Editor "
                    "or Audit History report) and press ENTER to inspect its PHI-redacted structure, "
                    "or type 'q' (or 's') + ENTER to finish: "
                ).strip().lower()
                if choice in {"q", "s", "quit", "skip"}:
                    break
                screen_info = page.evaluate(
                    """() => {
                        const redactUrl = (raw) => {
                            if (!raw) return null;
                            const qIdx = raw.indexOf('?');
                            if (qIdx === -1) return raw;
                            const base = raw.slice(0, qIdx);
                            const keys = Array.from(new URLSearchParams(raw.slice(qIdx + 1)).keys());
                            return keys.length ? `${base}?keys=[${keys.join(',')}]` : base;
                        };
                        const locHref = redactUrl(window.location.href);
                        const tables = Array.from(document.querySelectorAll('table')).map(tbl => {
                            const firstRow = tbl.querySelector('tr');
                            const headerCells = firstRow
                                ? Array.from(firstRow.children).slice(0, 12).map(c =>
                                    (c.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40)
                                  )
                                : [];
                            return {
                                id: tbl.id || null,
                                cls: tbl.className || null,
                                rows: tbl.querySelectorAll('tr').length,
                                firstRowLabels: headerCells
                            };
                        });
                        const controls = Array.from(document.querySelectorAll('form input, form select, form textarea, form button, input, select, textarea, button'))
                            .map(el => {
                                const tr = el.closest('tr');
                                let labelText = null;
                                if (el.id) {
                                    const lbl = document.querySelector(`label[for="${el.id}"]`);
                                    if (lbl) labelText = (lbl.innerText || '').trim().slice(0, 50);
                                }
                                if (!labelText && tr) {
                                    const firstCell = tr.querySelector('td, th');
                                    if (firstCell && !firstCell.contains(el)) {
                                        labelText = (firstCell.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 50);
                                    }
                                }
                                const tag = el.tagName.toLowerCase();
                                const type = el.getAttribute('type') || null;
                                let selectOptions = null;
                                if (tag === 'select') {
                                    selectOptions = Array.from(el.options).slice(0, 15).map(o => ({
                                        value: o.value,
                                        text: (o.textContent || '').trim().slice(0, 40),
                                        selected: o.selected
                                    }));
                                }
                                return {
                                    tag,
                                    type,
                                    name: el.getAttribute('name') || null,
                                    id: el.id || null,
                                    cls: el.className || null,
                                    labelText,
                                    selectOptions,
                                    btnText: (tag === 'button' || ['button', 'submit'].includes((type || '').toLowerCase()))
                                        ? (el.innerText || el.value || '').trim().slice(0, 40)
                                        : null
                                };
                            });
                        const navRe = /audit|history|report|event|note/i;
                        const navLinks = Array.from(document.querySelectorAll('a, input.text-link'))
                            .map(el => ({
                                tag: el.tagName.toLowerCase(),
                                text: (el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 50),
                                href: redactUrl(el.getAttribute('href')),
                                cls: el.className || null
                            }))
                            .filter(item => navRe.test(item.text || '') || navRe.test(item.href || ''))
                            .slice(0, 30);
                        return { locHref, title: document.title, tables, controls, navLinks };
                    }"""
                )
                print(f"\nScreen URL:   {screen_info['locHref']}")
                print(f"Screen title: {screen_info['title']}")
                print("Tables (headers only):")
                for tbl in screen_info["tables"]:
                    print(f"  {tbl}")
                print("Relevant nav links (audit/history/report/event/note):")
                for nl in screen_info["navLinks"]:
                    print(f"  {nl}")
                print("Form controls (values omitted):")
                for dc in screen_info["controls"]:
                    print(f"  {dc}")

            print(
                "\nRecord the confirmed date-navigation controls, grid selectors, and 2FA observation "
                "into work_schedule/selectors.py (set confirmed_on_live_run = True) and SPEC.md."
            )
        finally:
            close_target.close()


def _vault_autofill(page: Any, service: str) -> bool:
    """Best-effort OS-vault login autofill (shared_creds). Never raises; falls back to manual sign-in."""
    try:
        import sys as _sys
        from pathlib import Path as _Path

        root = str(_Path(__file__).resolve().parents[2])
        if root not in _sys.path:
            _sys.path.insert(0, root)
        from shared_creds import autofill_login

        return bool(autofill_login(page, service))
    except Exception:
        return False
