"""Tests for VerificationBatchRunner portal gotchas (§1–§3) and Playwright DOM backend."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from eyemed_verifier.models import (
    ClFitBenefit,
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SearchRowSummary,
    SvBenefit,
)
from eyemed_verifier.run_logger import RunLogger
from eyemed_verifier.runner import (
    NoActiveAssociationsError,
    PlaywrightEyeMedBackend,
    PortalParseError,
    SessionExpiredError,
    UnconfirmedSelectorsError,
    VerificationBatchRunner,
)
from eyemed_verifier.selectors import PortalSelectors

VERIF_DATE = date(2026, 12, 1)


class FakePortalBackend:
    """Programmable in-memory portal backend for testing every §1–§3 runner edge case."""

    def __init__(self) -> None:
        self.sign_in_calls = 0
        self.logout_calls = 0
        self.fail_no_associations_times = 0
        self.expire_on_search_call: int | None = None
        self.search_calls: list[tuple[str, Any]] = []
        self.by_id_rows: dict[str, list[SearchRowSummary]] = {}
        self.by_prefix_rows: dict[tuple[str, str, date], list[SearchRowSummary]] = {}
        self.by_full_rows: dict[tuple[str, str, date], list[SearchRowSummary]] = {}
        self.plans_by_row_id: dict[tuple[str, str], PlanBenefit] = {}
        self.raise_parse_error_for_member: set[str] = set()
        self.raw_text = "MOCK PORTAL PAGE TEXT"

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self.sign_in_calls += 1
        if self.fail_no_associations_times > 0:
            self.fail_no_associations_times -= 1
            raise NoActiveAssociationsError("You currently have no active associations")
        return {"two_factor_observed": False, "is_retry": is_retry}

    def logout_and_reset_for_relogin(self) -> None:
        self.logout_calls += 1

    def _maybe_expire(self) -> None:
        if (
            self.expire_on_search_call is not None
            and len(self.search_calls) == self.expire_on_search_call
        ):
            self.expire_on_search_call = None
            raise SessionExpiredError("Session timed out")

    def search_by_member_id(self, member_id: str, dos: date) -> list[SearchRowSummary]:
        self._maybe_expire()
        self.search_calls.append(("id", member_id))
        return list(self.by_id_rows.get(member_id, []))

    def search_by_name_dob(
        self, first_name: str, last_name: str, dob: date, dos: date
    ) -> list[SearchRowSummary]:
        self._maybe_expire()
        self.search_calls.append(("name_dob", (first_name, last_name, dob)))
        key = (first_name, last_name, dob)
        if key in self.by_prefix_rows:
            return list(self.by_prefix_rows[key])
        if key in self.by_full_rows:
            return list(self.by_full_rows[key])
        return []

    def extract_plan_from_row(self, row: SearchRowSummary) -> PlanBenefit:
        if row.member_id in self.raise_parse_error_for_member:
            raise PortalParseError("Ambiguous benefit layout", raw_text="RAW UNEXPECTED LAYOUT")
        return self.plans_by_row_id[(row.member_id, row.plan_name)]

    def capture_raw_page_text(self) -> str:
        return self.raw_text


class TestBatchRunnerEdgeCases(unittest.TestCase):
    def test_mandatory_search_b_surfaces_second_plan_and_ignores_family_members(self) -> None:
        """Covers §2.2, §3.5, §3.6, §3.7, and §3.11 (two first names on portal)."""
        backend = FakePortalBackend()
        dob = date(1993, 6, 15)
        patient = PatientInput(
            first_name="Tiffany",
            last_name="Tran",
            dob=dob,
            member_id="ID_PLAN_1",
        )

        row_plan1 = SearchRowSummary(
            row_index=0,
            first_name="TIFFANY UYEN",  # §3.11 two first names on portal
            last_name="TRAN",
            dob=dob,
            member_id="ID_PLAN_1",
            plan_name="BVV Plan",
        )
        row_family = SearchRowSummary(
            row_index=1,
            first_name="KEVIN",
            last_name="TRAN",
            dob=date(1990, 1, 2),  # §3.7 family member on same plan -> must be ignored!
            member_id="ID_PLAN_1",
            plan_name="BVV Plan",
        )
        row_plan2 = SearchRowSummary(
            row_index=2,
            first_name="TIFFANY UYEN",
            last_name="TRAN",
            dob=dob,
            member_id="ID_PLAN_2",
            plan_name="Ameritas Access Plan",
        )

        backend.by_id_rows["ID_PLAN_1"] = [row_plan1]
        backend.by_prefix_rows[("Ti", "Tr", dob)] = [row_plan1, row_family, row_plan2]
        backend.plans_by_row_id[("ID_PLAN_1", "BVV Plan")] = PlanBenefit(
            plan_name="BVV Plan",
            member_id="ID_PLAN_1",
            exam=ExamBenefit(eligible=True, copay=20),
            cl_fit=ClFitBenefit(standard_copay=40, premium_pct=90),
            frame=FrameBenefit(allowance=150),
            sv=SvBenefit(copay=20),
            contacts=ContactsBenefit(allowance=150),
        )
        backend.plans_by_row_id[("ID_PLAN_2", "Ameritas Access Plan")] = PlanBenefit(
            plan_name="Ameritas Access Plan",
            member_id="ID_PLAN_2",
            exam=ExamBenefit(eligible=True, copay=10),
            cl_fit=ClFitBenefit(standard_copay=0, premium_copay=0),
            frame=FrameBenefit(allowance=130),
            sv=SvBenefit(copay=10),
            contacts=ContactsBenefit(allowance=130),
        )

        runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
        results = runner.run_batch([patient])

        self.assertEqual(len(results), 1)
        res = results[0]
        self.assertEqual(len(res.plans), 2)
        self.assertEqual([p.member_id for p in res.plans], ["ID_PLAN_1", "ID_PLAN_2"])
        self.assertNotIn("id_mismatch", res.flags)
        self.assertEqual(res.notes_column_note, "TT EM 10. CLE 0/0.")

    def test_two_letter_empty_retries_full_name_and_no_id_mismatch_flag(self) -> None:
        """Covers §3.8 (2-letter empty -> full name retry) & §3.9 (no id_mismatch flag)."""
        backend = FakePortalBackend()
        dob = date(1980, 10, 5)
        patient = PatientInput(
            first_name="Marcus",
            last_name="Rivera",
            dob=dob,
            member_id="OLD_TAB_ID_999",
        )
        row = SearchRowSummary(
            row_index=0,
            first_name="Marcus",
            last_name="Rivera",
            dob=dob,
            member_id="PORTAL_NEW_ID_111",
            plan_name="Standard Plan",
        )
        # Search A returns nothing; Search B 2-letter returns nothing; Search B full name finds row!
        backend.by_full_rows[("Marcus", "Rivera", dob)] = [row]
        backend.plans_by_row_id[("PORTAL_NEW_ID_111", "Standard Plan")] = PlanBenefit(
            plan_name="Standard Plan",
            member_id="PORTAL_NEW_ID_111",
            exam=ExamBenefit(eligible=True, copay=10),
        )

        runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
        res = runner.run_batch([patient])[0]
        self.assertEqual(res.status, "eligible")
        self.assertNotIn("id_mismatch", res.flags)
        self.assertIsNone(res.id_mismatch_detail)
        self.assertIn("ID PORTAL_NEW_ID_111.", res.appointment_note or "")
        self.assertEqual(
            [c[0] for c in backend.search_calls],
            ["id", "name_dob", "name_dob"],
        )

    def test_dob_mismatch_marks_needs_review_and_writes_no_note(self) -> None:
        """Covers §3.10 DOB mismatch."""
        backend = FakePortalBackend()
        patient = PatientInput(
            first_name="Elena",
            last_name="Gomez",
            dob=date(1987, 4, 10),
            member_id="MEM_777",
        )
        backend.by_id_rows["MEM_777"] = [
            SearchRowSummary(
                row_index=0,
                first_name="Elena",
                last_name="Gomez",
                dob=date(1987, 4, 18),  # Different DOB!
                member_id="MEM_777",
                plan_name="Plan A",
            )
        ]
        runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
        res = runner.run_batch([patient])[0]
        self.assertEqual(res.status, "needs_review")
        self.assertIn("dob_mismatch", res.flags)
        self.assertIsNone(res.appointment_note)
        self.assertIsNone(res.notes_column_note)
        self.assertEqual(res.raw_portal_text, "MOCK PORTAL PAGE TEXT")

    def test_no_active_associations_retries_once_then_stops_on_second_failure(self) -> None:
        """Covers §3.1 intermittent 'You currently have no active associations'."""
        # 1st attempt fails, fresh re-login succeeds
        backend_ok = FakePortalBackend()
        backend_ok.fail_no_associations_times = 1
        p = PatientInput(first_name="Jo", last_name="Wu", dob=date(1999, 1, 1))
        runner_ok = VerificationBatchRunner(backend_ok, verification_date=VERIF_DATE)
        res = runner_ok.run_batch([p])[0]
        self.assertEqual(res.status, "not_found")
        self.assertEqual(backend_ok.sign_in_calls, 2)
        self.assertEqual(backend_ok.logout_calls, 1)

        # Fails twice -> raises NoActiveAssociationsError and does NOT retry a 3rd time
        backend_fail = FakePortalBackend()
        backend_fail.fail_no_associations_times = 2
        runner_fail = VerificationBatchRunner(backend_fail, verification_date=VERIF_DATE)
        with self.assertRaises(NoActiveAssociationsError):
            runner_fail.run_batch([p])
        self.assertEqual(backend_fail.sign_in_calls, 2)

    def test_session_expiry_mid_batch_resumes_without_resubmitting_completed_patients(self) -> None:
        """Covers §1.2 PAUSE POINT 2 & §3.13 + §3.17 skip_already_verified."""
        backend = FakePortalBackend()
        p_skip = PatientInput(
            first_name="Skipped",
            last_name="One",
            dob=date(1980, 1, 1),
            existing_tab_status="Approved",
            existing_note="11/30/26 EM E10. ID 111. -D",
        )
        p1 = PatientInput(first_name="First", last_name="Pat", dob=date(1981, 2, 2))
        p2 = PatientInput(first_name="Second", last_name="Pat", dob=date(1982, 3, 3))

        # Expire right when p2 starts its first search (after p1 finished 4 searches: prefix, full, rev-prefix, rev-full)
        backend.expire_on_search_call = 4
        logger = RunLogger()
        runner = VerificationBatchRunner(backend, logger=logger, verification_date=VERIF_DATE)
        results = runner.run_batch([p_skip, p1, p2])

        self.assertEqual([r.status for r in results], ["skip_already_verified", "not_found", "not_found"])
        self.assertEqual(backend.sign_in_calls, 2)
        # Verify p1 was NOT re-queried after session expiry
        queried_first_names = [c[1][0] for c in backend.search_calls if c[0] == "name_dob"]
        self.assertEqual(
            queried_first_names,
            ["Fi", "First", "Pa", "Pat", "Se", "Second", "Pa", "Pat"],
        )


class TestPlaywrightDomBackendOffline(unittest.TestCase):
    def test_unconfirmed_live_selectors_blocked_by_default(self) -> None:
        backend = PlaywrightEyeMedBackend(page=None, selectors=PortalSelectors(confirmed_on_live_run=False))
        with self.assertRaises(UnconfirmedSelectorsError):
            backend.ensure_signed_in()

    def test_playwright_mock_portal_dom_end_to_end_never_clicks_medical_tab(self) -> None:
        """End-to-end test against a realistic local HTML mock EyeMed portal in Playwright."""
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        mock_html = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Mock EyeMed Portal</title></head>
<body>
  <div id="login-screen">
    <input type="text" name="username" />
    <input type="password" name="password" />
    <button id="mock-login-btn" onclick="completeLogin()">Sign In</button>
  </div>

  <div id="portal-app" style="display:none;">
    <header>Welcome Operator Test</header>
    <nav><button id="open-elig" onclick="showSearch()">Member Eligibility</button></nav>

    <section id="search-section" style="display:none;">
      <input id="dos" />
      <input id="member-id" />
      <input id="first-name" />
      <input id="last-name" />
      <input id="dob" />
      <button id="search-btn" onclick="runSearch()">Search</button>
      <button id="new-search-btn" onclick="clearResults()">New Search</button>
    </section>

    <div id="spinner" class="spinner" style="display:none;">Loading...</div>

    <section id="results" style="display:none;">
      <div id="no-results" style="display:none;">No records found</div>
      <table id="results-table"><tbody id="results-body"></tbody></table>
    </section>

    <section id="detail" style="display:none;">
      <div class="tabs">
        <button id="tab-routine">Routine</button>
        <button id="tab-medical" onclick="window.__medicalClicked = true; throw new Error('MEDICAL TAB MUST NOT BE CLICKED');">Medical</button>
        <button id="tab-addl" onclick="window.__addlClicked = true; throw new Error('ADDL TAB MUST NOT BE CLICKED');">Additional Purchase</button>
      </div>
      <div id="d-plan">Acme Corp Standard</div>
      <div id="d-id">12345678901</div>
      <div id="d-group">555111</div>
      <div id="d-addr">100 Castro St, Mountain View, CA 94041</div>
      <div id="d-status">Active</div>
      <div id="d-exam-elig">Yes</div>
      <div id="d-exam-copay">$10 copay</div>
      <div id="d-exam-freq">every 12 months</div>
      <div id="d-cle-std">$0 copay</div>
      <div id="d-cle-prem">10% off retail less $55 allowance</div>
      <div id="d-frame">$200 allowance, $0 copay, 20% off balance</div>
      <div id="d-sv">$10 copay</div>
      <div id="d-cls">$150 allowance, $0 copay</div>
      <div id="d-optos">$39</div>
      <button id="back-btn" onclick="backToResults()">Back to Results</button>
    </section>
  </div>

  <script>
    window.__medicalClicked = false;
    window.__addlClicked = false;
    function completeLogin() {
      document.getElementById('login-screen').style.display = 'none';
      document.getElementById('portal-app').style.display = 'block';
    }
    function showSearch() {
      document.getElementById('search-section').style.display = 'block';
    }
    function clearResults() {
      document.getElementById('results').style.display = 'none';
      document.getElementById('detail').style.display = 'none';
    }
    function runSearch() {
      document.getElementById('detail').style.display = 'none';
      document.getElementById('spinner').style.display = 'block';
      setTimeout(() => {
        document.getElementById('spinner').style.display = 'none';
        document.getElementById('results').style.display = 'block';
        const idVal = document.getElementById('member-id').value.trim();
        const fnVal = document.getElementById('first-name').value.trim().toLowerCase();
        const lnVal = document.getElementById('last-name').value.trim().toLowerCase();
        const dobVal = document.getElementById('dob').value.trim();
        const tbody = document.getElementById('results-body');
        tbody.innerHTML = '';
        if (idVal === '12345678901' || (fnVal === 'ja' && lnVal === 'ro' && dobVal === '04/12/1985')) {
          document.getElementById('no-results').style.display = 'none';
          tbody.innerHTML = `
            <tr class="res-row">
              <td class="fn">JANE</td>
              <td class="ln">ROE</td>
              <td class="dob">04/12/1985</td>
              <td class="mid">12345678901</td>
              <td class="pname">Acme Corp Standard</td>
              <td class="st">Active</td>
              <td><button class="open-detail" onclick="openDetail()">View</button></td>
            </tr>`;
        } else {
          document.getElementById('no-results').style.display = 'block';
        }
      }, 60);
    }
    function openDetail() {
      document.getElementById('results').style.display = 'none';
      document.getElementById('detail').style.display = 'block';
    }
    function backToResults() {
      document.getElementById('detail').style.display = 'none';
      document.getElementById('results').style.display = 'block';
    }
  </script>
</body>
</html>
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "mock_portal.html"
            html_path.write_text(mock_html, encoding="utf-8")

            selectors = PortalSelectors(
                start_url=html_path.as_uri(),
                confirmed_on_live_run=True,
                eligibility_nav_selector="#open-elig",
                dos_input_selector="#dos",
                member_id_input_selector="#member-id",
                first_name_input_selector="#first-name",
                last_name_input_selector="#last-name",
                dob_input_selector="#dob",
                search_submit_selector="#search-btn",
                new_search_selector="#new-search-btn",
                loading_spinner_selector="#spinner",
                results_container_selector="#results",
                no_results_selector="#no-results",
                result_row_selector="tr.res-row",
                row_first_name_selector=".fn",
                row_last_name_selector=".ln",
                row_dob_selector=".dob",
                row_member_id_selector=".mid",
                row_plan_name_selector=".pname",
                row_status_selector=".st",
                row_open_detail_selector=".open-detail",
                detail_container_selector="#detail",
                routine_tab_selector="#tab-routine",
                medical_tab_selector="#tab-medical",
                additional_purchase_tab_selector="#tab-addl",
                back_to_results_selector="#back-btn",
                detail_plan_name_selector="#d-plan",
                detail_member_id_selector="#d-id",
                detail_group_selector="#d-group",
                detail_address_selector="#d-addr",
                detail_plan_status_selector="#d-status",
                detail_exam_eligible_selector="#d-exam-elig",
                detail_exam_copay_selector="#d-exam-copay",
                detail_exam_frequency_selector="#d-exam-freq",
                detail_cle_standard_selector="#d-cle-std",
                detail_cle_premium_selector="#d-cle-prem",
                detail_frame_text_selector="#d-frame",
                detail_sv_text_selector="#d-sv",
                detail_contacts_text_selector="#d-cls",
                detail_retinal_imaging_selector="#d-optos",
                info_table_selector="",
                service_elig_table_selector="",
                benefits_table_selector="",
                member_details_heading_selector="",
            )

            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()

                    # Simulate operator completing login during PAUSE POINT 1
                    def simulated_operator_login(_msg: str) -> None:
                        page.locator("#mock-login-btn").click()

                    backend = PlaywrightEyeMedBackend(
                        page,
                        selectors=selectors,
                        operator_greeting="Welcome Operator Test",
                        pause_prompt_fn=simulated_operator_login,
                    )
                    runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
                    patient = PatientInput(
                        first_name="Jane",
                        last_name="Roe",
                        dob=date(1985, 4, 12),
                        member_id="12345678901",
                    )
                    res = runner.run_batch([patient])[0]

                    self.assertFalse(page.evaluate("window.__medicalClicked"))
                    self.assertFalse(page.evaluate("window.__addlClicked"))
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(res.status, "eligible")
            self.assertEqual(
                res.appointment_note,
                "12/01/26 EM E10. CLE 0/90%-55. F200. SV10. CLS150. Medical (diabetic) exam covered. ID 12345678901. -D",
            )
            self.assertEqual(res.notes_column_note, "JR EM 10. CLE 0/90%-55.")

    def test_eyemed_spring_web_flow_dom_end_to_end(self) -> None:
        """End-to-end test modeled on live EyeMed Spring Web Flow DOM (#selectedPal, #facetsElig, .member-benefits-table, #related-members)."""
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            search_html = tmp / "membersearch.html"
            plan2_html = tmp / "plan2_detail.html"

            plan2_html.write_text(
                """<!DOCTYPE html>
<html>
<body>
  <header>Welcome David Nguyen</header>
  <h1>Member Details</h1>
  <table class="info-table">
    <tr><th>Member Name:</th><td>LIN, MEI</td></tr>
    <tr><th>Member ID:</th><td>12345678904</td></tr>
    <tr><th>Date of Birth:</th><td>11/03/1978</td></tr>
    <tr><th>Address:</th><td>200 Main St, San Jose, CA 95113</td></tr>
    <tr><th>Group:</th><td>Harbor Access Plan</td></tr>
  </table>
  <ul class="ui-tabs-nav">
    <li role="tab" class="ui-tabs-active ui-state-active">Routine</li>
    <li role="tab" onclick="window.__addlClicked = true;">Additional Purchase</li>
  </ul>
  <table id="facetsElig" class="rows-table">
    <tbody>
      <tr class="service-type-1 odd">
        <td class="svc-sort">1</td>
        <td class="svc-checkbox"></td>
        <td class="svc-type">Exam</td>
        <td class="svc-eligible">No</td>
        <td class="svc-next-date">11/28/2027</td>
        <td class="svc-frequency">every 12 months</td>
      </tr>
    </tbody>
  </table>
  <table class="member-benefits-table">
    <thead><tr><th>Vision Care Services</th><th>In-Network Member Cost</th></tr></thead>
    <tbody>
      <tr><td>Comprehensive Eye Exam</td><td>$10 copay</td></tr>
      <tr><td>Standard Contact Lens Fit</td><td>$0 copay</td></tr>
      <tr><td>Premium Contact Lens Fit</td><td>$0 copay</td></tr>
      <tr><td>Frame</td><td>$130 allowance</td></tr>
      <tr><td>Single Vision</td><td>$10 copay</td></tr>
      <tr><td>Contact Lenses</td><td>$130 allowance</td></tr>
    </tbody>
  </table>
  <script>window.__addlClicked = false;</script>
</body>
</html>""",
                encoding="utf-8",
            )

            search_html.write_text(
                f"""<!DOCTYPE html>
<html>
<body>
  <div id="login-screen">
    <input type="text" name="username" />
    <input type="password" name="password" />
    <button id="mock-login" onclick="doLogin()">Sign In</button>
  </div>

  <div id="app" style="display:none;">
    <header>Welcome David Nguyen</header>
    <button id="accept-cookies" onclick="this.style.display='none';">ACCEPT COOKIES</button>
    <nav>
      <a href="membersearch.emvc" id="nav-members" onclick="event.preventDefault(); showNameTab();">Members</a>
    </nav>

    <div id="search-tabs">
      <a href="membersearch.emvc?searchType=MEMBERID" onclick="event.preventDefault(); showIdTab();">Member ID Search</a>
    </div>

    <div id="id-tab" style="display:none;">
      <input id="memberId" name="memberId" />
      <input id="dateOfService" class="dos-id" name="dateOfService" />
      <input type="submit" name="_eventId_search" value="Search" onclick="submitIdSearch()" />
    </div>

    <div id="name-tab">
      <input id="lastName" name="lastName" />
      <input id="firstName" name="firstName" />
      <input id="dob" name="dob" />
      <input id="dateOfService" class="dos-name" name="dateOfService" />
      <input type="submit" name="_eventId_search" value="Search" onclick="submitNameSearch()" />
    </div>

    <div id="detail-view" style="display:none;">
      <h1>Member Details</h1>
      <table class="info-table">
        <tr><th>Member Name:</th><td>LIN, MEI</td></tr>
        <tr><th>Member ID:</th><td>12345678903</td></tr>
        <tr><th>Date of Birth:</th><td>11/03/1978</td></tr>
        <tr><th>Address:</th><td>200 Main St, San Jose, CA 95113</td></tr>
        <tr><th>Group:</th><td>Northgate PPO</td></tr>
      </table>

      <label for="selectedPal">Provider</label>
      <select id="selectedPal" onchange="onProviderChange()">
        <option value="">Select a Provider</option>
        <option value="1">DAVID NGUYEN OD INC</option>
      </select>

      <table id="related-members" class="rows-table">
        <thead>
          <tr><th>Member Name</th><th>Group Name</th><th>Member ID</th><th>SS#</th><th>DOB</th></tr>
        </thead>
        <tbody id="related-body"></tbody>
      </table>

      <div id="benefits-area" style="display:none;">
        <ul class="ui-tabs-nav">
          <li role="tab" class="ui-tabs-active ui-state-active">Routine</li>
          <li role="tab" onclick="window.__medClicked = true; throw new Error('Medical clicked');">Medical</li>
          <li role="tab" onclick="window.__addlClicked = true; throw new Error('Addl clicked');">Additional Purchase</li>
        </ul>
        <table id="facetsElig" class="rows-table">
          <tbody>
            <tr class="service-type-1 odd">
              <td class="svc-sort">1</td>
              <td class="svc-checkbox"></td>
              <td class="svc-type">Exam</td>
              <td class="svc-eligible">Yes</td>
              <td class="svc-next-date"></td>
              <td class="svc-frequency">every 12 months</td>
            </tr>
          </tbody>
        </table>
        <table class="member-benefits-table">
          <thead><tr><th>Vision Care Services</th><th>In-Network Member Cost</th></tr></thead>
          <tbody>
            <tr><td>Comprehensive Eye Exam</td><td>$20 copay</td></tr>
            <tr><td>Standard Contact Lens Fit</td><td>up to $55</td></tr>
            <tr><td>Premium Contact Lens Fit</td><td>10% off retail</td></tr>
            <tr><td>Frame</td><td>35% off retail</td></tr>
            <tr><td>Single Vision</td><td>$50 copay</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
    window.__medClicked = false;
    window.__addlClicked = false;
    function doLogin() {{
      document.getElementById('login-screen').style.display = 'none';
      document.getElementById('app').style.display = 'block';
    }}
    function showIdTab() {{
      document.getElementById('name-tab').style.display = 'none';
      document.getElementById('id-tab').style.display = 'block';
      document.getElementById('detail-view').style.display = 'none';
    }}
    function showNameTab() {{
      document.getElementById('id-tab').style.display = 'none';
      document.getElementById('name-tab').style.display = 'block';
      document.getElementById('detail-view').style.display = 'none';
    }}
    function submitIdSearch() {{
      const mid = document.getElementById('memberId').value.trim();
      if (mid === '12345678903') {{
        document.getElementById('id-tab').style.display = 'none';
        document.getElementById('detail-view').style.display = 'block';
        document.getElementById('selectedPal').value = '';
        document.getElementById('benefits-area').style.display = 'none';
        document.getElementById('related-body').innerHTML = '';
      }}
    }}
    function submitNameSearch() {{
      const fn = document.getElementById('firstName').value.trim().toLowerCase();
      const ln = document.getElementById('lastName').value.trim().toLowerCase();
      const dob = document.getElementById('dob').value.trim();
      if (fn === 'me' && ln === 'li' && dob === '11/03/1978') {{
        document.getElementById('name-tab').style.display = 'none';
        document.getElementById('detail-view').style.display = 'block';
        document.getElementById('selectedPal').value = '';
        document.getElementById('benefits-area').style.display = 'none';
        document.getElementById('related-body').innerHTML = `
          <tr>
            <td><a href="{plan2_html.as_uri()}">LIN, MEI</a></td>
            <td>Harbor Access Plan</td>
            <td>12345678904</td>
            <td>***-**-0000</td>
            <td>11/03/1978</td>
          </tr>
          <tr>
            <td><a href="#family">LIN, KEVIN</a></td>
            <td>Northgate PPO</td>
            <td>12345678903</td>
            <td>***-**-1111</td>
            <td>01/01/1980</td>
          </tr>`;
      }}
    }}
    function onProviderChange() {{
      if (document.getElementById('selectedPal').value) {{
        document.getElementById('benefits-area').style.display = 'block';
      }}
    }}
  </script>
</body>
</html>""",
                encoding="utf-8",
            )

            live_style_selectors = PortalSelectors(
                start_url=search_html.as_uri(),
                confirmed_on_live_run=True,
                new_search_selector="a[href='membersearch.emvc']",
                search_submit_selector="input[name='_eventId_search']:visible",
                dos_input_selector="input[name='dateOfService']:visible",
            )

            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()

                    def sim_login(_msg: str) -> None:
                        page.locator("#mock-login").click()

                    backend = PlaywrightEyeMedBackend(
                        page,
                        selectors=live_style_selectors,
                        operator_greeting="Welcome David Nguyen",
                        provider_name="DAVID NGUYEN",
                        pause_prompt_fn=sim_login,
                    )
                    runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
                    patient = PatientInput(
                        first_name="Mei",
                        last_name="Lin",
                        dob=date(1978, 11, 3),
                        member_id="12345678903",
                    )
                    res = runner.run_batch([patient])[0]
                    self.assertFalse(page.evaluate("window.__addlClicked"))
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(res.status, "eligible")
            self.assertEqual(len(res.plans), 2)
            self.assertEqual(
                res.appointment_note,
                "12/01/26 2 EM plans.\n"
                "EM Northgate E20. CLE 55/90%. F35% off retail. SV50. Medical (diabetic) exam covered. ID 12345678903.\n"
                "EM Harbor Access Plan exam eligible 11/28/27. CLE 0/0. F/CLS130. SV10. ID 12345678904. -D",
            )
            self.assertEqual(res.notes_column_note, "ML EM 20. CLE 55/90%.")

    def test_live_table_mode_never_falls_back_to_empty_selectors_when_tables_missing(self) -> None:
        """If #facetsElig / .member-benefits-table do not render in live table mode, record needs_review (§0)."""
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "missing_tables.html"
            html_path.write_text(
                """<!DOCTYPE html>
<html>
<body>
  <header>Welcome David Nguyen</header>
  <div id="name-tab">
    <input id="lastName" /><input id="firstName" /><input id="dob" />
    <input id="dateOfService" /><input type="submit" name="_eventId_search" onclick="showDetail()" />
  </div>
  <div id="detail" style="display:none;">
    <h1>Member Details</h1>
    <table class="info-table">
      <tr><th>Member Name:</th><td>ROE, JANE</td></tr>
      <tr><th>Member ID:</th><td>12345678901</td></tr>
      <tr><th>Date of Birth:</th><td>04/12/1985</td></tr>
      <tr><th>Group:</th><td>Test Plan</td></tr>
    </table>
  </div>
  <script>
    function showDetail() {
      document.getElementById('name-tab').style.display = 'none';
      document.getElementById('detail').style.display = 'block';
    }
  </script>
</body>
</html>""",
                encoding="utf-8",
            )
            sel = PortalSelectors(
                start_url=html_path.as_uri(),
                confirmed_on_live_run=True,
                new_search_selector="",
            )
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    backend = PlaywrightEyeMedBackend(
                        page,
                        selectors=sel,
                        operator_greeting="Welcome David Nguyen",
                        settle_timeout_ms=300,
                    )
                    runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
                    patient = PatientInput(first_name="Jane", last_name="Roe", dob=date(1985, 4, 12))
                    res = runner.run_batch([patient])[0]
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(res.status, "needs_review")
            self.assertIn("unclassifiable_portal_result", res.flags)
            self.assertIsNone(res.appointment_note)
            self.assertIn("Member Details", res.raw_portal_text or "")

    def test_extended_search_modal_overlay_dismissed_allows_search_b_and_not_found_retry(self) -> None:
        """jQuery UI 'Member Extended Search' overlay must be dismissed with 'No' (never 'Yes') before retry."""
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "extended_search_modal.html"
            html_path.write_text(
                """<!DOCTYPE html>
<html>
<head>
<style>
  .ui-widget-overlay {
    position: fixed; inset: 0; background: rgba(0,0,0,0.4); z-index: 100; display: none;
  }
  .ui-dialog {
    position: fixed; top: 25%; left: 25%; background: #fff; border: 1px solid #333; z-index: 101; display: none; padding: 12px;
  }
</style>
</head>
<body>
  <header>Welcome David Nguyen | <a href="membersearch.emvc" id="nav-members" onclick="resetSearch(); return false;">Members</a></header>
  <nav>
    <a href="#" id="tab-name" onclick="showTab('name'); return false;">Name Search</a>
    <a href="membersearch.emvc?searchType=MEMBERID" id="tab-id" onclick="showTab('id'); return false;">Member ID Search</a>
  </nav>
  <div id="not-found-banner" style="display:none;">Member not found.</div>
  <div id="name-pane">
    <input id="lastName" /><input id="firstName" /><input id="dob" />
    <input id="dateOfService" name="dateOfService" value="12/24/2026" />
    <input type="submit" name="_eventId_search" onclick="runNameSearch()" />
  </div>
  <div id="id-pane" style="display:none;">
    <input id="memberId" />
    <input id="dateOfService" name="dateOfService" value="12/24/2026" />
    <input type="submit" name="_eventId_search" onclick="runIdSearch()" />
  </div>
  <div id="detail-pane" style="display:none;">
    <h1>Member Details</h1>
    <table class="info-table">
      <tr><th>Member Name:</th><td>ROE, JANE</td></tr>
      <tr><th>Member ID:</th><td>22233344400</td></tr>
      <tr><th>Date of Birth:</th><td>04/12/1985</td></tr>
      <tr><th>Group:</th><td>Acme Plan</td></tr>
    </table>
    <ul class="ui-tabs-nav">
      <li role="tab" class="ui-tabs-active">Routine</li>
    </ul>
    <table id="facetsElig" class="rows-table">
      <tbody>
        <tr><td class="svc-type">Exam</td><td class="svc-eligible">Yes</td><td class="svc-next-date"></td><td class="svc-frequency">every 12 months</td></tr>
      </tbody>
    </table>
    <table class="member-benefits-table">
      <tbody>
        <tr><td>Comprehensive Eye Exam</td><td>$10 copay</td></tr>
      </tbody>
    </table>
  </div>

  <div class="ui-widget-overlay" id="overlay"></div>
  <div class="ui-dialog" id="ext-dialog" role="dialog">
    <div>Member Extended Search</div>
    <div>No active members were found within your network(s).</div>
    <button type="button" id="btn-yes" onclick="window.__yesClicked++; closeModal();">Yes</button>
    <button type="button" id="btn-no" onclick="window.__noClicked++; closeModal();">No</button>
  </div>

  <script>
    window.__yesClicked = 0;
    window.__noClicked = 0;
    function openModal() {
      document.getElementById('not-found-banner').style.display = 'block';
      document.getElementById('overlay').style.display = 'block';
      document.getElementById('ext-dialog').style.display = 'block';
    }
    function closeModal() {
      document.getElementById('overlay').style.display = 'none';
      document.getElementById('ext-dialog').style.display = 'none';
    }
    function resetSearch() {
      document.getElementById('detail-pane').style.display = 'none';
      document.getElementById('not-found-banner').style.display = 'none';
      showTab('name');
    }
    function showTab(which) {
      document.getElementById('name-pane').style.display = which === 'name' ? 'block' : 'none';
      document.getElementById('id-pane').style.display = which === 'id' ? 'block' : 'none';
    }
    function runIdSearch() {
      openModal();
    }
    function runNameSearch() {
      const fn = document.getElementById('firstName').value.trim().toLowerCase();
      const ln = document.getElementById('lastName').value.trim().toLowerCase();
      const dob = document.getElementById('dob').value.trim();
      if (fn === 'ja' && ln === 'ro' && dob === '04/12/1985') {
        document.getElementById('not-found-banner').style.display = 'none';
        document.getElementById('name-pane').style.display = 'none';
        document.getElementById('detail-pane').style.display = 'block';
      } else {
        openModal();
      }
    }
  </script>
</body>
</html>""",
                encoding="utf-8",
            )
            sel = PortalSelectors(
                start_url=html_path.as_uri(),
                confirmed_on_live_run=True,
                search_submit_selector="input[name='_eventId_search']:visible",
                dos_input_selector="input[name='dateOfService']:visible",
            )
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    backend = PlaywrightEyeMedBackend(
                        page,
                        selectors=sel,
                        operator_greeting="Welcome David Nguyen",
                        settle_timeout_ms=1500,
                    )
                    runner = VerificationBatchRunner(backend, verification_date=VERIF_DATE)
                    p1 = PatientInput(
                        first_name="Jane",
                        last_name="Roe",
                        dob=date(1985, 4, 12),
                        member_id="STALE_999",
                    )
                    p2 = PatientInput(
                        first_name="Sam",
                        last_name="Nobody",
                        dob=date(1970, 1, 2),
                        member_id="NONE_111",
                    )
                    results = runner.run_batch([p1, p2], )
                    yes_clicked = page.evaluate("window.__yesClicked")
                    no_clicked = page.evaluate("window.__noClicked")
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(yes_clicked, 0)
            self.assertEqual(no_clicked, 6)  # p1 Search A + p2 Search A, B-prefix, B-full, B-rev-prefix, B-rev-full
            self.assertEqual(results[0].status, "eligible")
            self.assertNotIn("portal_error", results[0].flags)
            self.assertEqual(results[1].status, "not_found")
            self.assertNotIn("portal_error", results[1].flags)


class TestEyeMedWindowsCredentialVault(unittest.TestCase):
    def test_windows_credential_manager_round_trip(self) -> None:
        import sys
        from eyemed_verifier.vault import (
            clear_keychain_credentials,
            load_keychain_credentials,
            save_keychain_credentials,
        )

        if sys.platform != "win32":
            self.skipTest("Windows Credential Manager test only runs on win32")

        test_service = "eyemed-verifier-test-roundtrip"
        try:
            clear_keychain_credentials(service=test_service)
            self.assertIsNone(load_keychain_credentials(service=test_service))
            save_keychain_credentials("demo_user", "s3cr3t!Pw", service=test_service)
            loaded = load_keychain_credentials(service=test_service)
            self.assertEqual(loaded, ("demo_user", "s3cr3t!Pw"))
            self.assertTrue(clear_keychain_credentials(service=test_service))
            self.assertIsNone(load_keychain_credentials(service=test_service))
            self.assertFalse(clear_keychain_credentials(service=test_service))
        finally:
            clear_keychain_credentials(service=test_service)


class TestWatcherIntegrationAndHeadlessCli(unittest.TestCase):
    def test_verify_eyemed_headless_flag_parsing(self) -> None:
        import verify_eyemed

        args_default = verify_eyemed.build_arg_parser().parse_args(["--dry-run-demo"])
        self.assertFalse(args_default.headless)
        args_headless = verify_eyemed.build_arg_parser().parse_args(
            ["--input", "dummy.json", "--headless", "--write-tab-notes"]
        )
        self.assertTrue(args_headless.headless)
        self.assertTrue(args_headless.write_tab_notes)

    def test_appointment_date_and_time_passthrough_to_result(self) -> None:
        from eyemed_verifier.formatter import evaluate_verification

        patient = PatientInput(
            first_name="Jane",
            last_name="Roe",
            dob=date(1985, 4, 12),
            appointment_date="2026-12-23",
            appointment_time="10:10 AM",
        )
        plan = PlanBenefit(
            plan_name="Acme Corp",
            member_id="12345678901",
            exam=ExamBenefit(eligible=True, copay=10),
        )
        res = evaluate_verification(patient, [plan], verification_date=date(2026, 12, 22))
        d = res.to_dict()
        self.assertEqual(d["appointment_date"], "2026-12-23")
        self.assertEqual(d["appointment_time"], "10:10 AM")

    def test_schedule_watcher_filter_eyemed_eligible_patients(self) -> None:
        import sys
        from pathlib import Path

        root_dir = str(Path(__file__).resolve().parent.parent.parent)
        if root_dir not in sys.path:
            sys.path.insert(0, root_dir)
        import schedule_watcher

        synthetic = [
            {
                "first_name": "Jane",
                "last_name": "Roe",
                "dob": "1985-04-12",
                "carrier": "EyeMed",
                "member_id": "1001",
                "appointment_date": "2026-12-23",
                "appointment_time": "10:10 AM",
            },
            {"first_name": "Alex", "last_name": "Kim", "dob": "1990-02-02", "carrier": "Aetna"},
            {"first_name": "Sam", "last_name": "Patel", "dob": "1988-03-09", "carrier": "Cigna"},
            {"first_name": "Dana", "last_name": "Cruz", "dob": "1995-02-14", "carrier": ""},
            {"first_name": "Robin", "last_name": "Ford", "dob": "1982-01-20", "carrier": "VSP"},
            {
                "first_name": "Chris",
                "last_name": "Lee",
                "dob": "1975-09-01",
                "carrier": "EyeMed",
                "existing_tab_status": "Approved",
                "existing_note": "12/15/26 EM E10. ID 999. -D",
            },
        ]
        filtered = schedule_watcher.filter_eyemed_eligible_patients(synthetic)
        self.assertEqual(
            [p["last_name"] for p in filtered],
            ["Roe", "Kim", "Patel", "Cruz"],
        )
        self.assertEqual(filtered[0]["appointment_date"], "2026-12-23")
        self.assertEqual(filtered[0]["appointment_time"], "10:10 AM")
        watcher_args = schedule_watcher.build_arg_parser().parse_args(
            ["--dry-run", "--pause-muse", "--no-pull-vcp"]
        )
        self.assertTrue(watcher_args.pause_muse)
        self.assertTrue(watcher_args.no_pull_vcp)
        self.assertFalse(watcher_args.no_pull_eyemed)
        self.assertFalse(watcher_args.no_write_tab_notes)
        watcher_ro = schedule_watcher.build_arg_parser().parse_args(["--no-write-tab-notes"])
        self.assertTrue(watcher_ro.no_write_tab_notes)


class TestMultiTokenPermutationSearch(unittest.TestCase):
    def test_permutation_search_recovers_compound_last_name_patient(self) -> None:
        calls: list[tuple[str, str]] = []
        row = SearchRowSummary(
            row_index=0,
            first_name="ALPHA BETA",
            last_name="DELTA EPSILON",
            dob=date(1991, 6, 15),
            member_id="90000000001",
            plan_name="Synthetic Plan",
        )
        plan = PlanBenefit(
            plan_name="Synthetic Plan",
            member_id="90000000001",
            exam=ExamBenefit(eligible=True, copay=10),
        )

        class _FakePermBackend:
            def ensure_signed_in(self, is_retry: bool = False) -> dict[str, str]:
                return {}

            def search_by_member_id(self, member_id: str, dos: date) -> list[SearchRowSummary]:
                return []

            def search_by_name_dob(
                self, first: str, last: str, dob: date, dos: date
            ) -> list[SearchRowSummary]:
                calls.append((first, last))
                if first == "Alpha" and last == "Delta Epsilon":
                    return [row]
                return []

            def extract_plan_from_row(self, r: SearchRowSummary) -> PlanBenefit:
                return plan

        runner = VerificationBatchRunner(_FakePermBackend(), verification_date=VERIF_DATE)
        patient = PatientInput(
            first_name="Alpha",
            last_name="Beta Gamma Delta Epsilon",
            dob=date(1991, 6, 15),
        )
        results = runner.run_batch([patient])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "eligible")
        self.assertEqual(calls[0], ("Al", "Be"))
        self.assertEqual(calls[1], ("Alpha", "Beta Gamma Delta Epsilon"))
        self.assertIn(("Alpha", "Epsilon"), calls)
        self.assertEqual(calls[-1], ("Alpha", "Delta Epsilon"))

    def test_reversed_prefix_fallback_recovers_swapped_name_patient(self) -> None:
        calls: list[tuple[str, str]] = []
        row = SearchRowSummary(
            row_index=0,
            first_name="JORDAN",
            last_name="AVERY",
            dob=date(1992, 4, 20),
            member_id="90000000010",
            plan_name="Synthetic Plan",
        )
        plan = PlanBenefit(
            plan_name="Synthetic Plan",
            member_id="90000000010",
            exam=ExamBenefit(eligible=True, copay=10),
        )

        class _FakeRevBackend:
            def ensure_signed_in(self, is_retry: bool = False) -> dict[str, str]:
                return {}

            def search_by_member_id(self, member_id: str, dos: date) -> list[SearchRowSummary]:
                return []

            def search_by_name_dob(
                self, first: str, last: str, dob: date, dos: date
            ) -> list[SearchRowSummary]:
                calls.append((first, last))
                if first == "Jo" and last == "Av":
                    return [row]
                return []

            def extract_plan_from_row(self, r: SearchRowSummary) -> PlanBenefit:
                return plan

        runner = VerificationBatchRunner(_FakeRevBackend(), verification_date=VERIF_DATE)
        patient = PatientInput(first_name="Avery", last_name="Jordan", dob=date(1992, 4, 20))
        results = runner.run_batch([patient])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "eligible")
        self.assertEqual(calls, [("Av", "Jo"), ("Avery", "Jordan"), ("Jo", "Av")])

    def test_account_locked_error_aborts_immediately_without_retry(self) -> None:
        from eyemed_verifier.runner import AccountLockedError

        attempts = 0

        class _LockedBackend:
            def ensure_signed_in(self, is_retry: bool = False) -> dict[str, str]:
                nonlocal attempts
                attempts += 1
                raise AccountLockedError("abnormal volume of search activity")

        runner = VerificationBatchRunner(_LockedBackend(), verification_date=VERIF_DATE)
        patient = PatientInput(first_name="Jane", last_name="Roe", dob=date(1985, 4, 12))
        with self.assertRaises(AccountLockedError):
            runner.run_batch([patient])
        self.assertEqual(attempts, 1)

    def test_medical_tab_detection_hardened_selectors_and_hidden_guard(self) -> None:
        from playwright.sync_api import sync_playwright
        from eyemed_verifier.formatter import evaluate_verification
        from eyemed_verifier.runner import PlaywrightEyeMedBackend
        from eyemed_verifier.selectors import DEFAULT_LIVE_SELECTORS

        def _build_html(tab_html: str) -> str:
            return f"""<!doctype html><html><body>
            <h1>Member Details</h1>
            <ul class="ui-tabs-nav">
              <li role="tab" class="ui-tabs-active" aria-selected="true"><a class="ui-tabs-anchor">Routine</a></li>
              {tab_html}
            </ul>
            <table class="info-table">
              <tr><td>Member Name:</td><td>Roe, Jane</td><td>Member ID:</td><td>55512345601</td></tr>
              <tr><td>Plan Name:</td><td>Acme Insight</td><td>Status:</td><td>Active</td></tr>
            </table>
            <table id="facetsElig">
              <tr><th>Service</th><th>Eligible</th><th>Next Eligible</th></tr>
              <tr><td>Exam</td><td>Yes</td><td></td></tr>
            </table>
            <table class="member-benefits-table">
              <tr><th>Service</th><th>In-Network</th></tr>
              <tr><td>Exam</td><td>$10 copay</td></tr>
              <tr><td>Frames</td><td>$150 allowance</td></tr>
              <tr><td>Single Vision</td><td>$20 copay</td></tr>
              <tr><td>Conventional Contact Lenses</td><td>$150 allowance</td></tr>
            </table>
            </body></html>"""

        patient = PatientInput(first_name="Jane", last_name="Roe", dob=date(1985, 4, 12))
        row = SearchRowSummary(
            row_index=0,
            first_name="Jane",
            last_name="Roe",
            member_id="55512345601",
            dob=date(1985, 4, 12),
            plan_name="Acme Insight",
            already_on_detail=True,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                backend = PlaywrightEyeMedBackend(page, selectors=DEFAULT_LIVE_SELECTORS)

                # 1. Non-role="tab" visible Medical anchor inside ul.ui-tabs-nav -> detected
                page.set_content(_build_html('<li><a class="ui-tabs-anchor">Medical</a></li>'))
                plan_vis = backend.extract_plan_from_row(row)
                self.assertTrue(plan_vis.medical_tab_present)
                res_vis = evaluate_verification(patient, [plan_vis], verification_date=VERIF_DATE)
                self.assertIn("Medical (diabetic) exam covered.", res_vis.appointment_note or "")

                # 2. Hidden display:none Medical tab -> NOT detected
                page.set_content(
                    _build_html('<li role="tab" style="display:none"><a class="ui-tabs-anchor">Medical</a></li>')
                )
                plan_hid = backend.extract_plan_from_row(row)
                self.assertFalse(plan_hid.medical_tab_present)
                res_hid = evaluate_verification(patient, [plan_hid], verification_date=VERIF_DATE)
                self.assertNotIn("Medical (diabetic) exam covered.", res_hid.appointment_note or "")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
