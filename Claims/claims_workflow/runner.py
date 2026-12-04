"""Sequential workflow orchestrator and Playwright portal backend (§1–§5)."""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

from .io_loader import names_match
from .models import (
    AlreadyFiledItem,
    ClaimsRunReport,
    DeviationItem,
    ErrorItem,
    EyeMedClaimRecord,
    FiledClaimOutcome,
    FilingExtractRow,
    FlagItem,
    IgnoreEntry,
    PaidCheckSummary,
    PaymentPostingOutcome,
    ProviderInfo,
    RevInvoice,
    SkippedIgnoreItem,
    StillOpenItem,
)
from .rules import (
    build_filing_payload,
    check_wrong_plan,
    classify_plan_category,
    evaluate_payment_match,
    find_extract_no_shows,
    is_assignment_claim_overdue,
    is_dummy_test_data,
    match_ignore_list,
    select_rev_invoice_for_auth,
)
from .run_logger import RunLogger
from .selectors import DEFAULT_LIVE_SELECTORS, ClaimsPortalSelectors


class UnconfirmedSelectorsError(RuntimeError):
    """Raised when live portal writes are attempted before --discover confirms §5 selectors."""


class SignInFailedError(RuntimeError):
    """Raised when sign-in fails twice on any portal (§1.2, §3.2)."""


class NoActiveAssociationsError(RuntimeError):
    """Raised when EyeMed shows 'You currently have no active associations' (§1.2)."""


class ProviderLocationTimeoutError(TimeoutError):
    """Raised when EyeMed Provider Location tab hangs on 'Updating...' past timeout (§1.6, §5)."""


class TabStallError(RuntimeError):
    """Raised when TAB stalls, fails sign-in, or reports site in use (§1.2, §3.2)."""


class LiveDummyDataGuardError(RuntimeError):
    """Hard stop if fictitious/dummy patient data is ever passed to a live run (§3)."""


class OperatorStopError(RuntimeError):
    """Raised immediately when the operator issues Stop / Hold mid-run (§3.2)."""


class ClaimSubmissionError(RuntimeError):
    """Raised when EyeMed returns an error on claim filing (e.g. 'Update UC Charges is failed.')."""

    def __init__(
        self,
        error_text: str,
        *,
        step_name: str = "Usual Charges",
        ref_number: str = "",
        group_id: str = "",
    ) -> None:
        super().__init__(error_text)
        self.error_text = error_text
        self.step_name = step_name
        self.ref_number = ref_number
        self.group_id = group_id


