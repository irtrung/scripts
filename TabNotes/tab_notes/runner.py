"""Playwright TAB backend, sign-in quirk handling, read-back verification, and batch runner."""

from __future__ import annotations

import os
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from .models import (
    ActionsTaken,
    DifSentResult,
    NotePlan,
    TabNoteInput,
    TabNoteOutput,
    TabState,
)
from .note_engine import build_note_plan
from .run_logger import PatientRunLogEntry, RunLogger
from .selectors import DEFAULT_LIVE_SELECTORS, TabSelectors


class SignInStalledError(RuntimeError):
    """Raised when TAB sign-in stalls or reports site-in-use (§1.1, §3.17)."""


class SessionExpiredError(RuntimeError):
    """Raised when TAB redirects back to sign-in mid-batch (§3.18)."""


class TabBackend(Protocol):
    """Abstract interface for TAB interactions (Playwright live or offline fake)."""

    def ensure_signed_in(self) -> None: ...
    def navigate_to_date(self, appointment_date: str) -> None: ...
    def read_patient_state(self, patient: TabNoteInput) -> TabState: ...
    def write_appointment_form(
        self, patient: TabNoteInput, plan: NotePlan, current_state: TabState
    ) -> tuple[bool, DifSentResult]: ...
    def write_notes_column(
        self, patient: TabNoteInput, note_text: str, slot_time: str, body_text: str = ""
    ) -> tuple[bool, str | None]: ...
    def read_notes_column(self, slot_time: str) -> str | None: ...
    def recover_to_home(self) -> None: ...


