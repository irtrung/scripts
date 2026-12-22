"""Offline unit and Playwright DOM tests for zero-PHI redacted schedule screenshots."""

from __future__ import annotations

from datetime import date
from email import message_from_bytes
from email.policy import default as default_email_policy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from playwright.sync_api import sync_playwright

WORK_SCHEDULE_ROOT = Path(__file__).resolve().parent.parent
if str(WORK_SCHEDULE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORK_SCHEDULE_ROOT))

import check_work_schedule  # noqa: E402
from work_schedule.models import DayScheduleResult, FillStatus, ScheduledVisit  # noqa: E402
from work_schedule.redacted_screenshot import (  # noqa: E402
    capture_redacted_schedule_screenshot,
    format_zero_phi_stats,
    redact_schedule_table_dom,
    send_redacted_screenshot_email,
    verify_zero_phi_grid_text,
)


SYNTHETIC_TAB_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    table { border-collapse: collapse; }
    td { border: 1px solid #999; padding: 3px 6px; font-family: Arial, sans-serif; font-size: 12px; }
    td.a0 { background-color: rgb(255, 0, 0); color: #fff; }
    td.a0 a { color: #fff; }
    td.a1 { background-color: rgb(153, 0, 0); color: #fff; }
    td.a1 a { color: #fff; }
    td.a5 { background-color: rgb(0, 204, 0); color: #000; }
    td.a5 a { color: #000; }
    td.ev { background-color: rgb(255, 255, 102); color: #000; }
    td.t0 { background-color: rgb(193, 222, 251); color: #000; }
    td.em { background-color: rgb(255, 255, 255); color: #000; }
  </style>
</head>
<body>
  <table class="schedule-table table-bold-header">
    <tr class="fixed-header">
      <td class="header">Time</td>
      <td>D. Nguyen</td>
      <td>D. Nguyen</td>
      <td>N. Notes</td>
      <td>Next EE</td>
      <td class="time">Time</td>
    </tr>
    <tr>
      <td class="header">09:00 AM</td>
      <td class="ev"><a href="javascript:edit('r', 1)">No Doctor</a></td>
      <td class="t0"><a href="javascript:appt(1,2)">(ck)</a></td>
      <td class="em"><a href="javascript:event(1,3)">(e)</a></td>
      <td class="a1"><a href="javascript:edit('a', 90)">OtherDoc, Pat (NP)</a></td>
      <td class="time">09:00 AM</td>
    </tr>
    <tr>
      <td class="header">10:10 AM</td>
      <td class="a1"><a href="javascript:edit('a', 101)">Rivera, Alex (EP)</a></td>
      <td class="a0"><a href="javascript:edit('a', 102)">Chen, Sam CL CK</a></td>
      <td class="ev"><a href="javascript:edit('e', 201)">Cancel note: Rivera, Alex called</a></td>
      <td class="em"></td>
      <td class="time">10:10 AM</td>
    </tr>
    <tr>
      <td class="header">10:20 AM</td>
      <td class="a1"><a href="javascript:edit('a', 101)"></a></td>
      <td class="em"></td>
      <td class="em"></td>
      <td class="em"></td>
      <td class="time">10:20 AM</td>
    </tr>
    <tr>
      <td class="header">10:30 AM</td>
      <td class="a0"><a href="javascript:edit('a', 103)">Nair, Priya - NP CL</a></td>
      <td class="t0"><a href="javascript:appt(3,2)">(ck)</a></td>
      <td class="ev"><a href="javascript:edit('e', 203)">VSP: $10 exam, $130 CLS — Nair, Priya</a></td>
      <td class="em"></td>
      <td class="time">10:30 AM</td>
    </tr>
    <tr>
      <td class="header">10:50 AM</td>
      <td class="a5"><a href="javascript:edit('a', 104)">Haddad, Omar CUSTOM</a></td>
      <td class="em"></td>
      <td class="em"></td>
      <td class="em"></td>
      <td class="time">10:50 AM</td>
    </tr>
    <tr>
      <td class="header">11:10 AM</td>
      <td class="ev"><a href="javascript:edit('e', 202)">Call Becker, Tom back</a></td>
      <td class="em"></td>
      <td class="em"></td>
      <td class="em"></td>
      <td class="time">11:10 AM</td>
    </tr>
    <tr>
      <td class="header">11:20 AM</td>
      <td class="t0"><a href="javascript:appt(6,1)">(a)</a></td>
      <td class="t0"><a href="javascript:appt(6,2)">(ck)</a></td>
      <td class="em"><a href="javascript:event(6,3)">(e)</a></td>
      <td class="em"></td>
      <td class="time">11:20 AM</td>
    </tr>
  </table>
</body>
</html>
"""


class TestRedactedScreenshot(unittest.TestCase):
    def test_verify_zero_phi_grid_text_rejects_patient_names(self) -> None:
        self.assertEqual(
            verify_zero_phi_grid_text(
                [
                    "EP",
                    "EP (52)",
                    "NP",
                    "NP CL (34)",
                    "CL CK",
                    "Booked",
                    "Booked (40)",
                    "No Doctor",
                    "(a)",
                    "(ck)",
                    "(e)",
                    "[Note]",
                    "[Event]",
                    "[Redacted]",
                    "10:10 AM",
                    "",
                ]
            ),
            [],
        )
        violations = verify_zero_phi_grid_text(["Rivera, Alex (EP)"])
        self.assertEqual(violations, ["Rivera, Alex (EP)"])
        note_violations = verify_zero_phi_grid_text(
            [],
            notes_cell_texts=["Call Nair back"],
            patient_names_to_scrub=["Nair, Priya"],
        )
        self.assertEqual(note_violations, ["[unscrubbed_note_name]"])

    def test_redact_dom_and_capture_png(self) -> None:
        target = date(2026, 12, 18)
        fake_names = ["Rivera", "Alex", "Chen", "Sam", "Nair", "Priya", "Haddad", "Omar", "Becker", "Tom", "OtherDoc", "Pat"]
        age_map = {"a:101": 52, "a:103": 34}
        scrub_names = ["Rivera, Alex", "Chen, Sam", "Nair, Priya", "Haddad, Omar", "Becker, Tom", "OtherDoc, Pat"]

        with tempfile.TemporaryDirectory() as tmp_dir:
            png_path = Path(tmp_dir) / "schedule_2026-12-18_redacted.png"
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                page.set_content(SYNTHETIC_TAB_HTML)

                info = redact_schedule_table_dom(
                    page,
                    target,
                    age_by_appt_id=age_map,
                    patient_names_to_scrub=scrub_names,
                )
                self.assertTrue(info["found"])
                self.assertEqual(
                    verify_zero_phi_grid_text(
                        info["non_notes_cell_texts"],
                        notes_cell_texts=info["notes_cell_texts"],
                        patient_names_to_scrub=scrub_names,
                    ),
                    [],
                )

                table_text = page.locator("table.schedule-table:has(tr.fixed-header)").first.inner_text()
                for name in fake_names:
                    self.assertNotIn(name, table_text)

                self.assertIn("EP (52)", table_text)
                self.assertIn("NP CL (34)", table_text)
                self.assertIn("CL CK", table_text)
                self.assertIn("Booked", table_text)
                self.assertIn("No Doctor", table_text)
                self.assertIn("VSP: $10 exam, $130 CLS", table_text)
                self.assertIn("[Name]", table_text)
                self.assertIn("[Event]", table_text)
                self.assertIn("(a)", table_text)
                self.assertIn("(ck)", table_text)
                self.assertIn("(e)", table_text)

                # Reset page and test full capture helper
                page.set_content(SYNTHETIC_TAB_HTML)
                cap = capture_redacted_schedule_screenshot(
                    page,
                    target,
                    png_path,
                    age_by_appt_id=age_map,
                    patient_names_to_scrub=scrub_names,
                )
                self.assertEqual(cap["path"], str(png_path))
                self.assertGreater(cap["redacted_count"], 0)
                browser.close()

            self.assertTrue(png_path.exists())
            raw = png_path.read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_format_zero_phi_stats_excludes_names_and_notes(self) -> None:
        day = DayScheduleResult(
            date="2026-12-18",
            is_work_day=True,
            appointments=[
                ScheduledVisit("10:10 AM", "Rivera, Alex", "EP", "exam", "confirmed"),
            ],
            checks=[
                ScheduledVisit("10:20 AM", "Chen, Sam", "CL CK", "check", "confirmed", is_check=True),
            ],
            first_visit="10:10 AM",
            last_visit="10:20 AM",
            open_blue_slots=["11:20 AM"],
            notes=["Private patient note mentioning Rivera"],
            fill=FillStatus(fully_booked=False, last3_full=True),
        )
        summary = format_zero_phi_stats(day)
        self.assertIn("Patients: 2 (1 exams, 1 checks)", summary)
        self.assertIn("Open blue slots (1): 11:20 AM", summary)
        self.assertIn("Last 3 full", summary)
        self.assertNotIn("Rivera", summary)
        self.assertNotIn("Chen", summary)

    def test_send_redacted_screenshot_email_mocked(self) -> None:
        target = date(2026, 12, 18)
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
        with tempfile.TemporaryDirectory() as tmp_dir:
            png_path = Path(tmp_dir) / "test.png"
            png_path.write_bytes(png_bytes)

            mock_server = MagicMock()
            mock_smtp_cm = MagicMock()
            mock_smtp_cm.__enter__.return_value = mock_server
            mock_smtp_cm.__exit__.return_value = False

            with patch("work_schedule.redacted_screenshot.smtplib.SMTP_SSL", return_value=mock_smtp_cm) as smtp_cls:
                subject = send_redacted_screenshot_email(
                    target,
                    png_path,
                    gmail_address="sender@example.com",
                    gmail_app_password="app-password-placeholder",
                    recipient_email="recipient@example.com",
                    zero_phi_summary="Date: Fri, Dec 18, 2026\nPatients: 1 (1 exams, 0 checks)",
                )

            smtp_cls.assert_called_once()
            mock_server.login.assert_called_once_with("sender@example.com", "app-password-placeholder")
            mock_server.send_message.assert_called_once()
            sent_msg = mock_server.send_message.call_args.args[0]
            parsed = message_from_bytes(sent_msg.as_bytes(), policy=default_email_policy)

            self.assertEqual(parsed["From"], "sender@example.com")
            self.assertEqual(parsed["To"], "recipient@example.com")
            self.assertEqual(parsed["Subject"], subject)
            self.assertIn("Zero-PHI Redacted", subject)

            body = parsed.get_body(preferencelist=("plain",)).get_content()
            self.assertIn("Patients: 1 (1 exams, 0 checks)", body)

            attachments = list(parsed.iter_attachments())
            self.assertEqual(len(attachments), 1)
            att = attachments[0]
            self.assertEqual(att.get_content_type(), "image/png")
            self.assertEqual(att.get_filename(), "schedule_2026-12-18_redacted.png")
            self.assertEqual(att.get_payload(decode=True), png_bytes)

    def test_cli_arg_parsing_redacted_screenshot(self) -> None:
        parser = check_work_schedule.build_arg_parser()
        args = parser.parse_args(
            [
                "--mode",
                "redacted-screenshot",
                "--date",
                "2026-12-18",
                "--email-to",
                "test@example.com",
                "--no-email",
                "--tomorrow",
                "--workdays-only",
            ]
        )
        self.assertEqual(args.mode, "redacted-screenshot")
        self.assertEqual(args.date, "2026-12-18")
        self.assertEqual(args.email_to, "test@example.com")
        self.assertTrue(args.no_email)
        self.assertTrue(args.tomorrow)
        self.assertTrue(args.workdays_only)

    def test_workdays_only_skips_non_workdays_without_browser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            log_file = Path(tmp_dir) / "skip.jsonl"
            with (
                patch("playwright.sync_api.sync_playwright") as mock_pw,
                patch("check_work_schedule.send_redacted_screenshot_email") as mock_email,
            ):
                # Sunday 2026-12-20
                rc_sun = check_work_schedule.main(
                    [
                        "--mode",
                        "redacted-screenshot",
                        "--date",
                        "2026-12-20",
                        "--workdays-only",
                        "--log-file",
                        str(log_file),
                    ]
                )
                # Saturday 2026-12-19 + --tomorrow = Sunday 2026-12-20
                rc_sat_tmrw = check_work_schedule.main(
                    [
                        "--mode",
                        "redacted-screenshot",
                        "--date",
                        "2026-12-19",
                        "--tomorrow",
                        "--workdays-only",
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc_sun, 0)
            self.assertEqual(rc_sat_tmrw, 0)
            mock_pw.assert_not_called()
            mock_email.assert_not_called()


if __name__ == "__main__":
    unittest.main()
