"""Local Playwright DOM integration tests aligned with confirmed Struts TAB DOM (§0, §1.1, §3.2, §3.4)."""

from __future__ import annotations

import unittest
from playwright.sync_api import sync_playwright

from tab_notes.models import TabNoteInput, VerificationRecord
from tab_notes.runner import PlaywrightTabBackend, TabNotesBatchRunner
from tab_notes.selectors import TabSelectors


MOCK_TAB_HTML = """<!doctype html>
<html>
<head>
  <style>
    .notes-slot { min-height: 20px; border: 1px solid #ccc; }
  </style>
</head>
<body>
  <div id="account-banner">Doc, Eye | SJDOC | TG9669</div>
  <a class="body-text" href="#home" onclick="closeAll()">Home</a>

  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="2026-12-01" />
    <input type="button" value="go" />
    <div id="exam-col">
      <div class="appt-block" data-patient="Reyes, Jordan" onclick="openForm('Reyes, Jordan')">
        10:10 AM Reyes, Jordan (NP)
      </div>
      <div class="appt-block" data-patient="Buggy, Save" onclick="openForm('Buggy, Save')">
        10:30 AM Buggy, Save (EP)
      </div>
    </div>
    <div id="mid-check-col"></div>
    <div id="notes-col">
      <div class="notes-slot" data-notes-time="10:10 AM" onclick="openNotesModal(this)"></div>
      <div class="notes-slot" data-notes-time="10:20 AM" onclick="openNotesModal(this)"></div>
      <div class="notes-slot" data-notes-time="10:30 AM" onclick="openNotesModal(this)">OTHER PATIENT NOTE</div>
      <div class="notes-slot" data-notes-time="10:40 AM" onclick="openNotesModal(this)"></div>
    </div>
  </form>

  <form name="scheduleForm" action="/totalrecall/action/appt/edit" style="display:none;">
    <table>
      <tr><td>Status:</td><td>Confirmed</td></tr>
      <tr>
        <td><span>Intake Forms</span> <span>Completed</span></td>
        <td>
          <a href="/totalrecall/action/difedit">Complete Form</a>
          <span onclick="window.__difEmail = true">[Send Email Reminder]</span>
          <span onclick="window.__difText = true">[Send Text Reminder]</span>
        </td>
      </tr>
    </table>
    <input type="text" name="primeInsName" value="EyeMed" />
    <input type="text" name="primePolicy" value="55500112233" />
    <input type="text" name="primeGroup" value="" />
    <input type="text" name="primaryMemberSSN" value="" />
    <textarea name="reason"></textarea>
    <textarea name="notes"></textarea>

    <input type="radio" name="insStatus" value="" />
    <input type="radio" name="insStatus" value="PENDING" />
    <input type="radio" name="insStatus" value="APPROVE" />
    <input type="radio" name="insStatus" value="DECLINE" />

    <select name="cashPatient">
      <option value=""></option>
      <option value="0">Yes</option>
      <option value="1">No</option>
    </select>

    <select name="smsOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <input type="text" name="smsNumber" value="" />
    <input type="text" name="primaryPhone" value="555-010-1122" />
    <select name="twoWayOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <select name="mailOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <input type="text" name="address" value="100 Fake St" />

    <table class="schedule-table update-appointment schedule-table-no-border">
      <tr><th>Last Update</th><th>Notification Type</th><th>User ID</th><th>User Role</th></tr>
      <tr><td>12/01/26 09:00 AM</td><td>Created</td><td>STAFF</td><td>OFFICE</td></tr>
    </table>

    <input type="button" name="button" class="button primary-button" value="< back" onclick="saveAndClose()" />
    <input type="button" name="button" class="button primary-button" value="finished" onclick="saveAndClose()" />
  </form>

  <form name="EventForm" action="/totalrecall/action/EditEvent" style="display:none;" onsubmit="saveNotesModal(); return false;">
    <select name="eventList" onchange="onEventListChange()">
      <option value=""></option>
      <option value="Break">Break</option>
      <option value="Other...">Other...</option>
    </select>
    <input type="text" name="eventName" maxlength="50" style="display:none;" />
    <textarea name="notes" class="note-text-area"></textarea>
    <input type="submit" class="button primary-button" value="save" />
    <input type="button" name="SUBMIT" class="text-link" value="< back" onclick="closeAll()" />
  </form>

  <script>
    window.__clickedA = false;
    window.__db = {
      'Reyes, Jordan': { symptoms: '', patientNotes: '', insStatus: '', willUse: '', textPref: '', mail: '', addr: '100 Fake St', buggy: false },
      'Buggy, Save': { symptoms: 'old note', patientNotes: 'old note', insStatus: '', willUse: '', textPref: 'Yes', mail: 'Yes', addr: '200 Fake St', buggy: true }
    };
    window.__current = null;
    window.__activeSlot = null;
    window.__difEmail = false;
    window.__difText = false;

    function apptForm() {
      return document.querySelector("form[name='scheduleForm'][action*='appt/edit']");
    }
    function eventForm() {
      return document.querySelector("form[name='EventForm']");
    }
    function closeAll() {
      apptForm().style.display = 'none';
      eventForm().style.display = 'none';
    }
    function openForm(name) {
      window.__current = name;
      const f = apptForm();
      const d = window.__db[name];
      f.querySelector("textarea[name='reason']").value = d.symptoms;
      f.querySelector("textarea[name='notes']").value = d.patientNotes;
      f.querySelectorAll("input[name='insStatus']").forEach(r => { r.checked = (r.value === d.insStatus); });
      f.querySelector("select[name='cashPatient']").value = d.willUse;
      f.querySelector("select[name='smsOpt']").value = d.textPref;
      f.querySelector("select[name='mailOpt']").value = d.mail;
      f.querySelector("input[name='address']").value = d.addr;
      f.style.display = 'block';
    }
    function saveAndClose() {
      const f = apptForm();
      const d = window.__db[window.__current];
      if (d.buggy) {
        // §3.2 bug: clicking save/back does nothing and does not persist!
        return;
      }
      d.symptoms = f.querySelector("textarea[name='reason']").value;
      d.patientNotes = f.querySelector("textarea[name='notes']").value;
      const checked = f.querySelector("input[name='insStatus']:checked");
      d.insStatus = checked ? checked.value : '';
      d.willUse = f.querySelector("select[name='cashPatient']").value;
      d.textPref = f.querySelector("select[name='smsOpt']").value;
      d.mail = f.querySelector("select[name='mailOpt']").value;
      d.addr = f.querySelector("input[name='address']").value;
      f.style.display = 'none';
    }
    function onEventListChange() {
      const ef = eventForm();
      const sel = ef.querySelector("select[name='eventList']").value;
      const titleInput = ef.querySelector("input[name='eventName']");
      titleInput.style.display = (sel === 'Other...') ? 'inline-block' : 'none';
    }
    function openNotesModal(slotEl) {
      window.__activeSlot = slotEl;
      const ef = eventForm();
      const existing = slotEl.innerText.trim();
      ef.querySelector("select[name='eventList']").value = existing ? 'Other...' : '';
      const titleInput = ef.querySelector("input[name='eventName']");
      titleInput.style.display = existing ? 'inline-block' : 'none';
      titleInput.value = existing;
      ef.querySelector("textarea[name='notes']").value = '';
      ef.style.display = 'block';
    }
    function saveNotesModal() {
      const ef = eventForm();
      window.__activeSlot.innerText = ef.querySelector("input[name='eventName']").value;
      window.__activeSlot.dataset.notesBody = ef.querySelector("textarea[name='notes']").value;
      ef.style.display = 'none';
    }
  </script>
</body>
</html>
"""