class PlaywrightTabBackend:
    """Real Playwright backend operating on Total Recall (TAB)."""

    def __init__(
        self,
        page: Any,
        *,
        selectors: TabSelectors = DEFAULT_LIVE_SELECTORS,
        expected_name: str | None = None,
        expected_user_id: str | None = None,
        expected_office: str | None = None,
        pause_callback: Callable[[str], None] | None = None,
        slow_signin_timeout_ms: int = 45_000,
        supervised_pause_before_save: bool = False,
        allow_unconfirmed_supervised: bool = False,
    ) -> None:
        self.page = page
        self.sel = selectors
        self.expected_name = expected_name or os.environ.get("TAB_EXPECTED_NAME", "")
        self.expected_user_id = expected_user_id or os.environ.get("TAB_EXPECTED_USER_ID", "")
        self.expected_office = expected_office or os.environ.get("TAB_EXPECTED_OFFICE", "")
        self.pause_callback = pause_callback or self._default_pause
        self.slow_signin_timeout_ms = slow_signin_timeout_ms
        self.supervised_pause_before_save = supervised_pause_before_save
        self.allow_unconfirmed_supervised = allow_unconfirmed_supervised
        self._cached_resolved_state: tuple[str, str, str, TabState] | None = None

    @staticmethod
    def _default_pause(message: str) -> None:
        print(f"\n[PAUSE POINT] {message}")
        input("Press Enter here after completing the step in the browser window...")

    def _supervised_confirm(self, message: str) -> bool:
        """Pause in supervised mode; returns False only if operator types 'skip'."""
        if self.pause_callback != self._default_pause:
            self.pause_callback(message)
            return True
        print(f"\n[PAUSE POINT] {message}")
        ans = input("Press Enter to proceed, or type 'skip' + Enter to skip: ")
        return ans.strip().lower() != "skip"

    def _safe_text(self, selector: str) -> str:
        if not selector:
            return ""
        loc = self.page.locator(selector)
        if loc.count() == 0:
            return ""
        return (loc.first.inner_text() or "").strip()

    _INS_STATUS_TO_RADIO = {
        "approved": "APPROVE",
        "approve": "APPROVE",
        "declined": "DECLINE",
        "decline": "DECLINE",
        "rejected": "DECLINE",
        "pending": "PENDING",
    }
    _RADIO_TO_INS_STATUS = {
        "APPROVE": "Approved",
        "DECLINE": "Declined",
        "PENDING": "Pending",
    }

    def _safe_input_value(self, selector: str) -> str:
        if not selector:
            return ""
        loc = self.page.locator(selector)
        if loc.count() == 0:
            return ""
        return (loc.first.input_value() or "").strip()

    def _read_select_label(self, selector: str) -> str:
        if not selector:
            return ""
        loc = self.page.locator(selector)
        if loc.count() == 0:
            return ""
        first = loc.first
        tag = first.evaluate("el => el.tagName")
        if tag == "SELECT":
            txt = first.evaluate(
                "el => (el.selectedIndex >= 0 && el.options[el.selectedIndex]) ? el.options[el.selectedIndex].text.trim() : ''"
            )
            return str(txt or "").strip()
        return (first.input_value() or "").strip()

    def _read_insurance_status(self) -> str | None:
        sel = self.sel.insurance_status_selector
        if not sel:
            return None
        loc = self.page.locator(sel)
        if loc.count() == 0:
            return None
        first = loc.first
        tag = first.evaluate("el => el.tagName")
        itype = (first.get_attribute("type") or "").lower()
        if tag == "INPUT" and itype == "radio":
            for idx in range(loc.count()):
                radio = loc.nth(idx)
                if radio.is_checked():
                    raw_val = (radio.get_attribute("value") or "").strip().upper()
                    return self._RADIO_TO_INS_STATUS.get(raw_val, raw_val or None)
            return None
        raw = (first.input_value() or "").strip()
        return self._RADIO_TO_INS_STATUS.get(raw.upper(), raw or None)

    def _write_insurance_status(self, target_status: str) -> None:
        sel = self.sel.insurance_status_selector
        if not sel:
            return
        loc = self.page.locator(sel)
        if loc.count() == 0:
            return
        first = loc.first
        tag = first.evaluate("el => el.tagName")
        itype = (first.get_attribute("type") or "").lower()
        if tag == "INPUT" and itype == "radio":
            radio_val = self._INS_STATUS_TO_RADIO.get(target_status.strip().lower(), target_status.strip().upper())
            for idx in range(loc.count()):
                radio = loc.nth(idx)
                if (radio.get_attribute("value") or "").strip().upper() == radio_val:
                    radio.check()
                    return
            raise RuntimeError(f"Radio option {radio_val!r} not found for {sel}")
        first.select_option(label=target_status)

    def _check_session_expired(self) -> None:
        url = (self.page.url or "").lower()
        if self.sel.b2c_host_fragment in url:
            raise SessionExpiredError("Redirected to b2clogin.com mid-batch")
        if self.sel.login_form_selector and self.page.locator(self.sel.login_form_selector).count() > 0:
            raise SessionExpiredError("Login form appeared mid-batch")

    def ensure_signed_in(self) -> None:
        """Navigate to /totalrecall and handle b2clogin.com + JWT retry + site-in-use (§1.1)."""
        if not (self.sel.confirmed_on_live_run or self.allow_unconfirmed_supervised):
            raise RuntimeError(
                "TAB selectors are not yet confirmed on a live run. "
                "Run `python3 run_tab_notes.py --discover` or pass `--supervised`."
            )

        if self.sel.start_url and not (self.page.url or "").startswith(self.sel.start_url):
            self.page.goto(self.sel.start_url, wait_until="domcontentloaded")

        body_text = self.page.locator("body").inner_text() if self.page.locator("body").count() else ""
        if self.sel.site_in_use_text.lower() in body_text.lower() and "schedule" not in body_text.lower():
            raise SignInStalledError("TAB reported site is in use")

        # PAUSE POINT 1: b2clogin.com or login form
        on_b2c = self.sel.b2c_host_fragment in (self.page.url or "").lower()
        has_login = bool(
            self.sel.login_form_selector
            and self.page.locator(self.sel.login_form_selector).count() > 0
        )
        if (on_b2c or has_login) and _vault_autofill(self.page, "scripts.tab"):
            # Wait for B2C redirect / schedule load after vault autofill before pausing
            deadline = time.monotonic() + min(self.slow_signin_timeout_ms / 1000.0, 45.0)
            while time.monotonic() < deadline:
                on_b2c = self.sel.b2c_host_fragment in (self.page.url or "").lower()
                has_login = bool(
                    self.sel.login_form_selector
                    and self.page.locator(self.sel.login_form_selector).count() > 0
                )
                if not on_b2c and not has_login:
                    break
                if self.sel.schedule_container_selector:
                    sched_loc = self.page.locator(self.sel.schedule_container_selector)
                    if sched_loc.count() > 0 and sched_loc.first.is_visible():
                        on_b2c = False
                        has_login = False
                        break
                cur_body = (
                    self.page.locator("body").inner_text()
                    if self.page.locator("body").count()
                    else ""
                )
                if (
                    self.sel.jwt_error_text.lower() in cur_body.lower()
                    or self.sel.jwt_token_invalid_text.lower() in cur_body.lower()
                ):
                    on_b2c = False
                    has_login = False
                    break
                self.page.wait_for_timeout(500)
            else:
                on_b2c = self.sel.b2c_host_fragment in (self.page.url or "").lower()
                has_login = bool(
                    self.sel.login_form_selector
                    and self.page.locator(self.sel.login_form_selector).count() > 0
                )
        if on_b2c or has_login:
            self.pause_callback(
                "PAUSE POINT 1 — Complete Total Recall (sjdoc) sign-in in the browser "
                "(note: first Sign In click can take ~30s; do not click twice)."
            )

        # Handle known JWT redirect error once (§1.1)
        body_text = self.page.locator("body").inner_text() if self.page.locator("body").count() else ""
        if (
            self.sel.jwt_error_text.lower() in body_text.lower()
            or self.sel.jwt_token_invalid_text.lower() in body_text.lower()
        ):
            back_btn = self.page.locator(self.sel.back_to_home_selector)
            if back_btn.count() > 0:
                back_btn.first.click()
            else:
                self.page.reload(wait_until="domcontentloaded")
            self.page.wait_for_timeout(1500)

        # Verify schedule loaded or detect stall
        if self.sel.schedule_container_selector:
            try:
                self.page.locator(self.sel.schedule_container_selector).first.wait_for(
                    state="visible", timeout=self.slow_signin_timeout_ms
                )
            except Exception as exc:
                raise SignInStalledError(f"Schedule did not load after sign-in: {exc}") from exc

        # Optional account banner verification (§1.1 — from env/config, never hardcoded)
        if self.sel.account_banner_selector and any(
            (self.expected_name, self.expected_user_id, self.expected_office)
        ):
            banner = self._safe_text(self.sel.account_banner_selector)
            for label, expected in (
                ("name", self.expected_name),
                ("user_id", self.expected_user_id),
                ("office", self.expected_office),
            ):
                if expected and expected.lower() not in banner.lower():
                    raise RuntimeError(
                        f"Signed-in TAB account mismatch for {label}: expected {expected!r} in {banner!r}"
                    )

    def recover_to_home(self) -> None:
        """§1.1 & §3.19: Click home button or TAB logo at top left to escape stuck screen."""
        if self.sel.home_logo_selector and self.page.locator(self.sel.home_logo_selector).count() > 0:
            self.page.locator(self.sel.home_logo_selector).first.click()

    @staticmethod
    def _format_tab_date(appointment_date: str) -> str:
        raw = (appointment_date or "").strip()
        try:
            return datetime.strptime(raw, "%Y-%m-%d").strftime("%m/%d/%Y")
        except ValueError:
            return raw

    def _is_http_page(self) -> bool:
        return (self.page.url or "").startswith(("http://", "https://"))

    def _appt_form_wait_selector(self) -> str | None:
        parts = [
            s for s in (self.sel.update_form_container_selector, self.sel.back_button_selector) if s
        ]
        return ", ".join(parts) if parts else None

    def _click_and_wait_reload(
        self,
        locator: Any,
        wait_selector: str | None = None,
        timeout_ms: int = 15_000,
    ) -> None:
        if self._is_http_page():
            navigated = False
            try:
                with self.page.expect_navigation(wait_until="domcontentloaded", timeout=timeout_ms):
                    locator.click()
                navigated = True
            except Exception:
                # Some Struts/JS actions update in-place or fail to navigate (§3.2)
                pass
            if wait_selector:
                wait_ms = min(timeout_ms, 2_500) if navigated else timeout_ms
                try:
                    self.page.locator(wait_selector).first.wait_for(state="visible", timeout=wait_ms)
                except Exception:
                    pass
        else:
            locator.click()
            if wait_selector:
                try:
                    self.page.locator(wait_selector).first.wait_for(state="visible", timeout=2_000)
                except Exception:
                    pass

    @staticmethod
    def _parse_any_date(raw_date: str) -> date:
        raw = (raw_date or "").strip()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                continue
        raise ValueError(f"Unrecognized date format: {raw_date!r}")

    def _try_parse_date(self, raw_date: str) -> date | None:
        try:
            return self._parse_any_date(raw_date)
        except ValueError:
            return None

    def navigate_to_date(self, appointment_date: str) -> None:
        self._cached_resolved_state = None
        self._check_session_expired()
        if not (self.sel.date_input_selector and self.page.locator(self.sel.date_input_selector).count() > 0):
            return

        tgt_dt = self._parse_any_date(appointment_date)
        target_date = tgt_dt.strftime("%m/%d/%Y")
        date_inp = self.page.locator(self.sel.date_input_selector).first
        cur_val = (date_inp.input_value() or "").strip()
        cur_dt = self._try_parse_date(cur_val)

        if cur_dt != tgt_dt:
            if cur_dt is not None and abs((tgt_dt - cur_dt).days) <= 14:
                step_sel = "input[name='next']" if tgt_dt > cur_dt else "input[name='prev']"
                if self.page.locator(step_sel).count() > 0:
                    for _ in range(14):
                        prev_val = cur_val
                        self._click_and_wait_reload(
                            self.page.locator(step_sel).first,
                            wait_selector=self.sel.schedule_container_selector or None,
                        )
                        if self.page.locator(self.sel.date_input_selector).count() == 0:
                            break
                        cur_val = (
                            self.page.locator(self.sel.date_input_selector).first.input_value() or ""
                        ).strip()
                        cur_dt = self._try_parse_date(cur_val)
                        if cur_dt == tgt_dt or cur_val == prev_val:
                            break
                        if cur_dt is not None:
                            step_sel = "input[name='next']" if tgt_dt > cur_dt else "input[name='prev']"
                            if self.page.locator(step_sel).count() == 0:
                                break
                else:
                    date_inp.fill(target_date)
            else:
                date_inp.fill(target_date)
                if self._is_http_page():
                    try:
                        with self.page.expect_navigation(wait_until="domcontentloaded", timeout=15_000):
                            date_inp.press("Enter")
                    except Exception:
                        pass
                else:
                    date_inp.press("Enter")

        if self.supervised_pause_before_save and self.page.locator(self.sel.date_input_selector).count() > 0:
            final_val = (self.page.locator(self.sel.date_input_selector).first.input_value() or "").strip()
            print(f"[supervised] Schedule date ready: {final_val}")

    @staticmethod
    def _normalize_time_token(time_str: str) -> tuple[str, str]:
        """Return (with_ampm, hhmm_only), e.g. ('10:10AM', '10:10')."""
        clean = re.sub(r"\s+", "", (time_str or "").strip().upper())
        m = re.match(r"^0?(\d{1,2}:\d{2})(AM|PM)?", clean)
        if not m:
            return clean, clean
        hhmm = m.group(1)
        ampm = m.group(2) or ""
        return f"{hhmm}{ampm}", hhmm

    @classmethod
    def _time_matches(cls, cell_text: str, target_time: str) -> bool:
        c_full, c_hhmm = cls._normalize_time_token(cell_text)
        t_full, t_hhmm = cls._normalize_time_token(target_time)
        if not c_hhmm or not t_hhmm:
            return False
        if c_full == t_full:
            return True
        # If one side omits AM/PM (common in td.time cells), match on HH:MM
        return (c_full == c_hhmm or t_full == t_hhmm) and c_hhmm == t_hhmm

    @staticmethod
    def _clean_notes_cell_text(raw_text: str) -> str | None:
        txt = (raw_text or "").strip()
        if not txt:
            return None
        # Strip action link tokens like (a), (e), (ck), "(a) (e)", "(ck) (e)"
        cleaned = re.sub(r"\((?:a|e|ck)\)", "", txt, flags=re.IGNORECASE).strip()
        return cleaned or None

    @staticmethod
    def _patient_name_variants(patient_name: str) -> tuple[str, ...]:
        """Return lowercase matching variants: 'last, first' and 'first last'."""
        raw = " ".join((patient_name or "").strip().lower().split())
        if "," in raw:
            last, first = [p.strip() for p in raw.split(",", 1)]
            first_last = f"{first} {last}".strip()
            return (raw, first_last) if first_last else (raw,)
        parts = raw.split()
        if len(parts) >= 2:
            last_first = f"{parts[-1]}, {' '.join(parts[:-1])}"
            return (raw, last_first)
        return (raw,)

    @classmethod
    def _candidate_name_matches(cls, cell_text: str, patient_name: str) -> bool:
        """Match full name variants or last-name + first-initial/token for schedule bridging."""
        txt = " ".join((cell_text or "").lower().split())
        if not txt:
            return False
        variants = cls._patient_name_variants(patient_name)
        if any(v and v in txt for v in variants):
            return True
        raw = " ".join((patient_name or "").strip().lower().split())
        if "," in raw:
            last, first = [p.strip() for p in raw.split(",", 1)]
        else:
            parts = raw.split()
            if len(parts) < 2:
                return False
            last, first = parts[-1], " ".join(parts[:-1])
        first_tokens = [t for t in re.split(r"[\s.-]+", first) if t]
        if not last or not re.search(rf"\b{re.escape(last)}\b", txt):
            return False
        return any(re.search(rf"\b{re.escape(tok)}\b", txt) for tok in first_tokens)

    @staticmethod
    def _infer_exam_type_from_text(cell_text: str, app_type_label: str = "") -> str:
        combined = f"{cell_text} {app_type_label}".strip()
        if re.search(r"\bNP\b|new\s+patient", combined, re.IGNORECASE):
            return "NP"
        if re.search(r"\bEP\b|established|existing", combined, re.IGNORECASE):
            return "EP"
        return ""

    def resolve_schedule_match(self, patient: TabNoteInput) -> tuple[bool, str | None]:
        """Bridge flat portal records to live TAB schedule by name + DOB (§pipeline)."""
        self._check_session_expired()
        self._cached_resolved_state = None
        candidates: list[tuple[str, str, Any, str | None, str | None]] = []
        grid_snap = None

        if self.sel.appointment_block_selector:
            blocks = self.page.locator(self.sel.appointment_block_selector)
            for idx in range(blocks.count()):
                blk = blocks.nth(idx)
                txt = " ".join((blk.inner_text() or "").split())
                if self._candidate_name_matches(txt, patient.patient):
                    m = re.search(r"\b(\d{1,2}:\d{2}\s*(?:AM|PM)?)\b", txt, re.IGNORECASE)
                    slot_t = m.group(1) if m else patient.appointment_time
                    candidates.append((slot_t, txt, blk, None, None))
        else:
            grid_snap = self._read_schedule_grid_snapshot()
            if grid_snap is not None:
                exam_idx, _, _, snap_rows = grid_snap
                for r in snap_rows:
                    txt = " ".join((r["exam_text"] or "").split())
                    if self._candidate_name_matches(txt, patient.patient):
                        notes_clean = self._clean_notes_cell_text(r["notes_text"] or "")
                        mid_clean = self._clean_notes_cell_text(r["middle_text"] or "")
                        candidates.append((r["time"], txt, (exam_idx, r["row_idx"]), notes_clean, mid_clean))

        if not candidates:
            return False, "No TAB schedule match found for portal record (name + DOB)"

        target_dob = self._try_parse_date(patient.dob) if patient.dob else None
        matched: list[tuple[str, str, TabState]] = []
        for slot_t, cell_txt, target_ref, cand_notes, cand_mid in candidates:
            if isinstance(target_ref, tuple):
                exam_idx, row_idx = target_ref
                tbl = self._schedule_table()
                if tbl is None:
                    continue
                self._annotate_schedule_grid(tbl)
                cell = tbl.locator(f"tr[data-tab-time-row='{row_idx}'] > td[data-tab-vcol='{exam_idx}']").first
                links = cell.locator("a:not(.help)")
                click_target = links.first if links.count() > 0 else cell
                notes_col_text = cand_notes
                middle_col_note = cand_mid
            else:
                click_target = target_ref
                notes_col_text = self.read_notes_column(slot_t)
                middle_col_note = None

            self._click_and_wait_reload(
                click_target, wait_selector=self._appt_form_wait_selector()
            )
            tab_dob_raw = self._safe_input_value(self.sel.birth_date_selector)
            tab_dob = self._try_parse_date(tab_dob_raw) if tab_dob_raw else None
            app_type_lbl = self._read_select_label(self.sel.app_type_selector)
            opened_state = self._read_open_appointment_form(
                notes_col_text=notes_col_text,
                middle_col_note=middle_col_note,
                in_check=False,
            )
            if self.sel.back_button_selector and self.page.locator(self.sel.back_button_selector).count() > 0:
                self._click_and_wait_reload(
                    self.page.locator(self.sel.back_button_selector).first,
                    wait_selector=self.sel.schedule_container_selector or None,
                )

            if target_dob is not None and tab_dob is not None and tab_dob != target_dob:
                continue
            if target_dob is not None and tab_dob is None and len(candidates) > 1:
                continue
            inferred = patient.exam_type.strip().upper() or self._infer_exam_type_from_text(
                cell_txt, app_type_lbl
            )
            matched.append((slot_t, inferred, opened_state))

        if not matched:
            return False, "No TAB schedule match found for portal record (name + DOB)"
        if len(matched) > 1:
            return False, f"Ambiguous TAB schedule match ({len(matched)} candidates for name + DOB)"

        chosen_time, chosen_type, chosen_state = matched[0]
        if not patient.appointment_time:
            patient.appointment_time = chosen_time
        if not patient.exam_type:
            if not chosen_type:
                return False, "Unable to determine exam_type (NP/EP) from TAB schedule"
            patient.exam_type = chosen_type
        self._cached_resolved_state = (
            patient.patient,
            patient.appointment_date,
            patient.appointment_time,
            chosen_state,
        )
        return True, None

    def _schedule_table(self) -> Any | None:
        sel = self.sel.schedule_table_selector
        if not sel:
            return None
        loc = self.page.locator(sel)
        cnt = loc.count()
        if cnt == 0:
            return None
        return loc.nth(cnt - 1)

    def _annotate_schedule_grid(self, tbl: Any) -> None:
        """Annotate each direct cell in `tbl` with data-tab-vcol and time rows with data-tab-time-row."""
        tbl.evaluate(
            """(table) => {
              const occupied = [];
              const rows = Array.from(table.rows || []);
              let trIdx = 0;
              for (let r = 0; r < rows.length; r++) {
                if (!occupied[r]) occupied[r] = [];
                let c = 0;
                for (const cell of Array.from(rows[r].cells || [])) {
                  while (occupied[r][c]) c++;
                  const rs = cell.rowSpan || 1;
                  const cs = cell.colSpan || 1;
                  cell.setAttribute('data-tab-vcol', String(c));
                  for (let dr = 0; dr < rs; dr++) {
                    if (!occupied[r + dr]) occupied[r + dr] = [];
                    for (let dc = 0; dc < cs; dc++) {
                      occupied[r + dr][c + dc] = true;
                    }
                  }
                  c += cs;
                }
                const hasTime = Array.from(rows[r].children || []).some(
                  el => el.tagName === 'TD' && el.classList.contains('time')
                );
                if (hasTime) {
                  rows[r].setAttribute('data-tab-time-row', String(trIdx++));
                }
              }
            }"""
        )

    def _read_schedule_grid_snapshot(
        self,
    ) -> tuple[int, int, int, list[dict[str, Any]]] | None:
        """Single-IPC snapshot of schedule grid columns + time rows."""
        tbl = self._schedule_table()
        if tbl is None:
            return None
        res = tbl.evaluate(
            """(table) => {
              const occupied = [];
              const rows = Array.from(table.rows || []);
              for (let r = 0; r < rows.length; r++) {
                if (!occupied[r]) occupied[r] = [];
                let c = 0;
                for (const cell of Array.from(rows[r].cells || [])) {
                  while (occupied[r][c]) c++;
                  const rs = cell.rowSpan || 1;
                  const cs = cell.colSpan || 1;
                  cell.setAttribute('data-tab-vcol', String(c));
                  for (let dr = 0; dr < rs; dr++) {
                    if (!occupied[r + dr]) occupied[r + dr] = [];
                    for (let dc = 0; dc < cs; dc++) {
                      occupied[r + dr][c + dc] = true;
                    }
                  }
                  c += cs;
                }
              }
              let examIdx = 1, notesIdx = 3;
              const hRow = table.querySelector('tr:has(td.header.body-text)');
              if (hRow) {
                const hCells = Array.from(hRow.children || []);
                for (const cell of hCells) {
                  const txt = (cell.innerText || '').trim().toLowerCase();
                  const vcol = parseInt(cell.getAttribute('data-tab-vcol') || '-1', 10);
                  if (!isNaN(vcol) && txt.includes('n. notes')) {
                    notesIdx = vcol;
                    break;
                  }
                }
                for (const cell of hCells) {
                  const txt = (cell.innerText || '').trim().toLowerCase();
                  const vcol = parseInt(cell.getAttribute('data-tab-vcol') || '-1', 10);
                  if (!isNaN(vcol) && vcol < notesIdx && txt && !txt.includes('time')) {
                    examIdx = vcol;
                    break;
                  }
                }
              }
              const middleIdx = (examIdx + 1 < notesIdx) ? (examIdx + 1) : (notesIdx - 1);
              const outRows = [];
              let trIdx = 0;
              for (const row of rows) {
                const tCell = Array.from(row.children || []).find(
                  el => el.tagName === 'TD' && el.classList.contains('time')
                );
                if (!tCell) continue;
                row.setAttribute('data-tab-time-row', String(trIdx));
                const byVcol = {};
                for (const cell of Array.from(row.children || [])) {
                  const v = cell.getAttribute('data-tab-vcol');
                  if (v !== null) byVcol[v] = (cell.innerText || '').trim();
                }
                outRows.push({
                  row_idx: trIdx,
                  time: (tCell.innerText || '').trim(),
                  exam_text: byVcol[String(examIdx)] || '',
                  middle_text: byVcol[String(middleIdx)] || '',
                  notes_text: byVcol[String(notesIdx)] || '',
                });
                trIdx++;
              }
              return [examIdx, middleIdx, notesIdx, outRows];
            }"""
        )
        return int(res[0]), int(res[1]), int(res[2]), list(res[3])

    def _schedule_col_indices(self) -> tuple[int, int, int]:
        """Return (exam_col_idx, middle_col_idx, notes_col_idx) from schedule header row."""
        tbl = self._schedule_table()
        if tbl is None:
            return 1, 2, 3
        self._annotate_schedule_grid(tbl)
        header_rows = tbl.locator("tr:has(td.header.body-text)")
        if header_rows.count() == 0:
            return 1, 2, 3
        cells = header_rows.first.locator("> td, > th")
        notes_idx = 3
        exam_idx = 1
        for i in range(cells.count()):
            cell = cells.nth(i)
            txt = (cell.inner_text() or "").strip()
            vcol = cell.get_attribute("data-tab-vcol")
            col_num = int(vcol) if vcol and vcol.isdigit() else i
            if "n. notes" in txt.lower():
                notes_idx = col_num
                break
        for i in range(cells.count()):
            cell = cells.nth(i)
            txt = (cell.inner_text() or "").strip().lower()
            vcol = cell.get_attribute("data-tab-vcol")
            col_num = int(vcol) if vcol and vcol.isdigit() else i
            if col_num < notes_idx and txt and "time" not in txt:
                exam_idx = col_num
                break
        middle_idx = exam_idx + 1 if exam_idx + 1 < notes_idx else notes_idx - 1
        return exam_idx, middle_idx, notes_idx

    def _schedule_time_rows(self) -> list[tuple[str, Any]]:
        tbl = self._schedule_table()
        if tbl is None:
            return []
        self._annotate_schedule_grid(tbl)
        rows = tbl.locator("tr:has(> td.time)")
        out: list[tuple[str, Any]] = []
        for i in range(rows.count()):
            row = rows.nth(i)
            time_txt = (row.locator("> td.time").first.inner_text() or "").strip()
            out.append((time_txt, row))
        return out

    @staticmethod
    def _row_cell_at_vcol(row: Any, vcol: int) -> Any | None:
        loc = row.locator(f"> td[data-tab-vcol='{vcol}'], > th[data-tab-vcol='{vcol}']")
        if loc.count() > 0:
            return loc.first
        return None

    def _find_schedule_cell(self, slot_time: str, col_idx: int) -> Any | None:
        for time_txt, row in self._schedule_time_rows():
            if self._time_matches(time_txt, slot_time):
                cell = self._row_cell_at_vcol(row, col_idx)
                if cell is not None:
                    return cell
        return None

    def _find_appointment_block(self, patient: TabNoteInput) -> Any | None:
        name_variants = self._patient_name_variants(patient.patient)
        if self.sel.appointment_block_selector:
            blocks = self.page.locator(self.sel.appointment_block_selector)
            count = blocks.count()
            target_time = patient.appointment_time.lower().replace(" ", "")
            for idx in range(count):
                blk = blocks.nth(idx)
                txt = " ".join((blk.inner_text() or "").lower().split())
                if any(v in txt for v in name_variants) and (target_time in txt.replace(" ", "") or True):
                    return blk
            return None

        # Real Struts schedule-table grid fallback (§1.2) — single-IPC snapshot
        snap = self._read_schedule_grid_snapshot()
        if snap is None:
            return None
        exam_idx, _, _, snap_rows = snap
        tbl = self._schedule_table()
        if tbl is None:
            return None
        for r in snap_rows:
            txt = " ".join((r["exam_text"] or "").lower().split())
            if any(v in txt for v in name_variants):
                cell = tbl.locator(
                    f"tr[data-tab-time-row='{r['row_idx']}'] > td[data-tab-vcol='{exam_idx}']"
                ).first
                links = cell.locator("a:not(.help)")
                if links.count() > 0:
                    return links.first
                return cell
        return None

    def read_notes_column(self, slot_time: str) -> str | None:
        if self.sel.notes_slot_selector_template:
            slot_sel = self.sel.notes_slot_selector_template.format(time=slot_time)
            loc = self.page.locator(slot_sel)
            if loc.count() == 0:
                return None
            return self._clean_notes_cell_text(loc.first.inner_text() or "")

        snap = self._read_schedule_grid_snapshot()
        if snap is None:
            return None
        _, _, _, snap_rows = snap
        for r in snap_rows:
            if self._time_matches(r["time"], slot_time):
                return self._clean_notes_cell_text(r["notes_text"] or "")
        return None

    def _read_open_appointment_form(
        self,
        *,
        notes_col_text: str | None,
        middle_col_note: str | None,
        in_check: bool,
    ) -> TabState:
        audit_rows: list[str] = []
        if self.sel.audit_history_row_selector:
            rows = self.page.locator(self.sel.audit_history_row_selector)
            for i in range(rows.count()):
                txt = (rows.nth(i).inner_text() or "").strip()
                if txt:
                    audit_rows.append(txt)

        has_finished = bool(
            self.sel.finished_button_selector
            and self.page.locator(self.sel.finished_button_selector).count() > 0
        )
        dif_email_avail = bool(
            self.sel.dif_send_email_selector
            and self.page.locator(self.sel.dif_send_email_selector).count() > 0
            and self.page.locator(self.sel.dif_send_email_selector).first.is_enabled()
        )
        dif_text_avail = bool(
            self.sel.dif_send_text_selector
            and self.page.locator(self.sel.dif_send_text_selector).count() > 0
            and self.page.locator(self.sel.dif_send_text_selector).first.is_enabled()
        )

        return TabState(
            appointment_status=self._safe_text(self.sel.appointment_status_selector) or "Confirmed",
            birth_date=self._safe_input_value(self.sel.birth_date_selector) or None,
            symptoms_text=self._safe_input_value(self.sel.symptoms_textarea_selector),
            patient_notes_text=self._safe_input_value(self.sel.patient_notes_textarea_selector),
            notes_column_text=notes_col_text,
            middle_column_note=middle_col_note,
            primary_insurance_name=self._safe_input_value(self.sel.primary_insurance_name_selector)
            or self._safe_text(self.sel.primary_insurance_name_selector)
            or None,
            member_number=self._safe_input_value(self.sel.member_number_selector) or None,
            group_number=self._safe_input_value(self.sel.group_number_selector) or None,
            ssn_last4=self._safe_input_value(self.sel.ssn_last4_selector) or None,
            intake_forms=self._safe_text(self.sel.intake_forms_status_selector) or None,
            text_pref=self._read_select_label(self.sel.text_pref_selector) or None,
            text_number=self._safe_input_value(self.sel.text_number_selector) or None,
            phone_number=self._safe_input_value(self.sel.phone_number_selector) or None,
            two_way_text=self._read_select_label(self.sel.two_way_text_selector) or None,
            mail=self._read_select_label(self.sel.mail_pref_selector) or None,
            street_address=self._safe_input_value(self.sel.street_address_selector) or None,
            will_use_insurance=self._read_select_label(self.sel.will_use_insurance_selector) or None,
            insurance_status=self._read_insurance_status(),
            in_check_column=in_check,
            has_finished_button=has_finished,
            dif_email_available=dif_email_avail,
            dif_text_available=dif_text_avail,
            audit_history=audit_rows,
            last_audit_timestamp=audit_rows[0] if audit_rows else None,
        )

    def read_patient_state(self, patient: TabNoteInput) -> TabState:
        self._check_session_expired()
        if self._cached_resolved_state is not None:
            c_pat, c_date, c_time, c_state = self._cached_resolved_state
            if (c_pat, c_date, c_time) == (
                patient.patient,
                patient.appointment_date,
                patient.appointment_time,
            ):
                self._cached_resolved_state = None
                return c_state

        name_variants = self._patient_name_variants(patient.patient)
        in_check = False
        middle_col_note: str | None = None
        notes_col_text: str | None = None
        blk: Any | None = None

        if self.sel.appointment_block_selector or self.sel.notes_slot_selector_template:
            notes_col_text = self.read_notes_column(patient.appointment_time)
            blk = self._find_appointment_block(patient)
            if self.sel.middle_check_column_selector:
                mid = self.page.locator(self.sel.middle_check_column_selector)
                if mid.count() > 0:
                    mid_txt = " ".join((mid.first.inner_text() or "").lower().split())
                    if blk is None and any(v in mid_txt for v in name_variants):
                        in_check = True
                    elif blk is not None and (
                        any(v in mid_txt for v in name_variants)
                        or patient.initials.lower() in mid_txt
                    ):
                        middle_col_note = self._clean_notes_cell_text(mid.first.inner_text() or "")
        else:
            snap = self._read_schedule_grid_snapshot()
            if snap is not None:
                exam_idx, _, _, snap_rows = snap
                tbl = self._schedule_table()
                for r in snap_rows:
                    if self._time_matches(r["time"], patient.appointment_time):
                        notes_col_text = self._clean_notes_cell_text(r["notes_text"] or "")
                    ex_txt = " ".join((r["exam_text"] or "").lower().split())
                    if blk is None and tbl is not None and any(v in ex_txt for v in name_variants):
                        cell = tbl.locator(
                            f"tr[data-tab-time-row='{r['row_idx']}'] > td[data-tab-vcol='{exam_idx}']"
                        ).first
                        links = cell.locator("a:not(.help)")
                        blk = links.first if links.count() > 0 else cell
                for r in snap_rows:
                    mid_txt = " ".join((r["middle_text"] or "").lower().split())
                    if blk is None and any(v in mid_txt for v in name_variants):
                        in_check = True
                        break
                    if blk is not None and self._time_matches(r["time"], patient.appointment_time):
                        cleaned_mid = self._clean_notes_cell_text(r["middle_text"] or "")
                        if cleaned_mid:
                            middle_col_note = cleaned_mid
                            break

        if self.supervised_pause_before_save:
            print(
                f"[supervised] Exam-column match ({patient.appointment_time}): "
                f"{'FOUND' if blk is not None else 'NOT FOUND'}"
            )
        if blk is None:
            return TabState(
                appointment_status="Unknown",
                notes_column_text=notes_col_text,
                middle_column_note=middle_col_note,
                in_check_column=in_check,
                raw_page_text=self.page.locator("body").inner_text() if self.page.locator("body").count() else "",
            )

        self._click_and_wait_reload(
            blk, wait_selector=self._appt_form_wait_selector()
        )
        state = self._read_open_appointment_form(
            notes_col_text=notes_col_text,
            middle_col_note=middle_col_note,
            in_check=in_check,
        )

        # Close read-only inspection via "< Back"
        if self.supervised_pause_before_save:
            print(
                f"[supervised] Read Update Appointment: status={state.appointment_status!r}, "
                f"intake={state.intake_forms!r}, insStatus={state.insurance_status!r}, "
                f"will_use={state.will_use_insurance!r}"
            )
        if self.sel.back_button_selector and self.page.locator(self.sel.back_button_selector).count() > 0:
            self._click_and_wait_reload(
                self.page.locator(self.sel.back_button_selector).first,
                wait_selector=self.sel.schedule_container_selector or None,
            )

        return state

    def write_appointment_form(
        self, patient: TabNoteInput, plan: NotePlan, current_state: TabState
    ) -> tuple[bool, DifSentResult]:
        """Open Update Appointment form, write fields, commit, and return (committed, dif_sent)."""
        self._cached_resolved_state = None
        self._check_session_expired()
        dif_result = DifSentResult()

        blk = self._find_appointment_block(patient)
        if blk is None:
            return False, dif_result
        self._click_and_wait_reload(
            blk, wait_selector=self.sel.update_form_container_selector or None
        )

        # DIF send links MUST run BEFORE form edits (or after save+reopen) — never between edits and finished
        if plan.send_dif_email or plan.send_dif_text:
            do_dif = True
            if self.supervised_pause_before_save:
                do_dif = self._supervised_confirm(
                    f"SUPERVISED REVIEW (pre-DIF) for {patient.patient}: "
                    f"about to click DIF links (email={plan.send_dif_email}, text={plan.send_dif_text}). "
                    "Inspect the Intake Forms row in Chromium (type 'skip' to skip DIF send on this test)."
                )
            if do_dif:
                def _accept_dif_dialog(dialog: Any) -> None:
                    try:
                        dialog.accept()
                    except Exception:
                        pass

                self.page.on("dialog", _accept_dif_dialog)
                try:
                    if plan.send_dif_email and self.sel.dif_send_email_selector:
                        loc = self.page.locator(self.sel.dif_send_email_selector)
                        if loc.count() > 0 and loc.first.is_enabled():
                            loc.first.click()
                            dif_result.email = True
                    if plan.send_dif_text and self.sel.dif_send_text_selector:
                        loc = self.page.locator(self.sel.dif_send_text_selector)
                        if loc.count() > 0 and loc.first.is_enabled():
                            loc.first.click()
                            dif_result.text = True
                    if (dif_result.email or dif_result.text) and self._is_http_page():
                        try:
                            self.page.wait_for_load_state("domcontentloaded", timeout=5_000)
                        except Exception:
                            pass
                finally:
                    self.page.remove_listener("dialog", _accept_dif_dialog)

                # If DIF click reloaded back to schedule, reopen the appointment before filling edits
                if self.sel.update_form_container_selector:
                    form_loc = self.page.locator(self.sel.update_form_container_selector)
                    if form_loc.count() == 0 or not form_loc.first.is_visible():
                        blk = self._find_appointment_block(patient)
                        if blk is None:
                            return False, dif_result
                        self._click_and_wait_reload(
                            blk, wait_selector=self.sel.update_form_container_selector or None
                        )

        # Write Symptoms & Patient Notes
        if plan.target_symptoms is not None and self.sel.symptoms_textarea_selector:
            self.page.locator(self.sel.symptoms_textarea_selector).first.fill(plan.target_symptoms)
        if plan.target_patient_notes is not None and self.sel.patient_notes_textarea_selector:
            self.page.locator(self.sel.patient_notes_textarea_selector).first.fill(plan.target_patient_notes)

        # Insurance status & "Will patient be using insurance?"
        if plan.target_insurance_status and self.sel.insurance_status_selector:
            self._write_insurance_status(plan.target_insurance_status)
        if plan.target_will_use_insurance and self.sel.will_use_insurance_selector:
            self.page.locator(self.sel.will_use_insurance_selector).first.select_option(
                label=plan.target_will_use_insurance
            )

        # Text preference (§1.3, §2.4, §3.6)
        used_finished = False
        if plan.set_text_pref and self.sel.text_pref_selector and self.page.locator(self.sel.text_pref_selector).count() > 0:
            self.page.locator(self.sel.text_pref_selector).first.select_option(label="Yes")
            if plan.text_phone_to_fill and self.sel.text_number_selector and self.page.locator(self.sel.text_number_selector).count() > 0:
                self.page.locator(self.sel.text_number_selector).first.fill(plan.text_phone_to_fill)
            if self.sel.two_way_text_selector and self.page.locator(self.sel.two_way_text_selector).count() > 0:
                self.page.locator(self.sel.two_way_text_selector).first.select_option(label="Yes")
            used_finished = True

        # Mail preference (§1.3, §2.4): add trailing space to street address to trigger Rev sync
        if plan.set_mail_pref and self.sel.mail_pref_selector and self.page.locator(self.sel.mail_pref_selector).count() > 0:
            self.page.locator(self.sel.mail_pref_selector).first.select_option(label="Yes")
            if self.sel.street_address_selector and self.page.locator(self.sel.street_address_selector).count() > 0:
                addr = self._safe_input_value(self.sel.street_address_selector)
                self.page.locator(self.sel.street_address_selector).first.fill(addr + " ")
            used_finished = True

        # Commit save: Finished when flag changes or commit_notes_with_finished is set; otherwise "< Back" (§1.3)
        use_finished = bool(
            (used_finished or self.sel.commit_notes_with_finished)
            and self.sel.finished_button_selector
            and self.page.locator(self.sel.finished_button_selector).count() > 0
        )
        if self.supervised_pause_before_save:
            commit_ctl = "finished" if use_finished else "< back"
            self.pause_callback(
                f"SUPERVISED REVIEW (pre-save Update Appointment) for {patient.patient}: "
                f"inspect reason, notes, insStatus={plan.target_insurance_status!r}, "
                f"cashPatient={plan.target_will_use_insurance!r}, flags in Chromium before clicking '{commit_ctl}'."
            )
        if use_finished:
            self._click_and_wait_reload(
                self.page.locator(self.sel.finished_button_selector).first,
                wait_selector=self.sel.schedule_container_selector or None,
                timeout_ms=8_000,
            )
        elif self.sel.back_button_selector and self.page.locator(self.sel.back_button_selector).count() > 0:
            self._click_and_wait_reload(
                self.page.locator(self.sel.back_button_selector).first,
                wait_selector=self.sel.schedule_container_selector or None,
                timeout_ms=8_000,
            )

        # Detect if form stayed open / failed to navigate (§3.2)
        if self.sel.update_form_container_selector:
            if self.page.locator(self.sel.update_form_container_selector).first.is_visible():
                self.recover_to_home()
                return False, dif_result

        return True, dif_result

    def _click_notes_cell(self, cell: Any) -> None:
        # Never click (a) (new appointment) or (ck); click (e) on empty cells, or existing note link
        e_link = cell.locator("a:text-is('(e)')")
        if e_link.count() > 0:
            e_link.first.click()
            return
        for idx in range(cell.locator("a:not(.help)").count()):
            lnk = cell.locator("a:not(.help)").nth(idx)
            ltxt = (lnk.inner_text() or "").strip().lower()
            if ltxt not in {"(a)", "(ck)"}:
                lnk.click()
                return
        cell.click()

    def _click_notes_slot_target(self, slot: Any) -> None:
        """Click (e) or existing note link in a Notes-column cell (never (a) or (ck))."""
        e_link = slot.locator("a:text-is('(e)')")
        if e_link.count() > 0:
            click_target = e_link.first
        else:
            non_help = [
                slot.locator("a:not(.help)").nth(i)
                for i in range(slot.locator("a:not(.help)").count())
                if (slot.locator("a:not(.help)").nth(i).inner_text() or "").strip().lower()
                not in {"(a)", "(ck)"}
            ]
            click_target = non_help[0] if non_help else slot
        event_form_wait = self.sel.notes_event_list_selector or self.sel.notes_event_title_selector
        self._click_and_wait_reload(click_target, wait_selector=event_form_wait or None)

    def _try_save_notes_slot(
        self,
        slot: Any,
        patient: TabNoteInput,
        note_text: str,
        slot_time: str,
        body_text: str = "",
    ) -> bool:
        """Attempt EventForm open + save up to 2 times on `slot` (Dec 5 locked-slot guard)."""
        for _attempt in (1, 2):
            self._click_notes_slot_target(slot)
            ev_form = self.page.locator("form[name='EventForm']")
            if ev_form.count() == 0 or not ev_form.first.is_visible():
                continue

            if self.supervised_pause_before_save:
                print("[supervised] EventForm opened: True")

            if self.sel.notes_event_list_selector and self.page.locator(self.sel.notes_event_list_selector).count() > 0:
                list_loc = self.page.locator(self.sel.notes_event_list_selector).first
                title_loc = (
                    self.page.locator(self.sel.notes_event_title_selector).first
                    if self.sel.notes_event_title_selector
                    and self.page.locator(self.sel.notes_event_title_selector).count() > 0
                    else None
                )
                title_editable = bool(title_loc and title_loc.is_visible() and title_loc.is_enabled())
                if list_loc.is_visible() and not title_editable:
                    list_loc.select_option(label="Other...")
                    if title_loc and not title_loc.is_visible():
                        list_loc.dispatch_event("change")
                    if title_loc:
                        try:
                            title_loc.wait_for(state="visible", timeout=5_000)
                        except Exception:
                            pass

            if self.sel.notes_event_title_selector and self.page.locator(self.sel.notes_event_title_selector).count() > 0:
                title_input = self.page.locator(self.sel.notes_event_title_selector).first
                if not title_input.is_visible() or not title_input.is_enabled():
                    if self.sel.notes_event_cancel_selector and self.page.locator(self.sel.notes_event_cancel_selector).count() > 0:
                        self._click_and_wait_reload(
                            self.page.locator(self.sel.notes_event_cancel_selector).first,
                            wait_selector=self.sel.schedule_container_selector or None,
                        )
                    continue
                title_input.fill(note_text)

            # §1.3: Bottom large text box MUST stay empty on normal writes; full note ONLY on §3.2 fallback
            if self.sel.notes_event_body_selector and self.page.locator(self.sel.notes_event_body_selector).count() > 0:
                self.page.locator(self.sel.notes_event_body_selector).first.fill(body_text)

            if self.supervised_pause_before_save:
                body_msg = "notes body is empty" if not body_text else f"fallback body len={len(body_text)}"
                self.pause_callback(
                    f"SUPERVISED REVIEW (pre-save Notes column) for {patient.patient} @ {slot_time}: "
                    f"verify eventName={note_text!r} ({len(note_text)} chars <= 50) and {body_msg} before clicking 'save'."
                )

            if self.sel.notes_event_save_selector and self.page.locator(self.sel.notes_event_save_selector).count() > 0:
                self._click_and_wait_reload(
                    self.page.locator(self.sel.notes_event_save_selector).first,
                    wait_selector=self.sel.schedule_container_selector or None,
                )

            ev_after = self.page.locator("form[name='EventForm']")
            if ev_after.count() == 0 or not ev_after.first.is_visible():
                return True

            if self.sel.notes_event_cancel_selector and self.page.locator(self.sel.notes_event_cancel_selector).count() > 0:
                self._click_and_wait_reload(
                    self.page.locator(self.sel.notes_event_cancel_selector).first,
                    wait_selector=self.sel.schedule_container_selector or None,
                )
        return False

    def _cleanup_duplicate_notes_column_entries(
        self, patient: TabNoteInput, keep_time: str
    ) -> None:
        """Keep one N. Notes entry per appointment; remove or mark 'Delete note' on duplicates."""
        initials = patient.initials
        own_note_re = re.compile(
            rf"^(?:\[DIF\]\s+)?{re.escape(initials)}\s+(?:EM|VSP|OOP|SPECTERA|SUPERIOR|DAVIS|METLIFE|VBA|AVESIS|CIGNA|AETNA|UHC|HUMANA|BCBS|ANTHEM)\b",
            re.IGNORECASE,
        )

        def _is_duplicate_text(txt: str | None) -> bool:
            if not txt:
                return False
            low = txt.lower()
            if "delete note" in low:
                return False
            return patient.patient.lower() in low or bool(own_note_re.match(txt.strip()))

        def _remove_slot(slot: Any) -> None:
            self._click_notes_slot_target(slot)
            ev_form = self.page.locator("form[name='EventForm']")
            if ev_form.count() == 0 or not ev_form.first.is_visible():
                return
            del_loc = (
                self.page.locator(self.sel.notes_event_delete_selector)
                if self.sel.notes_event_delete_selector
                else None
            )
            if del_loc is not None and del_loc.count() > 0 and del_loc.first.is_visible() and del_loc.first.is_enabled():
                self._click_and_wait_reload(
                    del_loc.first, wait_selector=self.sel.schedule_container_selector or None
                )
                return
            if self.sel.notes_event_title_selector and self.page.locator(self.sel.notes_event_title_selector).count() > 0:
                self.page.locator(self.sel.notes_event_title_selector).first.fill("Delete note")
            if self.sel.notes_event_body_selector and self.page.locator(self.sel.notes_event_body_selector).count() > 0:
                self.page.locator(self.sel.notes_event_body_selector).first.fill("")
            if self.sel.notes_event_save_selector and self.page.locator(self.sel.notes_event_save_selector).count() > 0:
                self._click_and_wait_reload(
                    self.page.locator(self.sel.notes_event_save_selector).first,
                    wait_selector=self.sel.schedule_container_selector or None,
                )

        if self.sel.notes_all_slots_selector:
            all_slots = self.page.locator(self.sel.notes_all_slots_selector)
            for i in range(all_slots.count()):
                slot = all_slots.nth(i)
                s_time = (slot.get_attribute("data-notes-time") or "").strip()
                if self._time_matches(s_time, keep_time):
                    continue
                txt = self._clean_notes_cell_text(slot.inner_text() or "")
                if _is_duplicate_text(txt):
                    _remove_slot(slot)
        elif self._schedule_table() is not None:
            _, _, notes_col_idx = self._schedule_col_indices()
            for t_txt, row in self._schedule_time_rows():
                if self._time_matches(t_txt, keep_time):
                    continue
                cell = self._row_cell_at_vcol(row, notes_col_idx)
                if cell is None:
                    continue
                txt = self._clean_notes_cell_text(cell.inner_text() or "")
                if _is_duplicate_text(txt):
                    _remove_slot(cell)

    def write_notes_column(
        self,
        patient: TabNoteInput,
        note_text: str,
        slot_time: str,
        body_text: str = "",
    ) -> tuple[bool, str | None]:
        """Write note to Notes-column slot; retry locked slot twice then adjacent slot below (§1.3, §3.4, Dec 5)."""
        self._check_session_expired()
        initials = patient.initials.lower()

        def _is_own_or_empty(existing_txt: str | None) -> bool:
            if not existing_txt:
                return True
            low = existing_txt.lower()
            return (
                initials in low
                or patient.patient.lower() in low
                or "delete note" in low
            )

        chosen_slot: Any | None = None
        chosen_grid_time: str | None = None
        notes_col_idx: int | None = None
        fallback_candidates: list[tuple[str | None, Any]] = []

        if self.sel.notes_slot_selector_template:
            slot_sel = self.sel.notes_slot_selector_template.format(time=slot_time)
            target_slot = self.page.locator(slot_sel)
            if target_slot.count() == 0:
                return False, None

            existing = self._clean_notes_cell_text(target_slot.first.inner_text() or "")
            if self.sel.notes_all_slots_selector:
                all_slots = self.page.locator(self.sel.notes_all_slots_selector)
                found_current = False
                for i in range(all_slots.count()):
                    s = all_slots.nth(i)
                    s_time = (s.get_attribute("data-notes-time") or "").strip()
                    if found_current:
                        if not self._clean_notes_cell_text(s.inner_text() or ""):
                            fallback_candidates.append((s_time, s))
                    elif self._time_matches(s_time, slot_time):
                        found_current = True

            if _is_own_or_empty(existing):
                chosen_slot = target_slot.first
                chosen_grid_time = slot_time
            elif fallback_candidates:
                chosen_grid_time, chosen_slot = fallback_candidates.pop(0)
            else:
                return False, None
        else:
            _, _, notes_col_idx = self._schedule_col_indices()
            time_rows = self._schedule_time_rows()
            target_idx: int | None = None
            for idx, (t_txt, row) in enumerate(time_rows):
                if self._time_matches(t_txt, slot_time):
                    target_idx = idx
                    chosen_grid_time = t_txt
                    chosen_slot = self._row_cell_at_vcol(row, notes_col_idx)
                    break
            if chosen_slot is None or target_idx is None:
                return False, None

            for t_txt, row in time_rows[target_idx + 1 :]:
                candidate = self._row_cell_at_vcol(row, notes_col_idx)
                if candidate is not None and self._clean_notes_cell_text(candidate.inner_text() or "") is None:
                    fallback_candidates.append((t_txt, candidate))

            existing = self._clean_notes_cell_text(chosen_slot.inner_text() or "")
            if not _is_own_or_empty(existing):
                if fallback_candidates:
                    chosen_grid_time, chosen_slot = fallback_candidates.pop(0)
                else:
                    return False, None

        saved = self._try_save_notes_slot(
            chosen_slot, patient, note_text, chosen_grid_time or slot_time, body_text=body_text
        )
        if not saved and fallback_candidates:
            # Locked slot after 2 attempts -> try adjacent empty slot directly below (Dec 5)
            fb_time, fb_slot = fallback_candidates[0]
            saved = self._try_save_notes_slot(
                fb_slot, patient, note_text, fb_time or slot_time, body_text=body_text
            )
            if saved:
                chosen_slot = fb_slot
                chosen_grid_time = fb_time

        if not saved:
            return False, None

        if not body_text:
            self._cleanup_duplicate_notes_column_entries(
                patient, chosen_grid_time or slot_time
            )

        if chosen_grid_time is not None and notes_col_idx is not None:
            refreshed = self._find_schedule_cell(chosen_grid_time, notes_col_idx)
            read_back = self._clean_notes_cell_text(refreshed.inner_text() or "") if refreshed else None
        elif self.sel.notes_slot_selector_template and chosen_grid_time is not None:
            fb_loc = self.page.locator(self.sel.notes_slot_selector_template.format(time=chosen_grid_time))
            read_back = self._clean_notes_cell_text(fb_loc.first.inner_text() or "") if fb_loc.count() > 0 else None
        else:
            read_back = self._clean_notes_cell_text(chosen_slot.inner_text() or "")
        return (read_back == note_text), read_back


