"""Asynchronous VCP + Eyefinity fallback runner & Playwright backends (§0–§5)."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from .formatter import evaluate_verification
from .io_loader import RunStateStore
from .models import (
    ContactsBenefit,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SubmittedRequestSummary,
    SvBenefit,
    VcpSubmissionInfo,
    VerificationResult,
)
from .parsers import (
    CarrierRouting,
    check_already_verified_state,
    classify_carrier,
    compute_vcp_date_span,
    first_name_compatible,
    format_date_span_iso,
    hunt_member_id,
    is_occupational_plan,
    parse_date,
    parse_subscriber_dob,
    parse_vcp_allowance_benefit,
    parse_vcp_cle_benefit,
    parse_vcp_exam_fields,
    parse_vcp_sv_benefit,
    resolve_subscriber_employer,
    should_skip_not_found_recheck,
)
from .run_logger import PatientRunLogEntry, RunLogger
from .selectors import (
    DEFAULT_EYEFINITY_SELECTORS,
    DEFAULT_VCP_SELECTORS,
    EyefinitySelectors,
    VcpSelectors,
)
from .vault import CredentialVault, VaultError


class SignInFailedError(RuntimeError):
    """Raised when VCP sign-in fails twice (§0, §1.2, §3.19). Never reroutes to another VSP site."""


class WrongStoreLocationError(RuntimeError):
    """Raised immediately if VCP header does not match expected store (`TARGET OPTICAL - 9669`, §1.1)."""


class SessionExpiredError(RuntimeError):
    """Raised mid-batch when VCP redirects to sign-in (§1.2 PAUSE POINT 2)."""


class UnconfirmedSelectorsError(RuntimeError):
    """Raised if live portal verification is attempted before [TO CONFIRM] selectors are recorded (§5)."""


class NoMatchingMetLifePlanError(RuntimeError):
    """Raised when MetLife submission lists no matching plan in VCP (§1.3 & §3.16 -> substitute VSP)."""


class VersantDownError(RuntimeError):
    """Raised when Versant systems (Davis / Superior) are down or unreachable in VCP (§1.3 & §3.10)."""


class VcpMemberNotFoundError(RuntimeError):
    """Raised when VCP synchronously rejects a submit with 'No Member found'."""


class PortalParseError(RuntimeError):
    """Raised when a portal result page cannot be classified with confidence (§0)."""

    def __init__(self, message: str, raw_text: str = "") -> None:
        super().__init__(message)
        self.raw_text = raw_text


@dataclass(slots=True)
class VcpSubmissionPayload:
    """Exact search inputs submitted to VCP for one patient (§2.1, §2.3, §2.4)."""

    vcp_carrier_option: str
    canonical_carrier: str
    patient_first_name: str
    patient_last_name: str
    patient_dob: date
    member_id_or_last4: str
    id_source_field: str
    is_dependent: bool
    subscriber_first_name: str | None
    subscriber_last_name: str | None
    subscriber_dob: date | None
    subscriber_employer: str
    span_start: date
    span_end: date
    ssn_last4: str | None = None

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "vcp_carrier_option": self.vcp_carrier_option,
            "member_id_source": self.id_source_field,
            "is_dependent": self.is_dependent,
            "subscriber_employer": self.subscriber_employer,
            "date_span": format_date_span_iso(self.span_start, self.span_end),
        }


@dataclass(slots=True)
class EyefinitySearchRequest:
    """Primary-subscriber-first search request for Eyefinity VSP fallback (§2.6 item 3)."""

    subscriber_first_name: str
    subscriber_last_name: str
    subscriber_dob: date | None
    subscriber_ssn_last4: str | None
    patient_first_name: str
    patient_last_name: str
    patient_dob: date
    dos: date
    subscriber_member_id: str | None = None


@dataclass(slots=True)
class EyefinityExamResult:
    """Exam-copay-only result from Eyefinity (§2.6 items 4 & 5 — NEVER frame/SV/CLS or reimbursement)."""

    found: bool
    exam_eligible: bool = False
    exam_copay: int | float | None = None
    next_eligible: date | None = None
    plan_name: str = "VSP"
    subscriber_name: str | None = None
    subscriber_dob: date | None = None


class VcpBackend(Protocol):
    """Abstract interface over Luxottica Vision Care Portal (VCP)."""

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]: ...

    def logout_and_reset_for_relogin(self) -> None: ...

    def submit_search(self, payload: VcpSubmissionPayload) -> VcpSubmissionInfo: ...

    def refresh_submitted_requests(self) -> list[SubmittedRequestSummary]: ...

    def extract_completed_detail(
        self, submission: VcpSubmissionInfo, routing: CarrierRouting
    ) -> list[PlanBenefit]: ...

    def capture_raw_page_text(self) -> str: ...


class EyefinityBackend(Protocol):
    """Abstract interface over Eyefinity VSP-only fallback (§2.6)."""

    def ensure_signed_in(self) -> dict[str, Any]: ...

    def lookup_exam_by_subscriber(
        self, request: EyefinitySearchRequest
    ) -> EyefinityExamResult: ...


@dataclass(slots=True)
class _PatientWorkItem:
    index: int
    patient: PatientInput
    routing: CarrierRouting
    hunted_id: str | None = None
    id_source: str = ""
    payload: VcpSubmissionPayload | None = None
    submission: VcpSubmissionInfo | None = None
    extracted_plans: list[PlanBenefit] | None = None
    flags: list[str] | None = None
    raw_portal_text: str | None = None
    eyefinity_used: bool = False
    started_monotonic: float = 0.0
    final_result: VerificationResult | None = None
    tried_ids: list[str] = field(default_factory=list)


def _norm_last(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", name.strip().lower())


class AssignmentBatchRunner:
    """Two-phase asynchronous VCP + VSP-only Eyefinity fallback orchestrator (§0–§5)."""

    def __init__(
        self,
        vcp_backend: VcpBackend,
        *,
        eyefinity_backend: EyefinityBackend | None = None,
        logger: RunLogger | None = None,
        state_store: RunStateStore | None = None,
        verification_date: date | None = None,
        poll_interval_sec: float = 120.0,
        poll_timeout_sec: float = 14_400.0,  # 4 hours default (§2.4 early-morning VSP wait)
        max_poll_attempts: int | None = None,
        human_delay_sec: float = 0.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        primary_dob_four_digit_year: bool = False,
        allow_submit: bool = True,
        reuse_existing_submitted: bool = True,
    ) -> None:
        self.vcp_backend = vcp_backend
        self.eyefinity_backend = eyefinity_backend
        self.logger = logger or RunLogger()
        self.state_store = state_store
        self.verification_date = verification_date or date.today()
        self.poll_interval_sec = poll_interval_sec
        self.poll_timeout_sec = poll_timeout_sec
        self.max_poll_attempts = max_poll_attempts
        self.human_delay_sec = human_delay_sec
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.primary_dob_four_digit_year = primary_dob_four_digit_year
        self.allow_submit = allow_submit
        self.reuse_existing_submitted = reuse_existing_submitted

    def _authenticate_vcp_with_single_retry(self, reason: str) -> None:
        """§0, §1.1, §1.2, §3.19: Sign in at most twice; stop immediately on wrong store location."""
        for attempt in (1, 2):
            try:
                auth_info = self.vcp_backend.ensure_signed_in(is_retry=(attempt > 1))
                self.logger.log_session_event(
                    "vcp_signed_in",
                    reason=reason,
                    attempt=attempt,
                    **auth_info,
                )
                return
            except WrongStoreLocationError as exc:
                self.logger.log_session_event(
                    "vcp_wrong_store_location",
                    attempt=attempt,
                    detail=str(exc),
                )
                raise
            except Exception as exc:
                self.logger.log_session_event(
                    "vcp_sign_in_failed",
                    attempt=attempt,
                    detail=str(exc),
                )
                if attempt >= 2:
                    raise SignInFailedError(
                        f"VCP sign-in failed twice ({exc}). Stopping run — never rerouting to another VSP site (§0, §1.2, §3.19)."
                    ) from exc
                self.vcp_backend.logout_and_reset_for_relogin()

    @staticmethod
    def _record_tried_id(item: _PatientWorkItem, candidate: str | None) -> None:
        if not candidate:
            return
        cleaned = candidate.strip()
        if cleaned and cleaned not in item.tried_ids:
            item.tried_ids.append(cleaned)

    def _build_submission_payload(
        self,
        patient: PatientInput,
        routing: CarrierRouting,
        member_id_or_last4: str,
        id_source: str,
    ) -> VcpSubmissionPayload:
        end_dt = patient.appointment_date or self.verification_date
        span_start, span_end = compute_vcp_date_span(end_dt)
        is_dep = patient.has_distinct_subscriber_in_input
        raw_ssn = (patient.subscriber_ssn_last4 or patient.ssn_last4 or "").strip() or None
        ssn4 = raw_ssn if (raw_ssn and len(raw_ssn) == 4 and raw_ssn.isdigit()) else None
        return VcpSubmissionPayload(
            vcp_carrier_option=routing.vcp_carrier_option or routing.canonical_carrier,
            canonical_carrier=routing.canonical_carrier,
            patient_first_name=patient.first_name.strip(),
            patient_last_name=patient.last_name.strip(),
            patient_dob=patient.dob,
            member_id_or_last4=member_id_or_last4,
            id_source_field=id_source,
            is_dependent=is_dep,
            subscriber_first_name=patient.subscriber_first_name if is_dep else None,
            subscriber_last_name=patient.subscriber_last_name if is_dep else None,
            subscriber_dob=patient.subscriber_dob if is_dep else None,
            subscriber_employer=resolve_subscriber_employer(patient, routing),
            span_start=span_start,
            span_end=span_end,
            ssn_last4=ssn4,
        )

    def run_batch(self, patients: list[PatientInput]) -> list[VerificationResult]:
        """Execute full pre-check -> VSP-first submission -> polling -> extraction -> Eyefinity fallback."""
        items: list[_PatientWorkItem] = []
        to_submit: list[_PatientWorkItem] = []
        to_poll: list[_PatientWorkItem] = []
        to_attach_existing: list[_PatientWorkItem] = []

        # Phase 0: Hydrate cross-run state & run zero-portal pre-checks (§2.2, §3.1, §3.8, §3.9, §3.18)
        for idx, patient in enumerate(patients):
            if self.state_store is not None:
                self.state_store.hydrate_patient(patient)

            routing = classify_carrier(patient.carrier, patient.primary_insurance_name)
            item = _PatientWorkItem(
                index=idx,
                patient=patient,
                routing=routing,
                flags=[],
                started_monotonic=time.monotonic(),
            )
            items.append(item)

            skip_verif, _ = check_already_verified_state(patient)
            if (
                skip_verif
                or routing.route in {"out_of_scope", "no_portal"}
                or (
                    not patient.pending_submission_id
                    and should_skip_not_found_recheck(patient)
                )
            ):
                item.final_result = evaluate_verification(
                    patient,
                    [],
                    verification_date=self.verification_date,
                    routing=routing,
                    primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                )
                self._finalize_and_log_item(item)
                continue

            hunted_id, id_source = hunt_member_id(patient, routing)
            if hunted_id is None and routing.is_vsp and self.allow_submit:
                hunted_id = "0000"
                id_source = "vsp_fallback_0000"
                if item.flags is None:
                    item.flags = []
                if "vsp_fallback_0000" not in item.flags:
                    item.flags.append("vsp_fallback_0000")
            item.hunted_id = hunted_id
            item.id_source = id_source
            self._record_tried_id(item, hunted_id)

            # §2.4 & §3.3: Resume an existing pending VCP submission from prior run without re-submitting!
            if patient.pending_submission_id:
                sub = VcpSubmissionInfo(
                    submission_id=patient.pending_submission_id,
                    submitted_at=patient.pending_submitted_at,
                    status="Pending",
                    date_span=patient.pending_date_span,
                    vcp_carrier_selected=routing.vcp_carrier_option,
                )
                sub.record_status("Pending", datetime.now(timezone.utc).isoformat())
                item.submission = sub
                to_poll.append(item)
                continue

            if not self.allow_submit:
                to_attach_existing.append(item)
                continue

            # §2.2 & §3.1: VSP with no ID/last-4 anywhere -> STOP, never search VCP with 0000
            if routing.is_vsp and hunted_id is None:
                item.final_result = evaluate_verification(
                    patient,
                    [],
                    verification_date=self.verification_date,
                    routing=routing,
                    hunted_id=None,
                    primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                )
                self._finalize_and_log_item(item)
                continue

            assert hunted_id is not None
            item.payload = self._build_submission_payload(patient, routing, hunted_id, id_source)
            self._record_tried_id(item, item.payload.member_id_or_last4)
            self._record_tried_id(item, item.payload.ssn_last4)
            to_submit.append(item)

        if not to_submit and not to_poll and not to_attach_existing:
            if self.state_store is not None:
                self.state_store.save()
            return [it.final_result for it in items if it.final_result is not None]

        # Sign in to VCP once for the whole session (§0 & §1.2)
        self._authenticate_vcp_with_single_retry(reason="initial_login")
        session_reauth_used = False

        # Ensure Submitted Requests queries the batch's 6-day window rather than VCP's 2-day default (§2.4)
        appt_dates = [
            it.patient.appointment_date
            for it in (to_attach_existing + to_submit + to_poll)
            if it.patient.appointment_date is not None
        ]
        filter_end_dt = (
            min(max(appt_dates), self.verification_date) if appt_dates else self.verification_date
        )
        span_start, span_end = compute_vcp_date_span(filter_end_dt)
        if hasattr(self.vcp_backend, "set_submitted_date_span"):
            self.vcp_backend.set_submitted_date_span(span_start, span_end)

        def call_vcp_with_expiry_recovery(action_fn: Callable[[], Any], step_desc: str) -> Any:
            nonlocal session_reauth_used
            while True:
                try:
                    return action_fn()
                except SessionExpiredError as exc:
                    self.logger.log_session_event(
                        "vcp_session_expired_mid_batch",
                        step=step_desc,
                        detail=str(exc),
                    )
                    if session_reauth_used:
                        raise SignInFailedError(
                            "VCP session expired again after mid-batch re-sign-in; stopping run (§0 & §1.2)."
                        ) from exc
                    session_reauth_used = True
                    self._authenticate_vcp_with_single_retry(reason="session_expiry_resume")

        # Ownership / double-submit check: attach newest existing Submitted Requests row before submitting
        if to_attach_existing or (self.reuse_existing_submitted and to_submit):
            existing_rows: list[SubmittedRequestSummary] = call_vcp_with_expiry_recovery(
                self.vcp_backend.refresh_submitted_requests,
                "precheck_submitted_requests",
            )
            now_iso = datetime.now(timezone.utc).isoformat()

            for item in to_attach_existing:
                matched_existing = self._find_newest_existing_submitted_row(item, existing_rows)
                if matched_existing is not None:
                    norm_status = self._normalize_request_status(matched_existing.status)
                    sub = VcpSubmissionInfo(
                        submission_id=matched_existing.submission_id or None,
                        status=norm_status,
                        vcp_carrier_selected=matched_existing.carrier or item.routing.vcp_carrier_option,
                        patient_first_name=matched_existing.patient_first_name or item.patient.first_name,
                        patient_last_name=matched_existing.patient_last_name or item.patient.last_name,
                    )
                    sub.record_status(norm_status, now_iso)
                    item.submission = sub
                    to_poll.append(item)
                else:
                    assert item.flags is not None
                    if "not_submitted_in_vcp" not in item.flags:
                        item.flags.append("not_submitted_in_vcp")
                    item.final_result = evaluate_verification(
                        item.patient,
                        [],
                        verification_date=self.verification_date,
                        routing=item.routing,
                        hunted_id=item.hunted_id,
                        pre_flags=item.flags,
                        primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                        tried_ids=item.tried_ids,
                    )
                    self._finalize_and_log_item(item)

            if self.reuse_existing_submitted and to_submit:
                remaining_to_submit: list[_PatientWorkItem] = []
                for item in to_submit:
                    matched_existing = self._find_newest_existing_submitted_row(item, existing_rows)
                    if matched_existing is not None:
                        norm_status = self._normalize_request_status(matched_existing.status)
                        sub = VcpSubmissionInfo(
                            submission_id=matched_existing.submission_id or None,
                            status=norm_status,
                            vcp_carrier_selected=matched_existing.carrier or item.routing.vcp_carrier_option,
                            patient_first_name=matched_existing.patient_first_name or item.patient.first_name,
                            patient_last_name=matched_existing.patient_last_name or item.patient.last_name,
                        )
                        sub.record_status(norm_status, now_iso)
                        item.submission = sub
                        to_poll.append(item)
                    else:
                        remaining_to_submit.append(item)
                to_submit = remaining_to_submit

        # Phase 1: Submit searches — VSP FIRST (§2.4 item 1: "Submit VSP searches first — they take the longest.")
        ordered_submissions = sorted(
            to_submit,
            key=lambda it: (0 if it.routing.is_vsp else 1, it.index),
        )

        for seq_idx, item in enumerate(ordered_submissions):
            # Guard (§1.2 PAUSE POINT 2): never re-submit an item that already received a submission!
            if item.submission is not None:
                continue

            if seq_idx > 0 and self.human_delay_sec > 0:
                self.sleep_fn(self.human_delay_sec)

            assert item.payload is not None
            assert item.flags is not None
            try:
                try:
                    sub_info = call_vcp_with_expiry_recovery(
                        lambda p=item.payload: self.vcp_backend.submit_search(p),
                        f"submit_patient_{item.index}",
                    )
                except NoMatchingMetLifePlanError:
                    # §1.3 & §3.16: If no matching MetLife plan is listed when submitting, use VSP instead!
                    if item.routing.canonical_carrier != "MetLife":
                        raise
                    item.flags.append("metlife_substituted_vsp")
                    vsp_routing = classify_carrier("VSP")
                    item.routing = vsp_routing
                    vsp_id, vsp_id_src = hunt_member_id(item.patient, vsp_routing)
                    if vsp_id is None and self.allow_submit:
                        vsp_id = "0000"
                        vsp_id_src = "vsp_fallback_0000"
                        if "vsp_fallback_0000" not in item.flags:
                            item.flags.append("vsp_fallback_0000")
                    if vsp_id is None:
                        item.final_result = evaluate_verification(
                            item.patient,
                            [],
                            verification_date=self.verification_date,
                            routing=vsp_routing,
                            hunted_id=None,
                            pre_flags=item.flags,
                            primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                        )
                        self._finalize_and_log_item(item)
                        continue
                    item.hunted_id = vsp_id
                    item.id_source = vsp_id_src
                    self._record_tried_id(item, vsp_id)
                    item.payload = self._build_submission_payload(
                        item.patient, vsp_routing, vsp_id, vsp_id_src
                    )
                    self._record_tried_id(item, item.payload.ssn_last4)
                    sub_info = call_vcp_with_expiry_recovery(
                        lambda p=item.payload: self.vcp_backend.submit_search(p),
                        f"submit_metlife_as_vsp_{item.index}",
                    )

                item.submission = sub_info
                to_poll.append(item)

            except (SignInFailedError, WrongStoreLocationError):
                raise
            except VcpMemberNotFoundError as exc:
                last_nf_exc: Exception = exc
                fallback_candidates: list[tuple[str, str]] = []
                if item.hunted_id:
                    trimmed = item.hunted_id.rstrip("0")
                    if trimmed != item.hunted_id and len(trimmed) >= 6:
                        fallback_candidates.append((trimmed, "trimmed_trailing_zeros"))
                if not item.routing.is_vsp:
                    fallback_candidates.append(("", "name_dob_fallback"))

                recovered_sub: VcpSubmissionInfo | None = None
                for cand_id, cand_src in fallback_candidates:
                    if cand_id:
                        self._record_tried_id(item, cand_id)
                    retry_payload = self._build_submission_payload(
                        item.patient, item.routing, cand_id, cand_src
                    )
                    try:
                        recovered_sub = call_vcp_with_expiry_recovery(
                            lambda pl=retry_payload: self.vcp_backend.submit_search(pl),
                            f"submit_fallback_{cand_src}_{item.index}",
                        )
                        if cand_id:
                            item.hunted_id = cand_id
                            item.id_source = cand_src
                        item.payload = retry_payload
                        break
                    except (SignInFailedError, WrongStoreLocationError):
                        raise
                    except (VcpMemberNotFoundError, PortalParseError) as fb_exc:
                        last_nf_exc = fb_exc
                        continue

                if recovered_sub is not None:
                    item.submission = recovered_sub
                    to_poll.append(item)
                else:
                    item.raw_portal_text = str(last_nf_exc) or self.vcp_backend.capture_raw_page_text()
                    item.final_result = evaluate_verification(
                        item.patient,
                        [],
                        verification_date=self.verification_date,
                        routing=item.routing,
                        pre_flags=item.flags,
                        raw_portal_text=item.raw_portal_text,
                        primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                        tried_ids=item.tried_ids,
                    )
                    self._finalize_and_log_item(item)
            except VersantDownError as exc:
                item.flags.append("versant_down")
                item.raw_portal_text = str(exc) or self.vcp_backend.capture_raw_page_text()
                item.final_result = evaluate_verification(
                    item.patient,
                    [],
                    verification_date=self.verification_date,
                    routing=item.routing,
                    pre_flags=item.flags,
                    raw_portal_text=item.raw_portal_text,
                    primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                    tried_ids=item.tried_ids,
                )
                self._finalize_and_log_item(item)
            except Exception as exc:
                item.flags.append("portal_error")
                item.raw_portal_text = f"Submit error: {exc}\n\n{self.vcp_backend.capture_raw_page_text()}"
                item.final_result = evaluate_verification(
                    item.patient,
                    [],
                    verification_date=self.verification_date,
                    routing=item.routing,
                    pre_flags=item.flags,
                    raw_portal_text=item.raw_portal_text,
                    primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                    tried_ids=item.tried_ids,
                )
                self._finalize_and_log_item(item)

        # Phase 2: Poll Submitted Requests until Completed / Incomplete or timeout (§2.4)
        poll_deadline = self.clock_fn() + self.poll_timeout_sec
        detail_extracted_indices: set[int] = set()
        missing_row_polls: dict[int, int] = {}
        resubmit_counts: dict[int, int] = {}
        poll_attempts = 0

        while True:
            unresolved = [
                it
                for it in to_poll
                if it.final_result is None
                and it.submission is not None
                and it.index not in detail_extracted_indices
                and it.submission.status.lower() not in {"incomplete"}
            ]
            if not unresolved:
                break

            poll_attempts += 1
            rows: list[SubmittedRequestSummary] | None = None
            try:
                rows = call_vcp_with_expiry_recovery(
                    self.vcp_backend.refresh_submitted_requests,
                    "poll_submitted_requests",
                )
            except (SignInFailedError, WrongStoreLocationError):
                raise
            except Exception as exc:
                self.logger.log_session_event(
                    "poll_refresh_error",
                    attempt=poll_attempts,
                    error=str(exc),
                )
            now_iso = datetime.now(timezone.utc).isoformat()

            for item in (unresolved if rows is not None else []):
                assert item.submission is not None
                assert item.flags is not None
                if not item.submission.patient_first_name:
                    item.submission.patient_first_name = item.patient.first_name
                if not item.submission.patient_last_name:
                    item.submission.patient_last_name = item.patient.last_name
                matched_row = self._match_submitted_row(item, rows)
                if matched_row is not None:
                    missing_row_polls[item.index] = 0
                    if not item.submission.submission_id and matched_row.submission_id:
                        item.submission.submission_id = matched_row.submission_id
                    norm_status = self._normalize_request_status(matched_row.status)
                    item.submission.record_status(norm_status, now_iso)
                elif (
                    self.allow_submit
                    and item.submission.status == "Pending"
                    and item.hunted_id
                ):
                    missing_row_polls[item.index] = missing_row_polls.get(item.index, 0) + 1
                    if missing_row_polls[item.index] >= 2 and resubmit_counts.get(item.index, 0) < 1:
                        resubmit_counts[item.index] = resubmit_counts.get(item.index, 0) + 1
                        missing_row_polls[item.index] = 0
                        payload = self._build_submission_payload(
                            item.patient,
                            item.routing,
                            item.hunted_id,
                            item.id_source or "resubmit",
                        )
                        try:
                            item.submission = call_vcp_with_expiry_recovery(
                                lambda pl=payload: self.vcp_backend.submit_search(pl),
                                f"resubmit_{item.index}",
                            )
                            item.submission.patient_first_name = item.patient.first_name
                            item.submission.patient_last_name = item.patient.last_name
                            self.logger.log_session_event(
                                "vcp_resubmitted_missing_row",
                                attempt=poll_attempts,
                                item_index=item.index,
                            )
                        except (SignInFailedError, WrongStoreLocationError):
                            raise
                        except VcpMemberNotFoundError as exc:
                            item.raw_portal_text = str(exc) or self.vcp_backend.capture_raw_page_text()
                            item.final_result = evaluate_verification(
                                item.patient,
                                [],
                                verification_date=self.verification_date,
                                routing=item.routing,
                                pre_flags=item.flags,
                                raw_portal_text=item.raw_portal_text,
                                primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                                tried_ids=item.tried_ids,
                            )
                            self._finalize_and_log_item(item)
                            detail_extracted_indices.add(item.index)
                            continue
                        except Exception as exc:
                            if "portal_error" not in item.flags:
                                item.flags.append("portal_error")
                            item.raw_portal_text = (
                                f"Resubmit error: {exc}\n\n"
                                f"{self.vcp_backend.capture_raw_page_text()}"
                            )
                            detail_extracted_indices.add(item.index)
                            continue

                if item.submission.status == "Completed":
                    try:
                        plans = call_vcp_with_expiry_recovery(
                            lambda s=item.submission, r=item.routing: self.vcp_backend.extract_completed_detail(s, r),
                            f"extract_detail_{item.index}",
                        )
                        item.extracted_plans = plans
                        # Fill member_id from hunted_id if VCP detail omitted it or showed placeholder zeros (e.g. Insurance Id: N/A or 0000)
                        for p in plans:
                            has_zero_id = bool(p.member_id and set(p.member_id.strip()) == {"0"})
                            hunted_nonzero = bool(item.hunted_id and set(item.hunted_id.strip()) != {"0"})
                            if (not p.member_id or has_zero_id) and hunted_nonzero:
                                p.member_id = item.hunted_id
                        # Verify portal last-name match (including comma-less multi-word last names)
                        for p in plans:
                            if p.portal_last_name and _norm_last(p.portal_last_name) != _norm_last(item.patient.last_name):
                                combined_name = " ".join(
                                    x for x in (p.portal_first_name or "", p.portal_last_name) if x
                                ).strip()
                                pat_last_norm = _norm_last(item.patient.last_name)
                                comb_toks = combined_name.split()
                                matched_multi = False
                                if pat_last_norm and len(comb_toks) >= 2:
                                    for split_idx in range(1, len(comb_toks)):
                                        if _norm_last(" ".join(comb_toks[split_idx:])) == pat_last_norm:
                                            p.portal_first_name = " ".join(comb_toks[:split_idx])
                                            p.portal_last_name = " ".join(comb_toks[split_idx:])
                                            matched_multi = True
                                            break
                                if not matched_multi and not self._row_matches_patient(
                                    item.patient.first_name,
                                    item.patient.last_name,
                                    p.portal_first_name,
                                    p.portal_last_name,
                                ):
                                    if "last_name_mismatch" not in item.flags:
                                        item.flags.append("last_name_mismatch")
                                    item.raw_portal_text = self.vcp_backend.capture_raw_page_text()
                    except (SignInFailedError, WrongStoreLocationError):
                        raise
                    except VersantDownError as exc:
                        if "versant_down" not in item.flags:
                            item.flags.append("versant_down")
                        item.raw_portal_text = str(exc) or self.vcp_backend.capture_raw_page_text()
                    except PortalParseError as exc:
                        if "unclassifiable_portal_result" not in item.flags:
                            item.flags.append("unclassifiable_portal_result")
                        item.raw_portal_text = exc.raw_text or self.vcp_backend.capture_raw_page_text()
                    except Exception as exc:
                        if "portal_error" not in item.flags:
                            item.flags.append("portal_error")
                        item.raw_portal_text = f"Detail error: {exc}\n\n{self.vcp_backend.capture_raw_page_text()}"
                    detail_extracted_indices.add(item.index)

            still_pending = [
                it
                for it in to_poll
                if it.final_result is None
                and it.submission is not None
                and it.submission.status == "Pending"
                and it.index not in detail_extracted_indices
            ]
            if not still_pending:
                break

            if self.max_poll_attempts is not None and poll_attempts >= self.max_poll_attempts:
                break

            remaining_sec = poll_deadline - self.clock_fn()
            if remaining_sec <= 0:
                break

            wait_sec = min(self.poll_interval_sec, max(0.0, remaining_sec))
            if wait_sec > 0:
                self.sleep_fn(wait_sec)

        # Phase 3: Eyefinity fallback for VSP whenever VCP says not eligible (date or not)
        #          or VCP returned no plan record (§2.6, §3.4, §3.5)
        eyefinity_signed_in = False
        for item in to_poll:
            if item.final_result is not None:
                continue
            assert item.flags is not None
            plans = item.extracted_plans or []
            vision_plans = [
                p for p in plans if not is_occupational_plan(p.plan_name, p.benefit_level)
            ]

            if self._should_trigger_eyefinity_fallback(item, vision_plans):
                if self.eyefinity_backend is not None:
                    try:
                        if not eyefinity_signed_in:
                            ef_auth = self.eyefinity_backend.ensure_signed_in()
                            self.logger.log_session_event("eyefinity_signed_in", **ef_auth)
                            eyefinity_signed_in = True

                        ef_req = self._build_eyefinity_request(item, vision_plans)
                        ef_res = self.eyefinity_backend.lookup_exam_by_subscriber(ef_req)
                        item.eyefinity_used = True
                        item.flags.append("eyefinity_checked")

                        if ef_res.found and ef_res.exam_eligible:
                            # §2.6 items 4 & 5: Exam copay ONLY, NO reimbursement, NO frame/SV/CLS, TAB/SSN ID
                            sub_name = ef_res.subscriber_name or (
                                vision_plans[0].subscriber if vision_plans else None
                            )
                            sub_dob = ef_res.subscriber_dob or (
                                vision_plans[0].subscriber_dob if vision_plans else item.patient.subscriber_dob
                            )
                            item.extracted_plans = [
                                PlanBenefit(
                                    plan_name="VSP",
                                    member_id=item.hunted_id or "",
                                    auth_id=None,
                                    subscriber=sub_name,
                                    subscriber_dob=sub_dob,
                                    exam=ExamBenefit(
                                        eligible=True,
                                        copay=ef_res.exam_copay if ef_res.exam_copay is not None else 0,
                                        reimbursement=None,
                                        next_eligible=None,
                                    ),
                                    frame=None,
                                    sv=None,
                                    contacts=None,
                                    verified_via="Eyefinity",
                                )
                            ]
                        elif ef_res.found and not ef_res.exam_eligible:
                            if vision_plans:
                                if ef_res.next_eligible:
                                    vision_plans[0].exam.next_eligible = ef_res.next_eligible
                            elif ef_res.next_eligible:
                                item.extracted_plans = [
                                    PlanBenefit(
                                        plan_name="VSP",
                                        member_id=item.hunted_id or "",
                                        exam=ExamBenefit(
                                            eligible=False,
                                            copay=ef_res.exam_copay,
                                            next_eligible=ef_res.next_eligible,
                                        ),
                                        verified_via="Eyefinity",
                                    )
                                ]
                    except Exception as exc:
                        if "portal_error" not in item.flags:
                            item.flags.append("portal_error")
                        item.raw_portal_text = f"Eyefinity fallback error: {exc}"

            item.final_result = evaluate_verification(
                item.patient,
                item.extracted_plans or [],
                verification_date=self.verification_date,
                routing=item.routing,
                vcp_submission=item.submission,
                hunted_id=item.hunted_id,
                pre_flags=item.flags,
                raw_portal_text=item.raw_portal_text,
                primary_dob_four_digit_year=self.primary_dob_four_digit_year,
                tried_ids=item.tried_ids,
            )
            self._finalize_and_log_item(item)

        if self.state_store is not None:
            self.state_store.save()

        return [it.final_result for it in items if it.final_result is not None]

    @staticmethod
    def _normalize_request_status(raw_status: str) -> str:
        low = raw_status.strip().lower()
        if low in {"completed", "complete"}:
            return "Completed"
        if low in {"incomplete"}:
            return "Incomplete"
        if low in {"pending", "in process", "in progress", "submitted", "processing", "queued"}:
            return "Pending"
        return raw_status.strip() or "Pending"

    @staticmethod
    def _row_matches_patient(
        first_name: str,
        last_name: str,
        row_first: str | None,
        row_last: str | None,
    ) -> bool:
        pat_last = _norm_last(last_name)
        if _norm_last(row_last) == pat_last and first_name_compatible(first_name, row_first):
            return True
        # Live VCP Submitted Request renders column 3 as `Last First` without a comma
        # (e.g. `Ellis Jordan`, `Rivera Gomez Alex`).
        if _norm_last(row_first) == pat_last and first_name_compatible(first_name, row_last):
            return True
        combined = " ".join(p for p in ((row_first or "").strip(), (row_last or "").strip()) if p)
        if combined:
            norm_comb = " ".join(re.sub(r"[^a-z0-9\s]", " ", combined.lower()).split())
            if norm_comb.startswith(pat_last + " "):
                rem_first = norm_comb[len(pat_last) + 1 :].strip()
                if first_name_compatible(first_name, rem_first):
                    return True
            if norm_comb.endswith(" " + pat_last):
                rem_first = norm_comb[: -(len(pat_last) + 1)].strip()
                if first_name_compatible(first_name, rem_first):
                    return True
        return False

    @staticmethod
    def _match_submitted_row(
        item: _PatientWorkItem, rows: list[SubmittedRequestSummary]
    ) -> SubmittedRequestSummary | None:
        assert item.submission is not None
        if item.submission.submission_id:
            sid_matches = [
                r
                for r in rows
                if r.submission_id and r.submission_id.strip() == item.submission.submission_id.strip()
            ]
            if len(sid_matches) == 1:
                return sid_matches[0]
            for r in sid_matches:
                if AssignmentBatchRunner._row_matches_patient(
                    item.patient.first_name,
                    item.patient.last_name,
                    r.patient_first_name,
                    r.patient_last_name,
                ):
                    return r
            if sid_matches:
                return sid_matches[0]
        # Fallback match by patient last + compatible first name if VCP didn't show a numeric ID on submit
        for r in rows:
            if AssignmentBatchRunner._row_matches_patient(
                item.patient.first_name,
                item.patient.last_name,
                r.patient_first_name,
                r.patient_last_name,
            ):
                if not item.submission.submission_id and r.submission_id:
                    item.submission.submission_id = r.submission_id
                return r
        return None

    @staticmethod
    def _parse_submitted_row_sort_key(
        row: SubmittedRequestSummary, row_index: int
    ) -> tuple[datetime, int, int]:
        dt_val = datetime.min
        raw = row.raw_text or ""
        m_dt = re.search(
            r"(\d{1,2}/\d{1,2}/\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?)",
            raw,
            re.IGNORECASE,
        )
        if m_dt:
            dt_str = " ".join(m_dt.group(1).split())
            for fmt in (
                "%m/%d/%Y %I:%M:%S %p",
                "%m/%d/%Y %H:%M:%S",
                "%m/%d/%Y %I:%M %p",
                "%m/%d/%Y %H:%M",
                "%m/%d/%Y",
            ):
                try:
                    dt_val = datetime.strptime(dt_str, fmt)
                    break
                except ValueError:
                    continue
        m_sid = re.search(r"\d+", row.submission_id or "")
        sid_num = int(m_sid.group(0)) if m_sid else 0
        return (dt_val, sid_num, -row_index)

    @classmethod
    def _find_newest_existing_submitted_row(
        cls,
        item: _PatientWorkItem,
        rows: list[SubmittedRequestSummary],
    ) -> SubmittedRequestSummary | None:
        canon = item.routing.canonical_carrier.lower()
        opt = (item.routing.vcp_carrier_option or "").lower()
        candidates: list[tuple[tuple[datetime, int, int], SubmittedRequestSummary]] = []
        for idx, r in enumerate(rows):
            norm_status = cls._normalize_request_status(r.status)
            if norm_status not in {"Pending", "Completed"}:
                continue
            if not cls._row_matches_patient(
                item.patient.first_name,
                item.patient.last_name,
                r.patient_first_name,
                r.patient_last_name,
            ):
                continue
            rc = (r.carrier or "").strip().lower()
            if rc:
                carrier_ok = (
                    canon in rc
                    or (bool(opt) and opt in rc)
                    or (canon == "metlife" and "vsp" in rc)
                )
                if not carrier_ok:
                    continue
            candidates.append((cls._parse_submitted_row_sort_key(r, idx), r))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]

    @staticmethod
    def _should_trigger_eyefinity_fallback(
        item: _PatientWorkItem, vision_plans: list[PlanBenefit]
    ) -> bool:
        """§2.6, §3.4, §3.5: VSP only, Completed VCP result, any VCP exam not eligible (or VCP miss)."""
        if not item.routing.is_vsp:
            return False
        if item.submission is None or item.submission.status != "Completed":
            return False
        if item.flags and any(
            f in {"versant_down", "dob_mismatch", "portal_error", "unclassifiable_portal_result"}
            for f in item.flags
        ):
            return False

        # If VCP found an eligible exam -> NEVER run Eyefinity
        if any(p.exam.eligible for p in vision_plans):
            return False

        # Trigger whenever VCP says VSP not eligible (with or without next_eligible date)
        # OR VCP returned no plan record at all for VSP
        return True

    @staticmethod
    def _build_eyefinity_request(
        item: _PatientWorkItem, vision_plans: list[PlanBenefit]
    ) -> EyefinitySearchRequest:
        """§2.6 item 3: Search Eyefinity by the PRIMARY SUBSCRIBER, NOT the patient directly."""
        pat = item.patient
        dos = pat.appointment_date or date.today()

        sub_first = pat.subscriber_first_name
        sub_last = pat.subscriber_last_name
        sub_dob = pat.subscriber_dob

        # Also check if VCP detail named a subscriber
        if (not sub_first or not sub_last) and vision_plans and vision_plans[0].subscriber:
            raw_sub = vision_plans[0].subscriber
            if raw_sub and raw_sub.strip().lower() != "self":
                if "," in raw_sub:
                    sl, sf = raw_sub.split(",", 1)
                    sub_last = sub_last or sl.strip()
                    sub_first = sub_first or sf.strip()
                else:
                    toks = raw_sub.split()
                    if len(toks) >= 2:
                        sub_first = sub_first or " ".join(toks[:-1])
                        sub_last = sub_last or toks[-1]
            if sub_dob is None and vision_plans[0].subscriber_dob and not vision_plans[0].subscriber_dob_is_default_1900:
                sub_dob = vision_plans[0].subscriber_dob

        # If patient IS the primary subscriber (self), subscriber search uses patient's own info
        if not sub_first or not sub_last:
            sub_first = pat.first_name.strip()
            sub_last = pat.last_name.strip()
            sub_dob = sub_dob or pat.dob

        raw_ssn = (pat.subscriber_ssn_last4 or pat.ssn_last4 or "").strip() or None
        if raw_ssn and not (len(raw_ssn) == 4 and raw_ssn.isdigit()):
            raw_ssn = None
        if raw_ssn is None and item.hunted_id and len(item.hunted_id) == 4 and item.hunted_id.isdigit():
            raw_ssn = item.hunted_id
        sub_member_id = (pat.member_id or "").strip() or (
            item.hunted_id if item.hunted_id and item.hunted_id != raw_ssn else None
        )

        return EyefinitySearchRequest(
            subscriber_first_name=sub_first,
            subscriber_last_name=sub_last,
            subscriber_dob=sub_dob,
            subscriber_ssn_last4=raw_ssn,
            subscriber_member_id=sub_member_id,
            patient_first_name=pat.first_name.strip(),
            patient_last_name=pat.last_name.strip(),
            patient_dob=pat.dob,
            dos=dos,
        )

    def _finalize_and_log_item(self, item: _PatientWorkItem) -> None:
        assert item.final_result is not None
        elapsed_ms = int((time.monotonic() - item.started_monotonic) * 1000)
        occ_ignored = [
            p.plan_name
            for p in (item.extracted_plans or [])
            if is_occupational_plan(p.plan_name, p.benefit_level)
        ]

        if self.state_store is not None:
            self.state_store.update_from_result(item.patient, item.final_result)

        self.logger.log_patient(
            PatientRunLogEntry(
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
                patient=item.patient.tab_display_name,
                carrier=item.final_result.carrier,
                search_inputs=item.payload.to_log_dict() if item.payload else {},
                submission_id=item.submission.submission_id if item.submission else None,
                submitted_at=item.submission.submitted_at if item.submission else None,
                status_transitions=(
                    list(item.submission.status_transitions) if item.submission else []
                ),
                occupational_plans_ignored=occ_ignored,
                eyefinity_fallback_used=item.eyefinity_used,
                result=item.final_result,
                elapsed_ms=elapsed_ms,
            )
        )


class PlaywrightVcpBackend:
    """Playwright browser implementation for Luxottica Vision Care Portal (VCP, §1–§3)."""

    def __init__(
        self,
        page: Any,
        *,
        selectors: VcpSelectors = DEFAULT_VCP_SELECTORS,
        expected_store_header: str = "TARGET OPTICAL - 9669",
        pause_prompt_fn: Callable[[str], None] | None = None,
        settle_timeout_ms: int = 10_000,
        vault: CredentialVault | None = None,
    ) -> None:
        self.page = page
        self.selectors = selectors
        self.expected_store_header = expected_store_header
        self.pause_prompt_fn = pause_prompt_fn or self._default_terminal_pause
        self.settle_timeout_ms = settle_timeout_ms
        self.vault = vault
        self._submitted_date_span: tuple[date, date] | None = None

    def set_submitted_date_span(self, span_start: date, span_end: date) -> None:
        """Set the 6-day Submitted Requests filter window used by refresh_submitted_requests()."""
        self._submitted_date_span = (span_start, span_end)

    @staticmethod
    def _default_terminal_pause(message: str) -> None:
        print(f"\n[OPERATOR ACTION REQUIRED] {message}")
        input("Press ENTER here once sign-in / Store ID entry / challenge is complete... ")

    def _find_locator(self, selector: str) -> Any:
        """Return locator from main page or the first matching iframe (VCP renders pages in iframes)."""
        loc = self.page.locator(selector)
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            pass
        for frame in getattr(self.page, "frames", []):
            try:
                floc = frame.locator(selector)
                if floc.count() > 0:
                    return floc
            except Exception:
                continue
        return loc

    def _any_visible(self, selector: str) -> bool:
        if not selector:
            return False
        loc = self._find_locator(selector)
        count = loc.count()
        for i in range(count):
            if loc.nth(i).is_visible():
                return True
        return False

    def _page_needs_auth(self) -> bool:
        return self._any_visible(self.selectors.login_form_selector)

    def _header_text(self) -> str:
        loc = self._find_locator(self.selectors.store_header_selector)
        texts: list[str] = []
        for i in range(min(loc.count(), 5)):
            try:
                el = loc.nth(i)
                if el.is_visible():
                    texts.append(el.inner_text().strip())
            except Exception:
                continue
        return "\n".join(texts)

    def _verify_store_header(self) -> None:
        """§1.1: Verify header reads `TARGET OPTICAL - 9669`; stop immediately if signed into wrong store."""
        hdr = self._header_text()
        if self.expected_store_header.lower() in hdr.lower():
            return
        other_store = re.search(r"TARGET\s+OPTICAL\s*-\s*\d+", hdr, re.IGNORECASE)
        if other_store:
            raise WrongStoreLocationError(
                f"Signed in to wrong store location ({other_store.group(0)!r}); expected {self.expected_store_header!r} (§1.1)."
            )
        raise SignInFailedError(
            f"Expected store header {self.expected_store_header!r} not found after sign-in."
        )

    def _check_versant_outage(self, is_versant_carrier: bool) -> None:
        if not is_versant_carrier:
            return
        raw_low = self.capture_raw_page_text().lower()
        for pat in self.selectors.versant_down_text_patterns:
            if pat.lower() in raw_low:
                raise VersantDownError(f"Versant outage detected on page: {pat!r}")

    def _iter_scopes(self) -> list[Any]:
        scopes: list[Any] = [self.page]
        for frame in getattr(self.page, "frames", []):
            if frame is not self.page:
                scopes.append(frame)
        return scopes

    def _fill_first_visible(self, selector: str, value: str) -> bool:
        if not selector or not value:
            return False
        for scope in self._iter_scopes():
            try:
                loc = scope.locator(selector)
                for i in range(loc.count()):
                    el = loc.nth(i)
                    if el.is_visible() and el.is_enabled():
                        el.fill(value)
                        return True
            except Exception:
                continue
        return False

    def _click_first_visible(self, selector: str) -> bool:
        if not selector:
            return False
        for scope in self._iter_scopes():
            try:
                loc = scope.locator(selector)
                for i in range(loc.count()):
                    el = loc.nth(i)
                    if el.is_visible() and el.is_enabled():
                        el.click()
                        return True
            except Exception:
                continue
        return False

    def _wait_for_vcp_post_login_transition(self, timeout_sec: float) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=1000)
            except Exception:
                pass
            try:
                if self.expected_store_header.lower() in self._header_text().lower():
                    return
                if self._any_visible(self.selectors.post_login_store_input_selector):
                    return
                if self._any_visible(self.selectors.challenge_selector):
                    return
                if not self._page_needs_auth():
                    self._wait_for_settle()
                    return
            except Exception:
                pass
            time.sleep(0.25)

    def _attempt_vault_login(self) -> bool:
        """Auto-fill VCP login and optional Store ID from Keychain without printing/logging secrets."""
        if self.vault is None:
            return False
        try:
            creds = self.vault.load_vcp()
        except VaultError:
            return False
        if creds is None:
            return False

        acted = False
        if self._any_visible(self.selectors.login_password_selector) or self._any_visible(
            self.selectors.login_username_selector
        ):
            user_filled = self._fill_first_visible(self.selectors.login_username_selector, creds.lux_id)
            pass_filled = self._fill_first_visible(self.selectors.login_password_selector, creds.password)
            if creds.store_id:
                self._fill_first_visible(self.selectors.login_store_id_selector, creds.store_id)
            if user_filled or pass_filled:
                acted = True
                if not self._click_first_visible(self.selectors.login_submit_selector):
                    try:
                        pwd_loc = self._find_locator(self.selectors.login_password_selector)
                        if pwd_loc.count() > 0:
                            pwd_loc.first.press("Enter")
                    except Exception:
                        pass
                self._wait_for_vcp_post_login_transition(
                    min(self.settle_timeout_ms / 1000.0, 15.0)
                )

        # If authenticated but VCP still prompts for Store ID (#storeExternalID + #setStore), set it.
        if (
            creds.store_id
            and self.expected_store_header.lower() not in self._header_text().lower()
            and self._any_visible(self.selectors.post_login_store_input_selector)
        ):
            if self._fill_first_visible(self.selectors.post_login_store_input_selector, creds.store_id):
                acted = True
                self._click_first_visible(self.selectors.post_login_store_submit_selector)
                store_deadline = time.monotonic() + min(self.settle_timeout_ms / 1000.0, 10.0)
                while time.monotonic() < store_deadline:
                    try:
                        self.page.wait_for_load_state("domcontentloaded", timeout=1000)
                        if self.expected_store_header.lower() in self._header_text().lower():
                            break
                        if not self._any_visible(self.selectors.post_login_store_input_selector):
                            break
                    except Exception:
                        pass
                    time.sleep(0.25)

        return acted

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        if not self.selectors.confirmed_on_live_run:
            raise UnconfirmedSelectorsError(
                "VCP [TO CONFIRM] selectors have not been verified yet (§5). "
                "Run `python3 verify_assignment.py --discover` with operator supervision first, "
                "then update `assignment_verifier/selectors.py` and `SPEC.md`."
            )

        self.page.goto(self.selectors.start_url, wait_until="domcontentloaded")
        challenge_seen = False

        needs_auth = (
            self._page_needs_auth()
            or self.expected_store_header.lower() not in self._header_text().lower()
        )
        if needs_auth and self.vault is not None and not self._any_visible(self.selectors.challenge_selector):
            self._attempt_vault_login()
            needs_auth = (
                self._page_needs_auth()
                or self.expected_store_header.lower() not in self._header_text().lower()
            )

        # PAUSE POINT 1 (§1.2): Manual fallback if no Keychain credentials, challenge appeared, or auto-login incomplete
        if needs_auth:
            if self._any_visible(self.selectors.challenge_selector):
                challenge_seen = True
            self.pause_prompt_fn(
                "Sign in to VCP in the browser window (enter 6-digit Lux ID, vault password, "
                "and 4-digit Store ID manually per §1.2)."
            )
            if self._any_visible(self.selectors.challenge_selector):
                challenge_seen = True
                self.pause_prompt_fn("Complete the VCP verification challenge in the browser.")

        self._verify_store_header()
        return {
            "challenge_observed": challenge_seen,
            "is_retry": is_retry,
            "current_url": self.page.url,
        }

    def logout_and_reset_for_relogin(self) -> None:
        if self.selectors.logout_selector:
            loc = self._find_locator(self.selectors.logout_selector)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click()
                self.page.wait_for_load_state("domcontentloaded")
                return
        self.page.context.clear_cookies()

    def _wait_for_settle(self) -> None:
        self.page.wait_for_load_state("domcontentloaded")
        if self.selectors.loading_spinner_selector:
            sp = self._find_locator(self.selectors.loading_spinner_selector)
            if sp.count() > 0:
                sp.first.wait_for(state="hidden", timeout=self.settle_timeout_ms)

    def _check_session_valid(self) -> None:
        if self._page_needs_auth():
            raise SessionExpiredError("Redirected to VCP login form mid-batch (§1.2 PAUSE POINT 2).")

    def _fill_if_present(self, selector: str, value: str) -> None:
        if not selector:
            return
        loc = self._find_locator(selector)
        for i in range(loc.count()):
            el = loc.nth(i)
            if el.is_visible() and el.is_enabled() and el.is_editable():
                try:
                    cur_val = el.input_value() or ""
                except Exception:
                    cur_val = ""
                el.fill(value)
                after = (el.input_value() or "").strip() if value else ""
                if value and (
                    after == ""
                    or "_" in after
                    or (value.isdigit() and after != value)
                ):
                    el.click()
                    el.press("Home")
                    self.page.keyboard.type(value)
                return

    def submit_search(self, payload: VcpSubmissionPayload) -> VcpSubmissionInfo:
        self._check_session_valid()
        dismiss_loc = self._find_locator(".ui-dialog-titlebar-close, input#close")
        for i in range(dismiss_loc.count()):
            el = dismiss_loc.nth(i)
            try:
                if el.is_visible() and el.is_enabled():
                    el.click()
                    self._wait_for_overlay_hidden(timeout_sec=5.0)
            except Exception:
                continue
        self._wait_for_overlay_hidden(timeout_sec=20.0)
        if self.selectors.new_request_nav_selector:
            try:
                self._find_locator(self.selectors.new_request_nav_selector).first.click(timeout=5000)
            except Exception:
                if "luxotticavisioncareportal.com" in (getattr(self.page, "url", "") or "").lower():
                    self.page.goto(
                        "https://luxotticavisioncareportal.com/luxvisioncare/membersearch.emvc",
                        wait_until="domcontentloaded",
                    )
                else:
                    raise
            self._wait_for_settle()
            self._check_session_valid()

        # Select carrier (wait for AJAX options on live VCP, then click Select2 UI or native <select>)
        if self.selectors.carrier_select_selector:
            def _wait_for_carrier_combo() -> Any:
                loc = self._find_locator(self.selectors.carrier_select_selector)
                opt_deadline = time.monotonic() + min(self.settle_timeout_ms / 1000.0, 10.0)
                while time.monotonic() < opt_deadline:
                    try:
                        if loc.count() > 0 and loc.first.locator("option").count() > 1:
                            return loc.first
                    except Exception:
                        pass
                    time.sleep(0.2)
                return loc.first if loc.count() > 0 else None

            sel = _wait_for_carrier_combo()
            if sel is None:
                # Session kick or stuck on another VCP tab: re-verify session and reload Search page once
                self._check_session_valid()
                if "luxotticavisioncareportal.com" in (getattr(self.page, "url", "") or "").lower():
                    self.page.goto(
                        "https://luxotticavisioncareportal.com/luxvisioncare/membersearch.emvc",
                        wait_until="domcontentloaded",
                    )
                    self._wait_for_settle()
                    self._check_session_valid()
                    sel = _wait_for_carrier_combo()
                if sel is None:
                    raise SessionExpiredError(
                        f"VCP carrier dropdown ({self.selectors.carrier_select_selector}) not present on page."
                    )

            options_txt = sel.inner_text()
            if (
                payload.canonical_carrier == "MetLife"
                and "metlife" not in options_txt.lower()
            ):
                raise NoMatchingMetLifePlanError("MetLife not listed in VCP carrier options")
            target_opt = payload.vcp_carrier_option
            matched_opt = sel.evaluate(
                """(el, target) => {
                    const opts = Array.from(el.options || []);
                    const exact = opts.find(o => (o.text || '').trim() === target);
                    if (exact) return { value: exact.value, text: exact.text.trim() };
                    const low = target.toLowerCase();
                    const ci = opts.find(o => (o.text || '').trim().toLowerCase() === low);
                    return ci ? { value: ci.value, text: ci.text.trim() } : null;
                }""",
                target_opt,
            )
            if matched_opt and matched_opt.get("value"):
                if sel.is_visible():
                    sel.select_option(value=matched_opt["value"])
                    sel.evaluate("el => el.dispatchEvent(new Event('change', { bubbles: true }))")
                else:
                    s2_choice = self._find_locator(".select2-choice")
                    selected_via_ui = False
                    if s2_choice.count() > 0 and s2_choice.first.is_visible():
                        s2_choice.first.click()
                        res_items = self._find_locator(".select2-results li")
                        target_text = matched_opt["text"].strip().lower()
                        for idx in range(res_items.count()):
                            li = res_items.nth(idx)
                            if li.inner_text().strip().lower() == target_text:
                                li.click()
                                selected_via_ui = True
                                break
                    if not selected_via_ui:
                        sel.evaluate(
                            """(el, val) => {
                                el.value = val;
                                if (window.jQuery) {
                                    const $el = window.jQuery(el);
                                    if (typeof $el.select2 === 'function') $el.select2('val', val, true);
                                    $el.val(val).trigger('change');
                                }
                                el.dispatchEvent(new Event('change', { bubbles: true }));
                            }""",
                            matched_opt["value"],
                        )
            else:
                raise PortalParseError(
                    f"Carrier option {target_opt!r} not found in VCP carrier dropdown."
                )
            self._wait_for_settle()
            # Give VCP's carrier-change JS a brief moment to toggle dependent/Employer/SSN fields
            if not sel.is_visible():
                time.sleep(0.5)

        # §1.3 & §3.16: Check if MetLife has no matching plan in plan dropdown
        if payload.canonical_carrier == "MetLife" and self.selectors.plan_select_selector:
            psel = self._find_locator(self.selectors.plan_select_selector)
            if psel.count() > 0:
                valid_opts = psel.first.evaluate(
                    """el => Array.from(el.options || [])
                        .map(o => (o.text || '').trim())
                        .filter(t => t && !/^(select|none|--)/i.test(t))"""
                )
                if not valid_opts:
                    raise NoMatchingMetLifePlanError("No matching MetLife plan listed in VCP")

        # Set Customer-Same-As-Subscriber radio BEFORE filling Employer / Subscriber / SSN fields,
        # because live VCP reveals #Employer and subscriber fields only after clicking the radio.
        if payload.is_dependent:
            if self.selectors.is_dependent_selector:
                dep_loc = self._find_locator(self.selectors.is_dependent_selector)
                if dep_loc.count() > 0 and dep_loc.first.is_visible() and dep_loc.first.is_enabled():
                    dep_first = dep_loc.first
                    if dep_first.get_attribute("type") in {"checkbox", "radio"}:
                        dep_first.check()
                    else:
                        dep_first.click()
                    time.sleep(0.2)
        elif self.selectors.subscriber_same_as_customer_yes_selector:
            yes_loc = self._find_locator(self.selectors.subscriber_same_as_customer_yes_selector)
            if yes_loc.count() > 0 and yes_loc.first.is_visible() and yes_loc.first.is_enabled():
                yes_first = yes_loc.first
                if yes_first.get_attribute("type") in {"checkbox", "radio"}:
                    yes_first.check()
                else:
                    yes_first.click()
                time.sleep(0.2)

        self._fill_if_present(self.selectors.patient_first_name_selector, payload.patient_first_name)
        self._fill_if_present(self.selectors.patient_last_name_selector, payload.patient_last_name)
        self._fill_if_present(
            self.selectors.patient_dob_selector, payload.patient_dob.strftime("%m/%d/%Y")
        )

        # Fill Member ID (#insurance) or SSN last-4 (#lastSsn) + Not Available checkbox appropriately
        na_sel = getattr(self.selectors, "insurance_not_available_selector", "")
        na_loc = self._find_locator(na_sel) if na_sel else None
        if not payload.member_id_or_last4:
            # Name + DOB fallback (e.g. non-VSP Spectera/UHC when ID returned No Member found)
            if na_loc is not None and na_loc.count() > 0 and na_loc.first.is_visible() and na_loc.first.is_enabled():
                na_loc.first.check()
            self._fill_if_present(self.selectors.member_id_selector, "")
            self._fill_if_present(self.selectors.ssn_last4_selector, payload.ssn_last4 or "")
        elif len(payload.member_id_or_last4) == 4 and payload.member_id_or_last4.isdigit() and self.selectors.ssn_last4_selector:
            if na_loc is not None and na_loc.count() > 0 and na_loc.first.is_visible() and na_loc.first.is_enabled():
                na_loc.first.check()
            else:
                self._fill_if_present(self.selectors.member_id_selector, "")
            self._fill_if_present(self.selectors.ssn_last4_selector, payload.member_id_or_last4)
        else:
            if na_loc is not None and na_loc.count() > 0 and na_loc.first.is_visible() and na_loc.first.is_enabled():
                if na_loc.first.is_checked():
                    na_loc.first.uncheck()
            ssn_val = payload.ssn_last4 or ""
            if not ssn_val and payload.canonical_carrier == "VSP":
                m_tail4 = re.search(r"(\d{4})$", payload.member_id_or_last4 or "")
                if m_tail4:
                    ssn_val = m_tail4.group(1)
            self._fill_if_present(self.selectors.ssn_last4_selector, ssn_val)
            self._fill_if_present(self.selectors.member_id_selector, payload.member_id_or_last4)

        if payload.is_dependent:
            self._fill_if_present(
                self.selectors.subscriber_first_name_selector, payload.subscriber_first_name or ""
            )
            self._fill_if_present(
                self.selectors.subscriber_last_name_selector, payload.subscriber_last_name or ""
            )
            self._fill_if_present(
                self.selectors.subscriber_dob_selector,
                payload.subscriber_dob.strftime("%m/%d/%Y") if payload.subscriber_dob else "01/01/1900",
            )
            dep_ssn = payload.ssn_last4 or (
                payload.member_id_or_last4
                if len(payload.member_id_or_last4) == 4 and payload.member_id_or_last4.isdigit()
                else ""
            )
            if self.selectors.subscriber_ssn_last4_selector and dep_ssn:
                self._fill_if_present(self.selectors.subscriber_ssn_last4_selector, dep_ssn)

        self._fill_if_present(self.selectors.subscriber_employer_selector, payload.subscriber_employer)
        self._fill_if_present(
            self.selectors.date_span_start_selector, payload.span_start.strftime("%m/%d/%Y")
        )
        self._fill_if_present(
            self.selectors.date_span_end_selector, payload.span_end.strftime("%m/%d/%Y")
        )

        # Guard against carrier-change JS clearing visible name inputs before submit (e.g. Spectera)
        def _refill_if_visible_empty(selector: str, value: str) -> None:
            if not selector or not value:
                return
            loc = self._find_locator(selector)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    if el.is_visible() and el.is_enabled() and el.is_editable():
                        if not (el.input_value() or "").strip():
                            el.fill(value)
                except Exception:
                    continue

        _refill_if_visible_empty(self.selectors.patient_last_name_selector, payload.patient_last_name)
        if not payload.is_dependent:
            _refill_if_visible_empty(self.selectors.subscriber_first_name_selector, payload.patient_first_name)
            _refill_if_visible_empty(self.selectors.subscriber_last_name_selector, payload.patient_last_name)

        self._find_locator(self.selectors.submit_request_selector).first.click()
        popup_pairs = (
            (self.selectors.assignment_popup_selector, self.selectors.assignment_popup_submit_selector),
            (self.selectors.superior_popup_selector, self.selectors.superior_popup_submit_selector),
            (self.selectors.uhc_popup_selector, self.selectors.uhc_popup_submit_selector),
        )
        has_any_popup = any(
            pop_sel and self._find_locator(pop_sel).count() > 0 for pop_sel, _ in popup_pairs
        )
        if has_any_popup:
            wait_deadline = time.monotonic() + 5.0
            clicked_popup = False
            while time.monotonic() < wait_deadline:
                # Check if #UHCpopup opened (multiple members found -> phone number required)
                if self.selectors.uhc_popup_selector:
                    uhc_loc = self._find_locator(self.selectors.uhc_popup_selector)
                    if uhc_loc.count() > 0 and uhc_loc.first.is_visible():
                        cancel_loc = self._find_locator("#UHCPhoneCancel")
                        if cancel_loc.count() > 0 and cancel_loc.first.is_visible():
                            cancel_loc.first.click()
                            self._wait_for_overlay_hidden()
                        raise PortalParseError(
                            "UHC/Spectera multiple members found; phone number required"
                        )

                for pop_sel, btn_sel in popup_pairs[:2]:
                    if pop_sel and btn_sel:
                        pop_loc = self._find_locator(pop_sel)
                        btn_loc = self._find_locator(btn_sel)
                        if (
                            pop_loc.count() > 0
                            and pop_loc.first.is_visible()
                            and btn_loc.count() > 0
                            and btn_loc.first.is_visible()
                            and btn_loc.first.is_enabled()
                        ):
                            btn_loc.first.click()
                            clicked_popup = True
                            break
                if clicked_popup:
                    break

                err_loc = self._find_locator("#errorDiv, .errorHome")
                err_visible = False
                for ei in range(err_loc.count()):
                    if err_loc.nth(ei).is_visible() and err_loc.nth(ei).inner_text().strip():
                        err_visible = True
                        break
                if err_visible:
                    break
                time.sleep(0.15)

            if clicked_popup:
                self._wait_for_overlay_hidden(timeout_sec=20.0)
                try:
                    self.page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
                self._wait_for_overlay_hidden(timeout_sec=20.0)
        self._wait_for_settle()
        self._check_session_valid()
        self._check_versant_outage(payload.canonical_carrier in {"Davis", "Superior"})

        err_loc = self._find_locator("#errorDiv, .errorHome")
        for ei in range(err_loc.count()):
            if err_loc.nth(ei).is_visible():
                err_txt = err_loc.nth(ei).inner_text().strip()
                if err_txt:
                    err_low = err_txt.lower()
                    if "no member found" in err_low or "member was not found" in err_low:
                        raise VcpMemberNotFoundError(err_txt)
                    raise PortalParseError(
                        f"VCP submit validation error: {err_txt}",
                        raw_text=self.capture_raw_page_text(),
                    )

        # Catch synchronous inline 'No Member found' banners outside #errorDiv/.errorHome (e.g. UHC/Spectera)
        broad_err_loc = self._find_locator(
            ".error, .alert, [id*='error' i], [class*='error' i], [id*='msg' i], [class*='msg' i]"
        )
        for ei in range(broad_err_loc.count()):
            try:
                el = broad_err_loc.nth(ei)
                if not el.is_visible():
                    continue
                err_txt = el.inner_text().strip()
                err_low = err_txt.lower()
                if "no member found" in err_low or "member was not found" in err_low:
                    raise VcpMemberNotFoundError(err_txt)
            except VcpMemberNotFoundError:
                raise
            except Exception:
                continue

        body_txt = self.capture_raw_page_text()
        body_low = body_txt.lower()
        if "no member found matching this criteria" in body_low or "no member found" in body_low or "member was not found" in body_low:
            raise VcpMemberNotFoundError("No Member found matching this criteria.")

        sub_id: str | None = None
        if self.selectors.submission_confirmation_id_selector:
            id_loc = self._find_locator(self.selectors.submission_confirmation_id_selector)
            if id_loc.count() > 0:
                sub_id = id_loc.first.inner_text().strip() or None

        submitted_iso = datetime.now(timezone.utc).isoformat()
        info = VcpSubmissionInfo(
            submission_id=sub_id,
            submitted_at=submitted_iso,
            status="Pending",
            date_span=format_date_span_iso(payload.span_start, payload.span_end),
            vcp_carrier_selected=payload.vcp_carrier_option,
            patient_first_name=payload.patient_first_name,
            patient_last_name=payload.patient_last_name,
        )
        info.record_status("Pending", submitted_iso)
        return info

    def _wait_for_submitted_table_loaded(self) -> None:
        if self.selectors.submitted_table_selector:
            tbl = self._find_locator(self.selectors.submitted_table_selector).first
            tbl.wait_for(state="attached", timeout=self.settle_timeout_ms)
            load_deadline = time.monotonic() + min(self.settle_timeout_ms / 1000.0, 15.0)
            while time.monotonic() < load_deadline:
                try:
                    if "loading..." not in tbl.inner_text().lower():
                        break
                except Exception:
                    pass
                time.sleep(0.25)

    def refresh_submitted_requests(self) -> list[SubmittedRequestSummary]:
        """§2.4 item 3: MUST click Submitted Requests again on each poll check because status does not auto-update."""
        self._check_session_valid()
        # Dismiss any lingering jQuery UI dialog/overlay before clicking nav
        dismiss_loc = self._find_locator(".ui-dialog-titlebar-close, input#close")
        for i in range(dismiss_loc.count()):
            el = dismiss_loc.nth(i)
            try:
                if el.is_visible() and el.is_enabled():
                    el.click()
                    self._wait_for_overlay_hidden(timeout_sec=5.0)
            except Exception:
                continue
        try:
            self._find_locator(self.selectors.submitted_requests_nav_selector).first.click(timeout=5000)
        except Exception:
            if "luxotticavisioncareportal.com" in (getattr(self.page, "url", "") or "").lower():
                self.page.goto(
                    "https://luxotticavisioncareportal.com/luxvisioncare/submittedrequest.emvc",
                    wait_until="domcontentloaded",
                )
            else:
                raise
        self._wait_for_settle()
        self._check_session_valid()
        self._wait_for_submitted_table_loaded()

        # Apply the batch 6-day date-span filter on submittedrequest.emvc (default page only shows 2 days)
        search_btn_sel = getattr(self.selectors, "submitted_search_button_selector", "")
        if (
            self._submitted_date_span is not None
            and search_btn_sel
            and self.selectors.date_span_start_selector
            and self.selectors.date_span_end_selector
        ):
            btn_loc = self._find_locator(search_btn_sel)
            from_loc = self._find_locator(self.selectors.date_span_start_selector)
            to_loc = self._find_locator(self.selectors.date_span_end_selector)
            if (
                btn_loc.count() > 0
                and btn_loc.first.is_visible()
                and from_loc.count() > 0
                and from_loc.first.is_visible()
                and to_loc.count() > 0
                and to_loc.first.is_visible()
            ):
                want_from = self._submitted_date_span[0].strftime("%m/%d/%Y")
                want_to = self._submitted_date_span[1].strftime("%m/%d/%Y")
                try:
                    cur_from = from_loc.first.input_value().strip()
                    cur_to = to_loc.first.input_value().strip()
                except Exception:
                    cur_from, cur_to = "", ""
                if cur_from != want_from or cur_to != want_to:
                    from_loc.first.fill(want_from)
                    to_loc.first.fill(want_to)
                    btn_loc.first.click()
                    self._wait_for_settle()
                    self._check_session_valid()
                    self._wait_for_submitted_table_loaded()
                    time.sleep(0.5)

        row_locs = self._find_locator(self.selectors.submitted_row_selector)
        rows: list[SubmittedRequestSummary] = []
        for i in range(row_locs.count()):
            r = row_locs.nth(i)
            p_first = self._subtext(r, self.selectors.row_patient_first_selector)
            p_last = self._subtext(r, self.selectors.row_patient_last_selector)
            if (not p_first and not p_last) and self.selectors.row_patient_name_selector:
                combined_name = self._subtext(r, self.selectors.row_patient_name_selector)
                if "," in combined_name:
                    last_part, first_part = combined_name.split(",", 1)
                    p_last = last_part.strip()
                    p_first = first_part.strip()
                else:
                    parts = combined_name.split()
                    if len(parts) >= 2:
                        p_first = " ".join(parts[:-1])
                        p_last = parts[-1]
                    elif parts:
                        p_last = parts[0]
            rows.append(
                SubmittedRequestSummary(
                    submission_id=self._subtext(r, self.selectors.row_submission_id_selector),
                    status=self._subtext(r, self.selectors.row_status_selector),
                    patient_first_name=p_first,
                    patient_last_name=p_last,
                    carrier=self._subtext(r, self.selectors.row_carrier_selector),
                    raw_text=r.inner_text().strip(),
                )
            )
        return rows

    def extract_completed_detail(
        self, submission: VcpSubmissionInfo, routing: CarrierRouting
    ) -> list[PlanBenefit]:
        self._check_session_valid()
        self._wait_for_submitted_table_loaded()
        row_locs = self._find_locator(self.selectors.submitted_row_selector)
        target_row = None

        def _row_matches_sub(row_loc: Any) -> bool:
            if not (submission.patient_first_name and submission.patient_last_name):
                return False
            rf = self._subtext(row_loc, self.selectors.row_patient_first_selector)
            rl = self._subtext(row_loc, self.selectors.row_patient_last_selector)
            if (not rf and not rl) and self.selectors.row_patient_name_selector:
                cname = self._subtext(row_loc, self.selectors.row_patient_name_selector)
                if "," in cname:
                    last_part, first_part = cname.split(",", 1)
                    rl = last_part.strip()
                    rf = first_part.strip()
                else:
                    parts = cname.split()
                    rf = " ".join(parts[:-1]) if len(parts) >= 2 else cname
                    rl = parts[-1] if len(parts) >= 2 else ""
            return AssignmentBatchRunner._row_matches_patient(
                submission.patient_first_name, submission.patient_last_name, rf, rl
            )

        sid_candidates: list[Any] = []
        for i in range(row_locs.count()):
            r = row_locs.nth(i)
            sid = self._subtext(r, self.selectors.row_submission_id_selector)
            if submission.submission_id and sid == submission.submission_id:
                sid_candidates.append(r)
        if len(sid_candidates) == 1:
            target_row = sid_candidates[0]
        elif sid_candidates:
            for r in sid_candidates:
                if _row_matches_sub(r):
                    target_row = r
                    break
            if target_row is None:
                target_row = sid_candidates[0]
        if target_row is None and row_locs.count() > 0:
            for i in range(row_locs.count()):
                r = row_locs.nth(i)
                if _row_matches_sub(r):
                    target_row = r
                    break
        if target_row is None and row_locs.count() > 0:
            target_row = row_locs.first

        if target_row is None:
            raise PortalParseError("Submitted request row not found when opening Completed detail")

        if self.selectors.row_open_detail_selector:
            target_row.locator(self.selectors.row_open_detail_selector).first.click()
        else:
            target_row.click()

        try:
            self._wait_for_settle()
            self._check_session_valid()
            self._check_versant_outage(routing.is_versant)

            if self.selectors.detail_container_selector:
                self._find_locator(self.selectors.detail_container_selector).first.wait_for(
                    state="visible", timeout=self.settle_timeout_ms
                )

            if self.selectors.detail_not_found_selector:
                nf = self._find_locator(self.selectors.detail_not_found_selector)
                if nf.count() > 0 and nf.first.is_visible():
                    return []

            # Live VCP shows "Member was not found with the information provided." in #benefitDetailsModel / #MainContent_tableDetailFooter
            detail_scope = (
                self._find_locator(self.selectors.detail_container_selector).first
                if self.selectors.detail_container_selector
                and self._find_locator(self.selectors.detail_container_selector).count() > 0
                else self.page
            )
            try:
                detail_text_low = (
                    detail_scope.inner_text()
                    if hasattr(detail_scope, "inner_text")
                    else detail_scope.locator("body").inner_text()
                ).lower()
            except Exception:
                detail_text_low = ""
            if "member was not found" in detail_text_low:
                return []

            # Wait briefly for async lens pricing spinner (#category-0LoadText) if present (§2.5)
            if self.selectors.detail_lens_loading_selector:
                lens_loader = self._find_locator(self.selectors.detail_lens_loading_selector)
                try:
                    if lens_loader.count() > 0 and lens_loader.first.is_visible():
                        lens_loader.first.wait_for(
                            state="hidden", timeout=min(self.settle_timeout_ms, 8000)
                        )
                except Exception:
                    pass

            # Live VCP `#benefitDetailsModel` tables path (when table#eligibility or table#memberBenefitsDisplayTable is present)
            if (
                self._find_locator("table#eligibility").count() > 0
                or self._find_locator("table#memberBenefitsDisplayTable").count() > 0
            ):
                return self._extract_vcp_benefit_details_model(routing)

            blocks: list[Any] = []
            if self.selectors.detail_plan_block_selector:
                b_locs = self._find_locator(self.selectors.detail_plan_block_selector)
                blocks = [b_locs.nth(i) for i in range(b_locs.count())]
            if not blocks:
                blocks = [self.page]

            plans: list[PlanBenefit] = []
            for scope in blocks:
                plan_name = self._subtext(scope, self.selectors.detail_plan_name_selector) or routing.canonical_carrier
                mem_id = self._subtext(scope, self.selectors.detail_member_id_selector)
                auth_id = self._subtext(scope, self.selectors.detail_auth_id_selector) or None
                p_first = self._subtext(scope, self.selectors.detail_patient_first_name_selector) or None
                p_last = self._subtext(scope, self.selectors.detail_patient_last_name_selector) or None
                p_dob_raw = self._subtext(scope, self.selectors.detail_patient_dob_selector) or None
                vcp_dob = parse_date(p_dob_raw) if p_dob_raw else None

                sub_name = self._subtext(scope, self.selectors.detail_subscriber_name_selector) or None
                sub_dob_raw = self._subtext(scope, self.selectors.detail_subscriber_dob_selector) or None
                sub_dob, is_def_1900 = parse_subscriber_dob(sub_dob_raw)
                ben_level = self._subtext(scope, self.selectors.detail_benefit_level_selector) or None

                plan_is_vsp = routing.is_vsp or (plan_name or "").strip().upper().startswith("VSP")
                exam = parse_vcp_exam_fields(
                    eligible_text=self._subtext(scope, self.selectors.detail_exam_eligible_selector) or None,
                    copay_text=self._subtext(scope, self.selectors.detail_exam_copay_selector) or None,
                    reimbursement_text=self._subtext(scope, self.selectors.detail_exam_reimbursement_selector) or None,
                    next_eligible_text=self._subtext(scope, self.selectors.detail_exam_next_eligible_selector) or None,
                    is_vsp=plan_is_vsp,
                )

                frame_ben = parse_vcp_allowance_benefit(
                    "frame",
                    self._subtext(scope, self.selectors.detail_frame_allowance_selector) or None,
                    self._subtext(scope, self.selectors.detail_frame_eligible_selector) or None,
                    self._subtext(scope, self.selectors.detail_frame_next_eligible_selector) or None,
                )
                assert frame_ben is None or isinstance(frame_ben, FrameBenefit)

                sv_ben = parse_vcp_sv_benefit(
                    self._subtext(scope, self.selectors.detail_sv_copay_selector) or None,
                    self._subtext(scope, self.selectors.detail_sv_eligible_selector) or None,
                    self._subtext(scope, self.selectors.detail_sv_next_eligible_selector) or None,
                )

                cls_ben = parse_vcp_allowance_benefit(
                    "contacts",
                    self._subtext(scope, self.selectors.detail_contacts_allowance_selector) or None,
                    self._subtext(scope, self.selectors.detail_contacts_eligible_selector) or None,
                    self._subtext(scope, self.selectors.detail_contacts_next_eligible_selector) or None,
                )
                assert cls_ben is None or isinstance(cls_ben, ContactsBenefit)

                plans.append(
                    PlanBenefit(
                        plan_name=plan_name,
                        member_id=mem_id,
                        auth_id=auth_id,
                        subscriber=sub_name,
                        subscriber_dob=sub_dob,
                        subscriber_dob_is_default_1900=is_def_1900,
                        exam=exam,
                        frame=frame_ben,
                        sv=sv_ben,
                        contacts=cls_ben,
                        verified_via="VCP",
                        vcp_patient_dob=vcp_dob,
                        portal_first_name=p_first,
                        portal_last_name=p_last,
                        benefit_level=ben_level,
                    )
                )

            return plans
        finally:
            self._return_to_submitted()

    def _extract_vcp_benefit_details_model(self, routing: CarrierRouting) -> list[PlanBenefit]:
        """Extract PlanBenefit(s) from VCP's live `#benefitDetailsModel` DOM structure (§2.5)."""
        target_frame: Any = None
        for scope in [self.page, *list(getattr(self.page, "frames", []))]:
            try:
                if (
                    scope.locator("table#eligibility").count() > 0
                    or scope.locator("table#memberBenefitsDisplayTable").count() > 0
                ):
                    target_frame = scope
                    break
            except Exception:
                continue
        if target_frame is None:
            raise PortalParseError("VCP #benefitDetailsModel tables not found on detail page")

        raw = target_frame.evaluate(
            """() => {
                const headerFields = {};
                document.querySelectorAll('#benefitDetailsModel .benefit_det_container div').forEach(row => {
                    const labels = Array.from(row.querySelectorAll('label'));
                    for (let i = 0; i < labels.length - 1; i++) {
                        const k = (labels[i].innerText || '').trim().replace(/:$/, '');
                        const v = (labels[i + 1].innerText || '').trim();
                        if (k && labels[i].classList.contains('bold')) {
                            headerFields[k.toLowerCase()] = v;
                        }
                    }
                });

                const summaryRows = [];
                document.querySelectorAll('#benefitDetailsModel table').forEach(tbl => {
                    if (tbl.id === 'eligibility' || tbl.id === 'memberBenefitsDisplayTable' || tbl.id === 'benefitDetails' || tbl.id === 'menuTable') return;
                    Array.from(tbl.querySelectorAll('tbody tr')).forEach(tr => {
                        const cells = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                        const planLbl = tr.querySelector('label#planName, #planName');
                        const provLbl = tr.querySelector('label#providerPlanID, #providerPlanID');
                        if (cells.length) {
                            summaryRows.push({
                                rowText: (tr.innerText || '').trim(),
                                cells,
                                planName: planLbl ? (planLbl.innerText || '').trim() : '',
                                providerPlanId: provLbl ? (provLbl.innerText || '').trim() : ''
                            });
                        }
                    });
                });

                const eligibilityRows = {};
                document.querySelectorAll('table#eligibility tbody tr').forEach(tr => {
                    const tds = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                    if (tds.length >= 2) {
                        eligibilityRows[tds[0].toLowerCase()] = {
                            service: tds[0],
                            eligible: tds[1],
                            remaining: tds[2] || ''
                        };
                    }
                });

                const benefitRows = [];
                document.querySelectorAll('table#memberBenefitsDisplayTable tbody tr').forEach(tr => {
                    const tds = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                    if (tds.length >= 2) {
                        benefitRows.push({ label: tds[0], value: tds[1] });
                    }
                });

                const svEl = document.querySelector('#category-0Row td.member-pays');
                const svMemberPays = svEl ? (svEl.innerText || '').trim() : '';
                const modelEl = document.getElementById('benefitDetailsModel');
                const fullText = modelEl ? (modelEl.innerText || '') : (document.body ? (document.body.innerText || '') : '');

                return {
                    headerFields,
                    summaryRows,
                    eligibilityRows,
                    benefitRows,
                    svMemberPays,
                    fullText
                };
            }"""
        )

        hdr = raw.get("headerFields") or {}
        full_txt = raw.get("fullText") or ""
        sub_name = hdr.get("subscriber") or None
        if not sub_name:
            m_sub = re.search(
                r"Subscriber\s*:\s*([^\r\n]+?)(?:\s{2,}|Subscriber\s+Date|$)",
                full_txt,
                re.IGNORECASE,
            )
            if m_sub:
                sub_name = m_sub.group(1).strip() or None
        sub_dob_raw = hdr.get("subscriber date of birth") or None
        if not sub_dob_raw:
            m_sdob = re.search(
                r"Subscriber\s+Date\s+of\s+Birth\s*:\s*(\d{1,2}/\d{1,2}/\d{2,4})",
                full_txt,
                re.IGNORECASE,
            )
            if m_sdob:
                sub_dob_raw = m_sdob.group(1).strip()
        sub_dob, is_def_1900 = parse_subscriber_dob(sub_dob_raw)
        sub_ssn4 = hdr.get("subscriber last # of ssn") or hdr.get("subscriber last 4 of ssn") or ""

        p_dob_raw = hdr.get("date of birth") or hdr.get("patient date of birth") or None
        p_first: str | None = None
        p_last: str | None = None
        pat_name_raw = hdr.get("patient") or hdr.get("patient name") or ""
        if not pat_name_raw or not p_dob_raw:
            m_show = re.search(
                r"Showing\s+results\s+for\s+([^\r\n]+?)\s+Date\s+of\s+Birth\s*:\s*(\d{1,2}/\d{1,2}/\d{2,4})",
                full_txt,
                re.IGNORECASE,
            )
            if m_show:
                if not pat_name_raw:
                    pat_name_raw = m_show.group(1).strip()
                if not p_dob_raw:
                    p_dob_raw = m_show.group(2).strip()
        vcp_dob = parse_date(p_dob_raw) if p_dob_raw else None
        if pat_name_raw:
            if "," in pat_name_raw:
                lp, fp = pat_name_raw.split(",", 1)
                p_last, p_first = lp.strip() or None, fp.strip() or None
            else:
                toks = pat_name_raw.split()
                if len(toks) >= 2:
                    p_first, p_last = " ".join(toks[:-1]), toks[-1]

        # Extract plan name, auth_id, and VSP summary strings
        plan_name = ""
        auth_id: str | None = None
        mem_id = hdr.get("member id") or hdr.get("member #") or ""
        vsp_summary_texts: list[str] = []
        for srow in raw.get("summaryRows") or []:
            rtxt = srow.get("rowText") or ""
            if srow.get("planName"):
                vsp_summary_texts.append(srow["planName"])
                if not plan_name and not is_occupational_plan(srow["planName"]):
                    plan_name = srow["planName"]
            if not auth_id:
                m_auth = re.search(r"Authorization\s*ID\s*:\s*([A-Za-z0-9/-]+)", rtxt, re.IGNORECASE)
                if m_auth and m_auth.group(1).strip().upper() not in {"N/A", "NA", "NONE"}:
                    auth_id = m_auth.group(1).strip()
            if not mem_id:
                m_mid = re.search(r"(?:Member|Insurance)\s*Id\s*:\s*([A-Za-z0-9/-]+)", rtxt, re.IGNORECASE)
                if m_mid and m_mid.group(1).strip().upper() not in {"N/A", "NA", "NONE"}:
                    mem_id = m_mid.group(1).strip()

        if not auth_id:
            m_auth_full = re.search(r"Authorization\s*ID\s*:\s*([A-Za-z0-9/-]+)", full_txt, re.IGNORECASE)
            if m_auth_full and m_auth_full.group(1).strip().upper() not in {"N/A", "NA", "NONE"}:
                auth_id = m_auth_full.group(1).strip()
        if not mem_id:
            m_ins_full = re.search(r"Insurance\s+Id\s*:\s*([A-Za-z0-9/-]+)", full_txt, re.IGNORECASE)
            if m_ins_full and m_ins_full.group(1).strip().upper() not in {"N/A", "NA", "NONE"}:
                mem_id = m_ins_full.group(1).strip()
        if not mem_id and sub_ssn4:
            mem_id = sub_ssn4.strip()
        if not mem_id:
            m_ssn = re.search(
                r"(?:Subscriber\s+)?Last\s+(?:4|#)\s+of\s+SSN\s*:\s*([A-Za-z0-9/-]+)",
                full_txt,
                re.IGNORECASE,
            )
            if m_ssn and m_ssn.group(1).strip().upper() not in {"N/A", "NA", "NONE"}:
                mem_id = m_ssn.group(1).strip()
            else:
                m_pos = re.search(r"Member\s+ID\s*\(([A-Za-z0-9-]+)\)", full_txt, re.IGNORECASE)
                if m_pos:
                    mem_id = m_pos.group(1).strip()
        if not plan_name:
            plan_name = routing.canonical_carrier

        elig_map = raw.get("eligibilityRows") or {}

        def _find_elig(keywords: tuple[str, ...]) -> tuple[str | None, str | None]:
            for k, val in elig_map.items():
                if any(kw in k for kw in keywords):
                    return val.get("eligible"), val.get("remaining")
            return None, None

        exam_elig_txt, _ = _find_elig(("exam",))
        frame_elig_txt, frame_rem = _find_elig(("frame",))
        lens_elig_txt, _ = _find_elig(("lens", "lenses"))
        cls_elig_txt, cls_rem = None, None
        cle_elig_txt = None
        # Distinguish "contact lenses" from "contact lens fit & follow-up"
        for k, val in elig_map.items():
            if "contact" in k and ("fit" in k or "follow" in k):
                cle_elig_txt = val.get("eligible")
            elif "contact" in k and "fit" not in k:
                cls_elig_txt, cls_rem = val.get("eligible"), val.get("remaining")

        def _extract_next_date(txt: str | None) -> str | None:
            if not txt:
                return None
            m_dt = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", txt)
            return m_dt.group(1) if m_dt else None

        exam_val_txt = ""
        cle_val_txt = ""
        frame_val_txt = ""
        cls_val_txt = ""
        sv_val_txt = raw.get("svMemberPays") or ""

        for brow in raw.get("benefitRows") or []:
            lbl = (brow.get("label") or "").lower()
            val = brow.get("value") or ""
            if "exam" in lbl and not exam_val_txt:
                exam_val_txt = val
            elif ("fit" in lbl or "follow" in lbl or re.search(r"\bcle\b", lbl)) and not cle_val_txt:
                cle_val_txt = val
            elif "frame" in lbl and not frame_val_txt:
                frame_val_txt = val
            elif "contact" in lbl and "fit" not in lbl and not cls_val_txt:
                cls_val_txt = val
            elif "single vision" in lbl and not sv_val_txt:
                sv_val_txt = val

        # Fallback to VSP summary strings (e.g. "VSP EXAM $45 ALLOW $10 CPY", "VSP $70 FRAME $50 LENS", "VSP CONTACT $105 ALLOW")
        joined_summary = " ".join(vsp_summary_texts)
        if not exam_val_txt:
            m_ex = re.search(r"VSP\s+EXAM\s+\$?\s*\d+(?:\.\d+)?\s+ALLOW\s+\$?\s*\d+(?:\.\d+)?\s+CPY", joined_summary, re.IGNORECASE)
            if m_ex:
                exam_val_txt = m_ex.group(0)
        if not frame_val_txt:
            m_fr = re.search(r"\$\s*\d+(?:\.\d+)?\s+FRAME\b", joined_summary, re.IGNORECASE)
            if m_fr:
                frame_val_txt = f"{m_fr.group(0)} Allowance"
            elif frame_rem and "$" in frame_rem:
                frame_val_txt = frame_rem
        if not sv_val_txt:
            m_sv = re.search(r"\$\s*\d+(?:\.\d+)?\s+LENS\b", joined_summary, re.IGNORECASE)
            if m_sv:
                sv_val_txt = m_sv.group(0)
        if not cls_val_txt:
            m_cl = re.search(r"CONTACT\s+\$\s*\d+(?:\.\d+)?\s+ALLOW", joined_summary, re.IGNORECASE)
            if m_cl:
                cls_val_txt = m_cl.group(0)
            elif cls_rem and "$" in cls_rem:
                cls_val_txt = cls_rem

        plan_is_vsp = routing.is_vsp or (plan_name or "").strip().upper().startswith("VSP")
        reimb_hint: str | None = None
        if plan_is_vsp:
            # NEVER read CONTACT/FRAME plan allowance as exam reimbursement (e.g. 'VSP CONTACT $105 ALLOW PLAN TARGET').
            m_exam_allow = re.search(
                r"VSP\s+EXAM\s+\$?\s*(\d+(?:\.\d+)?)\s*ALLOW(?:ANCE)?\b",
                f"{plan_name} {joined_summary}",
                re.IGNORECASE,
            )
            reimb_hint = f"${m_exam_allow.group(1)} allowance" if m_exam_allow else None
        exam = parse_vcp_exam_fields(
            eligible_text=exam_elig_txt,
            copay_text=exam_val_txt or None,
            reimbursement_text=reimb_hint,
            next_eligible_text=_extract_next_date(exam_elig_txt),
            is_vsp=plan_is_vsp,
        )
        cle_ben = parse_vcp_cle_benefit(
            cle_val_txt or None,
            cle_elig_txt,
            _extract_next_date(cle_elig_txt),
        )
        frame_ben = parse_vcp_allowance_benefit(
            "frame",
            frame_val_txt or None,
            frame_elig_txt,
            _extract_next_date(frame_elig_txt),
        )
        assert frame_ben is None or isinstance(frame_ben, FrameBenefit)
        sv_next = _extract_next_date(lens_elig_txt)
        sv_inelig = bool(
            lens_elig_txt
            and (
                lens_elig_txt.strip().lower() in {"no", "not eligible", "ineligible", "false", "inactive", "n"}
                or (
                    sv_next is not None
                    and not re.search(r"\b(?:yes|eligible|true|active|y|authorized|available)\b", lens_elig_txt, re.IGNORECASE)
                )
            )
        )
        sv_ben = (
            parse_vcp_sv_benefit(sv_val_txt or None, lens_elig_txt, sv_next)
            if (sv_val_txt or sv_next or sv_inelig)
            else None
        )
        cls_ben = parse_vcp_allowance_benefit(
            "contacts",
            cls_val_txt or None,
            cls_elig_txt,
            _extract_next_date(cls_elig_txt),
        )
        assert cls_ben is None or isinstance(cls_ben, ContactsBenefit)

        return [
            PlanBenefit(
                plan_name=plan_name,
                member_id=mem_id,
                auth_id=auth_id,
                subscriber=sub_name,
                subscriber_dob=sub_dob,
                subscriber_dob_is_default_1900=is_def_1900,
                exam=exam,
                cl_fit=cle_ben,
                frame=frame_ben,
                sv=sv_ben,
                contacts=cls_ben,
                verified_via="VCP",
                vcp_patient_dob=vcp_dob,
                portal_first_name=p_first,
                portal_last_name=p_last,
            )
        ]

    def _wait_for_overlay_hidden(self, timeout_sec: float = 20.0) -> None:
        overlay = self._find_locator(".ui-widget-overlay, #overlayScreen, #loader")
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                any_vis = False
                for i in range(overlay.count()):
                    if overlay.nth(i).is_visible():
                        any_vis = True
                        break
                if not any_vis:
                    return
            except Exception:
                return
            time.sleep(0.15)

    def _return_to_submitted(self) -> None:
        sel = ".ui-dialog-titlebar-close"
        if self.selectors.back_to_submitted_selector:
            sel = f".ui-dialog-titlebar-close, {self.selectors.back_to_submitted_selector}"
        back = self._find_locator(sel)
        for i in range(back.count()):
            el = back.nth(i)
            try:
                if el.is_visible() and el.is_enabled():
                    el.click()
                    self._wait_for_overlay_hidden(timeout_sec=5.0)
                    self._wait_for_settle()
                    self._wait_for_submitted_table_loaded()
                    return
            except Exception:
                continue
        if "luxotticavisioncareportal.com" in (getattr(self.page, "url", "") or "").lower():
            self.page.goto(
                "https://luxotticavisioncareportal.com/luxvisioncare/submittedrequest.emvc",
                wait_until="domcontentloaded",
            )
            self._wait_for_settle()
            self._wait_for_submitted_table_loaded()

    def _subtext(self, parent: Any, selector: str) -> str:
        if not selector:
            return ""
        loc = self._find_locator(selector) if parent is self.page else parent.locator(selector)
        if loc.count() == 0:
            return ""
        return loc.first.inner_text().strip()

    def capture_raw_page_text(self) -> str:
        try:
            body = self.page.locator("body")
            if body.count() > 0:
                return body.first.inner_text()
        except Exception:
            pass
        return ""


