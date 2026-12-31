"""Tests for AssignmentBatchRunner async polling, edge cases (§1–§3), and Playwright mock VCP/Eyefinity DOM."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from assignment_verifier.io_loader import RunStateStore
from assignment_verifier.models import (
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SubmittedRequestSummary,
    SvBenefit,
    VcpSubmissionInfo,
)
from assignment_verifier.parsers import CarrierRouting, classify_carrier, format_date_span_iso
from assignment_verifier.run_logger import RunLogger
from assignment_verifier.runner import (
    AssignmentBatchRunner,
    EyefinityExamResult,
    EyefinitySearchRequest,
    NoMatchingMetLifePlanError,
    PlaywrightEyefinityBackend,
    PlaywrightVcpBackend,
    SessionExpiredError,
    SignInFailedError,
    UnconfirmedSelectorsError,
    VcpMemberNotFoundError,
    VcpSubmissionPayload,
    VersantDownError,
    WrongStoreLocationError,
)
from assignment_verifier.selectors import (
    DEFAULT_EYEFINITY_SELECTORS,
    DEFAULT_VCP_SELECTORS,
    EyefinitySelectors,
    VcpSelectors,
)
from assignment_verifier.vault import (
    EyefinityCredentials,
    MacOSKeychainVault,
    VcpCredentials,
    prompt_and_save_credentials,
)

VERIF_DATE = date(2026, 12, 1)


class _FixedDec1Datetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return datetime(2026, 12, 1, 17, 0, 0, tzinfo=tz or timezone.utc)


class FakeVcpBackend:
    """Programmable in-memory VCP backend for testing async submission, polling, and portal gotchas."""

    def __init__(self) -> None:
        self.sign_in_calls = 0
        self.logout_calls = 0
        self.fail_sign_in_times = 0
        self.wrong_store = False
        self.expire_on_submit_call: int | None = None
        self.expire_on_poll_call: int | None = None
        self.metlife_no_matching_plan = False
        self.versant_down = False

        self.submitted_payloads: list[VcpSubmissionPayload] = []
        self.poll_calls = 0
        # submission_id -> list of statuses returned across successive poll calls
        self.status_schedule_by_id: dict[str, list[str]] = {}
        self.plans_by_id: dict[str, list[PlanBenefit]] = {}
        self.existing_submitted_rows: list[SubmittedRequestSummary] = []
        self._id_counter = 0

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self.sign_in_calls += 1
        if self.wrong_store:
            raise WrongStoreLocationError("Signed into TARGET OPTICAL - 1111 instead of 9669")
        if self.fail_sign_in_times > 0:
            self.fail_sign_in_times -= 1
            raise RuntimeError("Invalid credentials or challenge timeout")
        return {"challenge_observed": False, "is_retry": is_retry}

    def logout_and_reset_for_relogin(self) -> None:
        self.logout_calls += 1

    def submit_search(self, payload: VcpSubmissionPayload) -> VcpSubmissionInfo:
        if (
            self.expire_on_submit_call is not None
            and len(self.submitted_payloads) == self.expire_on_submit_call
        ):
            self.expire_on_submit_call = None
            raise SessionExpiredError("VCP session expired during submit")

        if payload.canonical_carrier == "MetLife" and self.metlife_no_matching_plan:
            raise NoMatchingMetLifePlanError("No matching MetLife plan")

        if payload.canonical_carrier in {"Davis", "Superior"} and self.versant_down:
            raise VersantDownError("Versant system unavailable")

        self._id_counter += 1
        sub_id = f"REQ-{self._id_counter}"
        self.submitted_payloads.append(payload)
        info = VcpSubmissionInfo(
            submission_id=sub_id,
            submitted_at="2026-12-01T09:00:00Z",
            status="Pending",
            date_span=format_date_span_iso(payload.span_start, payload.span_end),
            vcp_carrier_selected=payload.vcp_carrier_option,
        )
        info.record_status("Pending", "2026-12-01T09:00:00Z")
        return info

    def refresh_submitted_requests(self) -> list[SubmittedRequestSummary]:
        if self.existing_submitted_rows and not self.submitted_payloads:
            return list(self.existing_submitted_rows)
        if self.expire_on_poll_call is not None and self.poll_calls == self.expire_on_poll_call:
            self.expire_on_poll_call = None
            raise SessionExpiredError("VCP session expired during Submitted Requests poll")

        idx = self.poll_calls
        self.poll_calls += 1
        rows: list[SubmittedRequestSummary] = []
        for i, payload in enumerate(self.submitted_payloads, start=1):
            sid = f"REQ-{i}"
            sched = self.status_schedule_by_id.get(sid, ["Completed"])
            status = sched[min(idx, len(sched) - 1)]
            rows.append(
                SubmittedRequestSummary(
                    submission_id=sid,
                    status=status,
                    patient_first_name=payload.patient_first_name,
                    patient_last_name=payload.patient_last_name,
                    carrier=payload.vcp_carrier_option,
                )
            )
        # Also include any pre-seeded resumed submission IDs not submitted in this run
        for sid, sched in self.status_schedule_by_id.items():
            if not any(r.submission_id == sid for r in rows):
                status = sched[min(idx, len(sched) - 1)]
                rows.append(SubmittedRequestSummary(submission_id=sid, status=status))
        return rows

    def extract_completed_detail(
        self, submission: VcpSubmissionInfo, routing: CarrierRouting
    ) -> list[PlanBenefit]:
        assert submission.submission_id is not None
        return list(self.plans_by_id.get(submission.submission_id, []))

    def capture_raw_page_text(self) -> str:
        return "RAW VCP MOCK TEXT"


class FakeEyefinityBackend:
    """Programmable Eyefinity fallback backend verifying primary-subscriber search (§2.6)."""

    def __init__(self) -> None:
        self.sign_in_calls = 0
        self.requests: list[EyefinitySearchRequest] = []
        self.result_to_return = EyefinityExamResult(found=False)

    def ensure_signed_in(self) -> dict[str, Any]:
        self.sign_in_calls += 1
        return {"challenge_observed": False}

    def lookup_exam_by_subscriber(self, request: EyefinitySearchRequest) -> EyefinityExamResult:
        self.requests.append(request)
        return self.result_to_return


class TestBatchRunnerAsyncAndGotchas(unittest.TestCase):
    def test_vsp_submitted_first_while_preserving_patient_output_order(self) -> None:
        """§2.4 item 1: VSP searches MUST be submitted before non-VSP searches, even if listed second."""
        vcp = FakeVcpBackend()
        p_spec = PatientInput(
            first_name="Priya",
            last_name="Nair",
            dob=date(1992, 3, 15),
            carrier="SPECTERA",
            member_id="987654321",
        )
        p_vsp = PatientInput(
            first_name="Jordan",
            last_name="Ellis",
            dob=date(1988, 6, 14),
            carrier="VSP",
            ssn_last4="5678",
        )

        # REQ-1 will be Jordan (VSP submitted first!), REQ-2 will be Priya (SPECTERA submitted second!)
        vcp.status_schedule_by_id["REQ-1"] = ["Pending", "Pending", "Completed"]
        vcp.status_schedule_by_id["REQ-2"] = ["Completed"]
        vcp.plans_by_id["REQ-1"] = [
            PlanBenefit(
                plan_name="VSP Choice Plan",
                member_id="5678",
                exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
                frame=FrameBenefit(allowance=70),
                sv=SvBenefit(copay=50),
                contacts=ContactsBenefit(allowance=105),
                vcp_patient_dob=date(1988, 6, 14),
            )
        ]
        vcp.plans_by_id["REQ-2"] = [
            PlanBenefit(
                plan_name="SPECTERA IM",
                member_id="987654321",
                auth_id="123456789",
                exam=ExamBenefit(eligible=True, copay=10),
                frame=FrameBenefit(allowance=200),
                sv=SvBenefit(copay=20),
                contacts=ContactsBenefit(allowance=150),
                vcp_patient_dob=date(1992, 3, 15),
            )
        ]

        runner = AssignmentBatchRunner(
            vcp,
            verification_date=VERIF_DATE,
            poll_interval_sec=1.0,
            poll_timeout_sec=10.0,
            sleep_fn=lambda _: None,
        )
        results = runner.run_batch([p_spec, p_vsp])

        # Verify VSP was submitted FIRST to VCP
        self.assertEqual(
            [p.canonical_carrier for p in vcp.submitted_payloads],
            ["VSP", "SPECTERA"],
        )
        self.assertEqual(vcp.poll_calls, 3)

        # Verify output order still matches input [Priya, Jordan]
        self.assertEqual([r.patient for r in results], ["Nair, Priya", "Ellis, Jordan"])
        self.assertEqual([r.status for r in results], ["eligible", "eligible"])

    def test_pending_timeout_persists_state_and_resumes_next_run_without_resubmitting(self) -> None:
        """§2.4 & §3.3: Pending search after timeout outputs status=pending & re-checks next run without re-submit."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"

            # Run 1: stays Pending through poll timeout
            vcp_run1 = FakeVcpBackend()
            vcp_run1.status_schedule_by_id["REQ-1"] = ["Pending", "Pending", "Pending"]
            sim_time = [0.0]

            def advance_clock(sec: float) -> None:
                sim_time[0] += sec

            runner1 = AssignmentBatchRunner(
                vcp_run1,
                state_store=RunStateStore(state_path),
                verification_date=VERIF_DATE,
                poll_interval_sec=60.0,
                poll_timeout_sec=120.0,
                sleep_fn=advance_clock,
                clock_fn=lambda: sim_time[0],
            )
            p1 = PatientInput(
                first_name="Jordan",
                last_name="Ellis",
                dob=date(1988, 6, 14),
                carrier="VSP",
                ssn_last4="5678",
            )
            res1 = runner1.run_batch([p1])[0]
            self.assertEqual(res1.status, "pending")
            self.assertIsNone(res1.appointment_note)
            self.assertEqual(len(vcp_run1.submitted_payloads), 1)

            # Run 2: reloads state.json -> ZERO new submissions, polls REQ-1 -> Completed!
            vcp_run2 = FakeVcpBackend()
            vcp_run2.status_schedule_by_id["REQ-1"] = ["Completed"]
            vcp_run2.plans_by_id["REQ-1"] = [
                PlanBenefit(
                    plan_name="VSP Choice",
                    member_id="5678",
                    exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
                    frame=FrameBenefit(allowance=70),
                    sv=SvBenefit(copay=50),
                    contacts=ContactsBenefit(allowance=105),
                    vcp_patient_dob=date(1988, 6, 14),
                )
            ]
            runner2 = AssignmentBatchRunner(
                vcp_run2,
                state_store=RunStateStore(state_path),
                verification_date=VERIF_DATE,
                poll_interval_sec=1.0,
                sleep_fn=lambda _: None,
            )
            p1_next = PatientInput(
                first_name="Jordan",
                last_name="Ellis",
                dob=date(1988, 6, 14),
                carrier="VSP",
                ssn_last4="5678",
            )
            res2 = runner2.run_batch([p1_next])[0]
            self.assertEqual(len(vcp_run2.submitted_payloads), 0)  # NOT re-submitted!
            self.assertEqual(res2.status, "eligible")

    def test_incomplete_missing_employer_and_mid_batch_session_expiry(self) -> None:
        """§1.2 PAUSE POINT 2 (never re-submits already pending search) + §2.3/§3.2 Incomplete status."""
        vcp = FakeVcpBackend()
        vcp.expire_on_submit_call = 1  # Expire right as 2nd patient submits
        vcp.status_schedule_by_id["REQ-1"] = ["Incomplete"]
        vcp.status_schedule_by_id["REQ-2"] = ["Completed"]
        vcp.plans_by_id["REQ-2"] = [
            PlanBenefit(
                plan_name="SPECTERA IM",
                member_id="222",
                auth_id="A2",
                exam=ExamBenefit(eligible=True, copay=10),
                frame=FrameBenefit(allowance=150),
                sv=SvBenefit(copay=10),
                contacts=ContactsBenefit(allowance=150),
                vcp_patient_dob=date(1990, 2, 2),
            )
        ]

        p1 = PatientInput(first_name="One", last_name="Vsp", dob=date(1990, 1, 1), carrier="VSP", ssn_last4="1111")
        p2 = PatientInput(first_name="Two", last_name="Spec", dob=date(1990, 2, 2), carrier="SPECTERA", member_id="222")

        runner = AssignmentBatchRunner(vcp, verification_date=VERIF_DATE, sleep_fn=lambda _: None)
        results = runner.run_batch([p1, p2])

        self.assertEqual(vcp.sign_in_calls, 2)  # Initial + 1 session-expiry re-login
        self.assertEqual(len(vcp.submitted_payloads), 2)  # p1 was NOT re-submitted!
        self.assertEqual(results[0].status, "incomplete_missing_employer")
        self.assertIn("missing_employer", results[0].flags)
        self.assertIsNone(results[0].appointment_note)
        self.assertEqual(results[1].status, "eligible")

    def test_eyefinity_fallback_triggers_only_for_vsp_without_date_and_searches_by_subscriber(self) -> None:
        """§2.6, §3.4, §3.5, §3.6: Eyefinity runs ONLY for VSP ineligible w/o date, never when dated."""
        vcp = FakeVcpBackend()
        eyefinity = FakeEyefinityBackend()
        eyefinity.result_to_return = EyefinityExamResult(
            found=True,
            exam_eligible=True,
            exam_copay=0,
            subscriber_name="Chen, Maria",
            subscriber_dob=date(1980, 5, 4),
        )

        # Patient 1: VSP not eligible in VCP with NO next_eligible date -> triggers Eyefinity!
        p_nodate = PatientInput(
            first_name="David",
            last_name="Chen",
            dob=date(1979, 9, 20),
            carrier="VSP",
            subscriber_first_name="Maria",
            subscriber_last_name="Chen",
            subscriber_dob=date(1980, 5, 4),
            subscriber_ssn_last4="4321",
        )
        # Patient 2: VSP not eligible in VCP WITH next_eligible date -> ALSO triggers Eyefinity under Dec 14 rule!
        p_dated = PatientInput(
            first_name="Sarah",
            last_name="Lee",
            dob=date(1986, 4, 10),
            carrier="VSP",
            ssn_last4="9876",
        )

        vcp.plans_by_id["REQ-1"] = [
            PlanBenefit(
                plan_name="VSP",
                member_id="4321",
                exam=ExamBenefit(eligible=False, copay=None, next_eligible=None),
                vcp_patient_dob=date(1979, 9, 20),
            )
        ]
        vcp.plans_by_id["REQ-2"] = [
            PlanBenefit(
                plan_name="VSP",
                member_id="9876",
                exam=ExamBenefit(eligible=False, copay=10, next_eligible=date(2027, 6, 1)),
                frame=FrameBenefit(allowance=70),
                vcp_patient_dob=date(1986, 4, 10),
            )
        ]

        runner = AssignmentBatchRunner(
            vcp,
            eyefinity_backend=eyefinity,
            verification_date=VERIF_DATE,
            sleep_fn=lambda _: None,
        )
        res_nodate, res_dated = runner.run_batch([p_nodate, p_dated])

        # Both VSP not-eligible cases run Eyefinity fallback (searching by subscriber!)
        self.assertEqual(len(eyefinity.requests), 2)
        self.assertEqual(eyefinity.requests[0].subscriber_first_name, "Maria")
        self.assertEqual(eyefinity.requests[0].subscriber_last_name, "Chen")

        self.assertEqual(res_nodate.status, "eligible")
        self.assertEqual(
            res_nodate.appointment_note,
            "12/01/26 VSP E0. VCP ineligible, but VSP site eligible. Primary Chen, Maria 5/4/80. ID 4321. -D",
        )

        self.assertEqual(res_dated.status, "eligible")
        self.assertEqual(res_dated.plans[0].verified_via, "Eyefinity")

    def test_ownership_precheck_reuses_newest_row_and_read_only_submitted_mode(self) -> None:
        """Ownership guard: reuse newest existing VCP row without double-submit; --read-only-submitted."""
        vcp = FakeVcpBackend()
        vcp.existing_submitted_rows = [
            SubmittedRequestSummary(
                submission_id="1001",
                status="Completed",
                patient_first_name="Jordan",
                patient_last_name="Ellis",
                carrier="VSP (TARGET OPTICAL)",
                raw_text="12/01/2026 08:00 AM | 12/01/2026 08:05 AM | Ellis, Jordan | VSP (TARGET OPTICAL) | 9669 | Completed",
            ),
            SubmittedRequestSummary(
                submission_id="1002",
                status="Completed",
                patient_first_name="Jordan",
                patient_last_name="Ellis",
                carrier="VSP (TARGET OPTICAL)",
                raw_text="12/01/2026 10:15 AM | 12/01/2026 10:20 AM | Ellis, Jordan | VSP (TARGET OPTICAL) | 9669 | Completed",
            ),
        ]
        vcp.plans_by_id["1002"] = [
            PlanBenefit(
                plan_name="VSP Choice",
                member_id="5678",
                exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
                frame=FrameBenefit(allowance=70),
                sv=SvBenefit(copay=50),
                contacts=ContactsBenefit(allowance=105),
                vcp_patient_dob=date(1988, 6, 14),
            )
        ]
        p_existing = PatientInput(
            first_name="Jordan",
            last_name="Ellis",
            dob=date(1988, 6, 14),
            carrier="VSP",
            ssn_last4="5678",
        )
        p_unsubmitted = PatientInput(
            first_name="Alex",
            last_name="Rivera",
            dob=date(1995, 11, 8),
            carrier="VSP",
        )

        # Read-only submitted mode attaches newest matching row (1002) and flags unsubmitted as needs_review
        runner_ro = AssignmentBatchRunner(
            vcp,
            verification_date=VERIF_DATE,
            allow_submit=False,
            sleep_fn=lambda _: None,
        )
        res_existing, res_unsub = runner_ro.run_batch([p_existing, p_unsubmitted])
        self.assertEqual(len(vcp.submitted_payloads), 0)
        self.assertEqual(res_existing.status, "eligible")
        self.assertEqual(res_existing.vcp_submission.submission_id, "1002")
        self.assertEqual(res_unsub.status, "needs_review")
        self.assertIn("not_submitted_in_vcp", res_unsub.flags)

        # Even with allow_submit=True, reuse_existing_submitted skips double-submitting existing patient
        runner_rw = AssignmentBatchRunner(
            vcp,
            verification_date=VERIF_DATE,
            allow_submit=True,
            reuse_existing_submitted=True,
            sleep_fn=lambda _: None,
        )
        res_rw = runner_rw.run_batch([p_existing])[0]
        self.assertEqual(len(vcp.submitted_payloads), 0)
        # Simulate "In Process" status label returned by live VCP
        self.assertEqual(AssignmentBatchRunner._normalize_request_status("In Process"), "Pending")
        vcp_inproc = FakeVcpBackend()
        vcp_inproc.status_schedule_by_id["REQ-1"] = ["In Process"]
        runner_ip = AssignmentBatchRunner(
            vcp_inproc,
            verification_date=VERIF_DATE,
            poll_interval_sec=0.0,
            poll_timeout_sec=0.0,
            max_poll_attempts=1,
            sleep_fn=lambda _: None,
        )
        res_ip = runner_ip.run_batch(
            [PatientInput(first_name="Alex", last_name="Rivera", dob=date(1995, 11, 8), carrier="MetLife", ssn_last4="5544")]
        )[0]
        self.assertEqual(res_ip.status, "pending")
        self.assertEqual(res_rw.status, "eligible")

    def test_multiword_last_name_and_placeholder_zeros_member_id_override(self) -> None:
        """Multi-word portal last name parses without last_name_mismatch; hunted_id overrides VCP 0000."""
        vcp = FakeVcpBackend()
        vcp.status_schedule_by_id["REQ-1"] = ["Completed"]
        # Simulate Showing results for ALEX RIVERA GOMEZ split naively into toks[:-1], toks[-1]
        vcp.plans_by_id["REQ-1"] = [
            PlanBenefit(
                plan_name="VSP Choice",
                member_id="0000",
                portal_first_name="ALEX RIVERA",
                portal_last_name="GOMEZ",
                exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
                frame=FrameBenefit(allowance=70),
                sv=SvBenefit(copay=50),
                contacts=ContactsBenefit(allowance=105),
                vcp_patient_dob=date(1986, 9, 30),
            )
        ]
        p = PatientInput(
            first_name="Alex",
            last_name="Rivera Gomez",
            dob=date(1986, 9, 30),
            carrier="VSP",
            ssn_last4="4321",
        )
        runner = AssignmentBatchRunner(vcp, verification_date=VERIF_DATE, sleep_fn=lambda _: None)
        res = runner.run_batch([p])[0]
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.flags, [])
        self.assertEqual(res.plans[0].member_id, "4321")
        self.assertEqual(res.notes_column_note, "ARG VSP 10.")

    def test_last_name_mismatch_proceeds_and_records_vcp_name(self) -> None:
        """Different VCP last name keeps extracting benefits, retains flag, and appends VCP name line."""
        vcp = FakeVcpBackend()
        vcp.status_schedule_by_id["REQ-1"] = ["Completed"]
        vcp.plans_by_id["REQ-1"] = [
            PlanBenefit(
                plan_name="VSP Choice",
                member_id="7788",
                portal_first_name="CASEY",
                portal_last_name="ALVAREZ",
                exam=ExamBenefit(eligible=True, copay=10, reimbursement=50),
                frame=FrameBenefit(allowance=70),
                sv=SvBenefit(copay=50),
                contacts=ContactsBenefit(allowance=105),
                vcp_patient_dob=date(1990, 4, 3),
            )
        ]
        p = PatientInput(
            first_name="Casey",
            last_name="Morgan",
            dob=date(1990, 4, 3),
            carrier="VSP",
            ssn_last4="7788",
        )
        runner = AssignmentBatchRunner(vcp, verification_date=VERIF_DATE, sleep_fn=lambda _: None)
        res = runner.run_batch([p])[0]
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.tab_status, "Approved")
        self.assertIn("last_name_mismatch", res.flags)
        assert res.appointment_note is not None
        self.assertIn("VCP name: Casey Alvarez.", res.appointment_note)

    def test_missing_submitted_row_resubmits_once_and_completes(self) -> None:
        """If a Pending request is missing from Submitted Request for 2 polls, re-submit once and extract."""
        vcp = FakeVcpBackend()
        orig_refresh = vcp.refresh_submitted_requests
        refresh_calls = 0

        def flaky_refresh() -> list[SubmittedRequestSummary]:
            nonlocal refresh_calls
            refresh_calls += 1
            if refresh_calls <= 2:
                return []  # Simulate submission never appearing on VCP Submitted Request
            return [
                r
                for r in orig_refresh()
                if r.submission_id == "REQ-2"
            ]

        vcp.refresh_submitted_requests = flaky_refresh  # type: ignore[method-assign]
        vcp.status_schedule_by_id["REQ-1"] = ["Pending"]
        vcp.status_schedule_by_id["REQ-2"] = ["Completed"]
        vcp.plans_by_id["REQ-2"] = [
            PlanBenefit(
                plan_name="SPECTERA 4R",
                member_id="900112233",
                auth_id="AUTH99",
                exam=ExamBenefit(eligible=True, copay=10),
                frame=FrameBenefit(allowance=130),
                vcp_patient_dob=date(1985, 7, 20),
            )
        ]
        p = PatientInput(
            first_name="Maya",
            last_name="Rao",
            dob=date(1985, 7, 20),
            carrier="SPECTERA",
            member_id="900112233",
        )
        runner = AssignmentBatchRunner(
            vcp,
            verification_date=VERIF_DATE,
            sleep_fn=lambda _: None,
            max_poll_attempts=5,
        )
        res = runner.run_batch([p])[0]
        self.assertEqual(len(vcp.submitted_payloads), 2)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.notes_column_note, "MR SPECTERA 4R 10.")

    def test_sync_member_not_found_on_submit_resolves_without_polling(self) -> None:
        """Synchronous VCP 'No Member found' resolves immediately to not_found with Tried ID and EM gate."""
        vcp = FakeVcpBackend()
        submit_called = False
        poll_after_submit = False

        def raise_not_found(_payload: VcpSubmissionPayload) -> VcpSubmissionInfo:
            nonlocal submit_called
            submit_called = True
            raise VcpMemberNotFoundError(
                "No Member found matching this criteria. Please check the information entered."
            )

        def track_refresh() -> list[SubmittedRequestSummary]:
            nonlocal poll_after_submit
            if submit_called:
                poll_after_submit = True
            return []

        vcp.submit_search = raise_not_found  # type: ignore[method-assign]
        vcp.refresh_submitted_requests = track_refresh  # type: ignore[method-assign]
        p = PatientInput(
            first_name="Kiran",
            last_name="Mehta",
            dob=date(1982, 4, 10),
            carrier="SPECTERA",
            member_id="123456789012",
        )
        runner = AssignmentBatchRunner(vcp, verification_date=VERIF_DATE, sleep_fn=lambda _: None)
        res = runner.run_batch([p])[0]
        self.assertTrue(submit_called)
        self.assertFalse(poll_after_submit)
        self.assertEqual(res.status, "not_found")
        self.assertIn("eyemed_check_before_text", res.flags)
        assert res.appointment_note is not None
        self.assertIn("Tried ID = 123456789012.", res.appointment_note)

    def test_vsp_missing_id_falls_back_to_0000_and_tracks_flag(self) -> None:
        """VSP patient with no member_id/ssn_last4 submits 0000 and tags vsp_fallback_0000 for tracking."""
        vcp = FakeVcpBackend()
        vcp.status_schedule_by_id["REQ-1"] = ["Completed"]
        vcp.plans_by_id["REQ-1"] = [
            PlanBenefit(
                plan_name="VSP Choice",
                member_id="0000",
                exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
                frame=FrameBenefit(allowance=70),
                sv=SvBenefit(copay=50),
                contacts=ContactsBenefit(allowance=105),
                vcp_patient_dob=date(1991, 8, 22),
            )
        ]
        p = PatientInput(
            first_name="Nolan",
            last_name="Brooks",
            dob=date(1991, 8, 22),
            carrier="VSP",
        )
        runner = AssignmentBatchRunner(vcp, verification_date=VERIF_DATE, sleep_fn=lambda _: None)
        res = runner.run_batch([p])[0]
        self.assertEqual(len(vcp.submitted_payloads), 1)
        self.assertEqual(vcp.submitted_payloads[0].member_id_or_last4, "0000")
        self.assertEqual(vcp.submitted_payloads[0].id_source_field, "vsp_fallback_0000")
        self.assertIn("vsp_fallback_0000", res.flags)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.tab_status, "Approved")

    def test_metlife_substitutes_vsp_and_versant_down_flags_needs_review(self) -> None:
        """§1.3, §3.10, §3.16: MetLife with no plan uses VSP; Davis/Superior Versant outage -> needs_review."""
        vcp = FakeVcpBackend()
        vcp.metlife_no_matching_plan = True
        vcp.versant_down = True
        vcp.plans_by_id["REQ-1"] = [
            PlanBenefit(
                plan_name="VSP Choice",
                member_id="5544",
                exam=ExamBenefit(eligible=True, copay=10, reimbursement=45),
                frame=FrameBenefit(allowance=70),
                sv=SvBenefit(copay=50),
                contacts=ContactsBenefit(allowance=105),
                vcp_patient_dob=date(1985, 5, 5),
            )
        ]

        p_met = PatientInput(
            first_name="Nina",
            last_name="Shah",
            dob=date(1985, 5, 5),
            carrier="MetLife",
            ssn_last4="5544",
        )
        p_davis = PatientInput(
            first_name="Omar",
            last_name="Ali",
            dob=date(1982, 9, 9),
            carrier="Davis Vision",
            member_id="112233",
        )

        runner = AssignmentBatchRunner(vcp, verification_date=VERIF_DATE, sleep_fn=lambda _: None)
        r_met, r_davis = runner.run_batch([p_met, p_davis])

        self.assertEqual(r_met.status, "eligible")
        self.assertEqual(r_met.carrier, "VSP")
        self.assertIn("metlife_substituted_vsp", r_met.flags)

        self.assertEqual(r_davis.status, "needs_review")
        self.assertIn("versant_down", r_davis.flags)
        self.assertIsNone(r_davis.appointment_note)

    def test_wrong_store_stops_immediately_and_vcp_login_failure_never_touches_eyefinity(self) -> None:
        """§0, §1.1, §1.2, §3.19: Wrong store stops immediately; VCP login failing twice never reroutes."""
        vcp_wrong = FakeVcpBackend()
        vcp_wrong.wrong_store = True
        ef = FakeEyefinityBackend()
        p = PatientInput(first_name="Jordan", last_name="Ellis", dob=date(1988, 6, 14), carrier="VSP", ssn_last4="5678")

        runner_wrong = AssignmentBatchRunner(vcp_wrong, eyefinity_backend=ef, verification_date=VERIF_DATE)
        with self.assertRaises(WrongStoreLocationError):
            runner_wrong.run_batch([p])
        self.assertEqual(vcp_wrong.sign_in_calls, 1)
        self.assertEqual(ef.sign_in_calls, 0)

        vcp_fail = FakeVcpBackend()
        vcp_fail.fail_sign_in_times = 2
        runner_fail = AssignmentBatchRunner(vcp_fail, eyefinity_backend=ef, verification_date=VERIF_DATE)
        with self.assertRaises(SignInFailedError):
            runner_fail.run_batch([p])
        self.assertEqual(vcp_fail.sign_in_calls, 2)
        self.assertEqual(ef.sign_in_calls, 0)  # NEVER rerouted to Eyefinity!


