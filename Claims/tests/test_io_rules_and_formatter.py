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
    CsvSchemaError,
    discover_input_files,
    intersect_live_and_prior_claims,
    load_filing_extract,
    load_ignore_list,
    load_prior_run_claims,
    load_rev_csv,
    names_match,
    parse_currency,
    parse_flexible_date,
)
from claims_workflow.models import (
    ClaimsRunReport,
    EyeMedClaimRecord,
    FiledClaimOutcome,
    FilingExtractRow,
    IgnoreEntry,
    PaidCheckSummary,
    PaymentPostingOutcome,
    PlannedAction,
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
    group_payments_into_batches,
    is_assignment_claim_overdue,
    match_ignore_list,
    parse_tab_plan_note,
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
        self.assertTrue(names_match('Smith, Robert "Rob"', "ROBERT SMITH"))
        self.assertTrue(names_match("Doe, Jane", "JANE MARIE DOE"))
        self.assertTrue(names_match("Doe, Jane", "DOE JANE"))
        self.assertTrue(names_match("Doe, Jane", "DOE JANE MARIE"))
        self.assertTrue(names_match("De La Cruz, Jane", "DE LA CRUZ JANE"))
        self.assertTrue(names_match('Smith, Robert "Rob"', "SMITH ROBERT"))
        self.assertFalse(names_match("Doe, Jane", "Jane, Doe"))
        self.assertFalse(names_match("Doe, Jane", "DOE JOHN"))
        self.assertFalse(names_match("Doe, Jane", "Doe, John"))
        self.assertEqual(parse_flexible_date("04/12/1985 (41 yrs)"), date(1985, 4, 12))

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

    def test_csv_schema_error_and_missing_optional_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_csv = Path(tmp) / "bad.csv"
            bad_csv.write_text("Invoice #,Patient,Balance Due\n344000001,\"Doe, Jane\",$45.00\n", encoding="utf-8")
            with self.assertRaises(CsvSchemaError):
                load_rev_csv(bad_csv)

            minimal_csv = Path(tmp) / "minimal.csv"
            minimal_csv.write_text(
                "Invoice #,Patient,DOS,Status,Payer,Balance Due\n"
                '344000009,"Doe, Jane",2026-11-20,Pending,VSP,$45.00\n',
                encoding="utf-8",
            )
            rows = load_rev_csv(minimal_csv)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].exam_code, "")
            self.assertIn("exam_code", rows[0].missing_fields)
            self.assertIn("gender", rows[0].missing_fields)
            self.assertIn("write_off", rows[0].missing_fields)
            self.assertIn("has_secondary_insurance", rows[0].missing_fields)

            # Exact live RevolutionEHR export headers: Approval (true/false), Status (Active), #, Amount, Balance
            real_rev_csv = Path(tmp) / "rev_real.csv"
            real_rev_csv.write_text(
                ",Approval,Status,Age,#,Payer,Patient,Invoice Date,Service Date,Statement Date,Amount,Balance,\n"
                ',false,Active,12,344000010,VSP,"Doe, Jane",12/01/2026,11/20/2026,,100.00,45.00,\n'
                ',true,Active,22,344000011,Eyemed,"Smith, John",12/01/2026,11/24/2026,,90.00,35.00,\n',
                encoding="utf-8",
            )
            real_rows = load_rev_csv(real_rev_csv)
            self.assertEqual(len(real_rows), 2)
            self.assertEqual(real_rows[0].invoice_number, "344000010")
            self.assertEqual(real_rows[0].status, "Pending")
            self.assertTrue(real_rows[0].active)
            self.assertEqual(real_rows[0].total_charge, Decimal("100.00"))
            self.assertEqual(real_rows[0].balance_due, Decimal("45.00"))
            self.assertEqual(real_rows[1].invoice_number, "344000011")
            self.assertEqual(real_rows[1].status, "Authorized")
            self.assertTrue(real_rows[1].active)
            self.assertEqual(real_rows[1].total_charge, Decimal("90.00"))
            self.assertEqual(real_rows[1].balance_due, Decimal("35.00"))
            self.assertIn("exam_code", real_rows[0].missing_fields)

    def test_load_prior_run_claims_and_live_intersection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp)
            (runs_dir / "claims-filed-2026-11-25.md").write_text(
                "# EyeMed Assignment Claims Filed + Payments Recorded — Wed Nov 25, 2026\n\n"
                "## Claims filed — pass 1 (DOS Nov 20)\n\n"
                "| # | Patient | DOS | Exam | EyeMed claim | Ref | Group | Auth | POS Ins / Member / Write-off |\n"
                "|---|---|---|---|---|---|---|---|---|\n"
                "| 1 | Doe, Jane | Nov 20 | 92014 | 200100000001 | 900100000001 | 1840207 FAKE VSP | 1 | $45 / $10 / $45 |\n"
                "| 2 | Smith, John | Nov 20 | 92004 | 200100000002 | 900100000002 | 1840207 | 1 | $45 / $10 / $45 |\n",
                encoding="utf-8",
            )
            (runs_dir / "run-20261125-180000.jsonl").write_text(
                json.dumps(
                    {
                        "event_type": "claim_filed",
                        "patient": "Doe, Jane",
                        "dos": "2026-11-20",
                        "claim_number": "200100000001",
                        "group_id": "1840207",
                        "rev_invoice": "344000001",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            prior = load_prior_run_claims(runs_dir, default_year=2026)
            self.assertEqual(len(prior), 2)

            live_pending = [
                EyeMedClaimRecord(
                    claim_number="200100000001",
                    patient_name="Doe, Jane",
                    dos=date(2026, 11, 20),
                    plan_type="assignment",
                    group_id="1840207",
                    status="Pending Payment",
                ),
                EyeMedClaimRecord(
                    claim_number="200100099999",
                    patient_name="Untracked, Old",
                    dos=date(2025, 1, 5),
                    plan_type="assignment",
                    group_id="1840001",
                    status="Pending Payment",
                ),
            ]
            intersected = intersect_live_and_prior_claims(live_pending, prior)
            self.assertEqual(len(intersected), 1)
            self.assertEqual(intersected[0].claim_number, "200100000001")
            self.assertEqual(intersected[0].rev_invoice_number, "344000001")


class TestBusinessRules(unittest.TestCase):
    def test_plan_classification_and_metlife_fallback(self) -> None:
        self.assertEqual(classify_plan_category("EyeMed Insight"), "eyemed")
        self.assertEqual(classify_plan_category("Aetna", aetna_id_required=False), "eyemed")
        self.assertEqual(classify_plan_category("Aetna", aetna_id_required=True), "aetna")
        self.assertEqual(classify_plan_category("VSP"), "assignment")
        self.assertEqual(classify_plan_category("Spectera"), "assignment")
        self.assertEqual(classify_plan_category("FEP Blue Cross Blue Shield (Davis)"), "assignment")
        self.assertEqual(resolve_metlife_fallback("MetLife", False, "VSP Choice"), "VSP Choice")

    def test_parse_tab_plan_note_vsp_55_rule_alt_name_and_non_vsp_guard(self) -> None:
        provider = ProviderInfo()
        # VSP E10 -> $45 allow / $10 copay (1840328), Auth "1"
        res_e10 = parse_tab_plan_note(
            "VSP E10. VCP ineligible, but VSP site eligible. ID 123456789.",
            patient_name="Doe, Jane",
            dos=date(2026, 12, 22),
            dob=date(1990, 5, 10),
            carrier_hint="VSP",
        )
        row_e10 = res_e10["extract_row"]
        self.assertIsNotNone(row_e10)
        self.assertEqual(row_e10.plan_id, "1840328")
        self.assertEqual(row_e10.auth, "1")
        self.assertTrue(row_e10.vcp_eligible)
        self.assertEqual(row_e10.dob_source, "tab")

        # VSP E0 -> $0/$55 unavailable, falls back to $0/$50 (1840183), dependent subscriber parsed
        res_e0 = parse_tab_plan_note(
            "12/13/26 VSP E0. Primary Subscriber, Fake 4/12/78. VCP ineligible, but VSP site eligible. ID 987654321.",
            patient_name="Doe, Jane",
            dos=date(2026, 12, 22),
            dob=date(2004, 2, 25),
            carrier_hint="VSP",
        )
        row_e0 = res_e0["extract_row"]
        self.assertIsNotNone(row_e0)
        self.assertEqual(row_e0.plan_id, "1840183")
        self.assertEqual(row_e0.plan_name, "VSP EXAM $50 ALLOW $0 CPY TARGET")
        self.assertEqual(row_e0.subscriber_name, "Subscriber, Fake")
        self.assertTrue(row_e0.is_dependent)
        self.assertEqual(row_e0.auth, "1")

        # build_filing_payload succeeds when vcp_detail comes from TAB fallback
        inv = RevInvoice(
            "344000999",
            "Doe, Jane",
            date(2026, 12, 22),
            "Pending",
            payer="VSP",
            exam_code="92014",
            gender="Female",
        )
        payload, flags = build_filing_payload(inv, None, row_e0, provider=provider)
        self.assertIsNotNone(payload)
        self.assertEqual(flags, [])
        self.assertEqual(payload["group_id"], "1840183")
        self.assertEqual(payload["dob"], date(2004, 2, 25))
        self.assertEqual(payload["relation"], "Dependent")

        # VCP alt name extraction
        res_alt = parse_tab_plan_note(
            "VCP name: Alternate, Person. ID 555666777.",
            patient_name="Doe, Jane",
            dos=date(2026, 12, 22),
        )
        self.assertEqual(res_alt["vcp_alt_name"], "Alternate, Person")

        # Non-VSP carrier without explicit Auth MUST NOT invent Auth "1"
        res_non_vsp = parse_tab_plan_note(
            "Spectera E10. ID 444555666.",
            patient_name="Doe, Jane",
            dos=date(2026, 12, 22),
            dob=date(1985, 4, 12),
            carrier_hint="Spectera",
        )
        self.assertIsNone(res_non_vsp["extract_row"])

    def test_parse_tab_plan_note_spectera_7p(self) -> None:
        provider = ProviderInfo()
        res_7p = parse_tab_plan_note(
            "Spectera 7P. ID 444555666. Auth 118160999.",
            patient_name="Doe, Jane",
            dos=date(2026, 12, 28),
            dob=date(1985, 4, 12),
            carrier_hint="Spectera",
        )
        row_7p = res_7p["extract_row"]
        self.assertIsNotNone(row_7p)
        self.assertEqual(row_7p.plan_id, "1814130")
        self.assertEqual(row_7p.plan_name, "SPECTERA 7P")
        self.assertFalse(row_7p.benefits_unclear)
        self.assertEqual(row_7p.auth, "118160999")
        self.assertTrue(row_7p.vcp_eligible)

        inv = RevInvoice(
            "344001000",
            "Doe, Jane",
            date(2026, 12, 28),
            "Pending",
            payer="Spectera",
            exam_code="92004",
            gender="Female",
        )
        payload, flags = build_filing_payload(inv, None, row_7p, provider=provider)
        self.assertIsNotNone(payload)
        self.assertEqual(flags, [])
        self.assertEqual(payload["group_id"], "1814130")
        self.assertEqual(payload["auth"], "118160999")

        # Spectera 7P without Auth still MUST NOT invent Auth "1"
        res_7p_no_auth = parse_tab_plan_note(
            "Spectera 7P. ID 444555666.",
            patient_name="Doe, Jane",
            dos=date(2026, 12, 28),
            dob=date(1985, 4, 12),
            carrier_hint="Spectera",
        )
        self.assertIsNone(res_7p_no_auth["extract_row"])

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

        # Non-VSP/Spectera carriers (Davis, MetLife, Superior, FEP) must hold if auth is blank and never invent "1"
        for carrier_name in ("Davis", "MetLife", "Superior", "FEP Blue Cross Blue Shield"):
            other_inv = RevInvoice("344000004", "Doe, Jane", date(2026, 11, 20), "Pending", payer=carrier_name, exam_code="92004")
            blank_auth_vcp = FilingExtractRow(
                patient_name="Doe, Jane",
                dos=date(2026, 11, 20),
                plan_name=f"{carrier_name} FAKE PLAN",
                plan_id="1840777",
                carrier=carrier_name,
                member_id="MEM777",
                auth="",
                dob=date(1985, 4, 12),
                dob_source="vcp",
            )
            blocked_payload, blocked_reasons = build_filing_payload(other_inv, blank_auth_vcp, blank_auth_vcp, provider=provider)
            self.assertIsNone(blocked_payload)
            self.assertEqual(blocked_reasons, ["missing_assignment_auth"])

            blank_auth_vcp.auth = "EXACT-AUTH-42"
            ok_payload, _ = build_filing_payload(other_inv, blank_auth_vcp, blank_auth_vcp, provider=provider)
            self.assertIsNotNone(ok_payload)
            self.assertEqual(ok_payload["auth"], "EXACT-AUTH-42")

        # Invoices carrying extra procedure codes (e.g. 92250, CL fitting, 99xxx) must hold instead of filing exam-only
        multi_inv = RevInvoice(
            "344000005",
            "Doe, Jane",
            date(2026, 11, 20),
            "Pending",
            payer="VSP",
            exam_code="92004",
            other_codes=["92250"],
        )
        multi_payload, multi_reasons = build_filing_payload(multi_inv, vcp_ext, vcp_ext, provider=provider)
        self.assertIsNone(multi_payload)
        self.assertEqual(multi_reasons, ["other_cpt_codes_hold:92250"])

        # Contacts-only plans must never be filed as exam claims
        contacts_vcp = FilingExtractRow(
            patient_name="Doe, Jane",
            dos=date(2026, 11, 20),
            plan_name="VSP CONTACT $105 ALLOW PLAN TARGET",
            plan_id="1840297",
            carrier="VSP",
            member_id="111",
            auth="1",
            dob=date(1985, 4, 12),
            dob_source="vcp",
        )
        c_payload, c_reasons = build_filing_payload(inv, contacts_vcp, contacts_vcp, provider=provider)
        self.assertIsNone(c_payload)
        self.assertEqual(c_reasons, ["non_exam_plan_hold"])

        # Spectera plan names mentioning CONTACT ALLOWANCE must NOT be blocked
        spec_cl_vcp = FilingExtractRow(
            patient_name="Roe, Alice",
            dos=date(2026, 11, 18),
            plan_name="SPECTERA M02 W/$150 CONTACT ALLOWANCE",
            plan_id="1806469",
            carrier="Spectera",
            member_id="SPEC2",
            auth="AUTH-SPEC-100",
            dob=date(1991, 2, 14),
            dob_source="vcp",
        )
        spec_cl_payload, _ = build_filing_payload(spec_inv, spec_cl_vcp, spec_cl_vcp, provider=provider)
        self.assertIsNotNone(spec_cl_payload)
        self.assertEqual(spec_cl_payload["group_id"], "1806469")

    def test_exam_only_ten_dollar_rule_and_payment_batching(self) -> None:
        # Exam-only invoice (no other_codes): within $10 posts full Rev balance; >$10 holds
        exam_only_inv_1 = RevInvoice(
            "344000201",
            "Doe, Jane",
            date(2026, 11, 24),
            "Authorized",
            payer="Eyemed",
            exam_code="92004",
            balance_due=Decimal("45.00"),
            write_off=Decimal("-55.00"),
        )
        exam_only_inv_2 = RevInvoice(
            "344000202",
            "Smith, John",
            date(2026, 11, 24),
            "Authorized",
            payer="Eyemed",
            exam_code="92014",
            balance_due=Decimal("55.00"),
            write_off=Decimal("-45.00"),
        )
        c1 = EyeMedClaimRecord(
            "124600000201",
            patient_name="Doe, Jane",
            dos=date(2026, 11, 24),
            status="Paid",
            payment_date=date(2026, 11, 30),
            eyemed_paid=Decimal("35.00"),
        )
        c2 = EyeMedClaimRecord(
            "124600000202",
            patient_name="Smith, John",
            dos=date(2026, 11, 24),
            status="Paid",
            payment_date=date(2026, 11, 30),
            eyemed_paid=Decimal("45.00"),
        )
        d1 = evaluate_payment_match(c1, [exam_only_inv_1, exam_only_inv_2])
        d2 = evaluate_payment_match(c2, [exam_only_inv_1, exam_only_inv_2])
        self.assertEqual(d1["action"], "post_rev_balance")
        self.assertEqual(d1["amount_to_post"], Decimal("45.00"))
        self.assertEqual(d2["action"], "post_rev_balance")
        self.assertEqual(d2["amount_to_post"], Decimal("55.00"))

        batches = group_payments_into_batches([d1, d2], as_of_date=date(2026, 12, 1))
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].payer, "Eyemed")
        self.assertEqual(batches[0].payment_date, date(2026, 11, 30))
        self.assertEqual(batches[0].total_amount, Decimal("100.00"))
        self.assertEqual(len(batches[0].items), 2)

        c_over = EyeMedClaimRecord(
            "124600000203",
            patient_name="Doe, Jane",
            dos=date(2026, 11, 24),
            status="Paid",
            eyemed_paid=Decimal("34.99"),
        )
        self.assertEqual(evaluate_payment_match(c_over, [exam_only_inv_1])["action"], "hold_variance_over_10")

        # Pending Payment WITHOUT disbursement_id -> skip_not_paid; WITH disbursement_id -> treated as Paid
        c_pending_no_disb = EyeMedClaimRecord(
            "124600000204",
            patient_name="Doe, Jane",
            dos=date(2026, 11, 24),
            status="Pending Payment",
            eyemed_paid=Decimal("45.00"),
            disbursement_id="",
        )
        self.assertEqual(evaluate_payment_match(c_pending_no_disb, [exam_only_inv_1])["action"], "skip_not_paid")

        c_pending_with_disb = EyeMedClaimRecord(
            "124600000205",
            patient_name="Doe, Jane",
            dos=date(2026, 11, 24),
            status="Pending Payment",
            eyemed_paid=Decimal("45.00"),
            disbursement_id="DISB-9001",
        )
        res_disb = evaluate_payment_match(c_pending_with_disb, [exam_only_inv_1])
        self.assertEqual(res_disb["action"], "post_rev_balance")
        self.assertEqual(res_disb["amount_to_post"], Decimal("45.00"))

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

    def test_dry_run_report_and_multibatch_payment_rendering(self) -> None:
        report = ClaimsRunReport(
            run_date=date(2026, 12, 15),
            run_type="Dry-run live (read-only shadow)",
            is_dry_run=True,
            payments_recorded=[
                PaymentPostingOutcome(
                    claim_number="124600000001",
                    patient_name="Doe, Jane",
                    dos=date(2026, 11, 24),
                    eyemed_paid=Decimal("35.00"),
                    member_resp=Decimal("10.00"),
                    rev_invoice_number="344000101",
                    invoice_summary="344000101 (92004 exam-only)",
                    rev_payment_entered=Decimal("35.00"),
                    balance_after=Decimal("0.00"),
                    payment_date=date(2026, 11, 30),
                ),
                PaymentPostingOutcome(
                    claim_number="124600000002",
                    patient_name="Smith, John",
                    dos=date(2026, 11, 25),
                    eyemed_paid=Decimal("45.00"),
                    member_resp=Decimal("0.00"),
                    rev_invoice_number="344000102",
                    invoice_summary="344000102 (92014 exam-only)",
                    rev_payment_entered=Decimal("45.00"),
                    balance_after=Decimal("0.00"),
                    payment_date=date(2026, 12, 2),
                ),
            ],
            dry_run_actions=[
                PlannedAction(
                    stage="filing",
                    action="submit_and_authorize",
                    patient_name="Doe, Jane",
                    dos=date(2026, 11, 20),
                    summary="Submit VSP claim (group 1840999)",
                )
            ],
        )
        rendered = render_claims_report(report)
        self.assertIn("2 combined Eyemed insurance payments", rendered)
        self.assertIn("## Planned actions (dry-run-live — no writes performed)", rendered)
        self.assertIn("`submit_and_authorize`", rendered)


if __name__ == "__main__":
    unittest.main()
