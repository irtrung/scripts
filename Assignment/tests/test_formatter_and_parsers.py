"""Offline tests for Assignment / VSP ID hunt (§2.2), parsers (§2), edge cases (§3), and note/filing format (§4)."""

from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

from assignment_verifier.formatter import (
    DEFAULT_1900_OPERATOR_NOTE,
    evaluate_verification,
)
from assignment_verifier.io_loader import load_patients
from assignment_verifier.models import (
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SvBenefit,
    VcpSubmissionInfo,
)
from assignment_verifier.parsers import (
    classify_carrier,
    compute_vcp_date_span,
    hunt_member_id,
    parse_subscriber_dob,
    parse_vcp_exam_fields,
    resolve_subscriber_employer,
)

VERIF_DATE = date(2026, 12, 1)


class TestSpecExamplesAndFormatting(unittest.TestCase):
    def test_example_1_vsp_eligible_single_plan(self) -> None:
        """§4.4 Example 1 — VSP eligible, single plan (Auth recorded in JSON, omitted from VSP note)."""
        patient = PatientInput(
            first_name="Jordan",
            last_name="Ellis",
            dob=date(1988, 6, 14),
            carrier="VSP",
            appointment_date=VERIF_DATE,
            ssn_last4="5678",
        )
        sub = VcpSubmissionInfo(
            submission_id="SUB-1",
            submitted_at="2026-12-01T09:00:00Z",
            status="Completed",
            date_span="2026-11-25 to 2026-12-01",
        )
        plan = PlanBenefit(
            plan_name="VSP Choice Plan",
            member_id="5678",
            auth_id="AUTH-HIDDEN-ON-VSP",
            subscriber="Jordan Ellis",
            subscriber_dob=date(1988, 6, 14),
            exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
            frame=FrameBenefit(allowance=70),
            sv=SvBenefit(copay=50),
            contacts=ContactsBenefit(allowance=105),
            verified_via="VCP",
            vcp_patient_dob=date(1988, 6, 14),
        )
        res = evaluate_verification(
            patient, [plan], verification_date=VERIF_DATE, vcp_submission=sub
        )
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.tab_status, "Approved")
        self.assertEqual(
            res.appointment_note,
            "12/01/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D",
        )
        self.assertEqual(res.notes_column_note, "JE VSP 10.")
        out = res.to_dict()
        # Auth is ALWAYS recorded in JSON & filing even for VSP (§2.5 & §4.1)
        self.assertEqual(out["plans"][0]["auth_id"], "AUTH-HIDDEN-ON-VSP")
        self.assertEqual(out["plans"][0]["filing"]["dob"], "1988-06-14")

    def test_example_2_spectera_eligible_with_auth_and_specific_plan_name(self) -> None:
        """§4.4 Example 2 — SPECTERA IM with Auth, self-subscriber, and slim filing extract."""
        patient = PatientInput(
            first_name="Priya",
            last_name="Nair",
            dob=date(1992, 3, 15),
            carrier="United Healthcare (Spectera)",
            appointment_date=VERIF_DATE,
            member_id="987654321",
        )
        sub = VcpSubmissionInfo(
            submission_id="SUB-2",
            submitted_at="2026-12-01T09:05:00Z",
            status="Completed",
            date_span="2026-11-25 to 2026-12-01",
        )
        # Also test normalizing UHC/SPECTERA -> SPECTERA per §4.2
        plan = PlanBenefit(
            plan_name="UHC/SPECTERA IM",
            member_id="987654321",
            auth_id="123456789",
            subscriber="Priya Nair (self)",
            subscriber_dob=date(1992, 3, 15),
            exam=ExamBenefit(eligible=True, copay=10),
            frame=FrameBenefit(allowance=200),
            sv=SvBenefit(copay=20),
            contacts=ContactsBenefit(allowance=150),
            verified_via="VCP",
            vcp_patient_dob=date(1992, 3, 15),
        )
        res = evaluate_verification(
            patient, [plan], verification_date=VERIF_DATE, vcp_submission=sub
        )
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.tab_status, "Approved")
        self.assertEqual(
            res.appointment_note,
            "12/01/26 SPECTERA IM E10. F200. SV20. CLS150. ID 987654321. Auth 123456789. -D",
        )
        self.assertEqual(res.notes_column_note, "PN SPECTERA IM 10.")
        self.assertEqual(
            res.filing_line,
            "Priya Nair | DOS 12/01/26 | SPECTERA IM | ID 987654321 | Auth 123456789 | DOB 03/15/1992",
        )

    def test_example_3_vsp_eyefinity_hit_dependent_exam_copay_only(self) -> None:
        """§4.4 Example 3 — VSP, VCP miss / Eyefinity hit, dependent patient (exam copay only)."""
        patient = PatientInput(
            first_name="David",
            last_name="Chen",
            dob=date(1979, 9, 20),
            carrier="VSP",
            appointment_date=VERIF_DATE,
            subscriber_first_name="Maria",
            subscriber_last_name="Chen",
            subscriber_dob=date(1980, 5, 4),
            subscriber_ssn_last4="4321",
        )
        # Even if someone accidentally attached frame/SV/CLS to an Eyefinity plan, formatter MUST ignore them (§2.6 & §3.5)
        plan = PlanBenefit(
            plan_name="VSP Choice Plan",
            member_id="4321",
            subscriber="MARIA CHEN",
            subscriber_dob=date(1980, 5, 4),
            exam=ExamBenefit(eligible=True, copay=0, reimbursement=None),
            frame=FrameBenefit(allowance=150),
            sv=SvBenefit(copay=25),
            contacts=ContactsBenefit(allowance=130),
            verified_via="Eyefinity",
        )
        res = evaluate_verification(
            patient,
            [plan],
            verification_date=VERIF_DATE,
            pre_flags=["eyefinity_checked"],
        )
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.tab_status, "Approved")
        self.assertEqual(
            res.appointment_note,
            "12/01/26 VSP E0. VCP ineligible, but VSP site eligible. Primary Chen, Maria 5/4/80. ID 4321. -D",
        )
        self.assertEqual(res.notes_column_note, "DC VSP 0.")
        # Filing extract includes VSP with Auth 1 (§4.1 / filing rule)
        self.assertEqual(
            res.filing_line,
            "David Chen | DOS 12/01/26 | VSP Choice Plan | ID 4321 | Auth 1 | DOB (confirm from VCP detail)",
        )

    def test_dependent_ordering_vsp_vs_non_vsp_assignment(self) -> None:
        """§4.2: VSP puts Primary BEFORE ID (no Auth); non-VSP puts Primary AFTER Auth."""
        pat_vsp = PatientInput(
            first_name="Leo",
            last_name="Park",
            dob=date(2012, 7, 10),
            carrier="VSP",
            subscriber_first_name="Hannah",
            subscriber_last_name="Park",
            subscriber_dob=date(1983, 2, 9),
            subscriber_ssn_last4="8899",
        )
        plan_vsp = PlanBenefit(
            plan_name="VSP Signature",
            member_id="8899",
            auth_id="555111",
            subscriber="Hannah Park",
            subscriber_dob=date(1983, 2, 9),
            exam=ExamBenefit(eligible=True, copay=15, reimbursement=50),
            frame=FrameBenefit(allowance=70),
            sv=SvBenefit(copay=40),
            contacts=ContactsBenefit(allowance=105),
            verified_via="VCP",
            vcp_patient_dob=date(2012, 7, 10),
        )
        res_vsp = evaluate_verification(pat_vsp, [plan_vsp], verification_date=VERIF_DATE)
        self.assertEqual(
            res_vsp.appointment_note,
            "12/01/26 VSP E15/50. F70. SV40. CLS105. Primary Park, Hannah 2/9/83. ID 8899. -D",
        )
        self.assertEqual(
            res_vsp.filing_line,
            "Leo Park | DOS 12/01/26 | VSP Signature | ID 8899 | Auth 1 | DOB 07/10/2012",
        )
        self.assertEqual(res_vsp.to_dict()["plans"][0]["auth_id"], "555111")

        pat_spec = PatientInput(
            first_name="Leo",
            last_name="Park",
            dob=date(2012, 7, 10),
            carrier="SPECTERA",
            member_id="777888999",
            subscriber_first_name="Hannah",
            subscriber_last_name="Park",
            subscriber_dob=date(1983, 2, 9),
        )
        plan_spec = PlanBenefit(
            plan_name="SPECTERA U6",
            member_id="777888999",
            auth_id="AUTH42",
            subscriber="Hannah Park",
            subscriber_dob=date(1983, 2, 9),
            exam=ExamBenefit(eligible=True, copay=10),
            frame=FrameBenefit(allowance=150),
            sv=SvBenefit(copay=15),
            contacts=ContactsBenefit(allowance=150),
            verified_via="VCP",
            vcp_patient_dob=date(2012, 7, 10),
        )
        res_spec = evaluate_verification(pat_spec, [plan_spec], verification_date=VERIF_DATE)
        self.assertEqual(
            res_spec.appointment_note,
            "12/01/26 SPECTERA U6 E10. F150. SV15. CLS150. Primary Park, Hannah 2/9/83. ID 777888999. Auth AUTH42. -D",
        )