class TestPlaywrightMockPortalsEndToEnd(unittest.TestCase):
    def test_unconfirmed_live_selectors_blocked_by_default(self) -> None:
        backend = PlaywrightVcpBackend(page=None, selectors=VcpSelectors(confirmed_on_live_run=False))
        with self.assertRaises(UnconfirmedSelectorsError):
            backend.ensure_signed_in()

    def test_playwright_vcp_async_polling_and_eyefinity_fallback_dom(self) -> None:
        """End-to-end Playwright test against realistic local mock VCP & Eyefinity portals."""
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        mock_vcp_html = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Mock Luxottica VCP</title></head>
<body>
  <div id="login-view">
    <form action="/login">
      <input name="luxId" />
      <input type="password" name="password" />
      <input name="storeId" />
      <button type="button" id="do-login" onclick="finishLogin()">Sign In</button>
    </form>
  </div>

  <div id="app-view" style="display:none;">
    <header id="store-hdr">TARGET OPTICAL - 9669</header>
    <nav>
      <button id="nav-new" onclick="openNewForm()">New Eligibility Request</button>
      <button id="nav-submitted" onclick="openSubmittedRequests()">Submitted Requests</button>
    </nav>

    <section id="new-form" style="display:none;">
      <select id="carrier">
        <option value="">--Select--</option>
        <option>VSP (TARGET OPTICAL)</option>
        <option>UNITED HEALTH CARE (SPECTERA)</option>
        <option>Superior Vision</option>
      </select>
      <input id="p-fn" />
      <input id="p-ln" />
      <input id="p-dob" />
      <input id="mem-id" />
      <input id="ssn4" />
      <input type="checkbox" id="is-dep" />
      <input id="s-fn" />
      <input id="s-ln" />
      <input id="s-dob" />
      <input id="employer" />
      <input id="span-start" />
      <input id="span-end" />
      <button id="submit-btn" onclick="submitReq()">Submit</button>
      <div id="confirm-id"></div>
    </section>

    <section id="submitted-view" style="display:none;">
      <table id="sub-table"><tbody id="sub-tbody"></tbody></table>
    </section>

    <section id="detail-view" style="display:none;">
      <div id="d-plan"></div>
      <div id="d-mid"></div>
      <div id="d-auth"></div>
      <div id="d-pfn"></div>
      <div id="d-pln"></div>
      <div id="d-pdob"></div>
      <div id="d-sub"></div>
      <div id="d-subdob"></div>
      <div id="d-exam-elig"></div>
      <div id="d-exam-copay"></div>
      <div id="d-exam-reimb"></div>
      <div id="d-frame"></div>
      <div id="d-sv"></div>
      <div id="d-cls"></div>
      <button id="back-sub" onclick="openSubmittedRequests()">Back</button>
    </section>
  </div>

  <script>
    window.__requests = [];
    window.__submittedClicks = 0;

    function finishLogin() {
      document.getElementById('login-view').style.display = 'none';
      document.getElementById('app-view').style.display = 'block';
    }
    function openNewForm() {
      document.getElementById('new-form').style.display = 'block';
      document.getElementById('submitted-view').style.display = 'none';
      document.getElementById('detail-view').style.display = 'none';
    }
    function submitReq() {
      const id = 'VCP-' + (window.__requests.length + 1);
      window.__requests.push({
        id,
        carrier: document.getElementById('carrier').value,
        fn: document.getElementById('p-fn').value,
        ln: document.getElementById('p-ln').value,
        dob: document.getElementById('p-dob').value,
        mid: document.getElementById('mem-id').value || document.getElementById('ssn4').value,
        employer: document.getElementById('employer').value,
        spanStart: document.getElementById('span-start').value,
        spanEnd: document.getElementById('span-end').value
      });
      document.getElementById('confirm-id').innerText = id;
    }
    // §2.4 item 3: Status ONLY updates when Submitted Requests is clicked again!
    window.__pollClicks = 0;
    function openSubmittedRequests() {
      window.__submittedClicks += 1;
      if (window.__requests.length > 0) {
        window.__pollClicks += 1;
      }
      document.getElementById('new-form').style.display = 'none';
      document.getElementById('detail-view').style.display = 'none';
      document.getElementById('submitted-view').style.display = 'block';
      const tbody = document.getElementById('sub-tbody');
      tbody.innerHTML = '';
      for (const r of window.__requests) {
        const st = window.__pollClicks >= 2 ? 'Completed' : 'Pending';
        tbody.innerHTML += `
          <tr class="sub-row">
            <td class="sid">${r.id}</td>
            <td class="fn">${r.fn}</td>
            <td class="ln">${r.ln}</td>
            <td class="car">${r.carrier}</td>
            <td class="st">${st}</td>
            <td><button class="open-det" onclick="openDetail('${r.id}')">Open</button></td>
          </tr>`;
      }
    }
    function openDetail(id) {
      document.getElementById('submitted-view').style.display = 'none';
      document.getElementById('detail-view').style.display = 'block';
      const r = window.__requests.find(x => x.id === id);
      if (r.ln === 'Nair') {
        document.getElementById('d-plan').innerText = 'SPECTERA IM';
        document.getElementById('d-mid').innerText = '987654321';
        document.getElementById('d-auth').innerText = '123456789';
        document.getElementById('d-pfn').innerText = 'PRIYA';
        document.getElementById('d-pln').innerText = 'NAIR';
        document.getElementById('d-pdob').innerText = '03/15/1992';
        document.getElementById('d-sub').innerText = 'Priya Nair (self)';
        document.getElementById('d-subdob').innerText = '03/15/1992';
        document.getElementById('d-exam-elig').innerText = 'Yes';
        document.getElementById('d-exam-copay').innerText = '$10';
        document.getElementById('d-exam-reimb').innerText = '';
        document.getElementById('d-frame').innerText = '$200';
        document.getElementById('d-sv').innerText = '$20';
        document.getElementById('d-cls').innerText = '$150';
      } else {
        // David Chen: VCP says Not Eligible with NO next eligible date -> triggers Eyefinity fallback!
        document.getElementById('d-plan').innerText = 'VSP Choice';
        document.getElementById('d-mid').innerText = '4321';
        document.getElementById('d-auth').innerText = '';
        document.getElementById('d-pfn').innerText = 'DAVID';
        document.getElementById('d-pln').innerText = 'CHEN';
        document.getElementById('d-pdob').innerText = '09/20/1979';
        document.getElementById('d-sub').innerText = 'Maria Chen';
        document.getElementById('d-subdob').innerText = '05/04/1980';
        document.getElementById('d-exam-elig').innerText = 'No';
        document.getElementById('d-exam-copay').innerText = '';
        document.getElementById('d-exam-reimb').innerText = '';
        document.getElementById('d-frame').innerText = '';
        document.getElementById('d-sv').innerText = '';
        document.getElementById('d-cls').innerText = '';
      }
    }
  </script>