class PlaywrightEyefinityBackend:
    """Playwright browser implementation for Eyefinity VSP-only fallback (§2.6)."""

    def __init__(
        self,
        page: Any,
        *,
        selectors: EyefinitySelectors = DEFAULT_EYEFINITY_SELECTORS,
        pause_prompt_fn: Callable[[str], None] | None = None,
        settle_timeout_ms: int = 10_000,
        vault: CredentialVault | None = None,
    ) -> None:
        self.page = page
        self.selectors = selectors
        self.pause_prompt_fn = pause_prompt_fn or self._default_terminal_pause
        self.settle_timeout_ms = settle_timeout_ms
        self.vault = vault
        self._submitted_date_span: tuple[date, date] | None = None

    def set_submitted_date_span(self, span_start: date, span_end: date) -> None:
        """Set the 6-day Submitted Requests filter window used by refresh_submitted_requests()."""
        self._submitted_date_span = (span_start, span_end)

    @staticmethod
    def _default_terminal_pause(message: str) -> None:
        print(f"\n[OPERATOR ACTION REQUIRED — EYEFINITY FALLBACK] {message}")
        input("Press ENTER here once Eyefinity sign-in / challenge is complete... ")

    def _any_visible(self, selector: str) -> bool:
        if not selector:
            return False
        loc = self.page.locator(selector)
        for i in range(loc.count()):
            if loc.nth(i).is_visible():
                return True
        return False

    def _fill_first_visible(self, selector: str, value: str) -> bool:
        if not selector or not value:
            return False
        try:
            loc = self.page.locator(selector)
            for i in range(loc.count()):
                el = loc.nth(i)
                if el.is_visible() and el.is_enabled():
                    el.fill(value)
                    return True
        except Exception:
            return False
        return False

    def _click_first_visible(self, selector: str) -> bool:
        if not selector:
            return False
        try:
            loc = self.page.locator(selector)
            for i in range(loc.count()):
                el = loc.nth(i)
                if el.is_visible() and el.is_enabled():
                    el.click()
                    return True
        except Exception:
            return False
        return False

    def _attempt_vault_login(self) -> bool:
        if self.vault is None:
            return False
        try:
            creds = self.vault.load_eyefinity()
        except VaultError:
            return False
        if creds is None:
            return False

        user_filled = self._fill_first_visible(self.selectors.login_username_selector, creds.username)
        pass_filled = self._fill_first_visible(self.selectors.login_password_selector, creds.password)
        if not (user_filled or pass_filled):
            return False

        if not self._click_first_visible(self.selectors.login_submit_selector):
            try:
                pwd_loc = self.page.locator(self.selectors.login_password_selector)
                if pwd_loc.count() > 0:
                    pwd_loc.first.press("Enter")
            except Exception:
                pass
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=self.settle_timeout_ms)
        except Exception:
            pass
        return True

    def _ensure_open_page(self) -> None:
        """Recreate the Eyefinity tab cleanly if it was closed before fallback ran."""
        if getattr(self.page, "is_closed", lambda: False)():
            ctx = self.page.context
            try:
                self.page = ctx.new_page()
            except Exception:
                browser = getattr(ctx, "browser", None)
                if browser is None:
                    raise
                self.page = browser.new_context().new_page()

    def _wait_for_eyefinity_auth_or_home(self, timeout_sec: float) -> None:
        """Wait for secure-welcome -> sso.vspvision.com redirect or signed-in home header."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                if (
                    (
                        self.selectors.signed_in_indicator_selector
                        and self._any_visible(self.selectors.signed_in_indicator_selector)
                    )
                    or self._any_visible(self.selectors.login_form_selector)
                    or self._any_visible(self.selectors.challenge_selector)
                ):
                    return
            except Exception:
                pass
            time.sleep(0.25)

    def _wait_for_signed_in_home(self, timeout_sec: float) -> None:
        """Wait for post-login OAuth / login-forward redirects to land on the signed-in Eyefinity header."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                if (
                    self.selectors.signed_in_indicator_selector
                    and self._any_visible(self.selectors.signed_in_indicator_selector)
                ) or self._any_visible(self.selectors.challenge_selector):
                    return
            except Exception:
                pass
            time.sleep(0.25)

    def ensure_signed_in(self) -> dict[str, Any]:
        if not self.selectors.confirmed_on_live_run:
            raise UnconfirmedSelectorsError(
                "Eyefinity [TO CONFIRM] selectors have not been verified yet (§2.6 & §5)."
            )
        self._ensure_open_page()
        self.page.goto(self.selectors.start_url, wait_until="domcontentloaded")
        self._wait_for_eyefinity_auth_or_home(min(self.settle_timeout_ms / 1000.0, 12.0))
        challenge_seen = False

        needs_auth = self._any_visible(self.selectors.login_form_selector) or self._any_visible(
            self.selectors.challenge_selector
        )
        if needs_auth and self.vault is not None and not self._any_visible(self.selectors.challenge_selector):
            self._attempt_vault_login()
            self._wait_for_signed_in_home(min(self.settle_timeout_ms / 1000.0, 15.0))
            try:
                needs_auth = self._any_visible(self.selectors.login_form_selector) or self._any_visible(
                    self.selectors.challenge_selector
                )
            except Exception:
                needs_auth = False

        if needs_auth:
            if self._any_visible(self.selectors.challenge_selector):
                challenge_seen = True
            self.pause_prompt_fn(
                "Sign in to Eyefinity using saved vault credentials (complete any challenge if prompted, §2.6)."
            )
            url_low = (self.page.url or "").lower()
            if any(tok in url_low for tok in ("login-forward", "secure-welcome", "sso.")):
                self._wait_for_signed_in_home(min(self.settle_timeout_ms / 1000.0, 10.0))

        return {"challenge_observed": challenge_seen, "current_url": self.page.url}

    def _type_angular_input(self, selector: str, value: str) -> None:
        if not selector or not value:
            return
        try:
            loc = self.page.locator(selector)
            if loc.count() == 0:
                return
            el = loc.first
            if not el.is_visible() or not el.is_enabled():
                return
            el.click()
            el.fill("")
            if hasattr(el, "press_sequentially"):
                el.press_sequentially(value, delay=15)
            else:
                el.type(value, delay=15)
            el.press("Tab")
        except Exception:
            pass

    def _click_patient_selection_coverage_row(self, request: EyefinitySearchRequest) -> bool:
        """Handle intermediate Eyefinity patient-selection screen with two mat-tables."""
        rows = self.page.locator(self.selectors.member_row_selector)
        candidates: list[Any] = []
        for i in range(rows.count()):
            r = rows.nth(i)
            if not r.is_visible():
                continue
            r_fn = self._subtext(r, self.selectors.member_row_first_name_selector)
            r_ln = self._subtext(r, self.selectors.member_row_last_name_selector)
            if (not r_fn and not r_ln) and self.selectors.member_row_name_selector:
                combined_name = self._subtext(r, self.selectors.member_row_name_selector)
                if "," in combined_name:
                    last_part, first_part = combined_name.split(",", 1)
                    r_ln = last_part.strip()
                    r_fn = first_part.strip()
                else:
                    parts = combined_name.split()
                    if len(parts) >= 2:
                        r_fn = " ".join(parts[:-1])
                        r_ln = parts[-1]
            r_dob_txt = self._subtext(r, self.selectors.member_row_dob_selector)
            if (
                (not r_ln or _norm_last(r_ln) == _norm_last(request.patient_last_name))
                and first_name_compatible(request.patient_first_name, r_fn)
                and self._dob_matches(r_dob_txt, request.patient_dob)
            ):
                candidates.append(r)

        if not candidates:
            return False

        # Prefer row under "View Coverage Summary and Issue Authorization" (or lacking an existing Auth number)
        chosen = candidates[-1]
        for r in candidates:
            try:
                sec_hit = r.evaluate(
                    """el => {
                        let p = el.closest('table, mat-table, div, section');
                        while (p) {
                            const txt = (p.innerText || '').toLowerCase();
                            if (txt.includes('view coverage summary')) return true;
                            if (txt.includes('retrieve or delete an existing authorization')) return false;
                            p = p.parentElement;
                        }
                        return null;
                    }"""
                )
            except Exception:
                sec_hit = None
            if sec_hit is True:
                chosen = r
                break

        if self.selectors.member_row_open_selector:
            open_loc = chosen.locator(self.selectors.member_row_open_selector)
            if open_loc.count() > 0:
                open_loc.first.click()
            else:
                chosen.click()
        else:
            chosen.click()
        self.page.wait_for_load_state("domcontentloaded")
        cov_deadline = time.monotonic() + min(self.settle_timeout_ms / 1000.0, 10.0)
        link_sel = getattr(self.selectors, "vsp_plan_summary_link_selector", "")
        while time.monotonic() < cov_deadline:
            if "coverage-summary" in (self.page.url or "").lower():
                break
            if link_sel and self._any_visible(link_sel):
                break
            if self.selectors.exam_eligible_selector and self._any_visible(self.selectors.exam_eligible_selector):
                break
            time.sleep(0.2)
        return True

    def _extract_exam_copay_from_plan_summary_popup(self) -> int | float | None:
        """Click VSP Plan Summary link, read ONLY WellVision Exam copay from about:blank popup, close tab."""
        link_sel = getattr(self.selectors, "vsp_plan_summary_link_selector", "")
        if not link_sel:
            return None
        link_loc = self.page.locator(link_sel)
        try:
            link_loc.first.wait_for(state="visible", timeout=min(self.settle_timeout_ms, 5000))
        except Exception:
            return None

        popup = None
        try:
            with self.page.context.expect_page(timeout=self.settle_timeout_ms) as popup_info:
                link_loc.first.click()
            popup = popup_info.value
            try:
                popup.wait_for_load_state("networkidle", timeout=self.settle_timeout_ms)
            except Exception:
                try:
                    popup.wait_for_load_state("domcontentloaded", timeout=self.settle_timeout_ms)
                except Exception:
                    pass
            popup_text = popup.locator("body").inner_text()
            if "$" not in popup_text:
                acc = popup.locator("a.accordion-section-title:has-text('WellVision'), #accordion-title-1")
                if acc.count() > 0 and acc.first.is_visible():
                    try:
                        acc.first.click()
                        time.sleep(0.5)
                        popup_text = popup.locator("body").inner_text()
                    except Exception:
                        pass
            if "$" not in popup_text:
                popup_text = popup.locator("body").text_content() or ""
        except Exception:
            return None
        finally:
            if popup is not None:
                try:
                    popup.close()
                except Exception:
                    pass

        m_exam = re.search(
            r"WellVision[^\n]*Exam[\s\S]{0,160}?\$(\d+(?:\.\d+)?)",
            popup_text,
            re.IGNORECASE,
        )
        if not m_exam:
            m_exam = re.search(
                r"Exam[\s\S]{0,80}?\$(\d+(?:\.\d+)?)",
                popup_text,
                re.IGNORECASE,
            )
        if not m_exam:
            return None
        val = float(m_exam.group(1))
        return int(val) if val.is_integer() else val

    def lookup_exam_by_subscriber(
        self, request: EyefinitySearchRequest
    ) -> EyefinityExamResult:
        """§2.6 items 3–5: Search by primary subscriber, select patient row, extract ONLY exam copay."""
        self._ensure_open_page()
        for attempt in range(3):
            try:
                self.page.goto(self.selectors.member_search_url, wait_until="domcontentloaded")
                break
            except Exception as exc:
                msg = str(exc)
                if attempt < 2 and (
                    "ERR_ABORTED" in msg or "interrupted by another navigation" in msg
                ):
                    time.sleep(1.5)
                    continue
                raise
        try:
            self.page.locator(self.selectors.subscriber_first_name_selector).first.wait_for(
                state="visible", timeout=min(self.settle_timeout_ms, 8000)
            )
        except Exception:
            pass

        dos_str = request.dos.strftime("%m/%d/%Y")
        dob_str = request.subscriber_dob.strftime("%m/%d/%Y") if request.subscriber_dob else ""
        self._fill_if_present(self.selectors.subscriber_first_name_selector, request.subscriber_first_name)
        self._fill_if_present(self.selectors.subscriber_last_name_selector, request.subscriber_last_name)
        if dob_str:
            self._fill_if_present(self.selectors.subscriber_dob_selector, dob_str)
        if request.subscriber_member_id and getattr(self.selectors, "subscriber_member_id_selector", ""):
            self._fill_if_present(
                self.selectors.subscriber_member_id_selector,
                request.subscriber_member_id,
            )
        if request.subscriber_ssn_last4:
            self._fill_if_present(
                self.selectors.subscriber_ssn_last4_selector,
                request.subscriber_ssn_last4,
            )
        self._fill_if_present(self.selectors.dos_selector, dos_str)

        search_btn = self.page.locator(self.selectors.search_submit_selector).first
        try:
            if not search_btn.is_enabled():
                self._type_angular_input(self.selectors.subscriber_first_name_selector, request.subscriber_first_name)
                self._type_angular_input(self.selectors.subscriber_last_name_selector, request.subscriber_last_name)
                if dob_str:
                    self._type_angular_input(self.selectors.subscriber_dob_selector, dob_str)
                if request.subscriber_member_id and getattr(self.selectors, "subscriber_member_id_selector", ""):
                    self._type_angular_input(self.selectors.subscriber_member_id_selector, request.subscriber_member_id)
                if request.subscriber_ssn_last4:
                    self._type_angular_input(self.selectors.subscriber_ssn_last4_selector, request.subscriber_ssn_last4)
                self._type_angular_input(self.selectors.dos_selector, dos_str)
        except Exception:
            pass

        # Wait briefly for Angular form validation to enable Search; if still disabled, return clean miss
        enable_deadline = time.monotonic() + 1.0
        while time.monotonic() < enable_deadline:
            try:
                if search_btn.is_enabled():
                    break
            except Exception:
                break
            time.sleep(0.1)
        try:
            if not search_btn.is_enabled():
                return EyefinityExamResult(found=False)
        except Exception:
            pass

        search_btn.click()
        self.page.wait_for_load_state("domcontentloaded")

        # Eyefinity is an Angular SPA: wait for search result rows or no-results banner to render
        search_deadline = time.monotonic() + min(self.settle_timeout_ms / 1000.0, 10.0)
        while time.monotonic() < search_deadline:
            if self.selectors.no_results_selector and self._any_visible(self.selectors.no_results_selector):
                break
            if self.selectors.member_row_selector and self._any_visible(self.selectors.member_row_selector):
                break
            time.sleep(0.2)

        if self.selectors.no_results_selector and self._any_visible(self.selectors.no_results_selector):
            return EyefinityExamResult(found=False)

        rows = self.page.locator(self.selectors.member_row_selector)
        matched_row = None
        for i in range(rows.count()):
            r = rows.nth(i)
            if not r.is_visible():
                continue
            r_fn = self._subtext(r, self.selectors.member_row_first_name_selector)
            r_ln = self._subtext(r, self.selectors.member_row_last_name_selector)
            if (not r_fn and not r_ln) and self.selectors.member_row_name_selector:
                combined_name = self._subtext(r, self.selectors.member_row_name_selector)
                if "," in combined_name:
                    last_part, first_part = combined_name.split(",", 1)
                    r_ln = last_part.strip()
                    r_fn = first_part.strip()
                else:
                    parts = combined_name.split()
                    if len(parts) >= 2:
                        r_fn = " ".join(parts[:-1])
                        r_ln = parts[-1]
            r_dob_txt = self._subtext(r, self.selectors.member_row_dob_selector)
            if (
                (not r_ln or _norm_last(r_ln) == _norm_last(request.patient_last_name))
                and first_name_compatible(request.patient_first_name, r_fn)
                and self._dob_matches(r_dob_txt, request.patient_dob)
            ):
                matched_row = r
                break

        if matched_row is None:
            return EyefinityExamResult(found=False)

        if self.selectors.member_row_open_selector:
            matched_row.locator(self.selectors.member_row_open_selector).first.click()
        else:
            matched_row.click()
        self.page.wait_for_load_state("domcontentloaded")

        # Wait for coverage summary OR patient-selection rows to render in the Angular SPA
        nav_deadline = time.monotonic() + min(self.settle_timeout_ms / 1000.0, 10.0)
        while time.monotonic() < nav_deadline:
            if self.selectors.exam_eligible_selector and self._any_visible(self.selectors.exam_eligible_selector):
                break
            if (
                "patient-selection" in (self.page.url or "").lower()
                and self.selectors.member_row_selector
                and self._any_visible(self.selectors.member_row_selector)
            ):
                break
            time.sleep(0.2)

        if self.selectors.exam_eligible_selector and not self._any_visible(self.selectors.exam_eligible_selector):
            if self._any_visible(self.selectors.member_row_selector):
                self._click_patient_selection_coverage_row(request)

        # §2.6 item 4: Extract ONLY exam copay & exam eligibility — NEVER read frame/SV/CLS!
        copay_txt = self._subtext(self.page, self.selectors.exam_copay_selector) or None
        exam_parsed = parse_vcp_exam_fields(
            eligible_text=self._subtext(self.page, self.selectors.exam_eligible_selector) or None,
            copay_text=copay_txt,
            reimbursement_text=None,
            next_eligible_text=self._subtext(self.page, self.selectors.exam_next_eligible_selector) or None,
            is_vsp=False,
        )
        exam_copay = exam_parsed.copay
        if exam_copay is None and exam_parsed.eligible:
            popup_copay = self._extract_exam_copay_from_plan_summary_popup()
            if popup_copay is not None:
                exam_copay = popup_copay
        sub_full = f"{request.subscriber_last_name}, {request.subscriber_first_name}"
        return EyefinityExamResult(
            found=True,
            exam_eligible=exam_parsed.eligible,
            exam_copay=exam_copay,
            next_eligible=exam_parsed.next_eligible,
            subscriber_name=sub_full,
            subscriber_dob=request.subscriber_dob,
        )

    def _fill_if_present(self, selector: str, value: str) -> None:
        if not selector:
            return
        loc = self.page.locator(selector)
        if loc.count() > 0:
            loc.first.fill(value)

    @staticmethod
    def _dob_matches(dob_text: str, target_dob: date | None) -> bool:
        """Match Eyefinity DOB text, including masked birth years like '10/07/XXXX'."""
        raw = (dob_text or "").strip()
        if not raw or target_dob is None:
            return True
        masked = re.fullmatch(r"(\d{1,2})/(\d{1,2})/[xX*]{2,4}", raw)
        if masked:
            return int(masked.group(1)) == target_dob.month and int(masked.group(2)) == target_dob.day
        try:
            return parse_date(raw) == target_dob
        except ValueError:
            return True

    @staticmethod
    def _subtext(parent: Any, selector: str) -> str:
        if not selector:
            return ""
        loc = parent.locator(selector)
        if loc.count() == 0:
            return ""
        return loc.first.inner_text().strip()


