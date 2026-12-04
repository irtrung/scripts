"""Offline Playwright DOM integration tests & stall-rule / orchestration tests (mock local HTML)."""

from __future__ import annotations

import functools
import http.server
import socketserver
import tempfile
import threading
import unittest
from datetime import date, datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

from work_schedule.models import AppointmentDetail, AuditRecord, GridCell
from work_schedule.run_logger import RunLogger
from work_schedule.runner import (
    PlaywrightTabBackend,
    TabSessionStalledError,
    WorkScheduleRunner,
)
from work_schedule.selectors import TabSelectors
from work_schedule.state_store import ScheduleStateStore


def _make_mock_tab_site(root: Path) -> None:
    """Create local mock HTML pages (file://) simulating TAB login, Jwt error, grid, detail, and note editor."""
    grid_uri = (root / "grid.html").as_uri()
    rivera_uri = (root / "detail_rivera.html").as_uri()
    nair_uri = (root / "detail_nair.html").as_uri()

    # Page 1: Jwt Token error page (§1.2, §3.2) -> < Back To Home goes to grid
    (root / "jwt_error.html").write_text(
        f"""<!doctype html><html><body>
        <h1>Failed to validate data received – Jwt Token isn't valid</h1>
        <a href="{grid_uri}">&lt; Back To Home</a>
        </body></html>""",
        encoding="utf-8",
    )

    # Page 2: Appointment detail page for Alex Rivera (§2.1, §2.2, §2.4, §2.5)
    (root / "detail_rivera.html").write_text(
        f"""<!doctype html><html><body>
        <div id="appt-detail">
          <span id="status-field">Confirmed</span>
          <input id="call-24h" type="checkbox" checked />
          <textarea id="symptoms">With PN 10:30 AM</textarea>
          <textarea id="patient-notes">Regular annual exam</textarea>
          <span id="dob">1985-04-12</span>
          <span id="phone">408-555-0101</span>
          <span id="address">100 Demo Ln, San Jose, CA</span>
          <a id="back-to-grid" href="{grid_uri}">Back to Schedule</a>
        </div>
        </body></html>""",
        encoding="utf-8",
    )

    # Page 3: Appointment detail page for Priya Nair (shares phone/address with Alex Rivera)
    (root / "detail_nair.html").write_text(
        f"""<!doctype html><html><body>
        <div id="appt-detail">
          <span id="status-field">Confirmed</span>
          <input id="call-24h" type="checkbox" checked />
          <textarea id="symptoms"></textarea>
          <textarea id="patient-notes">no optos requested</textarea>
          <span id="dob">1987-09-20</span>
          <span id="phone">408-555-0101</span>
          <span id="address">100 Demo Ln, San Jose, CA</span>
          <a id="back-to-grid" href="{grid_uri}">Back to Schedule</a>
        </div>
        </body></html>""",
        encoding="utf-8",
    )

    # Page 4: Schedule grid with exam, check, notes columns, open 20-min slot, 10-min buffer, No Doctor block
    (root / "grid.html").write_text(
        f"""<!doctype html><html><body>
        <div id="schedule-grid">
          <div id="date-header">Monday, Dec 7, 2026</div>
          <input id="date-input" value="2026-12-07" />
          <table>
            <tr class="time-row" data-time="9:00 AM">
              <td class="time-label">9:00 AM</td>
              <td class="exam-cell" data-provider="D. Nguyen" data-event-block="true" data-status-color="yellow">No Doctor</td>
              <td class="check-cell" data-provider="D. Nguyen" data-open-ck="true">(ck)</td>
              <td class="notes-cell" data-provider="D. Nguyen">
                <a class="add-note-link" href="#" onclick="document.getElementById('note-modal').style.display='block'; return false;">(a)</a>
              </td>
            </tr>
            <tr class="time-row" data-time="10:10 AM">
              <td class="time-label">10:10 AM</td>
              <td class="exam-cell" data-provider="D. Nguyen" data-patient="Rivera, Alex" data-type="EP" data-status-color="dark red" data-detail-url="{rivera_uri}">Rivera, Alex (EP)</td>
              <td class="check-cell" data-provider="D. Nguyen" data-open-ck="true">(ck)</td>
              <td class="notes-cell" data-provider="D. Nguyen"></td>
            </tr>
            <tr class="time-row" data-time="10:30 AM">
              <td class="time-label">10:30 AM</td>
              <td class="exam-cell" data-provider="D. Nguyen" data-patient="Nair, Priya" data-type="NP" data-status-color="dark red" data-detail-url="{nair_uri}">Nair, Priya (NP)</td>
              <td class="check-cell" data-provider="D. Nguyen" data-patient="Chen, Sam" data-type="CL CK" data-status-color="dark red">Chen, Sam (CL CK)</td>
              <td class="notes-cell" data-provider="D. Nguyen"></td>
            </tr>
            <tr class="time-row" data-time="11:20 AM">
              <td class="time-label">11:20 AM</td>
              <td class="exam-cell" data-provider="D. Nguyen" data-open-blue="true" data-status-color="open blue"></td>
              <td class="check-cell" data-provider="D. Nguyen" data-open-ck="true">(ck)</td>
              <td class="notes-cell" data-provider="D. Nguyen"></td>
            </tr>
            <tr class="time-row" data-time="11:30 AM">
              <td class="time-label">11:30 AM</td>
              <td class="exam-cell" data-provider="D. Nguyen" data-open-blue="true" data-status-color="open blue"></td>
              <td class="check-cell" data-provider="D. Nguyen" data-open-ck="true">(ck)</td>
              <td class="notes-cell" data-provider="D. Nguyen"></td>
            </tr>
            <tr class="time-row" data-time="11:50 AM">
              <td class="time-label">11:50 AM</td>
              <td class="exam-cell" data-provider="D. Nguyen" data-open-blue="true" data-status-color="open blue"></td>
              <td class="check-cell" data-provider="D. Nguyen" data-open-ck="true">(ck)</td>
              <td class="notes-cell" data-provider="D. Nguyen"></td>
            </tr>
          </table>
        </div>
        <div id="note-modal" style="display:none">
          <input id="note-title" />
          <textarea id="note-body"></textarea>
          <button id="note-save" onclick="document.getElementById('saved-note').innerText=document.getElementById('note-title').value; document.getElementById('note-modal').style.display='none';">Save</button>
        </div>
        <div id="saved-note"></div>
        </body></html>""",
        encoding="utf-8",
    )