</body>
</html>
"""

        mock_eyefinity_html = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Mock Eyefinity</title></head>
<body>
  <section id="search-box">
    <input id="ef-sub-fn" />
    <input id="ef-sub-ln" />
    <input id="ef-sub-dob" />
    <input id="ef-ssn4" />
    <input id="ef-dos" />
    <button id="ef-search" onclick="doEfSearch()">Search</button>
  </section>
  <div id="ef-no-res" style="display:none;">No member found</div>
  <table><tbody id="ef-rows"></tbody></table>
  <section id="ef-detail" style="display:none;">
    <div id="ef-exam-elig">Eligible</div>
    <div id="ef-exam-copay">$0</div>
    <!-- In-network figures that MUST NEVER be used (§2.6 item 4) -->
    <div id="ef-innet-frame">$220 In-Network Frame</div>
    <div id="ef-innet-cls">$160 In-Network Contacts</div>
  </section>
  <script>
    function doEfSearch() {
      const fn = document.getElementById('ef-sub-fn').value.trim().toLowerCase();
      const ln = document.getElementById('ef-sub-ln').value.trim().toLowerCase();
      const tbody = document.getElementById('ef-rows');
      tbody.innerHTML = '';
      // §2.6 item 3: ONLY succeeds when searched by primary subscriber Maria Chen (NOT David Chen!)
      if (fn === 'maria' && ln === 'chen') {
        tbody.innerHTML = `
          <tr class="m-row">
            <td class="m-fn">MARIA</td><td class="m-ln">CHEN</td><td class="m-dob">05/04/1980</td>
            <td><button class="m-open" onclick="showEfDetail()">Select</button></td>
          </tr>
          <tr class="m-row">
            <td class="m-fn">DAVID</td><td class="m-ln">CHEN</td><td class="m-dob">09/20/1979</td>
            <td><button class="m-open" onclick="showEfDetail()">Select</button></td>
          </tr>`;
      } else {
        document.getElementById('ef-no-res').style.display = 'block';
      }
    }
    function showEfDetail() {
      document.getElementById('ef-detail').style.display = 'block';
    }
  </script>
</body>
</html>
"""

        with tempfile.TemporaryDirectory() as tmpdir:
            vcp_html_path = Path(tmpdir) / "mock_vcp.html"
            ef_html_path = Path(tmpdir) / "mock_eyefinity.html"
            vcp_html_path.write_text(mock_vcp_html, encoding="utf-8")
            ef_html_path.write_text(mock_eyefinity_html, encoding="utf-8")

            vcp_sel = VcpSelectors(
                start_url=vcp_html_path.as_uri(),
                confirmed_on_live_run=True,
                store_header_selector="#store-hdr",
                new_request_nav_selector="#nav-new",
                submitted_requests_nav_selector="#nav-submitted",
                carrier_select_selector="#carrier",
                patient_first_name_selector="#p-fn",
                patient_last_name_selector="#p-ln",
                patient_dob_selector="#p-dob",
                member_id_selector="#mem-id",
                ssn_last4_selector="#ssn4",
                is_dependent_selector="#is-dep",
                subscriber_first_name_selector="#s-fn",
                subscriber_last_name_selector="#s-ln",
                subscriber_dob_selector="#s-dob",
                subscriber_employer_selector="#employer",
                date_span_start_selector="#span-start",
                date_span_end_selector="#span-end",
                submit_request_selector="#submit-btn",
                submission_confirmation_id_selector="#confirm-id",
                submitted_table_selector="#sub-table",
                submitted_row_selector="tr.sub-row",
                row_submission_id_selector=".sid",
                row_patient_first_selector=".fn",
                row_patient_last_selector=".ln",
                row_carrier_selector=".car",
                row_status_selector=".st",
                row_open_detail_selector=".open-det",
                detail_container_selector="#detail-view",
                detail_plan_name_selector="#d-plan",
                detail_member_id_selector="#d-mid",
                detail_auth_id_selector="#d-auth",
                detail_patient_first_name_selector="#d-pfn",
                detail_patient_last_name_selector="#d-pln",
                detail_patient_dob_selector="#d-pdob",
                detail_subscriber_name_selector="#d-sub",
                detail_subscriber_dob_selector="#d-subdob",
                detail_exam_eligible_selector="#d-exam-elig",
                detail_exam_copay_selector="#d-exam-copay",
                detail_exam_reimbursement_selector="#d-exam-reimb",
                detail_frame_allowance_selector="#d-frame",
                detail_sv_copay_selector="#d-sv",
                detail_contacts_allowance_selector="#d-cls",
                back_to_submitted_selector="#back-sub",
            )

            ef_sel = EyefinitySelectors(
                start_url=ef_html_path.as_uri(),
                member_search_url=ef_html_path.as_uri(),
                confirmed_on_live_run=True,
                subscriber_first_name_selector="#ef-sub-fn",
                subscriber_last_name_selector="#ef-sub-ln",
                subscriber_dob_selector="#ef-sub-dob",
                subscriber_ssn_last4_selector="#ef-ssn4",
                dos_selector="#ef-dos",
                search_submit_selector="#ef-search",
                no_results_selector="#ef-no-res",
                member_row_selector="tr.m-row",
                member_row_first_name_selector=".m-fn",
                member_row_last_name_selector=".m-ln",
                member_row_dob_selector=".m-dob",
                member_row_open_selector=".m-open",
                exam_eligible_selector="#ef-exam-elig",
                exam_copay_selector="#ef-exam-copay",
            )

            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    vcp_page = browser.new_page()
                    ef_page = browser.new_page()

                    def simulated_vcp_login(_msg: str) -> None:
                        vcp_page.locator("#do-login").click()

                    vcp_backend = PlaywrightVcpBackend(
                        vcp_page,
                        selectors=vcp_sel,
                        expected_store_header="TARGET OPTICAL - 9669",
                        pause_prompt_fn=simulated_vcp_login,
                    )
                    ef_backend = PlaywrightEyefinityBackend(
                        ef_page,
                        selectors=ef_sel,
                        pause_prompt_fn=lambda _: None,
                    )
                    logger = RunLogger()
                    runner = AssignmentBatchRunner(
                        vcp_backend,
                        eyefinity_backend=ef_backend,
                        logger=logger,
                        verification_date=VERIF_DATE,
                        poll_interval_sec=0.01,
                        poll_timeout_sec=5.0,
                    )

                    # Put Spectera FIRST in input list to also prove Playwright submits VSP FIRST!
                    p_spec = PatientInput(
                        first_name="Priya",
                        last_name="Nair",
                        dob=date(1992, 3, 15),
                        carrier="SPECTERA",
                        appointment_date=VERIF_DATE,
                        member_id="987654321",
                    )
                    p_vsp_dep = PatientInput(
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

                    with patch("assignment_verifier.runner.datetime", _FixedDec1Datetime):
                        results = runner.run_batch([p_spec, p_vsp_dep])
                    submitted_order = vcp_page.evaluate("window.__requests.map(r => r.ln)")
                    submitted_clicks = vcp_page.evaluate("window.__submittedClicks")
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            # VSP (Chen) was submitted BEFORE Spectera (Nair)
            self.assertEqual(submitted_order, ["Chen", "Nair"])
            self.assertGreaterEqual(submitted_clicks, 2)

            # Results preserve input order [Nair, Chen] and match §4.4 Examples 2 & 3 verbatim!
            self.assertEqual(
                results[0].appointment_note,
                "12/01/26 SPECTERA IM E10. F200. SV20. CLS150. ID 987654321. Auth 123456789. -D",
            )
            self.assertEqual(results[0].notes_column_note, "PN SPECTERA IM 10.")
            self.assertEqual(
                results[1].appointment_note,
                "12/01/26 VSP E0. VCP ineligible, but VSP site eligible. Primary Chen, Maria 5/4/80. ID 4321. -D",
            )
            self.assertEqual(results[1].notes_column_note, "DC VSP 0.")

    def test_playwright_confirmed_live_vcp_dom_end_to_end(self) -> None:
        """Test default live VcpSelectors() against a local HTML mock matching the confirmed VCP DOM."""
        from dataclasses import replace
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
        from assignment_verifier.selectors import DEFAULT_VCP_SELECTORS

        live_vcp_mock = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Mock Live VCP</title></head>
<body>
  <div id="login-view">
    <form action="/login">
      <input name="luxId" />
      <input type="password" name="password" />
      <input name="storeId" />
      <button type="button" id="do-login" onclick="finishLogin()">Sign In</button>
    </form>
  </div>

  <div id="app-view" style="display:none;">
    <header>TARGET OPTICAL - 9669</header>
    <nav>
      <a href="/luxvisioncare/membersearch.emvc" onclick="event.preventDefault(); showSearch();">Home</a>
      <a href="/luxvisioncare/submittedrequest.emvc" onclick="event.preventDefault(); showSubmitted();">Submitted Request</a>
    </nav>

    <section id="search-view">
      <select id="carrierCombo" name="carrierCombo">
        <option value="select">--Select--</option>
        <option value="VSP|AP">VSP (TARGET OPTICAL)</option>
      </select>
      <input id="memberFirstName" name="customerFirstName" />
      <input id="memberLastName" name="customerLastName" />
      <input id="memberDob" name="customerDob" />
      <input id="memberId" name="memberId" />
      <input id="lastSsn" name="customerSSN" />
      <input type="radio" id="sameascustomeryes" name="tempSubscriberSameAsCustomer" />
      <input type="radio" id="sameascustomerno" name="tempSubscriberSameAsCustomer" />
      <input id="SLastName" name="subscriberLastName" />
      <input id="SFirsttName" name="subscriberFirstName" />
      <input id="SDateOfBirth" name="subscriberDob" />
      <input id="SLastSsn" name="subscriberSSN" />
      <input id="Employer" name="subscriberEmployer" />
      <input type="submit" id="submitRequest" value="Submit" onclick="event.preventDefault(); submitReq();" />
    </section>

    <section id="submitted-view" style="display:none;">
      <input id="datepickerfrom" name="requestFromDate" />
      <input id="datepickerto" name="requestToDate" />
      <input type="button" id="MainContentbtnSearch" value="Search" />
      <table id="submittedRequest">
        <thead><tr><th>Request</th><th>Response</th><th>Patient Name</th><th>Carrier</th><th>Store</th><th>Status</th></tr></thead>
        <tbody id="sub-tbody"></tbody>
      </table>
    </section>

    <section id="benefitDetailsModel" style="display:none;">
      <div class="benefit_det_container">
        <div><label class="bold">Subscriber:</label><label>Jordan Ellis</label></div>
        <div><label class="bold">Subscriber Date of Birth:</label><label class="bold">06/14/1988</label></div>
        <div><label class="bold">Subscriber Last # of SSN:</label><label>5678</label></div>
        <div><label class="bold">Date of Birth:</label><label class="bold">06/14/1988</label></div>
      </div>
      <table>
        <tbody>
          <tr>
            <td><label class="bold">Contacts:</label></td>
            <td><label class="bold">Plan Id:</label><label>11</label></td>
            <td><label class="bold">Plan Name:</label><label id="planName">VSP CONTACT $105 ALLOW PLAN TARGET</label></td>
            <td><label class="bold">Authorization ID:</label><label>99887766</label></td>
            <td><label class="bold">Independent Plan Id:</label><label id="providerPlanID">22</label></td>
          </tr>
          <tr>
            <td><label class="bold">Material:</label></td>
            <td></td>
            <td><label class="bold">Plan Name:</label><label id="planName">VSP $70 FRAME $50 LENS ALLOW TARGET</label></td>
            <td></td><td></td>
          </tr>
          <tr>
            <td><label class="bold">Exam:</label></td>
            <td></td>
            <td><label class="bold">Plan Name:</label><label id="planName">VSP EXAM $45 ALLOW $10 CPY TARGET</label></td>
            <td></td><td></td>
          </tr>
        </tbody>
      </table>
      <table id="eligibility">
        <thead><tr><th>Service</th><th>Member is Eligible?</th><th>Remaining Allowance</th></tr></thead>
        <tbody>
          <tr><td>Exam</td><td>Yes</td><td>$45</td></tr>
          <tr><td>Lenses</td><td>Yes</td><td></td></tr>
          <tr><td>Frames</td><td>Yes</td><td>$70</td></tr>
          <tr><td>Contact Lenses</td><td>Yes</td><td>$105</td></tr>
          <tr><td>Contact Lens Fit &amp; Follow-up</td><td>Yes</td><td></td></tr>
        </tbody>
      </table>
      <table id="memberBenefitsDisplayTable">
        <tbody>
          <tr><td>Exam</td><td>Copay $10 and $45 Allowance</td></tr>
          <tr><td>Frame</td><td>$70 Allowance</td></tr>
          <tr><td>Contact Lens</td><td>$105 Allowance</td></tr>
        </tbody>
      </table>
      <table id="benefitDetails">
        <tbody>
          <tr id="category-0LoadText" style="display:none;"><td>Retrieving lens pricing please wait</td></tr>
          <tr id="category-0Row"><td>Single Vision</td><td class="retail">$120</td><td class="member-pays">$50</td></tr>
        </tbody>
      </table>
      <input type="submit" id="close" value="Close" onclick="event.preventDefault(); showSubmitted();" />
    </section>
  </div>

  <script>
    window.__reqs = [];
    function finishLogin() {
      document.getElementById('login-view').style.display = 'none';
      document.getElementById('app-view').style.display = 'block';
    }
    function showSearch() {
      document.getElementById('search-view').style.display = 'block';
      document.getElementById('submitted-view').style.display = 'none';
      document.getElementById('benefitDetailsModel').style.display = 'none';
    }
    function submitReq() {
      window.__reqs.push({
        fn: document.getElementById('memberFirstName').value,
        ln: document.getElementById('memberLastName').value,
        carrier: document.getElementById('carrierCombo').value
      });
    }
    function showSubmitted() {
      document.getElementById('search-view').style.display = 'none';
      document.getElementById('benefitDetailsModel').style.display = 'none';
      document.getElementById('submitted-view').style.display = 'block';
      const tbody = document.getElementById('sub-tbody');
      tbody.innerHTML = '';
      window.__reqs.forEach((r, idx) => {
        tbody.innerHTML += `
          <tr>
            <td class="sorting_1">12/01/2026 09:00 AM</td>
            <td>12/01/2026 09:05 AM</td>
            <td>${r.ln}, ${r.fn}</td>
            <td>VSP (TARGET OPTICAL)</td>
            <td>9669</td>
            <td><a href="#det" onclick="event.preventDefault(); showDetail();">Completed</a></td>
          </tr>`;
      });
    }
    function showDetail() {
      document.getElementById('submitted-view').style.display = 'none';
      document.getElementById('benefitDetailsModel').style.display = 'block';
    }
  </script>
</body>
</html>
"""
        self.assertTrue(DEFAULT_VCP_SELECTORS.confirmed_on_live_run)
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "live_vcp_mock.html"
            html_path.write_text(live_vcp_mock, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())

            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    backend = PlaywrightVcpBackend(
                        page,
                        selectors=sel,
                        pause_prompt_fn=lambda _: page.locator("#do-login").click(),
                    )
                    runner = AssignmentBatchRunner(
                        backend,
                        verification_date=VERIF_DATE,
                        poll_interval_sec=0.01,
                    )
                    p = PatientInput(
                        first_name="Jordan",
                        last_name="Ellis",
                        dob=date(1988, 6, 14),
                        carrier="VSP",
                        appointment_date=VERIF_DATE,
                        ssn_last4="5678",
                    )
                    with patch("assignment_verifier.runner.datetime", _FixedDec1Datetime):
                        res = runner.run_batch([p])[0]
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(res.status, "eligible")
            self.assertEqual(res.tab_status, "Approved")
            self.assertEqual(
                res.appointment_note,
                "12/01/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D",
            )
            self.assertEqual(res.notes_column_note, "JE VSP 10.")
            self.assertEqual(
                res.filing_line,
                "Jordan Ellis | DOS 12/01/26 | VSP CONTACT $105 ALLOW PLAN TARGET | ID 5678 | Auth 1 | DOB 06/14/1988",
            )
            self.assertEqual(res.plans[0].auth_id, "99887766")

    def test_playwright_spectera_plain_header_and_not_found_footer_dom(self) -> None:
        """Live VCP quirks: plain-text headerFields, Contact Lens Fit non-leak, blank SV, and Member Not Found footer."""
        from dataclasses import replace
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
        from assignment_verifier.selectors import DEFAULT_VCP_SELECTORS

        html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Mock Spectera + Not Found</title></head>
<body>
  <header>TARGET OPTICAL - 9669</header>
  <table id="submittedRequest">
    <thead><tr><th>Req</th><th>Resp</th><th>Patient</th><th>Carrier</th><th>Store</th><th>Status</th></tr></thead>
    <tbody>
      <tr>
        <td class="sorting_1">12/01/2026 09:00 AM</td><td>12/01/2026 09:05 AM</td>
        <td>Patel, Asha</td><td>UNITED HEALTH CARE (SPECTERA)</td><td>9669</td>
        <td><a href="#sp" onclick="event.preventDefault(); showSpec();">Completed</a></td>
      </tr>
      <tr>
        <td class="sorting_1">12/01/2026 09:10 AM</td><td>12/01/2026 09:12 AM</td>
        <td>Stone, Alex</td><td>VSP (TARGET OPTICAL)</td><td>9669</td>
        <td><a href="#nf" onclick="event.preventDefault(); showNf();">Completed</a></td>
      </tr>
    </tbody>
  </table>
  <section id="benefitDetailsModel" style="display:none;"></section>
  <script>
    function showSpec() {
      document.getElementById('benefitDetailsModel').style.display = 'block';
      document.getElementById('benefitDetailsModel').innerHTML = `
        <div class="benefit_det_container">
          Subscriber: PATEL ASHA &nbsp;&nbsp; Subscriber Date of Birth: 04/12/1990
          Showing results for ASHA PATEL Date of Birth: 04/12/1990
        </div>
        <table><tr>
          <td><label class="bold">Plan Name:</label><label id="planName">SPECTERA E1</label>
              Authorization ID: AUTH-SP-77  Insurance Id: N/A</td>
        </tr></table>
        <table id="eligibility">
          <thead><tr><th>Service</th><th>Member is Eligible?</th><th>Remaining Allowance</th></tr></thead>
          <tbody>
            <tr><td>Exam</td><td>Yes</td><td></td></tr>
            <tr><td>Lenses</td><td>Yes</td><td></td></tr>
            <tr><td>Frames</td><td>Yes</td><td>$150</td></tr>
            <tr><td>Contact Lens Fit &amp; Follow-up</td><td>Yes</td><td></td></tr>
          </tbody>
        </table>
        <table id="memberBenefitsDisplayTable">
          <tbody>
            <tr><td>Exam</td><td>Copay $10</td></tr>
            <tr><td>Frame</td><td>$150 Allowance</td></tr>
          </tbody>
        </table>
        <table id="benefitDetails"><tbody><tr id="category-0Row"><td>Single Vision</td><td class="member-pays"></td></tr></tbody></table>
      `;
    }
    function showNf() {
      document.getElementById('benefitDetailsModel').style.display = 'block';
      document.getElementById('benefitDetailsModel').innerHTML = `
        <div id="MainContent_tableDetailFooter">Member was not found using information provided.</div>
      `;
    }
  </script>
</body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "spec_nf.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    page.goto(html_path.as_uri(), wait_until="domcontentloaded")
                    backend = PlaywrightVcpBackend(page, selectors=sel, pause_prompt_fn=lambda _: None)

                    spec_plans = backend.extract_completed_detail(
                        VcpSubmissionInfo(submission_id="", patient_first_name="Asha", patient_last_name="Patel"),
                        classify_carrier("SPECTERA"),
                    )
                    nf_plans = backend.extract_completed_detail(
                        VcpSubmissionInfo(submission_id="", patient_first_name="Alex", patient_last_name="Stone"),
                        classify_carrier("VSP"),
                    )
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(len(spec_plans), 1)
            self.assertEqual(spec_plans[0].plan_name, "SPECTERA E1")
            self.assertEqual(spec_plans[0].auth_id, "AUTH-SP-77")
            self.assertEqual(spec_plans[0].vcp_patient_dob, date(1990, 4, 12))
            self.assertEqual(spec_plans[0].subscriber_dob, date(1990, 4, 12))
            self.assertEqual(spec_plans[0].exam.copay, 10)
            self.assertEqual(spec_plans[0].frame.allowance, 150)
            self.assertIsNone(spec_plans[0].sv)
            self.assertIsNone(spec_plans[0].contacts)
            self.assertEqual(nf_plans, [])

    def test_playwright_eyefinity_disabled_search_button_returns_not_found(self) -> None:
        """If #member-search-search-button stays disabled, return found=False without hanging 30s."""
        from dataclasses import replace
        from playwright.sync_api import sync_playwright
        from assignment_verifier.selectors import DEFAULT_EYEFINITY_SELECTORS

        html = """<!doctype html><html><body>
  <input id="member-search-first-name" type="text">
  <input id="member-search-last-name" type="text">
  <input id="member-search-dob" type="text">
  <input id="member-search-full-id" type="text">
  <input id="member-search-last-four" type="text">
  <input id="member-search-dos" type="text">
  <button id="member-search-search-button" type="submit" disabled>Search</button>
</body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "ef_disabled.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(
                DEFAULT_EYEFINITY_SELECTORS,
                confirmed_on_live_run=True,
                member_search_url=html_path.as_uri(),
            )
            req = EyefinitySearchRequest(
                subscriber_first_name="Jordan",
                subscriber_last_name="Ellis",
                subscriber_dob=date(1988, 6, 14),
                subscriber_ssn_last4=None,
                subscriber_member_id="0000",
                patient_first_name="Jordan",
                patient_last_name="Ellis",
                patient_dob=date(1988, 6, 14),
                dos=date(2026, 12, 30),
            )
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                try:
                    backend = PlaywrightEyefinityBackend(page, selectors=sel)
                    ef_res = backend.lookup_exam_by_subscriber(req)
                finally:
                    browser.close()
        self.assertFalse(ef_res.found)

    def test_vcp_carrier_combo_missing_and_unlisted_option_fail_fast(self) -> None:
        """Missing #carrierCombo raises SessionExpiredError; unlisted option raises PortalParseError (no 30s hang)."""
        from dataclasses import replace
        from playwright.sync_api import sync_playwright
        from assignment_verifier.runner import PortalParseError, SessionExpiredError, VcpSubmissionPayload
        from assignment_verifier.selectors import DEFAULT_VCP_SELECTORS

        payload = VcpSubmissionPayload(
            canonical_carrier="VSP",
            vcp_carrier_option="VSP",
            subscriber_first_name="Jordan",
            subscriber_last_name="Ellis",
            subscriber_dob=date(1988, 6, 14),
            patient_first_name="Jordan",
            patient_last_name="Ellis",
            patient_dob=date(1988, 6, 14),
            is_dependent=False,
            member_id_or_last4="1234",
            id_source_field="member_id",
            span_start=date(2026, 12, 30),
            span_end=date(2026, 12, 30),
            subscriber_employer="work",
        )
        sel = replace(DEFAULT_VCP_SELECTORS, new_request_nav_selector="")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                backend = PlaywrightVcpBackend(page, selectors=sel, settle_timeout_ms=300)
                # 1. Missing #carrierCombo -> SessionExpiredError
                page.set_content("<!doctype html><html><body><div>No search form</div></body></html>")
                with self.assertRaises(SessionExpiredError):
                    backend.submit_search(payload)

                # 2. #carrierCombo present without requested option -> PortalParseError
                page.set_content(
                    '<!doctype html><html><body><select id="carrierCombo">'
                    '<option value="">Select</option><option value="1">Davis Vision</option>'
                    '</select></body></html>'
                )
                with self.assertRaises(PortalParseError):
                    backend.submit_search(payload)
            finally:
                browser.close()

    def test_playwright_eyefinity_full_id_two_step_and_plan_summary_popup(self) -> None:
        """Live Eyefinity flow: #member-search-full-id vs last4, two-step patient-selection, about:blank Plan Summary popup."""
        from dataclasses import replace
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
        from assignment_verifier.selectors import DEFAULT_EYEFINITY_SELECTORS

        mock_ef = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Mock Eyefinity Popup</title></head>
<body>
  <a id="header-home-link">Home</a>
  <div id="search-panel">
    <input id="member-search-first-name" />
    <input id="member-search-last-name" />
    <input id="member-search-dob" />
    <input id="member-search-last-four" />
    <input id="member-search-full-id" />
    <input id="member-search-dos" />
    <button id="member-search-search-button" onclick="showStep1()">Search</button>
    <div id="step1-rows"></div>
  </div>
  <div id="patient-selection" style="display:none;">
    <section>
      <h3>Retrieve or Delete an Existing Authorization</h3>
      <mat-table><mat-row class="mat-row"><span class="mat-column-name">ELLIS, JORDAN</span></mat-row></mat-table>
    </section>
    <section>
      <h3>View Coverage Summary and Issue Authorization</h3>
      <mat-table>
        <mat-row class="mat-row">
          <span class="mat-column-name" onclick="showCoverage()">ELLIS, JORDAN</span>
          <span class="mat-column-dateOfBirth">06/14/1988</span>
        </mat-row>
      </mat-table>
    </section>
  </div>
  <div id="coverage-summary" style="display:none;">
    <div id="0-availability-0">Authorized</div>
    <a id="coverage-summary-vsp-plan-summary-link" href="#summary" onclick="event.preventDefault(); openSummary();">VSP Plan Summary</a>
  </div>
  <script>
    window.__captured = {};
    function showStep1() {
      window.__captured = {
        fullId: document.getElementById('member-search-full-id').value,
        lastFour: document.getElementById('member-search-last-four').value
      };
      document.getElementById('step1-rows').innerHTML = `
        <mat-table><mat-row class="mat-row">
          <span class="mat-column-name" onclick="showPatientSelection()">ELLIS, JORDAN</span>
          <span class="mat-column-dateOfBirth">06/14/1988</span>
        </mat-row></mat-table>`;
    }
    function showPatientSelection() {
      document.getElementById('search-panel').style.display = 'none';
      document.getElementById('patient-selection').style.display = 'block';
    }
    function showCoverage() {
      document.getElementById('patient-selection').style.display = 'none';
      document.getElementById('coverage-summary').style.display = 'block';
    }
    function openSummary() {
      const w = window.open('about:blank', '_blank');
      w.document.write('<html><body><h2>VSP Plan Summary</h2><div>WellVision® Exam Copay: $10.00</div><div>Frame: $150 Allowance</div></body></html>');
      w.document.close();
    }
  </script>
</body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            ef_path = Path(tmpdir) / "mock_ef_popup.html"
            ef_path.write_text(mock_ef, encoding="utf-8")
            sel = replace(
                DEFAULT_EYEFINITY_SELECTORS,
                start_url=ef_path.as_uri(),
                member_search_url=ef_path.as_uri(),
            )
            req = EyefinitySearchRequest(
                subscriber_first_name="Jordan",
                subscriber_last_name="Ellis",
                subscriber_dob=date(1988, 6, 14),
                subscriber_ssn_last4="5678",
                subscriber_member_id="555123456",
                patient_first_name="Jordan",
                patient_last_name="Ellis",
                patient_dob=date(1988, 6, 14),
                dos=VERIF_DATE,
            )
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    backend = PlaywrightEyefinityBackend(page, selectors=sel, pause_prompt_fn=lambda _: None)
                    ef_res = backend.lookup_exam_by_subscriber(req)
                    captured = page.evaluate("window.__captured")
                    open_tabs = len([p for p in page.context.pages if not p.is_closed()])
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(captured, {"fullId": "555123456", "lastFour": "5678"})
            self.assertTrue(ef_res.found)
            self.assertTrue(ef_res.exam_eligible)
            self.assertEqual(ef_res.exam_copay, 10)
            self.assertEqual(open_tabs, 1)  # Popup tab was closed cleanly!

    def test_playwright_dependent_without_subscriber_dob_defaults_to_1900_and_refills_names(self) -> None:
        """Dependent missing subscriber_dob submits 01/01/1900 to #SDateOfBirth and keeps last name populated."""
        from dataclasses import replace
        from playwright.sync_api import sync_playwright
        from assignment_verifier.selectors import DEFAULT_VCP_SELECTORS

        html = """<!doctype html><html><body>
  <header>TARGET OPTICAL - 9669</header>
  <a href="/luxvisioncare/membersearch.emvc">Home</a>
  <select id="carrierCombo">
    <option value="">Select</option>
    <option value="1">VSP (TARGET OPTICAL)</option>
  </select>
  <input id="sameascustomerno" type="radio" name="same" value="N">
  <input id="sameascustomeryes" type="radio" name="same" value="Y">
  <input id="memberFirstName" type="text">
  <input id="memberLastName" type="text">
  <input id="memberDob" type="text">
  <input id="insurance" type="text">
  <input id="lastSsn" type="text">
  <input name="subscriberFirstName" type="text">
  <input id="SLastName" type="text">
  <input id="SDateOfBirth" type="text">
  <input id="Employer" type="text">
  <button id="submitRequest" type="button">Submit</button>
  <div id="result"></div>
  <script>
    document.getElementById('submitRequest').addEventListener('click', () => {
      const sdob = document.getElementById('SDateOfBirth').value;
      const mln = document.getElementById('memberLastName').value;
      if (!sdob) {
        document.getElementById('result').textContent = 'Date of Birth must be a valid date.';
        return;
      }
      if (!mln) {
        document.getElementById('result').textContent = 'Last Name must be populated when submitting a request.';
        return;
      }
      document.getElementById('result').textContent = 'OK|' + sdob + '|' + mln;
      window.__submitted = sdob + '|' + mln;
    });
  </script>
</body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "vcp_dep_dob.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(
                DEFAULT_VCP_SELECTORS,
                confirmed_on_live_run=True,
                start_url=html_path.as_uri(),
                new_request_nav_selector="",
                submitted_requests_nav_selector="",
            )
            payload = VcpSubmissionPayload(
                vcp_carrier_option="VSP (TARGET OPTICAL)",
                canonical_carrier="VSP",
                patient_first_name="Jordan",
                patient_last_name="Taylor",
                patient_dob=date(2015, 5, 10),
                member_id_or_last4="4321",
                id_source_field="member_id",
                is_dependent=True,
                subscriber_first_name="Casey",
                subscriber_last_name="Taylor",
                subscriber_dob=None,
                subscriber_employer="Unknown",
                span_start=date(2026, 12, 16),
                span_end=date(2026, 12, 22),
            )
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                try:
                    page.goto(html_path.as_uri(), wait_until="domcontentloaded")
                    backend = PlaywrightVcpBackend(page, selectors=sel)
                    backend.submit_search(payload)
                    submitted = page.evaluate("() => window.__submitted || ''")
                finally:
                    browser.close()
        self.assertEqual(submitted, "01/01/1900|Taylor")

    def test_playwright_submitted_date_filter_fetches_older_six_day_rows(self) -> None:
        """Read-only Submitted Requests filters by the batch's 6-day appointment window (not just last 2 days)."""
        from dataclasses import replace
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
        from assignment_verifier.selectors import DEFAULT_VCP_SELECTORS

        html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Mock Submitted Date Filter</title></head>
<body>
  <header>TARGET OPTICAL - 9669</header>
  <nav>
    <a href="/luxvisioncare/submittedrequest.emvc" onclick="event.preventDefault(); openSub();">Submitted Request</a>
  </nav>
  <div id="sub-panel">
    <input id="datepickerfrom" value="12/15/2026" />
    <input id="datepickerto" value="12/16/2026" />
    <input type="button" id="MainContentbtnSearch" value="Search" onclick="applyFilter();" />
    <table id="submittedRequest">
      <thead><tr><th>Req</th><th>Resp</th><th>Patient</th><th>Carrier</th><th>Store</th><th>Status</th></tr></thead>
      <tbody id="sub-body"></tbody>
    </table>
  </div>
  <section id="benefitDetailsModel" style="display:none;">
    <div class="benefit_det_container">
      Subscriber: JORDAN ELLIS &nbsp;&nbsp; Subscriber Date of Birth: 06/14/1988
      Showing results for JORDAN ELLIS Date of Birth: 06/14/1988
    </div>
    <table><tr>
      <td><label class="bold">Plan Name:</label><label id="planName">VSP EXAM $45 ALLOW $10 CPY TARGET</label></td>
    </tr></table>
    <table id="eligibility"><tbody>
      <tr><td>Exam</td><td>Yes</td><td>$45</td></tr>
      <tr><td>Frames</td><td>Yes</td><td>$70</td></tr>
      <tr><td>Contact Lenses</td><td>Yes</td><td>$105</td></tr>
    </tbody></table>
    <table id="memberBenefitsDisplayTable"><tbody>
      <tr><td>Exam</td><td>Copay $10 and $45 Allowance</td></tr>
      <tr><td>Frame</td><td>$70 Allowance</td></tr>
      <tr><td>Contact Lens</td><td>$105 Allowance</td></tr>
    </tbody></table>
    <table id="benefitDetails"><tbody><tr id="category-0Row"><td>Single Vision</td><td class="member-pays">$50</td></tr></tbody></table>
    <input type="submit" id="close" value="Close" onclick="event.preventDefault(); openSub();" />
  </section>
  <script>
    function openSub() {
      document.getElementById('benefitDetailsModel').style.display = 'none';
      document.getElementById('sub-panel').style.display = 'block';
      document.getElementById('datepickerfrom').value = '12/15/2026';
      document.getElementById('datepickerto').value = '12/16/2026';
      document.getElementById('sub-body').innerHTML = '';
    }
    function applyFilter() {
      const f = document.getElementById('datepickerfrom').value;
      const t = document.getElementById('datepickerto').value;
      if (f === '12/06/2026' && t === '12/12/2026') {
        document.getElementById('sub-body').innerHTML = `
          <tr>
            <td class="sorting_1">12/12/2026 09:00 AM</td><td>12/12/2026 09:05 AM</td>
            <td>Ellis, Jordan</td><td>VSP (TARGET OPTICAL)</td><td>9669</td>
            <td><a href="#det" onclick="event.preventDefault(); document.getElementById('sub-panel').style.display='none'; document.getElementById('benefitDetailsModel').style.display='block';">Completed</a></td>
          </tr>`;
      }
    }
  </script>
</body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "sub_filter.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    backend = PlaywrightVcpBackend(page, selectors=sel, pause_prompt_fn=lambda _: None)
                    runner = AssignmentBatchRunner(
                        backend,
                        verification_date=date(2026, 12, 16),
                        allow_submit=False,
                        poll_interval_sec=0.01,
                    )
                    p = PatientInput(
                        first_name="Jordan",
                        last_name="Ellis",
                        dob=date(1988, 6, 14),
                        carrier="VSP",
                        appointment_date=date(2026, 12, 12),
                        ssn_last4="5678",
                    )
                    res = runner.run_batch([p])[0]
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertEqual(res.status, "eligible")
            self.assertEqual(res.appointment_note, "12/16/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D")


class _InMemoryVault:
    """Stub CredentialVault tracking load calls without touching macOS Keychain."""

    def __init__(
        self,
        vcp: VcpCredentials | None = None,
        eyefinity: EyefinityCredentials | None = None,
    ) -> None:
        self.vcp = vcp
        self.eyefinity = eyefinity
        self.vcp_load_calls = 0
        self.eyefinity_load_calls = 0

    def load_vcp(self) -> VcpCredentials | None:
        self.vcp_load_calls += 1
        return self.vcp

    def save_vcp(self, creds: VcpCredentials) -> None:
        self.vcp = creds

    def clear_vcp(self) -> bool:
        existed = self.vcp is not None
        self.vcp = None
        return existed

    def load_eyefinity(self) -> EyefinityCredentials | None:
        self.eyefinity_load_calls += 1
        return self.eyefinity

    def save_eyefinity(self, creds: EyefinityCredentials) -> None:
        self.eyefinity = creds

    def clear_eyefinity(self) -> bool:
        existed = self.eyefinity is not None
        self.eyefinity = None
        return existed


class TestMacOSKeychainVault(unittest.TestCase):
    """Unit tests for MacOSKeychainVault subprocess/hex handling and redaction."""

    def test_save_load_clear_roundtrip_and_no_argv_secret_leak(self) -> None:
        store: dict[tuple[str, str], str] = {}
        invocations: list[tuple[list[str], str | None]] = []

        def fake_subprocess_run(cmd: list[str], *, input: str | None = None, **_: Any) -> Any:
            invocations.append((list(cmd), input))
            if len(cmd) >= 2 and cmd[1] == "-i":
                assert input is not None
                tokens = input.strip().split()
                assert tokens[0] == "add-generic-password"
                acc = tokens[tokens.index("-a") + 1]
                svc = tokens[tokens.index("-s") + 1]
                hex_val = tokens[tokens.index("-X") + 1]
                store[(acc, svc)] = bytes.fromhex(hex_val).decode("utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[1] == "find-generic-password":
                acc = cmd[cmd.index("-a") + 1]
                svc = cmd[cmd.index("-s") + 1]
                val = store.get((acc, svc))
                if val is None:
                    return SimpleNamespace(
                        returncode=44,
                        stdout="",
                        stderr="security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.",
                    )
                return SimpleNamespace(returncode=0, stdout=val + "\n", stderr="")
            if len(cmd) >= 2 and cmd[1] == "delete-generic-password":
                acc = cmd[cmd.index("-a") + 1]
                svc = cmd[cmd.index("-s") + 1]
                if (acc, svc) not in store:
                    return SimpleNamespace(returncode=44, stdout="", stderr="could not be found")
                del store[(acc, svc)]
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        vcp_creds = VcpCredentials(lux_id="999999", password="fake-pw-!@#", store_id="9669")
        ef_creds = EyefinityCredentials(username="fake_ef_user", password="fake-ef-pw")

        # repr() must never expose secret fields
        for secret in ("999999", "fake-pw-!@#", "9669"):
            self.assertNotIn(secret, repr(vcp_creds))
        for secret in ("fake_ef_user", "fake-ef-pw"):
            self.assertNotIn(secret, repr(ef_creds))

        vault = MacOSKeychainVault(account="test-acc")
        with patch("sys.platform", "darwin"), patch("subprocess.run", side_effect=fake_subprocess_run):
            self.assertIsNone(vault.load_vcp())
            self.assertFalse(vault.clear_vcp())

            vault.save_vcp(vcp_creds)
            vault.save_eyefinity(ef_creds)

            # Assert secrets never appeared on any subprocess argv
            for cmd, _ in invocations:
                joined_cmd = " ".join(cmd)
                for secret in ("999999", "fake-pw-!@#", "9669", "fake_ef_user", "fake-ef-pw"):
                    self.assertNotIn(secret, joined_cmd)

            self.assertEqual(invocations[2][0], ["/usr/bin/security", "-i"])
            self.assertIn("-X ", invocations[2][1] or "")

            self.assertEqual(vault.load_vcp(), vcp_creds)
            self.assertEqual(vault.load_eyefinity(), ef_creds)

            # Also verify hex-encoded stdout fallback decoding
            key = ("test-acc", vault.vcp_service)
            store[key] = store[key].encode("utf-8").hex()
            self.assertEqual(vault.load_vcp(), vcp_creds)

            self.assertTrue(vault.clear_vcp())
            self.assertFalse(vault.clear_vcp())
            self.assertIsNone(vault.load_vcp())
            self.assertTrue(vault.clear_eyefinity())
            self.assertIsNone(vault.load_eyefinity())

    def test_prompt_and_save_credentials_saves_and_hides_secrets(self) -> None:
        vault = _InMemoryVault()
        inputs = iter(["888888", "9669", "fake_ef"])
        passwords = iter(["secret-vcp-pass", "secret-ef-pass"])
        printed: list[str] = []

        summary = prompt_and_save_credentials(
            vault,
            input_fn=lambda _: next(inputs),
            getpass_fn=lambda _: next(passwords),
            print_fn=printed.append,
        )
        self.assertEqual(summary, {"vcp_saved": True, "eyefinity_saved": True})
        self.assertEqual(vault.vcp, VcpCredentials(lux_id="888888", password="secret-vcp-pass", store_id="9669"))
        self.assertEqual(vault.eyefinity, EyefinityCredentials(username="fake_ef", password="secret-ef-pass"))
        combined = "\n".join(printed)
        for secret in ("888888", "9669", "fake_ef", "secret-vcp-pass", "secret-ef-pass"):
            self.assertNotIn(secret, combined)


class TestPlaywrightPersistentLoginAndVault(unittest.TestCase):
    """Playwright DOM tests for VCP/Eyefinity vault auto-login, fallbacks, and session reuse."""

    def _launch_and_run(self, fn: Any) -> Any:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    return fn(page)
                finally:
                    browser.close()
        except PlaywrightError as exc:
            if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
            raise

    def test_vcp_vault_autologin_with_post_login_store_selection(self) -> None:
        html = """<!doctype html>
<html><body>
  <div id="login-view">
    <form action="/login" onsubmit="event.preventDefault(); submitLogin();">
      <input id="j_username" name="j_username" type="text" />
      <input id="j_password" name="j_password" type="password" />
      <button id="loginBtn" type="submit">Sign In</button>
    </form>
  </div>
  <div id="store-view" style="display:none;">
    <input id="storeExternalID" name="storeExternalID" type="text" />
    <button id="setStore" type="button" onclick="applyStore()">Set Store</button>
  </div>
  <header id="hdr" style="display:none;"></header>
  <script>
    function submitLogin() {
      const u = document.getElementById('j_username').value;
      const p = document.getElementById('j_password').value;
      if (u === '123456' && p === 'test-password') {
        document.getElementById('login-view').style.display = 'none';
        document.getElementById('store-view').style.display = 'block';
      }
    }
    function applyStore() {
      const s = document.getElementById('storeExternalID').value;
      if (s === '9669') {
        document.getElementById('store-view').style.display = 'none';
        const hdr = document.getElementById('hdr');
        hdr.innerText = 'TARGET OPTICAL - 9669';
        hdr.style.display = 'block';
      }
    }
  </script>
</body></html>"""
        vault = _InMemoryVault(
            vcp=VcpCredentials(lux_id="123456", password="test-password", store_id="9669")
        )
        pause_calls = 0

        def fake_pause(_: str) -> None:
            nonlocal pause_calls
            pause_calls += 1

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "vcp_login_store.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())

            def run(page: Any) -> dict[str, Any]:
                backend = PlaywrightVcpBackend(
                    page, selectors=sel, pause_prompt_fn=fake_pause, vault=vault
                )
                return backend.ensure_signed_in()

            info = self._launch_and_run(run)
            self.assertFalse(info["challenge_observed"])
            self.assertEqual(pause_calls, 0)
            self.assertEqual(vault.vcp_load_calls, 1)

    def test_eyefinity_recreates_tab_if_closed_before_fallback(self) -> None:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        html = """<!doctype html>
<html><body><header id="header-home-link">Home</header></body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "ef_home.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_EYEFINITY_SELECTORS, start_url=html_path.as_uri())

            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context()
                    _vcp_page = context.new_page()
                    ef_page = context.new_page()
                    backend = PlaywrightEyefinityBackend(ef_page, selectors=sel, pause_prompt_fn=lambda _: None)
                    ef_page.close()
                    info = backend.ensure_signed_in()
                    reopened = not backend.page.is_closed()
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertTrue(reopened)
            self.assertEqual(info["current_url"], html_path.as_uri())

    def test_vcp_empty_vault_falls_back_to_pause(self) -> None:
        html = """<!doctype html>
<html><body>
  <div id="login-view">
    <input name="j_username" type="text" />
    <input name="j_password" type="password" />
    <button id="manual-login" type="button" onclick="
      document.getElementById('login-view').style.display='none';
      document.getElementById('hdr').style.display='block';
    ">Manual Login</button>
  </div>
  <header id="hdr" style="display:none;">TARGET OPTICAL - 9669</header>
</body></html>"""
        vault = _InMemoryVault(vcp=None)
        pause_calls = 0

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "vcp_empty_vault.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())

            def run(page: Any) -> dict[str, Any]:
                def do_manual(_: str) -> None:
                    nonlocal pause_calls
                    pause_calls += 1
                    page.locator("#manual-login").click()

                backend = PlaywrightVcpBackend(
                    page, selectors=sel, pause_prompt_fn=do_manual, vault=vault
                )
                return backend.ensure_signed_in()

            self._launch_and_run(run)
            self.assertEqual(pause_calls, 1)

    def test_vcp_challenge_falls_back_to_pause_and_sets_flag(self) -> None:
        html = """<!doctype html>
<html><body>
  <div id="challenge-view">
    <input id="otp" autocomplete="one-time-code" type="text" />
    <button id="complete-challenge" type="button" onclick="
      document.getElementById('challenge-view').style.display='none';
      document.getElementById('hdr').style.display='block';
    ">Verify</button>
  </div>
  <header id="hdr" style="display:none;">TARGET OPTICAL - 9669</header>
</body></html>"""
        vault = _InMemoryVault(
            vcp=VcpCredentials(lux_id="123456", password="test-password", store_id="9669")
        )
        pause_calls = 0

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "vcp_challenge.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())

            def run(page: Any) -> dict[str, Any]:
                def do_challenge(_: str) -> None:
                    nonlocal pause_calls
                    pause_calls += 1
                    page.locator("#complete-challenge").click()

                backend = PlaywrightVcpBackend(
                    page, selectors=sel, pause_prompt_fn=do_challenge, vault=vault
                )
                return backend.ensure_signed_in()

            info = self._launch_and_run(run)
            self.assertTrue(info["challenge_observed"])
            self.assertEqual(pause_calls, 1)
            self.assertEqual(vault.vcp_load_calls, 0)

    def test_vcp_already_signed_in_skips_vault_and_pause(self) -> None:
        html = """<!doctype html>
<html><body>
  <header id="hdr">TARGET OPTICAL - 9669</header>
</body></html>"""
        vault = _InMemoryVault(
            vcp=VcpCredentials(lux_id="123456", password="test-password", store_id="9669")
        )
        pause_calls = 0

        def fake_pause(_: str) -> None:
            nonlocal pause_calls
            pause_calls += 1

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "vcp_signed_in.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())

            def run(page: Any) -> dict[str, Any]:
                backend = PlaywrightVcpBackend(
                    page, selectors=sel, pause_prompt_fn=fake_pause, vault=vault
                )
                return backend.ensure_signed_in()

            info = self._launch_and_run(run)
            self.assertFalse(info["challenge_observed"])
            self.assertEqual(pause_calls, 0)
            self.assertEqual(vault.vcp_load_calls, 0)

    def test_vcp_vault_autologin_waits_for_async_redirect(self) -> None:
        html = """<!doctype html>
<html><body>
  <form id="LoginForm" onsubmit="event.preventDefault(); setTimeout(() => {
    document.getElementById('LoginForm').style.display = 'none';
    document.getElementById('hdr').style.display = 'block';
  }, 400);">
    <input id="UserName" name="j_username" type="text" />
    <input id="Password" name="j_password" type="password" />
    <input id="storeList" name="j_store" type="text" />
    <input type="submit" name="_eventId_loginStore" value="Login" />
  </form>
  <header id="hdr" style="display:none;">TARGET OPTICAL - 9669</header>