MOCK_STRUTS_GRID_HTML = r"""<!doctype html>
<html>
<body>
  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="2026-12-01" />
    <input type="button" value="go" />
    <table class="select-list-table">
      <tr>
        <td>
          <table>
            <tr>
              <td class="header body-text">Time</td>
              <td class="header body-text">Exam</td>
              <td class="header body-text">Check</td>
              <td class="header body-text">N. Notes</td>
              <td class="header body-text time">Next EE</td>
              <td class="header body-text time-header">Time</td>
            </tr>
            <tr>
              <td class="time">10:10 AM</td>
              <td class="ev" rowspan="2"><a href="#appt1" onclick="openForm('Reyes, Jordan'); return false;">Jordan Reyes NP EEX</a></td>
              <td class="em"><a href="#ck1">(ck)</a> <a href="#e0">(e)</a></td>
              <td class="em"><a href="#a1" onclick="window.__clickedA = true; return false;">(a)</a> <a href="#e1" onclick="openNotesModal(this.parentElement); return false;">(e)</a></td>
              <td class="em"></td>
              <td class="time">10:10 AM</td>
            </tr>
            <tr>
              <td class="time">10:20 AM</td>
              <td class="em"><a href="#a2" onclick="window.__clickedA = true; return false;">(a)</a> <a href="#e2a">(e)</a></td>
              <td class="em"><a href="#a2n" onclick="window.__clickedA = true; return false;">(a)</a> <a href="#e2" onclick="openNotesModal(this.parentElement); return false;">(e)</a></td>
              <td class="em"></td>
              <td class="time">10:20 AM</td>
            </tr>
            <tr>
              <td class="time">10:30 AM</td>
              <td class="ev"><a href="#appt2" onclick="openForm('Nair, Priya'); return false;">Priya Nair EP EEX</a></td>
              <td class="em"></td>
              <td class="ev"><a href="#e3" onclick="openNotesModal(this.parentElement); return false;">OTHER PATIENT NOTE</a></td>
              <td class="em"></td>
              <td class="time">10:30 AM</td>
            </tr>
            <tr>
              <td class="time">10:40 AM</td>
              <td class="em"></td>
              <td class="em"></td>
              <td class="em"><a href="#a4" onclick="window.__clickedA = true; return false;">(a)</a> <a href="#e4" onclick="openNotesModal(this.parentElement); return false;">(e)</a></td>
              <td class="em"></td>
              <td class="time">10:40 AM</td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </form>

  <form name="scheduleForm" action="/totalrecall/action/appt/edit" style="display:none;">
    <table>
      <tr><td>Status:</td><td>Confirmed</td></tr>
      <tr>
        <td><span>Intake Forms</span> <span>Incomplete</span></td>
        <td><a href="/totalrecall/action/difedit">Complete Form</a></td>
      </tr>
    </table>
    <input type="text" name="primeInsName" value="EyeMed" />
    <input type="text" name="primePolicy" value="55500112233" />
    <input type="text" name="primeGroup" value="" />
    <input type="text" name="primaryMemberSSN" value="" />
    <textarea name="reason"></textarea>
    <textarea name="notes"></textarea>
    <input type="radio" name="insStatus" value="" />
    <input type="radio" name="insStatus" value="PENDING" />
    <input type="radio" name="insStatus" value="APPROVE" />
    <input type="radio" name="insStatus" value="DECLINE" />
    <select name="cashPatient">
      <option value=""></option>
      <option value="0">Yes</option>
      <option value="1">No</option>
    </select>
    <select name="smsOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <input type="text" name="smsNumber" value="" />
    <input type="text" name="primaryPhone" value="555-010-1122" />
    <select name="twoWayOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <select name="mailOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <input type="text" name="address" value="100 Fake St" />
    <table class="schedule-table update-appointment schedule-table-no-border">
      <tr><th>Last Update</th><th>Notification Type</th><th>User ID</th><th>User Role</th></tr>
    </table>
    <input type="button" class="button primary-button" value="< back" onclick="saveAndClose()" />
    <input type="button" class="button primary-button" value="finished" onclick="saveAndClose()" />
  </form>

  <form name="EventForm" action="/totalrecall/action/EditEvent" style="display:none;" onsubmit="saveNotesModal(); return false;">
    <select name="eventList" onchange="onEventListChange()">
      <option value=""></option>
      <option value="Other...">Other...</option>
    </select>
    <input type="text" name="eventName" maxlength="50" style="display:none;" />
    <textarea name="notes" class="note-text-area"></textarea>
    <input type="submit" class="button primary-button" value="save" />
    <input type="button" name="SUBMIT" class="text-link" value="< back" onclick="closeAll()" />
  </form>

  <script>
    window.__clickedA = false;
    window.__db = {
      'Reyes, Jordan': { symptoms: '', patientNotes: '', insStatus: '', willUse: '', textPref: 'Yes', mail: 'Yes' },
      'Nair, Priya': { symptoms: '', patientNotes: '', insStatus: '', willUse: '', textPref: 'Yes', mail: 'Yes' }
    };
    window.__current = null;
    window.__activeSlot = null;

    function apptForm() {
      return document.querySelector("form[name='scheduleForm'][action*='appt/edit']");
    }
    function eventForm() {
      return document.querySelector("form[name='EventForm']");
    }
    function closeAll() {
      apptForm().style.display = 'none';
      eventForm().style.display = 'none';
    }
    function openForm(name) {
      window.__current = name;
      const f = apptForm();
      const d = window.__db[name];
      f.querySelector("textarea[name='reason']").value = d.symptoms;
      f.querySelector("textarea[name='notes']").value = d.patientNotes;
      f.querySelectorAll("input[name='insStatus']").forEach(r => { r.checked = (r.value === d.insStatus); });
      f.querySelector("select[name='cashPatient']").value = d.willUse;
      f.querySelector("select[name='smsOpt']").value = d.textPref;
      f.querySelector("select[name='mailOpt']").value = d.mail;
      f.style.display = 'block';
    }
    function saveAndClose() {
      const f = apptForm();
      const d = window.__db[window.__current];
      d.symptoms = f.querySelector("textarea[name='reason']").value;
      d.patientNotes = f.querySelector("textarea[name='notes']").value;
      const checked = f.querySelector("input[name='insStatus']:checked");
      d.insStatus = checked ? checked.value : '';
      d.willUse = f.querySelector("select[name='cashPatient']").value;
      f.style.display = 'none';
    }
    function onEventListChange() {
      const ef = eventForm();
      const sel = ef.querySelector("select[name='eventList']").value;
      const titleInput = ef.querySelector("input[name='eventName']");
      titleInput.style.display = (sel === 'Other...') ? 'inline-block' : 'none';
    }
    function openNotesModal(slotTd) {
      window.__activeSlot = slotTd;
      const ef = eventForm();
      const raw = slotTd.innerText.trim();
      const cleaned = raw.replace(/\((?:a|e|ck)\)/gi, '').trim();
      const existing = cleaned;
      ef.querySelector("select[name='eventList']").value = existing ? 'Other...' : '';
      const titleInput = ef.querySelector("input[name='eventName']");
      titleInput.style.display = existing ? 'inline-block' : 'none';
      titleInput.value = existing;
      ef.querySelector("textarea[name='notes']").value = '';
      ef.style.display = 'block';
    }
    function saveNotesModal() {
      const ef = eventForm();
      const val = ef.querySelector("input[name='eventName']").value;
      window.__activeSlot.innerHTML = '<a href="#saved" onclick="openNotesModal(this.parentElement); return false;">' + val + '</a>';
      window.__activeSlot.className = 'ev';
      ef.style.display = 'none';
    }
  </script>
</body>
</html>
"""


