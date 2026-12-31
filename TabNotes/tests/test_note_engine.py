"""Unit tests for TAB Notes decision engine, validator, lifecycle, and §4.4 examples."""

from __future__ import annotations

import unittest
from pathlib import Path

from tab_notes.io_loader import load_inputs, parse_input_record
from tab_notes.models import (
    PatientFlags,
    SameDayCancelFlag,
    TabNoteInput,
    TabState,
    TextSentRecord,
    VerificationRecord,
    WithPatientFlag,
)
from tab_notes.note_engine import build_note_plan, hunt_vsp_member_id, validate_verification_notes
from tab_notes.runner import TabNotesBatchRunner


class TestSpecExamples(unittest.TestCase):
    """Verify all 4 fictitious §4.4 examples match the spec verbatim."""

    def setUp(self) -> None:
        fixture = Path(__file__).resolve().parent.parent / "fixtures" / "dummy_patients.json"
        self.patients = {p.patient: p for p in load_inputs(fixture)}

    def test_example_1_new_patient_eyemed_eligible(self) -> None:
        p = self.patients["Reyes, Jordan"]
        plan = build_note_plan(p)
        expected_box = (
            "12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. "
            "Medical (diabetic) exam covered. ID 55500112233. -A"
        )
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_symptoms, expected_box)
        self.assertEqual(plan.target_patient_notes, expected_box)
        self.assertEqual(plan.target_notes_column, "[DIF] JR EM 10. CLE 40/90%. -A")
        self.assertEqual(plan.target_insurance_status, "Approved")
        self.assertEqual(plan.target_will_use_insurance, "Yes")
        self.assertTrue(plan.set_text_pref)
        self.assertTrue(plan.set_mail_pref)
        self.assertTrue(plan.send_dif_email)
        self.assertTrue(plan.send_dif_text)

    def test_example_2_recheck_replaces_old_dated_note(self) -> None:
        p = self.patients["Nair, Priya"]
        plan = build_note_plan(p)
        expected_box = "12/01/26 EM E0. CLE 40/90%. F200. SV0. CLS150. ID 55500112244. -A"
        self.assertTrue(plan.should_edit_tab)
        self.assertTrue(plan.old_note_replaced)
        self.assertEqual(plan.target_symptoms, expected_box)
        self.assertEqual(plan.target_patient_notes, expected_box)
        self.assertNotIn("40/10%", plan.target_symptoms or "")
        self.assertEqual(plan.target_notes_column, "PN EM 0. CLE 40/90%. -A")
        self.assertEqual(plan.target_insurance_status, "Approved")

    def test_example_3_vsp_no_id_anywhere(self) -> None:
        p = self.patients["Webb, Marcus"]
        plan = build_note_plan(p)
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_symptoms, "12/01/26 VSP need ID. -A")
        self.assertEqual(plan.target_patient_notes, "12/01/26 VSP need ID. -A")
        self.assertEqual(plan.target_notes_column, "MW VSP need ID. -A")
        self.assertIsNone(plan.target_insurance_status)

    def test_example_4_same_day_patient_cancel_saturday(self) -> None:
        p = self.patients["Torres, Elena"]
        plan = build_note_plan(p)
        expected_lines = (
            "12/05/26 Sat same day cancel via text.\n"
            "12/01/26 EM E10. CLE 0/90%. F150. SV10. CLS150. ID 55500112255. -D"
        )
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_symptoms, expected_lines)
        self.assertEqual(plan.target_patient_notes, expected_lines)
        self.assertEqual(plan.target_notes_column, "9:10AM Torres, Elena cancel @ 8:05AM")
        self.assertEqual(plan.notes_column_slot_override, "5:30 PM")
        self.assertIn("9:10AM Torres, Elena cancel @ 8:05AM", plan.alerts)