def _active_page(context: Any, host_substring: str | None = None) -> Any:
    """Return the most recently opened non-closed page matching `host_substring` (if given), else last tab."""
    open_pages = [p for p in context.pages if not p.is_closed()]
    if not open_pages:
        raise RuntimeError("No open browser tabs found in the discovery browser window.")
    if host_substring:
        needle = host_substring.lower()
        matching = [p for p in open_pages if needle in (p.url or "").lower()]
        if matching:
            return matching[-1]
    return open_pages[-1]


def _collect_controls_across_frames(page: Any, selector: str) -> list[dict[str, Any]]:
    """Collect sanitized DOM metadata across the main frame and any accessible iframes."""
    collected: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            items = frame.evaluate(
                """(sel) => Array.from(document.querySelectorAll(sel))
                    .map(el => ({
                        tag: el.tagName.toLowerCase(),
                        type: el.getAttribute('type') || null,
                        id: el.id || null,
                        name: el.getAttribute('name') || null,
                        href: el.getAttribute('href') || null,
                        placeholder: el.getAttribute('placeholder') || null,
                        ariaLabel: el.getAttribute('aria-label') || null,
                        role: el.getAttribute('role') || null,
                        label: el.labels && el.labels.length ? el.labels[0].innerText.trim() : null,
                        text: (el.innerText || el.textContent || '').trim().slice(0, 120)
                    }))""",
                selector,
            )
            for item in items:
                item["frame_url"] = frame.url
                collected.append(item)
        except Exception:
            continue
    return collected


