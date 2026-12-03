"""Tests for ClaimsWorkflowRunner state machine and local Playwright DOM backend."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from claims_workflow.models import (
    ClaimsRunReport,
    EyeMedClaimRecord,
    FilingExtractRow,
    IgnoreEntry,
    RevInvoice,
)
from claims_workflow.run_logger import RunLogger
from claims_workflow.runner import (
    ClaimSubmissionError,
    ClaimsWorkflowRunner,
    LiveDummyDataGuardError,
    NoActiveAssociationsError,
    OperatorStopError,
    PlaywrightClaimsBackend,
    ProviderLocationTimeoutError,
    SignInFailedError,
    TabStallError,
    UnconfirmedSelectorsError,
)
from claims_workflow.selectors import ClaimsPortalSelectors


class FakeClaimsBackend:
    """In-memory portal double for testing every §1–§3 runner rule & failure mode."""

    def __init__(self) -> None:
        self.no_assoc_failures_left = 0
        self.eyemed_logouts = 0
        self.eyemed_signins = 0
        self.tab_stalls_left = 0
        self.tab_closes = 0
        self.submitted_claims: list[dict[str, Any]] = []
        self.voided_claims: list[str] = []
        self.void_succeeds = True
        self.authorized_invoices: list[str] = []
        self.payments_recorded: list[tuple[str, Decimal, date, str]] = []
        self.existing_claims: dict[tuple[str, date], list[EyeMedClaimRecord]] = {}
        self.recheck_claims: dict[tuple[str, date], list[EyeMedClaimRecord]] = {}
        self.submit_error_for_patient: dict[str, ClaimSubmissionError] = {}
        self.vcp_by_patient: dict[str, FilingExtractRow] = {}
        self.assignment_group_results: dict[str, dict[str, Any]] = {}
        self.paid_assignment_claims: list[EyeMedClaimRecord] = []
        self.claim_number_tab_claims: list[EyeMedClaimRecord] = []
        self.provider_location_raises_timeout = False
        self.search_calls_by_patient: dict[str, int] = {}

    def ensure_eyemed_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self.eyemed_signins += 1
        if self.no_assoc_failures_left > 0:
            self.no_assoc_failures_left -= 1
            raise NoActiveAssociationsError("You currently have no active associations")
        return {"is_retry": is_retry}

    def logout_and_reset_eyemed(self) -> None:
        self.eyemed_logouts += 1

    def ensure_vcp_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"is_retry": is_retry}

    def ensure_rev_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        return {"is_retry": is_retry}

    def ensure_tab_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        if self.tab_stalls_left > 0:
            self.tab_stalls_left -= 1
            raise TabStallError("Site in use")
        return {"is_retry": is_retry}

    def close_tab_session(self) -> None:
        self.tab_closes += 1

    def search_eyemed_submitted_and_pending(
        self, patient_name: str, dos: date
    ) -> list[EyeMedClaimRecord]:
        count = self.search_calls_by_patient.get(patient_name, 0) + 1
        self.search_calls_by_patient[patient_name] = count
        if count > 1 and (patient_name, dos) in self.recheck_claims:
            return list(self.recheck_claims[(patient_name, dos)])
        return list(self.existing_claims.get((patient_name, dos), []))

    def search_eyemed_paid_assignment_claims(
        self, prefix: str = ""
    ) -> tuple[list[EyeMedClaimRecord], int]:
        return (list(self.paid_assignment_claims), len(self.paid_assignment_claims))

    def search_eyemed_claim_number_tab(self, status_filter: str = "Paid") -> dict[str, Any]:
        return {
            "claims": list(self.claim_number_tab_claims),
            "paid_count": len(self.claim_number_tab_claims),
            "pending_count": 0,
            "adjusted_count": 0,
        }

    def search_eyemed_provider_location(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> list[EyeMedClaimRecord]:
        if self.provider_location_raises_timeout:
            raise ProviderLocationTimeoutError("Updating... timed out")
        return []

    def lookup_vcp_detail(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> FilingExtractRow | None:
        return self.vcp_by_patient.get(patient_name)

    def lookup_assignment_group_search(self, plan_name: str) -> dict[str, Any]:
        return self.assignment_group_results.get(plan_name, {"resolved": False})

    def submit_assignment_claim(self, payload: dict[str, Any]) -> EyeMedClaimRecord:
        pat = payload["patient_name"]
        if pat in self.submit_error_for_patient:
            raise self.submit_error_for_patient[pat]
        self.submitted_claims.append(payload)
        idx = len(self.submitted_claims)
        return EyeMedClaimRecord(
            claim_number=f"20010000010{idx}",
            ref_number=f"90010000010{idx}",
            patient_name=pat,
            dos=payload["dos"],
            member_id=payload["member_id"],
            plan_type="assignment",
            group_id=payload["group_id"],
            status="Pending Payment",
            eyemed_paid=Decimal("45.00"),
            member_resp=Decimal("10.00"),
            discount=Decimal("45.00"),
        )

    def void_eyemed_claim(self, claim_number: str) -> bool:
        self.voided_claims.append(claim_number)
        return self.void_succeeds

    def authorize_rev_invoice(
        self,
        invoice_number: str,
        patient_name: str,
        dos: date,
        exam_code: str = "",
    ) -> bool:
        self.authorized_invoices.append(invoice_number)
        return True

    def record_rev_payment(
        self,
        invoice: RevInvoice,
        amount: Decimal,
        payment_date: date,
        payer: str = "Eyemed",
    ) -> tuple[bool, Decimal]:
        self.payments_recorded.append((invoice.invoice_number, amount, payment_date, payer))
        return (True, Decimal("0.00"))


class TestRunnerStateMachine(unittest.TestCase):
    def test_eyemed_no_active_associations_single_retry_and_second_failure(self) -> None:
        backend = FakeClaimsBackend()
        backend.no_assoc_failures_left = 1
        runner = ClaimsWorkflowRunner(backend, is_live_mode=False)
        runner.ensure_eyemed_ready()
        self.assertEqual(backend.eyemed_logouts, 1)
        self.assertEqual(backend.eyemed_signins, 2)

        backend2 = FakeClaimsBackend()
        backend2.no_assoc_failures_left = 2
        runner2 = ClaimsWorkflowRunner(backend2, is_live_mode=False)
        with self.assertRaises(SignInFailedError):
            runner2.ensure_eyemed_ready()

    def test_tab_stall_cooldown_and_second_failure(self) -> None:
        sleeps: list[float] = []
        backend = FakeClaimsBackend()
        backend.tab_stalls_left = 1
        runner = ClaimsWorkflowRunner(
            backend,
            is_live_mode=False,
            tab_cooldown_seconds=900.0,
            sleep_fn=sleeps.append,
        )
        runner.ensure_tab_ready_with_cooldown()
        self.assertEqual(backend.tab_closes, 1)
        self.assertEqual(sleeps, [900.0])

        backend2 = FakeClaimsBackend()
        backend2.tab_stalls_left = 2
        runner2 = ClaimsWorkflowRunner(
            backend2,
            is_live_mode=False,
            tab_cooldown_seconds=900.0,
            sleep_fn=sleeps.append,
        )
        with self.assertRaises(TabStallError):
            runner2.ensure_tab_ready_with_cooldown()

    def test_wrong_plan_auto_void_and_resubmit_and_void_failure_guard(self) -> None:
        backend = FakeClaimsBackend()
        dos = date(2026, 11, 20)
        prior_claim = EyeMedClaimRecord(
            claim_number="200100000050",
            patient_name="Doe, Jane",
            dos=dos,
            member_id="111",
            plan_type="assignment",
            group_id="1840207",
            status="Pending Payment",
            rev_invoice_number="344000050",
        )
        inv = RevInvoice("344000050", "Doe, Jane", dos, "Pending", payer="VSP", exam_code="92014")
        vcp = FilingExtractRow(
            "Doe, Jane",
            dos,
            plan_name="FAKE VSP",
            plan_id="1840328",
            carrier="VSP",
            member_id="111",
            auth="1",
            dob=date(1985, 4, 12),
            dob_source="vcp",
        )
        report = ClaimsRunReport(run_date=date(2026, 12, 1))
        runner = ClaimsWorkflowRunner(backend, is_live_mode=False)
        runner.run_void_and_resubmit_check([prior_claim], [inv], [vcp], report)

        self.assertEqual(backend.voided_claims, ["200100000050"])
        self.assertEqual(len(backend.submitted_claims), 1)
        self.assertEqual(backend.submitted_claims[0]["group_id"], "1840328")
        self.assertEqual(backend.authorized_invoices, ["344000050"])
        self.assertEqual(report.filed_claims[0].voided_claim_number, "200100000050")

        # If void fails, NEVER submit a duplicate!
        backend_fail = FakeClaimsBackend()
        backend_fail.void_succeeds = False
        report_fail = ClaimsRunReport(run_date=date(2026, 12, 1))
        runner_fail = ClaimsWorkflowRunner(backend_fail, is_live_mode=False)
        runner_fail.run_void_and_resubmit_check([prior_claim], [inv], [vcp], report_fail)
        self.assertEqual(len(backend_fail.submitted_claims), 0)
        self.assertEqual(len(report_fail.flags), 1)

    def test_uc_error_rechecks_and_not_submitted_recovery(self) -> None:
        backend = FakeClaimsBackend()
        dos = date(2026, 11, 20)
        inv1 = RevInvoice("344000010", "Doe, Jane", dos, "Pending", payer="Spectera", exam_code="92004", balance_due=Decimal("40.00"))
        inv2 = RevInvoice("344000011", "Smith, John", dos, "Pending", payer="Spectera", exam_code="92004", balance_due=Decimal("40.00"))
        ext1 = FilingExtractRow("Doe, Jane", dos, "SPECTERA A", "1840888", "Spectera", "M1", "AUTH1", date(1985, 1, 1), "vcp")
        ext2 = FilingExtractRow("Smith, John", dos, "SPECTERA A", "1840888", "Spectera", "M2", "AUTH2", date(1986, 2, 2), "vcp")

        # Doe fails with UC error and stays Not Submitted -> ErrorItem, no retry, Rev left Pending
        backend.submit_error_for_patient["Doe, Jane"] = ClaimSubmissionError(
            "Update UC Charges is failed.", step_name="Usual Charges", ref_number="900999", group_id="1840888"
        )
        # Smith fails with UC error, but re-check reveals it actually filed!
        backend.submit_error_for_patient["Smith, John"] = ClaimSubmissionError(
            "Update UC Charges is failed.", step_name="Usual Charges", ref_number="900998", group_id="1840888"
        )
        backend.recheck_claims[("Smith, John", dos)] = [
            EyeMedClaimRecord(
                "200100000777",
                ref_number="900998",
                patient_name="Smith, John",
                dos=dos,
                member_id="M2",
                group_id="1840888",
                status="Pending Payment",
            )
        ]

        report = ClaimsRunReport(run_date=date(2026, 12, 1))
        runner = ClaimsWorkflowRunner(backend, is_live_mode=False, as_of_date=date(2026, 12, 1))
        runner.run_filing([inv1, inv2], [inv1, inv2], [ext1, ext2], report)

        self.assertEqual(len(report.errors), 1)
        self.assertEqual(report.errors[0].patient_name, "Doe, Jane")
        self.assertEqual(report.errors[0].error_text, "Update UC Charges is failed.")
        self.assertEqual(len(report.filed_claims), 1)
        self.assertEqual(report.filed_claims[0].claim_number, "200100000777")
        self.assertEqual(backend.authorized_invoices, ["344000011"])

    def test_ignore_list_skips_cleanly_without_flags_and_provider_location_timeout_fallback(self) -> None:
        backend = FakeClaimsBackend()
        backend.provider_location_raises_timeout = True
        dos = date(2026, 11, 20)
        ignored_inv = RevInvoice("344000999", "Alpha, Beta", dos, "Authorized", payer="Eyemed", balance_due=Decimal("45.00"))
        other_inv = RevInvoice("344000888", "Gamma, Delta", dos, "Authorized", payer="Eyemed", balance_due=Decimal("45.00"))

        ignores = [
            IgnoreEntry(
                patient="Alpha, Beta",
                rev_invoice="344000999",
                reason="Office accepted variance",
                date="2026-12-01",
            )
        ]
        backend.claim_number_tab_claims = [
            EyeMedClaimRecord(
                "124600000999",
                patient_name="Alpha, Beta",
                dos=dos,
                plan_type="eyemed",
                status="Paid",
                eyemed_paid=Decimal("20.00"),
                rev_invoice_number="344000999",
            )
        ]
        report = ClaimsRunReport(run_date=date(2026, 12, 1))
        runner = ClaimsWorkflowRunner(backend, ignore_entries=ignores, is_live_mode=False, as_of_date=date(2026, 12, 1))
        runner.run_payments([ignored_inv, other_inv], report)

        self.assertEqual(len(backend.payments_recorded), 0)
        self.assertEqual(len(report.flags), 0)
        self.assertEqual(len(report.skipped_ignore), 1)

    def test_live_dummy_guard_unconfirmed_selectors_and_operator_stop(self) -> None:
        backend = FakeClaimsBackend()
        dos = date(2026, 11, 20)
        dummy_inv = RevInvoice("344000001", "Doe, Jane", dos, "Pending", payer="VSP", exam_code="92014")
        report = ClaimsRunReport(run_date=date(2026, 12, 1))

        # Live mode blocks fictitious/dummy data
        live_runner = ClaimsWorkflowRunner(backend, is_live_mode=True, as_of_date=date(2026, 12, 1))
        with self.assertRaises(LiveDummyDataGuardError):
            live_runner.run_filing([dummy_inv], [dummy_inv], [], report)

        # Operator stop mid-run halts immediately
        stop_runner = ClaimsWorkflowRunner(
            backend,
            is_live_mode=False,
            as_of_date=date(2026, 12, 1),
            stop_check=lambda: True,
        )
        with self.assertRaises(OperatorStopError):
            stop_runner.run_filing([dummy_inv], [dummy_inv], [], report)

        # Playwright backend blocks unconfirmed live URLs
        pw_backend = PlaywrightClaimsBackend(
            selectors=ClaimsPortalSelectors(confirmed_on_live_run=False),
            headless=True,
        )
        with self.assertRaises(UnconfirmedSelectorsError):
            pw_backend.ensure_eyemed_signed_in()


class TestPlaywrightLocalDomIntegration(unittest.TestCase):
    def test_local_mock_portals_end_to_end_dom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eyemed_login = root / "eyemed_home.html"
            eyemed_search = root / "eyemed_search.html"
            eyemed_group = root / "eyemed_group.html"
            vcp_page = root / "vcp.html"
            rev_page = root / "rev.html"

            eyemed_login.write_text(
                "<html><body><div id='eyemed-home'>Welcome Provider</div>"
                "<a href='eyemed_search.html'>Claims</a></body></html>",
                encoding="utf-8",
            )
            eyemed_search.write_text(
                f"""<html><body>
                <button data-tab='claim-number'>Claim Number</button>
                <input id='claim-number-filter' value='' />
                <button data-tab='assignment-claim'>Assignment Claim</button>
                <select id='assignment-status-select'><option value='Paid'>Paid</option></select>
                <button id='assignment-search-btn'>Search</button>
                <div class='claim-result-row' data-claim-number='124600000001' data-patient='Doe, Jane'
                     data-dos='2026-11-24' data-plan-type='eyemed' data-status='Paid'
                     data-payment-date='2026-11-30' data-paid='35.00' data-member-resp='10.00'></div>
                <div class='claim-result-row' data-claim-number='200100000050' data-patient='Doe, Jane'
                     data-dos='2026-11-20' data-plan-type='assignment' data-group-id='1840207'
                     data-status='Pending Payment'></div>
                <a href='#file' id='open-file-form'>File Assignment Claim</a>
                <input id='provider-name' /><input id='provider-address' />
                <input id='patient-name' /><input id='patient-dob' /><input id='service-dos' />
                <input id='member-id' /><input id='group-id' /><input id='exam-code' />
                <input id='diagnosis-code' /><input id='patient-gender' /><input id='patient-relation' />
                <input id='subscriber-name' /><input id='auth-number' /><input id='usual-charge' />
                <button id='submit-assignment-claim' onclick="
                    document.getElementById('confirmed-claim-number').textContent = '200100000888';
                    document.getElementById('confirmed-ref-number').textContent = '900100000888';
                ">Submit</button>
                <div id='claim-error-banner' style='display:none'></div>
                <div id='confirmed-claim-number'></div>
                <div id='confirmed-ref-number'></div>
                <button id='void-claim-btn' data-claim='200100000050' onclick="
                    document.getElementById('claim-detail-status').textContent = 'Voided';
                ">Void</button>
                <div id='claim-detail-status'>Pending Payment</div>
                <button data-tab='provider-location'>Provider Location</button>
                <button id='provider-location-search'>Search PL</button>
                <div id='provider-location-updating' class='updating-spinner'>Updating...</div>
                </body></html>""",
                encoding="utf-8",
            )
            eyemed_group.write_text(
                """<html><body>
                <input id='assignment-group-name-input' />
                <button id='assignment-group-search-btn' onclick="
                    document.getElementById('assignment-group-search-result').textContent = 'E10/45 Target Plan';
                    document.getElementById('assignment-group-search-result').setAttribute('data-plan-id', '1840328');
                ">Lookup</button>
                <div id='assignment-group-search-result'></div>
                </body></html>""",
                encoding="utf-8",
            )
            vcp_page.write_text(
                """<html><body>
                <div id='vcp-home'>TARGET OPTICAL - 9669</div>
                <button id='vcp-submitted-requests-refresh'>Submitted Requests</button>
                <span id='vcp-detail-dob'>04/12/1985</span>
                <span id='vcp-detail-member-id'>111111111111</span>
                <span id='vcp-detail-plan-name'>FAKE VSP TARGET</span>
                <span id='vcp-detail-plan-id'>1840328</span>
                <span id='vcp-detail-auth'>1</span>
                <span id='vcp-detail-eligible'>Eligible</span>
                </body></html>""",
                encoding="utf-8",
            )
            rev_page.write_text(
                """<html><body>
                <div id='rev-home'>RevolutionEHR</div>
                <input id='rev-invoice-search' />
                <select id='rev-invoice-status'>
                    <option value='Pending'>Pending</option>
                    <option value='Authorized'>Authorized</option>
                    <option value='PAID'>PAID</option>
                </select>
                <button id='rev-invoice-save'>Save</button>
                <button id='rev-invoice-reload'>Reload</button>
                <a id='rev-receive-payment-insurance'>Receive Payment for: Insurance</a>
                <select id='rev-payment-payer'><option value='Eyemed'>Eyemed</option></select>
                <input type='checkbox' data-invoice='344000101' />
                <input id='rev-payment-header-total' />
                <input id='rev-payment-date' />
                <select id='rev-payment-method'><option value='Check'>Check</option></select>
                <button id='rev-apply-payments' onclick="
                    document.getElementById('rev-invoice-balance').textContent = '$0.00';
                    document.getElementById('rev-invoice-status').value = 'PAID';
                    document.getElementById('rev-payment-history').textContent = 'Paid 344000101';
                ">Apply Payments</button>
                <button id='rev-save-pending'>Save as Pending</button>
                <div id='rev-invoice-balance'>$35.00</div>
                <div id='rev-payment-history'></div>
                </body></html>""",
                encoding="utf-8",
            )

            selectors = ClaimsPortalSelectors(
                eyemed_url=eyemed_login.as_uri(),
                eyemed_claim_search_url=eyemed_search.as_uri(),
                eyemed_assignment_group_search_url=eyemed_group.as_uri(),
                vcp_url=vcp_page.as_uri(),
                rev_url=rev_page.as_uri(),
                confirmed_on_live_run=True,
                provider_location_timeout_ms=300,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend.ensure_eyemed_signed_in()
                backend.ensure_vcp_signed_in()
                backend.ensure_rev_signed_in()

                vcp = backend.lookup_vcp_detail("Doe, Jane", date(2026, 11, 20))
                self.assertEqual(vcp.plan_id, "1840328")
                self.assertEqual(vcp.dob, date(1985, 4, 12))

                grp = backend.lookup_assignment_group_search("FAKE VSP TARGET")
                self.assertTrue(grp["resolved"])
                self.assertEqual(grp["plan_id"], "1840328")

                # Void + submit new claim
                self.assertTrue(backend.void_eyemed_claim("200100000050"))
                created = backend.submit_assignment_claim(
                    {
                        "provider_name": "David N. Nguyen",
                        "provider_address": "533 Coleman Ave, San Jose, CA 95110",
                        "patient_name": "Doe, Jane",
                        "dob": date(1985, 4, 12),
                        "dos": date(2026, 11, 20),
                        "member_id": "111111111111",
                        "group_id": "1840328",
                        "exam_code": "92014",
                        "diagnosis": "H52.13",
                        "gender": "Female",
                        "relation": "Self",
                        "subscriber_name": "",
                        "auth": "1",
                        "usual_charge": Decimal("100.00"),
                    }
                )
                self.assertEqual(created.claim_number, "200100000888")

                # Provider Location hangs on Updating... -> time-boxed timeout!
                with self.assertRaises(ProviderLocationTimeoutError):
                    backend.search_eyemed_provider_location("Doe, Jane", date(2026, 11, 20))

                # Rev authorize + payment Apply Payments verification
                self.assertTrue(
                    backend.authorize_rev_invoice("344000101", "Doe, Jane", date(2026, 11, 24), "92004")
                )
                inv = RevInvoice(
                    "344000101",
                    "Doe, Jane",
                    date(2026, 11, 24),
                    "Authorized",
                    payer="Eyemed",
                    balance_due=Decimal("35.00"),
                )
                paid_ok, bal_after = backend.record_rev_payment(
                    inv, Decimal("35.00"), date(2026, 11, 30)
                )
                self.assertTrue(paid_ok)
                self.assertEqual(bal_after, Decimal("0.00"))
            finally:
                backend.close()

    def test_persistent_user_data_dir_launches_and_closes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home.html"
            home.write_text("<html><body><div id='eyemed-home'>OK</div></body></html>", encoding="utf-8")
            profile_dir = root / "profile"
            selectors = ClaimsPortalSelectors(
                eyemed_url=home.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(
                selectors=selectors,
                headless=True,
                user_data_dir=profile_dir,
            )
            try:
                backend.ensure_eyemed_signed_in()
                self.assertTrue(profile_dir.exists())
            finally:
                backend.close()


if __name__ == "__main__":
    unittest.main()
