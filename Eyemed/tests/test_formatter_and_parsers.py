"""Offline tests for EyeMed parsers, interpretation rules (§2.4), edge cases (§3), and note formatting (§4)."""

from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

from eyemed_verifier.formatter import evaluate_verification
from eyemed_verifier.io_loader import load_patients
from eyemed_verifier.models import (
    ClFitBenefit,
    ContactsBenefit,
    DecliningBalance,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SearchRowSummary,
    SvBenefit,
)
from eyemed_verifier.parsers import (
    filter_matching_rows,
    is_out_of_state_address,
    normalize_plan_name_case,
    parse_cle_text,
    parse_contacts_text,
    parse_exam_text,
    parse_eyemed_detail_tables,
    parse_frame_text,
    parse_portal_member_name,
)

VERIF_DATE = date(2026, 12, 1)


class TestSpecExamplesAndFormatting(unittest.TestCase):
    def test_example_1_eligible_single_plan_with_medical(self) -> None:
        patient = PatientInput(
            first_name="Jane",
            last_name="Roe",
            dob=date(1985, 4, 12),
            member_id="12345678901",
        )
        plan = PlanBenefit(
            plan_name="Acme Corp Standard",
            member_id="12345678901",
            group="555111",
            exam=ExamBenefit(eligible=True, copay=10, frequency="every 12 months"),
            cl_fit=parse_cle_text("$0 copay", "10% off retail less $55 allowance"),
            frame=parse_frame_text("$200 allowance, $0 copay, 20% off balance over allowance"),
            sv=SvBenefit(copay=10),
            contacts=parse_contacts_text("$150 allowance, $0 copay"),
            retinal_imaging=39,
            medical_tab_present=True,
        )
        res = evaluate_verification(
            patient, [plan], verification_date=VERIF_DATE, search_by_id="12345678901"
        )
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.tab_status, "Approved")
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM E10. CLE 0/90%-55. F200. SV10. CLS150. Medical (diabetic) exam covered. ID 12345678901. -D",
        )
        self.assertEqual(res.notes_column_note, "JR EM 10. CLE 0/90%-55.")

    def test_example_2_exam_not_eligible_dated_mixed_materials(self) -> None:
        patient = PatientInput(
            first_name="Tom",
            last_name="Baker",
            dob=date(1990, 8, 22),
            member_id="12345678902",
        )
        plan = PlanBenefit(
            plan_name="Metro Vision",
            member_id="12345678902",
            exam=ExamBenefit(
                eligible=False,
                copay=0,
                frequency="once every calendar year",
                next_eligible=date(2027, 1, 1),
            ),
            cl_fit=ClFitBenefit(standard_copay=40, premium_pct=90),
            frame=FrameBenefit(
                allowance=150, eligible=False, next_eligible=date(2028, 7, 28)
            ),
            sv=SvBenefit(copay=0, eligible=False, next_eligible=date(2027, 7, 28)),
            contacts=ContactsBenefit(
                allowance=150, eligible=False, next_eligible=date(2027, 7, 28)
            ),
            retinal_imaging=39,
            medical_tab_present=False,
        )
        res = evaluate_verification(
            patient, [plan], verification_date=VERIF_DATE, search_by_id="12345678902"
        )
        self.assertEqual(res.status, "not_eligible")
        self.assertEqual(res.tab_status, "Declined")
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM exam eligible 1/1/27. CLE 40/90%. F150 eligible 7/28/28. SV0, CLS150 eligible 7/28/27. ID 12345678902. -D",
        )
        self.assertEqual(res.notes_column_note, "TB EM not eligible.")

    def test_example_3_two_plans_literal_and_strict_rules(self) -> None:
        patient = PatientInput(
            first_name="Mei",
            last_name="Lin",
            dob=date(1978, 11, 3),
            member_id="12345678903",
        )
        plan_1 = PlanBenefit(
            plan_name="NORTHGATE PPO",  # Tests ALL-CAPS normalization too!
            member_id="12345678903",
            exam=ExamBenefit(eligible=True, copay=20),
            cl_fit=parse_cle_text("up to $55", "10% off retail"),
            frame=parse_frame_text("35% off retail"),
            sv=SvBenefit(copay=50),
            contacts=parse_contacts_text("", conventional="15% off retail"),
        )
        # Case A: Plan 2 eligible today + combine_equal_frame_cls=False -> matches §4.4 Example 3 block
        plan_2_elig = PlanBenefit(
            plan_name="HARBOR ACCESS PLAN",
            member_id="12345678904",
            exam=ExamBenefit(eligible=True, copay=10),
            cl_fit=parse_cle_text("$0", "$0"),
            frame=FrameBenefit(allowance=130),
            sv=SvBenefit(copay=10),
            contacts=ContactsBenefit(allowance=130),
        )
        res_literal = evaluate_verification(
            patient,
            [plan_1, plan_2_elig],
            verification_date=VERIF_DATE,
            combine_equal_frame_cls=False,
        )
        self.assertEqual(res_literal.status, "eligible")
        self.assertEqual(res_literal.tab_status, "Approved")
        self.assertEqual(
            res_literal.appointment_note,
            "12/01/26 2 EM plans.\n"
            "EM Harbor Access Plan E10. CLE 0/0. F130. SV10. CLS130. ID 12345678904.\n"
            "EM Northgate PPO E20. CLE 55/90%. F35% off retail. SV50. CLS15% off retail. ID 12345678903. -D",
        )
        self.assertEqual(res_literal.notes_column_note, "ML EM 10. CLE 0/0.")

        # Case B: Strict §2.4 (F/CLS130 combined) + §4.2 (Plan 2 exam not eligible until 11/28/27)
        plan_2_future = PlanBenefit(
            plan_name="Harbor Access Plan",
            member_id="12345678904",
            exam=ExamBenefit(
                eligible=False, copay=10, next_eligible=date(2027, 11, 28)
            ),
            cl_fit=ClFitBenefit(standard_copay=0, premium_copay=0),
            frame=FrameBenefit(allowance=130),
            sv=SvBenefit(copay=10),
            contacts=ContactsBenefit(allowance=130),
        )
        res_strict = evaluate_verification(
            patient, [plan_1, plan_2_future], verification_date=VERIF_DATE
        )
        self.assertEqual(res_strict.status, "eligible")
        self.assertEqual(res_strict.tab_status, "Approved")
        self.assertEqual(
            res_strict.appointment_note,
            "12/01/26 2 EM plans.\n"
            "EM Northgate PPO E20. CLE 55/90%. F35% off retail. SV50. CLS15% off retail. ID 12345678903.\n"
            "EM Harbor Access Plan exam eligible 11/28/27. CLE 0/0. F/CLS130. SV10. ID 12345678904. -D",
        )
        # Only Plan 1's exam is eligible today, so Notes col uses Plan 1 ($20)
        self.assertEqual(res_strict.notes_column_note, "ML EM 20. CLE 55/90%.")

    def test_cle_10_percent_off_retail_means_90_percent_patient_pays(self) -> None:
        cle = parse_cle_text("$40", "10% off retail")
        self.assertEqual(cle.standard_copay, 40)
        self.assertEqual(cle.premium_pct, 90)
        self.assertIsNone(cle.premium_allowance)

    def test_same_frame_and_cls_combined_and_optos_jnj_declining_balance(self) -> None:
        patient = PatientInput(first_name="Alex", last_name="Kim", dob=date(1992, 5, 1))
        plan = PlanBenefit(
            plan_name="Tech Vision",
            member_id="999000111",
            exam=ExamBenefit(eligible=True, copay=0),
            cl_fit=ClFitBenefit(standard_copay=0, premium_pct=90),
            frame=FrameBenefit(allowance=150),
            sv=SvBenefit(copay=0),
            contacts=ContactsBenefit(allowance=150),
            retinal_imaging=0,  # Not $39 -> include 'Optos 0.'
            declining_balance=DecliningBalance(
                starting=500, remaining=420, shared_with_cle=True
            ),
        )
        res = evaluate_verification(patient, [plan], verification_date=VERIF_DATE)
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM E0. Optos 0. CLE 0/90%. F/CLS150. SV0. CLE/materials combined 420. ID 999000111. -D",
        )
        self.assertEqual(res.notes_column_note, "AK EM 0. Optos 0. CLE 0/90%.")

        # Optos >= $39 is omitted in both Appointment and Notes column
        plan_optos_45 = PlanBenefit(
            plan_name="Tech Vision",
            member_id="999000111",
            exam=ExamBenefit(eligible=True, copay=10),
            cl_fit=ClFitBenefit(standard_copay=40, premium_pct=90),
            frame=FrameBenefit(allowance=150),
            sv=SvBenefit(copay=0),
            contacts=ContactsBenefit(allowance=150),
            retinal_imaging=45,
        )
        res_45 = evaluate_verification(patient, [plan_optos_45], verification_date=VERIF_DATE)
        self.assertEqual(
            res_45.appointment_note,
            "12/01/26 EM E10. CLE 40/90%. F/CLS150. SV0. ID 999000111. -D",
        )
        self.assertEqual(res_45.notes_column_note, "AK EM 10. CLE 40/90%.")

        # J&J covered rule (§2.4)
        jnj_plan = PlanBenefit(
            plan_name="Corp J&J Plan",
            member_id="999000222",
            exam=ExamBenefit(eligible=True, copay=10),
            frame=FrameBenefit(allowance=200),
            sv=SvBenefit(copay=10),
            contacts=parse_contacts_text("Annual supply of J&J lenses covered"),
        )
        res_jnj = evaluate_verification(patient, [jnj_plan], verification_date=VERIF_DATE)
        self.assertEqual(
            res_jnj.appointment_note,
            "12/01/26 EM E10. F200. SV10. CLS J&J covered. ID 999000222. -D",
        )

    def test_declining_balance_zero_remaining_marks_materials_future_eligible(self) -> None:
        patient = PatientInput(first_name="Sam", last_name="Patel", dob=date(1988, 3, 9))
        plan = PlanBenefit(
            plan_name="Shared Balance Plan",
            member_id="888777666",
            exam=ExamBenefit(eligible=True, copay=10),
            frame=FrameBenefit(allowance=200, eligible=True),
            sv=SvBenefit(copay=0, eligible=True),
            contacts=ContactsBenefit(allowance=200, eligible=True),
            declining_balance=DecliningBalance(
                starting=200, remaining=0, eligible_date=date(2027, 6, 15)
            ),
        )
        res = evaluate_verification(patient, [plan], verification_date=VERIF_DATE)
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM E10. F/CLS200, SV0 eligible 6/15/27. ID 888777666. -D",
        )

    def test_both_exam_and_all_materials_not_eligible_same_date(self) -> None:
        patient = PatientInput(
            first_name="Dana",
            last_name="Cruz",
            dob=date(1995, 2, 14),
            is_returning_patient=True,
        )
        dt = date(2027, 5, 10)
        plan = PlanBenefit(
            plan_name="Standard",
            member_id="777111222",
            exam=ExamBenefit(eligible=False, copay=10, next_eligible=dt),
            frame=FrameBenefit(allowance=150, eligible=False, next_eligible=dt),
            sv=SvBenefit(copay=10, eligible=False, next_eligible=dt),
            contacts=ContactsBenefit(allowance=150, eligible=False, next_eligible=dt),
        )
        res = evaluate_verification(patient, [plan], verification_date=VERIF_DATE)
        self.assertEqual(res.status, "not_eligible")
        self.assertEqual(res.tab_status, "Declined")
        self.assertIn("needs_lee_check", res.flags)
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM exam, materials eligible 5/10/27. ID 777111222. -D",
        )

    def test_inactive_plan_no_invented_date(self) -> None:
        patient = PatientInput(first_name="Chris", last_name="Lee", dob=date(1975, 9, 1))
        plan = PlanBenefit(
            plan_name="Old Employer Plan",
            member_id="444333222",
            plan_inactive=True,
            exam=ExamBenefit(eligible=False),
        )
        res = evaluate_verification(patient, [plan], verification_date=VERIF_DATE)
        self.assertEqual(res.status, "not_eligible")
        self.assertEqual(res.tab_status, "Declined")
        self.assertIn("plan_inactive", res.flags)
        self.assertEqual(res.appointment_note, "12/01/26 EM not eligible. ID 444333222. -D")
        self.assertEqual(res.notes_column_note, "CL EM not eligible.")

    def test_occupational_plan_ignored_and_out_of_state_flagged(self) -> None:
        patient = PatientInput(first_name="Nina", last_name="Shah", dob=date(1991, 7, 19))
        occ_plan = PlanBenefit(
            plan_name="Occupational Plan",
            member_id="111000999",
            exam=ExamBenefit(eligible=True, copay=0),
        )
        vision_plan = PlanBenefit(
            plan_name="Microsoft General Vision",
            member_id="111000888",
            member_address="742 Evergreen Terrace, Seattle, WA 98101",
            exam=ExamBenefit(eligible=True, copay=10),
            frame=FrameBenefit(allowance=200),
            sv=SvBenefit(copay=0),
            contacts=ContactsBenefit(allowance=200),
        )
        safety_plan = PlanBenefit(
            plan_name="Acme SAFETY",
            member_id="111000777",
            exam=ExamBenefit(eligible=False, not_covered=True),
        )
        from eyemed_verifier.parsers import is_occupational_plan

        self.assertTrue(is_occupational_plan("Acme SAFETY"))
        self.assertFalse(is_occupational_plan("VDT Computer Vision Plan"))
        res = evaluate_verification(
            patient, [occ_plan, safety_plan, vision_plan], verification_date=VERIF_DATE
        )
        # Occupational plan ignored -> only 1 plan remains, so plan name is NOT printed!
        # Out-of-state address is NOT flagged per Dec 10 rule update.
        self.assertEqual(len(res.plans), 1)
        self.assertNotIn("out_of_state_address", res.flags)
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM E10. F/CLS200. SV0. ID 111000888. -D",
        )
        self.assertFalse(is_out_of_state_address("100 Main St, San Jose, CA 95113"))
        self.assertTrue(is_out_of_state_address("500 Pine St, Austin, TX 78701"))

    def test_insurer_routing_aetna_and_assignment_plans(self) -> None:
        # Aetna on TAB + NOT found on EyeMed -> out of scope, DO NOT label EM (§0)
        p_aetna = PatientInput(
            first_name="Robin",
            last_name="Ford",
            dob=date(1982, 1, 20),
            tab_insurer="Aetna",
        )
        res_aetna_nf = evaluate_verification(p_aetna, [], verification_date=VERIF_DATE)
        self.assertEqual(res_aetna_nf.status, "out_of_scope")
        self.assertIn("route_to_aetna", res_aetna_nf.flags)
        self.assertIsNone(res_aetna_nf.appointment_note)
        self.assertIsNone(res_aetna_nf.notes_column_note)

        # Aetna on TAB + FOUND on EyeMed -> IT IS EyeMed, label EM! (§0)
        plan = PlanBenefit(
            plan_name="EyeMed Access",
            member_id="555666777",
            exam=ExamBenefit(eligible=True, copay=15),
        )
        res_aetna_found = evaluate_verification(
            p_aetna, [plan], verification_date=VERIF_DATE
        )
        self.assertEqual(res_aetna_found.status, "eligible")
        self.assertEqual(
            res_aetna_found.appointment_note, "12/01/26 EM E15. ID 555666777. -D"
        )

        # VSP / Spectera -> out of scope immediately (§0)
        p_vsp = PatientInput(
            first_name="Robin",
            last_name="Ford",
            dob=date(1982, 1, 20),
            tab_insurer="VSP",
        )
        res_vsp = evaluate_verification(p_vsp, [], verification_date=VERIF_DATE)
        self.assertEqual(res_vsp.status, "out_of_scope")
        self.assertIn("out_of_scope_insurer", res_vsp.flags)

    def test_load_dummy_csv_and_json_fixtures(self) -> None:
        root = Path(__file__).resolve().parent.parent
        json_patients = load_patients(root / "fixtures" / "dummy_patients.json")
        csv_patients = load_patients(root / "fixtures" / "dummy_patients.csv")
        self.assertEqual(len(json_patients), 3)
        self.assertEqual(len(csv_patients), 3)
        self.assertEqual(json_patients[0].tab_display_name, "Roe, Jane")
        self.assertEqual(csv_patients[1].is_returning_patient, True)
        self.assertEqual(normalize_plan_name_case("ANTHEM BLUE VIEW PPO"), "Anthem Blue View PPO")

    def test_parse_portal_member_name_formats(self) -> None:
        self.assertEqual(parse_portal_member_name("ROE, JANE"), ("JANE", "ROE"))
        self.assertEqual(parse_portal_member_name("TRAN, TIFFANY UYEN"), ("TIFFANY UYEN", "TRAN"))
        self.assertEqual(parse_portal_member_name("Jane Roe"), ("Jane", "Roe"))

    def test_parse_eyemed_detail_tables_example_1_and_2_and_declining_and_inactive(self) -> None:
        # Example 1 via live EyeMed DOM table structure
        plan1 = parse_eyemed_detail_tables(
            info_map={
                "Member Name:": "ROE, JANE",
                "Member ID:": "12345678901",
                "Address:": "100 Castro St, Mountain View, CA 94041",
                "Responsible Member:": "ROE, JANE",
                "Network:": "Insight",
                "Group:": "Acme Corp Standard",
                "Benefit Level:": "Standard",
            },
            elig_rows=[
                {"service": "Exam", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
                {"service": "Contact Lens Fit & Follow-Up", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
                {"service": "Frame", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
                {"service": "Lenses", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
                {"service": "Contact Lenses", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
            ],
            benefits_rows=[
                ("Comprehensive Eye Exam", "$10 copay"),
                ("Standard Contact Lens Fit & Follow-Up", "$0 copay"),
                ("Premium Contact Lens Fit & Follow-Up", "10% off retail less $55 allowance"),
                ("Retinal Imaging", "Up to $39"),
                ("Any Available Frame", "$200 allowance, $0 copay, 20% off balance over allowance"),
                ("Single Vision", "$10 copay"),
                ("Conventional Contact Lenses", "$150 allowance, $0 copay"),
            ],
            declining_rows=[],
            medical_tab_present=True,
            additional_purchase_tab_present=True,
        )
        p1 = PatientInput(first_name="Jane", last_name="Roe", dob=date(1985, 4, 12), member_id="12345678901")
        r1 = evaluate_verification(p1, [plan1], verification_date=VERIF_DATE, search_by_id="12345678901")
        self.assertEqual(
            r1.appointment_note,
            "12/01/26 EM E10. CLE 0/90%-55. F200. SV10. CLS150. Medical (diabetic) exam covered. ID 12345678901. -D",
        )

        # Example 2 mixed eligibility via #facetsElig
        plan2 = parse_eyemed_detail_tables(
            info_map={"Member ID:": "12345678902", "Group:": "Metro Vision"},
            elig_rows=[
                {"service": "Exam", "eligible": "No", "next_date": "01/01/2027", "frequency": "once every calendar year"},
                {"service": "Frame", "eligible": "No", "next_date": "07/28/2028", "frequency": "every 24 months"},
                {"service": "Lenses", "eligible": "No", "next_date": "07/28/2027", "frequency": "every 12 months"},
                {"service": "Contact Lenses", "eligible": "No", "next_date": "07/28/2027", "frequency": "every 12 months"},
            ],
            benefits_rows=[
                ("Eye Exam", "$0 copay"),
                ("Standard Contact Lens Fit", "$40 copay"),
                ("Premium Contact Lens Fit", "10% off retail"),
                ("Frame", "$150 allowance"),
                ("Single Vision", "$0 copay"),
                ("Disposable Contact Lenses", "$150 allowance"),
            ],
            declining_rows=[],
            medical_tab_present=False,
            additional_purchase_tab_present=False,
        )
        p2 = PatientInput(first_name="Tom", last_name="Baker", dob=date(1990, 8, 22), member_id="12345678902")
        r2 = evaluate_verification(p2, [plan2], verification_date=VERIF_DATE, search_by_id="12345678902")
        self.assertEqual(
            r2.appointment_note,
            "12/01/26 EM exam eligible 1/1/27. CLE 40/90%. F150 eligible 7/28/28. SV0, CLS150 eligible 7/28/27. ID 12345678902. -D",
        )

        # Declining balance shared with CLE
        plan_db = parse_eyemed_detail_tables(
            info_map={"Member ID:": "999000111", "Group:": "Tech Vision"},
            elig_rows=[{"service": "Exam", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"}],
            benefits_rows=[
                ("Exam", "$0 copay"),
                ("Standard Fit", "$0 copay"),
                ("Premium Fit", "10% off retail"),
                ("Frame", "$150 allowance"),
                ("Single Vision", "$0 copay"),
                ("Contact Lenses", "$150 allowance"),
                ("Retinal Imaging", "$0"),
            ],
            declining_rows=[
                {"package": "Contact Lens Fit & Materials Combined", "starting": "$500", "remaining": "$420"}
            ],
            medical_tab_present=False,
            additional_purchase_tab_present=False,
        )
        p_db = PatientInput(first_name="Alex", last_name="Kim", dob=date(1992, 5, 1))
        r_db = evaluate_verification(p_db, [plan_db], verification_date=VERIF_DATE)
        self.assertEqual(
            r_db.appointment_note,
            "12/01/26 EM E0. Optos 0. CLE 0/90%. F/CLS150. SV0. CLE/materials combined 420. ID 999000111. -D",
        )
        self.assertEqual(r_db.notes_column_note, "AK EM 0. Optos 0. CLE 0/90%.")

        # Inactive plan
        plan_inact = parse_eyemed_detail_tables(
            info_map={"Member ID:": "444333222", "Status:": "Inactive"},
            elig_rows=[{"service": "Exam", "eligible": "Inactive", "next_date": "", "frequency": ""}],
            benefits_rows=[],
            declining_rows=[],
            medical_tab_present=False,
            additional_purchase_tab_present=False,
        )
        self.assertTrue(plan_inact.plan_inactive)

        # Missing/unclassifiable tables must raise ValueError instead of guessing (§0)
        with self.assertRaises(ValueError):
            parse_eyemed_detail_tables(
                info_map={"Member ID:": "000"},
                elig_rows=[],
                benefits_rows=[],
                declining_rows=[],
                medical_tab_present=False,
                additional_purchase_tab_present=False,
            )

    def test_eligible_exam_with_none_copay_marks_needs_review_never_guesses_e0(self) -> None:
        patient = PatientInput(first_name="Jane", last_name="Roe", dob=date(1985, 4, 12))
        plan = PlanBenefit(
            plan_name="Broken Plan",
            member_id="12345678901",
            exam=ExamBenefit(eligible=True, copay=None),
        )
        res = evaluate_verification(patient, [plan], verification_date=VERIF_DATE)
        self.assertEqual(res.status, "needs_review")
        self.assertIn("missing_exam_copay", res.flags)
        self.assertIsNone(res.appointment_note)
        self.assertIsNone(res.notes_column_note)
        self.assertIsNone(res.tab_status)

    def test_last_name_suffix_matching_and_mismatch(self) -> None:
        p_davis = PatientInput(first_name="Arthur", last_name="Davis", dob=date(1975, 5, 15), member_id="999111222")
        row_concat = SearchRowSummary(
            row_index=0,
            first_name="ARTHUR",
            last_name="DAVISIII",
            dob=date(1975, 5, 15),
            member_id="999111222",
        )
        matches, flags = filter_matching_rows(p_davis, [row_concat])
        self.assertEqual(len(matches), 1)
        self.assertEqual(flags, [])

        p_smith = PatientInput(first_name="John", last_name="Smith", dob=date(1980, 1, 2), member_id="111222333")
        row_jr = SearchRowSummary(
            row_index=0,
            first_name="JOHN",
            last_name="SMITH JR",
            dob=date(1980, 1, 2),
            member_id="111222333",
        )
        matches_jr, flags_jr = filter_matching_rows(p_smith, [row_jr])
        self.assertEqual(len(matches_jr), 1)
        self.assertEqual(flags_jr, [])

        row_other = SearchRowSummary(
            row_index=0,
            first_name="JOHN",
            last_name="JONES",
            dob=date(1980, 1, 2),
            member_id="111222333",
        )
        matches_diff, flags_diff = filter_matching_rows(p_smith, [row_other])
        self.assertEqual(matches_diff, [])
        self.assertEqual(flags_diff, ["last_name_mismatch"])

    def test_plan_name_group_id_strip_acronyms_and_shared_declining_f_cls(self) -> None:
        self.assertEqual(
            normalize_plan_name_case("BVV CA FS EP CUST (1029197)"),
            "BVV CA FS EP CUST",
        )
        self.assertEqual(
            normalize_plan_name_case("BVV EMB EX FI EP CA CDI (1040482)"),
            "BVV EMB EX FI EP CA CDI",
        )

        patient = PatientInput(first_name="Alex", last_name="Kim", dob=date(2020, 1, 1))
        plan = PlanBenefit(
            plan_name="Microsoft General (1055392)",
            member_id="999888777",
            exam=ExamBenefit(eligible=True, copay=0),
            cl_fit=ClFitBenefit(standard_copay=0, premium_copay=0),
            frame=FrameBenefit(allowance=None, copay=0),
            sv=SvBenefit(copay=None),
            contacts=ContactsBenefit(
                allowance=None,
                copay=0,
                conventional="15% off retail price",
                disposable="100% of amount over remaining balance",
            ),
            declining_balance=DecliningBalance(
                starting=500, remaining=500, shared_with_cle=True
            ),
        )
        res = evaluate_verification(patient, [plan], verification_date=VERIF_DATE)
        self.assertEqual(
            res.appointment_note,
            "12/01/26 EM E0. CLE 0/0. F/CLS500. ID 999888777. -D",
        )
        self.assertEqual(res.notes_column_note, "AK EM 0. CLE 0/0.")

    def test_dec15_crosscheck_rules(self) -> None:
        # #1 & #4: Two plans -> lower exam copay wins for Notes col (including Optos < $39) + trimmed lines <= 100
        p_two = PatientInput(first_name="Alex", last_name="Kim", dob=date(1990, 2, 2))
        plan_hi = PlanBenefit(
            plan_name="BVV CA FS EP CUST (1029197)",
            member_id="10000000001",
            exam=ExamBenefit(eligible=True, copay=25),
            cl_fit=ClFitBenefit(standard_copay=55, premium_pct=90),
            frame=FrameBenefit(allowance=130),
            sv=SvBenefit(copay=25),
            contacts=ContactsBenefit(allowance=130),
            retinal_imaging=39,
        )
        plan_lo = PlanBenefit(
            plan_name="BVV EMB EX FI EP CA CDI (1040482)",
            member_id="10000000002",
            exam=ExamBenefit(eligible=True, copay=0),
            cl_fit=ClFitBenefit(standard_copay=55, premium_pct=90),
            frame=FrameBenefit(allowance=None, discount_only_text="35% off retail"),
            sv=SvBenefit(copay=50),
            contacts=ContactsBenefit(allowance=None, conventional="15% off retail price"),
            retinal_imaging=0,
        )
        res_two = evaluate_verification(p_two, [plan_hi, plan_lo], verification_date=VERIF_DATE)
        lines = (res_two.appointment_note or "").splitlines()
        self.assertEqual(lines[0], "12/01/26 2 EM plans.")
        self.assertEqual(
            lines[1],
            "EM EMB EX FI EP E0. Optos 0. CLE 55/90%. F35% off retail. SV50. CLS15% off retail. ID 10000000002.",
        )
        self.assertTrue(lines[2].startswith("EM CA FS EP CUST E25."))
        self.assertTrue(lines[2].endswith("-D"))
        self.assertFalse(lines[1].endswith("-D"))
        for ln in lines:
            self.assertLessEqual(len(ln), 100)
        self.assertEqual(res_two.notes_column_note, "AK EM 0. Optos 0. CLE 55/90%.")

        # #2: Optos omitted when exam is not eligible
        plan_ne = PlanBenefit(
            plan_name="Standard",
            member_id="10000000003",
            exam=ExamBenefit(eligible=False, copay=0, next_eligible=date(2027, 1, 1)),
            retinal_imaging=0,
        )
        res_ne = evaluate_verification(p_two, [plan_ne], verification_date=VERIF_DATE)
        self.assertEqual(
            res_ne.appointment_note,
            "12/01/26 EM exam eligible 1/1/27. ID 10000000003. -D",
        )
        self.assertEqual(res_ne.notes_column_note, "AK EM not eligible.")

        # #3 & #11: Standard CLE Not covered / 100% of retail -> 100%/90%, and keep -40/-55
        cle_nc = parse_cle_text("Not covered", "10% off retail")
        self.assertEqual(cle_nc.standard_copay, 100)
        self.assertTrue(cle_nc.standard_is_pct)
        cle_100 = parse_cle_text("100% of retail", "10% off retail")
        self.assertTrue(cle_100.standard_is_pct)
        cle_allow = parse_cle_text("$0 copay", "10% off retail less $40 allowance")
        plan_cle = PlanBenefit(
            plan_name="Std",
            member_id="10000000004",
            exam=ExamBenefit(eligible=True, copay=10),
            cl_fit=cle_nc,
        )
        self.assertIn("CLE 100%/90%.", evaluate_verification(p_two, [plan_cle], verification_date=VERIF_DATE).appointment_note or "")
        plan_cle.cl_fit = cle_allow
        self.assertIn("CLE 0/90%-40.", evaluate_verification(p_two, [plan_cle], verification_date=VERIF_DATE).appointment_note or "")

        # #5: ID mismatch removed completely
        p_id = PatientInput(first_name="Alex", last_name="Kim", dob=date(1990, 2, 2), member_id="OLD_999")
        res_id = evaluate_verification(p_id, [plan_cle], verification_date=VERIF_DATE)
        self.assertNotIn("id_mismatch", res_id.flags)
        self.assertIsNone(res_id.id_mismatch_detail)

        # #6: Cigna routing (found -> EM; not found -> out_of_scope + carrier_label='Cigna')
        p_cig = PatientInput(first_name="Alex", last_name="Kim", dob=date(1990, 2, 2), tab_insurer="Cigna")
        res_cig_nf = evaluate_verification(p_cig, [], verification_date=VERIF_DATE)
        self.assertEqual(res_cig_nf.status, "out_of_scope")
        self.assertIn("route_to_cigna", res_cig_nf.flags)
        self.assertEqual(res_cig_nf.carrier_label, "Cigna")
        self.assertIsNone(res_cig_nf.appointment_note)
        res_cig_ok = evaluate_verification(p_cig, [plan_cle], verification_date=VERIF_DATE)
        self.assertEqual(res_cig_ok.status, "eligible")

        # #7: Materials-only plan
        plan_mat = parse_eyemed_detail_tables(
            info_map={"Member ID:": "10000000005", "Group:": "Materials Only Plan"},
            elig_rows=[
                {"service": "Frame", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
                {"service": "Lenses", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
                {"service": "Contact Lenses", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"},
            ],
            benefits_rows=[
                ("Frame", "$150 allowance"),
                ("Single Vision", "$10 copay"),
                ("Disposable Contact Lenses", "$150 allowance"),
            ],
            declining_rows=[],
            medical_tab_present=False,
            additional_purchase_tab_present=False,
        )
        res_mat = evaluate_verification(p_two, [plan_mat], verification_date=VERIF_DATE)
        self.assertEqual(res_mat.status, "materials_only")
        self.assertIsNone(res_mat.tab_status)
        self.assertIn("needs_exam_oop_confirmation", res_mat.flags)
        self.assertEqual(
            res_mat.appointment_note,
            "12/01/26 EM materials only. F/CLS150. SV10. ID 10000000005. -D",
        )
        self.assertEqual(res_mat.notes_column_note, "AK EM materials only.")

        # #8: Combined materials declining balance without CLE
        plan_comb = PlanBenefit(
            plan_name="Employer Vision",
            member_id="10000000006",
            exam=ExamBenefit(eligible=True, copay=0),
            declining_balance=DecliningBalance(starting=425, remaining=425, shared_with_cle=False),
        )
        res_comb = evaluate_verification(p_two, [plan_comb], verification_date=VERIF_DATE)
        self.assertEqual(
            res_comb.appointment_note,
            "12/01/26 EM E0. F/SV/CLS425 combined. ID 10000000006. -D",
        )

        # #9 & #10: Exam % copay + Optos 'Covered in full' -> Optos 0.
        plan_pct = parse_eyemed_detail_tables(
            info_map={"Member ID:": "10000000007", "Group:": "Pct Exam Plan"},
            elig_rows=[{"service": "Exam", "eligible": "Yes", "next_date": "", "frequency": "every 12 months"}],
            benefits_rows=[
                ("Comprehensive Eye Exam", "10% of retail"),
                ("Retinal Imaging", "Covered in full"),
            ],
            declining_rows=[],
            medical_tab_present=False,
            additional_purchase_tab_present=False,
        )
        res_pct = evaluate_verification(p_two, [plan_pct], verification_date=VERIF_DATE)
        self.assertEqual(
            res_pct.appointment_note,
            "12/01/26 EM E10%. Optos 0. ID 10000000007. -D",
        )
        self.assertEqual(res_pct.notes_column_note, "AK EM 10%. Optos 0.")
        self.assertTrue(parse_exam_text("Not covered").not_covered)

        # #13: Multi-word and hyphenated last-name initials
        self.assertEqual(
            PatientInput(first_name="Ana", last_name="Morales Garcia", dob=date(1990, 1, 1)).initials,
            "AMG",
        )
        self.assertEqual(
            PatientInput(first_name="Maya", last_name="Morales-Perez", dob=date(1990, 1, 1)).initials,
            "MMP",
        )
        self.assertEqual(
            PatientInput(first_name="John", last_name="Smith Jr", dob=date(1990, 1, 1)).initials,
            "JS",
        )

    def test_build_name_search_permutations_and_multi_token_row_matching(self) -> None:
        from eyemed_verifier.parsers import build_name_search_permutations

        # Standard 2-token name returns no extra permutations
        self.assertEqual(build_name_search_permutations("Jane", "Roe"), [])

        # 5-token synthetic name tries single first/last first, then compound and other permutations
        perms = build_name_search_permutations("Alpha", "Beta Gamma Delta Epsilon")
        self.assertTrue(perms)
        self.assertEqual(perms[0], ("Alpha", "Epsilon"))
        self.assertEqual(perms[1], ("Alpha", "Beta"))
        self.assertEqual(perms[2], ("Alpha", "Delta Epsilon"))
        self.assertLessEqual(len(perms), 12)
        self.assertEqual(len(perms), len({(f.lower(), l.lower()) for f, l in perms}))

        patient = PatientInput(
            first_name="Alpha",
            last_name="Beta Gamma Delta Epsilon",
            dob=date(1991, 6, 15),
        )
        compound_match = SearchRowSummary(
            row_index=0,
            first_name="ALPHA BETA",
            last_name="DELTA EPSILON",
            dob=date(1991, 6, 15),
            member_id="90000000001",
            plan_name="Synthetic Plan",
        )
        wrong_dob = SearchRowSummary(
            row_index=1,
            first_name="ALPHA BETA",
            last_name="DELTA EPSILON",
            dob=date(1990, 1, 1),
            member_id="90000000002",
            plan_name="Synthetic Plan",
        )
        unrelated_surname = SearchRowSummary(
            row_index=2,
            first_name="ALPHA",
            last_name="ZETA",
            dob=date(1991, 6, 15),
            member_id="90000000003",
            plan_name="Synthetic Plan",
        )
        matches, flags = filter_matching_rows(patient, [compound_match, wrong_dob, unrelated_surname])
        self.assertEqual(matches, [compound_match])
        self.assertEqual(flags, [])

        # Reject when only wrong-DOB or unrelated surname rows exist
        self.assertEqual(filter_matching_rows(patient, [wrong_dob])[0], [])
        self.assertEqual(filter_matching_rows(patient, [unrelated_surname])[0], [])

    def test_reversed_name_row_matching_requires_dob_match(self) -> None:
        patient = PatientInput(first_name="Avery", last_name="Jordan", dob=date(1992, 4, 20))
        swapped_ok = SearchRowSummary(
            row_index=0,
            first_name="JORDAN",
            last_name="AVERY",
            dob=date(1992, 4, 20),
            member_id="90000000010",
            plan_name="Synthetic Plan",
        )
        swapped_wrong_dob = SearchRowSummary(
            row_index=1,
            first_name="JORDAN",
            last_name="AVERY",
            dob=date(1990, 1, 1),
            member_id="90000000011",
            plan_name="Synthetic Plan",
        )
        matches, flags = filter_matching_rows(patient, [swapped_ok, swapped_wrong_dob])
        self.assertEqual(matches, [swapped_ok])
        self.assertEqual(flags, [])
        self.assertEqual(filter_matching_rows(patient, [swapped_wrong_dob])[0], [])

    def test_single_letter_typo_matching_requires_dob_and_prefix(self) -> None:
        p_last = PatientInput(first_name="Avery", last_name="Kestrelar", dob=date(1992, 4, 20))
        last_typo_ok = SearchRowSummary(
            row_index=0,
            first_name="AVERY",
            last_name="KESTRELA",
            dob=date(1992, 4, 20),
            member_id="90000000020",
            plan_name="Synthetic Plan",
        )
        last_typo_wrong_dob = SearchRowSummary(
            row_index=1,
            first_name="AVERY",
            last_name="KESTRELA",
            dob=date(1990, 1, 1),
            member_id="90000000021",
            plan_name="Synthetic Plan",
        )
        last_two_edits = SearchRowSummary(
            row_index=2,
            first_name="AVERY",
            last_name="KESTREL",
            dob=date(1992, 4, 20),
            member_id="90000000022",
            plan_name="Synthetic Plan",
        )
        self.assertEqual(
            filter_matching_rows(p_last, [last_typo_ok, last_typo_wrong_dob, last_two_edits])[0],
            [last_typo_ok],
        )

        p_first = PatientInput(first_name="Aurelia", last_name="Jordan", dob=date(1993, 5, 10))
        first_typo_ok = SearchRowSummary(
            row_index=0,
            first_name="AURELA",
            last_name="JORDAN",
            dob=date(1993, 5, 10),
            member_id="90000000023",
            plan_name="Synthetic Plan",
        )
        self.assertEqual(filter_matching_rows(p_first, [first_typo_ok])[0], [first_typo_ok])

        # Short 3-letter surname must NOT fuzzy-match (e.g. Lin vs Lim)
        p_short = PatientInput(first_name="Amy", last_name="Lin", dob=date(1993, 5, 10))
        short_row = SearchRowSummary(
            row_index=0,
            first_name="AMY",
            last_name="LIM",
            dob=date(1993, 5, 10),
            member_id="90000000024",
            plan_name="Synthetic Plan",
        )
        self.assertEqual(filter_matching_rows(p_short, [short_row])[0], [])

    def test_truncation_fixes_cle_uc_incomplete_zero_and_missing_flags(self) -> None:
        patient = PatientInput(first_name="Alex", last_name="Kim", dob=date(1990, 5, 10))

        # 1. UC-allowance CLE format ('CLE 0/UC-$60') + allowance-only ignoring % discount
        cle_uc = parse_cle_text("$0 copay", "Usual & Customary less $60")
        self.assertEqual(cle_uc.standard_copay, 0)
        self.assertEqual(cle_uc.premium_uc_allowance, 60)
        self.assertIsNone(cle_uc.premium_copay)

        plan_uc = PlanBenefit(
            plan_name="Synthetic UC Plan",
            member_id="900000001",
            exam=ExamBenefit(eligible=True, copay=0),
            cl_fit=cle_uc,
            frame=parse_frame_text("Allowance of $180; 20% off balance"),
            sv=SvBenefit(copay=0),
            contacts=parse_contacts_text("$150 allowance; 15% off balance over allowance"),
        )
        res_uc = evaluate_verification(patient, [plan_uc], verification_date=VERIF_DATE)
        self.assertEqual(res_uc.status, "eligible")
        self.assertEqual(
            res_uc.appointment_note,
            "12/01/26 EM E0. CLE 0/UC-$60. F180. SV0. CLS150. ID 900000001. -D",
        )
        self.assertEqual(res_uc.notes_column_note, "AK EM 0. CLE 0/UC-$60.")
        self.assertEqual(res_uc.flags, [])

        # 2. Incomplete CLE (missing premium) omits CLE token and emits missing_cle (never bare 'CLE.' or fake '/0')
        incomplete_cle = ClFitBenefit(standard_copay=55, premium_pct=None, premium_copay=None)
        plan_inc = PlanBenefit(
            plan_name="Synthetic Incomplete Plan",
            member_id="900000002",
            exam=ExamBenefit(eligible=True, copay=10),
            cl_fit=incomplete_cle,
            frame=None,
            sv=None,
            contacts=None,
        )
        res_inc = evaluate_verification(patient, [plan_inc], verification_date=VERIF_DATE)
        self.assertNotIn("CLE", res_inc.appointment_note or "")
        self.assertNotIn("CLE", res_inc.notes_column_note or "")
        for f in ("missing_cle", "missing_frame", "missing_sv", "missing_cls"):
            self.assertIn(f, res_inc.flags)

        # 3. Blank TAB insurer + not_found flags blank_tab_insurer_check_other_carriers and omits N. Notes
        p_blank = PatientInput(first_name="Sam", last_name="Lee", dob=date(1992, 1, 1), tab_insurer=None)
        res_nf = evaluate_verification(p_blank, [], verification_date=VERIF_DATE)
        self.assertEqual(res_nf.status, "not_found")
        self.assertIn("blank_tab_insurer_check_other_carriers", res_nf.flags)
        self.assertIsNone(res_nf.notes_column_note)

        # 4. Self Pay + not_found omits N. Notes; listed EyeMed + not_found keeps '<initials> EM not found.'
        p_self = PatientInput(first_name="Sam", last_name="Lee", dob=date(1992, 1, 1), tab_insurer="Self Pay")
        self.assertIsNone(evaluate_verification(p_self, [], verification_date=VERIF_DATE).notes_column_note)
        p_em = PatientInput(first_name="Sam", last_name="Lee", dob=date(1992, 1, 1), tab_insurer="EyeMed")
        self.assertEqual(
            evaluate_verification(p_em, [], verification_date=VERIF_DATE).notes_column_note,
            "SL EM not found.",
        )


if __name__ == "__main__":
    unittest.main()