def run_supervised_discovery(
    output_dir: str | Path | None = None,
    start_url: str | None = None,
    profile_dir: str | Path | None = None,
) -> Path:
    """Interactive supervised discovery helper for the first live run (§1.1, §2.1, §2.4, §2.6, §5).

    Opens VCP (`https://luxotticavisioncareportal.com/luxvisioncare/loginForm.emvc`) in a headed
    browser, pauses while the operator signs in manually (Lux ID + password + Store ID 9669),
    verifies the `TARGET OPTICAL - 9669` header, and records VCP search-form inputs and Submitted
    Requests table column/status labels without submitting any real patient data.
    Handles portals that open new tabs or render inside iframes.
    """
    from playwright.sync_api import sync_playwright

    repo_root = Path(__file__).resolve().parent.parent
    default_dir = repo_root / "runs"
    out_dir = Path(output_dir) if output_dir else default_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    prof_dir = Path(profile_dir) if profile_dir else (repo_root / "browser_state" / "profile")
    prof_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = out_dir / f"discovery_{ts}.json"
    target_url = start_url or DEFAULT_VCP_SELECTORS.start_url

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(str(prof_dir), headless=False)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(target_url, wait_until="domcontentloaded")

            print("\n=== Assignment / VCP Supervised First-Run Discovery (§1 / §2 / §5) ===", flush=True)
            print(f"Opened: {target_url} (landed on: {page.url})", flush=True)
            print("1. Sign in manually in the browser (6-digit Lux ID + vault password + Store ID 9669).", flush=True)
            input("2. Once on the VCP home screen (header 'TARGET OPTICAL - 9669'), press ENTER here... ")

            home_page = _active_page(context)
            home_url = home_page.url
            all_open_tab_urls = [p.url for p in context.pages if not p.is_closed()]
            vcp_challenge = input("Did VCP prompt for any additional challenge during sign-in? (no / describe): ").strip()

            # Sanitized store header check (matching TARGET OPTICAL - \d+ or <header> text, no PHI)
            store_header_observed: list[str] = []
            for frame in home_page.frames:
                try:
                    hdr_texts = frame.evaluate(
                        """() => {
                            const out = [];
                            document.querySelectorAll('header, .header, #header, .store-info').forEach(el => {
                                const t = (el.innerText || '').trim();
                                if (t) out.push(t.slice(0, 120));
                            });
                            const bodyTxt = (document.body && document.body.innerText) || '';
                            const m = bodyTxt.match(/TARGET\\s+OPTICAL\\s*-\\s*\\d+/i);
                            if (m) out.push(m[0]);
                            return out;
                        }"""
                    )
                    for ht in hdr_texts:
                        if ht not in store_header_observed:
                            store_header_observed.append(ht)
                except Exception:
                    continue

            nav_elements = [
                x
                for x in _collect_controls_across_frames(
                    home_page, "a, button, [role='menuitem'], [role='link']"
                )
                if x.get("text")
            ]
            print(f"Captured VCP Home URL: {home_url} ({len(nav_elements)} nav controls)", flush=True)

            print("\n3. In the browser, open the VCP Eligibility Request / Search form (DO NOT submit patient data).", flush=True)
            input("   Press ENTER once the search form is visible... ")
            search_page = _active_page(context)
            search_url = search_page.url
            search_form_fields = _collect_controls_across_frames(
                search_page, "input, select, textarea, button"
            )
            print(f"Captured VCP Search URL: {search_url} ({len(search_form_fields)} form controls)", flush=True)

            print("\n4. In the browser, click 'Submitted Requests' (DO NOT open any patient PHI).", flush=True)
            input("   Press ENTER once the Submitted Requests table headers are visible... ")
            submitted_page = _active_page(context)
            submitted_url = submitted_page.url
            raw_header_controls = _collect_controls_across_frames(
                submitted_page, "th, [role='columnheader'], table"
            )
            # Keep header texts only — never capture patient row PHI!
            submitted_headers: list[dict[str, Any]] = []
            for item in raw_header_controls:
                if item.get("tag") == "table":
                    # Extract only <th> / columnheader text inside table if any, not body rows
                    submitted_headers.append(
                        {
                            "tag": "table",
                            "id": item.get("id"),
                            "name": item.get("name"),
                            "frame_url": item.get("frame_url"),
                        }
                    )
                elif item.get("text"):
                    submitted_headers.append(
                        {
                            "tag": item.get("tag"),
                            "role": item.get("role"),
                            "id": item.get("id"),
                            "text": item.get("text"),
                            "frame_url": item.get("frame_url"),
                        }
                    )

            observed_statuses = input(
                "5. Type the exact status labels visible in Submitted Requests (e.g. Pending, Completed, Incomplete): "
            ).strip()

            eyefinity_ans = input(
                "\n6. Optional (§2.6): Check Eyefinity sign-in challenge now? (y/N): "
            ).strip().lower()
            eyefinity_notes: dict[str, Any] = {"checked": False}
            if eyefinity_ans in {"y", "yes"}:
                ef_page = context.new_page()
                ef_page.goto(DEFAULT_EYEFINITY_SELECTORS.start_url, wait_until="domcontentloaded")
                input("   Sign in to Eyefinity via vault, navigate to member search, then press ENTER... ")
                ef_active = _active_page(context)
                ef_challenge = input("   Did Eyefinity present a 2FA/login challenge? (no / describe): ").strip()
                ef_form_controls = _collect_controls_across_frames(
                    ef_active, "input, select, button"
                )
                eyefinity_notes = {
                    "checked": True,
                    "url_after_login": ef_active.url,
                    "challenge_observed": ef_challenge or "none reported",
                    "member_search_controls": ef_form_controls,
                }

            report = {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "vcp_start_url": target_url,
                "vcp_challenge_observed": vcp_challenge or "none reported",
                "vcp_home_url": home_url,
                "all_open_tab_urls_at_home": all_open_tab_urls,
                "store_header_observed": store_header_observed,
                "vcp_navigation_elements": nav_elements,
                "vcp_search_url": search_url,
                "vcp_search_form_fields": search_form_fields,
                "vcp_submitted_requests_url": submitted_url,
                "vcp_submitted_table_headers": submitted_headers,
                "vcp_observed_status_labels": observed_statuses,
                "eyefinity_discovery": eyefinity_notes,
            }
            report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(f"\nSaved discovery report to: {report_path}", flush=True)
            print("Update `assignment_verifier/selectors.py` (`confirmed_on_live_run = True`) and `SPEC.md` before live batch runs.", flush=True)
        finally:
            context.close()

    return report_path


