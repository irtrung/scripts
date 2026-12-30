"""Offline unit tests for schedule_watcher -> headless Assignment VCP triggering (zero PHI)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

ASSIGNMENT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_ROOT = ASSIGNMENT_DIR.parent
for _p in (str(SCRIPTS_ROOT), str(ASSIGNMENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import schedule_watcher  # noqa: E402
import verify_assignment  # noqa: E402
from work_schedule.models import AppointmentDetail, GridCell  # noqa: E402


class TestScheduleWatcherVcpBridge(unittest.TestCase):
    def test_get_target_workdays_includes_all_calendar_days(self) -> None:
        days = schedule_watcher.get_target_workdays(date(2026, 12, 22), horizon_days=6)
        self.assertEqual(
            days,
            [
                date(2026, 12, 22),  # Tue
                date(2026, 12, 23),  # Wed
                date(2026, 12, 24),  # Thu
                date(2026, 12, 25),  # Fri
                date(2026, 12, 26),  # Sat
                date(2026, 12, 27),  # Sun
                date(2026, 12, 28),  # Mon
            ],
        )

    def test_verify_assignment_headless_flag(self) -> None:
        parser = verify_assignment.build_arg_parser()
        args_default = parser.parse_args(["--input", "dummy.json"])
        self.assertFalse(args_default.headless)
        self.assertFalse(args_default.write_tab_notes)
        args_headless = parser.parse_args(["--input", "dummy.json", "--headless", "--write-tab-notes"])
        self.assertTrue(args_headless.headless)
        self.assertTrue(args_headless.write_tab_notes)

    def test_build_assignment_patient_from_detail(self) -> None:
        cell = GridCell(
            time_label="10:10 AM",
            column="exam",
            patient_name="Rivera Gomez, Alex",
            appointment_id="a:1001",
            detail_url="javascript:edit('a',1001)",
        )
        detail = AppointmentDetail(
            patient_name="Rivera Gomez, Alex",
            dob=date(1992, 5, 14),
            symptoms="Routine exam, VSP 5231",
            patient_notes="",
            insurance_subscriber="Elena Martinez",
            insurance_plan=None,
            insurance_member_id="5231",
        )
        rec = schedule_watcher.build_assignment_patient_from_detail(
            date(2026, 12, 18), cell, detail, ins_status="Pending"
        )
        self.assertEqual(rec["first_name"], "Alex")
        self.assertEqual(rec["last_name"], "Rivera Gomez")
        self.assertEqual(rec["dob"], "1992-05-14")
        self.assertEqual(rec["carrier"], "VSP")
        self.assertEqual(rec["member_id"], "5231")
        self.assertEqual(rec["subscriber_first_name"], "Elena")
        self.assertEqual(rec["subscriber_last_name"], "Martinez")
        self.assertEqual(rec["appointment_date"], "2026-12-18")
        self.assertEqual(rec["existing_tab_status"], "Pending")

        # Also handles "First Last" when insurance_plan is populated explicitly
        cell2 = GridCell(time_label="11:00 AM", column="exam", patient_name="Jordan Ellis")
        detail2 = AppointmentDetail(
            patient_name="Jordan Ellis",
            dob=date(1988, 6, 14),
            insurance_plan="SPECTERA",
            insurance_subscriber="Jordan Ellis",
        )
        rec2 = schedule_watcher.build_assignment_patient_from_detail(
            date(2026, 12, 18), cell2, detail2
        )
        self.assertEqual(rec2["first_name"], "Jordan")
        self.assertEqual(rec2["last_name"], "Ellis")
        self.assertEqual(rec2["carrier"], "SPECTERA")
        self.assertIsNone(rec2["subscriber_first_name"])
        self.assertIsNone(rec2["subscriber_last_name"])

    def test_strips_exam_type_markers_and_prefers_form_overrides(self) -> None:
        cases = [
            "Jordan Ellis NP",
            "Ellis, Jordan NP",
            "NP Jordan Ellis",
            "Jordan Ellis - NP CL",
            "Jordan Ellis (EP)",
            "NP/CL Jordan Ellis",
            "EP CL Ellis, Jordan",
        ]
        for raw_name in cases:
            cell = GridCell(time_label="10:10 AM", column="exam", patient_name=raw_name)
            detail = AppointmentDetail(
                patient_name=raw_name,
                dob=date(1988, 6, 14),
                insurance_plan="VSP",
            )
            rec = schedule_watcher.build_assignment_patient_from_detail(
                date(2026, 12, 22), cell, detail
            )
            self.assertEqual((rec["first_name"], rec["last_name"]), ("Jordan", "Ellis"), msg=raw_name)

        # Clean TAB form inputs override noisy grid-cell text
        noisy_cell = GridCell(time_label="10:10 AM", column="exam", patient_name="NP Jordan Ellis")
        noisy_detail = AppointmentDetail(
            patient_name="NP Jordan Ellis",
            dob=date(1988, 6, 14),
            insurance_plan="VSP",
        )
        rec_ov = schedule_watcher.build_assignment_patient_from_detail(
            date(2026, 12, 22),
            noisy_cell,
            noisy_detail,
            first_name_override="Jordan",
            last_name_override="Ellis",
        )
        self.assertEqual((rec_ov["first_name"], rec_ov["last_name"]), ("Jordan", "Ellis"))

    def test_filter_vcp_eligible_patients(self) -> None:
        raw = [
            {"first_name": "A", "last_name": "One", "dob": "1990-01-01", "carrier": "VSP"},
            {"first_name": "B", "last_name": "Two", "dob": "1990-01-02", "carrier": "SPECTERA"},
            {"first_name": "C", "last_name": "Three", "dob": "1990-01-03", "carrier": "Davis Vision"},
            {"first_name": "D", "last_name": "Four", "dob": "1990-01-04", "carrier": "Superior Vision"},
            {"first_name": "E", "last_name": "Five", "dob": "1990-01-05", "carrier": "MetLife"},
            {"first_name": "F", "last_name": "Six", "dob": "1990-01-06", "carrier": "FEP Blue"},
            # Excluded carriers / missing data / already verified
            {"first_name": "G", "last_name": "Seven", "dob": "1990-01-07", "carrier": "EyeMed"},
            {"first_name": "H", "last_name": "Eight", "dob": "1990-01-08", "carrier": "Cigna"},
            {"first_name": "I", "last_name": "Nine", "dob": "1990-01-09", "carrier": "Aetna"},
            {"first_name": "J", "last_name": "Ten", "dob": "1990-01-10", "carrier": "Humana Vision"},
            {"first_name": "K", "last_name": "Eleven", "dob": "1990-01-11", "carrier": "Anthem Blue View Vision"},
            {"first_name": "L", "last_name": "Twelve", "dob": "1990-01-12", "carrier": "BCBS"},
            {"first_name": "M", "last_name": "Thirteen", "dob": "", "carrier": "VSP"},
            {"first_name": "N", "last_name": "Fourteen", "dob": "1990-01-14", "carrier": ""},
            {
                "first_name": "O",
                "last_name": "Fifteen",
                "dob": "1990-01-15",
                "carrier": "VSP",
                "existing_tab_status": "Approved",
                "existing_note": "12/16/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D",
            },
            # Unspecified carrier + using insurance + missing ID + unverified -> route as VSP
            {
                "first_name": "P",
                "last_name": "Sixteen",
                "dob": "1990-01-16",
                "carrier": "",
                "primary_insurance_name": None,
                "member_id": None,
                "will_use_insurance": "Yes",
            },
            # Excluded: unspecified carrier + already verified, or not using insurance
            {
                "first_name": "Q",
                "last_name": "Seventeen",
                "dob": "1990-01-17",
                "carrier": "",
                "primary_insurance_name": None,
                "member_id": None,
                "will_use_insurance": "Yes",
                "existing_tab_status": "Approved",
                "existing_note": "12/16/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D",
            },
            {
                "first_name": "R",
                "last_name": "Eighteen",
                "dob": "1990-01-18",
                "carrier": "",
                "primary_insurance_name": None,
                "member_id": None,
                "will_use_insurance": "No",
            },
        ]
        filtered = schedule_watcher.filter_vcp_eligible_patients(raw)
        self.assertEqual([r["first_name"] for r in filtered], ["A", "B", "C", "D", "E", "F", "P"])
        self.assertEqual(filtered[-1]["carrier"], "VSP")

    def test_launch_background_vcp_verifier_dry_run_and_spawn(self) -> None:
        sample = [
            {
                "first_name": "Jordan",
                "last_name": "Ellis",
                "dob": "1988-06-14",
                "carrier": "VSP",
                "appointment_date": "2026-12-18",
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            buf = io.StringIO()
            with patch("schedule_watcher.subprocess.Popen") as mock_popen, redirect_stdout(buf):
                out = schedule_watcher.launch_background_vcp_verifier(
                    sample, dry_run=True, assignment_root=root
                )
            self.assertIsNone(out)
            mock_popen.assert_not_called()
            self.assertIn("DRY RUN: Would trigger VCP for 1 new VCP-eligible patient(s).", buf.getvalue())
            self.assertNotIn("Ellis", buf.getvalue())
            self.assertFalse((root / "inputs").exists())

            buf2 = io.StringIO()
            with patch("schedule_watcher.subprocess.Popen") as mock_popen, redirect_stdout(buf2):
                batch_path = schedule_watcher.launch_background_vcp_verifier(
                    sample, dry_run=False, assignment_root=root
                )
            self.assertIsNotNone(batch_path)
            assert batch_path is not None
            self.assertTrue(batch_path.exists())
            saved = json.loads(batch_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, sample)
            mock_popen.assert_called_once()
            cmd = mock_popen.call_args.args[0]
            self.assertIn("--headless", cmd)
            self.assertIn("--ephemeral", cmd)
            self.assertIn("--write-tab-notes", cmd)
            self.assertIn("--notify-muse-on-complete", cmd)
            self.assertIn(str(batch_path), cmd)
            self.assertNotIn("Ellis", buf2.getvalue())

            with patch("schedule_watcher.subprocess.Popen") as mock_popen_no_tab, redirect_stdout(io.StringIO()):
                schedule_watcher.launch_background_vcp_verifier(
                    sample, dry_run=False, assignment_root=root, write_tab_notes=False
                )
            self.assertNotIn("--write-tab-notes", mock_popen_no_tab.call_args.args[0])

    def test_notify_muse_completed_dates_dedup_and_skips_pending(self) -> None:
        from unittest.mock import MagicMock
        from assignment_verifier.models import VerificationResult

        results = [
            VerificationResult(
                patient="Ellis, Jordan",
                dob="1988-06-14",
                date_of_service="2026-12-19",
                carrier="VSP",
                vcp_submission=None,
                plans=[],
                status="eligible",
                tab_status="Approved",
                appointment_note="12/19/26 VSP E10/45. ID 5678. -D",
                notes_column_note="JE VSP 10.",
            ),
            VerificationResult(
                patient="Nair, Priya",
                dob="1992-03-15",
                date_of_service="2026-12-19",
                carrier="SPECTERA",
                vcp_submission=None,
                plans=[],
                status="not_found",
                tab_status=None,
                appointment_note="12/19/26 SPECTERA not found. -D",
                notes_column_note="PN Spectera not found.",
            ),
            VerificationResult(
                patient="Stone, Alex",
                dob="1985-03-10",
                date_of_service="2026-12-21",
                carrier="VSP",
                vcp_submission=None,
                plans=[],
                status="pending",
                tab_status=None,
                appointment_note=None,
                notes_column_note=None,
            ),
            VerificationResult(
                patient="Patel, Sam",
                dob="1984-02-19",
                date_of_service="2026-12-21",
                carrier="Cigna",
                vcp_submission=None,
                plans=[],
                status="out_of_scope",
                tab_status=None,
                appointment_note=None,
                notes_column_note=None,
            ),
        ]

        sent_msgs = []
        mock_server = MagicMock()
        mock_server.__enter__.return_value = mock_server
        mock_server.send_message.side_effect = lambda m: sent_msgs.append(m)

        with patch("verify_assignment.smtplib.SMTP_SSL", return_value=mock_server) as mock_smtp:
            triggers = verify_assignment.notify_muse_completed_dates(
                results,
                prefix="NEW",
                gmail_address="sender@example.com",
                gmail_app_password="dummy-app-password",
                muse_mail_address="muse@example.com",
            )
        self.assertEqual(triggers, ["NEW 12/19"])
        mock_smtp.assert_called_once()
        self.assertEqual(len(sent_msgs), 1)
        self.assertEqual(sent_msgs[0]["Subject"], "NEW 12/19")
        self.assertEqual(sent_msgs[0].get_content().strip(), "NEW 12/19")
        self.assertNotIn("Ellis", sent_msgs[0].get_content())
        self.assertNotIn("Nair", sent_msgs[0].get_content())

        # Pending/out_of_scope only -> zero SMTP connections
        with patch("verify_assignment.smtplib.SMTP_SSL") as mock_smtp_skip:
            skipped = verify_assignment.notify_muse_completed_dates(
                results[2:],
                gmail_address="sender@example.com",
                gmail_app_password="dummy-app-password",
                muse_mail_address="muse@example.com",
            )
        self.assertEqual(skipped, [])
        mock_smtp_skip.assert_not_called()

        # Custom prefix supported
        mock_server_custom = MagicMock()
        mock_server_custom.__enter__.return_value = mock_server_custom
        with patch("verify_assignment.smtplib.SMTP_SSL", return_value=mock_server_custom):
            custom = verify_assignment.notify_muse_completed_dates(
                results[:1],
                prefix="VCP",
                gmail_address="sender@example.com",
                gmail_app_password="dummy-app-password",
                muse_mail_address="muse@example.com",
            )
        self.assertEqual(custom, ["VCP 12/19"])


if __name__ == "__main__":
    unittest.main()