class TabNotesBatchRunner:
    """Sequential per-patient orchestrator with read-back verification and §3.2 fallback."""

    def __init__(
        self,
        backend: TabBackend,
        *,
        logger: RunLogger | None = None,
        human_delay_sec: float = 1.5,
        sleep_fn: Callable[[float], None] = time.sleep,
        dry_run: bool = False,
    ) -> None:
        self.backend = backend
        self.logger = logger or RunLogger()
        self.human_delay_sec = human_delay_sec
        self.sleep_fn = sleep_fn
        self.dry_run = dry_run

    def process_patient(self, inp: TabNoteInput) -> TabNoteOutput:
        start = time.monotonic()
        self.backend.navigate_to_date(inp.appointment_date)

        # Pipeline bridge: resolve appointment_time + exam_type from TAB schedule (name + DOB)
        if (not inp.appointment_time or not inp.exam_type) and hasattr(
            self.backend, "resolve_schedule_match"
        ):
            ok, err_reason = self.backend.resolve_schedule_match(inp)
            if not ok:
                out = TabNoteOutput(
                    patient=inp.patient,
                    appointment_date=inp.appointment_date,
                    appointment_time=inp.appointment_time,
                    status="needs_review",
                    warnings=[err_reason or "Schedule match failed"],
                )
                self._log(inp, TabState(appointment_status="Unknown"), out, start)
                return out

        before_state = self.backend.read_patient_state(inp)

        plan = build_note_plan(inp, live_tab=before_state)
        out = TabNoteOutput(
            patient=inp.patient,
            appointment_date=inp.appointment_date,
            appointment_time=inp.appointment_time,
            symptoms_after=before_state.symptoms_text,
            patient_notes_after=before_state.patient_notes_text,
            notes_column_after=before_state.notes_column_text,
            flags=list(plan.flags),
            alerts=list(plan.alerts),
            warnings=list(plan.warnings),
            note_for_clinical_record=plan.note_for_clinical_record,
        )

        # Case 1: needs_review before writing (§0)
        if plan.needs_review_reason:
            out.status = "needs_review"
            out.warnings.append(plan.needs_review_reason)
            out.raw_page_text = before_state.raw_page_text
            self._log(inp, before_state, out, start)
            return out

        # Case 2: skipped (Completed, non-exam, already approved, leave alone, check column)
        if not plan.should_edit_tab:
            if plan.skip_reason == "completed":
                out.tab_edit_skipped = "completed"
                out.status = "skipped_completed"
                out.read_back_verified = True
            else:
                out.tab_edit_skipped = plan.skip_reason
                out.status = "done"
                out.read_back_verified = True
            self._log(inp, before_state, out, start)
            return out

        # Case 2b: Dry-run live shadow comparison (strictly read-only: never saves or clicks DIF)
        if self.dry_run:
            actions = ActionsTaken(
                symptoms_written=plan.target_symptoms is not None,
                patient_notes_written=plan.target_patient_notes is not None,
                notes_column_written=plan.target_notes_column is not None,
                old_note_replaced=plan.old_note_replaced,
                old_note_removed=plan.old_note_removed,
                moved_to_check_column=plan.move_to_check_column,
                status_set=plan.target_insurance_status,
                will_use_insurance_set=plan.target_will_use_insurance,
                text_pref_set=plan.set_text_pref,
                mail_set=plan.set_mail_pref,
                dif_sent=DifSentResult(email=plan.send_dif_email, text=plan.send_dif_text),
            )
            out.actions = actions
            out.symptoms_after = (
                plan.target_symptoms if plan.target_symptoms is not None else before_state.symptoms_text
            )
            out.patient_notes_after = (
                plan.target_patient_notes
                if plan.target_patient_notes is not None
                else before_state.patient_notes_text
            )
            out.notes_column_after = (
                plan.target_notes_column
                if plan.target_notes_column is not None
                else before_state.notes_column_text
            )
            out.status = "dry_run"
            out.read_back_verified = False
            print(f"\n[DRY-RUN LIVE] {inp.patient} ({inp.appointment_date} {inp.appointment_time})")
            print(f"  Current TAB: Symptoms={before_state.symptoms_text!r}")
            print(f"  Planned:     Symptoms={out.symptoms_after!r}")
            print(f"  Current TAB: PatientNotes={before_state.patient_notes_text!r}")
            print(f"  Planned:     PatientNotes={out.patient_notes_after!r}")
            print(f"  Current TAB: N.Notes={before_state.notes_column_text!r}")
            print(f"  Planned:     N.Notes={out.notes_column_after!r}")
            print(
                f"  Flags:       insStatus={before_state.insurance_status!r}->{plan.target_insurance_status!r} | "
                f"will_use={before_state.will_use_insurance!r}->{plan.target_will_use_insurance!r} | "
                f"text_pref={plan.set_text_pref} | mail_pref={plan.set_mail_pref} | "
                f"dif=(email={plan.send_dif_email}, text={plan.send_dif_text})"
            )
            self._log(inp, before_state, out, start)
            return out

        # Case 3: Attempt Update Appointment form write + read-back verification (§0, §3.2)
        actions = ActionsTaken(
            old_note_replaced=plan.old_note_replaced,
            old_note_removed=plan.old_note_removed,
            moved_to_check_column=plan.move_to_check_column,
        )
        form_committed, dif_sent = self.backend.write_appointment_form(inp, plan, before_state)
        actions.dif_sent = dif_sent

        # Read back after form write (§0: Verify after every write)
        after_state = self.backend.read_patient_state(inp)
        sym_ok = (plan.target_symptoms is None) or (after_state.symptoms_text == plan.target_symptoms)
        pat_ok = (plan.target_patient_notes is None) or (after_state.patient_notes_text == plan.target_patient_notes)
        form_persisted = form_committed and sym_ok and pat_ok

        slot_time = plan.notes_column_slot_override or inp.appointment_time

        if form_persisted:
            actions.symptoms_written = plan.target_symptoms is not None
            actions.patient_notes_written = plan.target_patient_notes is not None
            actions.status_set = plan.target_insurance_status
            actions.will_use_insurance_set = plan.target_will_use_insurance
            actions.text_pref_set = plan.set_text_pref
            actions.mail_set = plan.set_mail_pref

            notes_ok = True
            notes_after = after_state.notes_column_text
            if plan.target_notes_column is not None:
                written, notes_after = self.backend.write_notes_column(
                    inp, plan.target_notes_column, slot_time
                )
                actions.notes_column_written = written
                # §3.4: if slot was full and no fallback slot existed, written=False & notes_after=None -> don't fail
                if not written and notes_after is not None:
                    notes_ok = False
                    out.warnings.append(
                        f"Notes-column read-back mismatch: expected {plan.target_notes_column!r}, got {notes_after!r}"
                    )

            out.actions = actions
            out.symptoms_after = after_state.symptoms_text
            out.patient_notes_after = after_state.patient_notes_text
            out.notes_column_after = notes_after
            out.read_back_verified = sym_ok and pat_ok and notes_ok
            out.status = "done" if out.read_back_verified else "needs_review"
            if out.status == "needs_review":
                out.raw_page_text = after_state.raw_page_text
        else:
            # §3.2 Known Update Appointment form-save bug -> Notes-column fallback!
            # Do NOT retry the form save in a loop; put full note in EventForm bottom textarea[name='notes'].
            fallback_title = (
                plan.target_notes_column or f"{inp.initials} benefits note"
            )[:50]
            fallback_body = plan.target_symptoms or plan.target_patient_notes or ""
            notes_written = False
            notes_after = after_state.notes_column_text
            if fallback_body:
                notes_written, notes_after = self.backend.write_notes_column(
                    inp, fallback_title, slot_time, body_text=fallback_body
                )

            actions.notes_column_written = notes_written
            out.actions = actions
            out.symptoms_after = after_state.symptoms_text
            out.patient_notes_after = after_state.patient_notes_text
            out.notes_column_after = notes_after
            out.note_for_clinical_record = plan.target_symptoms or plan.target_patient_notes

            if notes_written:
                actions.save_fallback = "notes_column"
                out.read_back_verified = True
                out.status = "save_fallback"
                out.warnings.append(
                    "Update Appointment form did not save (§3.2); saved to Notes column fallback."
                )
            else:
                out.read_back_verified = False
                out.status = "needs_review"
                out.raw_page_text = after_state.raw_page_text
                out.warnings.append(
                    "Update Appointment form failed to save AND Notes-column fallback failed (§0, §3.2)."
                )

        self._log(inp, before_state, out, start)
        return out

    def run_batch(self, patients: list[TabNoteInput]) -> list[TabNoteOutput]:
        """Run patients sequentially with human pacing and single re-sign-in on session expiry (§3.18)."""
        self.logger.log_session_event("batch_start", count=len(patients))
        self.backend.ensure_signed_in()

        results: list[TabNoteOutput] = []
        resigned_in_once = False

        for idx, patient in enumerate(patients):
            try:
                res = self.process_patient(patient)
            except SessionExpiredError as exc:
                self.logger.log_session_event("session_expired", patient=patient.patient, error=str(exc))
                if resigned_in_once:
                    raise SignInStalledError(
                        "Session expired twice in one batch; stopping per §0 & §3.17."
                    ) from exc
                resigned_in_once = True
                self.backend.ensure_signed_in()
                res = self.process_patient(patient)

            results.append(res)
            if idx < len(patients) - 1 and self.human_delay_sec > 0:
                self.sleep_fn(self.human_delay_sec)

        self.logger.log_session_event("batch_complete", count=len(results))
        return results

    def _log(
        self,
        inp: TabNoteInput,
        before_state: TabState,
        out: TabNoteOutput,
        start: float,
    ) -> None:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        self.logger.log_patient(
            PatientRunLogEntry(
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
                patient=inp.patient,
                tab_state_before=before_state,
                verification_consumed=inp.verification,
                output=out,
                elapsed_ms=elapsed_ms,
            )
        )