def _mock_selectors(*, grid_mode: bool = False, confirmed: bool = True) -> TabSelectors:
    return TabSelectors(
        start_url="",
        confirmed_on_live_run=confirmed,
        account_banner_selector="" if grid_mode else "#account-banner",
        home_logo_selector="a.body-text:has-text('Home')",
        schedule_container_selector="form[name='scheduleForm'][action*='schedulelist']",
        date_input_selector="input[name='appDate']",
        date_go_button_selector="input[type='button'][value='go']",
        exam_column_selector="" if grid_mode else "#exam-col",
        middle_check_column_selector="" if grid_mode else "#mid-check-col",
        notes_column_selector="" if grid_mode else "#notes-col",
        appointment_block_selector="" if grid_mode else "#exam-col .appt-block",
        notes_slot_selector_template="" if grid_mode else "#notes-col .notes-slot[data-notes-time='{time}']",
        notes_all_slots_selector="" if grid_mode else "#notes-col .notes-slot",
    )


class TestPlaywrightTabDOM(unittest.TestCase):
    def test_normal_write_readback_and_form_save_bug_fallback_and_slot_collision(self) -> None:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(MOCK_TAB_HTML)
                backend = PlaywrightTabBackend(
                    page,
                    selectors=_mock_selectors(grid_mode=False),
                    expected_name="Doc, Eye",
                    expected_user_id="SJDOC",
                    expected_office="TG9669",
                )
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)

                p1 = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-01",
                    appointment_time="10:10 AM",
                    exam_type="NP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                        notes_column_note="JR EM 10. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )
                p2 = TabNoteInput(
                    patient="Buggy, Save",
                    dob="1980-01-01",
                    appointment_date="2026-12-01",
                    appointment_time="10:30 AM",
                    exam_type="EP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E20. CLE 40/90%. F150. SV20. CLS150. ID 55500999991. -D",
                        notes_column_note="SB EM 20. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )

                results = runner.run_batch([p1, p2])

                # Patient 1: normal save + radio APPROVE + cashPatient='0' read back as 'Yes' + DIF span clicks + trailing space
                r1 = results[0]
                self.assertEqual(r1.status, "done")
                self.assertTrue(r1.read_back_verified)
                self.assertTrue(r1.actions.symptoms_written)
                self.assertTrue(r1.actions.patient_notes_written)
                self.assertTrue(r1.actions.notes_column_written)
                self.assertTrue(r1.actions.dif_sent.email)
                self.assertTrue(r1.actions.dif_sent.text)
                self.assertTrue(page.evaluate("window.__difEmail"))
                self.assertTrue(page.evaluate("window.__difText"))
                self.assertEqual(r1.notes_column_after, "[DIF] JR EM 10. CLE 40/90%. -A")
                self.assertEqual(
                    page.locator("#notes-col .notes-slot[data-notes-time='10:10 AM']").get_attribute("data-notes-body"),
                    "",
                )
                self.assertEqual(page.evaluate("window.__db['Reyes, Jordan'].insStatus"), "APPROVE")
                self.assertEqual(page.evaluate("window.__db['Reyes, Jordan'].willUse"), "0")
                self.assertEqual(page.evaluate("window.__db['Reyes, Jordan'].addr"), "100 Fake St ")
                # Confirm read_patient_state returns label "Yes", not raw option value "0"
                state_after = backend.read_patient_state(p1)
                self.assertEqual(state_after.will_use_insurance, "Yes")

                # Patient 2: §3.2 form-save bug -> fallback to Notes column bottom textarea, AND §3.4 10:30 AM slot occupied -> wrote to 10:40 AM!
                r2 = results[1]
                self.assertEqual(r2.status, "save_fallback")
                self.assertEqual(r2.actions.save_fallback, "notes_column")
                self.assertTrue(r2.read_back_verified)
                self.assertEqual(r2.notes_column_after, "[DIF] SB EM 20. CLE 40/90%. -A")
                self.assertEqual(
                    page.locator("#notes-col .notes-slot[data-notes-time='10:30 AM']").inner_text().strip(),
                    "OTHER PATIENT NOTE",
                )
                self.assertEqual(
                    page.locator("#notes-col .notes-slot[data-notes-time='10:40 AM']").inner_text().strip(),
                    "[DIF] SB EM 20. CLE 40/90%. -A",
                )
                self.assertEqual(
                    page.locator("#notes-col .notes-slot[data-notes-time='10:40 AM']").get_attribute("data-notes-body"),
                    "12/01/26 EM E20. CLE 40/90%. F150. SV20. CLS150. ID 55500999991. -A\nold note",
                )
            finally:
                browser.close()

    def test_struts_schedule_table_grid_navigation(self) -> None:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(MOCK_STRUTS_GRID_HTML)
                backend = PlaywrightTabBackend(
                    page,
                    selectors=_mock_selectors(grid_mode=True),
                )
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)

                p1 = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-03",
                    appointment_time="10:10 AM",
                    exam_type="NP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                        notes_column_note="JR EM 10. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )
                p2 = TabNoteInput(
                    patient="Nair, Priya",
                    dob="1975-09-03",
                    appointment_date="2026-12-03",
                    appointment_time="10:30 AM",
                    exam_type="EP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E0. CLE 40/90%. F200. SV0. CLS150. ID 55500112244. -D",
                        notes_column_note="PN EM 0. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )

                results = runner.run_batch([p1, p2])

                # Verify ISO date 2026-12-03 formatted to MM/DD/YYYY in appDate input
                self.assertEqual(page.locator("input[name='appDate']").input_value(), "12/03/2026")
                # Verify (a) link was NEVER clicked
                self.assertFalse(page.evaluate("window.__clickedA"))

                # Patient 1: written in N. Notes row 10:10 AM via (e) link and read back cleanly
                self.assertEqual(results[0].status, "done")
                self.assertTrue(results[0].read_back_verified)
                self.assertEqual(results[0].notes_column_after, "JR EM 10. CLE 40/90%. -A")
                self.assertEqual(backend.read_notes_column("10:10 AM"), "JR EM 10. CLE 40/90%. -A")

                # Also verify rowspan=2 visual-column lookup at 10:20 AM N. Notes (cell index 2 in DOM, visual col 3)
                ok_1020, rb_1020 = backend.write_notes_column(p1, "JR 1020 TEST", "10:20 AM")
                self.assertTrue(ok_1020)
                self.assertEqual(rb_1020, "JR 1020 TEST")
                self.assertEqual(backend.read_notes_column("10:20 AM"), "JR 1020 TEST")
                self.assertFalse(page.evaluate("window.__clickedA"))

                # Patient 2: 10:30 AM N. Notes occupied by OTHER PATIENT NOTE -> §3.4 fallback wrote to 10:40 AM!
                self.assertEqual(results[1].status, "done")
                self.assertTrue(results[1].read_back_verified)
                self.assertEqual(results[1].notes_column_after, "PN EM 0. CLE 40/90%. -A")
                self.assertEqual(backend.read_notes_column("10:30 AM"), "OTHER PATIENT NOTE")
                self.assertEqual(backend.read_notes_column("10:40 AM"), "PN EM 0. CLE 40/90%. -A")
            finally:
                browser.close()

    def test_supervised_pause_before_save_with_unconfirmed_selectors(self) -> None:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(MOCK_STRUTS_GRID_HTML)
                pause_messages: list[str] = []
                backend = PlaywrightTabBackend(
                    page,
                    selectors=_mock_selectors(grid_mode=True, confirmed=False),
                    pause_callback=pause_messages.append,
                    supervised_pause_before_save=True,
                    allow_unconfirmed_supervised=True,
                )
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)

                p1 = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-01",
                    appointment_time="10:10 AM",
                    exam_type="NP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                        notes_column_note="JR EM 10. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )

                results = runner.run_batch([p1])
                self.assertEqual(results[0].status, "done")
                self.assertTrue(results[0].read_back_verified)
                self.assertTrue(any("pre-save Update Appointment" in m for m in pause_messages))
                self.assertTrue(any("pre-save Notes column" in m for m in pause_messages))
            finally:
                browser.close()

    def test_missing_patient_returns_needs_review_without_notes_column_write(self) -> None:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(MOCK_STRUTS_GRID_HTML)
                backend = PlaywrightTabBackend(
                    page,
                    selectors=_mock_selectors(grid_mode=True, confirmed=True),
                )
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)

                missing = TabNoteInput(
                    patient="Ghost, Nobody",
                    dob="1990-01-01",
                    appointment_date="2026-12-03",
                    appointment_time="10:10 AM",
                    exam_type="NP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112299. -D",
                        notes_column_note="NG EM 10. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )

                results = runner.run_batch([missing])
                self.assertEqual(results[0].status, "needs_review")
                self.assertFalse(results[0].actions.notes_column_written)
                self.assertIsNone(backend.read_notes_column("10:10 AM"))
                self.assertFalse(page.locator("form[name='EventForm']").first.is_visible())
            finally:
                browser.close()

    def test_navigate_to_date_uses_next_button_and_banner_date(self) -> None:
        html = """<!doctype html>
<html>
<body>
  <div id="banner">Wednesday | December 2, 2026</div>
  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="12/02/2026" />
    <input type="button" name="prev" value="<" />
    <input type="button" name="next" value=">" onclick="stepNext()" />
    <input type="text" name="endDate" value="" />
    <input type="button" value="go" onclick="window.__goClicked = true" />
  </form>
  <script>
    window.__goClicked = false;
    window.__nextClicks = 0;
    function stepNext() {
      window.__nextClicks += 1;
      // Top-right banner stays static today's date in TAB; appDate updates to the loaded schedule date
      document.querySelector("input[name='appDate']").value = '12/03/2026';
    }
  </script>
</body>
</html>"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(html)
                backend = PlaywrightTabBackend(
                    page,
                    selectors=_mock_selectors(grid_mode=True, confirmed=True),
                )
                backend.navigate_to_date("2026-12-03")
                self.assertFalse(page.evaluate("window.__goClicked"))
                self.assertEqual(page.evaluate("window.__nextClicks"), 1)
                self.assertEqual(page.locator("input[name='appDate']").input_value(), "12/03/2026")
            finally:
                browser.close()

    def test_dif_clicks_run_before_form_edits_even_when_dif_closes_form(self) -> None:
        html = """<!doctype html>
<html>
<head><style>.notes-slot { min-height: 20px; border: 1px solid #ccc; }</style></head>
<body>
  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="12/01/2026" />
    <div id="exam-col">
      <div class="appt-block" onclick="openForm()">10:10 AM Reyes, Jordan (NP)</div>
    </div>
    <div id="notes-col">
      <div class="notes-slot" data-notes-time="10:10 AM" onclick="openNotes(this)"></div>
    </div>
  </form>
  <form name="scheduleForm" action="/totalrecall/action/appt/edit" style="display:none;">
    <table>
      <tr><td>Status:</td><td>Active</td></tr>
      <tr>
        <td><span>Intake Forms</span> <span>Incomplete</span></td>
        <td><a class="text-underline-link" onclick="sendDifEmail()">Send Email Reminder</a></td>
      </tr>
    </table>
    <textarea name="reason"></textarea>
    <textarea name="notes"></textarea>
    <input type="radio" name="insStatus" value="APPROVE" />
    <select name="cashPatient"><option value=""></option><option value="0">Yes</option></select>
    <select name="smsOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <input type="text" name="smsNumber" value="" />
    <input type="text" name="primaryPhone" value="555-010-1122" />
    <select name="twoWayOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <select name="mailOpt"><option value=""></option><option value="Yes">Yes</option></select>
    <input type="text" name="address" value="100 Fake St" />
    <input type="button" value="< back" onclick="closeForm()" />
    <input type="button" value="finished" onclick="saveForm()" />
  </form>
  <form name="EventForm" action="/totalrecall/action/EditEvent" style="display:none;" onsubmit="saveNotes(); return false;">
    <select name="eventList"><option value=""></option><option value="Other...">Other...</option></select>
    <input type="text" name="eventName" maxlength="50" />
    <textarea name="notes"></textarea>
    <input type="submit" value="save" />
  </form>
  <script>
    window.__log = [];
    window.__db = { reason: '', notes: '', insStatus: '', cashPatient: '' };
    window.__activeSlot = null;
    function apptForm() { return document.querySelector("form[name='scheduleForm'][action*='appt/edit']"); }
    function openForm() {
      const f = apptForm();
      f.querySelector("textarea[name='reason']").value = window.__db.reason;
      f.querySelector("textarea[name='notes']").value = window.__db.notes;
      f.style.display = 'block';
    }
    function closeForm() { apptForm().style.display = 'none'; }
    function sendDifEmail() {
      window.__log.push('dif_email:' + apptForm().querySelector("textarea[name='reason']").value);
      // Simulate TAB sendEmail returning to schedule (closing form)
      apptForm().style.display = 'none';
    }
    function saveForm() {
      const f = apptForm();
      window.__log.push('finished');
      window.__db.reason = f.querySelector("textarea[name='reason']").value;
      window.__db.notes = f.querySelector("textarea[name='notes']").value;
      f.style.display = 'none';
    }
    function openNotes(el) {
      window.__activeSlot = el;
      document.querySelector("form[name='EventForm']").style.display = 'block';
    }
    function saveNotes() {
      const ef = document.querySelector("form[name='EventForm']");
      window.__activeSlot.innerText = ef.querySelector("input[name='eventName']").value;
      ef.style.display = 'none';
    }
  </script>
</body>
</html>"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(html)
                sel = _mock_selectors(confirmed=True)
                sel.dif_send_text_selector = ""
                backend = PlaywrightTabBackend(page, selectors=sel)
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)
                p = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-01",
                    appointment_time="10:10 AM",
                    exam_type="NP",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                        notes_column_note="JR EM 10. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )
                out = runner.run_batch([p])[0]
                self.assertEqual(out.status, "done")
                self.assertTrue(out.read_back_verified)
                self.assertTrue(out.actions.dif_sent.email)
                # DIF must have been clicked when reason was still empty, BEFORE finished
                self.assertEqual(page.evaluate("window.__log"), ["dif_email:", "finished"])
            finally:
                browser.close()

    def test_locked_notes_slot_retries_twice_then_adjacent_slot_below(self) -> None:
        html = """<!doctype html>
<html>
<head><style>.notes-slot { min-height: 20px; border: 1px solid #ccc; }</style></head>
<body>
  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="12/01/2026" />
    <div id="notes-col">
      <div class="notes-slot" data-notes-time="10:10 AM" onclick="openSlot(this)"></div>
      <div class="notes-slot" data-notes-time="10:20 AM" onclick="openSlot(this)"></div>
    </div>
  </form>
  <form name="EventForm" action="/totalrecall/action/EditEvent" style="display:none;" onsubmit="saveSlot(); return false;">
    <select name="eventList"><option value=""></option><option value="Other...">Other...</option></select>
    <input type="text" name="eventName" maxlength="50" />
    <textarea name="notes"></textarea>
    <input type="submit" value="save" />
    <input type="button" value="< back" onclick="document.querySelector(\"form[name='EventForm']\").style.display='none'" />
  </form>
  <script>
    window.__saveTries = [];
    window.__activeSlot = null;
    function openSlot(el) {
      window.__activeSlot = el;
      document.querySelector("form[name='EventForm']").style.display = 'block';
    }
    function saveSlot() {
      const t = window.__activeSlot.getAttribute('data-notes-time');
      window.__saveTries.push(t);
      if (t === '10:10 AM') {
        // Locked slot: EventForm stays visible and does not persist
        return;
      }
      window.__activeSlot.innerText = document.querySelector("form[name='EventForm'] input[name='eventName']").value;
      document.querySelector("form[name='EventForm']").style.display = 'none';
    }
  </script>
</body>
</html>"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(html)
                backend = PlaywrightTabBackend(page, selectors=_mock_selectors(confirmed=True))
                p = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-01",
                    appointment_time="10:10 AM",
                    exam_type="EP",
                )
                ok, rb = backend.write_notes_column(p, "JR EM 10.", "10:10 AM")
                self.assertTrue(ok)
                self.assertEqual(rb, "JR EM 10.")
                self.assertEqual(page.evaluate("window.__saveTries"), ["10:10 AM", "10:10 AM", "10:20 AM"])
            finally:
                browser.close()

    def test_duplicate_notes_cleanup_and_middle_column_migration(self) -> None:
        html = """<!doctype html>
<html>
<head><style>.notes-slot { min-height: 20px; border: 1px solid #ccc; }</style></head>
<body>
  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="12/01/2026" />
    <div id="exam-col">
      <div class="appt-block" onclick="openForm()">10:10 AM Reyes, Jordan (EP)</div>
    </div>
    <div id="mid-check-col">JR VSP 15.</div>
    <div id="notes-col">
      <div class="notes-slot" data-notes-time="10:10 AM" onclick="openSlot(this)"></div>
      <div class="notes-slot" data-notes-time="11:00 AM" onclick="openSlot(this)">JR EM 10. old</div>
    </div>
  </form>
  <form name="scheduleForm" action="/totalrecall/action/appt/edit" style="display:none;">
    <table>
      <tr><td>Status:</td><td>Confirmed</td></tr>
      <tr><td><span>Intake Forms</span> <span>Incomplete</span></td><td></td></tr>
    </table>
    <input type="text" name="primeInsName" value="VSP" />
    <input type="text" name="primePolicy" value="123456" />
    <textarea name="reason"></textarea>
    <textarea name="notes"></textarea>
    <input type="button" value="< back" onclick="closeForm()" />
    <input type="button" value="finished" onclick="saveForm()" />
  </form>
  <form name="EventForm" action="/totalrecall/action/EditEvent" style="display:none;" onsubmit="saveSlot(); return false;">
    <select name="eventList"><option value="Other...">Other...</option></select>
    <input type="text" name="eventName" maxlength="50" />
    <textarea name="notes"></textarea>
    <input type="submit" value="save" />
  </form>
  <script>
    window.__db = { reason: '', notes: '' };
    window.__activeSlot = null;
    function apptForm() { return document.querySelector("form[name='scheduleForm'][action*='appt/edit']"); }
    function openForm() {
      const f = apptForm();
      f.querySelector("textarea[name='reason']").value = window.__db.reason;
      f.querySelector("textarea[name='notes']").value = window.__db.notes;
      f.style.display = 'block';
    }
    function closeForm() { apptForm().style.display = 'none'; }
    function saveForm() {
      const f = apptForm();
      window.__db.reason = f.querySelector("textarea[name='reason']").value;
      window.__db.notes = f.querySelector("textarea[name='notes']").value;
      f.style.display = 'none';
    }
    function openSlot(el) {
      window.__activeSlot = el;
      const ef = document.querySelector("form[name='EventForm']");
      ef.querySelector("input[name='eventName']").value = el.innerText.trim();
      ef.style.display = 'block';
    }
    function saveSlot() {
      const ef = document.querySelector("form[name='EventForm']");
      window.__activeSlot.innerText = ef.querySelector("input[name='eventName']").value;
      ef.style.display = 'none';
    }
  </script>
</body>
</html>"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(html)
                backend = PlaywrightTabBackend(page, selectors=_mock_selectors(confirmed=True))
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)
                p = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-01",
                    appointment_time="10:10 AM",
                    exam_type="EP",
                    verification=VerificationRecord(
                        status="not_found",
                        carrier="VSP",
                        appointment_note="12/01/26 VSP not found. EM not found. -D",
                        notes_column_note=None,
                    ),
                )
                out = runner.run_batch([p])[0]
                self.assertEqual(out.status, "done")
                # Stray middle-column note migrated into 10:10 AM N. Notes
                self.assertEqual(out.notes_column_after, "JR VSP 15.")
                # Duplicate N. Notes entry at 11:00 AM marked Delete note
                self.assertEqual(
                    page.locator("#notes-col .notes-slot[data-notes-time='11:00 AM']").inner_text().strip(),
                    "Delete note",
                )
            finally:
                browser.close()

    def test_schedule_bridge_resolves_unique_and_flags_ambiguous_or_missing(self) -> None:
        html = """<!doctype html>
<html>
<body>
  <form name="scheduleForm" action="/totalrecall/action/schedulelist">
    <input type="text" name="appDate" value="12/01/2026" />
    <table class="select-list-table">
      <tr>
        <td class="header body-text">Time</td>
        <td class="header body-text">D. Nguyen</td>
        <td class="header body-text">D. Nguyen</td>
        <td class="header body-text">N. Notes</td>
      </tr>
      <tr>
        <td class="time">10:10 AM</td>
        <td class="ev"><a href="#a1" onclick="openForm('Reyes, Jordan', '04/12/1988', 'NP'); return false;">Jordan Reyes NP EEX</a></td>
        <td class="em"></td>
        <td class="em"><a href="#e1" onclick="openNotes(this.parentElement); return false;">(e)</a></td>
      </tr>
      <tr>
        <td class="time">10:30 AM</td>
        <td class="ev"><a href="#a2" onclick="openForm('Nguyen, Alex (1)', '01/01/1980', 'EP'); return false;">Alex Nguyen EP EEX</a></td>
        <td class="em"></td>
        <td class="em"><a href="#e2" onclick="openNotes(this.parentElement); return false;">(e)</a></td>
      </tr>
      <tr>
        <td class="time">10:50 AM</td>
        <td class="ev"><a href="#a3" onclick="openForm('Nguyen, Alex (2)', '01/01/1980', 'EP'); return false;">Alex Nguyen EP EEX</a></td>
        <td class="em"></td>
        <td class="em"><a href="#e3" onclick="openNotes(this.parentElement); return false;">(e)</a></td>
      </tr>
    </table>
  </form>
  <form name="scheduleForm" action="/totalrecall/action/appt/edit" style="display:none;">
    <table>
      <tr><td>Status:</td><td>Active</td></tr>
      <tr><td><span>Intake Forms</span> <span>Completed</span></td><td></td></tr>
    </table>
    <input type="text" name="birthDate" value="" />
    <select name="appType"><option value="EEX">EEX</option></select>
    <textarea name="reason"></textarea>
    <textarea name="notes"></textarea>
    <input type="radio" name="insStatus" value="APPROVE" />
    <select name="cashPatient"><option value=""></option><option value="0">Yes</option></select>
    <input type="button" value="< back" onclick="closeForm()" />
    <input type="button" value="finished" onclick="saveForm()" />
  </form>
  <form name="EventForm" action="/totalrecall/action/EditEvent" style="display:none;" onsubmit="saveNotes(); return false;">
    <select name="eventList"><option value=""></option><option value="Other...">Other...</option></select>
    <input type="text" name="eventName" maxlength="50" />
    <textarea name="notes"></textarea>
    <input type="submit" value="save" />
  </form>
  <script>
    window.__db = {};
    window.__cur = null;
    window.__activeSlot = null;
    function apptForm() { return document.querySelector("form[name='scheduleForm'][action*='appt/edit']"); }
    function openForm(key, dob, _) {
      window.__cur = key;
      const d = window.__db[key] || { reason: '', notes: '' };
      window.__db[key] = d;
      const f = apptForm();
      f.querySelector("input[name='birthDate']").value = dob;
      f.querySelector("textarea[name='reason']").value = d.reason;
      f.querySelector("textarea[name='notes']").value = d.notes;
      f.style.display = 'block';
    }
    function closeForm() { apptForm().style.display = 'none'; }
    function saveForm() {
      const f = apptForm();
      const d = window.__db[window.__cur];
      d.reason = f.querySelector("textarea[name='reason']").value;
      d.notes = f.querySelector("textarea[name='notes']").value;
      f.style.display = 'none';
    }
    function openNotes(cell) {
      window.__activeSlot = cell;
      document.querySelector("form[name='EventForm']").style.display = 'block';
    }
    function saveNotes() {
      const ef = document.querySelector("form[name='EventForm']");
      window.__activeSlot.innerText = ef.querySelector("input[name='eventName']").value;
      ef.style.display = 'none';
    }
  </script>
</body>
</html>"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_content(html)
                backend = PlaywrightTabBackend(
                    page, selectors=_mock_selectors(grid_mode=True, confirmed=True)
                )
                runner = TabNotesBatchRunner(backend, human_delay_sec=0)

                unique_flat = TabNoteInput(
                    patient="Reyes, Jordan",
                    dob="1988-04-12",
                    appointment_date="2026-12-01",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                        notes_column_note="JR EM 10. CLE 40/90%.",
                        tab_status="Approved",
                    ),
                )
                ambiguous_flat = TabNoteInput(
                    patient="Nguyen, Alex",
                    dob="1980-01-01",
                    appointment_date="2026-12-01",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. F150. ID 12345. -D",
                        notes_column_note="AN EM 10.",
                        tab_status="Approved",
                    ),
                )
                missing_flat = TabNoteInput(
                    patient="Nobody, Ghost",
                    dob="1999-09-09",
                    appointment_date="2026-12-01",
                    verification=VerificationRecord(
                        status="eligible",
                        carrier="EM",
                        appointment_note="12/01/26 EM E10. F150. ID 99999. -D",
                        notes_column_note="GN EM 10.",
                        tab_status="Approved",
                    ),
                )

                r_ok, r_amb, r_miss = runner.run_batch([unique_flat, ambiguous_flat, missing_flat])
                self.assertEqual(r_ok.status, "done")
                self.assertEqual(r_ok.appointment_time, "10:10 AM")
                self.assertEqual(unique_flat.exam_type, "NP")
                self.assertEqual(r_ok.notes_column_after, "[DIF] JR EM 10. CLE 40/90%. -A")

                self.assertEqual(r_amb.status, "needs_review")
                self.assertTrue(any("Ambiguous" in w for w in r_amb.warnings))

                self.assertEqual(r_miss.status, "needs_review")
                self.assertTrue(any("No TAB schedule match" in w for w in r_miss.warnings))
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