def _inspect_detail_structure_across_frames(page: Any) -> dict[str, Any]:
    """Capture strictly PHI-safe DOM structure (tables, static label->valueShape pairs, nav buttons/tabs)."""
    tables: list[dict[str, Any]] = []
    label_value_pairs: list[dict[str, Any]] = []
    action_controls: list[dict[str, Any]] = []
    tabs: list[dict[str, Any]] = []

    js_script = r"""() => {
        const LABEL_KW = /(plan|carrier|group|member|subscriber|primary|patient|dob|birth|auth|exam|copay|reimb|eligib|next|date|frame|allowance|lens|single|vision|\bsv\b|contact|\bcl\b|benefit|status|network|service|detail|material|fit|frequency|not\s+found|no\s+record|back|return|close)/i;
        const ACTION_KW = /(back|return|close|submitted|home|search|view|select|eligibility|benefits|print)/i;

        function classifyValueShape(raw) {
            const s = (raw || '').trim();
            if (!s) return 'empty';
            if (/^\$?\s*\d+(?:\.\d+)?(?:\s*\/\s*\$?\s*\d+(?:\.\d+)?)?$/.test(s) || /\$\s*\d+/.test(s)) return 'currency';
            if (/^\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4}$/.test(s) || /^\d{4}-\d{2}-\d{2}$/.test(s)) return 'date';
            if (/^(yes|no|y|n|eligible|not\s+eligible|ineligible|active|inactive)$/i.test(s)) return 'yes_no';
            if (/^[A-Za-z0-9\-]{3,24}$/.test(s) && /\d/.test(s)) return 'alnum_code';
            return 'text';
        }

        function cssPath(el) {
            if (!el || !el.tagName) return null;
            if (el.id) return '#' + el.id;
            const parts = [];
            let cur = el;
            let depth = 0;
            while (cur && cur.tagName && depth < 4) {
                let seg = cur.tagName.toLowerCase();
                if (cur.id) {
                    parts.unshift('#' + cur.id);
                    break;
                }
                const cls = (typeof cur.className === 'string' ? cur.className : '')
                    .trim().split(/\s+/).filter(Boolean).slice(0, 2);
                if (cls.length) seg += '.' + cls.join('.');
                parts.unshift(seg);
                cur = cur.parentElement;
                depth += 1;
            }
            return parts.join(' > ');
        }

        function describeEl(el) {
            if (!el || !el.tagName) return null;
            const colIdx = (el.tagName === 'TD' || el.tagName === 'TH') ? el.cellIndex : null;
            return {
                tag: el.tagName.toLowerCase(),
                id: el.id || null,
                name: el.getAttribute('name') || null,
                className: (typeof el.className === 'string' ? el.className.trim() : '') || null,
                colIndex: colIdx,
                cssPath: cssPath(el),
                valueShape: classifyValueShape(el.value !== undefined && el.tagName === 'INPUT' ? el.value : (el.innerText || el.textContent || ''))
            };
        }

        function sanitizeLabel(raw) {
            let s = (raw || '').replace(/\s+/g, ' ').trim();
            if (s.includes(':')) s = s.split(':')[0].trim() + ':';
            s = s.replace(/\d+/g, '#').slice(0, 60);
            return s;
        }

        const outTables = [];
        document.querySelectorAll('table').forEach((tbl, tIdx) => {
            const headers = Array.from(tbl.querySelectorAll('th, [role="columnheader"]'))
                .map(h => sanitizeLabel(h.innerText || h.textContent || ''))
                .filter(Boolean)
                .slice(0, 20);
            const firstRow = tbl.querySelector('tbody tr');
            const firstRowCols = firstRow ? firstRow.querySelectorAll('td').length : 0;
            outTables.push({
                tableIndex: tIdx,
                id: tbl.id || null,
                className: (typeof tbl.className === 'string' ? tbl.className.trim() : '') || null,
                headers,
                firstRowColCount: firstRowCols
            });
        });

        const outPairs = [];
        const seen = new Set();
        const candidates = document.querySelectorAll("label, th, dt, strong, b, td, .label, [class*='label' i]");
        candidates.forEach(el => {
            if (el.tagName === 'TD' && el.children.length > 2) return;
            const rawTxt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
            if (!rawTxt || rawTxt.length > 80) return;
            if (!LABEL_KW.test(rawTxt)) return;

            let target = null;
            if (el.tagName === 'LABEL' && el.getAttribute('for')) {
                target = document.getElementById(el.getAttribute('for'));
            }
            if (!target && el.nextElementSibling) {
                target = el.nextElementSibling;
            }
            if (!target && (el.tagName === 'STRONG' || el.tagName === 'B') && el.parentElement) {
                target = el.parentElement.nextElementSibling || el.parentElement;
            }

            const key = (el.tagName + '|' + (el.id || '') + '|' + sanitizeLabel(rawTxt) + '|' + (target ? cssPath(target) : ''));
            if (seen.has(key)) return;
            seen.add(key);

            outPairs.push({
                labelText: sanitizeLabel(rawTxt),
                labelEl: {
                    tag: el.tagName.toLowerCase(),
                    id: el.id || null,
                    className: (typeof el.className === 'string' ? el.className.trim() : '') || null,
                    colIndex: (el.tagName === 'TD' || el.tagName === 'TH') ? el.cellIndex : null,
                    rowIndex: el.parentElement && el.parentElement.tagName === 'TR' ? el.parentElement.rowIndex : null,
                    cssPath: cssPath(el)
                },
                pairedValueEl: describeEl(target)
            });
        });

        const outActions = [];
        document.querySelectorAll("a, button, input[type='button'], input[type='submit']").forEach(el => {
            const txt = (el.value || el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
            if (!txt || txt.length > 60 || !ACTION_KW.test(txt)) return;
            const href = el.getAttribute('href');
            outActions.push({
                tag: el.tagName.toLowerCase(),
                id: el.id || null,
                name: el.getAttribute('name') || null,
                className: (typeof el.className === 'string' ? el.className.trim() : '') || null,
                hrefPattern: href ? href.replace(/\d+/g, '<NUM>') : null,
                text: txt.replace(/\d+/g, '#')
            });
        });

        const outTabs = [];
        document.querySelectorAll("[role='tab'], .tab, ul.tabs li").forEach(el => {
            const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
            if (!txt) return;
            outTabs.push({
                tag: el.tagName.toLowerCase(),
                id: el.id || null,
                className: (typeof el.className === 'string' ? el.className.trim() : '') || null,
                text: txt.replace(/\d+/g, '#')
            });
        });

        return { tables: outTables, labelValuePairs: outPairs.slice(0, 150), actionControls: outActions.slice(0, 60), tabs: outTabs.slice(0, 20) };
    }"""

    for frame in page.frames:
        try:
            res = frame.evaluate(js_script)
            for t in res.get("tables", []):
                t["frame_url"] = frame.url
                tables.append(t)
            for p in res.get("labelValuePairs", []):
                p["frame_url"] = frame.url
                label_value_pairs.append(p)
            for a in res.get("actionControls", []):
                a["frame_url"] = frame.url
                action_controls.append(a)
            for tb in res.get("tabs", []):
                tb["frame_url"] = frame.url
                tabs.append(tb)
        except Exception:
            continue

    return {
        "page_url": page.url,
        "tables": tables,
        "label_value_pairs": label_value_pairs,
        "action_controls": action_controls,
        "tabs": tabs,
    }