_STRUCTURAL_DOM_JS = r"""
(mode) => {
  const UI_KEYWORDS = [
    "home", "back", "finish", "save", "cancel", "delete", "help", "switch",
    "send", "email", "text", "sms", "dif", "intake", "audit", "history",
    "note", "date", "next", "prev", "today", "go", "status", "update", "logoff"
  ];

  const sanitizeLabel = (txt) => {
    const clean = (txt || "").replace(/\s+/g, " ").trim();
    if (!clean) return "";
    if (/\d{3,}/.test(clean)) return "[redacted-digits]";
    return clean.slice(0, 45);
  };

  const stripQuery = (urlStr) => {
    if (!urlStr) return "";
    try {
      const u = new URL(urlStr, window.location.href);
      return u.origin + u.pathname;
    } catch {
      return String(urlStr).split("?")[0].split("#")[0];
    }
  };

  const onclickFnName = (el) => {
    const raw = el.getAttribute("onclick") || "";
    if (!raw) return "";
    const idx = raw.indexOf("(");
    return (idx >= 0 ? raw.slice(0, idx) : raw).replace(/\s+/g, " ").trim().slice(0, 40);
  };

  const findNearbyLabel = (el) => {
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) return sanitizeLabel(lbl.innerText);
    }
    const td = el.closest("td");
    if (td && td.previousElementSibling) {
      const prevTxt = sanitizeLabel(td.previousElementSibling.innerText);
      if (prevTxt) return prevTxt;
    }
    const parentLabel = el.closest("label");
    if (parentLabel) return sanitizeLabel(parentLabel.innerText);
    return "";
  };

  const forms = Array.from(document.querySelectorAll("form")).map((f) => ({
    id: f.id || "",
    name: f.getAttribute("name") || "",
    action: stripQuery(f.getAttribute("action") || ""),
  }));

  const controls = [];
  for (const el of document.querySelectorAll("textarea, select, input, button")) {
    const tag = el.tagName;
    const type = (el.getAttribute("type") || (tag === "BUTTON" ? "button" : "")).toLowerCase();
    if (tag === "INPUT" && type === "hidden") continue;

    const item = {
      tag,
      type,
      id: el.id || "",
      name: el.getAttribute("name") || "",
      className: (el.className && typeof el.className === "string") ? el.className.trim() : "",
      maxLength: (el.maxLength && el.maxLength > 0) ? el.maxLength : null,
      label: findNearbyLabel(el),
    };

    if (tag === "BUTTON") {
      item.text = sanitizeLabel(el.innerText);
    } else if (tag === "INPUT" && ["submit", "button", "reset", "radio", "checkbox"].includes(type)) {
      item.value = (el.value || "").slice(0, 40);
    } else if (tag === "SELECT") {
      const opts = Array.from(el.options || []);
      item.optionCount = opts.length;
      if (opts.length <= 15) {
        item.options = opts.slice(0, 10).map((o) => sanitizeLabel(o.text));
      }
    }
    controls.push(item);
  }

  const anchors = [];
  for (const a of document.querySelectorAll("a")) {
    const text = (a.innerText || "").replace(/\s+/g, " ").trim();
    const low = text.toLowerCase();
    const idLow = (a.id || "").toLowerCase();
    const clsLow = (typeof a.className === "string" ? a.className : "").toLowerCase();
    const fn = onclickFnName(a);
    const fnLow = fn.toLowerCase();
    const matched = UI_KEYWORDS.some(
      (kw) => low.includes(kw) || idLow.includes(kw) || clsLow.includes(kw) || fnLow.includes(kw)
    );
    if (matched) {
      anchors.push({
        id: a.id || "",
        className: (typeof a.className === "string") ? a.className.trim() : "",
        text: sanitizeLabel(text).slice(0, 40),
        onclickFn: fn,
      });
    }
  }

  const extra = {};
  if (mode === "schedule") {
    const headers = [];
    const seenH = new Set();
    for (const cell of document.querySelectorAll("th, table tr:first-child td")) {
      const txt = (cell.innerText || "").replace(/\s+/g, " ").trim();
      if (/exam|notes|check|doctor|n\.\s*notes/i.test(txt) || cell.tagName === "TH") {
        const clean = sanitizeLabel(txt);
        if (clean && !seenH.has(clean)) {
          seenH.add(clean);
          headers.push(clean);
        }
      }
    }
    const sigMap = new Map();
    for (const el of document.querySelectorAll("table td, table td a, table td div")) {
      const fn = onclickFnName(el);
      const cls = (typeof el.className === "string") ? el.className.trim() : "";
      if (!fn && !cls) continue;
      const key = `${el.tagName}|${cls}|${fn}`;
      if (!sigMap.has(key)) {
        sigMap.set(key, { tag: el.tagName, className: cls, onclickFn: fn, count: 0 });
      }
      sigMap.get(key).count += 1;
    }

    // Targeted schedule table grid inspection (strictly zero PHI)
    let scheduleGrid = null;
    for (const tbl of document.querySelectorAll("table")) {
      if (tbl.querySelector("td.time") && (tbl.querySelector("td.ev") || tbl.querySelector("td.em"))) {
        const headerRows = [];
        for (const tr of tbl.querySelectorAll("tr")) {
          const hasHeader = Boolean(tr.querySelector("th, td.header"));
          if (!hasHeader) continue;
          const cells = Array.from(tr.children).map((c, idx) => ({
            colIdx: idx,
            colSpan: c.colSpan || 1,
            className: (typeof c.className === "string") ? c.className.trim() : "",
            text: sanitizeLabel(c.innerText),
          }));
          headerRows.push(cells);
          if (headerRows.length >= 4) break;
        }

        let sampleTimeRow = null;
        for (const tr of tbl.querySelectorAll("tr")) {
          const timeCell = tr.querySelector("td.time");
          if (!timeCell) continue;
          if (!tr.querySelector("td.ev") && !tr.querySelector("td.em")) continue;
          const cells = Array.from(tr.children).map((c, idx) => {
            const children = Array.from(c.querySelectorAll("a, div, span")).slice(0, 8).map((ch) => {
              const chTxt = (ch.innerText || "").replace(/\s+/g, " ").trim();
              const safeLabel = /^\([ae]\)$/i.test(chTxt) ? chTxt : "";
              return {
                tag: ch.tagName,
                className: (typeof ch.className === "string") ? ch.className.trim() : "",
                onclickFn: onclickFnName(ch),
                hrefPath: ch.tagName === "A" ? stripQuery(ch.getAttribute("href") || "") : "",
                label: safeLabel,
              };
            });
            return {
              colIdx: idx,
              className: (typeof c.className === "string") ? c.className.trim() : "",
              colSpan: c.colSpan || 1,
              rowSpan: c.rowSpan || 1,
              onclickFn: onclickFnName(c),
              children,
            };
          });
          sampleTimeRow = {
            timeLabel: sanitizeLabel(timeCell.innerText),
            cells,
          };
          if (tr.querySelector("td.ev")) break;
        }

        scheduleGrid = {
          id: tbl.id || "",
          className: (typeof tbl.className === "string") ? tbl.className.trim() : "",
          headerRows,
          sampleTimeRow,
        };
        break;
      }
    }

    extra.scheduleHeaders = headers.slice(0, 30);
    extra.scheduleClickableSignatures = Array.from(sigMap.values()).slice(0, 40);
    extra.scheduleGrid = scheduleGrid;
  } else if (mode === "appointment_form") {
    const SAFE_STATUS_WORDS = new Set([
      "confirmed", "active", "completed", "incomplete", "pending",
      "checked out", "sent", "not sent", "yes", "no", "n/a"
    ]);
    const sanitizeStatusVal = (txt) => {
      const clean = (txt || "").replace(/\s+/g, " ").trim();
      if (!clean) return "";
      if (SAFE_STATUS_WORDS.has(clean.toLowerCase())) return clean;
      return "[redacted]";
    };

    // 1) cashPatient prompt + options
    let cashPatientInfo = null;
    const cashSel = document.querySelector("select[name='cashPatient']");
    if (cashSel) {
      const tr = cashSel.closest("tr");
      const td = cashSel.closest("td");
      const prevTd = td && td.previousElementSibling ? sanitizeLabel(td.previousElementSibling.innerText) : "";
      const rowTexts = tr
        ? Array.from(tr.children)
            .filter((c) => c !== td)
            .map((c) => sanitizeLabel(c.innerText))
            .filter(Boolean)
        : [];
      cashPatientInfo = {
        prevTdText: prevTd,
        rowTexts: rowTexts.slice(0, 4),
        options: Array.from(cashSel.options || []).map((o) => ({
          value: o.value,
          text: sanitizeLabel(o.text),
        })),
      };
    }

    // 2) Status / Intake / DIF rows
    const statusIntakeRows = [];
    const seenStatusKeys = new Set();
    for (const el of document.querySelectorAll("tr, td, th, span, div")) {
      if (el.children.length > 4) continue;
      const raw = (el.innerText || "").replace(/\s+/g, " ").trim();
      if (!raw || raw.length > 80) continue;
      if (!/status|intake|dif|form|confirm|check.?out|complete/i.test(raw)) continue;

      const td = el.closest("td, th");
      let adjTag = "";
      let adjId = "";
      let adjClass = "";
      let adjSafeVal = "";
      if (td && td.nextElementSibling) {
        const adj = td.nextElementSibling;
        adjTag = adj.tagName;
        adjId = adj.id || "";
        adjClass = (typeof adj.className === "string") ? adj.className.trim() : "";
        adjSafeVal = sanitizeStatusVal(adj.innerText);
      }
      const labelText = sanitizeLabel(raw);
      const key = `${el.tagName}|${el.id || ""}|${labelText}|${adjId}|${adjSafeVal}`;
      if (seenStatusKeys.has(key)) continue;
      seenStatusKeys.add(key);
      statusIntakeRows.push({
        tag: el.tagName,
        id: el.id || "",
        className: (typeof el.className === "string") ? el.className.trim() : "",
        text: labelText,
        adjacent: td && td.nextElementSibling
          ? { tag: adjTag, id: adjId, className: adjClass, safeValue: adjSafeVal }
          : null,
      });
    }

    // 3) Action / DIF / save buttons & links
    const actionControls = [];
    for (const el of document.querySelectorAll("a, button, input[type='button'], input[type='submit']")) {
      const tag = el.tagName;
      const rawLabel = tag === "INPUT" ? (el.value || "") : (el.innerText || "");
      const cleanLabel = rawLabel.replace(/\s+/g, " ").trim();
      const id = el.id || "";
      const name = el.getAttribute("name") || "";
      const cls = (typeof el.className === "string") ? el.className.trim() : "";
      const fn = onclickFnName(el);
      const haystack = `${cleanLabel} ${id} ${name} ${cls} ${fn}`;
      if (!/send|email|text|sms|remind|intake|dif|form|back|finish|save/i.test(haystack)) continue;
      actionControls.push({
        tag,
        id,
        name,
        className: cls,
        label: sanitizeLabel(cleanLabel),
        onclickFn: fn,
        hrefPath: tag === "A" ? stripQuery(el.getAttribute("href") || "") : "",
      });
    }

    const auditSections = [];
    for (const container of document.querySelectorAll("table, div")) {
      const idCls = `${container.id || ""} ${typeof container.className === "string" ? container.className : ""}`;
      const firstText = (container.innerText || "").slice(0, 120);
      if (/audit|history/i.test(idCls) || /\b(?:audit\s*history|last\s*update)\b/i.test(firstText)) {
        const headerRow = container.querySelector("tr");
        const cols = headerRow
          ? Array.from(headerRow.querySelectorAll("th, td")).map((c) => sanitizeLabel(c.innerText)).filter(Boolean)
          : [];
        auditSections.push({
          tag: container.tagName,
          id: container.id || "",
          className: (typeof container.className === "string") ? container.className.trim() : "",
          headerCols: cols.slice(0, 12),
        });
      }
    }
    extra.cashPatientInfo = cashPatientInfo;
    extra.statusIntakeRows = statusIntakeRows.slice(0, 40);
    extra.actionControls = actionControls.slice(0, 40);
    extra.auditSections = auditSections.slice(0, 10);
  }

  return {
    pathOnlyUrl: stripQuery(window.location.href),
    forms,
    controls,
    anchors,
    extra,
  };
}
"""