</body></html>"""
        vault = _InMemoryVault(
            vcp=VcpCredentials(lux_id="123456", password="test-password", store_id="9669")
        )
        pause_calls = 0

        def fake_pause(_: str) -> None:
            nonlocal pause_calls
            pause_calls += 1

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "vcp_delayed_login.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_VCP_SELECTORS, start_url=html_path.as_uri())

            def run(page: Any) -> dict[str, Any]:
                backend = PlaywrightVcpBackend(
                    page, selectors=sel, pause_prompt_fn=fake_pause, vault=vault
                )
                return backend.ensure_signed_in()

            info = self._launch_and_run(run)
            self.assertFalse(info["challenge_observed"])
            self.assertEqual(pause_calls, 0)
            self.assertEqual(vault.vcp_load_calls, 1)

    def test_eyefinity_recreates_tab_if_closed_before_fallback(self) -> None:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        html = """<!doctype html>
<html><body><header id="header-home-link">Home</header></body></html>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "ef_home.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(DEFAULT_EYEFINITY_SELECTORS, start_url=html_path.as_uri())

            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context()
                    _vcp_page = context.new_page()
                    ef_page = context.new_page()
                    backend = PlaywrightEyefinityBackend(ef_page, selectors=sel, pause_prompt_fn=lambda _: None)
                    ef_page.close()
                    info = backend.ensure_signed_in()
                    reopened = not backend.page.is_closed()
                    browser.close()
            except PlaywrightError as exc:
                if "Executable doesn't exist" in str(exc) or "Operation not permitted" in str(exc):
                    self.skipTest(f"Chromium launch unavailable in sandbox: {exc}")
                raise

            self.assertTrue(reopened)
            self.assertEqual(info["current_url"], html_path.as_uri())

    def test_eyefinity_vault_autologin_skips_pause(self) -> None:
        html = """<!doctype html>
<html><body>
  <div id="ef-login">
    <form action="/sso" onsubmit="event.preventDefault(); doEfLogin();">
      <input name="username" type="text" />
      <input name="password" type="password" />
      <a id="forgotPasswordLink">Forgot your password?</a>
      <button type="submit">Sign In</button>
    </form>
  </div>
  <a id="header-home-link" style="display:none;">Home</a>
  <script>
    function doEfLogin() {
      const u = document.querySelector('input[name="username"]').value;
      const p = document.querySelector('input[name="password"]').value;
      if (u === 'ef_test' && p === 'ef_password') {
        document.getElementById('ef-login').style.display = 'none';
        document.getElementById('header-home-link').style.display = 'inline';
      }
    }
  </script>
</body></html>"""
        vault = _InMemoryVault(
            eyefinity=EyefinityCredentials(username="ef_test", password="ef_password")
        )
        pause_calls = 0

        def fake_pause(_: str) -> None:
            nonlocal pause_calls
            pause_calls += 1

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "ef_login.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(
                DEFAULT_EYEFINITY_SELECTORS,
                confirmed_on_live_run=True,
                start_url=html_path.as_uri(),
            )

            def run(page: Any) -> tuple[dict[str, Any], bool]:
                backend = PlaywrightEyefinityBackend(
                    page, selectors=sel, pause_prompt_fn=fake_pause, vault=vault
                )
                info = backend.ensure_signed_in()
                home_visible = page.locator("#header-home-link").is_visible()
                return info, home_visible

            info, home_visible = self._launch_and_run(run)
            self.assertFalse(info["challenge_observed"])
            self.assertTrue(home_visible)
            self.assertEqual(pause_calls, 0)
            self.assertEqual(vault.eyefinity_load_calls, 1)

    def test_eyefinity_vault_autologin_waits_for_delayed_sso_redirect(self) -> None:
        html = """<!doctype html>
<html><body>
  <div id="ef-login" style="display:none;">
    <form action="/sso" onsubmit="event.preventDefault(); doEfLogin();">
      <input name="username" type="text" />
      <input name="password" type="password" />
      <a id="forgotPasswordLink">Forgot your password?</a>
      <button type="submit">Sign In</button>
    </form>
  </div>
  <a id="header-home-link" style="display:none;">Home</a>
  <script>
    // Simulate secure-welcome blank screen before redirecting to SSO login form
    setTimeout(() => {
      document.getElementById('ef-login').style.display = 'block';
    }, 350);
    function doEfLogin() {
      const u = document.querySelector('input[name="username"]').value;
      const p = document.querySelector('input[name="password"]').value;
      if (u === 'ef_test' && p === 'ef_password') {
        document.getElementById('ef-login').style.display = 'none';
        setTimeout(() => {
          document.getElementById('header-home-link').style.display = 'inline';
        }, 250);
      }
    }
  </script>
</body></html>"""
        vault = _InMemoryVault(
            eyefinity=EyefinityCredentials(username="ef_test", password="ef_password")
        )
        pause_calls = 0

        def fake_pause(_: str) -> None:
            nonlocal pause_calls
            pause_calls += 1

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "ef_delayed_sso.html"
            html_path.write_text(html, encoding="utf-8")
            sel = replace(
                DEFAULT_EYEFINITY_SELECTORS,
                confirmed_on_live_run=True,
                start_url=html_path.as_uri(),
            )

            def run(page: Any) -> tuple[dict[str, Any], bool]:
                backend = PlaywrightEyefinityBackend(
                    page, selectors=sel, pause_prompt_fn=fake_pause, vault=vault
                )
                info = backend.ensure_signed_in()
                home_visible = page.locator("#header-home-link").is_visible()
                return info, home_visible

            info, home_visible = self._launch_and_run(run)
            self.assertFalse(info["challenge_observed"])
            self.assertTrue(home_visible)
            self.assertEqual(pause_calls, 0)
            self.assertEqual(vault.eyefinity_load_calls, 1)