def _inspect_results_list_structure_across_frames(page: Any) -> dict[str, Any]:
    """Capture strictly PHI-safe table/row/card anatomy for search result lists (no patient text)."""
    js_script = r"""() => {
        function classifyValueShape(raw) {
            const s = (raw || '').trim();
            if (!s) return 'empty';
            if (/^\$?\s*\d+(?:\.\d+)?$/.test(s)) return 'currency';
            if (/^\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4}$/.test(s) || /^\d{4}-\d{2}-\d{2}$/.test(s)) return 'date';
            if (/^(yes|no|eligible|not\s+eligible|active|inactive)$/i.test(s)) return 'yes_no';
            if (/^[A-Za-z0-9\-]{3,24}$/.test(s) && /\d/.test(s)) return 'alnum_code';
            return 'text';
        }
        const tables = [];
        document.querySelectorAll('table').forEach((tbl, idx) => {
            const headers = Array.from(tbl.querySelectorAll('th, [role="columnheader"]'))
                .map(h => (h.innerText || h.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 50))
                .filter(Boolean);
            const rows = tbl.querySelectorAll('tbody tr');
            const firstRow = rows.length ? rows[0] : null;
            const cells = firstRow ? Array.from(firstRow.querySelectorAll('td')).map((td, cIdx) => {
                const links = Array.from(td.querySelectorAll('a, button, input[type="button"], input[type="submit"]')).map(el => ({
                    tag: el.tagName.toLowerCase(),
                    id: el.id || null,
                    className: (typeof el.className === 'string' ? el.className.trim() : '') || null,
                    hrefPattern: el.getAttribute('href') ? el.getAttribute('href').replace(/\d+/g, '<NUM>') : null,
                    onclickPattern: el.getAttribute('onclick') ? el.getAttribute('onclick').replace(/\d+/g, '<NUM>').slice(0, 80) : null,
                    buttonText: (el.value || el.innerText || '').trim().replace(/\d+/g, '#').slice(0, 30)
                }));
                return {
                    colIndex: cIdx,
                    id: td.id || null,
                    className: (typeof td.className === 'string' ? td.className.trim() : '') || null,
                    valueShape: classifyValueShape(td.innerText || ''),
                    childTags: Array.from(td.children).map(c => c.tagName.toLowerCase()),
                    actionChildren: links
                };
            }) : [];
            tables.push({
                tableIndex: idx,
                id: tbl.id || null,
                className: (typeof tbl.className === 'string' ? tbl.className.trim() : '') || null,
                rowCount: rows.length,
                headers,
                firstRowCells: cells
            });
        });

        const gridRows = [];
        document.querySelectorAll("[role='row'], mat-row, .mat-row, [class*='member-row' i], [class*='result-row' i], [class*='search-result' i]").forEach((row, rIdx) => {
            if (rIdx >= 3) return;
            const cells = Array.from(row.querySelectorAll("[role='cell'], [role='gridcell'], mat-cell, .mat-cell, td, button, a")).slice(0, 12).map((c, cIdx) => ({
                idx: cIdx,
                tag: c.tagName.toLowerCase(),
                id: c.id || null,
                className: (typeof c.className === 'string' ? c.className.trim() : '') || null,
                role: c.getAttribute('role') || null,
                valueShape: classifyValueShape(c.innerText || '')
            }));
            gridRows.push({
                rowIndex: rIdx,
                tag: row.tagName.toLowerCase(),
                id: row.id || null,
                className: (typeof row.className === 'string' ? row.className.trim() : '') || null,
                cells
            });
        });
        return { tables, gridRows };
    }"""

    all_tables: list[dict[str, Any]] = []
    all_grid_rows: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            res = frame.evaluate(js_script)
            for t in res.get("tables", []):
                t["frame_url"] = frame.url
                all_tables.append(t)
            for r in res.get("gridRows", []):
                r["frame_url"] = frame.url
                all_grid_rows.append(r)
        except Exception:
            continue
    return {"page_url": page.url, "tables": all_tables, "grid_rows": all_grid_rows}