def _dump_structural_dom(page: Any, mode: str) -> None:
    """Print strictly PHI-safe structural DOM info for schedule / appointment_form / notes_modal."""
    frames = page.frames
    path_only = (page.url or "").split("?")[0].split("#")[0]
    print(f"\n--- Structural DOM ({mode}) ---")
    print(f"URL (path only): {path_only}")
    print(f"Frames count: {len(frames)}")

    for f_idx, frame in enumerate(frames):
        try:
            data = frame.evaluate(_STRUCTURAL_DOM_JS, mode)
        except Exception as exc:
            print(f"  [frame {f_idx}] skipped ({exc})")
            continue

        has_content = data["forms"] or data["controls"] or data["anchors"]
        if f_idx > 0 and not has_content:
            continue

        print(f"\n[Frame {f_idx}] path={data['pathOnlyUrl']}")
        print(f"Forms ({len(data['forms'])}):")
        for fm in data["forms"]:
            print(f"  <form id={fm['id']!r} name={fm['name']!r} action={fm['action']!r}>")

        print(f"Controls ({len(data['controls'])}, hidden excluded, no text values):")
        for c in data["controls"]:
            parts = [
                f"tag={c['tag']}",
                f"type={c['type']!r}",
                f"id={c['id']!r}",
                f"name={c['name']!r}",
                f"class={c['className']!r}",
            ]
            if c.get("maxLength"):
                parts.append(f"maxLength={c['maxLength']}")
            if "value" in c:
                parts.append(f"value={c['value']!r}")
            if "optionCount" in c:
                parts.append(f"options({c['optionCount']})={c.get('options', [])!r}")
            if c.get("label"):
                parts.append(f"label={c['label']!r}")
            print("  " + " ".join(parts))

        print(f"Structural <a> links ({len(data['anchors'])}):")
        for a in data["anchors"]:
            print(
                f"  <a id={a['id']!r} class={a['className']!r} "
                f"onclick={a['onclickFn']!r} text={a['text']!r}>"
            )

        extra = data.get("extra") or {}
        if mode == "schedule":
            print(f"Schedule headers: {extra.get('scheduleHeaders', [])!r}")
            print("Clickable schedule cell/link signatures:")
            for sig in extra.get("scheduleClickableSignatures", []):
                print(
                    f"  tag={sig['tag']} class={sig['className']!r} "
                    f"onclick={sig['onclickFn']!r} count={sig['count']}"
                )
            grid = extra.get("scheduleGrid")
            if grid:
                print(f"Schedule grid table: id={grid['id']!r} class={grid['className']!r}")
                for r_idx, hrow in enumerate(grid.get("headerRows", [])):
                    print(f"  HeaderRow[{r_idx}]: {hrow!r}")
                srow = grid.get("sampleTimeRow")
                if srow:
                    print(f"  SampleTimeRow (timeLabel={srow.get('timeLabel')!r}):")
                    for cell in srow.get("cells", []):
                        print(f"    {cell!r}")
        elif mode == "appointment_form":
            if extra.get("cashPatientInfo"):
                print(f"cashPatient label & options: {extra['cashPatientInfo']!r}")
            print("Status / Intake / DIF rows:")
            for row in extra.get("statusIntakeRows", []):
                print(f"  {row!r}")
            print("Action / DIF / Save controls:")
            for act in extra.get("actionControls", []):
                print(f"  {act!r}")
            print("Audit / History sections:")
            for sec in extra.get("auditSections", []):
                print(
                    f"  tag={sec['tag']} id={sec['id']!r} class={sec['className']!r} "
                    f"headerCols={sec['headerCols']!r}"
                )


