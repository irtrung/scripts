"""Sequential workflow orchestrator and Playwright portal backend (§1–§5)."""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

from .io_loader import (
    intersect_live_and_prior_claims,
    names_match,
    parse_currency,
    parse_flexible_date,
)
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
    PaymentBatchPlan,
    PaymentPostingOutcome,
    PlannedAction,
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
    group_payments_into_batches,
    is_assignment_claim_overdue,
    is_dummy_test_data,
    match_ignore_list,
    parse_tab_plan_note,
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


class DryRunWriteBlockedError(RuntimeError):
    """Raised if any portal write is attempted while dry_run=True (--dry-run-live)."""


class RevClaimSubmitForbiddenError(RuntimeError):
    """Raised if any code attempts to submit claims inside RevolutionEHR (Dec 14 hard rule)."""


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

    def lookup_tab_plan_detail(
        self, patient_name: str, dos: date, carrier_hint: str = ""
    ) -> dict[str, Any] | None: ...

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


def _default_supervised_confirm(prompt_text: str) -> bool:
    ans = input(f"[supervised] {prompt_text} — Proceed? [y/N]: ").strip().lower()
    return ans in ("y", "yes")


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
        dry_run: bool = False,
        supervised: bool = False,
        confirm_fn: Callable[[str], bool] | None = None,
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
        self.dry_run = dry_run
        self.supervised = supervised
        self.confirm_fn = confirm_fn or _default_supervised_confirm
        self.stop_check = stop_check
        self.tab_cooldown_seconds = tab_cooldown_seconds
        self.sleep_fn = sleep_fn
        self._eyemed_signed_in = False
        self._vcp_signed_in = False
        self._rev_signed_in = False

    def _approve_write(
        self,
        *,
        stage: str,
        action: str,
        patient_name: str,
        dos: date | None,
        summary: str,
        details: dict[str, Any],
        report: ClaimsRunReport,
    ) -> bool:
        """Gate every portal write through --dry-run-live and --supervised checks."""
        if self.dry_run:
            report.is_dry_run = True
            report.dry_run_actions.append(
                PlannedAction(
                    stage=stage,
                    action=action,
                    patient_name=patient_name,
                    dos=dos,
                    summary=summary,
                    details=details,
                )
            )
            self.logger.log_event(
                "dry_run_planned_action",
                stage=stage,
                action=action,
                patient=patient_name,
                dos=dos.isoformat() if dos else None,
                summary=summary,
            )
            return False
        if self.supervised:
            approved = bool(self.confirm_fn(f"{stage}/{action}: {patient_name} — {summary}"))
            if not approved:
                self.logger.log_event(
                    "supervised_write_declined",
                    stage=stage,
                    action=action,
                    patient=patient_name,
                    summary=summary,
                )
                report.still_open.append(
                    StillOpenItem(
                        message=f"Declined in supervised mode ({stage}/{action}): {patient_name} — {summary}"
                    )
                )
                return False
        return True

    def _enrich_rev_invoice(
        self,
        inv: RevInvoice,
        extract_row: FilingExtractRow | None = None,
    ) -> None:
        """Populate omitted CSV fields from Rev invoice page or extract (never default exam_code)."""
        if inv.missing_fields and hasattr(self.backend, "fetch_rev_invoice_details"):
            self.ensure_rev_ready()
            fetched = self.backend.fetch_rev_invoice_details(inv)
            if isinstance(fetched, dict):
                if not inv.exam_code and fetched.get("exam_code") in ("92004", "92014"):
                    inv.exam_code = str(fetched["exam_code"])
                if not inv.other_codes and fetched.get("other_codes"):
                    inv.other_codes = list(fetched["other_codes"])
                if not inv.gender and fetched.get("gender"):
                    inv.gender = str(fetched["gender"]).strip()
                if "write_off" in inv.missing_fields and fetched.get("write_off") is not None:
                    inv.write_off = Decimal(str(fetched["write_off"])).quantize(Decimal("0.01"))
                if (
                    "has_secondary_insurance" in inv.missing_fields
                    and fetched.get("has_secondary_insurance") is not None
                ):
                    inv.has_secondary_insurance = bool(fetched["has_secondary_insurance"])
                if not inv.subscriber_name and fetched.get("subscriber_name"):
                    inv.subscriber_name = str(fetched["subscriber_name"]).strip()
                inv.missing_fields = [
                    f
                    for f in inv.missing_fields
                    if (f == "exam_code" and not inv.exam_code)
                    or (f == "gender" and not inv.gender)
                ]
        if not inv.subscriber_name and extract_row and extract_row.subscriber_name:
            inv.subscriber_name = extract_row.subscriber_name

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

    def _void_and_resubmit_one(
        self,
        claim: EyeMedClaimRecord,
        inv: RevInvoice,
        vcp_detail: FilingExtractRow,
        report: ClaimsRunReport,
        *,
        pass_number: int = 1,
        stage: str = "void_check",
    ) -> None:
        self._enrich_rev_invoice(inv, vcp_detail)
        approved = self._approve_write(
            stage=stage,
            action="void_and_resubmit",
            patient_name=claim.patient_name,
            dos=claim.dos,
            summary=(
                f"Void wrong-plan claim {claim.claim_number} (group {claim.group_id}), "
                f"resubmit under VCP {vcp_detail.plan_id}, and authorize Rev {inv.invoice_number}"
            ),
            details={
                "voided_claim": claim.claim_number,
                "old_group_id": claim.group_id,
                "new_group_id": vcp_detail.plan_id,
                "rev_invoice": inv.invoice_number,
            },
            report=report,
        )
        if not approved:
            return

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
            return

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
            return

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
            return

        self.ensure_rev_ready()
        auth_ok = self.backend.authorize_rev_invoice(
            inv.invoice_number,
            inv.patient_name,
            inv.dos,
            inv.exam_code,
        )
        report.filed_claims.append(
            FiledClaimOutcome(
                pass_number=pass_number,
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
            patient=inv.patient_name,
            dos=inv.dos.isoformat(),
            group_id=payload["group_id"],
            rev_invoice=inv.invoice_number,
            authorized_verified=auth_ok,
        )

    def run_void_and_resubmit_check(
        self,
        prior_claims: list[EyeMedClaimRecord],
        rev_invoices: list[RevInvoice],
        extract_rows: list[FilingExtractRow],
        report: ClaimsRunReport,
        *,
        live_pending_claims: list[EyeMedClaimRecord] | None = None,
    ) -> None:
        """Void wrong-plan prior claims and resubmit under the authoritative VCP plan (§2.5)."""
        claims_to_check = list(prior_claims)
        if (
            live_pending_claims is None
            and claims_to_check
            and hasattr(self.backend, "search_eyemed_pending_assignment_claims")
        ):
            self.ensure_eyemed_ready()
            live_pending_claims = self.backend.search_eyemed_pending_assignment_claims()

        if live_pending_claims is not None:
            claims_to_check = intersect_live_and_prior_claims(live_pending_claims, prior_claims)

        for claim in claims_to_check:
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

            inv, inv_status = select_rev_invoice_for_auth(rev_invoices, claim.patient_name, claim.dos)
            if inv is None:
                report.flags.append(
                    FlagItem(
                        title=f"Wrong-plan claim {claim.claim_number} — Rev invoice unavailable ({inv_status})",
                        summary=(
                            f"Wrong-plan claim {claim.claim_number} for {claim.patient_name}, "
                            f"but could not isolate a single Rev invoice ({inv_status}); did not void."
                        ),
                    )
                )
                continue

            self._void_and_resubmit_one(
                claim,
                inv,
                vcp_detail,
                report,
                pass_number=1,
                stage="void_check",
            )

    def run_filing(
        self,
        pending_invoices: list[RevInvoice],
        all_rev_invoices: list[RevInvoice],
        extract_rows: list[FilingExtractRow],
        report: ClaimsRunReport,
        *,
        pass_number: int = 1,
        max_filings: int | None = None,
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
        filed_in_this_call = 0
        tab_unavailable = False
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

            if classify_plan_category(inv.payer) in ("eyemed", "other_portal"):
                # EyeMed-plan and separate-portal claims are not assignment claims (§0, §3)
                continue

            extract_row = self._find_extract_match(extract_rows, inv.patient_name, inv.dos)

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
                vcp_for_existing: FilingExtractRow | None = (
                    extract_row if (extract_row and extract_row.plan_id) else None
                )
                if vcp_for_existing is None:
                    self.ensure_vcp_ready()
                    vcp_for_existing = self.backend.lookup_vcp_detail(
                        inv.patient_name,
                        inv.dos,
                        extract_row.member_id if extract_row else claim.member_id,
                    )

                if vcp_for_existing is not None and check_wrong_plan(claim, vcp_for_existing):
                    self._void_and_resubmit_one(
                        claim,
                        inv,
                        vcp_for_existing,
                        report,
                        pass_number=pass_number,
                        stage="filing",
                    )
                    continue

                already_item = AlreadyFiledItem(
                    patient_name=inv.patient_name,
                    dos=inv.dos,
                    claim_number=claim.claim_number,
                    member_id=claim.member_id,
                    rev_invoice_number=inv.invoice_number,
                    status=claim.status or "Pending Payment",
                    entry_date=claim.entry_date,
                )
                report.already_filed.append(already_item)
                if inv.status.strip().lower() == "pending":
                    if claim.group_id and (vcp_for_existing is None or not vcp_for_existing.plan_id):
                        report.flags.append(
                            FlagItem(
                                title=f"Unverified plan on existing claim {claim.claim_number} ({inv.patient_name})",
                                summary=(
                                    f"Existing EyeMed claim {claim.claim_number} uses group {claim.group_id}, "
                                    "but VCP plan could not be verified; left Rev invoice Pending (§2.1, §2.5)."
                                ),
                            )
                        )
                    else:
                        self._enrich_rev_invoice(inv, extract_row)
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
                        elif self._approve_write(
                            stage="filing",
                            action="authorize_rev_invoice",
                            patient_name=selected.patient_name,
                            dos=selected.dos,
                            summary=(
                                f"Authorize Rev {selected.invoice_number} for verified "
                                f"correct-plan claim {claim.claim_number}"
                            ),
                            details={
                                "rev_invoice": selected.invoice_number,
                                "claim_number": claim.claim_number,
                            },
                            report=report,
                        ):
                            self.ensure_rev_ready()
                            auth_ok = self.backend.authorize_rev_invoice(
                                selected.invoice_number,
                                selected.patient_name,
                                selected.dos,
                                selected.exam_code,
                            )
                            already_item.authorized_verified = auth_ok
                            self.logger.log_event(
                                "already_filed_authorized",
                                patient=selected.patient_name,
                                dos=selected.dos.isoformat(),
                                rev_invoice=selected.invoice_number,
                                claim_number=claim.claim_number,
                                authorized_verified=auth_ok,
                            )
                continue

            if max_filings == 0:
                continue
            if max_filings is not None and filed_in_this_call >= max_filings:
                self.logger.log_event("filing_cap_reached", cap=max_filings)
                break

            self._enrich_rev_invoice(inv, extract_row)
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

            if (
                not tab_unavailable
                and hasattr(self.backend, "lookup_tab_plan_detail")
                and (
                    vcp_detail is None
                    or not vcp_detail.vcp_eligible
                    or vcp_detail.dob is None
                )
            ):
                try:
                    self.ensure_tab_ready_with_cooldown()
                    tab_info = self.backend.lookup_tab_plan_detail(
                        inv.patient_name, inv.dos, inv.payer
                    )
                except TabStallError as exc:
                    tab_unavailable = True
                    self.logger.log_event(
                        "tab_fallback_skipped_stall",
                        patient=inv.patient_name,
                        dos=inv.dos.isoformat(),
                        error=str(exc),
                    )
                    tab_info = None

                if tab_info:
                    alt_name = str(tab_info.get("vcp_alt_name") or "").strip()
                    if alt_name and (vcp_detail is None or not vcp_detail.vcp_eligible):
                        self.ensure_vcp_ready()
                        requery = self.backend.lookup_vcp_detail(
                            alt_name,
                            inv.dos,
                            extract_row.member_id if extract_row else "",
                        )
                        self.logger.log_event(
                            "tab_vcp_alt_name_requery",
                            patient=inv.patient_name,
                            alt_name=alt_name,
                            found=bool(requery and requery.vcp_eligible),
                        )
                        if requery is not None:
                            vcp_detail = requery

                    if (
                        (vcp_detail is None or not vcp_detail.vcp_eligible)
                        and tab_info.get("extract_row") is not None
                    ):
                        tab_row = tab_info["extract_row"]
                        if tab_row.is_dependent and tab_row.subscriber_name:
                            self.ensure_vcp_ready()
                            sub_vcp = self.backend.lookup_vcp_detail(
                                tab_row.subscriber_name,
                                inv.dos,
                                tab_row.member_id or (extract_row.member_id if extract_row else ""),
                            )
                            if (
                                sub_vcp is not None
                                and sub_vcp.vcp_eligible
                                and sub_vcp.plan_id
                                and sub_vcp.plan_name
                            ):
                                tab_row.plan_id = sub_vcp.plan_id
                                tab_row.plan_name = sub_vcp.plan_name
                                tab_row.carrier = sub_vcp.carrier or tab_row.carrier
                                tab_row.benefits_unclear = False
                                tab_row.member_id = tab_row.member_id or sub_vcp.member_id
                                self.logger.log_event(
                                    "tab_subscriber_vcp_plan_inherited",
                                    patient=inv.patient_name,
                                    subscriber=tab_row.subscriber_name,
                                    plan_id=tab_row.plan_id,
                                    plan_name=tab_row.plan_name,
                                )
                        vcp_detail = tab_row
                        self.logger.log_event(
                            "tab_plan_fallback_used",
                            patient=inv.patient_name,
                            dos=inv.dos.isoformat(),
                            plan_name=vcp_detail.plan_name,
                            plan_id=vcp_detail.plan_id,
                        )

                    if (
                        vcp_detail is not None
                        and vcp_detail.vcp_eligible
                        and vcp_detail.dob is None
                        and tab_info.get("dob") is not None
                    ):
                        vcp_detail.dob = tab_info["dob"]
                        vcp_detail.dob_source = "tab"
                        self.logger.log_event(
                            "tab_dob_fallback_used",
                            patient=inv.patient_name,
                            dos=inv.dos.isoformat(),
                        )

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

            if not self._approve_write(
                stage="filing",
                action="submit_and_authorize",
                patient_name=inv.patient_name,
                dos=inv.dos,
                summary=(
                    f"Submit {payload['carrier']} claim (group {payload['group_id']}, "
                    f"CPT {payload['exam_code']}, auth {payload['auth']}) & authorize Rev {inv.invoice_number}"
                ),
                details={
                    "carrier": payload["carrier"],
                    "group_id": payload["group_id"],
                    "exam_code": payload["exam_code"],
                    "rev_invoice": inv.invoice_number,
                },
                report=report,
            ):
                if self.dry_run:
                    filed_in_this_call += 1
                continue

            filed_in_this_call += 1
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
                dos=inv.dos.isoformat(),
                claim_number=submitted.claim_number,
                group_id=payload["group_id"],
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
        max_provider_location_lookups: int = 10,
        max_detail_lookups: int | None = None,
    ) -> None:
        """Check Paid claims on EyeMed Claim Search and post matching payments in Rev (§1.5, §1.6, §2.4)."""
        self._check_stop()
        self.ensure_eyemed_ready()

        assign_claims, assign_total = self.backend.search_eyemed_paid_assignment_claims(
            assignment_filter_prefix
        )
        cn_summary = self.backend.search_eyemed_claim_number_tab("Paid")
        cn_claims: list[EyeMedClaimRecord] = list(cn_summary.get("claims", []))

        self.logger.log_event(
            "payments_eyemed_tabs_loaded",
            assignment_paid_count=len(assign_claims),
            assignment_paid_total=assign_total,
            claim_number_paid_count=len(cn_claims),
        )
        print(
            f"[payments] EyeMed tabs loaded: assignment_paid={len(assign_claims)}, claim_number_paid={len(cn_claims)}",
            flush=True,
        )

        all_paid_claims = assign_claims + cn_claims
        seen_keys = {
            (c.claim_number, c.patient_name.lower(), c.dos) for c in all_paid_claims
        }

        # Fallback to Provider Location tab for active Authorized EyeMed-plan invoices not in recent 100
        pl_lookups = 0
        for inv in authorized_invoices:
            self._check_stop()
            if max_provider_location_lookups <= 0:
                break
            if not inv.active or inv.status.strip().lower() != "authorized":
                continue
            if inv.balance_due <= Decimal("0.00"):
                continue
            if classify_plan_category(inv.payer) not in ("eyemed", "aetna"):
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
                if pl_lookups >= max_provider_location_lookups:
                    self.logger.log_event(
                        "provider_location_lookup_cap_reached",
                        cap=max_provider_location_lookups,
                    )
                    break
                pl_lookups += 1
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
        detail_lookups = 0
        post_decisions: list[dict[str, Any]] = []
        seen_post_invoices: set[str] = set()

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

            if (
                claim.eyemed_paid == Decimal("0.00")
                and hasattr(self.backend, "fetch_eyemed_claim_detail")
                and claim.dos is not None
                and any(
                    inv.active
                    and inv.status.strip().lower() == "authorized"
                    and inv.dos == claim.dos
                    and names_match(inv.patient_name, claim.patient_name)
                    for inv in authorized_invoices
                )
            ):
                if max_detail_lookups is not None and detail_lookups >= max_detail_lookups:
                    self.logger.log_event(
                        "claim_detail_lookup_cap_reached",
                        cap=max_detail_lookups,
                    )
                    continue
                detail_lookups += 1
                claim = self.backend.fetch_eyemed_claim_detail(claim)

            decision = evaluate_payment_match(claim, authorized_invoices)
            action = decision["action"]

            if action == "post_rev_balance":
                inv = decision["invoice"]
                if any(
                    f in inv.missing_fields
                    for f in ("has_secondary_insurance", "write_off", "exam_code")
                ):
                    self._enrich_rev_invoice(inv)
                    decision = evaluate_payment_match(claim, [inv])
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
                inv_num = decision["invoice"].invoice_number
                if inv_num in seen_post_invoices:
                    self.logger.log_event(
                        "duplicate_paid_claim_for_invoice_skipped",
                        rev_invoice=inv_num,
                        patient=decision["invoice"].patient_name,
                        claim_number=claim.claim_number,
                    )
                    continue
                seen_post_invoices.add(inv_num)
                post_decisions.append(decision)

        batches: list[PaymentBatchPlan] = group_payments_into_batches(
            post_decisions, as_of_date=self.as_of_date
        )
        for batch in batches:
            self._check_stop()
            inv_nums = [d["invoice"].invoice_number for d in batch.items]
            approved = self._approve_write(
                stage="payments",
                action="apply_payment_batch",
                patient_name=f"{len(batch.items)} invoice(s)",
                dos=batch.payment_date,
                summary=(
                    f"Post combined {batch.payer} Check payment ${batch.total_amount:.2f} "
                    f"for Rev {', '.join(inv_nums)}"
                ),
                details={
                    "payer": batch.payer,
                    "payment_date": batch.payment_date.isoformat(),
                    "total_amount": str(batch.total_amount),
                    "invoices": inv_nums,
                },
                report=report,
            )
            if not approved:
                continue

            self.ensure_rev_ready()
            items_for_backend = [
                (d["invoice"], d["amount_to_post"]) for d in batch.items
            ]
            if hasattr(self.backend, "record_rev_payment_batch"):
                batch_results = self.backend.record_rev_payment_batch(
                    batch.payer, batch.payment_date, items_for_backend
                )
            else:
                batch_results = {
                    inv.invoice_number: self.backend.record_rev_payment(
                        inv, amt, batch.payment_date, payer=batch.payer
                    )
                    for inv, amt in items_for_backend
                }

            for dec in batch.items:
                claim = dec["claim"]
                inv = dec["invoice"]
                amount_to_post: Decimal = dec["amount_to_post"]
                verified_paid, balance_after = batch_results.get(
                    inv.invoice_number, (False, inv.balance_due)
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
                        payment_date=batch.payment_date,
                        within_ten_dollar_note=dec["within_ten_dollar_note"],
                        verified_paid=verified_paid,
                    )
                )
                self.logger.log_event(
                    "payment_recorded",
                    claim_number=claim.claim_number,
                    rev_invoice=inv.invoice_number,
                    amount=str(amount_to_post),
                    payer=batch.payer,
                    payment_date=batch.payment_date.isoformat(),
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
        dry_run: bool = False,
    ) -> None:
        self.selectors = selectors or DEFAULT_LIVE_SELECTORS
        self.headless = headless
        self.manual_signin_timeout_ms = manual_signin_timeout_ms
        self.user_data_dir = Path(user_data_dir) if user_data_dir else None
        self.dry_run = dry_run
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._eyemed_page: Any = None
        self._eyemed_assignment_active_cache: list[EyeMedClaimRecord] | None = None
        self._vcp_page: Any = None
        self._vcp_loaded_span: tuple[date, date] | None = None
        self._vcp_window_rows: dict[tuple[date, date], list[tuple[str, str]]] = {}
        self._vcp_window_truncated: dict[tuple[date, date], bool] = {}
        self._rev_page: Any = None
        self._tab_page: Any = None

    def _ensure_browser(self) -> None:
        if self._context is not None:
            return
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        launch_args = ["--start-minimized"] if not self.headless else []
        if self.user_data_dir is not None:
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
            self._browser = None
            self._context = self._playwright.chromium.launch_persistent_context(
                str(self.user_data_dir), headless=self.headless, args=launch_args
            )
        else:
            self._browser = self._playwright.chromium.launch(
                headless=self.headless, args=launch_args
            )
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
        if not _is_local_url(url) and not self.selectors.confirmed_on_live_run and not self.dry_run:
            raise UnconfirmedSelectorsError(
                "Live portal selectors are not yet confirmed. Run `python3 run_claims.py --discover` "
                "first and set `confirmed_on_live_run = True` in claims_workflow/selectors.py."
            )

    def _guard_not_dry_run(self, action_name: str) -> None:
        if self.dry_run:
            raise DryRunWriteBlockedError(
                f"Blocked portal write action '{action_name}' while dry_run=True (--dry-run-live)."
            )

    def _wait_for_login_or_ready(
        self, page: Any, ready_selector: str, portal_name: str
    ) -> dict[str, Any]:
        two_factor_observed = False
        _site = {
            "EyeMed": "eyemed-verifier-portal",
            "VCP": "assignment_verifier.vcp",
            "RevolutionEHR": "scripts.revolution",
        }.get(portal_name)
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
        self._eyemed_assignment_active_cache = None
        if self._eyemed_page is None:
            self._eyemed_page = self._context.new_page()
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_url, wait_until="domcontentloaded")
        body_text = page.locator("body").inner_text()
        if self.selectors.eyemed_no_associations_text in body_text:
            raise NoActiveAssociationsError(self.selectors.eyemed_no_associations_text)
        if not _is_local_url(page.url or "") and self._has_visible_selector(
            page, self.selectors.login_form_selector
        ) is not None:
            filled = self._wait_for_password_autofill(page, timeout_s=1.5)
            if not filled:
                page.bring_to_front()
                filled = self._wait_for_password_autofill(page, timeout_s=2.5)
            if filled:
                btn = self._has_visible_selector(
                    page,
                    "button#next, button:has-text('Sign In'), button:has-text('Log In'), input[type='submit'], button[type='submit']",
                )
                if btn is not None and btn.is_enabled():
                    btn.click()
                    self._settle_if_live(page, delay_ms=1500)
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

    def _has_visible_selector(self, page: Any, selector: str) -> Any | None:
        if not selector:
            return None
        for scope in [page, *list(getattr(page, "frames", []))]:
            try:
                loc = scope.locator(selector)
                for i in range(loc.count()):
                    el = loc.nth(i)
                    if el.is_visible():
                        return el
            except Exception:
                continue
        return None

    def _autofill_vcp_store_if_prompted(self, page: Any, store_id: str = "") -> bool:
        store_el = self._has_visible_selector(
            page, self.selectors.vcp_post_login_store_input_selector
        )
        if store_el is None:
            return False
        sid = (store_id or "").strip()
        if not sid:
            creds = _load_vcp_vault_credentials()
            sid = (getattr(creds, "store_id", "") or "").strip() if creds is not None else ""
        if not sid:
            sid = self.selectors.vcp_default_store_id
        store_el.fill(sid)
        submit_el = None
        for scope in [page, *list(getattr(page, "frames", []))]:
            try:
                b_loc = scope.locator(self.selectors.vcp_post_login_store_submit_selector)
                for i in range(b_loc.count()):
                    cand = b_loc.nth(i)
                    if cand.is_visible() and cand.is_enabled():
                        submit_el = cand
                        break
                if submit_el is not None:
                    break
            except Exception:
                continue
        if submit_el is not None:
            submit_el.click()
        else:
            store_el.press("Enter")

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=1000)
            except Exception:
                pass
            if self._has_visible_selector(page, self.selectors.vcp_post_login_store_input_selector) is None:
                return True
            if (
                self._find_vcp_scope(self.selectors.vcp_home_ready_selector) is not None
                and self._has_visible_selector(page, self.selectors.vcp_post_login_store_input_selector) is None
            ):
                return True
            time.sleep(0.25)
        return True

    def _visible_password_has_value(self, page: Any) -> bool:
        for scope in [page, *list(getattr(page, "frames", []))]:
            try:
                pw_loc = scope.locator("input[type='password']")
                for i in range(pw_loc.count()):
                    el = pw_loc.nth(i)
                    if el.is_visible() and el.input_value().strip():
                        return True
            except Exception:
                continue
        return False

    def _wait_for_password_autofill(self, page: Any, timeout_s: float = 1.5) -> bool:
        deadline = time.monotonic() + timeout_s
        while True:
            if self._visible_password_has_value(page):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)

    def _try_submit_vcp_login(self, page: Any) -> bool:
        st_el = self._has_visible_selector(page, self.selectors.vcp_login_store_id_selector)
        if st_el is not None:
            try:
                if not st_el.input_value().strip():
                    creds = _load_vcp_vault_credentials()
                    sid = (
                        (getattr(creds, "store_id", "") or "").strip()
                        if creds is not None
                        else ""
                    ) or self.selectors.vcp_default_store_id
                    st_el.fill(sid)
            except Exception:
                pass
        btn = self._has_visible_selector(
            page,
            "input[type='submit'][name='_eventId_loginStore'], input[type='submit'], button[type='submit']",
        )
        if btn is not None and btn.is_enabled():
            btn.click()
            return True
        return False

    def ensure_vcp_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.vcp_url)
        self._ensure_browser()
        self._vcp_loaded_span = None
        self._vcp_window_rows = {}
        self._vcp_window_truncated = {}
        if self._vcp_page is None:
            self._vcp_page = self._context.new_page()
        page = self._vcp_page
        page.goto(self.selectors.vcp_url, wait_until="domcontentloaded")
        two_factor_observed = page.locator(self.selectors.two_factor_selector).count() > 0

        last_login_click = time.monotonic()
        if self._has_visible_selector(page, self.selectors.login_form_selector) is not None:
            filled = self._wait_for_password_autofill(page, timeout_s=1.5)
            if not filled and not _is_local_url(page.url or ""):
                page.bring_to_front()
                filled = self._wait_for_password_autofill(page, timeout_s=2.5)
            if filled:
                if self._try_submit_vcp_login(page):
                    last_login_click = time.monotonic()
            else:
                _vault_autofill(page, "assignment_verifier.vcp")
                last_login_click = time.monotonic()
            wait_deadline = time.monotonic() + 12.0
            while time.monotonic() < wait_deadline:
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=1000)
                except Exception:
                    pass
                if self._has_visible_selector(page, self.selectors.vcp_post_login_store_input_selector) is not None:
                    break
                if self._find_vcp_scope(self.selectors.vcp_home_ready_selector) is not None:
                    break
                time.sleep(0.25)

        self._autofill_vcp_store_if_prompted(page)
        if (
            self._find_vcp_scope(self.selectors.vcp_home_ready_selector) is not None
            and self._has_visible_selector(page, self.selectors.vcp_post_login_store_input_selector) is None
        ):
            return {"two_factor_observed": two_factor_observed}

        poll_deadline = time.monotonic() + (self.manual_signin_timeout_ms / 1000.0)
        while time.monotonic() < poll_deadline:
            if page.locator(self.selectors.two_factor_selector).count() > 0:
                two_factor_observed = True
            if (
                self._has_visible_selector(page, self.selectors.login_form_selector) is not None
                and self._visible_password_has_value(page)
                and (time.monotonic() - last_login_click) >= 8.0
            ):
                if self._try_submit_vcp_login(page):
                    last_login_click = time.monotonic()
            self._autofill_vcp_store_if_prompted(page)
            if (
                self._find_vcp_scope(self.selectors.vcp_home_ready_selector) is not None
                and self._has_visible_selector(page, self.selectors.vcp_post_login_store_input_selector) is None
            ):
                return {"two_factor_observed": two_factor_observed}
            time.sleep(0.5)

        raise SignInFailedError("VCP sign-in timed out or failed")

    def _clear_rev_live_sessions_if_prompted(self, page: Any) -> bool:
        keywords = (
            "clear all active sessions",
            "other active sessions",
            "other live session",
            "active session",
            "another session",
            "clear other",
            "logged in elsewhere",
            "concurrent session",
            "end other session",
        )
        matched_text = False
        try:
            modal_loc = page.locator(".modal, .modal-dialog, [role='dialog'], .alert")
            for i in range(modal_loc.count()):
                el = modal_loc.nth(i)
                if el.is_visible():
                    txt = (el.inner_text() or "").lower()
                    if any(k in txt for k in keywords):
                        matched_text = True
                        break
        except Exception:
            pass
        if not matched_text:
            try:
                body_low = (page.locator("body").inner_text() or "").lower()
                if any(k in body_low for k in keywords):
                    matched_text = True
            except Exception:
                pass
        if not matched_text:
            return False

        for sel in (
            "a:has-text('clear all active sessions')",
            "a:has-text('clear other')",
            "button:has-text('Clear')",
            "button:has-text('Continue')",
            "button:has-text('End')",
            "button:has-text('Yes')",
            "button:has-text('OK')",
            ".modal button.btn-primary",
            ".modal button.btn-success",
            ".modal button.btn-danger",
        ):
            btn = self._has_visible_selector(page, sel)
            if btn is not None and btn.is_enabled():
                btn.click()
                page.wait_for_timeout(1500)
                if (
                    self._has_visible_selector(page, self.selectors.login_form_selector) is not None
                    and self._wait_for_password_autofill(page, timeout_s=1.5)
                ):
                    login_btn = self._has_visible_selector(
                        page,
                        "button[type='submit']:has-text('Login'), button[type='submit'], input[type='submit']",
                    )
                    if login_btn is not None and login_btn.is_enabled():
                        login_btn.click()
                        page.wait_for_timeout(2000)
                return True
        return False

    def ensure_rev_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.rev_url)
        self._ensure_browser()
        if self._rev_page is None:
            self._rev_page = self._context.new_page()
        page = self._rev_page
        page.goto(self.selectors.rev_url, wait_until="domcontentloaded")

        boot_deadline = time.monotonic() + 3.0
        while time.monotonic() < boot_deadline:
            if (
                page.locator(self.selectors.rev_home_ready_selector).count() > 0
                or self._has_visible_selector(page, self.selectors.login_form_selector) is not None
            ):
                break
            time.sleep(0.25)

        self._clear_rev_live_sessions_if_prompted(page)

        two_factor_observed = page.locator(self.selectors.two_factor_selector).count() > 0
        if self._has_visible_selector(page, self.selectors.login_form_selector) is not None:
            filled = self._wait_for_password_autofill(page, timeout_s=2.0)
            if not filled and not _is_local_url(page.url or ""):
                page.bring_to_front()
                filled = self._wait_for_password_autofill(page, timeout_s=2.5)
            if filled:
                page.wait_for_timeout(1000)
                login_btn_sel = (
                    "button[type='submit']:has-text('Login'), button[type='submit'], input[type='submit']"
                )
                btn = self._has_visible_selector(page, login_btn_sel)
                if btn is not None and btn.is_enabled():
                    btn.click()
                    page.wait_for_timeout(2500)
                    if (
                        not self._clear_rev_live_sessions_if_prompted(page)
                        and self._has_visible_selector(page, self.selectors.login_form_selector) is not None
                    ):
                        btn2 = self._has_visible_selector(page, login_btn_sel)
                        if btn2 is not None and btn2.is_enabled():
                            btn2.click()
                            page.wait_for_timeout(1000)
            else:
                _vault_autofill(page, "scripts.revolution")

        poll_deadline = time.monotonic() + (self.manual_signin_timeout_ms / 1000.0)
        while time.monotonic() < poll_deadline:
            if page.locator(self.selectors.two_factor_selector).count() > 0:
                two_factor_observed = True
            cleared = self._clear_rev_live_sessions_if_prompted(page)
            if (
                not cleared
                and page.locator(self.selectors.rev_home_ready_selector).count() > 0
                and self._has_visible_selector(page, self.selectors.login_form_selector) is None
            ):
                return {"two_factor_observed": two_factor_observed}
            time.sleep(0.5)

        raise SignInFailedError("RevolutionEHR sign-in timed out or failed")

    def ensure_tab_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        self._require_confirmed_for_url(self.selectors.tab_url)
        self._ensure_browser()
        if self._tab_page is None:
            self._tab_page = self._context.new_page()
        page = self._tab_page
        if (
            self.selectors.tab_home_ready_selector
            and page.locator(self.selectors.tab_home_ready_selector).count() > 0
        ):
            return {"is_retry": is_retry}
        page.goto(self.selectors.tab_url, wait_until="domcontentloaded")

        # Wait up to 5s for schedule ready, password form, or b2clogin redirect
        init_deadline = time.monotonic() + 5.0
        while time.monotonic() < init_deadline:
            if page.locator(self.selectors.tab_home_ready_selector).count() > 0:
                break
            if page.locator("input[type='password']").count() > 0:
                break
            if "b2clogin.com" in (page.url or "").lower():
                break
            time.sleep(0.5)

        on_b2c = "b2clogin.com" in (page.url or "").lower()
        has_pw = page.locator("input[type='password']").count() > 0
        if on_b2c or has_pw:
            if on_b2c and not has_pw:
                pw_deadline = time.monotonic() + 8.0
                while time.monotonic() < pw_deadline:
                    if page.locator("input[type='password']").count() > 0:
                        has_pw = True
                        break
                    if page.locator(self.selectors.tab_home_ready_selector).count() > 0:
                        break
                    time.sleep(0.5)
            if has_pw or "b2clogin.com" in (page.url or "").lower():
                if not _vault_autofill(page, "scripts.tab"):
                    if self._wait_for_password_autofill(page, timeout_s=2.5):
                        submit_btn = page.locator("button[type='submit'], input[type='submit'], #next")
                        if submit_btn.count() > 0 and submit_btn.first.is_visible():
                            submit_btn.first.click()
            redir_deadline = time.monotonic() + 30.0
            while time.monotonic() < redir_deadline:
                if page.locator(self.selectors.tab_home_ready_selector).count() > 0:
                    break
                cur_body = page.locator("body").inner_text() if page.locator("body").count() else ""
                if self.selectors.tab_jwt_error_text in cur_body:
                    break
                if "b2clogin.com" not in (page.url or "").lower() and page.locator("input[type='password']").count() == 0:
                    break
                time.sleep(0.5)

        body_text = page.locator("body").inner_text() if page.locator("body").count() else ""
        if self.selectors.tab_jwt_error_text in body_text:
            back_btn = page.locator(self.selectors.tab_back_to_home_selector)
            if back_btn.count() > 0:
                back_btn.first.click()
                page.wait_for_load_state("domcontentloaded")
                body_text = page.locator("body").inner_text() if page.locator("body").count() else ""
        if self.selectors.tab_in_use_text in body_text.lower() and "schedule" not in body_text.lower():
            raise TabStallError("TAB reports site is in use")
        try:
            page.wait_for_selector(
                self.selectors.tab_home_ready_selector,
                timeout=30_000,
            )
        except Exception as exc:
            raise TabStallError(f"TAB sign-in stalled or failed (url={page.url!r})") from exc
        return {"is_retry": is_retry}

    def close_tab_session(self) -> None:
        if self._tab_page is not None:
            self._tab_page.close()
            self._tab_page = None

    def lookup_tab_plan_detail(
        self, patient_name: str, dos: date, carrier_hint: str = ""
    ) -> dict[str, Any] | None:
        """Strictly read-only TAB fallback lookup for DOB and plan notes (never clicks finished/save)."""
        page = self._tab_page
        s = self.selectors
        if page is None:
            return None
        try:
            date_input = page.locator(s.tab_date_input_selector)
            if date_input.count() > 0:
                date_input.first.fill(dos.strftime("%m/%d/%Y"))
                go_btn = page.locator(s.tab_date_go_btn)
                if go_btn.count() > 0:
                    go_btn.first.click()
                    page.wait_for_load_state("domcontentloaded")
                    time.sleep(0.5)

            links = page.evaluate(
                """() => {
                    const out = [];
                    const apptAnchors = document.querySelectorAll("a[href^=\\"javascript:edit('a',\\"]");
                    const anchors = apptAnchors.length > 0 ? apptAnchors : document.querySelectorAll('table a');
                    for (let i = 0; i < anchors.length; i++) {
                        const a = anchors[i];
                        const txt = (a.innerText || '').trim().replace(/\\s+/g, ' ');
                        if (!txt) continue;
                        out.push({idx: i, text: txt, isAppt: apptAnchors.length > 0});
                    }
                    return out;
                }"""
            )
            matched_idx: int | None = None
            use_appt_sel = bool(links and links[0].get("isAppt"))
            for item in links:
                cleaned = re.sub(
                    r"^(?:(?:NP|EP|CL|EE|FU|MED|OPT)\b[\s/\-]*)+",
                    "",
                    str(item["text"]),
                    flags=re.IGNORECASE,
                )
                cleaned = re.sub(
                    r"\s+(?:NP|EP|CL|EE|FU|MED|OPT)\b.*$",
                    "",
                    cleaned,
                    flags=re.IGNORECASE,
                )
                cleaned = re.sub(
                    r"[\s/\-]+(?:EEX|EX|E|C)$",
                    "",
                    cleaned,
                    flags=re.IGNORECASE,
                ).strip()
                if names_match(patient_name, cleaned):
                    matched_idx = int(item["idx"])
                    break
            if matched_idx is None:
                print(
                    f"[tab-fallback] no matching appointment link for {patient_name!r} "
                    f"on {dos.isoformat()} (scanned {len(links)} links)",
                    flush=True,
                )
                return None

            sel_to_click = "a[href^=\"javascript:edit('a',\"]" if use_appt_sel else "table a"
            page.locator(sel_to_click).nth(matched_idx).click()
            page.wait_for_selector(s.tab_update_form_selector, timeout=10_000)

            dob_raw = ""
            if page.locator(s.tab_birth_date_selector).count() > 0:
                dob_raw = page.locator(s.tab_birth_date_selector).first.input_value().strip()
            dob = parse_flexible_date(dob_raw) if dob_raw else None

            notes_text = ""
            if page.locator(s.tab_notes_textarea_selector).count() > 0:
                notes_text = page.locator(s.tab_notes_textarea_selector).first.input_value()
            reason_text = ""
            if page.locator(s.tab_reason_textarea_selector).count() > 0:
                reason_text = page.locator(s.tab_reason_textarea_selector).first.input_value()
            combined = "\n".join(p for p in (notes_text, reason_text) if p and p.strip())

            # Return to schedule cleanly WITHOUT clicking finished/save
            page.goto(s.tab_url, wait_until="domcontentloaded")
            parsed = parse_tab_plan_note(
                combined,
                patient_name=patient_name,
                dos=dos,
                dob=dob,
                carrier_hint=carrier_hint,
            )
            print(
                f"[tab-fallback] matched {patient_name!r} ({dos.isoformat()}): "
                f"has_dob={dob is not None}, alt_name={bool(parsed.get('vcp_alt_name'))}, "
                f"has_plan={parsed.get('extract_row') is not None}",
                flush=True,
            )
            return parsed
        except Exception as exc:
            print(
                f"[tab-fallback] error for {patient_name!r} ({dos.isoformat()}): "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
            try:
                page.goto(s.tab_url, wait_until="domcontentloaded")
            except Exception:
                pass
            return None

    @staticmethod
    def _split_full_name(full_name: str) -> tuple[str, str]:
        cleaned = " ".join((full_name or "").strip().split())
        if not cleaned:
            return ("", "")
        if "," in cleaned:
            last_part, first_part = [p.strip() for p in cleaned.split(",", 1)]
            first = first_part.split()[0] if first_part else ""
            return (first, last_part)
        parts = cleaned.split()
        if len(parts) == 1:
            return ("", parts[0])
        return (parts[0], " ".join(parts[1:]))

    @staticmethod
    def _set_field_value(page: Any, selector: str, value: Any) -> bool:
        """Set visible input, select (by value/label/reverse-substring), or checkbox/radio safely."""
        if not selector or value is None:
            return False
        loc = page.locator(selector)
        count = loc.count()
        if count == 0:
            return False
        el = None
        for i in range(count):
            cand = loc.nth(i)
            try:
                if cand.is_visible():
                    el = cand
                    break
            except Exception:
                continue
        if el is None:
            return False
        tag = (el.evaluate("e => e.tagName.toLowerCase()") or "").strip()
        val_str = str(value).strip()
        if tag == "select":
            chosen = el.evaluate(
                """(sel, needle) => {
                    const opts = Array.from(sel.options || []).filter(
                        o => (o.value || '').trim() !== '' && !/^(select|--)/i.test((o.text || '').trim())
                    );
                    const n = (needle || '').trim().toLowerCase();
                    if (!n) return null;
                    const exact = opts.find(
                        o => (o.value || '').trim().toLowerCase() === n || (o.text || '').trim().toLowerCase() === n
                    );
                    if (exact) return exact.value;
                    const sub = opts.find(o => (o.text || '').toLowerCase().includes(n));
                    if (sub) return sub.value;
                    const rev = opts.find(o => {
                        const t = (o.text || '').trim().toLowerCase();
                        return t.length >= 3 && n.includes(t);
                    });
                    return rev ? rev.value : null;
                }""",
                val_str,
            )
            if chosen is not None:
                el.select_option(chosen)
                return True
            return False
        input_type = (el.get_attribute("type") or "").strip().lower()
        if input_type in ("checkbox", "radio"):
            if val_str.lower() in ("true", "1", "yes", "y"):
                el.check()
            else:
                el.uncheck()
            return True
        el.fill(val_str)
        return True

    @staticmethod
    def _select_placeholder_if_needed(page: Any, selector: str, preferred_text: str = "") -> None:
        if not selector:
            return
        loc = page.locator(selector)
        if loc.count() == 0 or not loc.first.is_visible():
            return
        tag = (loc.first.evaluate("e => e.tagName.toLowerCase()") or "").strip()
        if tag != "select":
            return
        chosen = loc.first.evaluate(
            """(el, pref) => {
                const cur = (el.value || '').trim();
                const curOpt = el.options[el.selectedIndex];
                const curTxt = curOpt ? (curOpt.text || '').trim().toLowerCase() : '';
                if (cur && cur !== '0' && cur !== '-1' && !curTxt.startsWith('select')) return null;
                const opts = Array.from(el.options).filter(o => {
                    const v = (o.value || '').trim();
                    const t = (o.text || '').trim().toLowerCase();
                    return v && v !== '0' && v !== '-1' && !t.startsWith('select');
                });
                if (!opts.length) return null;
                const p = (pref || '').trim().toLowerCase();
                const hit = p ? opts.find(o => (o.text || '').toLowerCase().includes(p)) : null;
                return (hit || opts[0]).value;
            }""",
            preferred_text,
        )
        if chosen is not None:
            loc.first.select_option(chosen)

    def _set_datatables_100_per_page(self, page: Any) -> None:
        per_page = page.locator(self.selectors.eyemed_assignment_per_page_select)
        if per_page.count() > 0 and per_page.first.is_visible():
            try:
                per_page.first.select_option("100")
            except Exception:
                pass

    def _parse_datatables_total(self, page: Any) -> int | None:
        info = page.locator(self.selectors.eyemed_results_info_selector)
        if info.count() == 0:
            return None
        txt = info.first.inner_text()
        m = re.search(r"\bof\s+([\d,]+)\s+entr", txt, re.IGNORECASE)
        if m:
            return int(m.group(1).replace(",", ""))
        return None

    def _wait_for_eyemed_datatables_settle(
        self, page: Any, *, timeout_ms: int = 10_000
    ) -> None:
        """Wait for EyeMed WebFlow navigation and DataTables/AJAX spinners to settle."""
        try:
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        except Exception:
            pass
        for spin_sel in ("#facetsClaimSearchWaiting", "#updatingDialog"):
            spin = page.locator(spin_sel)
            if spin.count() > 0:
                try:
                    if spin.first.is_visible():
                        spin.first.wait_for(state="hidden", timeout=timeout_ms)
                except Exception:
                    pass
        tbl = page.locator(self.selectors.eyemed_results_table_selector)
        if tbl.count() > 0:
            try:
                page.locator(
                    f"{self.selectors.eyemed_results_table_selector} tbody tr"
                ).first.wait_for(state="attached", timeout=3_000)
            except Exception:
                pass

    def _parse_claim_rows(
        self, page: Any, *, default_plan_type: str = "assignment"
    ) -> list[EyeMedClaimRecord]:
        results: list[EyeMedClaimRecord] = []

        # 1. Live EyeMed DataTables (#facetsClaimSearchResults)
        dt_table = page.locator(self.selectors.eyemed_results_table_selector)
        if dt_table.count() > 0:
            raw_rows = dt_table.first.evaluate(
                """(tbl) => {
                    const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
                    const headers = Array.from(tbl.querySelectorAll('thead th, tr:first-child th'))
                        .map(th => clean(th.innerText).toLowerCase());
                    const rows = [];
                    tbl.querySelectorAll('tbody tr').forEach(tr => {
                        if (tr.querySelector('.dataTables_empty')) return;
                        if (tr.style && tr.style.display === 'none') return;
                        const cells = Array.from(tr.children).map(td => clean(td.innerText));
                        if (!cells.length) return;
                        rows.push({
                            headers,
                            cells,
                            raw: clean(tr.innerText),
                            claimAttr: tr.getAttribute('data-claim-number') || '',
                            groupAttr: tr.getAttribute('data-group-id') || ''
                        });
                    });
                    return rows;
                }"""
            )
            for item in raw_rows:
                headers: list[str] = item.get("headers") or []
                cells: list[str] = item.get("cells") or []

                def _col(*candidates: str) -> str:
                    for cand in candidates:
                        for idx, h in enumerate(headers):
                            if cand in h and idx < len(cells):
                                return cells[idx]
                    return ""

                cnum = _col("claim num", "claim #", "claim number", "claim id") or item.get("claimAttr", "")
                if not cnum:
                    continue
                group_raw = _col("group id", "group", "plan") or item.get("groupAttr", "")
                group_id = group_raw.split()[0] if group_raw else ""
                results.append(
                    EyeMedClaimRecord(
                        claim_number=cnum.strip(),
                        ref_number=_col("ref #", "ref number", "reference", "ref").strip(),
                        patient_name=_col("patient name", "member name", "patient", "name").strip(),
                        dos=parse_flexible_date(_col("date of service", "service date", "dos")),
                        member_id=_col("member id", "subscriber id").strip(),
                        plan_type=default_plan_type,
                        group_id=group_id.strip(),
                        group_label=group_raw.strip(),
                        status=_col("claim status", "status").strip(),
                        entry_date=parse_flexible_date(_col("entry date", "submitted date", "received")),
                        payment_date=parse_flexible_date(
                            _col("disbursement date", "payment date", "paid date")
                        ),
                        eyemed_paid=parse_currency(_col("eyemed paid", "paid amount", "reimbursement", "paid") or "0"),
                        member_resp=parse_currency(_col("member resp", "member responsibility", "patient resp") or "0"),
                        discount=parse_currency(_col("discount", "write-off", "write off") or "0"),
                        disbursement_id=_col("disbursement id", "disbursement").strip(),
                        raw_text=item.get("raw", ""),
                    )
                )
            if results or page.locator(self.selectors.eyemed_claim_row_selector).count() == 0:
                return results

        # 2. Local mock HTML rows (.claim-result-row with data-* attributes)
        rows = page.locator(self.selectors.eyemed_claim_row_selector)
        for idx in range(rows.count()):
            row = rows.nth(idx)
            results.append(
                EyeMedClaimRecord(
                    claim_number=(row.get_attribute("data-claim-number") or "").strip(),
                    ref_number=(row.get_attribute("data-ref-number") or "").strip(),
                    patient_name=(row.get_attribute("data-patient") or "").strip(),
                    dos=parse_flexible_date(row.get_attribute("data-dos") or ""),
                    member_id=(row.get_attribute("data-member-id") or "").strip(),
                    plan_type=(row.get_attribute("data-plan-type") or default_plan_type).strip(),
                    group_id=(row.get_attribute("data-group-id") or "").strip(),
                    status=(row.get_attribute("data-status") or "").strip(),
                    entry_date=parse_flexible_date(row.get_attribute("data-entry-date") or ""),
                    payment_date=parse_flexible_date(row.get_attribute("data-payment-date") or ""),
                    eyemed_paid=parse_currency(row.get_attribute("data-paid") or "0"),
                    member_resp=parse_currency(row.get_attribute("data-member-resp") or "0"),
                    discount=parse_currency(row.get_attribute("data-discount") or "0"),
                    disbursement_id=(row.get_attribute("data-disbursement-id") or "").strip(),
                )
            )
        return results

    @staticmethod
    def fetch_eyemed_claim_detail_disbursement_id(page: Any) -> str:
        """Extract Disbursement ID from an open EyeMed claim detail page (Dec 16 finding)."""
        txt = page.locator("body").inner_text()
        m = re.search(r"Disbursement\s*(?:ID|#)?\s*[:#]?\s*([A-Za-z0-9-]+)", txt, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    def fetch_eyemed_claim_detail(self, claim: EyeMedClaimRecord) -> EyeMedClaimRecord:
        """Open a matched EyeMed claim detail page to read Insurance Payment / Write-Off / Disbursement ID (§1.6)."""
        page = self._eyemed_page
        if not claim.claim_number:
            return claim

        # 1. Click claim number link directly if visible on current search results; else search by #claimId
        link = page.locator(
            f"{self.selectors.eyemed_results_table_selector} a:has-text('{claim.claim_number}')"
        )
        if link.count() == 0 or not link.first.is_visible():
            page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
            cn_tab = page.locator(self.selectors.eyemed_claim_number_tab_selector)
            if page.locator("#claimid.active").count() == 0 and cn_tab.count() > 0 and cn_tab.first.is_visible():
                cn_tab.first.click()
                self._wait_for_eyemed_datatables_settle(page)
            claim_input = page.locator("#claimId")
            if claim_input.count() > 0 and claim_input.first.is_visible():
                claim_input.first.fill(claim.claim_number)
                sbtn = page.locator("#search[name='_eventId_showSearchResults']")
                if sbtn.count() > 0 and sbtn.first.is_visible():
                    sbtn.first.click()
                    self._wait_for_eyemed_datatables_settle(page)
            link = page.locator(
                f"{self.selectors.eyemed_results_table_selector} a:has-text('{claim.claim_number}')"
            )

        if link.count() > 0 and link.first.is_visible():
            link.first.click()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=10_000)
            except Exception:
                pass

        try:
            page.locator("#orderDetailClaimStatus, th:has-text('Insurance Payment'), th:has-text('Total Charges')").first.wait_for(
                state="visible", timeout=8_000
            )
        except Exception:
            pass

        parsed = page.evaluate(
            """() => {
                const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
                const statusEl = document.querySelector('#orderDetailClaimStatus');
                const statusText = statusEl ? clean(statusEl.innerText) : '';
                const kv = {};
                document.querySelectorAll('table tr').forEach(tr => {
                    const th = tr.querySelector('th');
                    const td = tr.querySelector('td');
                    if (th && td && !tr.querySelector('th + th')) {
                        kv[clean(th.innerText).replace(/:$/, '').toLowerCase()] = clean(td.innerText);
                    }
                });
                let moneyRow = null;
                let moneyHeaders = [];
                document.querySelectorAll('table').forEach(tbl => {
                    const allTrs = Array.from(tbl.querySelectorAll('tr'));
                    const headerTr = allTrs.find(tr => {
                        const ths = Array.from(tr.children).filter(el => el.tagName === 'TH');
                        const hdrTxt = ths.map(th => clean(th.innerText).toLowerCase());
                        return hdrTxt.some(h => h.includes('eyemed payment') || h.includes('insurance payment') || h.includes('eyemed reimbursement') || h.includes('total charges'));
                    });
                    if (!headerTr) return;
                    const hdrs = Array.from(headerTr.children).map(th => clean(th.innerText).toLowerCase());
                    moneyHeaders = hdrs;
                    const trs = allTrs.filter(tr => {
                        if (tr === headerTr) return false;
                        const cells = Array.from(tr.children).map(c => clean(c.innerText));
                        if (cells.length < 3) return false;
                        if (/^remark/i.test(cells[0])) return false;
                        return cells.some(txt => /\\d+\\.\\d{2}/.test(txt));
                    });
                    if (trs.length) {
                        const totalTr = trs.find(tr => /^totals?:?$/i.test(clean(tr.children[0].innerText)));
                        const chosen = totalTr || trs[trs.length - 1];
                        moneyRow = Array.from(chosen.children).map(c => clean(c.innerText));
                    }
                });
                const bodyText = document.body ? document.body.innerText : '';
                return { statusText, kv, moneyHeaders, moneyRow, bodyText };
            }"""
        )

        kv = parsed.get("kv") or {}
        m_headers: list[str] = parsed.get("moneyHeaders") or []
        m_row: list[str] = parsed.get("moneyRow") or []
        body_txt: str = parsed.get("bodyText") or ""

        def _mcol(*candidates: str) -> str:
            for cand in candidates:
                for idx, h in enumerate(m_headers):
                    if cand in h and idx < len(m_row):
                        return m_row[idx]
            return ""

        paid_str = _mcol("eyemed payment", "insurance payment", "eyemed reimbursement", "eyemed paid", "reimbursement")
        mem_str = _mcol("member resp", "calculated member payment", "member payment")
        disc_str = _mcol("contractual write-off", "write-off", "discount")
        usual_str = _mcol("total charges", "usual")

        disb_id = self.fetch_eyemed_claim_detail_disbursement_id(page)
        pay_dt_raw = (
            kv.get("disbursement date")
            or kv.get("payment date")
            or kv.get("paid date")
            or kv.get("check date")
            or ""
        )
        if not pay_dt_raw:
            m_dt = re.search(
                r"(?:Disbursement|Payment|Paid|Check)\s*Date\s*[:\s]+([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}|[A-Za-z]+\s+\d{1,2},?\s+\d{4})",
                body_txt,
                re.IGNORECASE,
            )
            if m_dt:
                pay_dt_raw = m_dt.group(1).strip()

        def _safe_money(raw_val: str, fallback: Decimal) -> Decimal:
            if not raw_val:
                return fallback
            try:
                return parse_currency(raw_val)
            except ValueError:
                return fallback

        updated = EyeMedClaimRecord(
            claim_number=claim.claim_number,
            ref_number=claim.ref_number,
            patient_name=claim.patient_name,
            dos=claim.dos,
            member_id=claim.member_id,
            plan_type=claim.plan_type,
            group_id=claim.group_id,
            group_label=claim.group_label,
            status=(parsed.get("statusText") or kv.get("claim status") or claim.status).strip(),
            entry_date=claim.entry_date,
            payment_date=parse_flexible_date(pay_dt_raw) or claim.payment_date,
            usual_charge=_safe_money(usual_str, claim.usual_charge),
            discount=_safe_money(disc_str, claim.discount),
            eyemed_paid=_safe_money(paid_str, claim.eyemed_paid),
            member_resp=_safe_money(mem_str, claim.member_resp),
            disbursement_id=disb_id or claim.disbursement_id,
            rev_invoice_number=claim.rev_invoice_number,
            raw_text=claim.raw_text,
        )

        if updated.eyemed_paid == Decimal("0.00"):
            print(
                f"[detail-diag] has_status={bool(parsed.get('statusText'))} "
                f"headers={m_headers} row_len={len(m_row)}",
                flush=True,
            )

        ret_btn = page.locator("input[type='submit'][name='_eventId_return']")
        if ret_btn.count() > 0 and ret_btn.first.is_visible():
            ret_btn.first.click()
            self._wait_for_eyemed_datatables_settle(page)
        return updated

    def _search_eyemed_assignment_tab(
        self,
        *,
        status_value: str = "",
        patient_name: str = "",
        dos: date | None = None,
    ) -> tuple[list[EyeMedClaimRecord], int]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        tab = page.locator(self.selectors.eyemed_assignment_tab_selector)
        if tab.count() > 0 and tab.first.is_visible():
            tab.first.click()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=10_000)
            except Exception:
                pass
            try:
                page.locator("#claimStatus, #selectedAssignmentTax").first.wait_for(
                    state="visible", timeout=3_000
                )
            except Exception:
                pass
        self._select_placeholder_if_needed(page, self.selectors.eyemed_assignment_tax_select)
        if page.locator(self.selectors.eyemed_assignment_tax_select).count() > 0:
            page.wait_for_timeout(400)
        self._select_placeholder_if_needed(
            page, self.selectors.eyemed_assignment_location_select, "Coleman"
        )
        if page.locator(self.selectors.eyemed_assignment_location_select).count() > 0:
            page.wait_for_timeout(400)
        self._select_placeholder_if_needed(
            page, self.selectors.eyemed_assignment_provider_select, "Nguyen"
        )
        if status_value:
            status_sel = page.locator(self.selectors.eyemed_assignment_status_select)
            if status_sel.count() > 0 and status_sel.first.is_visible():
                self._set_field_value(page, self.selectors.eyemed_assignment_status_select, status_value)
        if patient_name:
            _, last = self._split_full_name(patient_name)
            ln_loc = page.locator(self.selectors.eyemed_search_last_name)
            if ln_loc.count() > 0 and ln_loc.first.is_visible():
                ln_loc.first.fill(last or patient_name)
        if dos is not None:
            dos_loc = page.locator(self.selectors.eyemed_search_dos)
            if dos_loc.count() > 0 and dos_loc.first.is_visible():
                dos_loc.first.fill(dos.strftime("%m/%d/%Y"))
        btn = page.locator(self.selectors.eyemed_assignment_search_btn)
        if btn.count() > 0 and btn.first.is_visible():
            btn.first.click()
        self._wait_for_eyemed_datatables_settle(page)
        self._set_datatables_100_per_page(page)
        if page.locator(self.selectors.eyemed_assignment_per_page_select).count() > 0:
            page.wait_for_timeout(250)
        rows = self._parse_claim_rows(page, default_plan_type="assignment")
        seen_keys = {
            (r.claim_number or f"{r.patient_name}|{r.dos}|{r.status}") for r in rows
        }
        next_sel = self.selectors.eyemed_results_next_selector
        for _ in range(4):
            next_btn = page.locator(next_sel)
            if next_btn.count() == 0 or not next_btn.first.is_visible():
                break
            cls = (next_btn.first.get_attribute("class") or "").lower()
            if "disabled" in cls or not next_btn.first.is_enabled():
                break
            next_btn.first.click()
            self._wait_for_eyemed_datatables_settle(page)
            page.wait_for_timeout(250)
            more_rows = self._parse_claim_rows(page, default_plan_type="assignment")
            added = 0
            for r in more_rows:
                k = r.claim_number or f"{r.patient_name}|{r.dos}|{r.status}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    rows.append(r)
                    added += 1
            if added == 0:
                break
        if not rows and page.locator(self.selectors.eyemed_assignment_status_select).count() > 0:
            diag = page.evaluate(
                """() => {
                    const cs = document.querySelector('#claimStatus');
                    const opts = cs ? Array.from(cs.options || []).map(o => ({v: o.value, t: (o.text || '').trim()})) : [];
                    const selInfo = (id) => {
                        const el = document.querySelector(id);
                        return el ? {idx: el.selectedIndex, len: el.options ? el.options.length : 0} : null;
                    };
                    return {
                        claimStatus: opts,
                        tax: selInfo('#selectedAssignmentTax'),
                        loc: selInfo('#selectAssignmentLocationOption'),
                        prov: selInfo('#selectAssignmentProviderOption'),
                    };
                }"""
            )
            print(f"[assignment-tab] 0 rows returned; select diag={diag}", flush=True)
        total = self._parse_datatables_total(page)
        return (rows, total if total is not None else len(rows))

    def search_eyemed_submitted_and_pending(
        self, patient_name: str, dos: date
    ) -> list[EyeMedClaimRecord]:
        is_live = not _is_local_url(self.selectors.eyemed_claim_search_url)
        if self._eyemed_assignment_active_cache is not None:
            all_rows = self._eyemed_assignment_active_cache
        else:
            page = self._eyemed_page
            page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
            if page.locator(self.selectors.eyemed_assignment_tab_selector).count() > 0:
                pending_rows, _ = self._search_eyemed_assignment_tab(status_value="Pending Payment")
                if is_live and not pending_rows:
                    page.wait_for_timeout(2000)
                    pending_rows, _ = self._search_eyemed_assignment_tab(status_value="Pending Payment")
                if is_live and not pending_rows:
                    raise SignInFailedError(
                        "EyeMed Pending Payment returned 0 rows — aborting to prevent duplicate filings"
                    )
                paid_rows, _ = self._search_eyemed_assignment_tab(status_value="Paid")
                combined: list[EyeMedClaimRecord] = []
                seen: set[str] = set()
                for r in [*pending_rows, *paid_rows]:
                    key = r.claim_number or f"{r.patient_name}|{r.dos}|{r.status}"
                    if key not in seen:
                        seen.add(key)
                        combined.append(r)
                self._eyemed_assignment_active_cache = combined
                all_rows = combined
            else:
                all_rows = self._parse_claim_rows(page, default_plan_type="assignment")
        matches = [
            r
            for r in all_rows
            if r.dos == dos and names_match(r.patient_name, patient_name)
        ]
        if not matches and is_live and patient_name and dos is not None:
            filtered_rows, _ = self._search_eyemed_assignment_tab(
                status_value="Pending Payment",
                patient_name=patient_name,
                dos=dos,
            )
            matches = [
                r
                for r in filtered_rows
                if r.dos == dos and names_match(r.patient_name, patient_name)
            ]
        return matches

    def search_eyemed_pending_assignment_claims(self) -> list[EyeMedClaimRecord]:
        """Pull current Pending Payment assignment claims live from EyeMed Claim Search (§2.5)."""
        rows, _ = self._search_eyemed_assignment_tab(status_value="Pending Payment")
        return [
            r
            for r in rows
            if r.plan_type == "assignment" and r.status.strip().lower() == "pending payment"
        ]

    def search_eyemed_paid_assignment_claims(
        self, prefix: str = ""
    ) -> tuple[list[EyeMedClaimRecord], int]:
        all_rows, total = self._search_eyemed_assignment_tab(status_value="Paid")
        rows = [
            r
            for r in all_rows
            if r.plan_type == "assignment" and r.status.strip().lower() == "paid"
        ]
        if prefix:
            rows = [r for r in rows if r.patient_name.lower().startswith(prefix.lower())]
        return (rows, total if not prefix else len(rows))

    def search_eyemed_claim_number_tab(
        self, status_filter: str = "Paid"
    ) -> dict[str, Any]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")
        tab = page.locator(self.selectors.eyemed_claim_number_tab_selector)
        if page.locator("#claimid.active").count() == 0 and tab.count() > 0 and tab.first.is_visible():
            tab.first.click()
        self._wait_for_eyemed_datatables_settle(page)
        self._set_datatables_100_per_page(page)
        if page.locator(self.selectors.eyemed_assignment_per_page_select).count() > 0:
            page.wait_for_timeout(250)
        filter_box = page.locator(self.selectors.eyemed_claim_number_filter_selector)
        if filter_box.count() > 0 and filter_box.first.is_visible():
            filter_box.first.fill(status_filter)
            page.wait_for_timeout(250)
        all_cn = [
            r
            for r in self._parse_claim_rows(page, default_plan_type="eyemed")
            if r.plan_type == "eyemed"
        ]
        paid = [r for r in all_cn if r.status.strip().lower() == "paid"]
        pending = sum(1 for r in all_cn if r.status.strip().lower() == "pending payment")
        adjusted = sum(1 for r in all_cn if r.status.strip().lower() == "adjusted")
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
        self._select_placeholder_if_needed(page, self.selectors.eyemed_provider_select, "Nguyen")
        self._select_placeholder_if_needed(page, self.selectors.eyemed_location_select, "Coleman")
        _, last = self._split_full_name(patient_name)
        ln_loc = page.locator(self.selectors.eyemed_search_last_name)
        if ln_loc.count() > 0 and ln_loc.first.is_visible():
            ln_loc.first.fill(last or patient_name)
        if member_id:
            mid_loc = page.locator(self.selectors.eyemed_search_member_id)
            if mid_loc.count() > 0 and mid_loc.first.is_visible():
                mid_loc.first.fill(member_id)
        dos_loc = page.locator(self.selectors.eyemed_search_dos)
        if dos_loc.count() > 0 and dos_loc.first.is_visible():
            dos_loc.first.fill(dos.strftime("%m/%d/%Y"))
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
            for r in self._parse_claim_rows(page, default_plan_type="eyemed")
            if r.dos == dos and names_match(r.patient_name, patient_name)
        ]

    def _find_vcp_scope(self, selector: str) -> Any | None:
        page = self._vcp_page
        for scope in [page, *list(getattr(page, "frames", []))]:
            try:
                if scope.locator(selector).count() > 0:
                    return scope
            except Exception:
                continue
        return None

    def _dismiss_vcp_dialogs(self, page: Any) -> None:
        for scope in [page, *list(getattr(page, "frames", []))]:
            try:
                close_loc = scope.locator(self.selectors.vcp_dialog_close_selector)
                for i in range(close_loc.count()):
                    el = close_loc.nth(i)
                    if el.is_visible() and el.is_enabled():
                        el.click()
                        page.wait_for_timeout(200)
            except Exception:
                continue

    def _wait_for_vcp_submitted_table(
        self, page: Any, timeout_s: float = 15.0
    ) -> Any | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            scope = self._find_vcp_scope(self.selectors.vcp_submitted_table_selector)
            if scope is not None:
                try:
                    tbl = scope.locator(self.selectors.vcp_submitted_table_selector).first
                    if "loading..." not in tbl.inner_text().lower():
                        return scope
                except Exception:
                    return scope
            time.sleep(0.25)
        return self._find_vcp_scope(self.selectors.vcp_submitted_table_selector)

    def _locate_in_vcp_scopes(self, primary_scope: Any, page: Any, selector: str) -> Any | None:
        if not selector:
            return None
        for scope in [primary_scope, page, *list(getattr(page, "frames", []))]:
            if scope is None:
                continue
            try:
                loc = scope.locator(selector)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first
            except Exception:
                continue
        return None

    def _apply_vcp_date_span(
        self, page: Any, sub_scope: Any, start_d: date, end_d: date
    ) -> Any | None:
        if (
            self._vcp_loaded_span == (start_d, end_d)
            and sub_scope is not None
            and sub_scope.locator(self.selectors.vcp_submitted_table_selector).count() > 0
        ):
            return sub_scope

        from_el = self._locate_in_vcp_scopes(sub_scope, page, self.selectors.vcp_date_from_selector)
        to_el = self._locate_in_vcp_scopes(sub_scope, page, self.selectors.vcp_date_to_selector)
        btn_el = self._locate_in_vcp_scopes(sub_scope, page, self.selectors.vcp_submitted_search_btn)

        if from_el is not None and to_el is not None and btn_el is not None:
            want_from = start_d.strftime("%m/%d/%Y")
            want_to = end_d.strftime("%m/%d/%Y")
            try:
                cur_from = from_el.input_value().strip()
                cur_to = to_el.input_value().strip()
            except Exception:
                cur_from, cur_to = "", ""
            if cur_from != want_from or cur_to != want_to:
                from_el.fill(want_from)
                to_el.fill(want_to)
                btn_el.click()
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                refreshed = self._wait_for_vcp_submitted_table(page)
                time.sleep(0.4)
                self._vcp_loaded_span = (start_d, end_d)
                return refreshed if refreshed is not None else sub_scope
            self._vcp_loaded_span = (start_d, end_d)
        return sub_scope

    def _read_vcp_table_rows(self, sub_scope: Any) -> list[tuple[str, str]]:
        try:
            rows = sub_scope.evaluate(
                """(sel) => Array.from(document.querySelectorAll(sel)).map(tr => {
                    const c3 = tr.querySelector('td:nth-child(3)');
                    const c6 = tr.querySelector('td:nth-child(6)');
                    if (!c3 || !c6) return null;
                    return [
                        (c3.innerText || c3.textContent || '').trim(),
                        (c6.innerText || c6.textContent || '').trim().toLowerCase()
                    ];
                }).filter(Boolean)""",
                self.selectors.vcp_submitted_row_selector,
            )
            return [(str(r[0]), str(r[1])) for r in (rows or [])]
        except Exception:
            out: list[tuple[str, str]] = []
            row_locs = sub_scope.locator(self.selectors.vcp_submitted_row_selector)
            for i in range(row_locs.count()):
                r = row_locs.nth(i)
                if r.locator("td:nth-child(3)").count() == 0 or r.locator("td:nth-child(6)").count() == 0:
                    continue
                out.append(
                    (
                        r.locator("td:nth-child(3)").inner_text().strip(),
                        r.locator("td:nth-child(6)").inner_text().strip().lower(),
                    )
                )
            return out

    def _vcp_window_is_truncated(
        self, sub_scope: Any, rows: list[tuple[str, str]]
    ) -> bool:
        if len(rows) >= 99:
            return True
        try:
            info_loc = sub_scope.locator("#submittedRequest_info, .dataTables_info")
            if info_loc.count() > 0:
                info_txt = info_loc.first.inner_text()
                m = re.search(
                    r"Showing\s+\d+\s+to\s+(\d+)\s+of\s+(\d+)", info_txt, re.IGNORECASE
                )
                if m and int(m.group(1)) >= 99 and int(m.group(1)) < int(m.group(2)):
                    return True
        except Exception:
            pass
        return False

    def _navigate_to_vcp_submitted_table(self, page: Any) -> Any | None:
        def _open_submitted() -> None:
            self._autofill_vcp_store_if_prompted(page)
            nav_scope = self._find_vcp_scope(self.selectors.vcp_submitted_requests_refresh_btn)
            if nav_scope is not None:
                try:
                    nav_scope.locator(self.selectors.vcp_submitted_requests_refresh_btn).first.click()
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
            elif not _is_local_url(self.selectors.vcp_url):
                page.goto(self.selectors.vcp_submitted_requests_url, wait_until="domcontentloaded")

        _open_submitted()
        scope = self._wait_for_vcp_submitted_table(page)
        if scope is None and not _is_local_url(self.selectors.vcp_url):
            try:
                title = page.title()
            except Exception:
                title = ""
            frames = [getattr(f, "url", "") for f in getattr(page, "frames", [])][:5]
            print(
                f"[vcp-diag] submitted table missing at url={page.url!r} title={title!r} frames={frames}",
                flush=True,
            )
            self.ensure_vcp_signed_in(is_retry=True)
            _open_submitted()
            scope = self._wait_for_vcp_submitted_table(page)
            if scope is None:
                raise SignInFailedError(
                    f"VCP Submitted Requests table unreachable at {page.url}"
                )
        return scope

    def _check_vcp_window_for_patient(
        self,
        page: Any,
        sub_scope: Any,
        start_d: date,
        end_d: date,
        patient_name: str,
        *,
        label_prefix: str = "window",
    ) -> tuple[Any, Any | None]:
        win = (start_d, end_d)
        if win not in self._vcp_window_rows:
            if sub_scope is None:
                sub_scope = self._wait_for_vcp_submitted_table(page)
                if sub_scope is None:
                    return (sub_scope, None)
            sub_scope = self._apply_vcp_date_span(page, sub_scope, start_d, end_d)
            if sub_scope is None:
                return (sub_scope, None)
            rows = self._read_vcp_table_rows(sub_scope)
            self._vcp_window_rows[win] = rows
            self._vcp_window_truncated[win] = self._vcp_window_is_truncated(sub_scope, rows)
            completed_count = sum(
                1 for _, st in rows if "incomplete" not in st and "complete" in st
            )
            tag = (
                start_d.strftime("%m/%d")
                if start_d == end_d
                else f"{start_d.strftime('%m/%d')}..{end_d.strftime('%m/%d')}"
            )
            print(
                f"[vcp] {label_prefix} {tag}: {len(rows)} rows ({completed_count} completed)",
                flush=True,
            )

        cached_rows = self._vcp_window_rows[win]
        has_match = any(
            names_match(row_pat, patient_name)
            and "incomplete" not in row_status
            and "complete" in row_status
            for row_pat, row_status in cached_rows
        )
        if not has_match:
            return (sub_scope, None)

        if sub_scope is None or self._vcp_loaded_span != win:
            if sub_scope is None:
                sub_scope = self._navigate_to_vcp_submitted_table(page)
            if sub_scope is None:
                return (sub_scope, None)
            sub_scope = self._apply_vcp_date_span(page, sub_scope, start_d, end_d)
            if sub_scope is None:
                return (sub_scope, None)

        detail_scope = None
        row_locs = sub_scope.locator(self.selectors.vcp_submitted_row_selector)
        matching_indices: list[int] = []
        for i in range(row_locs.count()):
            r = row_locs.nth(i)
            if r.locator("td:nth-child(3)").count() == 0 or r.locator("td:nth-child(6)").count() == 0:
                continue
            row_pat = r.locator("td:nth-child(3)").inner_text().strip()
            row_status = r.locator("td:nth-child(6)").inner_text().strip().lower()
            if (
                names_match(row_pat, patient_name)
                and "incomplete" not in row_status
                and "complete" in row_status
            ):
                matching_indices.append(i)
        for idx_pos, row_idx in enumerate(matching_indices):
            r = row_locs.nth(row_idx)
            link = r.locator("td:nth-child(6) a")
            if link.count() > 0:
                link.first.click()
            else:
                r.click()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            detail_deadline = time.monotonic() + 10.0
            detail_txt = ""
            while time.monotonic() < detail_deadline:
                detail_scope = self._find_vcp_scope(self.selectors.vcp_detail_container_selector)
                if detail_scope is not None:
                    try:
                        text_now = (
                            detail_scope.locator(self.selectors.vcp_detail_container_selector)
                            .first.inner_text()
                            .lower()
                        )
                        if "loading..." not in text_now:
                            detail_txt = text_now
                            break
                    except Exception:
                        break
                time.sleep(0.25)
            if (
                ("member was not found" in detail_txt or "dependent was not found" in detail_txt)
                and idx_pos < len(matching_indices) - 1
            ):
                self._dismiss_vcp_dialogs(page)
                page.wait_for_timeout(300)
                if self._find_vcp_scope(self.selectors.vcp_submitted_table_selector) is None:
                    sub_scope = self._navigate_to_vcp_submitted_table(page)
                    if sub_scope is None:
                        break
                    sub_scope = self._apply_vcp_date_span(page, sub_scope, start_d, end_d)
                    if sub_scope is None:
                        break
                    row_locs = sub_scope.locator(self.selectors.vcp_submitted_row_selector)
                detail_scope = None
                continue
            break
        return (sub_scope, detail_scope)

    def lookup_vcp_detail(
        self, patient_name: str, dos: date, member_id: str = ""
    ) -> FilingExtractRow | None:
        page = self._vcp_page
        self._dismiss_vcp_dialogs(page)

        sub_scope = self._find_vcp_scope(self.selectors.vcp_submitted_table_selector)
        if sub_scope is None:
            if (
                _is_local_url(self.selectors.vcp_url)
                and self._find_vcp_scope(self.selectors.vcp_detail_dob_selector) is not None
            ):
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

            self._vcp_loaded_span = None
            sub_scope = self._navigate_to_vcp_submitted_table(page)

        if sub_scope is None and not self._vcp_window_rows:
            return None

        detail_scope = None
        for start_d, end_d in _compute_vcp_search_windows(dos, date.today()):
            win = (start_d, end_d)
            sub_scope, detail_scope = self._check_vcp_window_for_patient(
                page, sub_scope, start_d, end_d, patient_name
            )
            if detail_scope is not None:
                break
            if self._vcp_window_truncated.get(win) and (end_d - start_d).days > 1:
                for offset in range((end_d - start_d).days + 1):
                    d_sub = end_d - timedelta(days=offset)
                    sub_scope, detail_scope = self._check_vcp_window_for_patient(
                        page, sub_scope, d_sub, d_sub, patient_name, label_prefix="split-day"
                    )
                    if detail_scope is not None:
                        break
                if detail_scope is not None:
                    break

        if detail_scope is None:
            return None

        raw = detail_scope.evaluate(
            r"""() => {
                const headerFields = {};
                document.querySelectorAll('#benefitDetailsModel .benefit_det_container div, #benefitDetailsModel div').forEach(row => {
                    const labels = Array.from(row.querySelectorAll('label'));
                    for (let i = 0; i < labels.length - 1; i++) {
                        const k = (labels[i].innerText || '').trim().replace(/:$/, '').toLowerCase();
                        const v = (labels[i + 1].innerText || '').trim();
                        if (k && labels[i].classList.contains('bold')) {
                            headerFields[k] = v;
                        }
                    }
                });
                const pickEl = sel => {
                    const el = document.querySelector(sel);
                    return el ? (el.value || el.innerText || el.textContent || '').trim() : '';
                };
                const blocks = [];
                let curSection = '';
                let cur = null;
                const root = document.getElementById('benefitDetailsModel') || document.body;
                root.querySelectorAll('label, td, th, h1, h2, h3, h4, span, div').forEach(el => {
                    const id = (el.id || '').toLowerCase();
                    const rawTxt = (el.value || el.innerText || el.textContent || '').trim();
                    const isLeaf = el.children.length === 0;
                    if (isLeaf && rawTxt.length <= 30) {
                        if (/^contacts?\s*:?$/i.test(rawTxt)) { curSection = 'contacts'; cur = null; return; }
                        if (/^exam\s*:?$/i.test(rawTxt)) { curSection = 'exam'; cur = null; return; }
                        if (/^(frame|frames|lens|lenses|materials?)\s*:?$/i.test(rawTxt)) { curSection = 'materials'; cur = null; return; }
                    }
                    if (id === 'planid') {
                        if (rawTxt && !/^(n\/a|na|none|-)$/i.test(rawTxt)) {
                            if (!cur || cur.planId || cur.planName) {
                                cur = { section: curSection, planId: rawTxt, planName: '' };
                                blocks.push(cur);
                            } else {
                                cur.planId = rawTxt;
                            }
                        }
                    } else if (id === 'providerplanid') {
                        if (rawTxt && !/^(n\/a|na|none|-)$/i.test(rawTxt)) {
                            if (!cur) {
                                cur = { section: curSection, planId: rawTxt, planName: '' };
                                blocks.push(cur);
                            } else if (!cur.planId) {
                                cur.planId = rawTxt;
                            }
                        }
                    } else if (id === 'planname') {
                        if (rawTxt && !/^\d+$/.test(rawTxt) && !/^(n\/a|na|none|-)$/i.test(rawTxt)) {
                            if (!cur || cur.planName) {
                                cur = { section: curSection, planId: '', planName: rawTxt };
                                blocks.push(cur);
                            } else {
                                cur.planName = rawTxt;
                            }
                        }
                    }
                });
                const modelEl = document.getElementById('benefitDetailsModel');
                const fullText = modelEl ? (modelEl.innerText || '') : (document.body ? document.body.innerText : '');
                return {
                    headerFields,
                    planBlocks: blocks,
                    planName: pickEl('#planName'),
                    planId: pickEl('#planId') || pickEl('#providerPlanID'),
                    memberVal: pickEl('#memberValue'),
                    eligText: pickEl('#eligibility'),
                    fullText
                };
            }"""
        )
        hdr = raw.get("headerFields") or {}
        full_txt = raw.get("fullText") or ""
        dob_str = hdr.get("date of birth") or hdr.get("patient date of birth") or ""
        if not dob_str:
            m_dob = re.search(r"Date\s+of\s+Birth\s*:\s*([0-9/-]+)", full_txt, re.IGNORECASE)
            dob_str = m_dob.group(1).strip() if m_dob else ""
        plan_blocks = [
            b
            for b in (raw.get("planBlocks") or [])
            if (b.get("planName") or "").strip() or (b.get("planId") or "").strip()
        ]
        chosen_block: dict[str, str] | None = None
        def _is_non_exam_plan(pname: str) -> bool:
            if re.search(r"\b(frames?|lens(?:es)?)\b", pname, re.IGNORECASE):
                return True
            if "vsp" in pname.lower() and re.search(r"\bcontacts?\b", pname, re.IGNORECASE):
                return True
            return False

        for pred in (
            lambda b: b.get("section") == "exam"
            and bool((b.get("planName") or "").strip())
            and not _is_non_exam_plan(b.get("planName") or ""),
            lambda b: bool(re.search(r"\bexam\b", b.get("planName") or "", re.IGNORECASE))
            and not _is_non_exam_plan(b.get("planName") or ""),
            lambda b: bool((b.get("planName") or "").strip())
            and not _is_non_exam_plan(b.get("planName") or ""),
            lambda b: True,
        ):
            chosen_block = next((b for b in plan_blocks if pred(b)), None)
            if chosen_block is not None:
                break
        plan_name = (
            (chosen_block.get("planName") or "").strip()
            if chosen_block is not None
            else ""
        )
        plan_id = (
            (chosen_block.get("planId") or "").strip()
            if chosen_block is not None
            else ""
        )
        if not plan_name or not plan_id:
            m_exam_sec = re.search(
                r"Exam\s*:[\s\S]*?Plan\s+Id\s*:\s*([A-Za-z0-9-]+)[\s\S]*?Plan\s+Name\s*:\s*([^\r\n]+)",
                full_txt,
                re.IGNORECASE,
            )
            if m_exam_sec:
                if not plan_id:
                    plan_id = m_exam_sec.group(1).strip()
                if not plan_name:
                    plan_name = m_exam_sec.group(2).strip()
        if not plan_name:
            plan_name = raw.get("planName") or hdr.get("plan name") or ""
        if not plan_id:
            plan_id = raw.get("planId") or hdr.get("plan id") or hdr.get("independent plan id") or ""
        if not plan_id:
            m_pid = re.search(r"Plan\s+Id\s*:\s*([A-Za-z0-9-]+)", full_txt, re.IGNORECASE)
            plan_id = m_pid.group(1).strip() if m_pid else ""
        auth = hdr.get("authorization id") or ""
        if not auth:
            m_auth = re.search(r"Authorization\s*ID\s*:\s*([A-Za-z0-9-]+)", full_txt, re.IGNORECASE)
            auth = m_auth.group(1).strip() if m_auth else ""
        def _clean_vcp_val(val: str) -> str:
            s = (val or "").strip()
            return "" if s.lower() in ("n/a", "na", "none", "-") else s
        mem = (
            _clean_vcp_val(raw.get("memberVal") or "")
            or _clean_vcp_val(hdr.get("insurance id") or "")
            or _clean_vcp_val(hdr.get("member id") or "")
            or _clean_vcp_val(member_id)
        )
        sub_name = hdr.get("subscriber") or ""
        elig_text = (raw.get("eligText") or full_txt).lower()
        result = FilingExtractRow(
            patient_name=patient_name,
            dos=dos,
            plan_name=plan_name.strip(),
            plan_id=plan_id.strip(),
            carrier=plan_name.strip(),
            member_id=mem.strip(),
            auth=auth.strip(),
            dob=parse_flexible_date(dob_str),
            dob_source="vcp",
            subscriber_name=sub_name.strip(),
            is_dependent=bool(sub_name.strip() and not names_match(sub_name, patient_name)),
            vcp_eligible=(
                "not eligible" not in elig_text
                and "ineligible" not in elig_text
                and "member was not found" not in full_txt.lower()
                and "dependent was not found" not in full_txt.lower()
            ),
        )
        self._dismiss_vcp_dialogs(page)
        if self._find_vcp_scope(self.selectors.vcp_submitted_table_selector) is None:
            self._vcp_loaded_span = None
        return result

    def lookup_assignment_group_search(self, plan_name: str) -> dict[str, Any]:
        page = self._eyemed_page
        page.goto(self.selectors.eyemed_assignment_group_search_url, wait_until="domcontentloaded")
        self._select_placeholder_if_needed(page, self.selectors.eyemed_group_provider_select, "Nguyen")
        self._select_placeholder_if_needed(page, self.selectors.eyemed_group_location_select, "Coleman")
        page.locator(self.selectors.eyemed_group_search_input).fill(plan_name)
        page.locator(self.selectors.eyemed_group_search_submit).click()

        tbl = page.locator(self.selectors.eyemed_group_results_table)
        if tbl.count() > 0:
            rows = tbl.first.evaluate(
                """(t) => Array.from(t.querySelectorAll('tbody tr')).map(tr => ({
                    cells: Array.from(tr.children).map(td => (td.innerText || '').trim()),
                    text: (tr.innerText || '').trim(),
                    planId: tr.getAttribute('data-plan-id') || ''
                }))"""
            )
            if rows:
                first = rows[0]
                cells = first["cells"]
                # Columns: Group Name | Group Alias | Group ID | Group Type | Carrier
                plan_id = first["planId"] or (cells[2] if len(cells) >= 3 else "")
                return {"resolved": True, "plan_id": plan_id.strip(), "details": first["text"], "rows": rows}

        res = page.locator(self.selectors.eyemed_group_search_result)
        if res.count() == 0:
            return {"resolved": False}
        text = res.first.inner_text().strip()
        plan_id = (res.first.get_attribute("data-plan-id") or "").strip()
        return {"resolved": bool(text), "plan_id": plan_id, "details": text}

    _EYEMED_SERVER_ERROR_PHRASES = (
        "transformation service is failed",
        "update uc charges is failed",
        "an error occurred while processing your request",
    )

    def _check_eyemed_wizard_errors(
        self, page: Any, step_name: str, group_id: str
    ) -> None:
        s = self.selectors
        err_text = ""
        err = page.locator(s.eyemed_form_error_banner)
        if err.count() > 0 and err.first.is_visible():
            err_text = err.first.inner_text().strip()
        body_text = ""
        if not err_text:
            body_text = page.locator("body").inner_text()
            body_lower = body_text.lower()
            for phrase in self._EYEMED_SERVER_ERROR_PHRASES:
                if phrase in body_lower:
                    for line in body_text.splitlines():
                        if phrase in line.lower():
                            err_text = line.strip()
                            break
                    if not err_text:
                        err_text = phrase
                    break
        if err_text:
            ref_el = page.locator(s.eyemed_form_confirmation_ref)
            ref_num = ref_el.first.inner_text().strip() if ref_el.count() > 0 else ""
            if not ref_num:
                if not body_text:
                    body_text = page.locator("body").inner_text()
                m_ref = re.search(
                    r"Ref(?:erence)?\s*(?:#|Number|ID)\s*[:#]?\s*([A-Za-z0-9-]+)",
                    body_text,
                    re.IGNORECASE,
                )
                ref_num = m_ref.group(1).strip() if m_ref else ""
            raise ClaimSubmissionError(
                err_text,
                step_name=step_name,
                ref_number=ref_num,
                group_id=group_id,
            )

    @staticmethod
    def _verify_review_pos_total(page: Any, expected: Decimal, group_id: str) -> None:
        body_low = (page.locator("body").inner_text() or "").lower()
        if "service not covered" in body_low:
            raise ClaimSubmissionError(
                "Review shows Service not covered by plan",
                step_name="Review",
                ref_number="",
                group_id=group_id,
            )
        raw_rows = page.evaluate(
            r"""() => Array.from(document.querySelectorAll('table tr'))
                .filter(tr => !tr.querySelector('table'))
                .map(tr => Array.from(tr.querySelectorAll('th, td'))
                    .map(c => (c.innerText || '').trim().replace(/\s+/g, ' ')))
                .filter(cells => cells.length > 0 && /^total\b/i.test(cells[0]))
                .map(cells => cells
                    .flatMap(c => (c.match(/\$\s*[\d,]+(?:\.\d{2})?/g) || [])))"""
        )
        parsed_candidates: list[list[Decimal]] = []
        for row_tokens in raw_rows or []:
            amts: list[Decimal] = []
            for tok in row_tokens:
                cleaned = tok.replace("$", "").replace(",", "").strip()
                if cleaned:
                    amts.append(Decimal(cleaned))
            if amts:
                parsed_candidates.append(amts)
                sum_ok = (
                    (len(amts) == 4 and amts[0] == expected and sum(amts[1:]) == expected)
                    or (len(amts) == 3 and sum(amts) == expected)
                )
                if sum_ok:
                    if amts[-2] > Decimal("0.00") and amts[-1] < expected:
                        return
                    got = [str(a) for a in amts]
                    raise ClaimSubmissionError(
                        f"Review POS rejected (expected insurance > $0 and member < ${expected:.2f}, got {got})",
                        step_name="Review",
                        ref_number="",
                        group_id=group_id,
                    )
        got = [str(a) for a in (parsed_candidates[-1] if parsed_candidates else [])]
        raise ClaimSubmissionError(
            f"Review POS total mismatch (expected ${expected:.2f}, got {got})",
            step_name="Review",
            ref_number="",
            group_id=group_id,
        )

    @staticmethod
    def _click_first_visible(page: Any, selector: str) -> bool:
        loc = page.locator(selector)
        for i in range(loc.count()):
            cand = loc.nth(i)
            if cand.is_visible():
                cand.click()
                return True
        return False

    @staticmethod
    def _settle_if_live(page: Any, delay_ms: int = 800) -> None:
        if _is_local_url(page.url or ""):
            return
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(delay_ms)

    def submit_assignment_claim(self, payload: dict[str, Any]) -> EyeMedClaimRecord:
        self._guard_not_dry_run("submit_assignment_claim")
        self._eyemed_assignment_active_cache = None
        page = self._eyemed_page
        s = self.selectors

        form_loc = page.locator("#facetsGroupAssignmentClaimModel, #patient-name")
        form_already_visible = any(
            form_loc.nth(i).is_visible() for i in range(form_loc.count())
        )
        if not form_already_visible:
            is_live = not _is_local_url(page.url or "")
            if is_live:
                page.goto(s.eyemed_assignment_group_search_url, wait_until="domcontentloaded")
                self._settle_if_live(page)
            else:
                nav = page.locator(s.eyemed_assignment_file_nav)
                if nav.count() > 0:
                    nav.first.click()
            # Live Assignment Groups flow: search plan -> select row -> click Create Assignment Claim
            if page.locator(s.eyemed_group_search_input).count() > 0:
                self._select_placeholder_if_needed(page, s.eyemed_group_tax_input, "")
                if is_live:
                    page.wait_for_timeout(700)
                self._select_placeholder_if_needed(page, s.eyemed_group_provider_select, "Nguyen, David")
                if is_live:
                    page.wait_for_timeout(1000)
                self._select_placeholder_if_needed(page, s.eyemed_group_location_select, "Coleman")
                self._set_field_value(page, s.eyemed_group_dos_input, payload["dos"].strftime("%m/%d/%Y"))

                plan_txt = str(payload.get("plan_name", "") or "").strip()
                carrier_txt = str(payload.get("carrier", "") or "").strip()
                combined_low = f"{carrier_txt} {plan_txt}".lower()
                raw_candidates: list[str] = []
                if "vsp" in combined_low:
                    raw_candidates.extend(["VSP EXAM", plan_txt, "VSP"])
                elif "spectera" in combined_low:
                    raw_candidates.extend([plan_txt, "SPECTERA"])
                elif "davis" in combined_low:
                    raw_candidates.extend([plan_txt, "DAVIS"])
                elif "superior" in combined_low:
                    raw_candidates.extend([plan_txt, "SUPERIOR"])
                elif "metlife" in combined_low:
                    raw_candidates.extend([plan_txt, "METLIFE"])
                elif "fep" in combined_low:
                    raw_candidates.extend([plan_txt, "FEP"])
                else:
                    first_tok = plan_txt.split()[0] if plan_txt.split() else ""
                    raw_candidates.extend([plan_txt, first_tok])
                search_candidates: list[str] = []
                for cand in raw_candidates:
                    if cand and cand not in search_candidates:
                        search_candidates.append(cand)
                if not search_candidates:
                    search_candidates = [""]

                matched_group = False
                for term in search_candidates:
                    self._set_field_value(page, s.eyemed_group_search_input, term)
                    carrier_in = page.locator("#carrierName")
                    if carrier_in.count() > 0 and carrier_in.first.is_visible():
                        carrier_in.first.fill("")
                    if page.locator(s.eyemed_group_search_submit).count() > 0:
                        page.locator(s.eyemed_group_search_submit).first.click()
                        self._settle_if_live(page)
                    tbl = page.locator(s.eyemed_group_results_table)
                    if tbl.count() == 0 or tbl.locator("tbody tr").count() == 0:
                        continue
                    flt = page.locator("#facetsGroupResults_filter input")
                    if flt.count() > 0 and flt.first.is_visible():
                        flt.first.fill(str(payload["group_id"]))
                        if is_live:
                            page.wait_for_timeout(400)
                    target_row = tbl.locator(f"tbody tr:has-text('{payload['group_id']}')")
                    if target_row.count() == 0 and not is_live:
                        target_row = tbl.locator("tbody tr")
                    if target_row.count() > 0:
                        radio = target_row.first.locator("input[type='radio']")
                        link = target_row.first.locator("a")
                        if radio.count() > 0:
                            radio.first.click()
                        elif link.count() > 0:
                            link.first.click()
                        else:
                            target_row.first.click()
                        self._settle_if_live(page)
                        matched_group = True
                        break
                if is_live and not matched_group:
                    raise ClaimSubmissionError(
                        f"Group ID {payload['group_id']} not found in EyeMed Assignment Groups",
                        step_name="Assignment Group Search",
                        group_id=str(payload["group_id"]),
                    )
                if is_live:
                    page.wait_for_selector(s.eyemed_create_assignment_claim_btn, timeout=10_000)
                create_btn = page.locator(s.eyemed_create_assignment_claim_btn)
                if create_btn.count() > 0 and create_btn.first.is_visible():
                    create_btn.first.click()
                    if is_live:
                        page.wait_for_selector("#facetsGroupAssignmentClaimModel", timeout=10_000)
                    self._settle_if_live(page)

        self._set_field_value(page, s.eyemed_form_provider_name, payload["provider_name"])
        self._set_field_value(page, s.eyemed_form_provider_address, payload["provider_address"])

        if page.locator(s.eyemed_form_patient_last_name).count() > 0:
            p_first, p_last = self._split_full_name(payload["patient_name"])
            self._set_field_value(page, s.eyemed_form_patient_name, p_first)
            self._set_field_value(page, s.eyemed_form_patient_last_name, p_last)
        else:
            self._set_field_value(page, s.eyemed_form_patient_name, payload["patient_name"])

        self._set_field_value(page, s.eyemed_form_patient_address, "533 Coleman Ave")
        self._set_field_value(page, s.eyemed_form_patient_city, "San Jose")
        self._set_field_value(page, s.eyemed_form_patient_state, "CA")
        self._set_field_value(page, s.eyemed_form_patient_zip, "95110")

        dob_str = payload["dob"].strftime("%m/%d/%Y")
        self._set_field_value(page, s.eyemed_form_dob, dob_str)
        self._set_field_value(page, s.eyemed_form_dos, payload["dos"].strftime("%m/%d/%Y"))
        self._set_field_value(page, s.eyemed_form_member_id, payload["member_id"])
        self._set_field_value(page, s.eyemed_form_group_id, payload["group_id"])
        self._set_field_value(page, s.eyemed_form_exam_eligible, True)
        self._set_field_value(page, s.eyemed_form_exam_filing, True)
        self._set_field_value(page, s.eyemed_form_exam_code, payload["exam_code"])
        self._set_field_value(page, s.eyemed_form_diagnosis, payload["diagnosis"])
        self._set_field_value(page, s.eyemed_form_gender, payload["gender"])
        self._set_field_value(page, s.eyemed_form_relation, payload["relation"])

        is_live_after = not _is_local_url(page.url or "")
        if payload["relation"].strip().lower() == "self":
            rel_cb = page.locator(s.eyemed_form_patient_relation_check)
            if rel_cb.count() > 0 and rel_cb.first.is_visible() and rel_cb.first.is_enabled():
                rel_cb.first.check()
                if is_live_after:
                    page.wait_for_timeout(300)
            ins_first_loc = page.locator(s.eyemed_form_subscriber)
            ins_empty = True
            if ins_first_loc.count() > 0 and ins_first_loc.first.is_visible():
                try:
                    ins_empty = not ins_first_loc.first.input_value().strip()
                except Exception:
                    ins_empty = True
            if ins_empty:
                p_first, p_last = self._split_full_name(payload["patient_name"])
                if page.locator(s.eyemed_form_subscriber_last_name).count() > 0:
                    self._set_field_value(page, s.eyemed_form_subscriber, p_first)
                    self._set_field_value(page, s.eyemed_form_subscriber_last_name, p_last)
                self._set_field_value(page, s.eyemed_form_insured_address, "533 Coleman Ave")
                self._set_field_value(page, s.eyemed_form_insured_city, "San Jose")
                self._set_field_value(page, s.eyemed_form_insured_state, "CA")
                self._set_field_value(page, s.eyemed_form_insured_zip, "95110")
                self._set_field_value(page, s.eyemed_form_insured_dob, dob_str)
                self._set_field_value(page, s.eyemed_form_insured_gender, payload["gender"])
        else:
            if payload.get("subscriber_name"):
                if page.locator(s.eyemed_form_subscriber_last_name).count() > 0:
                    s_first, s_last = self._split_full_name(payload["subscriber_name"])
                    self._set_field_value(page, s.eyemed_form_subscriber, s_first)
                    self._set_field_value(page, s.eyemed_form_subscriber_last_name, s_last)
                else:
                    self._set_field_value(page, s.eyemed_form_subscriber, payload["subscriber_name"])
            self._set_field_value(page, s.eyemed_form_insured_address, "533 Coleman Ave")
            self._set_field_value(page, s.eyemed_form_insured_city, "San Jose")
            self._set_field_value(page, s.eyemed_form_insured_state, "CA")
            self._set_field_value(page, s.eyemed_form_insured_zip, "95110")
            self._set_field_value(page, s.eyemed_form_insured_dob, dob_str)
            self._set_field_value(page, s.eyemed_form_insured_gender, payload["gender"])

        self._set_field_value(page, s.eyemed_form_auth, payload["auth"])
        self._set_field_value(page, s.eyemed_form_usual_charge, str(payload["usual_charge"]))
        page.locator(s.eyemed_form_submit_btn).first.click()
        self._settle_if_live(page)
        self._check_eyemed_wizard_errors(page, "Post-CreateClaim", payload["group_id"])

        if (
            page.locator(s.eyemed_step2_exam_type).count() > 0
            and page.locator(s.eyemed_step2_exam_type).first.is_visible()
        ):
            self._set_field_value(page, s.eyemed_step2_exam_type, payload["exam_code"])
            self._set_field_value(page, s.eyemed_step2_diagnosis, payload["diagnosis"])
            self._set_field_value(page, s.eyemed_step2_disease_reporting, "false")
            if self._click_first_visible(page, s.eyemed_step2_next_btn):
                self._settle_if_live(page, delay_ms=1200)
            self._check_eyemed_wizard_errors(page, "Step 2 Exam/Diagnosis", payload["group_id"])

        if (
            page.locator(s.eyemed_step3_usual_charge).count() > 0
            and page.locator(s.eyemed_step3_usual_charge).first.is_visible()
        ):
            uc_amt = payload["usual_charge"]
            uc_str = str(int(uc_amt)) if uc_amt == int(uc_amt) else f"{uc_amt:.2f}"
            self._set_field_value(page, s.eyemed_step3_usual_charge, uc_str)
            if self._click_first_visible(page, s.eyemed_step3_next_btn):
                self._settle_if_live(page, delay_ms=1200)

        self._check_eyemed_wizard_errors(page, "Usual Charges", payload["group_id"])

        if (
            page.locator(s.eyemed_step4_submit_btn).count() > 0
            and page.locator(s.eyemed_step4_submit_btn).first.is_visible()
        ):
            self._verify_review_pos_total(
                page, Decimal(str(payload["usual_charge"])), payload["group_id"]
            )
            self._click_first_visible(page, s.eyemed_step4_submit_btn)
            self._settle_if_live(page, delay_ms=1500)
            self._check_eyemed_wizard_errors(page, "Submit Claim", payload["group_id"])

        claim_num = (
            page.locator(s.eyemed_form_confirmation_claim).first.inner_text().strip()
            if page.locator(s.eyemed_form_confirmation_claim).count() > 0
            else ""
        )
        ref_num = (
            page.locator(s.eyemed_form_confirmation_ref).first.inner_text().strip()
            if page.locator(s.eyemed_form_confirmation_ref).count() > 0
            else ""
        )
        if not claim_num or not ref_num:
            body_txt = page.locator("body").inner_text()
            if not claim_num:
                m_c = re.search(r"Claim\s*(?:#|Number|ID)\s*[:#]?\s*([A-Za-z0-9-]+)", body_txt, re.IGNORECASE)
                claim_num = m_c.group(1).strip() if m_c else ""
            if not claim_num:
                m_c2 = re.search(r"\b(2001\d{6,12})\b", body_txt)
                claim_num = m_c2.group(1).strip() if m_c2 else ""
            if not ref_num:
                m_r = re.search(r"Ref(?:erence)?\s*(?:#|Number|ID)\s*[:#]?\s*([A-Za-z0-9-]+)", body_txt, re.IGNORECASE)
                ref_num = m_r.group(1).strip() if m_r else ""
            if not ref_num:
                m_r2 = re.search(r"\b(9001\d{6,12})\b", body_txt)
                ref_num = m_r2.group(1).strip() if m_r2 else ""
        if not claim_num and not _is_local_url(page.url or ""):
            try:
                diag = page.evaluate(
                    r"""() => ({
                        url: location.href,
                        title: document.title,
                        errors: Array.from(document.querySelectorAll('.error, .alert, [class*="err" i], [id*="err" i]'))
                            .filter(e => e.offsetWidth || e.offsetHeight)
                            .map(e => (e.innerText || '').trim().slice(0, 120))
                            .filter(Boolean).slice(0, 5),
                        controls: Array.from(document.querySelectorAll('input, button, select'))
                            .filter(el => el.offsetWidth || el.offsetHeight)
                            .map(el => ({
                                tag: el.tagName,
                                type: el.type || '',
                                id: el.id || '',
                                name: el.name || '',
                                label: (el.tagName === 'BUTTON' || el.type === 'submit' || el.type === 'button')
                                    ? (el.value || el.innerText || '').trim().slice(0, 40) : '',
                                opts: el.tagName === 'SELECT'
                                    ? Array.from(el.options).slice(0, 8).map(o => ({v: o.value, t: o.text.trim().slice(0, 30)})) : undefined
                            }))
                            .slice(0, 40),
                        money_rows: Array.from(document.querySelectorAll('table tr'))
                            .filter(tr => /\$/.test(tr.innerText || ''))
                            .slice(0, 15)
                            .map(tr => Array.from(tr.querySelectorAll('th, td'))
                                .map(c => (c.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 50))
                                .filter(t => t && (/\$/.test(t) || /^(exam|92004|92014|total|insur|member|write|allow|copay|charge|usual|plan|billed|paid|benefit|service|description|amount|discount|patient\s+resp|provider)/i.test(t)))
                            )
                            .filter(r => r.length > 0)
                    })"""
                )
                print(f"[submit-diag] no claim_num after submit: {diag}", flush=True)
            except Exception:
                pass
            raise ClaimSubmissionError(
                "Post-createClaim wizard step reached (no confirmation claim number yet)",
                step_name="Post-CreateClaim",
                ref_number=ref_num,
                group_id=payload["group_id"],
            )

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

    def void_eyemed_claim(
        self,
        claim_number: str,
        *,
        patient_name: str = "",
        dos: date | None = None,
    ) -> bool:
        self._guard_not_dry_run("void_eyemed_claim")
        self._eyemed_assignment_active_cache = None
        page = self._eyemed_page
        is_live = not _is_local_url(self.selectors.eyemed_claim_search_url)
        if is_live:
            self._search_eyemed_assignment_tab(
                status_value="Pending Payment",
                patient_name=patient_name,
                dos=dos,
            )
            flt = page.locator(self.selectors.eyemed_claim_number_filter_selector)
            if flt.count() > 0 and flt.first.is_visible():
                flt.first.fill(claim_number)
                page.wait_for_timeout(400)
            lnk = page.locator(
                f"{self.selectors.eyemed_results_table_selector} tbody a:has-text('{claim_number}')"
            )
            if lnk.count() == 0:
                return False
            lnk.first.click()
            self._settle_if_live(page, delay_ms=1200)
        else:
            page.goto(self.selectors.eyemed_claim_search_url, wait_until="domcontentloaded")

        btn = page.locator(f"{self.selectors.eyemed_void_claim_btn}[data-claim='{claim_number}']")
        if btn.count() == 0:
            btn = page.locator(self.selectors.eyemed_void_claim_btn)
        if btn.count() == 0:
            return False

        def _is_voided() -> bool:
            status_el = page.locator(self.selectors.eyemed_void_status_text)
            if status_el.count() > 0 and "void" in status_el.first.inner_text().lower():
                return True
            try:
                body_txt = page.locator("body").inner_text()
            except Exception:
                body_txt = ""
            body_low = body_txt.lower()
            if "successfully voided" in body_low or "has been voided" in body_low:
                return True
            return bool(re.search(r"Claim\s+Status\s*:\s*Void", body_txt, re.IGNORECASE))

        def _accept_dialog(dialog: Any) -> None:
            try:
                dialog.accept()
            except Exception:
                pass

        page.once("dialog", _accept_dialog)
        try:
            btn.first.click()
            self._settle_if_live(page, delay_ms=1500)
        finally:
            try:
                page.remove_listener("dialog", _accept_dialog)
            except Exception:
                pass

        if _is_voided():
            return True

        reason_loc = page.locator(self.selectors.eyemed_void_reason_select)
        if reason_loc.count() > 0 and reason_loc.first.is_visible():
            self._set_field_value(page, self.selectors.eyemed_void_reason_select, "na5")
        ack_loc = page.locator(self.selectors.eyemed_void_ack_checkbox)
        if ack_loc.count() > 0 and ack_loc.first.is_visible():
            if not ack_loc.first.is_checked():
                ack_loc.first.check()
        page.wait_for_timeout(300)

        confirm_sel = (
            f"{self.selectors.eyemed_void_confirm_btn}, "
            "input[type='submit'][name*='confirm' i], "
            "input[type='submit'][value*='Confirm' i], "
            "input[type='submit'][value*='Yes' i], "
            "button:has-text('Confirm'), "
            "button:has-text('Yes')"
        )
        confirm_locs = page.locator(confirm_sel)
        clicked_confirm = False
        for i in range(confirm_locs.count()):
            cand = confirm_locs.nth(i)
            if cand.is_visible() and cand.is_enabled():
                cand.click()
                clicked_confirm = True
                break
        if clicked_confirm:
            self._settle_if_live(page, delay_ms=1500)
            if _is_voided():
                return True

        if is_live:
            try:
                diag = page.evaluate(
                    r"""() => ({
                        url: location.href,
                        controls: Array.from(document.querySelectorAll('input, button, select, textarea, a.btn'))
                            .filter(el => el.offsetWidth || el.offsetHeight)
                            .map(el => ({
                                tag: el.tagName, type: el.type || '', id: el.id || '', name: el.name || '',
                                val: (el.value || el.innerText || '').trim().slice(0, 40)
                            }))
                            .slice(0, 30)
                    })"""
                )
                print(f"[void-diag] not voided after click: {diag}", flush=True)
            except Exception:
                pass
        return False

    def export_rev_csv(self, kind: str, download_dir: Path) -> Path:
        """Export Pending or Authorized insurance CSV from RevolutionEHR Accounting > Invoices (§1.3)."""
        page = self._rev_page
        s = self.selectors
        download_dir.mkdir(parents=True, exist_ok=True)
        cur_url = page.url or ""
        if "revolutionehr.com" in cur_url and s.rev_invoices_dashboard_hash not in cur_url:
            base = cur_url.split("#", 1)[0]
            page.goto(f"{base}{s.rev_invoices_dashboard_hash}", wait_until="domcontentloaded")
            page.wait_for_timeout(500)
        status_btn_sel = s.rev_status_pending_btn if kind.lower() == "pending" else s.rev_status_authorized_btn
        status_btn = page.locator(status_btn_sel)
        if status_btn.count() > 0 and status_btn.first.is_visible():
            status_btn.first.click()
            page.wait_for_timeout(300)
        payer_type_loc = page.locator(s.rev_payer_type_input)
        if payer_type_loc.count() > 0 and payer_type_loc.first.is_visible():
            payer_type_loc.first.click()
            ins_opt = page.locator("ul.e-list-parent li:text-is('Insurance'), li:text-is('Insurance'), [role='option']:text-is('Insurance')")
            try:
                ins_opt.first.wait_for(state="visible", timeout=3000)
                ins_opt.first.click()
                page.wait_for_timeout(200)
            except Exception:
                pass
        search_btn = page.locator(s.rev_search_submit_btn)
        if search_btn.count() > 0 and search_btn.first.is_visible():
            search_btn.first.click()
            page.wait_for_timeout(1000)
        with page.expect_download(timeout=30_000) as dl_info:
            export_el = page.locator(s.rev_export_menu_item)
            export_el.first.click()
        download = dl_info.value
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = download_dir / f"rev_{kind.lower()}_{ts}.csv"
        download.save_as(str(dest))
        return dest

    def fetch_rev_invoice_details(self, invoice: RevInvoice) -> dict[str, Any]:
        """Read missing CPT/exam code, gender, write-off, or secondary insurance from Rev invoice page."""
        page = self._rev_page
        url_now = (page.url or "") if page is not None else ""
        is_rev = "revolutionehr.com" in url_now
        is_local = _is_local_url(url_now) if url_now else False
        if page is None or (not is_rev and not is_local):
            return {}
        if is_rev and invoice.invoice_number:
            base = url_now.split("#", 1)[0]
            page.goto(
                f"{base}#/accounting/invoices/invoice/{invoice.invoice_number}",
                wait_until="domcontentloaded",
            )
        start = time.monotonic()
        time.sleep(0.75)
        txt = ""
        cpt_pat = re.compile(r"\b(92\d{3}|99\d{3}|76514|S062[01]|S05\d{2}|V2\d{3})\b", re.IGNORECASE)
        line_code_pat = re.compile(r"(?m)^\s*\d{2}/\d{2}/\d{4}\s+([A-Za-z0-9]{3,10})\b")
        while True:
            try:
                txt = page.locator("body").inner_text()
            except Exception:
                txt = ""
            if cpt_pat.search(txt) or line_code_pat.search(txt):
                break
            elapsed = time.monotonic() - start
            if invoice.invoice_number and invoice.invoice_number in txt and elapsed >= 2.0:
                break
            if elapsed >= 6.0:
                break
            time.sleep(0.25)
        exam_code = ""
        other_codes: list[str] = []
        for m in cpt_pat.finditer(txt):
            code = m.group(1).upper()
            if code in ("92004", "92014") and not exam_code:
                exam_code = code
            elif code != exam_code and code not in other_codes:
                other_codes.append(code)
        for m in line_code_pat.finditer(txt):
            code = m.group(1).upper()
            if code in ("92004", "92014") and not exam_code:
                exam_code = code
            elif code != exam_code and code not in other_codes:
                other_codes.append(code)
        gender = ""
        m_gen = re.search(r"\b(?:Gender|Sex)\s*[:\n]\s*(Female|Male)\b", txt, re.IGNORECASE)
        if m_gen:
            gender = m_gen.group(1).capitalize()
        has_secondary = bool(re.search(r"Secondary\s+Insurance\s*[:\n]\s*(?!None|No\b)[A-Za-z0-9]", txt, re.IGNORECASE))
        return {
            "exam_code": exam_code,
            "other_codes": other_codes,
            "gender": gender,
            "has_secondary_insurance": has_secondary,
        }

    def authorize_rev_invoice(
        self,
        invoice_number: str,
        patient_name: str,
        dos: date,
        exam_code: str = "",
    ) -> bool:
        self._guard_not_dry_run("authorize_rev_invoice")
        page = self._rev_page
        s = self.selectors
        cur_url = page.url or ""
        is_rev_live = "revolutionehr.com" in cur_url and bool(invoice_number)
        has_div_toggle = page.locator("div.btn:text-is('Authorized')").count() > 0
        if is_rev_live or has_div_toggle:
            if is_rev_live:
                target_hash = f"#/accounting/invoices/invoice/{invoice_number}"
                if target_hash not in cur_url:
                    base = cur_url.split("#", 1)[0]
                    page.goto(f"{base}{target_hash}", wait_until="domcontentloaded")
                    page.wait_for_timeout(600)
            modal_confirm_sel = (
                "div.modal button:text-is('Yes'), div.modal button:text-is('OK'), "
                "div.modal button:text-is('Confirm'), div.modal button:text-is('Authorize')"
            )
            clicked = False
            for _ in range(16):
                auth_active = page.locator(s.rev_invoice_authorized_active_selector)
                pend_active = page.locator(s.rev_invoice_pending_active_selector)
                is_auth_active = any(
                    auth_active.nth(i).is_visible() for i in range(auth_active.count())
                )
                is_pend_active = any(
                    pend_active.nth(i).is_visible() for i in range(pend_active.count())
                )
                if is_auth_active and not is_pend_active:
                    return True
                auth_btn = page.locator(s.rev_invoice_authorize_btn)
                for i in range(auth_btn.count()):
                    cand = auth_btn.nth(i)
                    if not cand.is_visible():
                        continue
                    cls_tokens = (cand.get_attribute("class") or "").lower().split()
                    if "active" in cls_tokens:
                        continue
                    cand.click()
                    clicked = True
                    page.wait_for_timeout(1500)
                    modal_btn = page.locator(modal_confirm_sel)
                    for j in range(modal_btn.count()):
                        mb = modal_btn.nth(j)
                        if mb.is_visible() and mb.is_enabled():
                            mb.click()
                            page.wait_for_timeout(1000)
                            break
                    break
                if clicked:
                    break
                page.wait_for_timeout(500)
            reload_btn = page.locator(s.rev_invoice_reload_btn)
            if reload_btn.count() > 0 and reload_btn.first.is_visible():
                reload_btn.first.click()
            else:
                page.reload(wait_until="domcontentloaded")
            for _ in range(16):
                page.wait_for_timeout(500)
                auth_active = page.locator(s.rev_invoice_authorized_active_selector)
                pend_active = page.locator(s.rev_invoice_pending_active_selector)
                is_auth_active = any(
                    auth_active.nth(i).is_visible() for i in range(auth_active.count())
                )
                is_pend_active = any(
                    pend_active.nth(i).is_visible() for i in range(pend_active.count())
                )
                if is_auth_active and not is_pend_active:
                    return True
            return False

        if page.locator(s.rev_invoice_search_input).count() > 0:
            page.locator(s.rev_invoice_search_input).first.fill(invoice_number)
        self._set_field_value(page, s.rev_invoice_status_select, "Authorized")
        if page.locator(s.rev_invoice_save_btn).count() > 0:
            page.locator(s.rev_invoice_save_btn).first.click()
        if page.locator(s.rev_invoice_reload_btn).count() > 0:
            page.locator(s.rev_invoice_reload_btn).first.click()
        status_loc = page.locator(s.rev_invoice_status_select)
        if status_loc.count() > 0:
            tag = (status_loc.first.evaluate("e => e.tagName.toLowerCase()") or "").strip()
            if tag in ("select", "input"):
                return status_loc.first.input_value().strip().lower() == "authorized"
            return "authorized" in status_loc.first.inner_text().strip().lower()
        return False

    def record_rev_payment_batch(
        self,
        payer: str,
        payment_date: date,
        items: list[tuple[RevInvoice, Decimal]],
    ) -> dict[str, tuple[bool, Decimal]]:
        """Post one combined Check payment across all invoices in a (payer, payment_date) batch (§1.5, §2.4)."""
        self._guard_not_dry_run("record_rev_payment_batch")
        page = self._rev_page
        s = self.selectors
        if not items:
            return {}

        # 1. Navigation (preserve mock DOM compatibility)
        mock_nav = page.locator("#rev-receive-payment-insurance")
        if mock_nav.count() > 0 and mock_nav.first.is_visible():
            mock_nav.first.click()
        elif "revolutionehr.com" in (page.url or ""):
            page.locator("a[data-test-id='headerParentNavigateButtonaccounting']").first.click()
            time.sleep(0.5)
            page.locator("a[data-test-id='headerChildNavigateButtonpayments']").first.click()
            ins_btn = page.locator("button[data-test-id='receivePaymentInsuranceButton']").first
            ins_btn.wait_for(state="visible", timeout=10000)
            ins_btn.click()
            page.locator("input[placeholder='Filter by Payer Name']").first.wait_for(
                state="visible", timeout=10000
            )
        elif page.locator(s.rev_receive_payment_nav).count() > 0 and page.locator(s.rev_receive_payment_nav).first.is_visible():
            page.locator(s.rev_receive_payment_nav).first.click()

        # 2. Payer selection
        live_payer_filter = page.locator("input[placeholder='Filter by Payer Name']")
        live_grid_sel = "ag-grid-angular[data-test-id='invoicePaymentGrid']"
        if (
            "revolutionehr.com" in (page.url or "")
            and live_payer_filter.count() > 0
            and live_payer_filter.first.is_visible()
        ):
            live_payer_filter.first.click()
            live_payer_filter.first.fill(payer)
            time.sleep(1.5)
            payer_row = page.locator(f".ag-row:has-text('{payer}')").first
            payer_row.wait_for(state="visible", timeout=10000)
            payer_row.click()
            page.locator(f"{live_grid_sel} .ag-row").first.wait_for(
                state="visible", timeout=10000
            )
            time.sleep(1.5)
        else:
            payer_loc = page.locator(s.rev_payment_payer_select)
            if payer_loc.count() > 0:
                tag = (payer_loc.first.evaluate("e => e.tagName.toLowerCase()") or "").strip()
                if tag == "select":
                    self._set_field_value(page, s.rev_payment_payer_select, payer)
                else:
                    payer_loc.first.fill(payer)
                    opt = page.locator(f"li:has-text('{payer}'), [role='option']:has-text('{payer}')")
                    if opt.count() > 0 and opt.first.is_visible():
                        opt.first.click()

        # 3. Invoice selection (AG-Grid virtual scroll on live Rev; direct checkboxes on mock DOM)
        if page.locator(live_grid_sel).count() > 0:
            remaining = {inv.invoice_number for inv, _amt in items}
            viewport = page.locator(f"{live_grid_sel} .ag-body-viewport").first
            seen_ids: set[str] = set()
            last_diag: dict[str, int] = {}
            if viewport.count() > 0:
                stalled_passes = 0
                for pnum in range(1, 5):
                    if not remaining:
                        break
                    before_remaining = len(remaining)
                    viewport.evaluate("el => { el.scrollTop = 0; }")
                    time.sleep(0.2)
                    pos = 0
                    for _ in range(2000):
                        viewport.evaluate(f"el => {{ el.scrollTop = {pos}; }}")
                        time.sleep(0.12)
                        states = page.evaluate(
                            """([g, ids]) => ids.map(id => {
                                const rows = Array.from(document.querySelectorAll(`${g} .ag-row[row-id='${id}']`));
                                if (!rows.length) return {id, found: false, sel: false};
                                const sel = rows.some(r => {
                                    if ((r.getAttribute('aria-selected') || '').toLowerCase() === 'true') return true;
                                    const cb = r.querySelector("input[type='checkbox']");
                                    return !!(cb && cb.checked);
                                });
                                return {id, found: true, sel};
                            })""",
                            [live_grid_sel, list(remaining)],
                        )
                        clicked_any = False
                        for state in states:
                            if not state["found"]:
                                continue
                            inv_num = state["id"]
                            seen_ids.add(inv_num)
                            if state["sel"]:
                                remaining.discard(inv_num)
                                continue
                            try:
                                wrap_loc = page.locator(
                                    f"{live_grid_sel} .ag-row[row-id='{inv_num}'] .ag-checkbox-input-wrapper"
                                )
                                cb_loc = page.locator(
                                    f"{live_grid_sel} .ag-row[row-id='{inv_num}'] input[type='checkbox']"
                                )
                                target = wrap_loc.first if wrap_loc.count() > 0 else cb_loc.first
                                target.scroll_into_view_if_needed(timeout=3000)
                                clicked_any = True
                                try:
                                    target.click(timeout=3000)
                                except Exception:
                                    try:
                                        target.click(force=True, timeout=3000)
                                    except Exception:
                                        page.evaluate(
                                            """([g, id]) => {
                                                const rows = Array.from(document.querySelectorAll(`${g} .ag-row[row-id='${id}']`));
                                                for (const r of rows) {
                                                    const cb = r.querySelector("input[type='checkbox']");
                                                    if (cb) { cb.click(); return true; }
                                                }
                                                return false;
                                            }""",
                                            [live_grid_sel, inv_num],
                                        )
                                time.sleep(0.12)
                                is_sel = page.evaluate(
                                    """([g, id]) => {
                                        const rows = Array.from(document.querySelectorAll(`${g} .ag-row[row-id='${id}']`));
                                        return rows.some(r => {
                                            if ((r.getAttribute('aria-selected') || '').toLowerCase() === 'true') return true;
                                            const cb = r.querySelector("input[type='checkbox']");
                                            return !!(cb && cb.checked);
                                        });
                                    }""",
                                    [live_grid_sel, inv_num],
                                )
                                if not is_sel:
                                    page.evaluate(
                                        """([g, id]) => {
                                            const rows = Array.from(document.querySelectorAll(`${g} .ag-row[row-id='${id}']`));
                                            for (const r of rows) {
                                                const cb = r.querySelector("input[type='checkbox']");
                                                if (cb) { cb.click(); return true; }
                                            }
                                            return false;
                                        }""",
                                        [live_grid_sel, inv_num],
                                    )
                                    time.sleep(0.12)
                                    is_sel = page.evaluate(
                                        """([g, id]) => {
                                            const rows = Array.from(document.querySelectorAll(`${g} .ag-row[row-id='${id}']`));
                                            return rows.some(r => {
                                                if ((r.getAttribute('aria-selected') || '').toLowerCase() === 'true') return true;
                                                const cb = r.querySelector("input[type='checkbox']");
                                                return !!(cb && cb.checked);
                                            });
                                        }""",
                                        [live_grid_sel, inv_num],
                                    )
                                if is_sel:
                                    remaining.discard(inv_num)
                            except Exception as exc:
                                print(
                                    f"[rev-payments-grid] retryable click error "
                                    f"pass={pnum} inv={inv_num}: {type(exc).__name__}",
                                    flush=True,
                                )
                        if clicked_any:
                            viewport.evaluate(f"el => {{ el.scrollTop = {pos}; }}")
                        if not remaining:
                            break
                        metrics = viewport.evaluate(
                            "el => ({sh: el.scrollHeight, ch: el.clientHeight})"
                        )
                        sh = int(metrics["sh"])
                        ch = int(metrics["ch"])
                        max_top = max(0, sh - ch)
                        last_diag = {"sh": sh, "ch": ch, "max_top": max_top, "last_pos": pos}
                        if pos >= max_top:
                            break
                        step = max(60, int(ch * 0.4))
                        pos = min(max_top, pos + step)
                    print(
                        f"[rev-payments-grid] payer={payer} pass={pnum} "
                        f"selected={len(items) - len(remaining)}/{len(items)} missing={len(remaining)}",
                        flush=True,
                    )
                    if len(remaining) == before_remaining:
                        stalled_passes += 1
                        if stalled_passes >= 2:
                            break
                    else:
                        stalled_passes = 0
            else:
                for inv_num in list(remaining):
                    row = page.locator(f"{live_grid_sel} .ag-row[row-id='{inv_num}']")
                    if row.count() > 0:
                        seen_ids.add(inv_num)
                        if (row.first.get_attribute("aria-selected") or "").lower() != "true":
                            row.first.locator(".ag-checkbox-input-wrapper").first.click(timeout=5000)
                            time.sleep(0.15)
                        if (row.first.get_attribute("aria-selected") or "").lower() == "true":
                            remaining.discard(inv_num)
                print(
                    f"[rev-payments-grid] payer={payer} "
                    f"selected={len(items) - len(remaining)}/{len(items)} missing={len(remaining)}"
                )

            if remaining:
                row_count = page.locator(f"{live_grid_sel} .ag-row").count()
                print(
                    f"[rev-payments-grid] diagnostic payer={payer} "
                    f"sh={last_diag.get('sh')} ch={last_diag.get('ch')} "
                    f"max_top={last_diag.get('max_top')} last_pos={last_diag.get('last_pos')} "
                    f"visible_rows={row_count} "
                    f"seen_missing={sorted(remaining & seen_ids)[:10]} "
                    f"never_seen={sorted(remaining - seen_ids)[:10]}",
                    flush=True,
                )
                raise RuntimeError(
                    f"Rev payment grid missing {len(remaining)} invoice(s): {sorted(remaining)[:10]}"
                )
        else:
            for inv, _amt in items:
                cb = page.locator(f"input[type='checkbox'][data-invoice='{inv.invoice_number}']")
                if cb.count() > 0:
                    cb.first.check()
                else:
                    row_cb = page.locator(
                        f".ag-row:has-text('{inv.invoice_number}') input[type='checkbox'], "
                        f"tr:has-text('{inv.invoice_number}') input[type='checkbox']"
                    )
                    if row_cb.count() > 0:
                        row_cb.first.check()

        # 4. Header total, payment date, payment method
        total_amount = sum((amt for _, amt in items), start=Decimal("0.00")).quantize(Decimal("0.01"))
        header_loc = page.locator(s.rev_payment_header_total)
        if header_loc.count() > 0:
            header_loc.first.fill(f"{total_amount:.2f}")
        elif page.locator(live_grid_sel).count() > 0:
            header_num = page.locator("input[type='number']").first
            header_num.fill(f"{total_amount:.2f}")
        elif page.locator(s.rev_payment_amount_input).count() > 0:
            page.locator(s.rev_payment_amount_input).first.fill(f"{total_amount:.2f}")

        if page.locator(s.rev_payment_date_input).count() > 0:
            desired_date = payment_date.strftime("%m/%d/%Y")
            if page.locator(s.rev_payment_date_input).first.input_value().strip() != desired_date:
                page.locator(s.rev_payment_date_input).first.fill(desired_date)

        method_loc = page.locator(s.rev_payment_method_select)
        if method_loc.count() > 0:
            tag = (method_loc.first.evaluate("e => e.tagName.toLowerCase()") or "").strip()
            if tag == "select":
                if method_loc.first.input_value().strip().lower() != "check":
                    method_loc.first.select_option("Check")
            else:
                if method_loc.first.input_value().strip().lower() != "check":
                    method_loc.first.fill("Check")
                    opt = page.locator("li:has-text('Check'), [role='option']:has-text('Check')")
                    if opt.count() > 0 and opt.first.is_visible():
                        opt.first.click()

        # §1.5 step 6: ALWAYS Apply Payments, NEVER Save as Pending, NEVER Submit Claims in Rev
        page.locator(s.rev_payment_apply_btn).first.click()

        # 5. Verification (mock DOM balance/status/history vs live Rev completion)
        if page.locator(s.rev_invoice_balance_after).count() > 0:
            bal_loc = page.locator(s.rev_invoice_balance_after)
            status_loc = page.locator(s.rev_invoice_status_select)
            history_loc = page.locator(s.rev_payment_history_tab)
            history_txt = history_loc.inner_text() if history_loc.count() > 0 else ""

            results: dict[str, tuple[bool, Decimal]] = {}
            for idx, (inv, _amt) in enumerate(items):
                inv_bal_loc = page.locator(f"{s.rev_invoice_balance_after}[data-invoice='{inv.invoice_number}']")
                if inv_bal_loc.count() > 0:
                    bal_text = inv_bal_loc.first.inner_text().strip()
                elif bal_loc.count() > idx:
                    bal_text = bal_loc.nth(idx).inner_text().strip()
                elif bal_loc.count() > 0:
                    bal_text = bal_loc.first.inner_text().strip()
                else:
                    bal_text = "0.00"
                balance_after = parse_currency(bal_text)
                status_text = (
                    status_loc.first.input_value().strip().lower()
                    if status_loc.count() > 0
                    else "paid"
                )
                history_ok = True if history_loc.count() == 0 else (inv.invoice_number in history_txt)
                verified = balance_after == Decimal("0.00") and status_text == "paid" and history_ok
                results[inv.invoice_number] = (verified, balance_after)
            return results

        # Live Rev: wait up to 15s for either error dialog or completion (left /payment/-1 or Apply button gone)
        deadline = time.time() + 15.0
        apply_btn = page.locator("button[data-test-id='applyPaymentsButton']")
        while time.time() < deadline:
            err_dlg = page.locator("button.http-error-dialog")
            if err_dlg.count() > 0 and err_dlg.first.is_visible():
                err_text = page.evaluate(
                    """() => {
                        const b = document.querySelector('button.http-error-dialog');
                        const p = b ? (b.closest('.e-dialog, .modal, [role="dialog"]') || b) : null;
                        return p ? (p.innerText || '').trim().slice(0, 400) : 'HTTP error dialog shown';
                    }"""
                )
                raise RuntimeError(f"Rev Apply Payments failed: {err_text}")
            if "/payment/-1" not in (page.url or "") or apply_btn.count() == 0 or not apply_btn.first.is_visible():
                return {inv.invoice_number: (True, Decimal("0.00")) for inv, _amt in items}
            time.sleep(0.5)
        raise RuntimeError(
            f"Rev Apply Payments did not complete within 15s (url={page.url!r})"
        )

    def record_rev_payment(
        self,
        invoice: RevInvoice,
        amount: Decimal,
        payment_date: date,
        payer: str = "Eyemed",
    ) -> tuple[bool, Decimal]:
        self._guard_not_dry_run("record_rev_payment")
        batch_res = self.record_rev_payment_batch(payer, payment_date, [(invoice, amount)])
        return batch_res.get(invoice.invoice_number, (False, invoice.balance_due))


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
                        try {
                            const tag = (el.tagName || '').toLowerCase();
                            let labelText = null;
                            if (el.id) {
                                try {
                                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                                    if (lbl) labelText = (lbl.innerText || lbl.textContent || '').trim().slice(0, 80);
                                } catch (e) {}
                            }
                            if (!labelText) {
                                const parentLbl = el.closest('label');
                                if (parentLbl) labelText = (parentLbl.innerText || parentLbl.textContent || '').trim().slice(0, 80);
                            }
                            const cls = typeof el.className === 'string'
                                ? el.className
                                : (el.className && typeof el.className.baseVal === 'string' ? el.className.baseVal : '');
                            const iconEl = el.querySelector('i, svg, .fa, .e-icons');
                            const iconCls = iconEl && typeof iconEl.className === 'string'
                                ? iconEl.className.trim().slice(0, 60)
                                : null;
                            const valAttr = (tag === 'button' || (tag === 'input' && (el.getAttribute('type') === 'submit' || el.getAttribute('type') === 'button')))
                                ? (el.getAttribute('value') || null)
                                : null;
                            const isSelect = tag === 'select';
                            const selectOpts = (isSelect && el.id === 'claimStatus')
                                ? Array.from(el.options || []).map(o => ({
                                    value: o.value || '',
                                    text: (o.text || '').trim()
                                }))
                                : null;
                            return {
                                tag,
                                type: el.getAttribute('type') || null,
                                id: el.id || null,
                                name: el.getAttribute('name') || null,
                                className: cls.trim().slice(0, 80) || null,
                                iconClass: iconCls || null,
                                title: el.getAttribute('title') || null,
                                value: valAttr,
                                href: el.getAttribute('href') || null,
                                placeholder: el.getAttribute('placeholder') || null,
                                ariaLabel: el.getAttribute('aria-label') || null,
                                role: el.getAttribute('role') || null,
                                dataTab: el.getAttribute('data-tab') || null,
                                ngModel: el.getAttribute('ng-model') || null,
                                ngClick: el.getAttribute('ng-click') || null,
                                dataTestid: el.getAttribute('data-testid') || null,
                                optionCount: isSelect ? (el.options ? el.options.length : 0) : null,
                                selectedIndex: isSelect ? el.selectedIndex : null,
                                options: selectOpts,
                                visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
                                label: labelText,
                                text: tag === 'form' ? null : (el.innerText || el.textContent || '').trim().slice(0, 120)
                            };
                        } catch (e) {
                            return null;
                        }
                    })
                    .filter(Boolean)""",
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
    if profile == "final-gaps":
        return [
            (
                "rev_invoices_export",
                "RevolutionEHR — Accounting > Invoices Export Controls",
                sel.rev_url,
                "Open Accounting > Invoices > Pending > Insurance and open/expose the Export button/menu (do NOT save/submit), then press ENTER...",
            ),
            (
                "rev_single_invoice_auth",
                "RevolutionEHR — Single Pending Invoice Status -> Authorized Controls",
                "",
                "Open one Pending insurance invoice and open/expose the control used to change status to Authorized (do NOT save/submit), then press ENTER...",
            ),
            (
                "eyemed_assignment_claim_search",
                "EyeMed — Assignment Claim Tab (Paid Search & Status Options)",
                sel.eyemed_url,
                "Open Claims > Assignment Claim tab and run a Paid search (capture #claimStatus options and results), then press ENTER...",
            ),
            (
                "eyemed_claim_detail_void",
                "EyeMed — Pending Assignment Claim Detail & Void Controls",
                "",
                "Open one Pending Payment assignment claim detail to expose its Void button/controls (do NOT click Void), then press ENTER...",
            ),
        ]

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
                "RevolutionEHR — Single Pending Invoice Status / Export / CPT / Authorize Controls",
                sel.rev_url,
                "Sign in to RevolutionEHR (save password in Chromium if prompted), inspect Accounting > Invoices > Actions > Export controls, then open one Pending insurance invoice (#/accounting/invoices/invoice/<id>) to capture CPT/gender/secondary fields and the Status -> Authorized controls (do NOT save or submit claims), then press ENTER...",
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
                vault_service = {
                    "eyemed": "eyemed-verifier-portal",
                    "vcp": "assignment_verifier.vcp",
                    "rev": "scripts.revolution",
                }.get(site_group)
                if vault_service and page.locator(sel.login_form_selector).count() > 0:
                    if _vault_autofill(page, vault_service):
                        print(f"[{key}] Autofilled saved login from OS vault.", flush=True)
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


def _fill_and_submit_login(page: Any, user: str, password: str) -> bool:
    """Fill visible username/password inputs and click Sign In / Log In without logging secrets."""
    pw_loc = page.locator("input[type='password']")
    pw = None
    for i in range(pw_loc.count()):
        cand = pw_loc.nth(i)
        if cand.is_visible():
            pw = cand
            break
    if pw is None:
        return False
    form = pw.locator("xpath=ancestor::form")
    scope = form.first if form.count() > 0 else page
    ui_loc = scope.locator(
        "input[name*='user' i], input[id*='user' i], input[name*='email' i], "
        "input[id*='email' i], input[type='email'], input[type='text']"
    )
    ui = None
    for i in range(ui_loc.count()):
        cand = ui_loc.nth(i)
        if cand.is_visible():
            ui = cand
            break
    if ui is None:
        return False
    btn = None
    for sel in (
        "button#next",
        "button:text-is('Sign In')",
        "button:text-is('Log In')",
        "button:text-is('Login')",
        "input[type='submit']",
        "button[type='submit']",
    ):
        cand_loc = scope.locator(sel)
        for i in range(cand_loc.count()):
            if cand_loc.nth(i).is_visible():
                btn = cand_loc.nth(i)
                break
        if btn is not None:
            break
    ui.fill(user)
    pw.fill(password)
    if btn is not None:
        btn.click()
    else:
        pw.press("Enter")
    try:
        pw.wait_for(state="hidden", timeout=35_000)
    except Exception:
        pass
    try:
        page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:
        pass
    return True


def _compute_vcp_search_windows(dos: date, today: date) -> list[tuple[date, date]]:
    """Return deduplicated 3-day VCP search buckets anchored to today (~15 days before DOS + 3 days after)."""
    days_ago = max(0, (today - dos).days)
    k = days_ago // 3

    def _bucket(idx: int) -> tuple[date, date]:
        end_d = today - timedelta(days=3 * idx)
        return (end_d - timedelta(days=3), end_d)

    candidates: list[tuple[date, date]] = [
        _bucket(k),
        _bucket(k + 1),
        _bucket(k + 2),
        _bucket(k + 3),
        _bucket(k + 4),
    ]
    if k > 0:
        candidates.append(_bucket(k - 1))
    candidates.append(_bucket(0))

    unique: list[tuple[date, date]] = []
    for win in candidates:
        if win not in unique:
            unique.append(win)
    return unique


def _load_vcp_vault_credentials() -> Any:
    """Best-effort OS-vault lookup for VCP credentials (never raises or logs secrets)."""
    try:
        root = Path(__file__).resolve().parents[2]
        assign_dir = str(root / "Assignment")
        if assign_dir not in sys.path:
            sys.path.insert(0, assign_dir)
        if sys.platform == "win32":
            from assignment_verifier.vault import WindowsCredentialVault

            return WindowsCredentialVault().load_vcp()
        from assignment_verifier.vault import MacOSKeychainVault

        return MacOSKeychainVault().load_vcp()
    except Exception:
        return None


def _vault_autofill(page: Any, service: str) -> bool:
    """Best-effort OS-vault login autofill for EyeMed, VCP, Rev, and TAB. Never raises or logs secrets."""
    try:
        import sys as _sys
        from pathlib import Path as _Path

        root = _Path(__file__).resolve().parents[2]
        if service == "eyemed-verifier-portal":
            eyemed_dir = str(root / "Eyemed")
            if eyemed_dir not in _sys.path:
                _sys.path.insert(0, eyemed_dir)
            from eyemed_verifier.vault import load_keychain_credentials

            creds = load_keychain_credentials(service=service)
            if not creds:
                return False
            return _fill_and_submit_login(page, creds[0], creds[1])

        if service == "assignment_verifier.vcp":
            creds = _load_vcp_vault_credentials()
            if creds is None:
                return False
            acted = False
            scopes = [page, *list(getattr(page, "frames", []))]
            user_sel = (
                "input[name='j_username'], input[name*='lux' i], input[id*='lux' i], "
                "input[name*='user' i], input[id*='user' i], input[type='text']:not([name*='store' i])"
            )
            pw_sel = "input[name='j_password'], input[type='password']"
            store_sel = "input[name*='store' i], input[id*='store' i], input#storeExternalID"
            submit_sel = "button[type='submit'], input[type='submit'], #loginBtn"
            pw_el = None
            for sc in scopes:
                try:
                    u_loc = sc.locator(user_sel)
                    for i in range(u_loc.count()):
                        if u_loc.nth(i).is_visible():
                            u_loc.nth(i).fill(creds.lux_id)
                            acted = True
                            break
                    if acted:
                        break
                except Exception:
                    continue
            for sc in scopes:
                try:
                    p_loc = sc.locator(pw_sel)
                    for i in range(p_loc.count()):
                        if p_loc.nth(i).is_visible():
                            pw_el = p_loc.nth(i)
                            pw_el.fill(creds.password)
                            acted = True
                            break
                    if pw_el is not None:
                        break
                except Exception:
                    continue
            sid = (getattr(creds, "store_id", "") or "").strip() or "9669"
            for sc in scopes:
                try:
                    s_loc = sc.locator(store_sel)
                    for i in range(s_loc.count()):
                        if s_loc.nth(i).is_visible():
                            s_loc.nth(i).fill(sid)
                            break
                except Exception:
                    continue
            if acted:
                clicked = False
                for sc in scopes:
                    try:
                        b_loc = sc.locator(submit_sel)
                        for i in range(b_loc.count()):
                            if b_loc.nth(i).is_visible() and b_loc.nth(i).is_enabled():
                                b_loc.nth(i).click()
                                clicked = True
                                break
                        if clicked:
                            break
                    except Exception:
                        continue
                if not clicked and pw_el is not None:
                    try:
                        pw_el.press("Enter")
                    except Exception:
                        pass
            return acted

        root_str = str(root)
        if root_str not in _sys.path:
            _sys.path.insert(0, root_str)
        from shared_creds import autofill_login

        return bool(autofill_login(page, service))
    except Exception:
        return False