class TestPlaywrightDomIntegration(unittest.TestCase):
    def test_jwt_recovery_grid_read_and_permitted_notes_column_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            site_dir = Path(tmp) / "site"
            site_dir.mkdir()
            _make_mock_tab_site(site_dir)

            selectors = TabSelectors(
                start_url=(site_dir / "jwt_error.html").as_uri(),
                confirmed_on_live_run=True,
                grid_container_selector="#schedule-grid",
                time_row_selector="tr.time-row",
                time_label_selector="td.time-label",
                exam_cell_selector="td.exam-cell",
                check_cell_selector="td.check-cell",
                notes_cell_selector="td.notes-cell",
                add_link_selector="a.add-note-link",
                detail_container_selector="#appt-detail",
                detail_status_selector="#status-field",
                detail_call_24h_checkbox_selector="#call-24h",
                detail_symptoms_selector="#symptoms",
                detail_patient_notes_selector="#patient-notes",
                detail_dob_selector="#dob",
                detail_phone_selector="#phone",
                detail_address_selector="#address",
                detail_back_to_grid_selector="#back-to-grid",
                note_editor_title_selector="#note-title",
                note_editor_body_selector="#note-body",
                note_editor_save_selector="#note-save",
            )

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                logger = RunLogger(Path(tmp) / "run.jsonl")
                backend = PlaywrightTabBackend(
                    page,
                    selectors=selectors,
                    logger=logger,
                    grid_timeout_ms=5000,
                    sign_in_settle_timeout_ms=5000,
                )
                # Should recover from Jwt Token error via < Back To Home and load grid
                outcome = backend.open_and_sign_in()
                self.assertEqual(outcome, "session_active")
                self.assertTrue(
                    any(e.get("event_type") == "jwt_token_redirect_recovery" for e in logger.events)
                )

                cells, details, raw_text, load_ms = backend.read_day_grid(
                    date(2026, 12, 7), include_details=True
                )
                self.assertGreaterEqual(load_ms, 0)
                self.assertIn("Rivera, Alex", raw_text)
                self.assertIn("Rivera, Alex", details)
                self.assertIn("Nair, Priya", details)
                self.assertEqual(details["Rivera, Alex"].phone, "408-555-0101")

                # Permitted single write: Notes column at 9:00 AM
                written = backend.add_notes_column_note(
                    date(2026, 12, 7),
                    "9:00 AM",
                    "9:10AM Rivera, Alex cancel @ 4:09PM",
                    "9:10AM Rivera, Alex cancel @ 4:09PM",
                )
                self.assertTrue(written)
                self.assertEqual(
                    page.locator("#saved-note").inner_text().strip(),
                    "9:10AM Rivera, Alex cancel @ 4:09PM",
                )
                backend.close()


