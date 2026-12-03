"""Unit tests for IO loaders, §2–§3 business rules, ignore-list matching, and §4 formatter."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from claims_workflow.formatter import render_claims_report
from claims_workflow.io_loader import (
    discover_input_files,
    load_filing_extract,
    load_ignore_list,
    load_rev_csv,
    names_match,
    parse_currency,
)
from claims_workflow.models import (
    ClaimsRunReport,
    EyeMedClaimRecord,
    FiledClaimOutcome,
    FilingExtractRow,
    IgnoreEntry,
    PaidCheckSummary,
    PaymentPostingOutcome,
    ProviderInfo,
    RevInvoice,
    SkippedIgnoreItem,
)
from claims_workflow.rules import (
    build_filing_payload,
    check_wrong_plan,
    classify_plan_category,
    compute_assignment_detail_totals,
    evaluate_payment_match,
    find_extract_no_shows,
    is_assignment_claim_overdue,
    match_ignore_list,
    resolve_metlife_fallback,
    select_rev_invoice_for_auth,
)


class TestIoLoaderAndIgnoreList(unittest.TestCase):
    def test_csv_load_oldest_first_and_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "pending.csv"
            csv_path.write_text(
                "Invoice #,Patient,DOS,Status,Active,Payer,CPT,Balance Due,Write-off,Total,Gender\n"
                '344000002,"Smith, John",2026-11-22,Pending,Yes,VSP,"92004, 92250",$45.00,($55.00),$100.00,Male\n'
                '344000001,"Doe, Jane",2026-11-20,Pending,Yes,VSP,92014,$45.00,-$55.00,$100.00,Female\n',
                encoding="utf-8",
            )
            rows = load_rev_csv(csv_path)
            self.assertEqual([r.invoice_number for r in rows], ["344000001", "344000002"])
            self.assertEqual(rows[0].exam_code, "92014")
            self.assertEqual(rows[0].write_off, Decimal("-55.00"))
            self.assertEqual(rows[1].exam_code, "92004")
            self.assertEqual(rows[1].other_codes, ["92250"])
            self.assertEqual(rows[1].write_off, Decimal("-55.00"))

    def test_currency_and_name_matching(self) -> None:
        self.assertEqual(parse_currency("-$55.00"), Decimal("-55.00"))
        self.assertEqual(parse_currency("($12.50)"), Decimal("-12.50"))
        self.assertTrue(names_match("Doe, Jane", "Jane Doe"))
        self.assertTrue(names_match("SMITH, JOHN", "john smith"))
        self.assertFalse(names_match("Doe, Jane", "Doe, John"))

    def test_load_filing_extract_markdown_and_discover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "rev_pending_20261201.csv").write_text(
                "Invoice #,Patient,DOS,Status\n1,Doe, Jane,2026-11-20,Pending\n",
                encoding="utf-8",
            )
            (root / "rev_authorized_20261201.csv").write_text(
                "Invoice #,Patient,DOS,Status\n2,Smith, John,2026-11-20,Authorized\n",
                encoding="utf-8",
            )
            ext_path = root / "filing-extract-2026-11-20-thru-2026-11-25.md"
            ext_path.write_text(
                "| Patient | DOS | Carrier | Plan Name | Plan ID | Member ID | Auth | DOB | DOB Source |\n"
                "|---|---|---|---|---|---|---|---|---|\n"
                "| Doe, Jane | 2026-11-20 | VSP | FAKE VSP | 1840999 | 111111111111 | 1 | 1985-04-12 | vcp |\n",
                encoding="utf-8",
            )
            disc = discover_input_files(root)
            self.assertEqual(disc["pending_csv"].name, "rev_pending_20261201.csv")
            self.assertEqual(disc["authorized_csv"].name, "rev_authorized_20261201.csv")
            self.assertEqual(disc["extract"], ext_path)

            parsed = load_filing_extract(ext_path)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0].dob, date(1985, 4, 12))
            self.assertEqual(parsed[0].dob_source, "vcp")

    def test_ignore_list_blank_safety_and_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ignore-list.json"
            p.write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "patient": "",
                                "dos": "",
                                "rev_invoice": "",
                                "reason": "Placeholder",
                                "date": "2026-12-01",
                            },
                            {
                                "patient": "FakeOne",
                                "dos": "",
                                "rev_invoice": "999000111",
                                "reason": "Accepted variance",
                                "date": "2026-12-01",
                            },
                            {
                                "patient": "Alpha, Beta",
                                "dos": "",
                                "rev_invoice": "",
                                "reason": "Accepted first-name diff",
                                "date": "2026-12-01",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            entries = load_ignore_list(p)
            self.assertEqual(len(entries), 3)
            # Unrelated patient must NOT match blank placeholder
            self.assertIsNone(
                match_ignore_list(entries, patient_name="Doe, Jane", dos=date(2026, 11, 20), rev_invoice="344000001")
            )
            # Match by rev_invoice
            hit1 = match_ignore_list(
                entries, patient_name="FakeOne, Pat", dos=date(2026, 11, 20), rev_invoice="999000111"
            )
            self.assertIsNotNone(hit1)
            self.assertEqual(hit1.reason, "Accepted variance")
            # Match by patient name across First Last / Last, First
            hit2 = match_ignore_list(entries, patient_name="Beta Alpha", dos=date(2026, 11, 21))
            self.assertIsNotNone(hit2)


class TestBusinessRules(unittest.TestCase):
    def test_plan_classification_and_metlife_fallback(self) -> None:
        self.assertEqual(classify_plan_category("EyeMed Insight"), "eyemed")
        self.assertEqual(classify_plan_category("Aetna", aetna_id_required=False), "eyemed")
        self.assertEqual(classify_plan_category("Aetna", aetna_id_required=True), "aetna")
        self.assertEqual(classify_plan_category("VSP"), "assignment")
        self.assertEqual(classify_plan_category("Spectera"), "assignment")
        self.assertEqual(classify_plan_category("FEP Blue Cross Blue Shield (Davis)"), "assignment")
        self.assertEqual(resolve_metlife_fallback("MetLife", False, "VSP Choice"), "VSP Choice")

    def test_select_rev_invoice_strict_dos_and_exam_tiebreaker(self) -> None:
        inv_a = RevInvoice("100", "Doe, Jane", date(2026, 11, 20), "Pending", exam_code="92004")
        inv_b = RevInvoice("101", "Doe, Jane", date(2026, 11, 20), "Pending", exam_code="92014")
        # Wrong DOS never matches
        self.assertEqual(select_rev_invoice_for_auth([inv_a], "Doe, Jane", date(2026, 11, 21))[1], "no_rev_invoice")
        # Exam code breaks tie
        picked, status = select_rev_invoice_for_auth([inv_a, inv_b], "Doe, Jane", date(2026, 11, 20), "92014")
        self.assertEqual(status, "ok")
        self.assertEqual(picked.invoice_number, "101")
        # Truly identical invoices remain ambiguous
        inv_dup = RevInvoice("102", "Doe, Jane", date(2026, 11, 20), "Pending", exam_code="92014")
        picked2, status2 = select_rev_invoice_for_auth([inv_b, inv_dup], "Doe, Jane", date(2026, 11, 20), "92014")
        self.assertIsNone(picked2)
        self.assertEqual(status2, "ambiguous_duplicate_invoice")

    def test_build_filing_payload_rules(self) -> None:
        provider = ProviderInfo()
        inv = RevInvoice("344000001", "Doe, Jane", date(2026, 11, 20), "Pending", payer="VSP", exam_code="92014", gender="Female")
        # Non-VCP DOB must be blocked
        tab_only_ext = FilingExtractRow(
            patient_name="Doe, Jane",
            dos=date(2026, 11, 20),
            plan_name="FAKE VSP",
            plan_id="1840999",
            carrier="VSP",
            member_id="111",
            dob=date(1985, 4, 12),
            dob_source="tab",
        )
        payload, reasons = build_filing_payload(inv, tab_only_ext, None, provider=provider)
        self.assertIsNone(payload)
        self.assertEqual(reasons, ["missing_vcp_dob"])

        # VCP DOB succeeds with VSP Auth=1, H52.13, $100, and exact Rev exam code 92014
        vcp_ext = FilingExtractRow(
            patient_name="Doe, Jane",
            dos=date(2026, 11, 20),
            plan_name="FAKE VSP",
            plan_id="1840999",
            carrier="VSP",
            member_id="111",
            auth="999999",  # VSP must still force Auth="1"
            dob=date(1985, 4, 12),
            dob_source="vcp",
            tab_member_id="000",
        )
        payload2, flags2 = build_filing_payload(inv, vcp_ext, vcp_ext, provider=provider)
        self.assertIsNotNone(payload2)
        self.assertEqual(payload2["auth"], "1")
        self.assertEqual(payload2["exam_code"], "92014")
        self.assertEqual(payload2["diagnosis"], "H52.13")
        self.assertEqual(payload2["usual_charge"], Decimal("100.00"))
        self.assertIn("tab_member_id_mismatch:000!=111", flags2)

        # Spectera uses actual auth, not 1
        spec_inv = RevInvoice("344000003", "Roe, Alice", date(2026, 11, 18), "Pending", payer="Spectera", exam_code="92004")
        spec_vcp = FilingExtractRow(
            patient_name="Roe, Alice",
            dos=date(2026, 11, 18),
            plan_name="SPECTERA FAKE",
            plan_id="1840888",
            carrier="Spectera",
            member_id="SPEC1",
            auth="AUTH-SPEC-99",
            dob=date(1991, 2, 14),
            dob_source="vcp",
        )
        spec_payload, _ = build_filing_payload(spec_inv, spec_vcp, spec_vcp, provider=provider)
        self.assertEqual(spec_payload["auth"], "AUTH-SPEC-99")

    def test_wrong_plan_payment_ten_dollar_rule_and_2week_threshold(self) -> None:
        filed = EyeMedClaimRecord("2001", patient_name="Doe, Jane", dos=date(2026, 11, 20), group_id="1840207")
        vcp = FilingExtractRow("Doe, Jane", date(2026, 11, 20), plan_id="1840328")
        self.assertTrue(check_wrong_plan(filed, vcp))

        auth_inv = RevInvoice(
            "344000101",
            "Doe, Jane",
            date(2026, 11, 24),
            "Authorized",
            payer="Eyemed",
            exam_code="92004",
            other_codes=["92250"],
            balance_due=Decimal("45.00"),
            write_off=Decimal("-55.00"),
        )
        # Within $10 tolerance -> post full Rev balance with note
        paid_within_10 = EyeMedClaimRecord(
            "124600000001",
            patient_name="Doe, Jane",
            dos=date(2026, 11, 24),
            status="Paid",
            eyemed_paid=Decimal("35.00"),
        )
        res_ok = evaluate_payment_match(paid_within_10, [auth_inv])
        self.assertEqual(res_ok["action"], "post_rev_balance")
        self.assertEqual(res_ok["amount_to_post"], Decimal("45.00"))
        self.assertTrue(res_ok["needs_detail_check"])
        self.assertIn("within the $10 rule", res_ok["within_ten_dollar_note"])

        # > $10 diff -> hold for review
        paid_over_10 = EyeMedClaimRecord(
            "124600000002",
            patient_name="Doe, Jane",
            dos=date(2026, 11, 24),
            status="Paid",
            eyemed_paid=Decimal("30.00"),
        )
        res_hold = evaluate_payment_match(paid_over_10, [auth_inv])
        self.assertEqual(res_hold["action"], "hold_variance_over_10")

        # 2-week assignment payout threshold
        recent_assign = EyeMedClaimRecord(
            "200100000009",
            plan_type="assignment",
            status="Pending Payment",
            entry_date=date(2026, 11, 20),
        )
        self.assertFalse(is_assignment_claim_overdue(recent_assign, date(2026, 12, 1)))
        self.assertTrue(is_assignment_claim_overdue(recent_assign, date(2026, 12, 4)))

        # Assignment detail math
        totals = compute_assignment_detail_totals(Decimal("100.00"), Decimal("55.00"), Decimal("35.00"))
        self.assertEqual(totals["total_payment_to_provider"], Decimal("45.00"))
        self.assertEqual(totals["calculated_member_payment"], Decimal("10.00"))

        # Schedule no-show detection
        no_shows = find_extract_no_shows(
            [FilingExtractRow("NoShow, Sam", date(2026, 11, 20))],
            [auth_inv],
        )
        self.assertEqual(len(no_shows), 1)


class TestReportFormatter(unittest.TestCase):
    def test_exact_report_sections_and_no_quota_line(self) -> None:
        report = ClaimsRunReport(
            run_date=date(2026, 12, 4),
            run_type="One-off run",
            time_window="6:01–7:19 PM PST",
            provider=ProviderInfo(),
            pass1_dos_range="Nov 20",
            filed_claims=[
                FiledClaimOutcome(
                    pass_number=1,
                    patient_name="Doe, Jane",
                    dos=date(2026, 11, 20),
                    exam_code="92014",
                    plan_carrier="VSP",
                    claim_number="200100000001",
                    ref_number="900100000001",
                    group_id="1840999",
                    group_label="FAKE VSP",
                    auth="1",
                    pos_insurance=Decimal("45"),
                    pos_member=Decimal("10"),
                    pos_write_off=Decimal("45"),
                    rev_invoice_number="344000001",
                    authorized_verified=True,
                )
            ],
            payments_recorded=[
                PaymentPostingOutcome(
                    claim_number="124600000001",
                    patient_name="Doe, Jane",
                    dos=date(2026, 11, 24),
                    eyemed_paid=Decimal("35.00"),
                    member_resp=Decimal("10.00"),
                    rev_invoice_number="344000101",
                    invoice_summary="344000101 (92004 exam-only, -$55.00 adj)",
                    rev_payment_entered=Decimal("35.00"),
                    balance_after=Decimal("0.00"),
                    payment_date=date(2026, 11, 30),
                )
            ],
            paid_check=PaidCheckSummary(
                assignment_paid_total=10,
                assignment_filter_prefix="2001",
                assignment_filter_count=0,
                prior_assignment_date="Nov 20",
                prior_assignment_total=4,
                prior_assignment_paid_count=0,
                claim_number_paid_count=3,
                claim_number_pending_count=2,
                claim_number_adjusted_count=1,
                matched_posted_count=1,
                unmatched_paid_count=2,
                authorized_export_range="Nov 20–24",
            ),
            skipped_ignore=[
                SkippedIgnoreItem("Baker, Bob", "2026-11-19", "344000004", "Demo ignore", "filing")
            ],
        )
        rendered = render_claims_report(report)
        self.assertNotIn("token usage", rendered.lower())
        self.assertNotIn("quota", rendered.lower())
        self.assertIn("## Totals", rendered)
        self.assertIn("## Claims filed — pass 1 (DOS Nov 20)", rendered)
        self.assertIn("Rev invoices authorized (pass 1): 344000001 Doe.", rendered)
        self.assertIn("## Payments recorded in RevolutionEHR", rendered)
        self.assertIn("## Paid check (EyeMed Claim Search, claims page only)", rendered)
        self.assertIn("## Skipped per ignore list", rendered)


if __name__ == "__main__":
    unittest.main()