def run_supervised_detail_discovery(
    output_dir: str | Path | None = None,
    profile_dir: str | Path | None = None,
) -> Path:
    """Phase 2 PHI-safe structure discovery for remaining [TO CONFIRM] selectors (§2.1, §2.4, §2.5, §2.6, §5).

    Captures ONLY DOM structure, `<option>` labels, `valueShape` classifications, and sanitized
    enum status strings — never stores patient names, DOBs, SSNs, or member IDs.
    """
    from playwright.sync_api import sync_playwright

    repo_root = Path(__file__).resolve().parent.parent
    default_dir = repo_root / "runs"
    out_dir = Path(output_dir) if output_dir else default_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    prof_dir = Path(profile_dir) if profile_dir else (repo_root / "browser_state" / "profile")
    prof_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = out_dir / f"discovery_detail_{ts}.json"

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(str(prof_dir), headless=False)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(DEFAULT_VCP_SELECTORS.start_url, wait_until="domcontentloaded")

            print("\n=== Assignment / VCP Phase 2 PHI-Safe Structure Discovery (§2.1 / §2.4 / §2.5 / §2.6) ===", flush=True)
            print(f"Opened: {DEFAULT_VCP_SELECTORS.start_url}", flush=True)
            print("1. Sign in manually to VCP (6-digit Lux ID + vault password + Store ID 9669).", flush=True)
            input("   Once on VCP Home (membersearch.emvc visible), press ENTER here... ")

            vcp_home = _active_page(context, host_substring="luxotticavisioncareportal.com")
            print(f"Inspecting VCP Home tab: {vcp_home.url}", flush=True)
            carrier_options: list[dict[str, Any]] = []
            modal_containers: list[dict[str, Any]] = []
            for frame in vcp_home.frames:
                try:
                    opts = frame.evaluate(
                        """() => {
                            const sel = document.querySelector('select#carrierCombo');
                            if (!sel) return [];
                            return Array.from(sel.options || []).map(o => ({
                                value: o.value,
                                text: (o.text || '').trim()
                            }));
                        }"""
                    )
                    if opts:
                        carrier_options = opts
                    modals = frame.evaluate(
                        """() => ['#assignSubmitRequest', '#superiorSubmitRequest', '#UHCPhoneSubmitRequest'].map(sel => {
                            const el = document.querySelector(sel);
                            if (!el) return null;
                            const parent = el.closest('div, form, section');
                            return {
                                selector: sel,
                                parentTag: parent ? parent.tagName.toLowerCase() : null,
                                parentId: parent ? (parent.id || null) : null,
                                parentClass: parent && typeof parent.className === 'string' ? parent.className.trim() : null
                            };
                        }).filter(Boolean)"""
                    )
                    for m in modals:
                        m["frame_url"] = frame.url
                        modal_containers.append(m)
                except Exception:
                    continue
            print(f"Captured {len(carrier_options)} carrier options from #carrierCombo.", flush=True)

            print("\n2. In Chromium, click 'Submitted Request' so the table is visible (DO NOT open a patient row yet).", flush=True)
            input("   Press ENTER once Submitted Request is visible... ")
            sub_page = _active_page(context, host_substring="luxotticavisioncareportal.com")
            print(f"Inspecting VCP Submitted Request tab: {sub_page.url}", flush=True)

            sub_controls: list[dict[str, Any]] = []
            sub_table_anatomy: dict[str, Any] = {}
            distinct_statuses: list[str] = []
            for frame in sub_page.frames:
                try:
                    if "submittedrequest" in frame.url.lower() or frame.locator("table#submittedRequest").count() > 0:
                        controls = frame.evaluate(
                            """() => Array.from(document.querySelectorAll('input, select, button')).map(el => ({
                                tag: el.tagName.toLowerCase(),
                                type: el.getAttribute('type') || null,
                                id: el.id || null,
                                name: el.getAttribute('name') || null,
                                placeholder: el.getAttribute('placeholder') || null,
                                label: el.labels && el.labels.length ? el.labels[0].innerText.trim().slice(0, 60) : null,
                                text: (el.tagName === 'BUTTON' || el.type === 'submit' || el.type === 'button')
                                    ? (el.value || el.innerText || '').trim().slice(0, 60)
                                    : ''
                            }))"""
                        )
                        for c in controls:
                            c["frame_url"] = frame.url
                            sub_controls.append(c)

                        tbl_info = frame.evaluate(
                            """() => {
                                const tbl = document.querySelector('table#submittedRequest');
                                if (!tbl) return null;
                                const headers = Array.from(tbl.querySelectorAll('th')).map((th, i) => ({
                                    colIndex: i,
                                    text: (th.innerText || '').trim()
                                }));
                                const rows = Array.from(tbl.querySelectorAll('tbody tr'));
                                let firstRowAnatomy = [];
                                if (rows.length) {
                                    firstRowAnatomy = Array.from(rows[0].querySelectorAll('td')).map((td, cIdx) => {
                                        const link = td.querySelector('a, button, input[type="button"], input[type="submit"]');
                                        return {
                                            colIndex: cIdx,
                                            id: td.id || null,
                                            className: (typeof td.className === 'string' ? td.className.trim() : '') || null,
                                            childTags: Array.from(td.children).map(ch => ch.tagName.toLowerCase()),
                                            linkTag: link ? link.tagName.toLowerCase() : null,
                                            linkClass: link && typeof link.className === 'string' ? link.className.trim() : null,
                                            hrefPattern: link && link.getAttribute('href') ? link.getAttribute('href').replace(/\\d+/g, '<NUM>') : null,
                                            onclickPattern: link && link.getAttribute('onclick') ? link.getAttribute('onclick').replace(/\\d+/g, '<NUM>').slice(0, 80) : null
                                        };
                                    });
                                }
                                const statusHeader = headers.find(h => /status/i.test(h.text));
                                const statuses = new Set();
                                if (statusHeader) {
                                    rows.forEach(tr => {
                                        const tds = tr.querySelectorAll('td');
                                        if (tds[statusHeader.colIndex]) {
                                            const raw = (tds[statusHeader.colIndex].innerText || '').trim();
                                            if (/^[A-Za-z][A-Za-z \\/_-]{0,30}$/.test(raw)) {
                                                statuses.add(raw);
                                            }
                                        }
                                    });
                                }
                                return {
                                    rowCount: rows.length,
                                    headers,
                                    firstRowAnatomy,
                                    distinctStatuses: Array.from(statuses)
                                };
                            }"""
                        )
                        if tbl_info:
                            tbl_info["frame_url"] = frame.url
                            sub_table_anatomy = tbl_info
                            distinct_statuses = tbl_info.get("distinctStatuses", [])
                except Exception:
                    continue

            print(
                f"Captured Submitted Request controls ({len(sub_controls)}), "
                f"table rows={sub_table_anatomy.get('rowCount', 0)}, statuses={distinct_statuses}.",
                flush=True,
            )

            print("\n3. In Chromium, open ONE already-Completed request to show its Eligibility Detail page.", flush=True)
            input("   Press ENTER once the Completed Eligibility Detail page is visible... ")
            detail_snapshots: list[dict[str, Any]] = []
            vcp_detail_page1 = _active_page(context, host_substring="luxotticavisioncareportal.com")
            print(f"Inspecting VCP Detail tab #1: {vcp_detail_page1.url}", flush=True)
            snap1 = _inspect_detail_structure_across_frames(vcp_detail_page1)
            detail_snapshots.append({"snapshot_index": 1, **snap1})
            print(
                f"Captured VCP Detail snapshot #1: {len(snap1['tables'])} tables, "
                f"{len(snap1['label_value_pairs'])} label->valueShape pairs.",
                flush=True,
            )

            second_ans = input(
                "   Inspect a second Completed detail page (e.g. VSP vs Assignment)? (y/N): "
            ).strip().lower()
            if second_ans in {"y", "yes"}:
                input("   Open the second Completed Eligibility Detail page in Chromium, then press ENTER... ")
                vcp_detail_page2 = _active_page(context, host_substring="luxotticavisioncareportal.com")
                print(f"Inspecting VCP Detail tab #2: {vcp_detail_page2.url}", flush=True)
                snap2 = _inspect_detail_structure_across_frames(vcp_detail_page2)
                detail_snapshots.append({"snapshot_index": 2, **snap2})
                print(
                    f"Captured VCP Detail snapshot #2: {len(snap2['tables'])} tables, "
                    f"{len(snap2['label_value_pairs'])} label->valueShape pairs.",
                    flush=True,
                )

            ef_ans = input(
                "\n4. Inspect Eyefinity result row & exam copay selectors? (Y/n): "
            ).strip().lower()
            eyefinity_detail: dict[str, Any] = {"checked": False}
            if ef_ans not in {"n", "no"}:
                ef_page = context.new_page()
                ef_page.goto(DEFAULT_EYEFINITY_SELECTORS.start_url, wait_until="domcontentloaded")
                print(
                    "   Sign in to Eyefinity via vault, navigate to member search, and run one VSP subscriber search "
                    "so the search results list is visible.",
                    flush=True,
                )
                input("   Press ENTER once Eyefinity search results are visible... ")
                ef_res_page = _active_page(context, host_substring="eyefinity.com")
                print(f"Inspecting Eyefinity results tab: {ef_res_page.url}", flush=True)
                ef_results_struct = _inspect_results_list_structure_across_frames(ef_res_page)
                print(
                    f"Captured Eyefinity results structure: {len(ef_results_struct['tables'])} tables, "
                    f"{len(ef_results_struct['grid_rows'])} grid rows.",
                    flush=True,
                )

                input("   Now open a member's Eligibility / Benefits view in Eyefinity, then press ENTER... ")
                ef_ben_page = _active_page(context, host_substring="eyefinity.com")
                print(f"Inspecting Eyefinity coverage-summary tab: {ef_ben_page.url}", flush=True)
                ef_benefits_struct = _inspect_detail_structure_across_frames(ef_ben_page)
                print(
                    f"Captured Eyefinity benefits structure: {len(ef_benefits_struct['tables'])} tables, "
                    f"{len(ef_benefits_struct['label_value_pairs'])} label->valueShape pairs.",
                    flush=True,
                )

                ef_plan_summary_struct: dict[str, Any] | None = None
                summary_link = ef_ben_page.locator(
                    DEFAULT_EYEFINITY_SELECTORS.vsp_plan_summary_link_selector
                )
                if summary_link.count() > 0:
                    input(
                        "   Click 'VSP Plan Summary' in Eyefinity (or press ENTER to auto-click it) "
                        "to capture the exam copay ($) selector... "
                    )
                    try:
                        if summary_link.first.is_visible():
                            summary_link.first.click()
                            ef_ben_page.wait_for_load_state("domcontentloaded")
                    except Exception:
                        pass
                    ef_summary_page = _active_page(context, host_substring="eyefinity.com")
                    print(f"Inspecting Eyefinity VSP Plan Summary tab: {ef_summary_page.url}", flush=True)
                    ef_plan_summary_struct = _inspect_detail_structure_across_frames(ef_summary_page)
                    print(
                        f"Captured Eyefinity VSP Plan Summary: {len(ef_plan_summary_struct['tables'])} tables, "
                        f"{len(ef_plan_summary_struct['label_value_pairs'])} label->valueShape pairs.",
                        flush=True,
                    )

                eyefinity_detail = {
                    "checked": True,
                    "results_structure": ef_results_struct,
                    "benefits_structure": ef_benefits_struct,
                    "vsp_plan_summary_structure": ef_plan_summary_struct,
                }

            report = {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "phi_redacted": True,
                "vcp_carrier_combo_options": carrier_options,
                "vcp_modal_containers": modal_containers,
                "vcp_submitted_request_controls": sub_controls,
                "vcp_submitted_table_anatomy": sub_table_anatomy,
                "vcp_completed_detail_snapshots": detail_snapshots,
                "eyefinity_detail_discovery": eyefinity_detail,
            }
            report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(f"\nSaved PHI-safe detail discovery report to: {report_path}", flush=True)
        finally:
            context.close()

    return report_path
