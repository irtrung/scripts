"""Tests for ClaimsWorkflowRunner state machine and local Playwright DOM backend."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

from claims_workflow.models import (
    ClaimsRunReport,
    EyeMedClaimRecord,
    FilingExtractRow,
    IgnoreEntry,
    ProviderInfo,
    RevInvoice,
)
from claims_workflow.rules import build_filing_payload
from claims_workflow.run_logger import RunLogger
from claims_workflow.runner import (
    ClaimSubmissionError,
    ClaimsWorkflowRunner,
    DryRunWriteBlockedError,
    LiveDummyDataGuardError,
    NoActiveAssociationsError,
    OperatorStopError,
    PlaywrightClaimsBackend,
    ProviderLocationTimeoutError,
    SignInFailedError,
    TabStallError,
    UnconfirmedSelectorsError,
    _compute_vcp_search_windows,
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
        self.payment_batches_recorded: list[tuple[str, date, list[tuple[str, Decimal]]]] = []
        self.rev_invoice_details: dict[str, dict[str, Any]] = {}
        self.pending_assignment_claims: list[EyeMedClaimRecord] = []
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

    def fetch_rev_invoice_details(self, invoice: RevInvoice) -> dict[str, Any]:
        return self.rev_invoice_details.get(invoice.invoice_number, {})

    def record_rev_payment_batch(
        self,
        payer: str,
        payment_date: date,
        items: list[tuple[RevInvoice, Decimal]],
    ) -> dict[str, tuple[bool, Decimal]]:
        self.payment_batches_recorded.append(
            (payer, payment_date, [(inv.invoice_number, amt) for inv, amt in items])
        )
        for inv, amt in items:
            self.payments_recorded.append((inv.invoice_number, amt, payment_date, payer))
        return {inv.invoice_number: (True, Decimal("0.00")) for inv, _amt in items}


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

        # Dry-run backend blocks all write methods directly
        pw_dry = PlaywrightClaimsBackend(
            selectors=ClaimsPortalSelectors(confirmed_on_live_run=False),
            headless=True,
            dry_run=True,
        )
        with self.assertRaises(DryRunWriteBlockedError):
            pw_dry.submit_assignment_claim({})
        with self.assertRaises(DryRunWriteBlockedError):
            pw_dry.void_eyemed_claim("200100000001")
        with self.assertRaises(DryRunWriteBlockedError):
            pw_dry.authorize_rev_invoice("344000001", "Alpha, Beta", dos)
        with self.assertRaises(DryRunWriteBlockedError):
            pw_dry.record_rev_payment_batch("Eyemed", dos, [])

    def test_duplicate_wrong_plan_voids_first_and_right_plan_authorizes(self) -> None:
        backend = FakeClaimsBackend()
        dos = date(2026, 11, 20)
        # Wrong-plan existing claim (1840207 vs VCP 1840328) + right-plan existing claim (1840328)
        inv_wrong = RevInvoice("344000061", "Alpha, Beta", dos, "Pending", payer="VSP", exam_code="92014")
        inv_right = RevInvoice("344000062", "Gamma, Delta", dos, "Pending", payer="VSP", exam_code="92004")

        backend.existing_claims[("Alpha, Beta", dos)] = [
            EyeMedClaimRecord("200100000061", patient_name="Alpha, Beta", dos=dos, group_id="1840207", status="Pending Payment")
        ]
        backend.existing_claims[("Gamma, Delta", dos)] = [
            EyeMedClaimRecord("200100000062", patient_name="Gamma, Delta", dos=dos, group_id="1840328", status="Pending Payment")
        ]
        ext_wrong = FilingExtractRow("Alpha, Beta", dos, "FAKE VSP", "1840328", "VSP", "M1", "1", date(1985, 1, 1), "vcp")
        ext_right = FilingExtractRow("Gamma, Delta", dos, "FAKE VSP", "1840328", "VSP", "M2", "1", date(1986, 2, 2), "vcp")

        report = ClaimsRunReport(run_date=date(2026, 12, 1))
        runner = ClaimsWorkflowRunner(backend, is_live_mode=False, as_of_date=date(2026, 12, 1))
        runner.run_filing([inv_wrong, inv_right], [inv_wrong, inv_right], [ext_wrong, ext_right], report)

        self.assertEqual(backend.voided_claims, ["200100000061"])
        self.assertEqual(len(backend.submitted_claims), 1)
        self.assertEqual(backend.submitted_claims[0]["group_id"], "1840328")
        self.assertEqual(backend.authorized_invoices, ["344000061", "344000062"])
        self.assertEqual(len(report.already_filed), 1)
        self.assertEqual(report.already_filed[0].patient_name, "Gamma, Delta")

    def test_rev_invoice_enrichment_batched_payments_dry_run_and_supervised(self) -> None:
        backend = FakeClaimsBackend()
        dos = date(2026, 11, 20)
        # Missing exam_code in CSV -> fetched from Rev invoice page (never defaulted to 92004)
        inv_missing = RevInvoice(
            "344000070",
            "Alpha, Beta",
            dos,
            "Pending",
            payer="VSP",
            exam_code="",
            missing_fields=["exam_code", "gender"],
        )
        backend.rev_invoice_details["344000070"] = {"exam_code": "92014", "gender": "Male"}
        ext = FilingExtractRow("Alpha, Beta", dos, "FAKE VSP", "1840328", "VSP", "M1", "1", date(1985, 1, 1), "vcp")

        # 1. Dry-run performs zero writes and records PlannedAction
        dry_report = ClaimsRunReport(run_date=date(2026, 12, 1))
        dry_runner = ClaimsWorkflowRunner(backend, is_live_mode=False, dry_run=True, as_of_date=date(2026, 12, 1))
        dry_runner.run_filing([inv_missing], [inv_missing], [ext], dry_report)
        self.assertEqual(len(backend.submitted_claims), 0)
        self.assertEqual(len(backend.authorized_invoices), 0)
        self.assertTrue(dry_report.is_dry_run)
        self.assertEqual(len(dry_report.dry_run_actions), 1)
        self.assertEqual(inv_missing.exam_code, "92014")

        # 2. Supervised decline skips write cleanly
        sup_report = ClaimsRunReport(run_date=date(2026, 12, 1))
        sup_runner = ClaimsWorkflowRunner(
            backend,
            is_live_mode=False,
            supervised=True,
            confirm_fn=lambda _msg: False,
            as_of_date=date(2026, 12, 1),
        )
        sup_runner.run_filing([inv_missing], [inv_missing], [ext], sup_report)
        self.assertEqual(len(backend.submitted_claims), 0)
        self.assertTrue(any("Declined in supervised mode" in o.message for o in sup_report.still_open))

        # 3. Batched payment posting combines multiple invoices into one payment batch
        auth1 = RevInvoice("344000301", "Alpha, Beta", date(2026, 11, 24), "Authorized", payer="Eyemed", exam_code="92004", balance_due=Decimal("35.00"))
        auth2 = RevInvoice("344000302", "Gamma, Delta", date(2026, 11, 24), "Authorized", payer="Eyemed", exam_code="92014", balance_due=Decimal("45.00"))
        backend.claim_number_tab_claims = [
            EyeMedClaimRecord("124600000301", patient_name="Alpha, Beta", dos=date(2026, 11, 24), plan_type="eyemed", status="Paid", payment_date=date(2026, 11, 30), eyemed_paid=Decimal("35.00")),
            EyeMedClaimRecord("124600000302", patient_name="Gamma, Delta", dos=date(2026, 11, 24), plan_type="eyemed", status="Paid", payment_date=date(2026, 11, 30), eyemed_paid=Decimal("35.00")),
        ]
        pay_report = ClaimsRunReport(run_date=date(2026, 12, 1))
        pay_runner = ClaimsWorkflowRunner(backend, is_live_mode=False, as_of_date=date(2026, 12, 1))
        pay_runner.run_payments([auth1, auth2], pay_report)
        self.assertEqual(len(backend.payment_batches_recorded), 1)
        payer, pdate, batch_items = backend.payment_batches_recorded[0]
        self.assertEqual(payer, "Eyemed")
        self.assertEqual(pdate, date(2026, 11, 30))
        self.assertEqual(len(batch_items), 2)
        self.assertEqual(len(pay_report.payments_recorded), 2)

    def test_tab_dependent_inherits_subscriber_vcp_plan(self) -> None:
        backend = FakeClaimsBackend()
        vcp_lookups: list[str] = []

        def fake_lookup_vcp(patient_name: str, dos: date, member_id: str = "") -> FilingExtractRow | None:
            vcp_lookups.append(patient_name)
            if patient_name == "Subscriber, Fake":
                return FilingExtractRow(
                    patient_name="Subscriber, Fake",
                    dos=dos,
                    carrier="VSP",
                    plan_name="VSP EXAM $50 ALLOW $10 CPY TARGET",
                    plan_id="1840189",
                    member_id="SUB-MEM-99",
                    auth="1",
                    dob=date(1980, 1, 1),
                    dob_source="vcp",
                    vcp_eligible=True,
                )
            return None

        backend.lookup_vcp_detail = fake_lookup_vcp  # type: ignore[method-assign]
        backend.lookup_tab_plan_detail = lambda name, dos, carrier="": {  # type: ignore[attr-defined]
            "vcp_alt_name": "",
            "dob": date(2012, 6, 15),
            "extract_row": FilingExtractRow(
                patient_name=name,
                dos=dos,
                carrier="VSP",
                plan_name="VSP EXAM $45 ALLOW $10 CPY TARGET",
                plan_id="1840328",
                member_id="DEP-MEM-12",
                auth="1",
                dob=date(2012, 6, 15),
                dob_source="tab",
                subscriber_name="Subscriber, Fake",
                is_dependent=True,
                vcp_eligible=True,
            ),
        }

        inv = RevInvoice(
            "344000888",
            "Child, Fake",
            date(2026, 12, 19),
            "Pending",
            payer="VSP",
            exam_code="92004",
            gender="Female",
        )
        runner = ClaimsWorkflowRunner(backend, is_live_mode=False, as_of_date=date(2026, 12, 23))
        report = ClaimsRunReport(run_date=date(2026, 12, 23))
        runner.run_filing([inv], [inv], [], report)

        self.assertEqual(vcp_lookups, ["Child, Fake", "Subscriber, Fake"])
        self.assertEqual(len(backend.submitted_claims), 1)
        submitted = backend.submitted_claims[0]
        self.assertEqual(submitted["group_id"], "1840189")
        self.assertEqual(submitted["plan_name"], "VSP EXAM $50 ALLOW $10 CPY TARGET")
        self.assertEqual(submitted["dob"], date(2012, 6, 15))
        self.assertEqual(submitted["relation"], "Dependent")
        self.assertEqual(submitted["subscriber_name"], "Subscriber, Fake")
        self.assertEqual(submitted["member_id"], "DEP-MEM-12")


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

    def test_realistic_live_dom_datatables_assignment_form_vcp_and_batched_rev_payment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eyemed_home = root / "eyemed_home.html"
            eyemed_claims = root / "eyemed_claims.html"
            eyemed_assign = root / "eyemed_assign.html"
            vcp_sub = root / "vcp_submitted.html"
            vcp_detail = root / "vcp_detail.html"
            rev_pay = root / "rev_pay.html"

            eyemed_home.write_text(
                "<html><body><div id='eyemed-home'>Home</div>"
                "<a href='eyemed_claims.html'>Claims</a></body></html>",
                encoding="utf-8",
            )
            eyemed_claims.write_text(
                """<html><body>
                <a href='#' data-tab='claim-number'>Claim Number</a>
                <input id='facetsClaimSearchResults_filter_input' />
                <a href='#' data-tab='assignment-claim'>Assignment Claim</a>
                <select id='claimStatus'><option value='Paid'>Paid</option><option value='Pending Payment'>Pending Payment</option></select>
                <button id='search' name='_eventId_showSearchResults'>Search</button>
                <select name='facetsClaimSearchResults_length'><option value='10'>10</option><option value='100'>100</option></select>
                <div id='facetsClaimSearchResults_info'>Showing 1 to 2 of 2 entries</div>
                <table id='facetsClaimSearchResults'>
                    <thead><tr>
                        <th>Claim #</th><th>Ref #</th><th>Patient Name</th><th>Date of Service</th>
                        <th>Member ID</th><th>Group ID</th><th>Claim Status</th>
                        <th>Payment Date</th><th>EyeMed Paid</th><th>Member Resp</th>
                    </tr></thead>
                    <tbody>
                        <tr>
                            <td>124600000401</td><td>900401</td><td>Alpha, Beta</td><td>11/24/2026</td>
                            <td>MEM1</td><td>1840328</td><td>Paid</td>
                            <td>11/30/2026</td><td>$35.00</td><td>$10.00</td>
                        </tr>
                        <tr>
                            <td>200100000402</td><td>900402</td><td>Gamma, Delta</td><td>11/20/2026</td>
                            <td>MEM2</td><td>1840207</td><td>Pending Payment</td>
                            <td></td><td>$0.00</td><td>$0.00</td>
                        </tr>
                    </tbody>
                </table>
                </body></html>""",
                encoding="utf-8",
            )
            eyemed_assign.write_text(
                f"""<html><body>
                <form id='assignmentPlanModel'>
                    <select id='selectProviderId'><option value='1'>David N. Nguyen</option></select>
                    <select id='selectLocationOption'><option value='1'>533 Coleman Ave</option></select>
                    <input id='dateOfService' />
                    <input id='planName' />
                    <button type='button' id='submit' name='_eventId_search'>Search</button>
                </form>
                <table id='facetsGroupResults'>
                    <thead><tr><th>Group Name</th><th>Group Alias</th><th>Group ID</th><th>Group Type</th><th>Carrier</th></tr></thead>
                    <tbody><tr data-plan-id='1840328'><td><a href='#'>FAKE VSP TARGET</a></td><td>VSP</td><td>1840328</td><td>Assignment</td><td>VSP</td></tr></tbody>
                </table>
                <button id='createAssignmentClaim' name='_eventId_createAssignmentClaim'
                    onclick="document.getElementById('facetsGroupAssignmentClaimModel').style.display='block'">Create</button>
                <form id='facetsGroupAssignmentClaimModel' style='display:none'>
                    <input type='checkbox' id='examEligible' />
                    <input id='patientFirstName' /><input id='patientLastName' />
                    <input id='patientDateOfBirth' /><input id='patientCustomerNum' />
                    <select id='examFiling'><option value='92014'>92014</option><option value='92004'>92004</option></select>
                    <select id='patientGenderKey'><option value='F'>Female</option><option value='M'>Male</option></select>
                    <select id='selectPatientRelation'><option value='Self'>Self</option></select>
                    <input id='authNumber' />
                    <input type='submit' name='_eventId_createClaim' onclick="event.preventDefault();
                        document.getElementById('confirmed-claim-number').textContent='200100000999';
                        document.getElementById('confirmed-ref-number').textContent='900100000999';" />
                </form>
                <div id='confirmed-claim-number'></div>
                <div id='confirmed-ref-number'></div>
                </body></html>""",
                encoding="utf-8",
            )
            vcp_detail.write_text(
                """<html><body>
                <div id='benefitDetailsModel'>
                    <div class='benefit_det_container'>
                        <div><label class='bold'>Date of Birth :</label><label>04/12/1985</label></div>
                        <div><label class='bold'>Authorization ID :</label><label>AUTH-VCP-88</label></div>
                        <div><label class='bold'>Subscriber :</label><label>Alpha, Beta</label></div>
                    </div>
                    <label id='planName'>FAKE VSP TARGET</label>
                    <label id='planId'>1840328</label>
                    <label id='memberValue'>MEM1</label>
                    <div id='eligibility'>Eligible</div>
                </div>
                </body></html>""",
                encoding="utf-8",
            )
            vcp_sub.write_text(
                f"""<html><body>
                <div id='vcp-home'>TARGET OPTICAL - 9669</div>
                <table id='submittedRequest'><tbody>
                    <tr>
                        <td>REQ-1</td><td>OK</td><td>Alpha, Beta</td><td>VSP</td><td>9669</td>
                        <td><a href='{vcp_detail.as_uri()}'>Completed</a></td>
                    </tr>
                </tbody></table>
                </body></html>""",
                encoding="utf-8",
            )
            rev_pay.write_text(
                """<html><body>
                <div id='rev-home'>RevolutionEHR</div>
                <a id='rev-receive-payment-insurance'>Insurance</a>
                <input placeholder='Filter by Payer Name' />
                <li role='option'>Eyemed</li>
                <div class='ag-row'><span>344000501</span><input type='checkbox' /></div>
                <div class='ag-row'><span>344000502</span><input type='checkbox' /></div>
                <input id='rev-payment-header-total' />
                <input placeholder='mm/dd/yyyy' />
                <input placeholder='Select Method' />
                <li role='option'>Check</li>
                <button onclick="
                    document.querySelectorAll('.bal').forEach(el => el.textContent = '$0.00');
                    document.getElementById('rev-invoice-status').value = 'PAID';
                    document.getElementById('rev-payment-history').textContent = '344000501 344000502';
                ">Apply Payments</button>
                <select id='rev-invoice-status'><option value='Authorized'>Authorized</option><option value='PAID'>PAID</option></select>
                <div id='rev-invoice-balance' class='bal' data-invoice='344000501'>$35.00</div>
                <div id='rev-invoice-balance' class='bal' data-invoice='344000502'>$45.00</div>
                <div id='rev-payment-history'></div>
                </body></html>""",
                encoding="utf-8",
            )

            selectors = ClaimsPortalSelectors(
                eyemed_url=eyemed_home.as_uri(),
                eyemed_claim_search_url=eyemed_claims.as_uri(),
                eyemed_assignment_group_search_url=eyemed_assign.as_uri(),
                eyemed_assignment_file_nav="a[href='nonexistent']",
                vcp_url=vcp_sub.as_uri(),
                rev_url=rev_pay.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend.ensure_eyemed_signed_in()
                backend.ensure_vcp_signed_in()
                backend.ensure_rev_signed_in()

                # DataTables parsing
                pending_assign = backend.search_eyemed_pending_assignment_claims()
                self.assertEqual(len(pending_assign), 1)
                self.assertEqual(pending_assign[0].claim_number, "200100000402")
                self.assertEqual(pending_assign[0].group_id, "1840207")

                paid_assign, total_paid = backend.search_eyemed_paid_assignment_claims()
                self.assertEqual(total_paid, 2)
                self.assertEqual(len(paid_assign), 1)
                self.assertEqual(paid_assign[0].eyemed_paid, Decimal("35.00"))

                # Assignment Groups -> Form with First/Last split & <select>
                backend._eyemed_page.goto(eyemed_assign.as_uri(), wait_until="domcontentloaded")
                created = backend.submit_assignment_claim(
                    {
                        "provider_name": "David N. Nguyen",
                        "provider_address": "533 Coleman Ave, San Jose, CA 95110",
                        "patient_name": "Alpha, Beta",
                        "dob": date(1985, 4, 12),
                        "dos": date(2026, 11, 20),
                        "member_id": "MEM1",
                        "group_id": "1840328",
                        "plan_name": "FAKE VSP TARGET",
                        "exam_code": "92014",
                        "diagnosis": "H52.13",
                        "gender": "Female",
                        "relation": "Self",
                        "subscriber_name": "",
                        "auth": "1",
                        "usual_charge": Decimal("100.00"),
                    }
                )
                self.assertEqual(created.claim_number, "200100000999")
                self.assertEqual(backend._eyemed_page.locator("#patientFirstName").input_value(), "Beta")
                self.assertEqual(backend._eyemed_page.locator("#patientLastName").input_value(), "Alpha")

                # VCP Submitted Requests -> #benefitDetailsModel
                vcp_res = backend.lookup_vcp_detail("Alpha, Beta", date(2026, 11, 20))
                self.assertIsNotNone(vcp_res)
                self.assertEqual(vcp_res.plan_id, "1840328")
                self.assertEqual(vcp_res.auth, "AUTH-VCP-88")
                self.assertEqual(vcp_res.dob, date(1985, 4, 12))

                # Rev batched payment across 2 AG-Grid rows
                inv1 = RevInvoice("344000501", "Alpha, Beta", date(2026, 11, 24), "Authorized", balance_due=Decimal("35.00"))
                inv2 = RevInvoice("344000502", "Gamma, Delta", date(2026, 11, 24), "Authorized", balance_due=Decimal("45.00"))
                batch_res = backend.record_rev_payment_batch(
                    "Eyemed", date(2026, 11, 30), [(inv1, Decimal("35.00")), (inv2, Decimal("45.00"))]
                )
                self.assertEqual(batch_res["344000501"], (True, Decimal("0.00")))
                self.assertEqual(batch_res["344000502"], (True, Decimal("0.00")))
                self.assertEqual(
                    backend._rev_page.locator("#rev-payment-header-total").input_value(),
                    "80.00",
                )
            finally:
                backend.close()

    def test_eyemed_claim_detail_extraction_and_return(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            detail_html = root / "eyemed_detail.html"
            search_html = root / "eyemed_search_detail.html"

            detail_html.write_text(
                f"""<html><body>
                <form id='claimSearchForm'>
                    <table>
                        <tr><th>Claim Number:</th><td>124600000401</td></tr>
                        <tr><th>Claim Status:</th><td id='orderDetailClaimStatus'>Paid</td></tr>
                        <tr><th>Disbursement ID:</th><td>DISB-2026-77</td></tr>
                        <tr><th>Payment Date:</th><td>11/30/2026</td></tr>
                    </table>
                    <table>
                        <thead><tr>
                            <th>Vision Care Service</th><th>Total Charges</th><th>Contractual Write-Off</th>
                            <th>Covered Charges</th><th>Insurance Payment</th><th>Member Resp</th><th>Total</th>
                        </tr></thead>
                        <tbody>
                            <tr><td>92004</td><td>$100.00</td><td>-$55.00</td><td>$45.00</td><td>$35.00</td><td>$10.00</td><td>$45.00</td></tr>
                            <tr><td>Total</td><td>$100.00</td><td>-$55.00</td><td>$45.00</td><td>$35.00</td><td>$10.00</td><td>$45.00</td></tr>
                        </tbody>
                    </table>
                    <input type='submit' name='_eventId_return' value='Return'
                        onclick="event.preventDefault(); window.location.href='{search_html.as_uri()}';" />
                </form>
                </body></html>""",
                encoding="utf-8",
            )
            search_html.write_text(
                f"""<html><body>
                <div id='eyemed-home'>Home</div>
                <table id='facetsClaimSearchResults'>
                    <thead><tr><th>Claim Num.</th><th>Member Name</th><th>Date of Service</th><th>Claim Status</th></tr></thead>
                    <tbody><tr>
                        <td><a href='{detail_html.as_uri()}'>124600000401</a></td>
                        <td>Alpha, Beta</td><td>11/24/2026</td><td>Paid</td>
                    </tr></tbody>
                </table>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                eyemed_url=search_html.as_uri(),
                eyemed_claim_search_url=search_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend.ensure_eyemed_signed_in()
                summary = EyeMedClaimRecord(
                    claim_number="124600000401",
                    patient_name="Alpha, Beta",
                    dos=date(2026, 11, 24),
                    plan_type="eyemed",
                    status="Paid",
                )
                enriched = backend.fetch_eyemed_claim_detail(summary)
                self.assertEqual(enriched.eyemed_paid, Decimal("35.00"))
                self.assertEqual(enriched.member_resp, Decimal("10.00"))
                self.assertEqual(enriched.discount, Decimal("-55.00"))
                self.assertEqual(enriched.usual_charge, Decimal("100.00"))
                self.assertEqual(enriched.disbursement_id, "DISB-2026-77")
                self.assertEqual(enriched.payment_date, date(2026, 11, 30))
                self.assertEqual(enriched.status, "Paid")
                self.assertIn("eyemed_search_detail.html", backend._eyemed_page.url)
            finally:
                backend.close()

    def test_vcp_search_windows_enforce_6_day_max_and_cover_dos(self) -> None:
        today = date(2026, 12, 16)
        recent_bucket = (date(2026, 12, 13), date(2026, 12, 16))
        for d in (date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)):
            wins = _compute_vcp_search_windows(d, today)
            self.assertEqual(wins[0], recent_bucket)
            for start_d, end_d in wins:
                self.assertLessEqual((end_d - start_d).days, 3)
                self.assertGreaterEqual(end_d, start_d)

        mid_bucket = (date(2026, 12, 10), date(2026, 12, 13))
        for d in (date(2026, 12, 11), date(2026, 12, 12)):
            wins = _compute_vcp_search_windows(d, today)
            self.assertEqual(wins[0], mid_bucket)
            self.assertIn(recent_bucket, wins)

        boundary_wins = _compute_vcp_search_windows(date(2026, 12, 10), today)
        self.assertIn((date(2026, 12, 7), date(2026, 12, 10)), boundary_wins)
        self.assertIn(recent_bucket, boundary_wins)

        older_dos = date(2026, 11, 7)
        older_windows = _compute_vcp_search_windows(older_dos, today)
        for start_d, end_d in older_windows:
            self.assertLessEqual((end_d - start_d).days, 3)
        self.assertTrue(any(start_d <= older_dos <= end_d for start_d, end_d in older_windows))
        self.assertIn(recent_bucket, older_windows)

    def test_vcp_post_login_store_id_9669_autofill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_html = root / "vcp_store.html"
            home_html = root / "vcp_home.html"
            home_html.write_text(
                "<html><body><a href='/luxvisioncare/submittedrequest.emvc'>Submitted Requests</a></body></html>",
                encoding="utf-8",
            )
            store_html.write_text(
                f"""<html><body>
                <form onsubmit="event.preventDefault();
                    if (document.getElementById('storeExternalID').value === '9669') {{
                        window.location.href = '{home_html.as_uri()}';
                    }}">
                    <input id='storeExternalID' name='storeExternalID' type='text' />
                    <button id='setStore' type='submit'>Set Store</button>
                </form>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                vcp_url=store_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(
                selectors=selectors, headless=True, manual_signin_timeout_ms=3000
            )
            try:
                with patch("claims_workflow.runner._load_vcp_vault_credentials", return_value=None):
                    res = backend.ensure_vcp_signed_in()
                self.assertEqual(res["two_factor_observed"], False)
                self.assertIn("vcp_home.html", backend._vcp_page.url)
            finally:
                backend.close()

    def test_vcp_date_span_search_and_unmatched_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub_html = root / "vcp_submitted.html"
            # Mock submittedrequest.emvc: initial view shows only Incomplete row;
            # searching with #datepickerfrom + #datepickerto + #MainContentbtnSearch reveals Completed row in modal.
            sub_html.write_text(
                """<html><body>
                <div id='vcp-home'>TARGET OPTICAL - 9669</div>
                <input id='datepickerfrom' value='12/15/2026' />
                <input id='datepickerto' value='12/16/2026' />
                <span id='search-clicks'>0</span>
                <button id='MainContentbtnSearch' onclick="
                    var c = document.getElementById('search-clicks');
                    c.textContent = String(parseInt(c.textContent, 10) + 1);
                    var tbody = document.querySelector('#submittedRequest tbody');
                    tbody.innerHTML = '<tr><td>REQ-1</td><td>OK</td><td>Alpha, Beta</td><td>VSP</td><td>9669</td><td><a href=\\'#\\' onclick=\\'openDetail(); return false;\\'>Completed</a></td></tr>';
                ">Search</button>
                <table id='submittedRequest'><tbody>
                    <tr><td>REQ-0</td><td>ERR</td><td>Alpha, Beta</td><td>VSP</td><td>9669</td><td><a href='#' onclick="document.getElementById('clicked-incomplete').textContent='YES'; return false;">Incomplete</a></td></tr>
                </tbody></table>
                <div id='clicked-incomplete'>NO</div>
                <div id='benefitDetailsModel' style='display:none'>
                    <div class='benefit_det_container'>
                        <div><label class='bold'>Date of Birth :</label><label>04/12/1985</label></div>
                        <div><label class='bold'>Authorization ID :</label><label>AUTH-DATE-99</label></div>
                        <div><label class='bold'>Subscriber :</label><label>Alpha, Beta</label></div>
                    </div>
                    <label id='planName'>FAKE VSP TARGET</label>
                    <label id='planId'>1840328</label>
                    <input id='memberValue' type='hidden' value='MEM-999' />
                    <label id='eligibility'>Eligible</label>
                </div>
                <button class='ui-dialog-titlebar-close' style='display:none'
                    onclick="document.getElementById('benefitDetailsModel').style.display='none'; this.style.display='none';">X</button>
                <script>
                function openDetail() {
                    document.getElementById('benefitDetailsModel').style.display = 'block';
                    document.querySelector('.ui-dialog-titlebar-close').style.display = 'inline-block';
                }
                </script>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                vcp_url=sub_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend.ensure_vcp_signed_in()
                matched = backend.lookup_vcp_detail("Alpha, Beta", date(2026, 12, 12))
                self.assertIsNotNone(matched)
                self.assertEqual(matched.plan_id, "1840328")
                self.assertEqual(matched.member_id, "MEM-999")
                self.assertEqual(matched.auth, "AUTH-DATE-99")
                self.assertEqual(matched.dob, date(1985, 4, 12))
                self.assertEqual(backend._vcp_page.locator("#clicked-incomplete").inner_text(), "NO")

                unmatched = backend.lookup_vcp_detail("Missing, Patient", date(2026, 12, 12))
                self.assertIsNone(unmatched)
                clicks_after_first_miss = int(
                    backend._vcp_page.locator("#search-clicks").inner_text()
                )
                unmatched2 = backend.lookup_vcp_detail("Missing, Patient Two", date(2026, 12, 12))
                self.assertIsNone(unmatched2)
                clicks_after_second_miss = int(
                    backend._vcp_page.locator("#search-clicks").inner_text()
                )
                self.assertEqual(clicks_after_second_miss, clicks_after_first_miss)
            finally:
                backend.close()

    def test_rev_auto_clear_concurrent_sessions_and_delayed_invoice_cpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rev_html = root / "rev_session_and_invoice.html"
            rev_html.write_text(
                """<html><body>
                <form id='login-form' onsubmit="event.preventDefault();
                    document.getElementById('login-form').style.display='none';
                    document.getElementById('session-modal').style.display='block';">
                    <input type='text' value='tobiller' />
                    <input type='password' value='secret123' />
                    <button type='submit'>Login</button>
                </form>
                <div id='session-modal' class='modal' style='display:none'>
                    <p>You have other live sessions active. Would you like to clear them?</p>
                    <button class='btn btn-primary' onclick="
                        document.getElementById('session-modal').style.display='none';
                        document.getElementById('rev-home').style.display='block';
                        setTimeout(function() {
                            document.getElementById('inv-lines').textContent = '92014 Comprehensive Exam';
                        }, 900);
                    ">Clear Other Live Sessions</button>
                </div>
                <div id='rev-home' style='display:none'>
                    <a href='#/accounting'>Accounting</a>
                    <div id='inv-lines'></div>
                </div>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                rev_url=rev_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(
                selectors=selectors, headless=True, manual_signin_timeout_ms=8000
            )
            try:
                res = backend.ensure_rev_signed_in()
                self.assertEqual(res["two_factor_observed"], False)
                self.assertEqual(
                    backend._rev_page.locator("#session-modal").is_visible(), False
                )
                details = backend.fetch_rev_invoice_details(
                    RevInvoice("345894209", "Alpha, Beta", date(2026, 12, 12), "Pending")
                )
                self.assertEqual(details.get("exam_code"), "92014")
            finally:
                backend.close()

    def test_rev_clear_active_sessions_anchor_link_and_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rev_html = root / "rev_clear_anchor.html"
            rev_html.write_text(
                """<html><body>
                <div id='session-alert' class='alert' style='display:none'>
                    Browser detected other active sessions of RevolutionEHR.
                    <a href='#' id='clear-sessions-link' onclick="
                        event.preventDefault();
                        window.__sessionsCleared = true;
                        document.getElementById('session-alert').style.display='none';
                    ">Click here to clear all active sessions</a> in order to login.
                </div>
                <form id='login-form' onsubmit="event.preventDefault();
                    if (!window.__sessionsCleared) {
                        document.getElementById('session-alert').style.display='block';
                    } else {
                        document.getElementById('login-form').style.display='none';
                        document.getElementById('rev-home').style.display='block';
                    }">
                    <input type='text' value='tobiller' />
                    <input type='password' value='secret123' />
                    <button type='submit'>Login</button>
                </form>
                <div id='rev-home' style='display:none'>
                    <a href='#/accounting'>Accounting</a>
                </div>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                rev_url=rev_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(
                selectors=selectors, headless=True, manual_signin_timeout_ms=10000
            )
            try:
                res = backend.ensure_rev_signed_in()
                self.assertEqual(res["two_factor_observed"], False)
                self.assertTrue(backend._rev_page.locator("#rev-home").is_visible())
            finally:
                backend.close()

    def test_eyemed_four_step_wizard_and_review_pos_guard(self) -> None:
        """Exercise Step 1 -> Step 2 -> Step 3 -> Step 4 Review $100 check -> Confirmation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wizard_html = root / "eyemed_wizard.html"
            wizard_html.write_text(
                """<html><body>
                <div id='step1'>
                  <form id='facetsGroupAssignmentClaimModel'>
                    <input type='checkbox' id='examEligible' />
                    <input type='checkbox' id='examFiling' />
                    <select id='selectProviderId'><option value='1'>David N. Nguyen</option></select>
                    <select id='selectLocationOption'><option value='1'>533 Coleman Ave, San Jose, CA 95110</option></select>
                    <input type='text' id='patientFirstName' />
                    <input type='text' id='patientLastName' />
                    <input type='text' id='patientAddress' />
                    <input type='text' id='patientCity' />
                    <select id='patientStateKey'><option value='CA'>CA</option></select>
                    <input type='text' id='patientZipCode' />
                    <input type='text' id='patientDateOfBirth' />
                    <input type='text' id='dateOfService' />
                    <input type='text' id='patientCustomerNum' />
                    <select id='patientGenderKey'><option value='F'>Female</option></select>
                    <select id='selectPatientRelation'><option value='SELF'>Self</option></select>
                    <input type='text' id='authNumber' />
                    <input type='submit' name='_eventId_createClaim' value='Create Claim'
                      onclick="event.preventDefault();
                        document.getElementById('step1').style.display='none';
                        document.getElementById('step2').style.display='block';" />
                  </form>
                </div>
                <div id='step2' style='display:none'>
                  <select id='selectedExamType'><option value=''></option><option value='92004'>92004</option><option value='92014'>92014</option></select>
                  <select id='selectedDiagnosisCode'><option value=''></option><option value='H52.13'>H52.13</option></select>
                  <select id='diseaseReporting'><option value=''></option><option value='true'>Yes</option><option value='false'>No</option></select>
                  <input type='submit' id='nextPageButton' name='_eventId_nextPage' value='Next Page'
                    onclick="event.preventDefault();
                      window.__step2Exam = document.getElementById('selectedExamType').value;
                      window.__step2Diag = document.getElementById('selectedDiagnosisCode').value;
                      window.__step2Cpt2 = document.getElementById('diseaseReporting').value;
                      document.getElementById('step2').style.display='none';
                      document.getElementById('step3').style.display='block';" />
                </div>
                <div id='step3' style='display:none'>
                  <input type='text' id='ucItems0.charges' name='ucItems[0].charges' />
                  <input type='submit' id='step3Next' name='_eventId_nextPage' value='Next Page'
                    onclick="event.preventDefault();
                      window.__step3Charge = document.querySelector(&quot;input[name='ucItems[0].charges']&quot;).value;
                      document.getElementById('step3').style.display='none';
                      document.getElementById('step4').style.display='block';" />
                </div>
                <div id='step4' style='display:none'>
                  <table>
                    <tr><th>Description</th><th>Usual</th><th>Ins</th><th>Write-Off</th><th>Patient</th></tr>
                    <tr><td>Total</td><td id='pos-uc'>$100.00</td><td>$50.00</td><td>$50.00</td><td>$0.00</td></tr>
                  </table>
                  <input type='submit' id='submitClaimButton' name='_eventId_nextPage' value='Submit Claim'
                    onclick="event.preventDefault();
                      window.__submitClicks = (window.__submitClicks || 0) + 1;
                      document.getElementById('step4').style.display='none';
                      document.getElementById('step5').style.display='block';" />
                </div>
                <div id='step5' style='display:none'>
                  <p>Claim submitted successfully. Claim #: 200199990001 Ref #: 900188880002</p>
                </div>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(confirmed_on_live_run=True)
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend._ensure_browser()
                page = backend._context.new_page()
                backend._eyemed_page = page
                page.goto(wizard_html.as_uri(), wait_until="domcontentloaded")
                payload = {
                    "provider_name": "David N. Nguyen",
                    "provider_address": "533 Coleman Ave, San Jose, CA 95110",
                    "patient_name": "Jane Doe",
                    "dob": date(1985, 4, 12),
                    "dos": date(2026, 11, 20),
                    "member_id": "MEM123",
                    "group_id": "1840999",
                    "exam_code": "92014",
                    "diagnosis": "H52.13",
                    "gender": "Female",
                    "relation": "Self",
                    "subscriber": "Jane Doe",
                    "auth": "1",
                    "usual_charge": Decimal("100.00"),
                }
                rec = backend.submit_assignment_claim(payload)
                self.assertEqual(rec.claim_number, "200199990001")
                self.assertEqual(rec.ref_number, "900188880002")
                self.assertEqual(page.evaluate("window.__step2Exam"), "92014")
                self.assertEqual(page.evaluate("window.__step2Diag"), "H52.13")
                self.assertEqual(page.evaluate("window.__step2Cpt2"), "false")
                self.assertEqual(page.evaluate("window.__step3Charge"), "100")
                self.assertEqual(page.evaluate("window.__submitClicks"), 1)

                # Now reload wizard and mutate Step 4 Total usual charge to $90.00 (mismatch -> must NOT click Submit)
                page.goto(wizard_html.as_uri(), wait_until="domcontentloaded")
                page.evaluate("document.getElementById('pos-uc').innerText = '$90.00'")
                with self.assertRaises(ClaimSubmissionError) as ctx:
                    backend.submit_assignment_claim(payload)
                self.assertEqual(ctx.exception.step_name, "Review")
                self.assertIsNone(page.evaluate("window.__submitClicks"))

                # Review showing $100 / $0 / $0 / $100 (Insurance Payment = $0) must NOT click Submit
                page.goto(wizard_html.as_uri(), wait_until="domcontentloaded")
                page.evaluate(
                    "document.querySelector('#step4 table tr:last-child').innerHTML = "
                    "'<td>Total</td><td>$100.00</td><td>$0.00</td><td>$0.00</td><td>$100.00</td>'"
                )
                with self.assertRaises(ClaimSubmissionError) as ctx_zero:
                    backend.submit_assignment_claim(payload)
                self.assertEqual(ctx_zero.exception.step_name, "Review")
                self.assertIn("insurance > $0", str(ctx_zero.exception))
                self.assertIsNone(page.evaluate("window.__submitClicks"))

                # Review showing 'Service not covered by plan' must NOT click Submit
                page.goto(wizard_html.as_uri(), wait_until="domcontentloaded")
                page.evaluate(
                    "document.getElementById('step4').insertAdjacentHTML('beforeend', "
                    "'<p>Remark(s): Service not covered by plan</p>')"
                )
                with self.assertRaises(ClaimSubmissionError) as ctx_nc:
                    backend.submit_assignment_claim(payload)
                self.assertEqual(ctx_nc.exception.step_name, "Review")
                self.assertIn("Service not covered", str(ctx_nc.exception))
                self.assertIsNone(page.evaluate("window.__submitClicks"))
            finally:
                backend.close()

    def test_rev_authorize_div_btn_active_and_no_false_positive(self) -> None:
        """Verify div.btn Pending/Authorized toggle clicks Authorize and never false-positives on inactive label."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_html = root / "rev_auth_ok.html"
            ok_html.write_text(
                """<html><body>
                <div id='btn-pend' class='btn active btn-warning'>Pending</div>
                <div id='btn-auth' class='btn btn-outline-secondary' onclick="
                    localStorage.setItem('auth_ok', '1');
                    document.getElementById('btn-pend').className = 'btn btn-outline-secondary';
                    document.getElementById('btn-auth').className = 'btn active btn-success';
                ">Authorized</div>
                <script>
                  if (localStorage.getItem('auth_ok') === '1') {
                    document.getElementById('btn-pend').className = 'btn btn-outline-secondary';
                    document.getElementById('btn-auth').className = 'btn active btn-success';
                  }
                </script>
                </body></html>""",
                encoding="utf-8",
            )
            broken_html = root / "rev_auth_broken.html"
            broken_html.write_text(
                """<html><body>
                <div id='btn-pend' class='btn active btn-warning'>Pending</div>
                <div id='btn-auth' class='btn btn-outline-secondary'>Authorized</div>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(confirmed_on_live_run=True)
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend._ensure_browser()
                page = backend._context.new_page()
                backend._rev_page = page
                page.goto(ok_html.as_uri(), wait_until="domcontentloaded")
                self.assertTrue(
                    backend.authorize_rev_invoice("344000001", "Doe, Jane", date(2026, 11, 20))
                )
                page.goto(broken_html.as_uri(), wait_until="domcontentloaded")
                self.assertFalse(
                    backend.authorize_rev_invoice("344000002", "Doe, Jane", date(2026, 11, 20))
                )
            finally:
                backend.close()

    def test_eyemed_duplicate_check_uses_assignment_tab_and_caches(self) -> None:
        """Verify search_eyemed_submitted_and_pending switches from Claim Number tab to Assignment Claim tab and caches."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            em_html = root / "eyemed_claims.html"
            em_html.write_text(
                """<html><body>
                <button type='button' id='tab-cn' onclick="
                    document.getElementById('cn-pane').style.display='block';
                    document.getElementById('asg-pane').style.display='none';
                ">Claim Number</button>
                <button type='button' id='tab-asg' data-tab='assignment-claim' onclick="
                    sessionStorage.setItem('asgClicks', String(Number(sessionStorage.getItem('asgClicks') || '0') + 1));
                    document.getElementById('cn-pane').style.display='none';
                    document.getElementById('asg-pane').style.display='block';
                ">Assignment Claim</button>
                <div id='cn-pane'><p>Default Claim Number tab (no #memberLastName here)</p></div>
                <div id='asg-pane' style='display:none'>
                  <select id='claimStatus'>
                    <option value='Pending Payment'>Pending Payment</option>
                    <option value='Paid'>Paid</option>
                  </select>
                  <button type='button' id='assignment-search-btn' onclick="
                    const st = document.getElementById('claimStatus').value;
                    const tbody = document.querySelector('#facetsClaimSearchResults tbody');
                    if (st === 'Pending Payment') {
                      tbody.innerHTML = '<tr><td>200100000001</td><td>Doe, Jane</td><td>11/07/2026</td><td>1840183</td><td>Pending Payment</td><td>$50.00</td></tr>';
                    } else {
                      tbody.innerHTML = '';
                    }
                  ">Search</button>
                  <table id='facetsClaimSearchResults'>
                    <thead><tr><th>Claim #</th><th>Patient</th><th>DOS</th><th>Group</th><th>Status</th><th>Amount</th></tr></thead>
                    <tbody></tbody>
                  </table>
                </div>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                eyemed_claim_search_url=em_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend._ensure_browser()
                page = backend._context.new_page()
                backend._eyemed_page = page
                matches = backend.search_eyemed_submitted_and_pending("Doe, Jane", date(2026, 11, 7))
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0].claim_number, "200100000001")
                self.assertEqual(matches[0].status, "Pending Payment")
                clicks_after_first = int(page.evaluate("sessionStorage.getItem('asgClicks') || '0'"))
                self.assertEqual(clicks_after_first, 2)  # Pending Payment + Paid
                # Second lookup must hit cache without clicking Assignment Claim tab again
                matches2 = backend.search_eyemed_submitted_and_pending("Smith, John", date(2026, 11, 7))
                self.assertEqual(matches2, [])
                self.assertEqual(
                    int(page.evaluate("sessionStorage.getItem('asgClicks') || '0'")),
                    clicks_after_first,
                )
            finally:
                backend.close()

    def test_vcp_detail_picks_exam_plan_over_contacts_plan(self) -> None:
        """Verify VCP detail extraction selects the Exam section instead of Contacts/Frame-Lens."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dos_str = date.today().strftime("%m/%d/%Y")
            vcp_html = root / "vcp_multi_plan.html"
            vcp_html.write_text(
                f"""<html><body>
                <table id='submittedRequest'>
                  <thead><tr><th>Request</th><th>Response</th><th>Patient Name</th><th>Carrier</th><th>Store</th><th>Status</th></tr></thead>
                  <tbody>
                    <tr><td>{dos_str} 10:00</td><td>{dos_str} 10:01</td><td>Doe, Jane</td><td>VSP</td><td>9669</td><td><a href='#' onclick="document.getElementById('benefitDetailsModel').style.display='block'; return false;">Completed</a></td></tr>
                  </tbody>
                </table>
                <div id='benefitDetailsModel' style='display:none'>
                  <div class='benefit_det_container'>
                    <div><label class='bold'>Date of Birth :</label><label>04/12/1985</label></div>
                    <div><label class='bold'>Subscriber :</label><label>Doe, Jane</label></div>
                  </div>
                  <input id='memberValue' type='hidden' value='MEM-MULTI-1' />
                  <label id='eligibility'>Eligible</label>
                  <table>
                    <tr><td><label>Contacts :</label></td></tr>
                    <tr><td><label>Plan Id :</label><label id='planId'>1840297</label></td></tr>
                    <tr><td><label>Plan Name :</label><label id='planName'>VSP CONTACT $105 ALLOW PLAN TARGET</label></td></tr>
                    <tr><td><label>Independent Plan Id :</label><label id='providerPlanID'>1840297</label></td></tr>
                    <tr><td><label>Plan Name :</label><label id='planName'>120520265182</label></td></tr>
                    <tr><td><label>Exam :</label></td></tr>
                    <tr><td><label>Plan Id :</label><label id='planId'>1840328</label></td></tr>
                    <tr><td><label>Plan Name :</label><label id='planName'>VSP EXAM $45 ALLOW $10 CPY TARGET</label></td></tr>
                    <tr><td><label>Independent Plan Id :</label><label id='providerPlanID'>1840328</label></td></tr>
                    <tr><td><label>Plan Name :</label><label id='planName'>120520265182</label></td></tr>
                    <tr><td><label>Plan Id :</label><label id='planId'>1840247</label></td></tr>
                    <tr><td><label>Plan Name :</label><label id='planName'>VSP $70 FRAME $30 LENS ALLOW TARGET</label></td></tr>
                    <tr><td><label>Independent Plan Id :</label><label id='providerPlanID'>1840247</label></td></tr>
                  </table>
                </div>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                vcp_url=vcp_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend._ensure_browser()
                page = backend._context.new_page()
                backend._vcp_page = page
                page.goto(vcp_html.as_uri(), wait_until="domcontentloaded")
                detail = backend.lookup_vcp_detail("Doe, Jane", date.today())
                self.assertIsNotNone(detail)
                self.assertEqual(detail.plan_id, "1840328")
                self.assertEqual(detail.plan_name, "VSP EXAM $45 ALLOW $10 CPY TARGET")
                self.assertEqual(detail.member_id, "MEM-MULTI-1")
                self.assertEqual(detail.dob, date(1985, 4, 12))
            finally:
                backend.close()

    def test_vcp_skips_member_not_found_row_to_valid_row(self) -> None:
        """Verify lookup_vcp_detail skips a 'Member was not found' row and reads a later valid Completed row."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dos_str = date.today().strftime("%m/%d/%Y")
            vcp_html = root / "vcp_skip_not_found.html"
            vcp_html.write_text(
                f"""<html><body>
                <table id='submittedRequest'>
                  <thead><tr><th>Request</th><th>Response</th><th>Patient Name</th><th>Carrier</th><th>Store</th><th>Status</th></tr></thead>
                  <tbody>
                    <tr><td>{dos_str} 10:00</td><td>{dos_str} 10:01</td><td>Doe, Jane</td><td>VSP</td><td>9669</td><td><a href='#' onclick="showRow(1); return false;">Completed</a></td></tr>
                    <tr><td>{dos_str} 10:05</td><td>{dos_str} 10:06</td><td>Doe, Jane</td><td>SPECTERA</td><td>9669</td><td><a href='#' onclick="showRow(2); return false;">Completed</a></td></tr>
                  </tbody>
                </table>
                <div id='benefitDetailsModel' style='display:none'></div>
                <button class='ui-dialog-titlebar-close' style='display:none'
                    onclick="document.getElementById('benefitDetailsModel').style.display='none'; this.style.display='none';">X</button>
                <script>
                function showRow(n) {{
                  const m = document.getElementById('benefitDetailsModel');
                  if (n === 1) {{
                    m.innerHTML = "<label class='bold'>Patient Name :</label><label>Doe, Jane</label><p>Member was not found with the information provided.</p>";
                  }} else {{
                    m.innerHTML = "<div class='benefit_det_container'>"
                      + "<div><label class='bold'>Date of Birth :</label><label>02/14/1991</label></div>"
                      + "<div><label class='bold'>Authorization ID :</label><label>AUTH-SPEC-77</label></div>"
                      + "<div><label class='bold'>Subscriber :</label><label>Doe, Jane</label></div>"
                      + "</div>"
                      + "<input id='memberValue' type='hidden' value='SPEC-MEM-77' />"
                      + "<label id='eligibility'>Eligible</label>"
                      + "<table><tr><td><label>Exam :</label></td></tr>"
                      + "<tr><td><label>Plan Id :</label><label id='planId'>1806469</label></td></tr>"
                      + "<tr><td><label>Plan Name :</label><label id='planName'>SPECTERA M02 W/$150 CONTACT ALLOWANCE</label></td></tr></table>";
                  }}
                  m.style.display = 'block';
                  document.querySelector('.ui-dialog-titlebar-close').style.display = 'inline-block';
                }}
                </script>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                vcp_url=vcp_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend._ensure_browser()
                page = backend._context.new_page()
                backend._vcp_page = page
                page.goto(vcp_html.as_uri(), wait_until="domcontentloaded")
                detail = backend.lookup_vcp_detail("Doe, Jane", date.today())
                self.assertIsNotNone(detail)
                self.assertTrue(detail.vcp_eligible)
                self.assertEqual(detail.plan_id, "1806469")
                self.assertEqual(detail.plan_name, "SPECTERA M02 W/$150 CONTACT ALLOWANCE")
                self.assertEqual(detail.auth, "AUTH-SPEC-77")
                self.assertEqual(detail.member_id, "SPEC-MEM-77")
                self.assertEqual(detail.dob, date(1991, 2, 14))
            finally:
                backend.close()

    def test_fetch_rev_invoice_details_blocks_any_non_exam_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rev_html = Path(tmp) / "rev_inv_multi.html"
            rev_html.write_text(
                """<html><body>
                <div>Invoice 344000777</div>
                <div>Gender: Female</div>
                <table>
                  <tr><td>12/29/2026 92014 COMP. OPHTH. SERVICE, EST PT $100.00</td></tr>
                  <tr><td>12/29/2026 92015 Determination of Refractive State $35.00</td></tr>
                  <tr><td>12/29/2026 V2520 Contact lens hydrophilic $120.00</td></tr>
                  <tr><td>12/29/2026 OPTOS Retinal Photo $39.00</td></tr>
                </table>
                </body></html>""",
                encoding="utf-8",
            )
            selectors = ClaimsPortalSelectors(
                rev_url=rev_html.as_uri(),
                confirmed_on_live_run=True,
            )
            backend = PlaywrightClaimsBackend(selectors=selectors, headless=True)
            try:
                backend._ensure_browser()
                page = backend._context.new_page()
                backend._rev_page = page
                page.goto(rev_html.as_uri(), wait_until="domcontentloaded")
                inv = RevInvoice(
                    "344000777",
                    "Doe, Jane",
                    date(2026, 12, 29),
                    "Pending",
                    payer="VSP",
                    missing_fields=["exam_code", "gender"],
                )
                details = backend.fetch_rev_invoice_details(inv)
                self.assertEqual(details["exam_code"], "92014")
                for expected in ("92015", "V2520", "OPTOS"):
                    self.assertIn(expected, details["other_codes"])

                inv.exam_code = details["exam_code"]
                inv.other_codes = details["other_codes"]
                inv.gender = details["gender"]
                vcp = FilingExtractRow(
                    patient_name="Doe, Jane",
                    dos=date(2026, 12, 29),
                    carrier="VSP",
                    plan_name="VSP EXAM $45 ALLOW $10 CPY TARGET",
                    plan_id="1840328",
                    member_id="MEM-123",
                    auth="1",
                    dob=date(1990, 1, 1),
                    dob_source="vcp",
                    vcp_eligible=True,
                )
                payload, reasons = build_filing_payload(inv, None, vcp, provider=ProviderInfo())
                self.assertIsNone(payload)
                self.assertEqual(len(reasons), 1)
                self.assertTrue(reasons[0].startswith("other_cpt_codes_hold:"))
            finally:
                backend.close()


if __name__ == "__main__":
    unittest.main()