class TestEdgeCasesAndRules(unittest.TestCase):
    def test_completed_appointment_skips_tab_edit_and_outputs_clinical_note(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(appointment_status="Completed", has_finished_button=False),
        )
        plan = build_note_plan(inp)
        self.assertFalse(plan.should_edit_tab)
        self.assertEqual(plan.skip_reason, "completed")
        self.assertIn("EM E10.", plan.note_for_clinical_record or "")

    def test_vsp_id_hunt_finds_last4_in_primary_insurance_name(self) -> None:
        self.assertEqual(hunt_vsp_member_id(TabState(primary_insurance_name="vsp 2278")), "2278")
        self.assertEqual(hunt_vsp_member_id(TabState(primary_insurance_name="VSP1302")), "1302")
        self.assertIsNone(hunt_vsp_member_id(TabState(primary_insurance_name="VSP0000")))
        self.assertIsNone(hunt_vsp_member_id(TabState(primary_insurance_name="VSP 0000")))

    def test_never_write_need_id_for_eyemed(self) -> None:
        inp = TabNoteInput(
            patient="Doe, Alex",
            dob="1992-05-05",
            appointment_date="2026-12-02",
            appointment_time="1:00 PM",
            exam_type="NP",
            verification=None,
            tab_state=TabState(primary_insurance_name="EyeMed"),
        )
        plan = build_note_plan(inp)
        self.assertFalse(plan.should_edit_tab)
        self.assertIsNotNone(plan.needs_review_reason)
        self.assertIsNone(plan.target_symptoms)

    def test_not_using_insurance_blank_fields_writes_oop_unconfirmed_and_em_not_found(self) -> None:
        # Case 1: no verification record
        inp = TabNoteInput(
            patient="Chen, Sam",
            dob="1985-03-10",
            appointment_date="2026-12-02",
            appointment_time="2:00 PM",
            exam_type="NP",
            verification_date="2026-12-02",
            verification=None,
            tab_state=TabState(will_use_insurance="No"),
        )
        plan = build_note_plan(inp)
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_symptoms, "12/02/26 EM not found. -A")
        self.assertEqual(plan.target_patient_notes, "12/02/26 EM not found. -A")
        self.assertEqual(plan.target_notes_column, "SC OOP unconfirmed -A")

        # Case 2: verification status == not_found
        inp2 = TabNoteInput(
            patient="Chen, Sam",
            dob="1985-03-10",
            appointment_date="2026-12-02",
            appointment_time="2:00 PM",
            exam_type="EP",
            verification=VerificationRecord(
                status="not_found",
                carrier="EM",
                appointment_note="12/02/26 EM not found. -D",
                notes_column_note="SC EM not found.",
                source="eyemed",
            ),
            tab_state=TabState(will_use_insurance="No"),
        )
        plan2 = build_note_plan(inp2)
        self.assertTrue(plan2.should_edit_tab)
        self.assertEqual(plan2.target_symptoms, "12/02/26 EM not found. -A")
        self.assertEqual(plan2.target_patient_notes, "12/02/26 EM not found. -A")
        self.assertEqual(plan2.target_notes_column, "SC OOP unconfirmed -A")

    def test_oop_confirmed_by_staff_dated_note(self) -> None:
        inp = TabNoteInput(
            patient="Chen, Sam",
            dob="1985-03-10",
            appointment_date="2026-12-02",
            appointment_time="2:00 PM",
            exam_type="EP",
            verification_date="2026-12-01",
            tab_state=TabState(patient_notes_text="11/28/26 Staff: patient paying OOP."),
        )
        plan = build_note_plan(inp)
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_will_use_insurance, "No")
        self.assertTrue((plan.target_symptoms or "").startswith("12/01/26 OOP. -A"))
        self.assertEqual(plan.target_notes_column, "SC OOP -A")

    def test_medi_cal_writes_only_medi_cal_and_no_notes_col(self) -> None:
        inp = TabNoteInput(
            patient="Park, Riley",
            dob="1995-07-07",
            appointment_date="2026-12-02",
            appointment_time="3:00 PM",
            exam_type="NP",
            tab_state=TabState(primary_insurance_name="Medi-Cal"),
        )
        plan = build_note_plan(inp)
        self.assertEqual(plan.target_symptoms, "Medi-Cal -A")
        self.assertEqual(plan.target_patient_notes, "Medi-Cal -A")
        self.assertIsNone(plan.target_notes_column)

    def test_together_with_texts_sent_and_card_preservation(self) -> None:
        inp = TabNoteInput(
            patient="Chen, Sam",
            dob="1985-03-10",
            appointment_date="2026-12-02",
            appointment_time="2:00 PM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500999999. -D",
                notes_column_note="SC EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(
                symptoms_text="2D text 11/20 8:00 AM.",
                patient_notes_text="Visa 4111-1111-1111-1111 exp 01/29",
                notes_column_text="SC EM 10. CLE 40/90%. | 2DT 11/20 8:00 AM",
            ),
            flags=PatientFlags(
                together_group=["Alex", "Jordan", "Sam Chen", "Riley Park"],
                with_patient=WithPatientFlag(initials="RP", time="220 PM", unsure=False),
                texts_sent=[
                    TextSentRecord(code="2DT", date="11/21", time="9:00 AM"),
                    TextSentRecord(code="InsT", date="11/22", time="10:00 AM"),
                ],
                rev_duplicate=True,
            ),
        )
        plan = build_note_plan(inp)
        # Together directly under benefits note in BOTH boxes
        self.assertIn("Together: Alex, Jordan, Sam Chen, Riley Park. -A", plan.target_symptoms or "")
        self.assertIn("Together: Alex, Jordan, Sam Chen, Riley Park. -A", plan.target_patient_notes or "")
        # With in Symptoms + Notes col, NEVER in Patient Notes (§2.2.18)
        self.assertIn("With RP 220 PM", plan.target_symptoms or "")
        self.assertIn("With RP 220 PM", plan.target_notes_column or "")
        self.assertNotIn("With RP 220 PM", plan.target_patient_notes or "")
        # Text sent in Symptoms + Notes col, NEVER in Patient Notes (§2.2.19)
        self.assertIn("2D text 11/21 9:00 AM. Ins text 11/22 10:00 AM.", plan.target_symptoms or "")
        self.assertIn(" | 2DT 11/21 9:00 AM, InsT 11/22 10:00 AM", plan.target_notes_column or "")
        self.assertNotIn("2D text", plan.target_patient_notes or "")
        # Card number preserved in Patient Notes (§3.16)
        self.assertIn("Visa 4111-1111-1111-1111 exp 01/29", plan.target_patient_notes or "")
        # Rev duplicate appended
        self.assertIn("Rev duplicate?", plan.target_patient_notes or "")
        self.assertIn("Rev duplicate?", plan.target_notes_column or "")

    def test_symptoms_case_only_change_workaround(self) -> None:
        old_sym = "12/01/26 em e10. cle 40/90%. f150. sv10. cls150. id 55500112233. -a"
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(symptoms_text=old_sym, patient_notes_text=old_sym),
            flags=PatientFlags(is_recheck=True),
        )
        plan = build_note_plan(inp)
        self.assertTrue(plan.symptoms_case_only_workaround)
        self.assertNotEqual((plan.target_symptoms or "").lower(), old_sym.lower())

    def test_earlier_day_cancel_is_ignored(self) -> None:
        inp = TabNoteInput(
            patient="Torres, Elena",
            dob="1982-06-18",
            appointment_date="2026-12-05",
            appointment_time="9:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 0/90%. F150. SV10. CLS150. ID 55500112255. -D",
                notes_column_note="ET EM 10. CLE 0/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(
                audit_history=["12/04/26 4:00 PM User ID: PATIENT@ Role: ONLINE Action: Cancelled"]
            ),
            flags=PatientFlags(
                same_day_cancel=SameDayCancelFlag(
                    action="cancel", at_time="4:00 PM", cancel_date="2026-12-04"
                )
            ),
        )
        plan = build_note_plan(inp)
        self.assertEqual(plan.alerts, [])
        self.assertNotIn("same day cancel", plan.target_symptoms or "")

    def test_alert_phrase_detection_and_dif_audit_guard(self) -> None:
        inp = TabNoteInput(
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
            tab_state=TabState(
                patient_notes_text="Note: no optos requested, 2x book with sister",
                audit_history=["11/30/26 DIF email sent to patient"],
            ),
        )
        plan = build_note_plan(inp)
        self.assertEqual(len(plan.alerts), 1)
        self.assertIn("no optos", plan.alerts[0])
        self.assertFalse(plan.send_dif_email)  # Already sent per audit history
        self.assertTrue(plan.send_dif_text)    # Not yet sent per audit history

    def test_validator_rejects_missing_dash_d_and_non_ascii(self) -> None:
        bad = VerificationRecord(
            status="eligible",
            appointment_note="12/01/26 EM E10. – no suffix",
            notes_column_note="JR EM 10. -D",
        )
        errors, _ = validate_verification_notes(bad)
        self.assertGreaterEqual(len(errors), 2)

    def test_unknown_appointment_status_requires_review(self) -> None:
        inp = TabNoteInput(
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
            tab_state=TabState(appointment_status="Unknown"),
        )
        plan = build_note_plan(inp)
        self.assertFalse(plan.should_edit_tab)
        self.assertIsNotNone(plan.needs_review_reason)

    def test_dry_run_live_never_writes_and_returns_planned_diff(self) -> None:
        class _ReadOnlySpyBackend:
            def __init__(self, state: TabState) -> None:
                self.state = state
                self.write_form_calls = 0
                self.write_notes_calls = 0

            def ensure_signed_in(self) -> None:
                return None

            def navigate_to_date(self, appointment_date: str) -> None:
                return None

            def read_patient_state(self, patient: TabNoteInput) -> TabState:
                return self.state

            def write_appointment_form(self, patient, plan, current_state):
                self.write_form_calls += 1
                raise AssertionError("write_appointment_form must not be called in dry_run")

            def write_notes_column(self, patient, note_text: str, slot_time: str):
                self.write_notes_calls += 1
                raise AssertionError("write_notes_column must not be called in dry_run")

            def read_notes_column(self, slot_time: str) -> str | None:
                return self.state.notes_column_text

            def recover_to_home(self) -> None:
                return None

        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="NP",
            verification_date="2026-12-01",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
        )
        backend = _ReadOnlySpyBackend(TabState(appointment_status="Confirmed", intake_forms="Completed"))
        runner = TabNotesBatchRunner(backend, human_delay_sec=0, dry_run=True)
        out = runner.run_batch([inp])[0]

        self.assertEqual(backend.write_form_calls, 0)
        self.assertEqual(backend.write_notes_calls, 0)
        self.assertEqual(out.status, "dry_run")
        self.assertFalse(out.read_back_verified)
        self.assertEqual(
            out.symptoms_after,
            "12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -A",
        )
        self.assertEqual(out.notes_column_after, "[DIF] JR EM 10. CLE 40/90%. -A")
        self.assertEqual(out.actions.status_set, "Approved")
        self.assertEqual(out.actions.will_use_insurance_set, "Yes")

    def test_same_day_cancel_complete_and_no_finished_button_skips_edit(self) -> None:
        for status, has_fin in (("Complete", True), ("Confirmed", False)):
            inp = TabNoteInput(
                patient="Torres, Elena",
                dob="1982-06-18",
                appointment_date="2026-12-05",
                appointment_time="9:10 AM",
                exam_type="EP",
                flags=PatientFlags(
                    same_day_cancel=SameDayCancelFlag(
                        action="cancel", at_time="8:05 AM", cancel_date="2026-12-05"
                    )
                ),
                tab_state=TabState(
                    appointment_status=status,
                    has_finished_button=has_fin,
                    audit_history=["12/05/26 08:05 AM Cancelled PATIENT@ ONLINE"],
                ),
            )
            plan = build_note_plan(inp)
            self.assertFalse(plan.should_edit_tab)
            self.assertEqual(plan.skip_reason, "completed")
            self.assertEqual(plan.note_for_clinical_record, "12/05/26 Sat same day cancel via text.")

    def test_out_of_state_and_id_mismatch_produce_no_notes_or_flags(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="NP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. Optos 25. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. Optos 25. CLE 40/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(appointment_status="Confirmed", intake_forms="Completed"),
            flags=PatientFlags(out_of_state_address=True, id_mismatch=True),
        )
        plan = build_note_plan(inp)
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.flags, [])
        self.assertNotIn("Out-of-state", plan.target_patient_notes or "")
        self.assertNotIn("Out-of-state", plan.target_notes_column or "")
        self.assertNotIn("Check DOB", plan.target_notes_column or "")
        self.assertEqual(plan.target_notes_column, "[DIF] JR EM 10. Optos 25. CLE 40/90%. -A")

    def test_check_dob_copay_appends_notes_column_only_when_explicit(self) -> None:
        inp = TabNoteInput(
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
            tab_state=TabState(appointment_status="Confirmed", intake_forms="Incomplete"),
            flags=PatientFlags(check_dob_copay=True),
        )
        plan = build_note_plan(inp)
        self.assertEqual(plan.flags, ["check_dob_copay"])
        self.assertEqual(plan.target_notes_column, "JR EM 10. CLE 40/90%. Check DOB, copay. -A")

    def test_lee_goes_in_notes_column_only_never_appointment_note(self) -> None:
        inp = TabNoteInput(
            patient="Kim, Jamie",
            dob="1992-03-03",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="not_eligible",
                carrier="EM",
                appointment_note="12/01/26 EM exam eligible 1/1/27. F150 eligible 1/1/27. ID 55500112200. -D",
                notes_column_note="JK EM not eligible.",
                tab_status="Declined",
            ),
            tab_state=TabState(appointment_status="Confirmed"),
            flags=PatientFlags(lee="LEE May 2026"),
        )
        plan = build_note_plan(inp)
        self.assertNotIn("LEE", plan.target_symptoms or "")
        self.assertNotIn("LEE", plan.target_patient_notes or "")
        self.assertEqual(plan.target_notes_column, "JK EM not eligible. LEE May 2026. -A")

    def test_already_approved_skip_still_emits_alert_phrases(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(
                appointment_status="Confirmed",
                insurance_status="Approved",
                symptoms_text="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D\nTogether double book",
                patient_notes_text="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_text="JR EM 10. CLE 40/90%.",
            ),
        )
        plan = build_note_plan(inp)
        self.assertFalse(plan.should_edit_tab)
        self.assertEqual(plan.skip_reason, "already_approved")
        self.assertEqual(len(plan.alerts), 1)
        self.assertIn("double book", plan.alerts[0])

    def test_validator_rejects_vsp_auth_single_em_plan_name_and_portal_sentence(self) -> None:
        vsp_auth = VerificationRecord(
            status="eligible",
            carrier="VSP",
            appointment_note="12/01/26 VSP E10/50. F130. SV20. CLS130. ID 1234. Auth 999888. -D",
            notes_column_note="JR VSP 10.",
        )
        errs_vsp, _ = validate_verification_notes(vsp_auth)
        self.assertTrue(any("Auth" in e for e in errs_vsp))

        em_plan_name = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM Insight E10. F150. SV10. CLS150. ID 1234. -D",
            notes_column_note="JR EM 10.",
        )
        errs_em1, _ = validate_verification_notes(em_plan_name)
        self.assertTrue(any("plan name" in e for e in errs_em1))

        # Two-plan EM notes retain plan names per §2.1
        em_two_plan = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note=(
                "12/01/26 EM Insight E10. F150. SV10. CLS150. ID 1234. -D\n"
                "EM Advantage E20. F130. SV20. CLS130. ID 5678. -D"
            ),
            notes_column_note="JR EM 10.",
        )
        errs_em2, _ = validate_verification_notes(em_two_plan)
        self.assertEqual(errs_em2, [])

        boilerplate = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. Member is eligible for routine exam. ID 1234. -D",
            notes_column_note="JR EM 10.",
        )
        errs_bp, _ = validate_verification_notes(boilerplate)
        self.assertTrue(any("explanatory sentence" in e for e in errs_bp))

    def test_em_materials_only_does_not_force_will_use_insurance_yes(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="materials_only",
                carrier="EM",
                appointment_note="12/01/26 EM materials only. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM materials only.",
                materials_only=True,
            ),
            tab_state=TabState(appointment_status="Confirmed"),
        )
        plan = build_note_plan(inp)
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_insurance_status, "Approved")
        self.assertIsNone(plan.target_will_use_insurance)
        self.assertIn("needs_exam_oop_confirmation", plan.flags)

    def test_validator_rejects_optos_when_exam_not_eligible_or_materials_only(self) -> None:
        not_elig = VerificationRecord(
            status="not_eligible",
            carrier="EM",
            appointment_note="12/01/26 EM exam eligible 1/1/27. Optos 25. ID 1234. -D",
            notes_column_note="JR EM not eligible. Optos 25.",
        )
        errs_ne, _ = validate_verification_notes(not_elig)
        self.assertTrue(any("appointment_note must omit Optos" in e for e in errs_ne))
        self.assertTrue(any("notes_column_note must omit Optos" in e for e in errs_ne))

        mat_only = VerificationRecord(
            status="materials_only",
            carrier="EM",
            appointment_note="12/01/26 EM materials only. Optos 25. F150. ID 1234. -D",
            notes_column_note="JR EM materials only. Optos 25.",
            materials_only=True,
        )
        errs_mo, _ = validate_verification_notes(mat_only)
        self.assertTrue(any("appointment_note must omit Optos" in e for e in errs_mo))
        self.assertTrue(any("notes_column_note must omit Optos" in e for e in errs_mo))

        elig = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. Optos 25. F150. ID 1234. -D",
            notes_column_note="JR EM 10. Optos 25.",
        )
        errs_ok, _ = validate_verification_notes(elig)
        self.assertEqual(errs_ok, [])

    def test_dec14_eyemed_gate_blocks_and_allows_vsp_need_id(self) -> None:
        base = TabNoteInput(
            patient="Webb, Marcus",
            dob="1990-01-25",
            appointment_date="2026-12-04",
            appointment_time="11:00 AM",
            exam_type="NP",
            verification_date="2026-12-01",
            verification=None,
            tab_state=TabState(appointment_status="Confirmed", primary_insurance_name="VSP"),
        )
        blocked = build_note_plan(base)
        self.assertFalse(blocked.should_edit_tab)
        self.assertIn("EyeMed name/DOB check required", blocked.needs_review_reason or "")

        base.flags = PatientFlags(eyemed_checked=True)
        allowed = build_note_plan(base)
        self.assertTrue(allowed.should_edit_tab)
        self.assertEqual(allowed.target_symptoms, "12/01/26 VSP need ID. -A")

    def test_together_and_texts_sent_order_with_inst_fragment(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-01",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
            tab_state=TabState(
                appointment_status="Confirmed",
                notes_column_text="JR EM 10. CLE 40/90%. | InsT 10:00 AM",
            ),
            flags=PatientFlags(
                together_group=["Jordan Reyes", "Alex Reyes"],
                texts_sent=[TextSentRecord(code="InsT", date="12/1", time="9:30 AM")],
            ),
        )
        plan = build_note_plan(inp)
        self.assertEqual(
            plan.target_symptoms,
            "12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -A\n"
            "Together: Jordan Reyes, Alex Reyes. -A\n"
            "Ins text 12/1 9:30 AM.",
        )
        self.assertEqual(plan.target_notes_column, "JR EM 10. CLE 40/90%. | InsT 12/1 9:30 AM -A")

    def test_validator_allows_dash_a_in_notes_column(self) -> None:
        ok = VerificationRecord(
            status="eligible",
            appointment_note="12/01/26 EM E10. -A",
            notes_column_note="JR EM 10. -A",
        )
        errors, _ = validate_verification_notes(ok)
        self.assertEqual(errors, [])

    def test_identical_muse_dash_d_note_skips_overwrite(self) -> None:
        muse_line = "12/14/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D"
        verif = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/16/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
            notes_column_note="JR EM 10. CLE 40/90%.",
            tab_status="Approved",
        )
        # Case A: Muse -D note + matching status & N. Notes (even with is_recheck=True) -> identical_muse_note skip
        full_skip = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-17",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=verif,
            flags=PatientFlags(is_recheck=True),
            tab_state=TabState(
                appointment_status="Confirmed",
                insurance_status="Approved",
                will_use_insurance="Yes",
                symptoms_text=f"{muse_line}\nno optos",
                patient_notes_text=muse_line,
                notes_column_text="JR EM 10. CLE 40/90%.",
            ),
        )
        plan_skip = build_note_plan(full_skip)
        self.assertFalse(plan_skip.should_edit_tab)
        self.assertEqual(plan_skip.skip_reason, "identical_muse_note")
        self.assertIsNone(plan_skip.target_symptoms)
        self.assertIsNone(plan_skip.target_patient_notes)
        self.assertEqual(len(plan_skip.alerts), 1)

        # Case B: Muse -D note identical, but insStatus/N. Notes not yet set -> keep -D untouched, update status/N. Notes
        partial = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-17",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=verif,
            tab_state=TabState(
                appointment_status="Confirmed",
                insurance_status=None,
                symptoms_text=muse_line,
                patient_notes_text=muse_line,
                notes_column_text=None,
                text_pref="Yes",
                mail="Yes",
            ),
        )
        plan_partial = build_note_plan(partial)
        self.assertTrue(plan_partial.should_edit_tab)
        self.assertIsNone(plan_partial.target_symptoms)
        self.assertIsNone(plan_partial.target_patient_notes)
        self.assertEqual(plan_partial.target_insurance_status, "Approved")
        self.assertEqual(plan_partial.target_notes_column, "JR EM 10. CLE 40/90%. -A")

        # Case C: Different Muse -D note (copay changed) -> replaces with -A
        diff_muse = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-17",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=verif,
            tab_state=TabState(
                appointment_status="Confirmed",
                symptoms_text="12/14/26 EM E20. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
                patient_notes_text="12/14/26 EM E20. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
            ),
        )
        plan_diff = build_note_plan(diff_muse)
        self.assertTrue(plan_diff.should_edit_tab)
        self.assertTrue((plan_diff.target_symptoms or "").endswith("-A"))
        self.assertTrue((plan_diff.target_patient_notes or "").endswith("-A"))

    def test_parse_flat_portal_json_record(self) -> None:
        raw = {
            "patient": "Reyes, Jordan",
            "dob": "1988-04-12",
            "date_of_service": "2026-12-11",
            "carrier": "VSP",
            "vcp_submission": "2026-12-11",
            "status": "need_id",
            "tab_status": None,
            "appointment_note": "12/11/26 VSP need ID. EM not found. -D",
            "notes_column_note": "JR VSP need ID.",
            "flags": ["verify_by_phone"],
        }
        parsed = parse_input_record(raw)
        self.assertEqual(parsed.appointment_date, "2026-12-11")
        self.assertEqual(parsed.appointment_time, "")
        self.assertEqual(parsed.exam_type, "")
        self.assertTrue(parsed.flags.eyemed_checked)
        self.assertIsNotNone(parsed.verification)
        self.assertEqual(parsed.verification.status, "need_id")
        self.assertEqual(parsed.verification.source, "assignment")

    def test_validator_rejects_bare_or_incomplete_cle_and_notes_col_drop(self) -> None:
        # Bare CLE in notes_column_note
        bare_col = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. CLE 55/90%. F150. SV20. CLS150. ID 55500112233. -D",
            notes_column_note="JR EM 10. CLE.",
        )
        errs, _ = validate_verification_notes(bare_col)
        self.assertTrue(any("bare/incomplete CLE" in e for e in errs))

        # Single-number CLE on EyeMed note (missing premium %)
        single_em = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. CLE 55. F150. SV20. CLS150. ID 55500112233. -D",
            notes_column_note="JR EM 10. CLE 55.",
        )
        errs_s, _ = validate_verification_notes(single_em)
        self.assertTrue(any("both standard and premium" in e for e in errs_s))

        # N. Notes dropped CLE present in appointment_note
        dropped_col = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. CLE 55/90%. F150. SV20. CLS150. ID 55500112233. -D",
            notes_column_note="JR EM 10.",
        )
        errs_d, _ = validate_verification_notes(dropped_col)
        self.assertTrue(any("dropped CLE" in e for e in errs_d))

        # Trailing slash CLE 55/ rejected
        slash_em = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. CLE 55/. F150. SV20. CLS150. ID 55500112233. -D",
            notes_column_note="JR EM 10. CLE 55/.",
        )
        errs_sl, _ = validate_verification_notes(slash_em)
        self.assertTrue(any("CLE" in e for e in errs_sl))

    def test_validator_allows_verbatim_vcp_plan_header_but_rejects_all_caps_prose(self) -> None:
        vcp_ok = VerificationRecord(
            status="eligible",
            carrier="Davis",
            appointment_note="12/01/26 FEP BLUE CROSS BLUE SHIELD FEH HIGH CL 150 E0. CLE 60. F200. SV0. CLS150. ID 555111222. Auth 998877. -D",
            notes_column_note="SK FEP BLUE CROSS BLUE SHIELD 0. CLE 60.",
        )
        errs_ok, _ = validate_verification_notes(vcp_ok)
        self.assertEqual(errs_ok, [])

        bad_prose = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. PATIENT IS ELIGIBLE TODAY FOR EVERYTHING. ID 555111222. -D",
            notes_column_note="JR EM 10.",
        )
        errs_bad, _ = validate_verification_notes(bad_prose)
        self.assertTrue(any("all-caps prose" in e for e in errs_bad))

    def test_missing_segment_flags_propagate_to_plan_warnings(self) -> None:
        raw = {
            "patient": "Reyes, Jordan",
            "dob": "1988-04-12",
            "date_of_service": "2026-12-01",
            "appointment_time": "10:10 AM",
            "exam_type": "EP",
            "carrier": "Davis",
            "status": "eligible",
            "tab_status": "Approved",
            "appointment_note": "12/01/26 2HX AFLAC DAVIS CL 180 E20. F180. CLS180. ID 555111222. Auth 998877. -D",
            "notes_column_note": "JR 2HX AFLAC DAVIS CL 180 20.",
            "flags": ["missing_cle", "missing_sv", "assignment_lookup_needed"],
        }
        inp = parse_input_record(raw)
        plan = build_note_plan(inp, live_tab=TabState(appointment_status="Confirmed"))
        for fl in ("missing_cle", "missing_sv", "assignment_lookup_needed"):
            self.assertIn(fl, plan.flags)
            self.assertIn(f"Upstream flag: {fl}", plan.warnings)

    def test_jammed_signoff_lines_are_split_onto_separate_lines(self) -> None:
        # Case 1: Prepending a new EM not found line above an existing Together line keeps newline separation
        inp_separate = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-29",
            appointment_time="10:10 AM",
            exam_type="NP",
            verification=VerificationRecord(
                status="not_found",
                carrier="EM",
                appointment_note="12/29/26 EM not found. -D",
                notes_column_note="JR EM not found.",
                source="eyemed",
            ),
            tab_state=TabState(
                appointment_status="Confirmed",
                symptoms_text="Together: Jordan Reyes and Alex Reyes.",
                patient_notes_text="Together: Jordan Reyes and Alex Reyes.",
            ),
        )
        plan_sep = build_note_plan(inp_separate)
        self.assertEqual(
            plan_sep.target_symptoms,
            "12/29/26 EM not found. -A\nTogether: Jordan Reyes and Alex Reyes.",
        )

        # Case 2: Existing jammed '-ATogether:' line is automatically split onto separate lines
        inp_jammed = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-29",
            appointment_time="10:10 AM",
            exam_type="NP",
            verification=VerificationRecord(
                status="not_found",
                carrier="EM",
                appointment_note="12/29/26 EM not found. -D",
                notes_column_note="JR EM not found.",
                source="eyemed",
            ),
            tab_state=TabState(
                appointment_status="Confirmed",
                symptoms_text="12/29/26 EM not found. -ATogether: Jane Doe and John Doe.",
                patient_notes_text="12/29/26 EM not found. -D2D text 12/28 9:00 AM.",
            ),
        )
        plan_jam = build_note_plan(inp_jammed)
        self.assertEqual(
            plan_jam.target_symptoms,
            "12/29/26 EM not found. -A\nTogether: Jane Doe and John Doe.",
        )
        self.assertEqual(
            plan_jam.target_patient_notes,
            "12/29/26 EM not found. -A",
        )

    def test_not_found_notes_col_only_when_carrier_matches_listed_plan(self) -> None:
        # EyeMed not_found with blank/other listed plan -> omit from N. Notes
        inp_em_other = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-29",
            appointment_time="10:10 AM",
            exam_type="NP",
            verification=VerificationRecord(
                status="not_found",
                carrier="EM",
                appointment_note="12/29/26 EM not found. -D",
                notes_column_note="JR EM not found.",
                source="eyemed",
            ),
            tab_state=TabState(appointment_status="Confirmed", primary_insurance_name="Self Pay"),
        )
        p_em_other = build_note_plan(inp_em_other)
        self.assertEqual(p_em_other.target_symptoms, "12/29/26 EM not found. -A")
        self.assertIsNone(p_em_other.target_notes_column)

        # EyeMed not_found with EyeMed listed -> keep in N. Notes
        inp_em_listed = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-29",
            appointment_time="10:10 AM",
            exam_type="NP",
            verification=VerificationRecord(
                status="not_found",
                carrier="EM",
                appointment_note="12/29/26 EM not found. -D",
                notes_column_note="JR EM not found.",
                source="eyemed",
            ),
            tab_state=TabState(appointment_status="Confirmed", primary_insurance_name="EyeMed"),
        )
        self.assertEqual(build_note_plan(inp_em_listed).target_notes_column, "JR EM not found. -A")

        # VSP not_found with blank listed plan -> omit from N. Notes
        inp_vsp_blank = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-29",
            appointment_time="10:10 AM",
            exam_type="NP",
            flags=PatientFlags(eyemed_checked=True),
            verification=VerificationRecord(
                status="not_found",
                carrier="VSP",
                appointment_note="12/29/26 VSP not found. -D",
                notes_column_note="JR VSP not found.",
                source="assignment",
            ),
            tab_state=TabState(appointment_status="Confirmed", primary_insurance_name=None),
        )
        self.assertIsNone(build_note_plan(inp_vsp_blank).target_notes_column)

        # VSP not_found with VSP listed -> keep in N. Notes
        inp_vsp_listed = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-29",
            appointment_time="10:10 AM",
            exam_type="NP",
            flags=PatientFlags(eyemed_checked=True),
            verification=VerificationRecord(
                status="not_found",
                carrier="VSP",
                appointment_note="12/29/26 VSP not found. -D",
                notes_column_note="JR VSP not found.",
                source="assignment",
            ),
            tab_state=TabState(appointment_status="Confirmed", primary_insurance_name="VSP Choice"),
        )
        self.assertEqual(build_note_plan(inp_vsp_listed).target_notes_column, "JR VSP not found. -A")

    def test_validator_rejects_materials_in_notes_column(self) -> None:
        ok_rec = VerificationRecord(
            status="eligible",
            carrier="EM",
            appointment_note="12/01/26 EM E10. Optos 0. CLE 40/90%. F150. SV20. CLS150. ID 55500112233. -D",
            notes_column_note="JR EM 10. Optos 0. CLE 40/90%.",
        )
        self.assertEqual(validate_verification_notes(ok_rec)[0], [])

        for bad_col in ("JR EM 10. F150.", "JR EM 10. SV20.", "JR EM 10. CLS150.", "JR EM 10. F/CLS150."):
            bad_rec = VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/01/26 EM E10. F150. SV20. CLS150. ID 55500112233. -D",
                notes_column_note=bad_col,
            )
            errs, _ = validate_verification_notes(bad_rec)
            self.assertTrue(any("exam-related copays only" in e for e in errs), bad_col)

    def test_found_plan_deletes_obsolete_missing_info_and_not_found_lines_in_both_boxes(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-31",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="VSP",
                appointment_note="12/31/26 VSP E10/45. F70. SV30. CLS105. ID 1234. -D",
                notes_column_note="JR VSP 10.",
                tab_status="Approved",
            ),
            tab_state=TabState(
                appointment_status="Confirmed",
                symptoms_text=(
                    "12/29/26 EM not found. -D\n"
                    "VSP missing info.\n"
                    "Left mess 12/29/26"
                ),
                patient_notes_text=(
                    "12/29/26 VSP need last 4 SSN. -A\n"
                    "12/28/26 VSP not found. Tried ID = 9999. -D\n"
                    "Visa 4111-1111-1111-1111 exp 01/29"
                ),
            ),
        )
        plan = build_note_plan(inp)
        self.assertTrue(plan.old_note_removed)
        self.assertEqual(
            plan.target_symptoms,
            "12/31/26 VSP E10/45. F70. SV30. CLS105. ID 1234. -A\nLeft mess 12/29/26",
        )
        self.assertEqual(
            plan.target_patient_notes,
            "12/31/26 VSP E10/45. F70. SV30. CLS105. ID 1234. -A\nVisa 4111-1111-1111-1111 exp 01/29",
        )
        self.assertEqual(plan.target_notes_column, "JR VSP 10. -A")

    def test_bottom_box_strips_all_texting_notes_top_box_keeps_them(self) -> None:
        inp = TabNoteInput(
            patient="Reyes, Jordan",
            dob="1988-04-12",
            appointment_date="2026-12-31",
            appointment_time="10:10 AM",
            exam_type="EP",
            verification=VerificationRecord(
                status="eligible",
                carrier="EM",
                appointment_note="12/31/26 EM E10. CLE 40/90%. F150. SV20. CLS150. ID 55500112233. -D",
                notes_column_note="JR EM 10. CLE 40/90%.",
                tab_status="Approved",
            ),
            flags=PatientFlags(
                texts_sent=[TextSentRecord(code="2DT", date="12/29", time="9:00 AM")],
            ),
            tab_state=TabState(
                appointment_status="Confirmed",
                symptoms_text="",
                patient_notes_text=(
                    "2D text 12/29 9:00 AM.\n"
                    "12/29/26 texted pt about reschedule\n"
                    "Personal note kept"
                ),
            ),
        )
        plan = build_note_plan(inp)
        self.assertIn("2D text 12/29 9:00 AM.", plan.target_symptoms or "")
        self.assertNotIn("2D text", plan.target_patient_notes or "")
        self.assertNotIn("texted pt", plan.target_patient_notes or "")
        self.assertIn("Personal note kept", plan.target_patient_notes or "")


if __name__ == "__main__":
    unittest.main()