class _FakeBackend:
    """In-memory fake ScheduleBackend for testing stall rule, tomorrow gate, and sweep orchestration."""

    def __init__(
        self,
        *,
        fail_sign_in: bool = False,
        days_data: dict[date, list[GridCell]] | None = None,
        audit_data: dict[date, list[AuditRecord]] | None = None,
    ) -> None:
        self.fail_sign_in = fail_sign_in
        self.days_data = days_data or {}
        self.audit_data = audit_data or {}
        self.closed = False
        self.written_notes: list[tuple[date, str, str, str]] = []

    def open_and_sign_in(self) -> str:
        if self.fail_sign_in:
            raise TabSessionStalledError("TAB stalled on sign-in")
        return "session_active"

    def close(self) -> None:
        self.closed = True

    def read_day_grid(
        self, target_date: date, *, include_details: bool = True
    ) -> tuple[list[GridCell], dict[str, AppointmentDetail], str, int]:
        return self.days_data.get(target_date, []), {}, "mock grid", 25

    def read_audit_records(self, target_date: date) -> list[AuditRecord]:
        return self.audit_data.get(target_date, [])

    def add_notes_column_note(self, target_date: date, slot_time: str, title: str, body: str) -> bool:
        self.written_notes.append((target_date, slot_time, title, body))
        return True


