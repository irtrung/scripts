"""Unit tests for TAB Notes decision engine, validator, lifecycle, and §4.4 examples."""

from __future__ import annotations

import unittest
from pathlib import Path

from tab_notes.io_loader import load_inputs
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
            "Medical (diabetic) exam covered. ID 55500112233. -D"
        )
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_symptoms, expected_box)
        self.assertEqual(plan.target_patient_notes, expected_box)
        self.assertEqual(plan.target_notes_column, "[DIF] JR EM 10. CLE 40/90%.")
        self.assertEqual(plan.target_insurance_status, "Approved")
        self.assertEqual(plan.target_will_use_insurance, "Yes")
        self.assertTrue(plan.set_text_pref)
        self.assertTrue(plan.set_mail_pref)
        self.assertTrue(plan.send_dif_email)
        self.assertTrue(plan.send_dif_text)

    def test_example_2_recheck_replaces_old_dated_note(self) -> None:
        p = self.patients["Nair, Priya"]
        plan = build_note_plan(p)
        expected_box = "12/01/26 EM E0. CLE 40/90%. F200. SV0. CLS150. ID 55500112244. -D"
        self.assertTrue(plan.should_edit_tab)
        self.assertTrue(plan.old_note_replaced)
        self.assertEqual(plan.target_symptoms, expected_box)
        self.assertEqual(plan.target_patient_notes, expected_box)
        self.assertNotIn("40/10%", plan.target_symptoms or "")
        self.assertEqual(plan.target_notes_column, "PN EM 0. CLE 40/90%.")
        self.assertEqual(plan.target_insurance_status, "Approved")

    def test_example_3_vsp_no_id_anywhere(self) -> None:
        p = self.patients["Webb, Marcus"]
        plan = build_note_plan(p)
        self.assertTrue(plan.should_edit_tab)
        self.assertEqual(plan.target_symptoms, "12/01/26 VSP need ID. -D")
        self.assertEqual(plan.target_patient_notes, "12/01/26 VSP need ID. -D")
        self.assertEqual(plan.target_notes_column, "MW VSP need ID.")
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
        tab = TabState(primary_insurance_name="vsp 2278")
        self.assertEqual(hunt_vsp_member_id(tab), "2278")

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

    def test_leave_alone_when_not_using_insurance_and_all_fields_blank(self) -> None:
        inp = TabNoteInput(
            patient="Chen, Sam",
            dob="1985-03-10",
            appointment_date="2026-12-02",
            appointment_time="2:00 PM",
            exam_type="NP",
            verification=None,
            tab_state=TabState(will_use_insurance="No"),
        )
        plan = build_note_plan(inp)
        self.assertFalse(plan.should_edit_tab)
        self.assertEqual(plan.skip_reason, "leave_alone")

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
        self.assertTrue((plan.target_symptoms or "").startswith("12/01/26 OOP. -D"))
        self.assertEqual(plan.target_notes_column, "SC OOP")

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
        self.assertEqual(plan.target_symptoms, "Medi-Cal -D")
        self.assertEqual(plan.target_patient_notes, "Medi-Cal -D")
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
        self.assertIn("Together: Alex, Jordan, Sam Chen, Riley Park. -D", plan.target_symptoms or "")
        self.assertIn("Together: Alex, Jordan, Sam Chen, Riley Park. -D", plan.target_patient_notes or "")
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
        old_sym = "12/01/26 em e10. cle 40/90%. f150. sv10. cls150. id 55500112233. -d"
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
        self.assertGreaterEqual(len(errors), 3)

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
            "12/01/26 EM E10. CLE 40/90%. F150. SV10. CLS150. ID 55500112233. -D",
        )
        self.assertEqual(out.notes_column_after, "[DIF] JR EM 10. CLE 40/90%.")
        self.assertEqual(out.actions.status_set, "Approved")
        self.assertEqual(out.actions.will_use_insurance_set, "Yes")


if __name__ == "__main__":
    unittest.main()