class ClaimsBackend(Protocol):
    """Abstract portal backend implemented by PlaywrightClaimsBackend and test doubles."""

    def ensure_eyemed_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]: ...

    def logout_and_reset_eyemed(self) -> None: ...

    def ensure_vcp_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]: ...

    def ensure_rev_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]: ...

    def ensure_tab_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]: ...

    def close_tab_session(self) -> None: ...

    def search_eyemed_submitted_and_pending(
        self, patient_name: str, dos: date
    ) -> list[EyeMedClaimRecord]: ...

    def search_eyemed_paid_assignment_claims(
        self, prefix: str = ""
    ) -> tuple[list[EyeMedClaimRecord], int]: ...

    def search_eyemed_claim_number_tab(
        self, status_filter: str = "Paid"
    ) -> dict[str, Any]: ...

    def search_eyemed_provider_location(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> list[EyeMedClaimRecord]: ...

    def lookup_vcp_detail(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> FilingExtractRow | None: ...

    def lookup_assignment_group_search(self, plan_name: str) -> dict[str, Any]: ...

    def submit_assignment_claim(self, payload: dict[str, Any]) -> EyeMedClaimRecord: ...

    def void_eyemed_claim(self, claim_number: str) -> bool: ...

    def authorize_rev_invoice(
        self,
        invoice_number: str,
        patient_name: str,
        dos: date,
        exam_code: str = "",
    ) -> bool: ...

    def record_rev_payment(
        self,
        invoice: RevInvoice,
        amount: Decimal,
        payment_date: date,
        payer: str = "Eyemed",
    ) -> tuple[bool, Decimal]: ...


def _is_local_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme == "file":
        return True
    return parsed.hostname in ("127.0.0.1", "localhost")


class ClaimsWorkflowRunner:
    """Orchestrates wrong-plan void/resubmit, filing + Rev auth, and Paid payment recording."""

    def __init__(
        self,
        backend: ClaimsBackend,
        *,
        logger: RunLogger | None = None,
        ignore_entries: list[IgnoreEntry] | None = None,
        provider: ProviderInfo | None = None,
        as_of_date: date | None = None,
        is_live_mode: bool = True,
        stop_check: Callable[[], bool] | None = None,
        tab_cooldown_seconds: float = 900.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.backend = backend
        self.logger = logger or RunLogger()
        self.ignore_entries = ignore_entries or []
        self.provider = provider or ProviderInfo()
        self.as_of_date = as_of_date or date.today()
        self.is_live_mode = is_live_mode
        self.stop_check = stop_check
        self.tab_cooldown_seconds = tab_cooldown_seconds
        self.sleep_fn = sleep_fn
        self._eyemed_signed_in = False
        self._vcp_signed_in = False
        self._rev_signed_in = False

    def _check_stop(self) -> None:
        if self.stop_check and self.stop_check():
            self.logger.log_event("operator_stop_halt")
            raise OperatorStopError("Operator issued Stop / Hold mid-run.")

    def _guard_live_dummy(
        self,
        *,
        patient_name: str = "",
        member_id: str = "",
        group_id: str = "",
        invoice_number: str = "",
    ) -> None:
        if self.is_live_mode and is_dummy_test_data(
            patient_name=patient_name,
            member_id=member_id,
            group_id=group_id,
            invoice_number=invoice_number,
        ):
            self.logger.log_event(
                "live_dummy_data_blocked",
                patient=patient_name,
                invoice=invoice_number,
            )
            raise LiveDummyDataGuardError(
                f"Refusing to run fictitious/dummy record ({patient_name!r}) in live mode (§3)."
            )

    def ensure_eyemed_ready(self) -> None:
        if self._eyemed_signed_in:
            return
        try:
            self.backend.ensure_eyemed_signed_in(is_retry=False)
            self._eyemed_signed_in = True
        except NoActiveAssociationsError as first_err:
            self.logger.log_event("eyemed_no_active_associations_retry", error=str(first_err))
            self.backend.logout_and_reset_eyemed()
            try:
                self.backend.ensure_eyemed_signed_in(is_retry=True)
                self._eyemed_signed_in = True
            except (NoActiveAssociationsError, SignInFailedError) as second_err:
                self.logger.log_event("eyemed_signin_failed_twice", error=str(second_err))
                raise SignInFailedError(
                    f"EyeMed sign-in failed twice: {second_err}"
                ) from second_err
        except SignInFailedError as first_err:
            self.logger.log_event("eyemed_signin_retry", error=str(first_err))
            self.backend.logout_and_reset_eyemed()
            try:
                self.backend.ensure_eyemed_signed_in(is_retry=True)
                self._eyemed_signed_in = True
            except SignInFailedError as second_err:
                self.logger.log_event("eyemed_signin_failed_twice", error=str(second_err))
                raise

    def ensure_vcp_ready(self) -> None:
        if self._vcp_signed_in:
            return
        try:
            self.backend.ensure_vcp_signed_in(is_retry=False)
            self._vcp_signed_in = True
        except SignInFailedError as first_err:
            self.logger.log_event("vcp_signin_retry", error=str(first_err))
            try:
                self.backend.ensure_vcp_signed_in(is_retry=True)
                self._vcp_signed_in = True
            except SignInFailedError as second_err:
                self.logger.log_event("vcp_signin_failed_twice", error=str(second_err))
                raise

    def ensure_rev_ready(self) -> None:
        if self._rev_signed_in:
            return
        try:
            self.backend.ensure_rev_signed_in(is_retry=False)
            self._rev_signed_in = True
        except SignInFailedError as first_err:
            self.logger.log_event("rev_signin_retry", error=str(first_err))
            try:
                self.backend.ensure_rev_signed_in(is_retry=True)
                self._rev_signed_in = True
            except SignInFailedError as second_err:
                self.logger.log_event("rev_signin_failed_twice", error=str(second_err))
                raise

    def ensure_tab_ready_with_cooldown(self) -> None:
        """Handle TAB stall/in-use: close session, wait 15m idle, retry once (§1.2, §3.2)."""
        try:
            self.backend.ensure_tab_signed_in(is_retry=False)
        except TabStallError as first_err:
            self.logger.log_event(
                "tab_stall_cooldown",
                error=str(first_err),
                cooldown_seconds=self.tab_cooldown_seconds,
            )
            self.backend.close_tab_session()
            if self.tab_cooldown_seconds > 0:
                self.sleep_fn(self.tab_cooldown_seconds)
            try:
                self.backend.ensure_tab_signed_in(is_retry=True)
            except TabStallError as second_err:
                self.logger.log_event("tab_stall_failed_twice", error=str(second_err))
                raise

    def _find_extract_match(
        self,
        extract_rows: list[FilingExtractRow],
        patient_name: str,
        dos: date,
    ) -> FilingExtractRow | None:
        for row in extract_rows:
            if row.dos == dos and names_match(row.patient_name, patient_name):
                return row
        return None

    def _record_skip_ignore(
        self,
        report: ClaimsRunReport,
        entry: IgnoreEntry,
        *,
        patient_name: str,
        dos: date | None,
        rev_invoice: str,
        context: str,
    ) -> None:
        dos_str = dos.isoformat() if dos else entry.dos
        self.logger.log_event(
            "skipped_per_ignore_list",
            patient=patient_name,
            dos=dos_str,
            rev_invoice=rev_invoice,
            reason=entry.reason,
            context=context,
        )
        report.skipped_ignore.append(
            SkippedIgnoreItem(
                patient_name=patient_name,
                dos=dos_str,
                rev_invoice_number=rev_invoice,
                reason=entry.reason or "skipped per ignore list",
                context=context,
            )
        )

    def run_void_and_resubmit_check(
        self,
        prior_claims: list[EyeMedClaimRecord],
        rev_invoices: list[RevInvoice],
        extract_rows: list[FilingExtractRow],
        report: ClaimsRunReport,
    ) -> None:
        """Void wrong-plan prior claims and resubmit under the authoritative VCP plan (§2.5)."""
        for claim in prior_claims:
            self._check_stop()
            if claim.plan_type != "assignment" or claim.status.lower() in ("voided", "paid"):
                continue
            if claim.dos is None:
                continue

            ignore_hit = match_ignore_list(
                self.ignore_entries,
                patient_name=claim.patient_name,
                dos=claim.dos,
                rev_invoice=claim.rev_invoice_number,
            )
            if ignore_hit is not None:
                self._record_skip_ignore(
                    report,
                    ignore_hit,
                    patient_name=claim.patient_name,
                    dos=claim.dos,
                    rev_invoice=claim.rev_invoice_number,
                    context="void_check",
                )
                continue

            self._guard_live_dummy(
                patient_name=claim.patient_name,
                member_id=claim.member_id,
                group_id=claim.group_id,
                invoice_number=claim.rev_invoice_number,
            )

            vcp_detail = self._find_extract_match(extract_rows, claim.patient_name, claim.dos)
            if vcp_detail is None or not vcp_detail.plan_id:
                self.ensure_vcp_ready()
                vcp_detail = self.backend.lookup_vcp_detail(
                    claim.patient_name, claim.dos, claim.member_id
                )
            if vcp_detail is None or not check_wrong_plan(claim, vcp_detail):
                continue

            self.ensure_eyemed_ready()
            voided_ok = self.backend.void_eyemed_claim(claim.claim_number)
            if not voided_ok:
                self.logger.log_event(
                    "void_failed_abort_resubmit",
                    claim_number=claim.claim_number,
                    patient=claim.patient_name,
                )
                report.flags.append(
                    FlagItem(
                        title=f"Wrong plan on {claim.patient_name} ({claim.claim_number}) — void failed",
                        summary=(
                            f"Filed under group {claim.group_id}, VCP shows {vcp_detail.plan_id}. "
                            "Void attempt failed; did NOT file a duplicate claim."
                        ),
                    )
                )
                continue

            inv, inv_status = select_rev_invoice_for_auth(rev_invoices, claim.patient_name, claim.dos)
            if inv is None:
                report.flags.append(
                    FlagItem(
                        title=f"Voided wrong-plan claim {claim.claim_number} — Rev invoice unavailable ({inv_status})",
                        summary=(
                            f"Voided {claim.claim_number} for {claim.patient_name}, "
                            f"but could not isolate a single Rev invoice ({inv_status})."
                        ),
                    )
                )
                continue

            payload, payload_flags = build_filing_payload(
                inv,
                vcp_detail,
                vcp_detail,
                provider=self.provider,
            )
            if payload is None:
                report.flags.append(
                    FlagItem(
                        title=f"Voided wrong-plan claim {claim.claim_number} — resubmit blocked",
                        summary=f"Cannot resubmit {claim.patient_name}: {', '.join(payload_flags)}.",
                    )
                )
                continue

            try:
                new_claim = self.backend.submit_assignment_claim(payload)
            except ClaimSubmissionError as exc:
                report.errors.append(
                    ErrorItem(
                        patient_name=claim.patient_name,
                        plan=payload["carrier"],
                        dos=claim.dos,
                        rev_invoice_number=inv.invoice_number,
                        amount=inv.balance_due,
                        group_id=payload["group_id"],
                        ref_number=exc.ref_number,
                        error_text=exc.error_text,
                        step_name=exc.step_name,
                    )
                )
                continue

            self.ensure_rev_ready()
            auth_ok = self.backend.authorize_rev_invoice(
                inv.invoice_number,
                inv.patient_name,
                inv.dos,
                inv.exam_code,
            )
            report.filed_claims.append(
                FiledClaimOutcome(
                    pass_number=1,
                    patient_name=inv.patient_name,
                    dos=inv.dos,
                    exam_code=inv.exam_code,
                    plan_carrier=payload["carrier"],
                    claim_number=new_claim.claim_number,
                    ref_number=new_claim.ref_number,
                    group_id=payload["group_id"],
                    group_label=payload["plan_name"],
                    auth=payload["auth"],
                    pos_insurance=new_claim.eyemed_paid,
                    pos_member=new_claim.member_resp,
                    pos_write_off=new_claim.discount,
                    rev_invoice_number=inv.invoice_number,
                    authorized_verified=auth_ok,
                    voided_claim_number=claim.claim_number,
                )
            )
            self.logger.log_event(
                "void_and_resubmitted",
                voided_claim=claim.claim_number,
                new_claim=new_claim.claim_number,
                group_id=payload["group_id"],
                rev_invoice=inv.invoice_number,
                authorized_verified=auth_ok,
            )

    def run_filing(
        self,
        pending_invoices: list[RevInvoice],
        all_rev_invoices: list[RevInvoice],
        extract_rows: list[FilingExtractRow],
        report: ClaimsRunReport,
        *,
        pass_number: int = 1,
    ) -> None:
        """File assignment claims from Rev Pending CSV oldest-first and authorize in Rev (§1.3–§2.5)."""
        # Never bill patients in extract/printouts who have no Rev invoice (§1.9, §3)
        for no_show in find_extract_no_shows(extract_rows, all_rev_invoices):
            ignore_hit = match_ignore_list(
                self.ignore_entries,
                patient_name=no_show.patient_name,
                dos=no_show.dos,
            )
            if ignore_hit is not None:
                self._record_skip_ignore(
                    report,
                    ignore_hit,
                    patient_name=no_show.patient_name,
                    dos=no_show.dos,
                    rev_invoice="",
                    context="no_show_extract",
                )
                continue
            msg = (
                f"Skipped, no Rev invoice found in either export (not filed): "
                f"{no_show.patient_name} (DOS {no_show.dos.strftime('%b')} {no_show.dos.day})."
            )
            if not any(o.message == msg for o in report.still_open):
                report.still_open.append(StillOpenItem(message=msg))

        ordered = sorted(pending_invoices, key=lambda inv: (inv.dos, inv.invoice_number))
        for inv in ordered:
            self._check_stop()

            ignore_hit = match_ignore_list(
                self.ignore_entries,
                patient_name=inv.patient_name,
                dos=inv.dos,
                rev_invoice=inv.invoice_number,
            )
            if ignore_hit is not None:
                self._record_skip_ignore(
                    report,
                    ignore_hit,
                    patient_name=inv.patient_name,
                    dos=inv.dos,
                    rev_invoice=inv.invoice_number,
                    context="filing",
                )
                continue

            self._guard_live_dummy(
                patient_name=inv.patient_name,
                invoice_number=inv.invoice_number,
            )

            if inv.dos > self.as_of_date:
                report.still_open.append(
                    StillOpenItem(
                        message=(
                            f"{inv.dos.strftime('%b')} {inv.dos.day} patient {inv.patient_name} "
                            "was not filed — exam has not happened yet."
                        )
                    )
                )
                continue

            if classify_plan_category(inv.payer) == "eyemed":
                # EyeMed-plan claims are not assignment claims (§0)
                continue

            self.ensure_eyemed_ready()
            existing_claims = self.backend.search_eyemed_submitted_and_pending(
                inv.patient_name, inv.dos
            )
            active_existing = [
                c
                for c in existing_claims
                if c.status.strip().lower() not in ("voided", "not submitted")
            ]
            if active_existing:
                claim = active_existing[0]
                report.already_filed.append(
                    AlreadyFiledItem(
                        patient_name=inv.patient_name,
                        dos=inv.dos,
                        claim_number=claim.claim_number,
                        member_id=claim.member_id,
                        rev_invoice_number=inv.invoice_number,
                        status=claim.status or "Pending Payment",
                        entry_date=claim.entry_date,
                    )
                )
                if inv.status.strip().lower() == "pending":
                    selected, reason = select_rev_invoice_for_auth(
                        pending_invoices, inv.patient_name, inv.dos, inv.exam_code
                    )
                    if selected is None:
                        report.flags.append(
                            FlagItem(
                                title=f"Ambiguous duplicate Rev invoice for {inv.patient_name}",
                                summary=f"Left invoice Pending ({reason}); do not guess (§3).",
                            )
                        )
                    else:
                        self.ensure_rev_ready()
                        self.backend.authorize_rev_invoice(
                            selected.invoice_number,
                            selected.patient_name,
                            selected.dos,
                            selected.exam_code,
                        )
                continue

            extract_row = self._find_extract_match(extract_rows, inv.patient_name, inv.dos)
            vcp_detail: FilingExtractRow | None = None
            if extract_row is None or extract_row.dob is None or extract_row.dob_source != "vcp":
                self.ensure_vcp_ready()
                vcp_detail = self.backend.lookup_vcp_detail(
                    inv.patient_name,
                    inv.dos,
                    extract_row.member_id if extract_row else "",
                )
            else:
                vcp_detail = extract_row

            if vcp_detail and vcp_detail.benefits_unclear and vcp_detail.plan_name:
                group_info = self.backend.lookup_assignment_group_search(vcp_detail.plan_name)
                if group_info.get("resolved"):
                    vcp_detail.benefits_unclear = False
                    if group_info.get("plan_id") and not vcp_detail.plan_id:
                        vcp_detail.plan_id = str(group_info["plan_id"])
                else:
                    report.flags.append(
                        FlagItem(
                            title=f"Unclear assignment plan benefits for {inv.patient_name}",
                            summary=(
                                f"Checked Assignment Group Search for '{vcp_detail.plan_name}'; "
                                "benefits remain unclear — held for review (§3)."
                            ),
                        )
                    )
                    continue

            payload, payload_flags = build_filing_payload(
                inv,
                extract_row,
                vcp_detail,
                provider=self.provider,
            )
            if payload is None:
                report.flags.append(
                    FlagItem(
                        title=f"Skipped filing for {inv.patient_name} (Rev {inv.invoice_number})",
                        summary=f"Hold reason(s): {', '.join(payload_flags)}.",
                    )
                )
                continue

            for pf in payload_flags:
                if pf.startswith("tab_member_id_mismatch:"):
                    report.deviations.append(
                        DeviationItem(
                            patient_name=inv.patient_name,
                            claim_number="",
                            message=(
                                f"TAB member ID mismatch ({pf.split(':', 1)[1]}) — "
                                "filed using portal-working Member ID; flag mismatch in TAB and check-in."
                            ),
                        )
                    )

            try:
                submitted = self.backend.submit_assignment_claim(payload)
            except ClaimSubmissionError as exc:
                # §1.7 step 6 & §3: re-check Submitted Requests & Pending Payment before concluding outstanding
                rechecked = self.backend.search_eyemed_submitted_and_pending(
                    inv.patient_name, inv.dos
                )
                actually_filed = [
                    c
                    for c in rechecked
                    if c.status.strip().lower() not in ("voided", "not submitted")
                ]
                if actually_filed:
                    submitted = actually_filed[0]
                else:
                    self.logger.log_event(
                        "claim_submission_error",
                        patient=inv.patient_name,
                        rev_invoice=inv.invoice_number,
                        error=exc.error_text,
                        step=exc.step_name,
                    )
                    report.errors.append(
                        ErrorItem(
                            patient_name=inv.patient_name,
                            plan=payload["carrier"],
                            dos=inv.dos,
                            rev_invoice_number=inv.invoice_number,
                            amount=inv.balance_due,
                            group_id=exc.group_id or payload["group_id"],
                            ref_number=exc.ref_number,
                            error_text=exc.error_text,
                            step_name=exc.step_name,
                            claim_status="Not Submitted",
                            rev_status="Pending",
                        )
                    )
                    continue

            if submitted.status.strip().lower() == "not submitted":
                rechecked = self.backend.search_eyemed_submitted_and_pending(
                    inv.patient_name, inv.dos
                )
                actually_filed = [
                    c
                    for c in rechecked
                    if c.status.strip().lower() not in ("voided", "not submitted")
                ]
                if actually_filed:
                    submitted = actually_filed[0]
                else:
                    report.errors.append(
                        ErrorItem(
                            patient_name=inv.patient_name,
                            plan=payload["carrier"],
                            dos=inv.dos,
                            rev_invoice_number=inv.invoice_number,
                            amount=inv.balance_due,
                            group_id=payload["group_id"],
                            ref_number=submitted.ref_number,
                            error_text="Claim created but remains Not Submitted",
                            step_name="Submit",
                            claim_status="Not Submitted",
                            rev_status="Pending",
                        )
                    )
                    continue

            selected, auth_reason = select_rev_invoice_for_auth(
                pending_invoices, inv.patient_name, inv.dos, inv.exam_code
            )
            auth_verified = False
            if selected is None:
                report.flags.append(
                    FlagItem(
                        title=f"Ambiguous duplicate Rev invoice for {inv.patient_name}",
                        summary=(
                            f"Claim {submitted.claim_number} filed, but Rev invoice left Pending "
                            f"({auth_reason}); do not guess (§3)."
                        ),
                    )
                )
            else:
                self.ensure_rev_ready()
                auth_verified = self.backend.authorize_rev_invoice(
                    selected.invoice_number,
                    selected.patient_name,
                    selected.dos,
                    selected.exam_code,
                )

            report.filed_claims.append(
                FiledClaimOutcome(
                    pass_number=pass_number,
                    patient_name=inv.patient_name,
                    dos=inv.dos,
                    exam_code=inv.exam_code,
                    plan_carrier=payload["carrier"],
                    claim_number=submitted.claim_number,
                    ref_number=submitted.ref_number,
                    group_id=payload["group_id"],
                    group_label=payload["plan_name"],
                    auth=payload["auth"],
                    pos_insurance=submitted.eyemed_paid,
                    pos_member=submitted.member_resp,
                    pos_write_off=submitted.discount,
                    rev_invoice_number=inv.invoice_number,
                    authorized_verified=auth_verified,
                )
            )
            self.logger.log_event(
                "claim_filed",
                patient=inv.patient_name,
                claim_number=submitted.claim_number,
                rev_invoice=inv.invoice_number,
                authorized_verified=auth_verified,
            )

    def run_payments(
        self,
        authorized_invoices: list[RevInvoice],
        report: ClaimsRunReport,
        *,
        assignment_filter_prefix: str = "",
        prior_assignment_claims: list[EyeMedClaimRecord] | None = None,
    ) -> None:
        """Check Paid claims on EyeMed Claim Search and post matching payments in Rev (§1.5, §1.6, §2.4)."""
        self._check_stop()
        self.ensure_eyemed_ready()

        assign_claims, assign_total = self.backend.search_eyemed_paid_assignment_claims(
            assignment_filter_prefix
        )
        cn_summary = self.backend.search_eyemed_claim_number_tab("Paid")
        cn_claims: list[EyeMedClaimRecord] = list(cn_summary.get("claims", []))

        all_paid_claims = assign_claims + cn_claims
        seen_keys = {
            (c.claim_number, c.patient_name.lower(), c.dos) for c in all_paid_claims
        }

        # Fallback to Provider Location tab for active Authorized invoices not in recent 100
        for inv in authorized_invoices:
            self._check_stop()
            if not inv.active or inv.status.strip().lower() != "authorized":
                continue
            ignore_hit = match_ignore_list(
                self.ignore_entries,
                patient_name=inv.patient_name,
                dos=inv.dos,
                rev_invoice=inv.invoice_number,
            )
            if ignore_hit is not None:
                continue
            already_present = any(
                c.dos == inv.dos and names_match(c.patient_name, inv.patient_name)
                for c in all_paid_claims
            )
            if not already_present:
                try:
                    older_claims = self.backend.search_eyemed_provider_location(
                        inv.patient_name, inv.dos
                    )
                    for oc in older_claims:
                        key = (oc.claim_number, oc.patient_name.lower(), oc.dos)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            all_paid_claims.append(oc)
                except ProviderLocationTimeoutError as exc:
                    self.logger.log_event(
                        "provider_location_timeout_fallback",
                        patient=inv.patient_name,
                        dos=inv.dos.isoformat(),
                        error=str(exc),
                    )
                    # Stop querying Provider Location after a timeout hang; fall back cleanly (§1.6, §5)
                    break

        matched_posted = 0
        unmatched_paid = 0

        for claim in all_paid_claims:
            self._check_stop()
            ignore_hit = match_ignore_list(
                self.ignore_entries,
                patient_name=claim.patient_name,
                dos=claim.dos,
                rev_invoice=claim.rev_invoice_number,
            )
            if ignore_hit is not None:
                self._record_skip_ignore(
                    report,
                    ignore_hit,
                    patient_name=claim.patient_name,
                    dos=claim.dos,
                    rev_invoice=claim.rev_invoice_number,
                    context="payments",
                )
                continue

            self._guard_live_dummy(
                patient_name=claim.patient_name,
                member_id=claim.member_id,
                group_id=claim.group_id,
                invoice_number=claim.rev_invoice_number,
            )

            decision = evaluate_payment_match(claim, authorized_invoices)
            action = decision["action"]

            if action == "skip_not_paid":
                continue
            if action == "no_matching_invoice":
                unmatched_paid += 1
                continue
            if action == "hold_denied_or_rejected":
                report.flags.append(
                    FlagItem(
                        title=f"Denied/Rejected claim {claim.claim_number} ({claim.patient_name})",
                        summary="Flagged for manual review; do not refile automatically (§3).",
                    )
                )
                continue
            if action == "hold_secondary":
                inv = decision["invoice"]
                report.flags.append(
                    FlagItem(
                        title=f"Secondary insurance on Rev {inv.invoice_number} ({inv.patient_name})",
                        summary="Hold for manual review; do not assume primary filing covers it (§3).",
                    )
                )
                continue
            if action == "hold_ambiguous_invoice":
                report.flags.append(
                    FlagItem(
                        title=f"Multiple Authorized Rev invoices for {claim.patient_name}",
                        summary="Cannot post payment unambiguously; held for manual review.",
                    )
                )
                continue
            if action == "hold_variance_over_10":
                inv = decision["invoice"]
                diff = decision["diff"]
                report.flags.append(
                    FlagItem(
                        title=f"Payment variance > $10 on Rev {inv.invoice_number} ({inv.patient_name})",
                        summary=(
                            f"EyeMed paid ${claim.eyemed_paid:.2f} vs Rev balance ${inv.balance_due:.2f} "
                            f"(diff ${diff:.2f} > $10.00). Held for review — not posted (§2.4)."
                        ),
                    )
                )
                continue

            if action == "post_rev_balance":
                inv = decision["invoice"]
                amount_to_post: Decimal = decision["amount_to_post"]
                pay_date = claim.payment_date or self.as_of_date
                self.ensure_rev_ready()
                verified_paid, balance_after = self.backend.record_rev_payment(
                    inv, amount_to_post, pay_date, payer="Eyemed"
                )
                matched_posted += 1
                codes_str = ", ".join([inv.exam_code, *inv.other_codes]).strip(", ") or "exam-only"
                adj_str = f", -${abs(inv.write_off):.2f} adj" if inv.write_off else ""
                summary = f"{inv.invoice_number} ({codes_str}{adj_str})"
                report.payments_recorded.append(
                    PaymentPostingOutcome(
                        claim_number=claim.claim_number,
                        patient_name=inv.patient_name,
                        dos=inv.dos,
                        eyemed_paid=claim.eyemed_paid,
                        member_resp=claim.member_resp,
                        rev_invoice_number=inv.invoice_number,
                        invoice_summary=summary,
                        rev_payment_entered=amount_to_post,
                        balance_after=balance_after,
                        payment_date=pay_date,
                        within_ten_dollar_note=decision["within_ten_dollar_note"],
                        verified_paid=verified_paid,
                    )
                )
                self.logger.log_event(
                    "payment_recorded",
                    claim_number=claim.claim_number,
                    rev_invoice=inv.invoice_number,
                    amount=str(amount_to_post),
                    verified_paid=verified_paid,
                    balance_after=str(balance_after),
                )

        prior_list = prior_assignment_claims or []
        overdue = [c for c in prior_list if is_assignment_claim_overdue(c, self.as_of_date)]
        for ov in overdue:
            report.flags.append(
                FlagItem(
                    title=f"Assignment claim overdue (>14 days): {ov.patient_name} ({ov.claim_number})",
                    summary=f"Entered {ov.entry_date or ov.dos}; still {ov.status} after 2 weeks.",
                )
            )

        report.paid_check = PaidCheckSummary(
            assignment_paid_total=assign_total,
            assignment_filter_prefix=assignment_filter_prefix,
            assignment_filter_count=len(assign_claims),
            prior_assignment_total=len(prior_list),
            prior_assignment_paid_count=sum(
                1 for c in prior_list if c.status.strip().lower() == "paid"
            ),
            claim_number_paid_count=int(cn_summary.get("paid_count", len(cn_claims))),
            claim_number_pending_count=int(cn_summary.get("pending_count", 0)),
            claim_number_adjusted_count=int(cn_summary.get("adjusted_count", 0)),
            matched_posted_count=matched_posted,
            unmatched_paid_count=unmatched_paid,
        )


class PlaywrightClaimsBackend:
    """Headed/headless Playwright backend supporting live portals and local mock HTML tests."""

    def __init__(
        self,
        *,
        selectors: ClaimsPortalSelectors | None = None,
        headless: bool = False,
        manual_signin_timeout_ms: int = 180_000,
        user_data_dir: str | Path | None = None,
    ) -> None:
        self.selectors = selectors or DEFAULT_LIVE_SELECTORS
        self.headless = headless
        self.manual_signin_timeout_ms = manual_signin_timeout_ms
        self.user_data_dir = Path(user_data_dir) if user_data_dir else None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._eyemed_page: Any = None
        self._vcp_page: Any = None
        self._rev_page: Any = None
        self._tab_page: Any = None

    def _ensure_browser(self) -> None:
        if self._context is not None:
            return
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        if self.user_data_dir is not None:
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
            self._browser = None
            self._context = self._playwright.chromium.launch_persistent_context(
                str(self.user_data_dir), headless=self.headless
            )
        else:
            self._browser = self._playwright.chromium.launch(headless=self.headless)
            self._context = self._browser.new_context()

    def close(self) -> None:
        if self._context is not None:
            self._context.close()
            self._context = None
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    def _require_confirmed_for_url(self, url: str) -> None:
        if not _is_local_url(url) and not self.selectors.confirmed_on_live_run:
            raise UnconfirmedSelectorsError(
                "Live portal selectors are not yet confirmed. Run `python3 run_claims.py --discover` "
                "first and set `confirmed_on_live_run = True` in claims_workflow/selectors.py."
            )

    def _wait_for_login_or_ready(
        self, page: Any, ready_selector: str, portal_name: str
    ) -> dict[str, Any]:
        two_factor_observed = False
        _site = {"VCP": "assignment_verifier.vcp", "RevolutionEHR": "scripts.revolution"}.get(portal_name)
        if _site and page.locator(self.selectors.login_form_selector).count() > 0:
            _vault_autofill(page, _site)
        if page.locator(self.selectors.two_factor_selector).count() > 0:
            two_factor_observed = True
        if page.locator(self.selectors.login_form_selector).count() > 0 or two_factor_observed:
            try:
                page.wait_for_selector(ready_selector, timeout=self.manual_signin_timeout_ms)
            except Exception as exc:
                raise SignInFailedError(f"{portal_name} sign-in timed out or failed") from exc
        elif page.locator(ready_selector).count() == 0:
            try:
                page.wait_for_selector(ready_selector, timeout=self.manual_signin_timeout_ms)
            except Exception as exc:
                raise SignInFailedError(f"{portal_name} ready state not reached") from exc
        return {"two_factor_observed": two_factor_observed}

    def ensure_eyemed_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.eyemed_url)
        self._ensure_browser()
        if self._eyemed_page is None:
            self._eyemed_page = self._context.new_page()
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_url, wait_until="domcontentloaded")
        body_text = page.locator("body").inner_text()
        if self.selectors.eyemed_no_associations_text in body_text:
            raise NoActiveAssociationsError(self.selectors.eyemed_no_associations_text)
        info = self._wait_for_login_or_ready(
            page, self.selectors.eyemed_home_ready_selector, "EyeMed"
        )
        body_after = page.locator("body").inner_text()
        if self.selectors.eyemed_no_associations_text in body_after:
            raise NoActiveAssociationsError(self.selectors.eyemed_no_associations_text)
        info["is_retry"] = is_retry
        return info

    def logout_and_reset_eyemed(self) -> None:
        if self._eyemed_page is not None:
            logout = self._eyemed_page.locator(self.selectors.eyemed_logout_selector)
            if logout.count() > 0:
                logout.first.click()
            self._eyemed_page.wait_for_timeout(300)

    def ensure_vcp_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.vcp_url)
        self._ensure_browser()
        if self._vcp_page is None:
            self._vcp_page = self._context.new_page()
        self._vcp_page.goto(self.selectors.vcp_url, wait_until="domcontentloaded")
        return self._wait_for_login_or_ready(
            self._vcp_page, self.selectors.vcp_home_ready_selector, "VCP"
        )

    def ensure_rev_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.rev_url)
        self._ensure_browser()
        if self._rev_page is None:
            self._rev_page = self._context.new_page()
        self._rev_page.goto(self.selectors.rev_url, wait_until="domcontentloaded")
        return self._wait_for_login_or_ready(
            self._rev_page, self.selectors.rev_home_ready_selector, "RevolutionEHR"
        )

    def ensure_tab_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.tab_url)
        self._ensure_browser()
        if self._tab_page is None:
            self._tab_page = self._context.new_page()
        page = self._tab_page
        page.goto(self.selectors.tab_url, wait_until="domcontentloaded")
        body_text = page.locator("body").inner_text()
        if self.selectors.tab_jwt_error_text in body_text:
            back_btn = page.locator(self.selectors.tab_back_to_home_selector)
            if back_btn.count() > 0:
                back_btn.first.click()
                page.wait_for_load_state("domcontentloaded")
                body_text = page.locator("body").inner_text()
        if self.selectors.tab_in_use_text in body_text.lower():
            raise TabStallError("TAB reports site is in use")
        if page.locator("input[type='password']").count() > 0:
            _vault_autofill(page, "scripts.tab")
        try:
            page.wait_for_selector(
                self.selectors.tab_home_ready_selector,
                timeout=self.manual_signin_timeout_ms,
            )
        except Exception as exc:
            raise TabStallError("TAB sign-in stalled or failed") from exc
        return {"is_retry": is_retry}

    def close_tab_session(self) -> None:
        if self._tab_page is not None:
            self._tab_page.close()
            self._tab_page = None

    def _parse_claim_rows(self, page: Any) -> list[EyeMedClaimRecord]:
        from .io_loader import parse_currency, parse_flexible_date

        rows = page.locator(self.selectors.eyemed_claim_row_selector)
        results: list[EyeMedClaimRecord] = []
        for idx in range(rows.count()):
            row = rows.nth(idx)
            results.append(
                EyeMedClaimRecord(
                    claim_number=(row.get_attribute("data-claim-number") or "").strip(),
                    ref_number=(row.get_attribute("data-ref-number") or "").strip(),
                    patient_name=(row.get_attribute("data-patient") or "").strip(),
                    dos=parse_flexible_date(row.get_attribute("data-dos") or ""),
                    member_id=(row.get_attribute("data-member-id") or "").strip(),
                    plan_type=(row.get_attribute("data-plan-type") or "assignment").strip(),
                    group_id=(row.get_attribute("data-group-id") or "").strip(),
                    status=(row.get_attribute("data-status") or "").strip(),
                    entry_date=parse_flexible_date(row.get_attribute("data-entry-date") or ""),
                    payment_date=parse_flexible_date(row.get_attribute("data-payment-date") or ""),
                    eyemed_paid=parse_currency(row.get_attribute("data-paid") or "0"),
                    member_resp=parse_currency(row.get_attribute("data-member-resp") or "0"),
                    discount=parse_currency(row.get_attribute("data-discount") or "0"),
                )
            )
        return results

    def search_eyemed_submitted_and_pending(
        self, patient_name: str, dos: date
    ) -> list[EyeMedClaimRecord]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        all_rows = self._parse_claim_rows(page)
        return [
            r
            for r in all_rows
            if r.dos == dos and names_match(r.patient_name, patient_name)
        ]

    def search_eyemed_paid_assignment_claims(
        self, prefix: str = ""
    ) -> tuple[list[EyeMedClaimRecord], int]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        tab = page.locator(self.selectors.eyemed_assignment_tab_selector)
        if tab.count() > 0:
            tab.first.click()
        status_sel = page.locator(self.selectors.eyemed_assignment_status_select)
        if status_sel.count() > 0:
            status_sel.select_option("Paid")
        btn = page.locator(self.selectors.eyemed_assignment_search_btn)
        if btn.count() > 0:
            btn.first.click()
        rows = [
            r
            for r in self._parse_claim_rows(page)
            if r.plan_type == "assignment" and r.status.lower() == "paid"
        ]
        if prefix:
            rows = [r for r in rows if r.patient_name.lower().startswith(prefix.lower())]
        return (rows, len(rows))

    def search_eyemed_claim_number_tab(
        self, status_filter: str = "Paid"
    ) -> dict[str, Any]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        tab = page.locator(self.selectors.eyemed_claim_number_tab_selector)
        if tab.count() > 0:
            tab.first.click()
        filter_box = page.locator(self.selectors.eyemed_claim_number_filter_selector)
        if filter_box.count() > 0:
            filter_box.fill(status_filter)
        all_cn = [r for r in self._parse_claim_rows(page) if r.plan_type == "eyemed"]
        paid = [r for r in all_cn if r.status.lower() == "paid"]
        pending = sum(1 for r in all_cn if r.status.lower() == "pending payment")
        adjusted = sum(1 for r in all_cn if r.status.lower() == "adjusted")
        return {
            "claims": paid,
            "paid_count": len(paid),
            "pending_count": pending,
            "adjusted_count": adjusted,
        }

    def search_eyemed_provider_location(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> list[EyeMedClaimRecord]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        tab = page.locator(self.selectors.eyemed_provider_location_tab_selector)
        if tab.count() > 0:
            tab.first.click()
        btn = page.locator(self.selectors.eyemed_provider_location_search_btn)
        if btn.count() > 0:
            btn.first.click()
        spinner = page.locator(self.selectors.eyemed_provider_location_spinner)
        if spinner.count() > 0:
            try:
                spinner.first.wait_for(
                    state="hidden", timeout=self.selectors.provider_location_timeout_ms
                )
            except Exception as exc:
                raise ProviderLocationTimeoutError(
                    "Provider Location tab hung on 'Updating...'"
                ) from exc
        return [
            r
            for r in self._parse_claim_rows(page)
            if r.dos == dos and names_match(r.patient_name, patient_name)
        ]

    def lookup_vcp_detail(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> FilingExtractRow | None:
        from .io_loader import parse_flexible_date

        page = self._vcp_page
        if page.locator(self.selectors.vcp_submitted_requests_refresh_btn).count() > 0:
            page.locator(self.selectors.vcp_submitted_requests_refresh_btn).first.click()
        dob_text = (
            page.locator(self.selectors.vcp_detail_dob_selector).inner_text().strip()
            if page.locator(self.selectors.vcp_detail_dob_selector).count() > 0
            else ""
        )
        plan_name = (
            page.locator(self.selectors.vcp_detail_plan_name_selector).inner_text().strip()
            if page.locator(self.selectors.vcp_detail_plan_name_selector).count() > 0
            else ""
        )
        plan_id = (
            page.locator(self.selectors.vcp_detail_plan_id_selector).inner_text().strip()
            if page.locator(self.selectors.vcp_detail_plan_id_selector).count() > 0
            else ""
        )
        auth = (
            page.locator(self.selectors.vcp_detail_auth_selector).inner_text().strip()
            if page.locator(self.selectors.vcp_detail_auth_selector).count() > 0
            else ""
        )
        mem = (
            page.locator(self.selectors.vcp_detail_member_id_selector).inner_text().strip()
            if page.locator(self.selectors.vcp_detail_member_id_selector).count() > 0
            else member_id
        )
        elig_text = (
            page.locator(self.selectors.vcp_detail_eligible_selector).inner_text().strip().lower()
            if page.locator(self.selectors.vcp_detail_eligible_selector).count() > 0
            else "eligible"
        )
        return FilingExtractRow(
            patient_name=patient_name,
            dos=dos,
            plan_name=plan_name,
            plan_id=plan_id,
            carrier=plan_name,
            member_id=mem,
            auth=auth,
            dob=parse_flexible_date(dob_text),
            dob_source="vcp",
            vcp_eligible="not" not in elig_text and "ineligible" not in elig_text,
        )

    def lookup_assignment_group_search(self, plan_name: str) -> dict[str, Any]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_assignment_group_search_url, wait_until="domcontentloaded")
        page.locator(self.selectors.eyemed_group_search_input).fill(plan_name)
        page.locator(self.selectors.eyemed_group_search_submit).click()
        res = page.locator(self.selectors.eyemed_group_search_result)
        if res.count() == 0:
            return {"resolved": False}
        text = res.first.inner_text().strip()
        plan_id = (res.first.get_attribute("data-plan-id") or "").strip()
        return {"resolved": bool(text), "plan_id": plan_id, "details": text}

    def submit_assignment_claim(self, payload: dict[str, Any]) -> EyeMedClaimRecord:
        page = self._eyemed_page
        nav = page.locator(self.selectors.eyemed_assignment_file_nav)
        if nav.count() > 0:
            nav.first.click()
        s = self.selectors
        page.locator(s.eyemed_form_provider_name).fill(payload["provider_name"])
        page.locator(s.eyemed_form_provider_address).fill(payload["provider_address"])
        page.locator(s.eyemed_form_patient_name).fill(payload["patient_name"])
        page.locator(s.eyemed_form_dob).fill(payload["dob"].strftime("%m/%d/%Y"))
        page.locator(s.eyemed_form_dos).fill(payload["dos"].strftime("%m/%d/%Y"))
        page.locator(s.eyemed_form_member_id).fill(payload["member_id"])
        page.locator(s.eyemed_form_group_id).fill(payload["group_id"])
        page.locator(s.eyemed_form_exam_code).fill(payload["exam_code"])
        page.locator(s.eyemed_form_diagnosis).fill(payload["diagnosis"])
        page.locator(s.eyemed_form_gender).fill(payload["gender"])
        page.locator(s.eyemed_form_relation).fill(payload["relation"])
        if payload.get("subscriber_name") and page.locator(s.eyemed_form_subscriber).count() > 0:
            page.locator(s.eyemed_form_subscriber).fill(payload["subscriber_name"])
        page.locator(s.eyemed_form_auth).fill(payload["auth"])
        page.locator(s.eyemed_form_usual_charge).fill(str(payload["usual_charge"]))
        page.locator(s.eyemed_form_submit_btn).click()

        err = page.locator(s.eyemed_form_error_banner)
        if err.count() > 0 and err.first.is_visible():
            err_text = err.first.inner_text().strip()
            ref_el = page.locator(s.eyemed_form_confirmation_ref)
            ref_num = ref_el.first.inner_text().strip() if ref_el.count() > 0 else ""
            raise ClaimSubmissionError(
                err_text,
                step_name="Usual Charges",
                ref_number=ref_num,
                group_id=payload["group_id"],
            )

        claim_num = page.locator(s.eyemed_form_confirmation_claim).first.inner_text().strip()
        ref_num = page.locator(s.eyemed_form_confirmation_ref).first.inner_text().strip()
        return EyeMedClaimRecord(
            claim_number=claim_num,
            ref_number=ref_num,
            patient_name=payload["patient_name"],
            dos=payload["dos"],
            member_id=payload["member_id"],
            plan_type="assignment",
            group_id=payload["group_id"],
            status="Pending Payment",
        )

    def void_eyemed_claim(self, claim_number: str) -> bool:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        btn = page.locator(f"{self.selectors.eyemed_void_claim_btn}[data-claim='{claim_number}']")
        if btn.count() == 0:
            btn = page.locator(self.selectors.eyemed_void_claim_btn)
        if btn.count() == 0:
            return False
        btn.first.click()
        confirm = page.locator(self.selectors.eyemed_void_confirm_btn)
        if confirm.count() > 0:
            confirm.first.click()
        status_el = page.locator(self.selectors.eyemed_void_status_text)
        return status_el.count() > 0 and "void" in status_el.first.inner_text().lower()

    def authorize_rev_invoice(
        self,
        invoice_number: str,
        patient_name: str,
        dos: date,
        exam_code: str = "",
    ) -> bool:
        page = self._rev_page
        s = self.selectors
        if page.locator(s.rev_invoice_search_input).count() > 0:
            page.locator(s.rev_invoice_search_input).fill(invoice_number)
        page.locator(s.rev_invoice_status_select).select_option("Authorized")
        page.locator(s.rev_invoice_save_btn).click()
        if page.locator(s.rev_invoice_reload_btn).count() > 0:
            page.locator(s.rev_invoice_reload_btn).click()
        current_val = page.locator(s.rev_invoice_status_select).input_value()
        return current_val.strip().lower() == "authorized"

    def record_rev_payment(
        self,
        invoice: RevInvoice,
        amount: Decimal,
        payment_date: date,
        payer: str = "Eyemed",
    ) -> tuple[bool, Decimal]:
        from .io_loader import parse_currency

        page = self._rev_page
        s = self.selectors
        if page.locator(s.rev_receive_payment_nav).count() > 0:
            page.locator(s.rev_receive_payment_nav).first.click()
        if page.locator(s.rev_payment_payer_select).count() > 0:
            page.locator(s.rev_payment_payer_select).select_option(payer)
        checkbox = page.locator(f"input[type='checkbox'][data-invoice='{invoice.invoice_number}']")
        if checkbox.count() > 0:
            checkbox.first.check()
        page.locator(s.rev_payment_header_total).fill(f"{amount:.2f}")
        page.locator(s.rev_payment_date_input).fill(payment_date.strftime("%m/%d/%Y"))
        page.locator(s.rev_payment_method_select).select_option("Check")
        # §1.5 step 6: ALWAYS Apply Payments, NEVER Save as Pending
        page.locator(s.rev_payment_apply_btn).click()

        bal_text = page.locator(s.rev_invoice_balance_after).first.inner_text().strip()
        balance_after = parse_currency(bal_text)
        status_text = page.locator(s.rev_invoice_status_select).input_value().strip().lower()
        history_ok = True
        if page.locator(s.rev_payment_history_tab).count() > 0:
            history_ok = invoice.invoice_number in page.locator(s.rev_payment_history_tab).inner_text()
        verified = balance_after == Decimal("0.00") and status_text == "paid" and history_ok
        return (verified, balance_after)


def _active_page(context: Any) -> Any:
    """Return the most recently opened non-closed page in the browser context."""
    open_pages = [p for p in context.pages if not p.is_closed()]
    if not open_pages:
        raise RuntimeError("No open browser tabs found in the discovery browser window.")
    return open_pages[-1]


def _collect_controls_across_frames(page: Any, selector: str) -> list[dict[str, Any]]:
    """Collect sanitized DOM metadata across the main frame and accessible iframes (never values/PHI)."""
    collected: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            items = frame.evaluate(
                """(sel) => Array.from(document.querySelectorAll(sel))
                    .map(el => {
                        const tag = el.tagName.toLowerCase();
                        let labelText = null;
                        if (el.id) {
                            const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                            if (lbl) labelText = (lbl.innerText || lbl.textContent || '').trim().slice(0, 80);
                        }
                        if (!labelText) {
                            const parentLbl = el.closest('label');
                            if (parentLbl) labelText = (parentLbl.innerText || parentLbl.textContent || '').trim().slice(0, 80);
                        }
                        return {
                            tag,
                            type: el.getAttribute('type') || null,
                            id: el.id || null,
                            name: el.getAttribute('name') || null,
                            className: (typeof el.className === 'string' ? el.className : '').trim().slice(0, 80) || null,
                            href: el.getAttribute('href') || null,
                            placeholder: el.getAttribute('placeholder') || null,
                            ariaLabel: el.getAttribute('aria-label') || null,
                            role: el.getAttribute('role') || null,
                            dataTab: el.getAttribute('data-tab') || null,
                            ngModel: el.getAttribute('ng-model') || null,
                            ngClick: el.getAttribute('ng-click') || null,
                            dataTestid: el.getAttribute('data-testid') || null,
                            visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
                            label: labelText,
                            text: tag === 'form' ? null : (el.innerText || el.textContent || '').trim().slice(0, 120)
                        };
                    })""",
                selector,
            )
            for item in items:
                item["frame_url"] = frame.url
                collected.append(item)
        except Exception:
            continue
    return collected


def _collect_detail_structure_across_frames(page: Any) -> list[dict[str, Any]]:
    """Collect non-PHI structural metadata for headings/labels/IDs (never value cells)."""
    collected: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            items = frame.evaluate(
                """() => Array.from(document.querySelectorAll('th, dt, label, [id]'))
                    .map(el => {
                        const tag = el.tagName.toLowerCase();
                        const keepText = (tag === 'th' || tag === 'dt' || tag === 'label');
                        return {
                            tag,
                            id: el.id || null,
                            name: el.getAttribute('name') || null,
                            className: (typeof el.className === 'string' ? el.className : '').trim().slice(0, 80) || null,
                            ngModel: el.getAttribute('ng-model') || null,
                            text: keepText ? (el.innerText || el.textContent || '').trim().slice(0, 80) : null
                        };
                    })"""
            )
            for item in items:
                item["frame_url"] = frame.url
                collected.append(item)
        except Exception:
            continue
    return collected


def _discovery_checkpoints(sel: ClaimsPortalSelectors, profile: str) -> list[tuple[str, str, str, str]]:
    if profile == "final-3":
        return [
            (
                "eyemed_claim_detail_void",
                "EyeMed — Assignment Claim Detail & Void Controls",
                sel.eyemed_url,
                "Sign in to EyeMed (click Save Password in Chromium if prompted), open Claims > Assignment Claim tab, and click one existing Pending Payment claim to show its detail/Void button (do NOT click Void), then press ENTER...",
            ),
            (
                "eyemed_provider_location_live",
                "EyeMed — Provider Location Search Behavior",
                "",
                "Open Claims > Provider Location and run one search to observe whether 'Updating...' finishes or hangs, then press ENTER...",
            ),
            (
                "rev_single_invoice_auth",
                "RevolutionEHR — Single Pending Invoice Status / Authorize Controls",
                sel.rev_url,
                "Sign in to RevolutionEHR (save password in Chromium if prompted), open one Pending insurance invoice (#/accounting/invoices/invoice/<id>), and open/expose the control used to change status to Authorized (do NOT save), then press ENTER...",
            ),
        ]

    if profile == "final-4":
        return [
            (
                "eyemed_assignment_filing_form",
                "EyeMed — Assignment Claim Filing Form",
                sel.eyemed_url,
                "Sign in to EyeMed, open Assignment Groups, fill Tax ID / Provider / Location / Plan Name, and open the Assignment Claim filing form (do NOT submit), then press ENTER...",
            ),
            (
                "eyemed_claim_detail_void",
                "EyeMed — Assignment Claim Detail & Void Controls",
                "",
                "Open Claims > Assignment Claim and click one existing Pending Payment claim to view its detail/Void buttons (do NOT click Void), then press ENTER...",
            ),
            (
                "eyemed_provider_location_live",
                "EyeMed — Provider Location Search Behavior",
                "",
                "Open Claims > Provider Location and run a search to observe whether 'Updating...' completes or hangs, then press ENTER...",
            ),
            (
                "vcp_completed_detail",
                "VCP — Completed Eligibility Detail Page",
                sel.vcp_url,
                "Sign in to VCP, open Submitted Request, and click one Completed link to open the eligibility detail page, then press ENTER...",
            ),
            (
                "rev_invoice_status",
                "RevolutionEHR — Invoice Status & Save Controls",
                sel.rev_url,
                "Sign in to RevolutionEHR, open one Pending invoice, and open/hover its Status dropdown so Status & Save controls are visible (do NOT save), then press ENTER...",
            ),
            (
                "rev_receive_payment_selected",
                "RevolutionEHR — Receive Payment After Selecting Eyemed",
                "",
                "Open Receive Payment for: Insurance and select Eyemed as the payer so Header Total, Date, Method (Check), Apply Payments, and Save as Pending are visible (do NOT post), then press ENTER...",
            ),
        ]

    if profile == "rev-and-sub":
        return [
            (
                "rev_invoices",
                "RevolutionEHR — Accounting > Invoices",
                sel.rev_url,
                "Sign in manually on RevolutionEHR (note any 2FA) and open Accounting > Invoices > Pending > Insurance (optionally open one invoice status dropdown without saving), then press ENTER...",
            ),
            (
                "rev_receive_payment",
                "RevolutionEHR — Receive Payment for: Insurance",
                "",
                "On RevolutionEHR, open Receive Payment for: Insurance (do NOT post anything), then press ENTER...",
            ),
            (
                "eyemed_provider_location_tab",
                "EyeMed Claim Search — Provider Location Tab",
                sel.eyemed_url,
                "Sign in to EyeMed, open Claims, and click the Provider Location tab (do not run a search with patient data), then press ENTER...",
            ),
            (
                "eyemed_assignment_claim_tab",
                "EyeMed Claim Search — Assignment Claim Tab",
                "",
                "Click the Assignment Claim tab on EyeMed Claim Search, then press ENTER...",
            ),
            (
                "eyemed_assignment_filing_form",
                "EyeMed — Assignment Claim Filing Form",
                "",
                "Open the Assignment Claim filing form (do NOT submit), then press ENTER...",
            ),
            (
                "vcp_search_and_detail",
                "VCP — Member Search / Detail Page",
                sel.vcp_url,
                "Sign in to VCP and pause on Member Search (membersearch.emvc) or a Completed detail page (no submission), then press ENTER...",
            ),
        ]

    return [
        (
            "eyemed_home",
            "EyeMed Home / Login",
            sel.eyemed_url,
            "Sign in manually (note any 2FA) on EyeMed Home, inspect nav links/claims menu (no patient data), then press ENTER...",
        ),
        (
            "eyemed_claim_search",
            "EyeMed Claim Search",
            sel.eyemed_claim_search_url,
            "Inspect Claim Number, Provider Location, and Assignment Claim tabs (no patient data), then press ENTER...",
        ),
        (
            "eyemed_assignment_group_search",
            "EyeMed Assignment Group Search (and Assignment Claim Form)",
            sel.eyemed_assignment_group_search_url,
            "Inspect Assignment Group Search and optionally open the Assignment Claim form (do NOT submit), then press ENTER...",
        ),
        (
            "vcp",
            "Luxottica Vision Care Portal (VCP)",
            sel.vcp_url,
            "Sign in manually on VCP and open the patient search / Submitted Requests screen (no patient data), then press ENTER...",
        ),
        (
            "revolutionehr",
            "RevolutionEHR",
            sel.rev_url,
            "Sign in manually on RevolutionEHR and open Accounting > Invoices / Receive Payment (do NOT post anything), then press ENTER...",
        ),
    ]


def run_supervised_discovery(
    selectors: ClaimsPortalSelectors | None = None,
    output_dir: str | Path | None = None,
    profile: str = "default",
    user_data_dir: str | Path | None = None,
    persistent: bool = True,
) -> Path:
    """Interactive read-only discovery for §5 [TO CONFIRM] items on EyeMed, VCP, and RevolutionEHR."""
    sel = selectors or DEFAULT_LIVE_SELECTORS
    from playwright.sync_api import sync_playwright

    root_dir = Path(__file__).resolve().parent.parent
    default_dir = root_dir / "runs"
    out_dir = Path(output_dir) if output_dir else default_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = out_dir / f"discovery_{ts}.json"
    checkpoints = _discovery_checkpoints(sel, profile)

    profile_path: Path | None = None
    if persistent:
        profile_path = (
            Path(user_data_dir)
            if user_data_dir
            else root_dir / "browser_state" / "chromium_profile"
        )
        profile_path.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "profile": profile,
        "persistent_profile": str(profile_path) if profile_path else None,
        "stages": {},
    }

    print(f"=== Claims Supervised Read-Only Discovery (§5, profile={profile}) ===", flush=True)
    if profile_path:
        print(f"Persistent browser profile: {profile_path}", flush=True)
    print(f"Discovery output file: {report_path}", flush=True)
    print("No claims will be filed and no payments will be posted.", flush=True)

    with sync_playwright() as pw:
        browser = None
        if profile_path:
            context = pw.chromium.launch_persistent_context(
                str(profile_path), headless=False
            )
        else:
            browser = pw.chromium.launch(headless=False)
            context = browser.new_context()

        pages_by_site: dict[str, Any] = {}
        reused_initial_blank = False
        for key, label, url, prompt_msg in checkpoints:
            if key.startswith("eyemed"):
                site_group = "eyemed"
            elif key.startswith("rev"):
                site_group = "rev"
            elif key.startswith("vcp"):
                site_group = "vcp"
            else:
                site_group = key

            page = pages_by_site.get(site_group)
            if page is None or page.is_closed():
                if not reused_initial_blank and context.pages:
                    page = context.pages[0]
                    reused_initial_blank = True
                else:
                    page = context.new_page()
                pages_by_site[site_group] = page

            if url:
                print(f"\n[{key}] Opening {label}: {url}", flush=True)
                try:
                    page.goto(url, wait_until="domcontentloaded")
                except Exception as exc:
                    print(f"[{key}] Navigation note: {exc}", flush=True)
            else:
                print(f"\n[{key}] Continuing on active {site_group} tab ({label})", flush=True)

            print(f"[{key}] Landed on: {page.url}", flush=True)
            print(f"[{key}] ACTION: {prompt_msg}", flush=True)
            pages_before = len([p for p in context.pages if not p.is_closed()])
            input(f"[{key}] Press ENTER when ready to capture DOM selectors... ")

            open_now = [p for p in context.pages if not p.is_closed()]
            if len(open_now) > pages_before:
                target_page = open_now[-1]
            elif not page.is_closed():
                target_page = page
            else:
                target_page = _active_page(context)
            pages_by_site[site_group] = target_page

            nav_controls = [
                x
                for x in _collect_controls_across_frames(
                    target_page,
                    "a, button, [role='menuitem'], [role='link'], [role='tab'], .dropdown-menu a, [role='option'], [ng-click]",
                )
                if x.get("text") or x.get("id") or x.get("ariaLabel") or x.get("ngClick")
            ]
            form_controls = _collect_controls_across_frames(
                target_page, "input, select, textarea, button, form, [ng-model]"
            )
            detail_structure = _collect_detail_structure_across_frames(target_page)
            report["stages"][key] = {
                "label": label,
                "requested_url": url,
                "observed_url": target_page.url,
                "open_tab_urls": [p.url for p in open_now],
                "nav_controls": nav_controls,
                "form_controls": form_controls,
                "detail_structure": detail_structure,
            }
            report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(
                f"[{key}] Captured {len(nav_controls)} nav + {len(form_controls)} form + {len(detail_structure)} struct controls -> {report_path.name}",
                flush=True,
            )
        context.close()
        if browser is not None:
            browser.close()

    print(
        f"\nDiscovery complete! Saved sanitized DOM snapshot to: {report_path}\n"
        "Next: update claims_workflow/selectors.py (and set confirmed_on_live_run = True) plus SPEC.md §5.",
        flush=True,
    )
    return report_path


def _vault_autofill(page: Any, service: str) -> bool:
    """Best-effort OS-vault login autofill (shared_creds). Never raises; falls back to manual sign-in."""
    try:
        import sys as _sys
        from pathlib import Path as _Path

        root = str(_Path(__file__).resolve().parents[2])
        if root not in _sys.path:
            _sys.path.insert(0, root)
        from shared_creds import autofill_login

        return bool(autofill_login(page, service))
    except Exception:
        return False