class TestAssignmentWindowsCredentialVault(unittest.TestCase):
    def test_windows_credential_vault_round_trip_and_default(self) -> None:
        import sys
        from assignment_verifier.vault import (
            EyefinityCredentials,
            VcpCredentials,
            WindowsCredentialVault,
            default_credential_vault,
        )

        if sys.platform != "win32":
            self.skipTest("Windows Credential Manager test only runs on win32")

        self.assertIsInstance(default_credential_vault(), WindowsCredentialVault)
        vault = WindowsCredentialVault(
            vcp_service="assignment_verifier.test.vcp",
            eyefinity_service="assignment_verifier.test.eyefinity",
        )
        try:
            vault.clear_vcp()
            vault.clear_eyefinity()
            self.assertIsNone(vault.load_vcp())
            self.assertIsNone(vault.load_eyefinity())

            vault.save_vcp(VcpCredentials(lux_id="123456", password="vcp-secret!", store_id="9669"))
            loaded_vcp = vault.load_vcp()
            self.assertIsNotNone(loaded_vcp)
            assert loaded_vcp is not None
            self.assertEqual(loaded_vcp.lux_id, "123456")
            self.assertEqual(loaded_vcp.password, "vcp-secret!")
            self.assertEqual(loaded_vcp.store_id, "9669")

            vault.save_eyefinity(EyefinityCredentials(username="ef_user", password="ef-secret!"))
            loaded_ef = vault.load_eyefinity()
            self.assertIsNotNone(loaded_ef)
            assert loaded_ef is not None
            self.assertEqual(loaded_ef.username, "ef_user")
            self.assertEqual(loaded_ef.password, "ef-secret!")

            self.assertTrue(vault.clear_vcp())
            self.assertTrue(vault.clear_eyefinity())
            self.assertIsNone(vault.load_vcp())
            self.assertIsNone(vault.load_eyefinity())
            self.assertFalse(vault.clear_vcp())
        finally:
            vault.clear_vcp()
            vault.clear_eyefinity()


if __name__ == "__main__":
    unittest.main()