class TestIdHuntAndEdgeCaseRules(unittest.TestCase):
    def test_vsp_member_id_hunt_across_all_tab_fields_and_never_uses_zeros(self) -> None:
        """§2.2 & §3.1: Check all TAB fields; reject 0000 for VSP; allow 0000 for non-VSP."""
        vsp_routing = classify_carrier("VSP")
        sup_routing = classify_carrier("Superior Vision")

        # 1. Primary Insurance Name e.g. 'VSP 5231'
        p_ins = PatientInput(
            first_name="Ava",
            last_name="Cole",
            dob=date(1990, 1, 1),
            primary_insurance_name="VSP 5231",
        )
        self.assertEqual(hunt_member_id(p_ins, vsp_routing), ("5231", "primary_insurance_name"))

        # 2. Group Number fallback
        p_grp = PatientInput(
            first_name="Ava",
            last_name="Cole",
            dob=date(1990, 1, 1),
            carrier="VSP",
            group_number="9182",
        )
        self.assertEqual(hunt_member_id(p_grp, vsp_routing), ("9182", "group_number"))

        # 3. Patient Notes & Symptoms (must ignore dates & phone numbers!)
        p_sym = PatientInput(
            first_name="Ava",
            last_name="Cole",
            dob=date(1990, 1, 1),
            carrier="VSP",
            patient_notes="Called 11/20/26 at 408-555-1234",
            symptoms="Pt says VSP last 4: 6420 for routine exam",
        )
        self.assertEqual(hunt_member_id(p_sym, vsp_routing), ("6420", "symptoms"))

        # 4. Dependent VSP prefers subscriber SSN last 4 (§2.2)
        p_dep = PatientInput(
            first_name="Kid",
            last_name="Cole",
            dob=date(2015, 5, 5),
            carrier="VSP",
            ssn_last4="1111",
            subscriber_first_name="Parent",
            subscriber_last_name="Cole",
            subscriber_ssn_last4="9999",
        )
        self.assertEqual(hunt_member_id(p_dep, vsp_routing), ("9999", "subscriber_ssn_last4"))

        # 5. VSP with 0000 or nothing -> need_id, NEVER search with 0000 (§3.1)
        p_zero = PatientInput(
            first_name="Alex",
            last_name="Rivera",
            dob=date(1995, 11, 8),
            carrier="VSP",
            member_id="0000",
        )
        self.assertEqual(hunt_member_id(p_zero, vsp_routing), (None, "missing"))
        res_need_id = evaluate_verification(p_zero, [], verification_date=VERIF_DATE)
        self.assertEqual(res_need_id.status, "need_id")
        self.assertIsNone(res_need_id.tab_status)
        self.assertEqual(res_need_id.appointment_note, "12/01/26 VSP need ID. -D")
        self.assertEqual(res_need_id.notes_column_note, "AR VSP need ID.")

        # 6. Superior Vision with no ID -> tries 0000 & employer 'work' (§2.2 & §2.3)
        p_sup = PatientInput(
            first_name="Alex",
            last_name="Rivera",
            dob=date(1995, 11, 8),
            carrier="Superior Vision",
        )
        self.assertEqual(hunt_member_id(p_sup, sup_routing), ("0000", "zeros_fallback"))
        self.assertEqual(resolve_subscriber_employer(p_sup, sup_routing), "work")
        self.assertEqual(resolve_subscriber_employer(p_ins, vsp_routing), "Unknown")

    def test_vcp_six_day_date_span_rule(self) -> None:
        """§2.4: 'Nov 6–12 works, Nov 6–13 is rejected'."""
        start, end = compute_vcp_date_span(date(2026, 11, 12))
        self.assertEqual(start, date(2026, 11, 6))
        self.assertEqual(end, date(2026, 11, 12))

    def test_subscriber_dob_1900_default_handling(self) -> None:
        """§2.5 & §3.11: 01/01/1900 ('1/1/00') is system default -> null in JSON + confirm_primary_dob + operator note."""
        for raw_default in ("01/01/1900", "1/1/1900", "1/1/00", "01/01/00", "1900-01-01"):
            parsed, is_def = parse_subscriber_dob(raw_default)
            self.assertIsNone(parsed)
            self.assertTrue(is_def)

        p = PatientInput(
            first_name="Noah",
            last_name="Kim",
            dob=date(2010, 4, 2),
            carrier="SPECTERA",
            member_id="333222111",
            subscriber_first_name="Min",
            subscriber_last_name="Kim",
        )
        plan = PlanBenefit(
            plan_name="SPECTERA 7P",
            member_id="333222111",
            auth_id="A999",
            subscriber="Min Kim",
            subscriber_dob=None,
            subscriber_dob_is_default_1900=True,
            exam=ExamBenefit(eligible=True, copay=15),
            frame=FrameBenefit(allowance=130),
            sv=SvBenefit(copay=25),
            contacts=ContactsBenefit(allowance=130),
            verified_via="VCP",
            vcp_patient_dob=date(2010, 4, 2),
        )
        res = evaluate_verification(p, [plan], verification_date=VERIF_DATE)
        self.assertIn("confirm_primary_dob", res.flags)
        self.assertIsNone(res.to_dict()["plans"][0]["subscriber_dob"])
        assert res.appointment_note is not None
        lines = res.appointment_note.splitlines()
        self.assertEqual(
            lines[0],
            "12/01/26 SPECTERA 7P E15. F130. SV25. CLS130. Primary Kim, Min. ID 333222111. Auth A999. -D",
        )
        self.assertEqual(lines[1], DEFAULT_1900_OPERATOR_NOTE)

    def test_mixed_eligibility_dated_not_eligible_and_do_not_file(self) -> None:
        """§3.6, §3.17, §4.1, §4.2: Dated exam not eligible + shared material eligibility dates + do_not_file."""
        p = PatientInput(
            first_name="Maya",
            last_name="Lopez",
            dob=date(1991, 8, 19),
            carrier="VSP",
            ssn_last4="7744",
        )
        plan = PlanBenefit(
            plan_name="VSP Choice",
            member_id="7744",
            exam=ExamBenefit(eligible=False, copay=10, next_eligible=date(2027, 3, 5)),
            frame=FrameBenefit(allowance=70, eligible=True),
            sv=SvBenefit(copay=0, eligible=False, next_eligible=date(2027, 7, 28)),
            contacts=ContactsBenefit(allowance=150, eligible=False, next_eligible=date(2027, 7, 28)),
            verified_via="VCP",
            vcp_patient_dob=date(1991, 8, 19),
        )
        # Without Eyefinity check first, VSP VCP not-eligible triggers safety guard (Dec 14 rule: date or not)
        res_guard = evaluate_verification(p, [plan], verification_date=VERIF_DATE)
        self.assertEqual(res_guard.status, "needs_review")
        self.assertIn("eyefinity_fallback_required", res_guard.flags)

        res = evaluate_verification(
            p, [plan], verification_date=VERIF_DATE, pre_flags=["eyefinity_checked"]
        )
        self.assertEqual(res.status, "not_eligible")
        self.assertEqual(res.tab_status, "Declined")
        self.assertIn("eyemed_check_before_text", res.flags)
        self.assertTrue(res.do_not_file)
        self.assertTrue(res.to_dict()["do_not_file"])
        self.assertTrue(res.to_dict()["plans"][0]["filing"]["do_not_file"])
        self.assertEqual(
            res.appointment_note,
            "12/01/26 VSP exam eligible 3/5/27. F70. SV0, CLS150 eligible 7/28/27. ID 7744. -D",
        )
        self.assertEqual(res.notes_column_note, "ML VSP exam eligible 3/5/27.")

    def test_cigna_bcbs_no_portal_and_eyemed_humana_out_of_scope(self) -> None:
        """§0, §1.3, §3.9: Non-FEP/non-Blue-View BCBS -> no_portal; Cigna/Aetna/EyeMed/Humana/Blue View -> out_of_scope."""
        for carrier_nm in ("BCBS", "Blue Cross Blue Shield", "BlueCross BlueShield"):
            p = PatientInput(first_name="Sam", last_name="Patel", dob=date(1984, 2, 19), carrier=carrier_nm)
            res = evaluate_verification(p, [], verification_date=VERIF_DATE)
            self.assertEqual(res.status, "no_portal")
            self.assertIn("verify_by_phone", res.flags)
            self.assertIsNone(res.appointment_note)

        fep_routing = classify_carrier("FEP Blue")
        self.assertEqual(fep_routing.route, "vcp")
        self.assertEqual(fep_routing.vcp_carrier_option, "FEP (Davis TO)")

        for oos_nm in ("Cigna", "EyeMed", "Humana Vision", "Aetna", "Anthem Blue View Vision"):
            p = PatientInput(first_name="Sam", last_name="Patel", dob=date(1984, 2, 19), carrier=oos_nm)
            res = evaluate_verification(p, [], verification_date=VERIF_DATE)
            self.assertEqual(res.status, "out_of_scope")
            self.assertIn("route_to_eyemed", res.flags)

    def test_already_verified_vs_old_staff_note_and_not_found_skip_no_change(self) -> None:
        """§3.8 & §3.18: skip_already_verified, approved_with_old_staff_note, and skip_no_change."""
        p_done = PatientInput(
            first_name="Jordan",
            last_name="Ellis",
            dob=date(1988, 6, 14),
            carrier="VSP",
            existing_tab_status="Approved",
            existing_note="11/30/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D",
        )
        self.assertEqual(
            evaluate_verification(p_done, [], verification_date=VERIF_DATE).status,
            "skip_already_verified",
        )

        # Approved with old staff note (no dated -D format) -> verify once & flag note state (§3.18)
        p_old = PatientInput(
            first_name="Jordan",
            last_name="Ellis",
            dob=date(1988, 6, 14),
            carrier="VSP",
            ssn_last4="5678",
            existing_tab_status="Approved",
            existing_note="VSP ok per front desk",
        )
        plan = PlanBenefit(
            plan_name="VSP Choice",
            member_id="5678",
            exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
            frame=FrameBenefit(allowance=70),
            sv=SvBenefit(copay=50),
            contacts=ContactsBenefit(allowance=105),
            vcp_patient_dob=date(1988, 6, 14),
        )
        res_old = evaluate_verification(p_old, [plan], verification_date=VERIF_DATE)
        self.assertEqual(res_old.status, "eligible")
        self.assertIn("approved_with_old_staff_note", res_old.flags)

        # §3.8: Previous not_found with identical TAB fingerprint -> skip_no_change
        p_nf = PatientInput(
            first_name="Jordan",
            last_name="Ellis",
            dob=date(1988, 6, 14),
            carrier="VSP",
            ssn_last4="5678",
        )
        fp = p_nf.compute_tab_fingerprint()
        p_nf.previous_run_status = "not_found"
        p_nf.previous_tab_fingerprint = fp
        self.assertEqual(
            evaluate_verification(p_nf, [], verification_date=VERIF_DATE).status,
            "skip_no_change",
        )

    def test_occupational_plan_ignored_two_first_names_id_mismatch_and_assignment_lookup(self) -> None:
        """§2.5, §3.12, §3.13, §3.15: Ignore VDT plan, record FN quirk, id_mismatch, assignment_lookup_needed."""
        p = PatientInput(
            first_name="Tiffany",
            last_name="Tran",
            dob=date(1993, 6, 15),
            carrier="Davis Vision",
            member_id="OLD_TAB_ID",
        )
        occ_plan = PlanBenefit(
            plan_name="DAVIS VDT COMPUTER VISION",
            member_id="NEW_VCP_ID",
            exam=ExamBenefit(eligible=True, copay=0),
            vcp_patient_dob=date(1993, 6, 15),
        )
        vis_plan = PlanBenefit(
            plan_name="DAVIS PREMIER",
            member_id="NEW_VCP_ID",
            auth_id="D-AUTH-1",
            portal_first_name="TIFFANY UYEN",
            portal_last_name="TRAN",
            exam=ExamBenefit(eligible=True, copay=10),
            # Materials intentionally None -> triggers assignment_lookup_needed (§2.5)
            frame=None,
            sv=None,
            contacts=None,
            vcp_patient_dob=date(1993, 6, 15),
        )
        res = evaluate_verification(p, [occ_plan, vis_plan], verification_date=VERIF_DATE)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(len(res.plans), 1)
        self.assertEqual(res.plans[0].plan_name, "DAVIS PREMIER")
        self.assertNotIn("id_mismatch", res.flags)
        self.assertNotIn("id_mismatch", res.to_dict())
        self.assertIn("assignment_lookup_needed", res.flags)
        self.assertIn("VCP DAVIS PREMIER: FN = Tiffany Uyen", res.flags)

    def test_dec14_rules_id_hunt_initials_title_case_tried_ids_and_em_gate(self) -> None:
        """Dec 14 rules: concatenated VSP4829, prior_appointment_notes, multi-word initials, title-case M/D/YY, Tried ID."""
        vsp_routing = classify_carrier("VSP")

        # 1. Concatenated insurance name without space ("VSP4829")
        p_concat = PatientInput(
            first_name="Alex",
            last_name="Stone",
            dob=date(1985, 3, 10),
            carrier="VSP",
            primary_insurance_name="VSP4829",
        )
        self.assertEqual(hunt_member_id(p_concat, vsp_routing), ("4829", "primary_insurance_name"))

        # 2. Prior appointment notes fallback checked before need_id
        p_prior = PatientInput(
            first_name="Alex",
            last_name="Stone",
            dob=date(1985, 3, 10),
            carrier="VSP",
            prior_appointment_notes="12/01/25 VSP E10/45. ID 8492. -D",
        )
        self.assertEqual(hunt_member_id(p_prior, vsp_routing), ("8492", "prior_appointment_notes"))

        # 3. Multi-word last name initials (ARG) + lowercase subscriber -> title case M/D/YY
        p_multi = PatientInput(
            first_name="alex",
            last_name="rivera gomez",
            dob=date(2005, 5, 1),
            carrier="VSP",
            subscriber_first_name="elena",
            subscriber_last_name="martinez",
            subscriber_dob=date(1982, 7, 15),
            subscriber_ssn_last4="9102",
        )
        self.assertEqual(p_multi.initials, "ARG")
        plan_multi = PlanBenefit(
            plan_name="VSP Signature",
            member_id="9102",
            subscriber="elena martinez",
            subscriber_dob=date(1982, 7, 15),
            exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
            frame=FrameBenefit(allowance=70),
            sv=SvBenefit(copay=30),
            contacts=ContactsBenefit(allowance=105),
            verified_via="VCP",
            vcp_patient_dob=date(2005, 5, 1),
        )
        res_multi = evaluate_verification(p_multi, [plan_multi], verification_date=VERIF_DATE)
        self.assertEqual(
            res_multi.appointment_note,
            "12/01/26 VSP E10/45. F70. SV30. CLS105. Primary Martinez, Elena 7/15/82. ID 9102. -D",
        )
        self.assertEqual(res_multi.notes_column_note, "ARG VSP 10.")

        # 4. need_id and non-EyeMed not_found emit eyemed_check_before_text + Tried ID = ...
        p_missing = PatientInput(
            first_name="Alex",
            last_name="Stone",
            dob=date(1985, 3, 10),
            carrier="VSP",
        )
        res_need = evaluate_verification(p_missing, [], verification_date=VERIF_DATE)
        self.assertEqual(res_need.status, "need_id")
        self.assertIn("eyemed_check_before_text", res_need.flags)

        res_nf = evaluate_verification(
            p_multi,
            [],
            verification_date=VERIF_DATE,
            pre_flags=["eyefinity_checked"],
            tried_ids=["1235", "1234324"],
        )
        self.assertEqual(res_nf.status, "not_found")
        self.assertIn("eyemed_check_before_text", res_nf.flags)
        self.assertEqual(
            res_nf.appointment_note,
            "12/01/26 VSP not found. Tried ID = 1235, 1234324. -D",
        )

    def test_parse_vcp_live_exam_formats(self) -> None:
        """Confirmed Dec 1, 2026 VCP strings: 'Copay $10 and $45 Allowance' and 'VSP EXAM $45 ALLOW $10 CPY TARGET'."""
        ex_vsp_tbl = parse_vcp_exam_fields(
            eligible_text="Yes",
            copay_text="Copay $10 and $45 Allowance",
            is_vsp=True,
        )
        self.assertTrue(ex_vsp_tbl.eligible)
        self.assertEqual(ex_vsp_tbl.copay, 10)
        self.assertEqual(ex_vsp_tbl.reimbursement, 45)

        ex_vsp_lbl = parse_vcp_exam_fields(
            eligible_text="Yes",
            copay_text="VSP EXAM $45 ALLOW $10 CPY TARGET",
            is_vsp=True,
        )
        self.assertEqual(ex_vsp_lbl.copay, 10)
        self.assertEqual(ex_vsp_lbl.reimbursement, 45)

        ex_vsp_cross = parse_vcp_exam_fields(
            eligible_text="Yes",
            copay_text="$25",
            reimbursement_text="VSP EXAM $45 ALLOW $25 CPY TARGET",
            is_vsp=True,
        )
        self.assertEqual(ex_vsp_cross.copay, 25)
        self.assertEqual(ex_vsp_cross.reimbursement, 45)

        ex_non_vsp = parse_vcp_exam_fields(
            eligible_text="Yes",
            copay_text="Copay $10 and $45 Allowance",
            is_vsp=False,
        )
        self.assertEqual(ex_non_vsp.copay, 10)
        self.assertIsNone(ex_non_vsp.reimbursement)

    def test_fixtures_load_cleanly_for_json_and_csv(self) -> None:
        fixtures_dir = Path(__file__).resolve().parent.parent / "fixtures"
        json_pts = load_patients(fixtures_dir / "dummy_patients.json")
        csv_pts = load_patients(fixtures_dir / "dummy_patients.csv")
        self.assertEqual(len(json_pts), 5)
        self.assertEqual(len(csv_pts), 5)
        self.assertEqual([p.tab_display_name for p in json_pts], [p.tab_display_name for p in csv_pts])

    def test_truncation_fixes_future_date_contact_plan_assignment_cle_and_allowance(self) -> None:
        from assignment_verifier.parsers import (
            parse_vcp_allowance_benefit,
            parse_vcp_cle_benefit,
        )

        # 1. Future date directly in 'Member is Eligible?' column must be eligible=False (never E0/105!)
        ex_future = parse_vcp_exam_fields(
            eligible_text="01/01/2027",
            copay_text=None,
            reimbursement_text=None,
            is_vsp=True,
        )
        self.assertFalse(ex_future.eligible)
        self.assertEqual(ex_future.next_eligible, date(2027, 1, 1))
        self.assertIsNone(ex_future.copay)
        self.assertIsNone(ex_future.reimbursement)

        # 2. Eligible exam with copay=None MUST return needs_review + missing_exam_copay (never guess E0)
        p_vsp = PatientInput(first_name="Alex", last_name="Stone", dob=date(1990, 2, 2), carrier="VSP", ssn_last4="1234")
        plan_missing_copay = PlanBenefit(
            plan_name="VSP CONTACT $105 ALLOW PLAN TARGET",
            member_id="1234",
            exam=ExamBenefit(eligible=True, copay=None, reimbursement=None),
            verified_via="VCP",
        )
        res_mc = evaluate_verification(p_vsp, [plan_missing_copay], verification_date=VERIF_DATE)
        self.assertEqual(res_mc.status, "needs_review")
        self.assertIn("missing_exam_copay", res_mc.flags)
        self.assertIsNone(res_mc.appointment_note)

        # 3. Allowance-only materials ignore '% discount' text ('15% discount; $180 allowance' -> CLS180)
        cls_ben = parse_vcp_allowance_benefit("contacts", "15% discount; $180 allowance after 15%")
        self.assertIsNotNone(cls_ben)
        assert cls_ben is not None
        self.assertEqual(cls_ben.allowance, 180)

        # 4. Full assignment plan name in appointment_note, short "Davis" in notes_column_note
        p_davis = PatientInput(first_name="Sam", last_name="Kerr", dob=date(1988, 6, 1), carrier="Davis", member_id="555111222")
        cle_60 = parse_vcp_cle_benefit("$60 allowance")
        plan_davis = PlanBenefit(
            plan_name="2HX AFLAC DAVIS CL 180",
            member_id="555111222",
            auth_id="998877",
            exam=ExamBenefit(eligible=True, copay=0),
            cl_fit=cle_60,
            frame=FrameBenefit(allowance=200),
            sv=SvBenefit(copay=0),
            contacts=cls_ben,
            verified_via="VCP",
            vcp_patient_dob=date(1988, 6, 1),
        )
        res_davis = evaluate_verification(p_davis, [plan_davis], verification_date=VERIF_DATE)
        self.assertEqual(
            res_davis.appointment_note,
            "12/01/26 2HX AFLAC DAVIS CL 180 E0. CLE 60. F200. SV0. CLS180. ID 555111222. Auth 998877. -D",
        )
        self.assertEqual(res_davis.notes_column_note, "SK Davis 0. CLE 60.")
        self.assertEqual(res_davis.flags, [])

        # 5. Missing CLE on non-VSP assignment plan flags missing_cle + assignment_lookup_needed
        p_fep = PatientInput(first_name="Sam", last_name="Kerr", dob=date(1988, 6, 1), carrier="FEP", member_id="555111223")
        plan_no_cle = PlanBenefit(
            plan_name="FEP BLUE CROSS BLUE SHIELD FEH HIGH CL 150",
            member_id="555111223",
            auth_id="998878",
            exam=ExamBenefit(eligible=True, copay=0),
            cl_fit=None,
            frame=FrameBenefit(allowance=200),
            sv=None,
            contacts=ContactsBenefit(allowance=150),
            verified_via="VCP",
            vcp_patient_dob=date(1988, 6, 1),
        )
        res_nc = evaluate_verification(p_fep, [plan_no_cle], verification_date=VERIF_DATE)
        self.assertIn("missing_cle", res_nc.flags)
        self.assertIn("assignment_lookup_needed", res_nc.flags)
        self.assertIn("missing_sv", res_nc.flags)
        self.assertTrue((res_nc.notes_column_note or "").startswith("SK FEP BLUE CROSS BLUE SHIELD"))
        self.assertLessEqual(len(res_nc.notes_column_note or ""), 50)

        # 6. VSP not_found writes '<initials> VSP not found.' in N. Notes ONLY when VSP is the listed TAB plan
        p_vsp_listed = PatientInput(first_name="Sam", last_name="Lee", dob=date(1992, 1, 1), carrier="VSP", primary_insurance_name="VSP Choice", member_id="1234")
        self.assertEqual(
            evaluate_verification(p_vsp_listed, [], verification_date=VERIF_DATE, pre_flags=["eyefinity_checked"], tried_ids=["1234"]).notes_column_note,
            "SL VSP not found.",
        )
        p_blank_vsp = PatientInput(first_name="Sam", last_name="Lee", dob=date(1992, 1, 1), carrier=None, primary_insurance_name=None, member_id="1234")
        self.assertIsNone(
            evaluate_verification(p_blank_vsp, [], verification_date=VERIF_DATE, pre_flags=["eyefinity_checked"], tried_ids=["1234"]).notes_column_note
        )


if __name__ == "__main__":
    unittest.main()