class TestRunnerOrchestration(unittest.TestCase):
    def test_stall_rule_closes_waits_15m_and_retries_once(self) -> None:
        attempts: list[_FakeBackend] = []
        sleeps: list[float] = []

        def factory() -> _FakeBackend:
            b = _FakeBackend(fail_sign_in=True)
            attempts.append(b)
            return b

        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkScheduleRunner(
                factory,
                state_store=ScheduleStateStore(tmp),
                stall_wait_seconds=900.0,
                sleep_fn=sleeps.append,
                human_delay_sec=0.0,
            )
            # Sunday Dec 6 -> tomorrow is Monday Dec 7 (work day)
            out = runner.run_nightly(date(2026, 12, 6))
            self.assertIsNotNone(out.error)
            self.assertEqual(len(attempts), 2)
            self.assertTrue(all(a.closed for a in attempts))
            self.assertEqual(sleeps, [900.0])

    def test_nightly_tomorrow_gate_skips_silently_on_non_work_day(self) -> None:
        called = False

        def factory() -> _FakeBackend:
            nonlocal called
            called = True
            return _FakeBackend()

        with tempfile.TemporaryDirectory() as tmp:
            runner = WorkScheduleRunner(factory, state_store=ScheduleStateStore(tmp), human_delay_sec=0.0)
            # Monday Dec 7 -> tomorrow is Tuesday Dec 8 (NOT a work day)
            out = runner.run_nightly(date(2026, 12, 7))
            self.assertTrue(out.skipped)
            self.assertEqual(out.skip_reason, "skipped_not_work_day")
            self.assertFalse(called)  # Never even opened browser!

    def test_nightly_full_flow_with_eod_same_day_removal_write(self) -> None:
        # Today = Thu Dec 10, Tomorrow = Fri Dec 11, Fill days = Fri Dec 11, Sat Dec 12, Mon Dec 14
        thu = date(2026, 12, 10)
        fri = date(2026, 12, 11)
        sat = date(2026, 12, 12)
        mon = date(2026, 12, 14)

        days_data = {
            fri: [
                GridCell("10:10 AM", "exam", patient_name="Rivera, Alex", appointment_type="EP", color_token="dark red"),
                GridCell("10:30 AM", "exam", patient_name="Nair, Priya", appointment_type="NP", color_token="dark red"),
                GridCell("11:00 AM", "exam", patient_name="Haddad, Omar", appointment_type="NP", color_token="dark red"),
            ],
            sat: [
                GridCell("9:10 AM", "exam", patient_name="Fox, Jordan", appointment_type="EP", color_token="dark red"),
                GridCell("9:30 AM", "exam", patient_name="Dunn, Casey", appointment_type="NP", color_token="dark red"),
                GridCell("10:00 AM", "exam", patient_name="Moss, Riley", appointment_type="NP", color_token="dark red"),
            ],
            mon: [
                GridCell("10:10 AM", "exam", patient_name="Park, Leo", appointment_type="EP", color_token="dark red"),
                GridCell("11:20 AM", "exam", is_open_blue=True),
                GridCell("11:30 AM", "exam", is_open_blue=True),
            ],
            # Today (Thu): Rivera cancelled online; Nair remains
            thu: [
                GridCell("10:30 AM", "exam", patient_name="Nair, Priya", appointment_type="NP", color_token="checked out"),
            ],
        }
        audit_data = {
            thu: [
                AuditRecord(
                    patient_name="Rivera, Alex",
                    appointment_date=thu,
                    appointment_time="9:10 AM",
                    action="cancel",
                    event_timestamp=datetime(2026, 12, 10, 16, 9),
                    user_id="PATIENT@",
                    role="ONLINE",
                )
            ]
        }
        backend = _FakeBackend(days_data=days_data, audit_data=audit_data)

        with tempfile.TemporaryDirectory() as tmp:
            store = ScheduleStateStore(tmp)
            # Seed today's morning snapshot with Rivera + Nair
            store.save_snapshots_raw(
                {
                    "dates": {
                        thu.isoformat(): [
                            {"patient": "Rivera, Alex", "time": "9:10 AM", "type": "EP", "status": "confirmed"},
                            {"patient": "Nair, Priya", "time": "10:30 AM", "type": "NP", "status": "confirmed"},
                        ]
                    },
                    "removal_reported": [],
                }
            )
            runner = WorkScheduleRunner(
                lambda: backend,
                state_store=store,
                human_delay_sec=0.0,
                allow_removal_note_write=True,
            )
            out = runner.run_nightly(thu)
            self.assertFalse(out.skipped)
            self.assertIsNone(out.error)
            self.assertIsNotNone(out.nightly_summary_text)
            assert out.nightly_summary_text is not None
            self.assertIn("Friday, Dec 11", out.nightly_summary_text)
            self.assertIn("Fill check:", out.nightly_summary_text)
            self.assertEqual(
                out.same_day_removal_alerts,
                ["9:10AM Rivera, Alex cancel @ 4:09PM"],
            )
            # Permitted write landed in Notes column at 9:00 AM (weekday)
            self.assertEqual(len(backend.written_notes), 1)
            self.assertEqual(backend.written_notes[0][1], "9:00 AM")
            self.assertTrue(Path(out.working_notes_path or "").exists())

    def test_struts_table_and_javascript_edit_detail_flow(self) -> None:
        """Verify real TAB Struts `table.schedule-table` parsing, multi-row dedup, and JS edit('< back') flow."""
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "struts_site"
            site.mkdir()
            page_uri = (site / "schedulelist.html").as_uri()
            (site / "schedulelist.html").write_text(
                """<!doctype html><html><head><title>Eppointments Plus</title>
                <style>
                  .a0 { background-color: rgb(255, 0, 0); }
                  .a1 { background-color: rgb(153, 0, 0); }
                  .a5 { background-color: rgb(0, 204, 0); }
                  .ev { background-color: rgb(255, 255, 102); }
                  .t0 { background-color: rgb(193, 222, 251); }
                  .em { background-color: rgb(255, 255, 255); }
                </style></head><body>
                <table class="filter-table">
                  <tr>
                    <td><select name="clinicId"><option value="910000619" selected>TG9669 Dr. David Nguyen and Associates</option></select></td>
                    <td><input name="appDate" type="text" value="12/07/2026" /></td>
                    <td><input name="button" type="button" value="go" onclick="document.getElementById('status-msg').innerText='navigated';" /></td>
                  </tr>
                </table>
                <div id="status-msg"></div>
                <div id="grid-wrap">
                <table class="schedule-table table-bold-header">
                  <tr class="fixed-header">
                    <td class="header body-text">Time</td>
                    <td class="header body-text">D. Nguyen</td>
                    <td class="header body-text">D. Nguyen</td>
                    <td class="header body-text">N. Notes</td>
                    <td class="header body-text time">Next EE</td>
                    <td class="header body-text time-header">Time</td>
                  </tr>
                  <tr>
                    <td class="header">08:00 AM</td>
                    <td class="em"><a href="javascript:appt(0,1)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(0,2)">(a)</a></td>
                    <td class="ev"><a href="javascript:edit('r',110317447)">No Doctor</a></td>
                    <td class="em">0</td>
                    <td class="time">08:00 AM</td>
                  </tr>
                  <tr>
                    <td class="header">09:00 AM</td>
                    <td class="em"><a href="javascript:appt(6,1)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(6,2)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(6,3)">(a)</a> <a href="javascript:event(6,3)">(e)</a></td>
                    <td class="em">0</td>
                    <td class="time">09:00 AM</td>
                  </tr>
                  <tr>
                    <td class="header">10:10 AM</td>
                    <td class="a1"><a href="javascript:edit('a',1211270243)">Rivera, Alex (EP)</a></td>
                    <td class="em"><a href="javascript:appt(13,2)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(13,3)">(a)</a></td>
                    <td class="em">1</td>
                    <td class="time">10:10 AM</td>
                  </tr>
                  <tr>
                    <td class="header">10:20 AM</td>
                    <td class="a1"><a href="javascript:edit('a',1211270243)"></a></td>
                    <td class="em"><a href="javascript:appt(14,2)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(14,3)">(a)</a></td>
                    <td class="em">1</td>
                    <td class="time">10:20 AM</td>
                  </tr>
                  <tr>
                    <td class="header">10:30 AM</td>
                    <td class="a5"><a href="javascript:edit('a',1101071411)">Nair, Priya (NP)</a></td>
                    <td class="t0"><a href="javascript:appt(15,2)">(ck)</a></td>
                    <td class="em"><a href="javascript:appt(15,3)">(a)</a></td>
                    <td class="em">1</td>
                    <td class="time">10:30 AM</td>
                  </tr>
                  <tr>
                    <td class="header">10:40 AM</td>
                    <td class="a5"><a href="javascript:edit('a',1101071411)"></a></td>
                    <td class="em"><a href="javascript:appt(16,2)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(16,3)">(a)</a></td>
                    <td class="em">1</td>
                    <td class="time">10:40 AM</td>
                  </tr>
                  <tr>
                    <td class="header">11:20 AM</td>
                    <td class="t0"><a href="javascript:appt(20,1)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(20,2)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(20,3)">(a)</a></td>
                    <td class="em">0</td>
                    <td class="time">11:20 AM</td>
                  </tr>
                  <tr>
                    <td class="header">11:30 AM</td>
                    <td class="em"><a href="javascript:appt(21,1)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(21,2)">(a)</a></td>
                    <td class="em"><a href="javascript:appt(21,3)">(a)</a></td>
                    <td class="em">0</td>
                    <td class="time">11:30 AM</td>
                  </tr>
                </table>
                </div>
                <form id="detail-form" style="display:none">
                  <input type="hidden" name="patientName" id="df-pname" />
                  <input type="hidden" name="readOnly" value="false" />
                  <select name="appType"><option value="EP">EP</option><option value="NP">NP</option></select>
                  <input type="checkbox" name="confirmed" id="df-conf" />
                  <input type="text" name="birthDate" id="df-dob" />
                  <input type="text" name="guardianFirst" id="df-gf" />
                  <input type="text" name="guardianLast" id="df-gl" />
                  <input type="text" name="primaryPhone" id="df-phone" />
                  <input type="text" name="address" id="df-addr" />
                  <textarea name="reason" id="df-reason"></textarea>
                  <input type="text" name="primePolicy" id="df-policy" />
                  <input type="text" name="primaryMemberFirstName" id="df-subf" />
                  <input type="text" name="primaryMemberLastName" id="df-subl" />
                  <textarea name="notes" id="df-notes"></textarea>
                  <!-- Appointment-level Audit History table shares class schedule-table (no tr.fixed-header) -->
                  <table class="schedule-table update-appointment schedule-table-no-border">
                    <tr><td class="header">Last Update</td><td class="header">Notification Type</td><td class="header">User ID</td><td class="header">User Role</td></tr>
                    <tr><td>11/18/2026 04:13 PM</td><td>ADD-APP: 12/07/2026 10:10 AM</td><td>JAQUINO</td><td>OFFICE</td></tr>
                    <tr><td>12/07/2026 04:09 PM</td><td>CANCEL-APP: 12/07/2026 09:10 AM</td><td>PATIENT@</td><td>ONLINE</td></tr>
                  </table>
                  <input type="button" value="< back" onclick="backToGrid()" />
                  <input type="button" value="finished" />
                </form>
                <form id="event-form" style="display:none" onsubmit="saveEvent(); return false;">
                  <select name="eventList" id="ev-list">
                    <option value=""></option>
                    <option value="Other">Other...</option>
                  </select>
                  <input type="text" name="eventName" id="ev-name" />
                  <textarea name="notes" class="note-text-area" id="ev-notes"></textarea>
                  <input type="button" name="SUBMIT" value="< back" onclick="backFromEvent()" />
                  <input type="submit" value="save" />
                </form>
                <div id="saved-event-out"></div>
                <script>
                  function appt(r, c) {}
                  function event(r, c) {
                    document.getElementById('grid-wrap').style.display = 'none';
                    document.getElementById('event-form').style.display = 'block';
                  }
                  function saveEvent() {
                    const lst = document.getElementById('ev-list').value;
                    const nm = document.getElementById('ev-name').value;
                    const nt = document.getElementById('ev-notes').value;
                    document.getElementById('saved-event-out').innerText = lst + '|' + nm + '|' + nt;
                    backFromEvent();
                  }
                  function backFromEvent() {
                    document.getElementById('event-form').style.display = 'none';
                    document.getElementById('grid-wrap').style.display = 'block';
                  }
                  function edit(kind, id) {
                    if (kind !== 'a') return;
                    document.getElementById('grid-wrap').style.display = 'none';
                    document.getElementById('detail-form').style.display = 'block';
                    if (id === 1211270243) {
                      document.getElementById('df-pname').value = 'Rivera, Alex';
                      document.getElementById('df-conf').checked = true;
                      document.getElementById('df-dob').value = '1985-04-12';
                      document.getElementById('df-gf').value = '';
                      document.getElementById('df-gl').value = '';
                      document.getElementById('df-phone').value = '408-555-0101';
                      document.getElementById('df-addr').value = '100 Demo Ln';
                      document.getElementById('df-reason').value = '';
                      document.getElementById('df-policy').value = 'MEM-999001';
                      document.getElementById('df-subf').value = 'Alex';
                      document.getElementById('df-subl').value = 'Rivera';
                      document.getElementById('df-notes').value = '10/12/26 Mon NS';
                    } else {
                      document.getElementById('df-pname').value = 'Nair, Priya';
                      document.getElementById('df-conf').checked = false;
                      document.getElementById('df-dob').value = '2015-06-01';
                      document.getElementById('df-gf').value = 'Dev';
                      document.getElementById('df-gl').value = 'Nair';
                      document.getElementById('df-phone').value = '408-555-0101';
                      document.getElementById('df-addr').value = '100 Demo Ln';
                      document.getElementById('df-reason').value = 'no optos';
                      document.getElementById('df-policy').value = 'MEM-999001';
                      document.getElementById('df-subf').value = 'Alex';
                      document.getElementById('df-subl').value = 'Rivera';
                      document.getElementById('df-notes').value = '';
                    }
                  }
                  function backToGrid() {
                    document.getElementById('detail-form').style.display = 'none';
                    document.getElementById('grid-wrap').style.display = 'block';
                  }
                </script>
                </body></html>""",
                encoding="utf-8",
            )

            selectors = TabSelectors(
                start_url=page_uri,
                schedule_url=page_uri,
                confirmed_on_live_run=True,
                date_input_selector="input[name='appDate']",
                date_go_button_selector="table.filter-table input[name='button'][value='go']",
                grid_container_selector="table.schedule-table:has(tr.fixed-header)",
                detail_container_selector="table.top-edit-table, select[name='appType'], input[type='button'][value='< back']",
                detail_call_24h_checkbox_selector="input[name='confirmed']",
                detail_finished_button_selector="input[type='button'][value='finished']",
                detail_symptoms_selector="textarea[name='reason']",
                detail_patient_notes_selector="textarea[name='notes']",
                detail_dob_selector="input[name='birthDate']",
                detail_guardian_selector="input[name='guardianFirst']",
                detail_guardian_last_selector="input[name='guardianLast']",
                detail_phone_selector="input[name='primaryPhone']",
                detail_address_selector="input[name='address']",
                detail_insurance_subscriber_selector="input[name='primaryMemberFirstName']",
                detail_insurance_subscriber_last_selector="input[name='primaryMemberLastName']",
                detail_insurance_member_id_selector="input[name='primePolicy']",
                detail_audit_table_selector="table.schedule-table:not(:has(tr.fixed-header))",
                detail_back_to_grid_selector="input[type='button'][value='< back']",
                note_editor_event_list_selector="select[name='eventList']",
                note_editor_title_selector="input[name='eventName']",
                note_editor_body_selector="textarea.note-text-area[name='notes']",
                note_editor_save_selector="input[type='submit'][value='save']",
            )

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                backend = PlaywrightTabBackend(
                    page,
                    selectors=selectors,
                    grid_timeout_ms=5000,
                    sign_in_settle_timeout_ms=5000,
                )
                backend.open_and_sign_in()
                cells, details, _, _ = backend.read_day_grid(date(2026, 12, 7), include_details=True)

                # Test Audit History table parser on Update Appointment screen
                page.locator('a[href="javascript:edit(\'a\',1211270243)"]').first.click()
                audit_rows = backend._read_current_page_audit_table("Rivera, Alex", date(2026, 12, 7), "9:10 AM")
                page.locator("input[type='button'][value='< back']").first.click()

                # Test real Struts Notes-column (e) write at 9:00 AM matching 09:00 AM row
                wrote_note = backend.add_notes_column_note(
                    date(2026, 12, 7),
                    "9:00 AM",
                    "9:10AM Rivera, Alex cancel @ 4:09PM",
                    "9:10AM Rivera, Alex cancel @ 4:09PM",
                )
                saved_event_text = page.locator("#saved-event-out").inner_text().strip()
                backend.close()

            self.assertTrue(wrote_note)
            self.assertEqual(
                saved_event_text,
                "Other|9:10AM Rivera, Alex cancel @ 4:09PM|9:10AM Rivera, Alex cancel @ 4:09PM",
            )
            self.assertEqual(len(audit_rows), 2)
            self.assertEqual(audit_rows[1].action, "cancel")
            self.assertEqual(audit_rows[1].user_id, "PATIENT@")
            self.assertEqual(audit_rows[1].role, "ONLINE")

            from work_schedule.classifier import build_day_schedule

            day_res = build_day_schedule(date(2026, 12, 7), cells, details)
            self.assertEqual(day_res.status, "ok")
            self.assertEqual(len(day_res.appointments), 2)  # Multi-row deduped!
            self.assertEqual(day_res.appointments[0].status, "confirmed")
            self.assertEqual(day_res.appointments[0].end_time, "10:30 AM")
            self.assertEqual(day_res.appointments[1].status, "online_unconfirmed")
            self.assertEqual(day_res.open_blue_slots, ["11:20 AM"])
            self.assertEqual(len(day_res.one_time_blocks), 0)  # Recurring No Doctor excluded
            self.assertEqual(len(day_res.related), 1)
            self.assertEqual(day_res.related[0].matched_on, "shared phone, address, and insurance")
            self.assertTrue(any("10/12/26 Mon NS" in n for n in day_res.notes))
            self.assertTrue(any("guardian Dev Nair" in n for n in day_res.notes))
            self.assertTrue(any("no optos" in n for n in day_res.notes))


class TestWorkScheduleCliPersistence(unittest.TestCase):
    def test_cli_defaults_to_absolute_persistent_profile(self) -> None:
        import check_work_schedule

        args = check_work_schedule.build_arg_parser().parse_args([])
        prof = Path(args.profile_dir)
        self.assertTrue(prof.is_absolute())
        self.assertEqual(prof, check_work_schedule.DEFAULT_PROFILE_DIR)
        self.assertEqual(prof.parts[-2:], ("browser_state", "tab_profile"))
        self.assertFalse(args.fresh_session)


if __name__ == "__main__":
    unittest.main()