def _launch_browser_context(pw: Any, profile_dir: str | None) -> tuple[Any, Any, Any]:
    """Open headed Chromium using persistent profile_dir if given, else ephemeral context."""
    if profile_dir:
        Path(profile_dir).mkdir(parents=True, exist_ok=True)
        context = pw.chromium.launch_persistent_context(user_data_dir=profile_dir, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        return context, page, context
    browser = pw.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()
    return browser, page, browser


def run_supervised_discovery(
    start_url: str = DEFAULT_LIVE_SELECTORS.start_url,
    cooldown_sec: int = 900,
    profile_dir: str | None = None,
) -> None:
    """Supervised first-live-run discovery mode (§5): inspects live TAB DOM without writing."""
    from playwright.sync_api import sync_playwright

    print("=" * 72)
    print("TAB Notes — Supervised Discovery Mode (§5 — READ-ONLY)")
    print(f"Target URL: {start_url}")
    print("This mode will NEVER write notes, click Finished, or send DIF links.")
    print("=" * 72)

    with sync_playwright() as pw:
        _, page, closer = _launch_browser_context(pw, profile_dir)
        try:
            page.goto(start_url, wait_until="domcontentloaded")
            print("\n[PAUSE POINT 1] Sign in via b2clogin.com (sjdoc) in the browser.")
            print("Note: first Sign In click can take ~30s. If JWT error appears, click '< Back To Home'.")
            print(f"If the site hangs or says in-use, press Ctrl+C immediately and wait {cooldown_sec // 60} min idle.")
            input("Press Enter once the TAB schedule is visible...")
            _dump_structural_dom(page, "schedule")

            input("\n[PAUSE POINT 2] Click ONE Confirmed/Active appointment in the Exam column to open Update Appointment, then press Enter...")
            _dump_structural_dom(page, "appointment_form")

            input("\n[PAUSE POINT 3] Return to the schedule ('< Back' or Home) and click ONE empty slot in the Notes ('N. Notes') column (do NOT save), then press Enter...")
            _dump_structural_dom(page, "notes_modal")

            print("\nRecord these selectors in tab_notes/selectors.py and SPEC.md before running live writes.")
        finally:
            closer.close()


def run_targeted_discovery(
    start_url: str = DEFAULT_LIVE_SELECTORS.start_url,
    cooldown_sec: int = 900,
    profile_dir: str | None = None,
) -> None:
    """Targeted 2-step read-only probe for remaining [TO CONFIRM] selectors (§5)."""
    from playwright.sync_api import sync_playwright

    print("=" * 72)
    print("TAB Notes — Targeted Selector Probe (§5 — STRICTLY READ-ONLY)")
    print(f"Target URL: {start_url}")
    print("Captures: schedule grid columns/cells, cashPatient label,")
    print("          Appointment Status, Intake Forms status, and DIF send links.")
    print("This mode will NEVER write notes, click Finished, or send DIF links.")
    print("=" * 72)

    with sync_playwright() as pw:
        _, page, closer = _launch_browser_context(pw, profile_dir)
        try:
            page.goto(start_url, wait_until="domcontentloaded")
            print("\n[PAUSE POINT 1] Sign in via b2clogin.com (sjdoc) in the browser.")
            print("Note: first Sign In click can take ~30s. If JWT error appears, click '< Back To Home'.")
            print(f"If the site hangs or says in-use, press Ctrl+C immediately and wait {cooldown_sec // 60} min idle.")
            input("Press Enter once the TAB schedule is visible...")
            _dump_structural_dom(page, "schedule")

            input(
                "\n[PAUSE POINT 2] Open ONE Confirmed NP appointment in the Exam column "
                "(ideally without DIF sent yet), then press Enter..."
            )
            _dump_structural_dom(page, "appointment_form")

            print("\nTargeted probe complete. Update tab_notes/selectors.py and SPEC.md with the results.")
        finally:
            closer.close()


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
