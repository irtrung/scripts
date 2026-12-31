"""Sequential EyeMed verification runner & Playwright portal backend (§1, §2, §3, §5)."""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urljoin

from .formatter import evaluate_verification
from .models import (
    ClFitBenefit,
    ContactsBenefit,
    DecliningBalance,
    ExamBenefit,
    FrameBenefit,
    PatientInput,
    PlanBenefit,
    SearchRowSummary,
    SvBenefit,
    VerificationResult,
)
from .parsers import (
    build_name_search_permutations,
    classify_tab_insurer,
    filter_matching_rows,
    is_already_verified,
    is_occupational_plan,
    parse_cle_text,
    parse_contacts_text,
    parse_date,
    parse_exam_text,
    parse_eyemed_detail_tables,
    parse_frame_text,
    parse_portal_member_name,
    parse_sv_text,
)
from .run_logger import PatientRunLogEntry, RunLogger
from .selectors import DEFAULT_LIVE_SELECTORS, PortalSelectors


class SignInFailedError(RuntimeError):
    """Raised when portal sign-in fails twice (§0, §1.2)."""


class NoActiveAssociationsError(RuntimeError):
    """Raised when 'You currently have no active associations' persists after one fresh re-login (§3.1)."""


class SessionExpiredError(RuntimeError):
    """Raised mid-batch when portal redirects to sign-in or returns an auth challenge (§1.2, §3.13)."""


class AccountLockedError(RuntimeError):
    """Raised immediately when EyeMed displays a temporary search-volume lockout banner."""


class UnconfirmedSelectorsError(RuntimeError):
    """Raised if live portal verification is attempted before [TO CONFIRM] selectors are recorded (§1.3, §5)."""


class PortalParseError(RuntimeError):
    """Raised when a patient's portal page cannot be classified with confidence (§0)."""

    def __init__(self, message: str, raw_text: str = "") -> None:
        super().__init__(message)
        self.raw_text = raw_text


class PortalBackend(Protocol):
    """Abstract interface over the EyeMed portal (implemented by Playwright and test doubles)."""

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        """Ensure signed in and open eligibility search. May raise NoActiveAssociationsError or SignInFailedError."""
        ...

    def logout_and_reset_for_relogin(self) -> None:
        """Log out cleanly before a single fresh re-sign-in (§3.1)."""
        ...

    def search_by_member_id(
        self, member_id: str, dos: date
    ) -> list[SearchRowSummary]:
        """Run Search A (member ID + DOS=today)."""
        ...

    def search_by_name_dob(
        self, first_name: str, last_name: str, dob: date, dos: date
    ) -> list[SearchRowSummary]:
        """Run Search B (first + last + DOB + DOS=today)."""
        ...

    def extract_plan_from_row(self, row: SearchRowSummary) -> PlanBenefit:
        """Open a search result row's Routine tab, extract PlanBenefit, and return to results."""
        ...

    def capture_raw_page_text(self) -> str:
        """Return current visible page text for `needs_review` logging (§0, §5)."""
        ...


def _dedupe_plans(plans: list[PlanBenefit]) -> list[PlanBenefit]:
    """Deduplicate plans across Search A and Search B while keeping Search A primary order (§3.6)."""
    seen: set[tuple[str, str]] = set()
    unique: list[PlanBenefit] = []
    for plan in plans:
        key = (plan.member_id.strip().lower(), plan.plan_name.strip().lower())
        if key not in seen:
            seen.add(key)
            unique.append(plan)
    return unique


class VerificationBatchRunner:
    """Sequential, one-patient-at-a-time EyeMed verification orchestrator (§0–§5)."""

    def __init__(
        self,
        backend: PortalBackend,
        *,
        logger: RunLogger | None = None,
        verification_date: date | None = None,
        human_delay_sec: float = 0.0,
        combine_equal_frame_cls: bool = True,
    ) -> None:
        self.backend = backend
        self.logger = logger or RunLogger()
        self.verification_date = verification_date or date.today()
        self.human_delay_sec = human_delay_sec
        self.combine_equal_frame_cls = combine_equal_frame_cls

    def _authenticate_with_single_retry(self, reason: str) -> None:
        """Sign in at most twice (§0 & §3.1). Handles intermittent 'no active associations'."""
        for attempt in (1, 2):
            try:
                auth_info = self.backend.ensure_signed_in(is_retry=(attempt > 1))
                self.logger.log_session_event(
                    "signed_in",
                    reason=reason,
                    attempt=attempt,
                    **auth_info,
                )
                return
            except AccountLockedError:
                raise
            except NoActiveAssociationsError as exc:
                self.logger.log_session_event(
                    "no_active_associations",
                    attempt=attempt,
                    detail=str(exc),
                )
                if attempt >= 2:
                    raise NoActiveAssociationsError(
                        "Portal showed 'You currently have no active associations' again after "
                        "one fresh re-sign-in (§3.1). Stopping run without further retries."
                    ) from exc
                self.backend.logout_and_reset_for_relogin()
            except Exception as exc:
                self.logger.log_session_event(
                    "sign_in_failed",
                    attempt=attempt,
                    detail=str(exc),
                )
                if attempt >= 2:
                    raise SignInFailedError(
                        f"Portal sign-in failed twice ({exc}). Stopping run (§0)."
                    ) from exc

    def run_batch(self, patients: list[PatientInput]) -> list[VerificationResult]:
        """Process patients sequentially (§0). Never re-submits completed patients on session expiry (§1.2)."""
        results: list[VerificationResult] = []
        signed_in = False
        session_reauth_used = False

        for idx, patient in enumerate(patients):
            # Pre-checks that do not touch the portal (§3.17 already verified, §0 assignment plans)
            if is_already_verified(patient) or (
                classify_tab_insurer(patient.tab_insurer) == "out_of_scope"
            ):
                t0 = time.monotonic()
                res = evaluate_verification(
                    patient,
                    [],
                    verification_date=self.verification_date,
                    combine_equal_frame_cls=self.combine_equal_frame_cls,
                )
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                self.logger.log_patient(
                    PatientRunLogEntry(
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                        patient=patient.tab_display_name,
                        searches_run=[],
                        rows_returned_count={},
                        plans_selected=[],
                        occupational_plans_ignored=[],
                        result=res,
                        elapsed_ms=elapsed_ms,
                    )
                )
                results.append(res)
                continue

            if not signed_in:
                self._authenticate_with_single_retry(reason="initial_login")
                signed_in = True

            if idx > 0 and self.human_delay_sec > 0:
                time.sleep(self.human_delay_sec)

            # Process current patient; handle PAUSE POINT 2 (mid-batch session expiry) once
            while True:
                try:
                    res = self._verify_single_patient(patient)
                    results.append(res)
                    break
                except SessionExpiredError as exc:
                    self.logger.log_session_event(
                        "session_expired_mid_batch",
                        patient_index=idx,
                        detail=str(exc),
                    )
                    if session_reauth_used:
                        raise SignInFailedError(
                            "Session expired again after mid-batch re-sign-in; stopping run (§0)."
                        ) from exc
                    session_reauth_used = True
                    self._authenticate_with_single_retry(reason="session_expiry_resume")

        return results

    def _verify_single_patient(self, patient: PatientInput) -> VerificationResult:
        t0 = time.monotonic()
        dos = self.verification_date
        searches_run: list[dict[str, Any]] = []
        rows_returned_count: dict[str, int] = {}
        collected_plans: list[PlanBenefit] = []
        pre_flags: list[str] = []
        raw_portal_text: str | None = None

        search_by_id_used: str | None = None

        try:
            # 1. Search A — Member ID (when TAB has one, §2.2)
            if patient.member_id and patient.member_id.strip():
                search_by_id_used = patient.member_id.strip()
                rows_a = self.backend.search_by_member_id(search_by_id_used, dos)
                searches_run.append(
                    {"type": "search_a_member_id", "member_id": search_by_id_used}
                )
                rows_returned_count["search_a"] = len(rows_a)

                matched_a, flags_a = filter_matching_rows(patient, rows_a)
                for f in flags_a:
                    if f not in pre_flags:
                        pre_flags.append(f)
                for row in matched_a:
                    collected_plans.append(self.backend.extract_plan_from_row(row))

            # 2. Search B — Name/DOB (MANDATORY even when Search A found an eligible plan! §2.2 & §3.6)
            rows_b_prefix = self.backend.search_by_name_dob(
                patient.first_prefix_2,
                patient.last_prefix_2,
                patient.dob,
                dos,
            )
            searches_run.append(
                {
                    "type": "search_b_prefix_2",
                    "first": patient.first_prefix_2,
                    "last": patient.last_prefix_2,
                    "dob": patient.dob_mmddyyyy,
                }
            )
            rows_returned_count["search_b_prefix_2"] = len(rows_b_prefix)

            matched_b, flags_b = filter_matching_rows(patient, rows_b_prefix)

            # §2.2 & §3.8: If 2-letter prefix search returns no matching patient rows (and not a DOB mismatch),
            # retry with FULL first and last name + DOB before concluding not found.
            if not matched_b and "dob_mismatch" not in flags_b:
                if (
                    patient.first_name.strip() != patient.first_prefix_2
                    or patient.last_name.strip() != patient.last_prefix_2
                    or len(rows_b_prefix) == 0
                ):
                    rows_b_full = self.backend.search_by_name_dob(
                        patient.first_name.strip(),
                        patient.last_name.strip(),
                        patient.dob,
                        dos,
                    )
                    searches_run.append(
                        {
                            "type": "search_b_full_name",
                            "first": patient.first_name.strip(),
                            "last": patient.last_name.strip(),
                            "dob": patient.dob_mmddyyyy,
                        }
                    )
                    rows_returned_count["search_b_full_name"] = len(rows_b_full)
                    matched_b, flags_b_full = filter_matching_rows(patient, rows_b_full)
                    flags_b = flags_b_full if matched_b or flags_b_full else flags_b

            # For multi-token names (3+ tokens), try single-token and compound permutations.
            if not matched_b and "dob_mismatch" not in flags_b:
                tried_pairs = {
                    (patient.first_prefix_2.strip().lower(), patient.last_prefix_2.strip().lower()),
                    (patient.first_name.strip().lower(), patient.last_name.strip().lower()),
                }
                for perm_idx, (cand_first, cand_last) in enumerate(
                    build_name_search_permutations(patient.first_name, patient.last_name)
                ):
                    norm_pair = (cand_first.strip().lower(), cand_last.strip().lower())
                    if norm_pair in tried_pairs:
                        continue
                    tried_pairs.add(norm_pair)
                    rows_perm = self.backend.search_by_name_dob(
                        cand_first,
                        cand_last,
                        patient.dob,
                        dos,
                    )
                    searches_run.append(
                        {
                            "type": "search_b_perm",
                            "first": cand_first,
                            "last": cand_last,
                            "dob": patient.dob_mmddyyyy,
                        }
                    )
                    rows_returned_count[f"search_b_perm_{perm_idx}"] = len(rows_perm)
                    matched_b, flags_perm = filter_matching_rows(patient, rows_perm)
                    if matched_b or "dob_mismatch" in flags_perm:
                        flags_b = flags_perm
                        break
                    if flags_perm and not flags_b:
                        flags_b = flags_perm

                # Fallback for swapped first/last names on portal (2-letter prefix first, then full).
                if not matched_b and "dob_mismatch" not in flags_b:
                    reversed_candidates = [
                        (
                            "search_b_reversed_prefix_2",
                            patient.last_prefix_2.strip(),
                            patient.first_prefix_2.strip(),
                        ),
                        (
                            "search_b_reversed_full_name",
                            patient.last_name.strip(),
                            patient.first_name.strip(),
                        ),
                    ]
                    for stype, rev_first, rev_last in reversed_candidates:
                        if not rev_first or not rev_last:
                            continue
                        norm_pair = (rev_first.lower(), rev_last.lower())
                        if norm_pair in tried_pairs:
                            continue
                        tried_pairs.add(norm_pair)
                        rows_rev = self.backend.search_by_name_dob(
                            rev_first,
                            rev_last,
                            patient.dob,
                            dos,
                        )
                        searches_run.append(
                            {
                                "type": stype,
                                "first": rev_first,
                                "last": rev_last,
                                "dob": patient.dob_mmddyyyy,
                            }
                        )
                        rows_returned_count[stype] = len(rows_rev)
                        matched_b, flags_rev = filter_matching_rows(patient, rows_rev)
                        if matched_b or "dob_mismatch" in flags_rev:
                            flags_b = flags_rev
                            break
                        if flags_rev and not flags_b:
                            flags_b = flags_rev

            # Reconcile row-level mismatch flags across Search A and Search B:
            # Notice (§3.9): if Search A had an outdated/wrong member ID belonging to someone else,
            # or returned nothing, while Search B cleanly found the patient, only keep dob_mismatch
            # if NO valid row matched!
            if matched_b:
                pre_flags = [
                    f for f in pre_flags if f not in {"last_name_mismatch", "dob_mismatch"}
                ]
            else:
                for f in flags_b:
                    if f not in pre_flags:
                        pre_flags.append(f)

            for row in matched_b:
                collected_plans.append(self.backend.extract_plan_from_row(row))

            if any(f in {"dob_mismatch", "last_name_mismatch"} for f in pre_flags) and not collected_plans:
                raw_portal_text = self.backend.capture_raw_page_text()

        except (AccountLockedError, SessionExpiredError, NoActiveAssociationsError, SignInFailedError):
            raise
        except PortalParseError as exc:
            if "unclassifiable_portal_result" not in pre_flags:
                pre_flags.append("unclassifiable_portal_result")
            raw_portal_text = exc.raw_text or self.backend.capture_raw_page_text()
        except Exception as exc:
            # §0 Stop condition: any unexpected portal error stops THAT patient with needs_review + raw text
            if "portal_error" not in pre_flags:
                pre_flags.append("portal_error")
            raw_portal_text = f"Error: {exc}\n\n{self.backend.capture_raw_page_text()}"

        deduped_plans = _dedupe_plans(collected_plans)
        occupational_ignored = [
            p.plan_name
            for p in deduped_plans
            if is_occupational_plan(p.plan_name, p.benefit_level)
        ]

        result = evaluate_verification(
            patient,
            deduped_plans,
            verification_date=dos,
            search_by_id=search_by_id_used,
            search_by_name_dob=True,
            pre_flags=pre_flags,
            raw_portal_text=raw_portal_text,
            combine_equal_frame_cls=self.combine_equal_frame_cls,
        )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        self.logger.log_patient(
            PatientRunLogEntry(
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
                patient=patient.tab_display_name,
                searches_run=searches_run,
                rows_returned_count=rows_returned_count,
                plans_selected=[
                    {"plan_name": p.plan_name, "member_id": p.member_id}
                    for p in result.plans
                ],
                occupational_plans_ignored=occupational_ignored,
                result=result,
                elapsed_ms=elapsed_ms,
            )
        )
        return result


class PlaywrightEyeMedBackend:
    """Playwright browser implementation for EyeMed provider portal (§1–§3)."""

    def __init__(
        self,
        page: Any,
        *,
        selectors: PortalSelectors = DEFAULT_LIVE_SELECTORS,
        operator_greeting: str = "Welcome",
        provider_name: str | None = None,
        credential_provider: Callable[[], tuple[str, str] | None] | None = None,
        pause_prompt_fn: Callable[[str], None] | None = None,
        settle_timeout_ms: int = 10_000,
    ) -> None:
        self.page = page
        self.selectors = selectors
        self.operator_greeting = operator_greeting
        self.provider_name = provider_name
        self.credential_provider = credential_provider
        self.pause_prompt_fn = pause_prompt_fn or self._default_terminal_pause
        self.settle_timeout_ms = settle_timeout_ms

    @staticmethod
    def _default_terminal_pause(message: str) -> None:
        print(f"\n[OPERATOR ACTION REQUIRED] {message}")
        input("Press ENTER here once sign-in / 2FA is complete and the portal greeting is visible... ")

    def _page_has_no_active_associations(self) -> bool:
        body_text = self.capture_raw_page_text()
        return self.selectors.no_active_associations_text.lower() in body_text.lower()

    def _page_shows_greeting(self) -> bool:
        body_text = self.capture_raw_page_text()
        return self.operator_greeting.lower() in body_text.lower()

    def _has_tab(self, selector: str) -> bool:
        """Presence check for a tab selector (never clicks). Ignores display:none / hidden elements."""
        if not selector:
            return False
        loc = self.page.locator(selector)
        try:
            cnt = loc.count()
        except Exception:
            return False
        if cnt <= 0:
            return False
        for i in range(cnt):
            try:
                if loc.nth(i).is_visible():
                    return True
            except Exception:
                return True
        return False

    def _any_visible(self, selector: str) -> bool:
        if not selector:
            return False
        loc = self.page.locator(selector)
        count = loc.count()
        for i in range(count):
            if loc.nth(i).is_visible():
                return True
        return False

    def _page_needs_auth(self) -> bool:
        return self._any_visible(self.selectors.login_form_selector)

    def _dismiss_cookie_banner(self) -> None:
        if self.selectors.cookie_accept_selector and self._any_visible(
            self.selectors.cookie_accept_selector
        ):
            self.page.locator(self.selectors.cookie_accept_selector).first.click()
            self._wait_for_settle()

    @staticmethod
    def _first_visible_locator(root: Any, selector: str) -> Any | None:
        loc = root.locator(selector)
        count = loc.count()
        for i in range(count):
            cand = loc.nth(i)
            if cand.is_visible():
                return cand
        return None

    def _attempt_vault_login(self, username: str, password: str) -> bool:
        """Attempt one automatic form login using runtime vault credentials (§1.2 — zero logging)."""
        pw_input = self._first_visible_locator(self.page, "input[type='password']")
        if pw_input is None:
            return False

        form_scope = pw_input.locator("xpath=ancestor::form")
        scope = form_scope.first if form_scope.count() > 0 else self.page

        user_input = self._first_visible_locator(
            scope,
            "input[name*='user' i], input[id*='user' i], input[type='email'], input[type='text']",
        )
        if user_input is None:
            return False

        submit_btn = self._first_visible_locator(
            scope,
            "input[type='submit'], button[type='submit'], button:has-text('Sign In'), button:has-text('Log In')",
        )
        user_input.fill(username)
        pw_input.fill(password)
        if submit_btn is not None:
            submit_btn.click()
        else:
            pw_input.press("Enter")

        try:
            self.page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        self._wait_for_settle()
        return True

    def _page_is_account_locked(self) -> bool:
        try:
            body = (self.page.locator("body").inner_text(timeout=2000) or "").lower()
        except Exception:
            return False
        return (
            "abnormal volume of search activity" in body
            or "account has been temporarily locked" in body
        )

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        if not self.selectors.confirmed_on_live_run:
            raise UnconfirmedSelectorsError(
                "Portal [TO CONFIRM] selectors have not been verified yet (§1.3 & §5). "
                "Run `python3 verify_eyemed.py --discover` with operator supervision first, "
                "then update `eyemed_verifier/selectors.py` and `SPEC.md`."
            )

        self.page.goto(self.selectors.start_url, wait_until="domcontentloaded")
        if self._page_is_account_locked():
            raise AccountLockedError(
                "EyeMed account temporarily locked due to abnormal search volume. Stopping immediately."
            )
        two_factor_seen = False
        vault_autofill_attempted = False

        # Try vault autofill once when a login form is shown (§1.2)
        if self._page_needs_auth() and self.credential_provider is not None:
            creds = self.credential_provider()
            if creds is not None:
                vault_autofill_attempted = self._attempt_vault_login(creds[0], creds[1])

        if self._page_is_account_locked():
            raise AccountLockedError(
                "EyeMed account temporarily locked due to abnormal search volume. Stopping immediately."
            )

        # PAUSE POINT 1 (§1.2): Manual sign-in / password-manager autofill / 2FA challenge
        if self._page_needs_auth() or (
            not self._page_shows_greeting() and not self._page_has_no_active_associations()
        ):
            if self._any_visible(self.selectors.two_factor_selector):
                two_factor_seen = True
            self.pause_prompt_fn(
                "Please sign in to EyeMed in the opened browser window "
                "(complete any 2FA challenge if prompted)."
            )
            if self._any_visible(self.selectors.two_factor_selector):
                two_factor_seen = True
                self.pause_prompt_fn("Complete the 2FA verification challenge in the browser.")

        # §3.1 Check for intermittent "You currently have no active associations"
        if self._page_has_no_active_associations():
            raise NoActiveAssociationsError(self.selectors.no_active_associations_text)

        if self._page_needs_auth() or not self._page_shows_greeting():
            raise SignInFailedError(
                f"Expected operator greeting ({self.operator_greeting!r}) not found on portal home."
            )

        self._dismiss_cookie_banner()

        # Navigate to member eligibility search only if search inputs are not already visible (§1.3)
        search_form_already_visible = self._any_visible(
            self.selectors.first_name_input_selector
        ) or self._any_visible(self.selectors.member_id_input_selector)
        if self.selectors.eligibility_nav_selector and not search_form_already_visible:
            self.page.locator(self.selectors.eligibility_nav_selector).first.click()
            self._wait_for_settle()
            self._dismiss_cookie_banner()
            if self._page_has_no_active_associations():
                raise NoActiveAssociationsError(self.selectors.no_active_associations_text)

        return {
            "two_factor_observed": two_factor_seen,
            "vault_autofill_attempted": vault_autofill_attempted,
            "is_retry": is_retry,
            "current_url": self.page.url,
        }

    def logout_and_reset_for_relogin(self) -> None:
        if self.selectors.logout_selector:
            loc = self.page.locator(self.selectors.logout_selector)
            if loc.count() > 0:
                loc.first.click()
                self.page.wait_for_load_state("domcontentloaded")
                return
        self.page.context.clear_cookies()

    def _check_session_still_valid(self) -> None:
        if self._page_is_account_locked():
            raise AccountLockedError(
                "EyeMed account temporarily locked due to abnormal search volume. Stopping immediately."
            )
        if self._page_needs_auth():
            raise SessionExpiredError("Redirected to login form during eligibility lookup.")

    def _wait_for_settle(self) -> None:
        """§3.12 Wait for loading spinner to clear before reading results."""
        self.page.wait_for_load_state("domcontentloaded")
        if self.selectors.loading_spinner_selector:
            spinner = self.page.locator(self.selectors.loading_spinner_selector)
            if spinner.count() > 0:
                spinner.first.wait_for(state="hidden", timeout=self.settle_timeout_ms)

    def _dismiss_blocking_modals(self) -> bool:
        """Dismiss EyeMed 'Member Extended Search' / jQuery UI dialog overlays blocking clicks."""
        overlay_sel = self.selectors.modal_overlay_selector
        if not overlay_sel or not self._any_visible(overlay_sel):
            return False

        attempted = False
        no_sel = self.selectors.extended_search_no_selector
        if no_sel:
            btns = self.page.locator(no_sel)
            for idx in range(btns.count()):
                cand = btns.nth(idx)
                try:
                    if cand.is_visible():
                        cand.click(timeout=2000)
                        attempted = True
                        break
                except Exception:
                    continue

        if attempted:
            try:
                self.page.locator(".ui-widget-overlay").first.wait_for(
                    state="hidden", timeout=2000
                )
            except Exception:
                pass

        if self._any_visible(".ui-widget-overlay") and self.selectors.modal_ok_selector:
            ok_btns = self.page.locator(self.selectors.modal_ok_selector)
            ok_clicked = False
            for idx in range(ok_btns.count()):
                cand = ok_btns.nth(idx)
                try:
                    if cand.is_visible():
                        cand.click(timeout=2000)
                        attempted = True
                        ok_clicked = True
                        break
                except Exception:
                    continue
            if ok_clicked:
                try:
                    self.page.locator(".ui-widget-overlay").first.wait_for(
                        state="hidden", timeout=2000
                    )
                except Exception:
                    pass

        if self._any_visible(".ui-widget-overlay"):
            try:
                self.page.keyboard.press("Escape")
                attempted = True
                self.page.locator(".ui-widget-overlay").first.wait_for(
                    state="hidden", timeout=1500
                )
            except Exception:
                pass

        return attempted

    def _prepare_clean_search_form(self) -> None:
        self._check_session_still_valid()
        self._dismiss_cookie_banner()
        self._dismiss_blocking_modals()
        if self.selectors.new_search_selector:
            btn = self.page.locator(self.selectors.new_search_selector)
            if btn.count() > 0 and btn.first.is_visible():
                href = btn.first.get_attribute("href")
                try:
                    btn.first.click()
                    self._wait_for_settle()
                    self._dismiss_cookie_banner()
                except Exception:
                    self._dismiss_blocking_modals()
                    if href and not href.strip().lower().startswith("javascript:"):
                        self.page.goto(
                            urljoin(self.page.url, href),
                            wait_until="domcontentloaded",
                        )
                        self._wait_for_settle()
                        self._dismiss_cookie_banner()
                    else:
                        raise

    def _fill_optional(self, selector: str, value: str) -> None:
        if not selector:
            return
        loc = self.page.locator(selector)
        if loc.count() == 0 or not loc.first.is_visible():
            return
        loc.first.fill(value)

    def _fill_dos_if_empty(self, dos: date) -> None:
        if not self.selectors.dos_input_selector:
            return
        loc = self.page.locator(self.selectors.dos_input_selector)
        if loc.count() == 0 or not loc.first.is_visible():
            return
        if not loc.first.input_value().strip():
            loc.first.fill(dos.strftime("%m/%d/%Y"))

    def search_by_member_id(
        self, member_id: str, dos: date
    ) -> list[SearchRowSummary]:
        self._prepare_clean_search_form()
        if self.selectors.member_id_tab_selector and not self._any_visible(
            self.selectors.member_id_input_selector
        ):
            tab = self.page.locator(self.selectors.member_id_tab_selector)
            if tab.count() > 0 and tab.first.is_visible():
                tab.first.click()
                self._wait_for_settle()
        self._fill_dos_if_empty(dos)
        self._fill_optional(self.selectors.first_name_input_selector, "")
        self._fill_optional(self.selectors.last_name_input_selector, "")
        self._fill_optional(self.selectors.dob_input_selector, "")
        self._fill_optional(self.selectors.member_id_input_selector, member_id)
        self.page.locator(self.selectors.search_submit_selector).first.click()
        return self._collect_search_rows()

    def search_by_name_dob(
        self, first_name: str, last_name: str, dob: date, dos: date
    ) -> list[SearchRowSummary]:
        self._prepare_clean_search_form()
        if self.selectors.name_dob_tab_selector and not self._any_visible(
            self.selectors.first_name_input_selector
        ):
            tab = self.page.locator(self.selectors.name_dob_tab_selector)
            if tab.count() > 0 and tab.first.is_visible():
                tab.first.click()
                self._wait_for_settle()
        self._fill_dos_if_empty(dos)
        self._fill_optional(self.selectors.member_id_input_selector, "")
        self._fill_optional(self.selectors.first_name_input_selector, first_name)
        self._fill_optional(self.selectors.last_name_input_selector, last_name)
        self._fill_optional(self.selectors.dob_input_selector, dob.strftime("%m/%d/%Y"))
        self.page.locator(self.selectors.search_submit_selector).first.click()
        return self._collect_search_rows()

    def _extract_info_table(self) -> dict[str, str]:
        if not self.selectors.info_table_selector:
            return {}
        return self.page.evaluate(
            """(sel) => {
                const out = {};
                const clean = (el) => {
                    const clone = el.cloneNode(true);
                    clone.querySelectorAll('select, option, script, style').forEach(n => n.remove());
                    return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
                };
                document.querySelectorAll(sel).forEach(tbl => {
                    tbl.querySelectorAll('tr').forEach(tr => {
                        const th = tr.querySelector('th');
                        const td = tr.querySelector('td');
                        if (th && td) {
                            const key = clean(th);
                            const val = clean(td);
                            if (key) out[key] = val;
                        }
                    });
                });
                return out;
            }""",
            self.selectors.info_table_selector,
        )

    def _extract_rows_from_table(self, table_selector: str) -> list[SearchRowSummary]:
        raw_rows = self.page.evaluate(
            """(sel) => {
                const tbl = document.querySelector(sel);
                if (!tbl) return [];
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                const headers = Array.from(tbl.querySelectorAll('thead th, tr:first-child th')).map(th => clean(th.innerText).toLowerCase());
                const bodyRows = Array.from(tbl.querySelectorAll('tbody tr'));
                return bodyRows.map((tr, idx) => {
                    const cells = Array.from(tr.children).map(td => clean(td.innerText));
                    const link = tr.querySelector('a[href]');
                    const href = link ? link.getAttribute('href') : null;
                    const emptyCell = tr.querySelector('.dataTables_empty');
                    return { idx, headers, cells, href, isEmpty: Boolean(emptyCell), raw: clean(tr.innerText) };
                });
            }""",
            table_selector,
        )
        rows: list[SearchRowSummary] = []
        for item in raw_rows:
            if item.get("isEmpty") or not item.get("cells"):
                continue
            headers: list[str] = item["headers"]
            cells: list[str] = item["cells"]

            def _col(*candidates: str) -> str:
                for cand in candidates:
                    for h_idx, h in enumerate(headers):
                        if cand in h and h_idx < len(cells):
                            return cells[h_idx]
                return ""

            name_val = _col("member name", "name")
            first, last = parse_portal_member_name(name_val)
            if not first and not last and cells:
                first, last = parse_portal_member_name(cells[0])
            dob_str = _col("dob", "date of birth", "birth")
            mem_id = _col("member id", "id")
            plan_nm = _col("group", "plan")
            st_txt = _col("status")

            parsed_dob: date | None = None
            if dob_str:
                try:
                    parsed_dob = parse_date(dob_str)
                except ValueError:
                    parsed_dob = None

            rows.append(
                SearchRowSummary(
                    row_index=item["idx"],
                    first_name=first,
                    last_name=last,
                    dob=parsed_dob,
                    member_id=mem_id,
                    plan_name=plan_nm,
                    status_text=st_txt,
                    raw_text=item["raw"],
                    detail_href=item.get("href"),
                    already_on_detail=False,
                )
            )
        return rows

    def _select_dropdown_if_placeholder(
        self, selector: str, preferred_text: str | None = None
    ) -> bool:
        if not selector or not self._any_visible(selector):
            return False
        loc = self.page.locator(selector).first
        chosen_val = loc.evaluate(
            """(el, pref) => {
                if (!el || el.tagName.toLowerCase() !== 'select') return null;
                const cur = (el.value || '').trim();
                const curOpt = el.options[el.selectedIndex];
                const curText = curOpt ? (curOpt.text || '').trim().toLowerCase() : '';
                const isPlaceholder = !cur || cur === '0' || cur === '-1' || curText.startsWith('select');
                if (!isPlaceholder) return null;
                const opts = Array.from(el.options).filter(o => {
                    const v = (o.value || '').trim();
                    const t = (o.text || '').trim().toLowerCase();
                    return v && v !== '0' && v !== '-1' && !t.startsWith('select');
                });
                if (opts.length === 0) return null;
                let match = null;
                if (pref) {
                    const p = pref.trim().toLowerCase();
                    match = opts.find(o => (o.text || '').toLowerCase().includes(p));
                }
                const target = match || opts[0];
                return target.value;
            }""",
            preferred_text,
        )
        if chosen_val is None:
            return False
        loc.select_option(chosen_val)
        try:
            self.page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        self._wait_for_settle()

        if selector == self.selectors.provider_select_selector:
            post_prov_targets = [
                s
                for s in (
                    self.selectors.service_elig_table_selector,
                    self.selectors.benefits_table_selector,
                    self.selectors.location_select_selector,
                )
                if s
            ]
            if post_prov_targets:
                combined = ", ".join(post_prov_targets)
                try:
                    self.page.locator(combined).first.wait_for(
                        state="visible", timeout=2000
                    )
                except Exception:
                    submit_btn = loc.locator(
                        "xpath=ancestor::form//input[@type='submit'] | ancestor::form//button[@type='submit']"
                    )
                    if submit_btn.count() > 0 and submit_btn.first.is_visible():
                        submit_btn.first.click()
                        try:
                            self.page.wait_for_load_state("networkidle", timeout=3000)
                        except Exception:
                            pass
                        self._wait_for_settle()
        return True

    def _ensure_provider_and_location_selected(self) -> None:
        self._select_dropdown_if_placeholder(
            self.selectors.provider_select_selector, self.provider_name
        )
        self._select_dropdown_if_placeholder(self.selectors.location_select_selector)

    def _extract_service_elig_rows(self) -> list[dict[str, str]]:
        if not self.selectors.service_elig_table_selector:
            return []
        return self.page.evaluate(
            """(sel) => {
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                const out = [];
                document.querySelectorAll(sel + ' tbody tr').forEach(tr => {
                    const svc = tr.querySelector('.svc-type');
                    const elig = tr.querySelector('.svc-eligible');
                    const nextDt = tr.querySelector('.svc-next-date');
                    const freq = tr.querySelector('.svc-frequency');
                    if (svc || elig) {
                        out.push({
                            service: clean(svc ? svc.innerText : ''),
                            eligible: clean(elig ? elig.innerText : ''),
                            next_date: clean(nextDt ? nextDt.innerText : ''),
                            frequency: clean(freq ? freq.innerText : '')
                        });
                    }
                });
                return out;
            }""",
            self.selectors.service_elig_table_selector,
        )

    def _extract_member_benefits_tables(
        self,
    ) -> tuple[list[tuple[str, str]], list[dict[str, str]]]:
        if not self.selectors.benefits_table_selector:
            return [], []
        extracted = self.page.evaluate(
            """(sel) => {
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                const benefitRows = [];
                const decliningRows = [];
                document.querySelectorAll(sel).forEach(tbl => {
                    const headers = Array.from(tbl.querySelectorAll('thead th, tr:first-child th')).map(th => clean(th.innerText).toLowerCase());
                    const isDeclining = headers.some(h => h.includes('declining balance') || h.includes('starting balance') || h.includes('remaining balance'));
                    tbl.querySelectorAll('tbody tr').forEach(tr => {
                        const cells = Array.from(tr.children).map(td => clean(td.innerText));
                        if (cells.length === 0) return;
                        if (isDeclining && cells.length >= 3) {
                            decliningRows.push({
                                package: cells[0],
                                starting: cells[1],
                                remaining: cells[2],
                                eligible_date: cells[3] || ''
                            });
                        } else if (!isDeclining && cells.length >= 2) {
                            benefitRows.push([cells[0], cells[1]]);
                        }
                    });
                });
                return { benefitRows, decliningRows };
            }""",
            self.selectors.benefits_table_selector,
        )
        pairs = [(r[0], r[1]) for r in extracted.get("benefitRows", [])]
        return pairs, extracted.get("decliningRows", [])

    def _wait_for_any_visible(self, selector: str, timeout_ms: int) -> None:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while True:
            if self._any_visible(selector):
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timeout {timeout_ms}ms exceeded waiting for any visible element matching {selector!r}"
                )
            self.page.wait_for_timeout(50)

    def _collect_search_rows(self) -> list[SearchRowSummary]:
        self._wait_for_settle()
        self._check_session_still_valid()
        if self._page_has_no_active_associations():
            raise NoActiveAssociationsError(self.selectors.no_active_associations_text)

        if self.selectors.results_container_selector:
            self._wait_for_any_visible(
                self.selectors.results_container_selector, self.settle_timeout_ms
            )

        if self.selectors.no_results_selector:
            if self._any_visible(self.selectors.no_results_selector):
                self._dismiss_blocking_modals()
                return []

        # Legacy explicit per-cell row selector path (e.g., custom mock DOM)
        if self.selectors.row_first_name_selector:
            row_locs = self.page.locator(self.selectors.result_row_selector)
            count = row_locs.count()
            rows: list[SearchRowSummary] = []
            for i in range(count):
                r = row_locs.nth(i)
                first = self._subtext(r, self.selectors.row_first_name_selector)
                last = self._subtext(r, self.selectors.row_last_name_selector)
                dob_str = self._subtext(r, self.selectors.row_dob_selector)
                mem_id = self._subtext(r, self.selectors.row_member_id_selector)
                plan_nm = self._subtext(r, self.selectors.row_plan_name_selector)
                st_txt = self._subtext(r, self.selectors.row_status_selector)
                link = r.locator("a[href]")
                href = link.first.get_attribute("href") if link.count() > 0 else None
                rows.append(
                    SearchRowSummary(
                        row_index=i,
                        first_name=first,
                        last_name=last,
                        dob=parse_date(dob_str) if dob_str else None,
                        member_id=mem_id,
                        plan_name=plan_nm,
                        status_text=st_txt,
                        raw_text=r.inner_text().strip(),
                        detail_href=href,
                    )
                )
            return rows

        # Live EyeMed State 1: Search landed directly on "Member Details"
        if self.selectors.member_details_heading_selector and self._any_visible(
            self.selectors.member_details_heading_selector
        ):
            info_map = self._extract_info_table()
            norm_info = {
                " ".join(k.strip().rstrip(":").lower().split()): v
                for k, v in info_map.items()
            }
            first, last = parse_portal_member_name(norm_info.get("member name", ""))
            dob_str = norm_info.get("date of birth", "")
            parsed_dob: date | None = None
            if dob_str:
                try:
                    parsed_dob = parse_date(dob_str)
                except ValueError:
                    parsed_dob = None
            mem_id = norm_info.get("member id", "")
            plan_nm = norm_info.get("plan name") or norm_info.get("group") or ""
            primary_row = SearchRowSummary(
                row_index=-1,
                first_name=first,
                last_name=last,
                dob=parsed_dob,
                member_id=mem_id,
                plan_name=plan_nm,
                status_text=norm_info.get("status", ""),
                raw_text=" | ".join(f"{k}: {v}" for k, v in info_map.items()),
                already_on_detail=True,
            )
            results: list[SearchRowSummary] = [primary_row]
            if self.selectors.related_members_table_selector and self._any_visible(
                self.selectors.related_members_table_selector
            ):
                related = self._extract_rows_from_table(
                    self.selectors.related_members_table_selector
                )
                seen_keys = {
                    (
                        primary_row.member_id.strip().lower(),
                        primary_row.first_name.strip().lower(),
                        primary_row.last_name.strip().lower(),
                        primary_row.dob,
                    )
                }
                for rel in related:
                    key = (
                        rel.member_id.strip().lower(),
                        rel.first_name.strip().lower(),
                        rel.last_name.strip().lower(),
                        rel.dob,
                    )
                    if key not in seen_keys:
                        seen_keys.add(key)
                        results.append(rel)
            return results

        # Live EyeMed State 2: Multi-row results table (exclude #facetsElig / #bottomSubmit)
        if self._any_visible("table.rows-table:not(#facetsElig):not(#bottomSubmit)"):
            return self._extract_rows_from_table(
                "table.rows-table:not(#facetsElig):not(#bottomSubmit)"
            )

        # Check explicit no-results text on alert/error banners
        body_low = self.capture_raw_page_text().lower()
        if any(
            phrase in body_low
            for phrase in (
                "no matching",
                "no records found",
                "no members found",
                "member not found",
                "no active members were found",
                "0 results",
                "no results found",
            )
        ):
            self._dismiss_blocking_modals()
            return []

        return []

    @staticmethod
    def _subtext(parent: Any, selector: str) -> str:
        if not selector:
            return ""
        sub = parent.locator(selector)
        if sub.count() == 0:
            return ""
        return sub.first.inner_text().strip()

    def _page_text(self, selector: str) -> str:
        if not selector:
            return ""
        loc = self.page.locator(selector)
        if loc.count() == 0:
            return ""
        return loc.first.inner_text().strip()

    def extract_plan_from_row(self, row: SearchRowSummary) -> PlanBenefit:
        """Open row detail (if not already on it), read ONLY Routine tab + check Medical/Additional Purchase tabs (§2.3)."""
        if not row.already_on_detail:
            if row.detail_href:
                matching_link = self.page.locator(f"a[href='{row.detail_href}']")
                if matching_link.count() > 0 and matching_link.first.is_visible():
                    matching_link.first.click()
                else:
                    self.page.goto(
                        urljoin(self.page.url, row.detail_href),
                        wait_until="domcontentloaded",
                    )
            else:
                row_loc = self.page.locator(self.selectors.result_row_selector).nth(
                    row.row_index
                )
                if self.selectors.row_open_detail_selector:
                    row_loc.locator(
                        self.selectors.row_open_detail_selector
                    ).first.click()
                else:
                    row_loc.click()

            self._wait_for_settle()
            self._check_session_still_valid()
            if self.selectors.member_details_heading_selector:
                try:
                    self.page.locator(
                        self.selectors.member_details_heading_selector
                    ).first.wait_for(state="visible", timeout=self.settle_timeout_ms)
                except Exception:
                    pass

        # On EyeMed Spring Web Flow e1s6, Provider / Location dropdown may need selection to load #facetsElig
        self._ensure_provider_and_location_selected()
        self._dismiss_blocking_modals()

        if self.selectors.detail_container_selector:
            self.page.locator(self.selectors.detail_container_selector).first.wait_for(
                state="visible", timeout=self.settle_timeout_ms
            )

        # Live EyeMed table-based extraction path: hard-gate tables + tabs BEFORE checking Medical tab (#10)
        live_table_mode = bool(self.selectors.info_table_selector) and not bool(
            self.selectors.detail_exam_copay_selector
        )
        if (
            live_table_mode
            and self.selectors.benefits_table_selector
            and not self._any_visible(self.selectors.benefits_table_selector)
            and self.selectors.show_benefits_link_selector
            and self._any_visible(self.selectors.show_benefits_link_selector)
        ):
            self.page.locator(self.selectors.show_benefits_link_selector).first.click()
            try:
                self.page.wait_for_load_state("networkidle", timeout=3000)
            except Exception:
                pass
            self._wait_for_settle()
            try:
                self.page.locator(self.selectors.benefits_table_selector).first.wait_for(
                    state="visible", timeout=self.settle_timeout_ms
                )
            except Exception:
                pass

        if live_table_mode:
            table_targets = [
                s
                for s in (
                    self.selectors.service_elig_table_selector,
                    self.selectors.benefits_table_selector,
                )
                if s
            ]
            if table_targets:
                try:
                    self.page.locator(", ".join(table_targets)).first.wait_for(
                        state="visible", timeout=self.settle_timeout_ms
                    )
                except Exception:
                    pass
            # If #facetsElig appeared before .member-benefits-table finished rendering, wait or click Show Member Benefits
            if (
                self.selectors.benefits_table_selector
                and not self._any_visible(self.selectors.benefits_table_selector)
            ):
                if (
                    self.selectors.show_benefits_link_selector
                    and self._any_visible(self.selectors.show_benefits_link_selector)
                ):
                    self.page.locator(self.selectors.show_benefits_link_selector).first.click()
                    try:
                        self.page.wait_for_load_state("networkidle", timeout=3000)
                    except Exception:
                        pass
                    self._wait_for_settle()
                try:
                    self.page.locator(self.selectors.benefits_table_selector).first.wait_for(
                        state="visible", timeout=min(self.settle_timeout_ms, 5000)
                    )
                except Exception:
                    pass
            if self.selectors.routine_tab_selector and self._any_visible(
                self.selectors.service_elig_table_selector
            ):
                try:
                    self.page.locator(self.selectors.routine_tab_selector).first.wait_for(
                        state="visible", timeout=self.settle_timeout_ms
                    )
                except Exception:
                    pass

        # Ensure Routine tab is active if needed; NEVER click Medical or Additional Purchase (§2.3)
        if self.selectors.routine_tab_selector:
            rt = self.page.locator(self.selectors.routine_tab_selector)
            if rt.count() > 0:
                cls = (rt.first.get_attribute("class") or "").lower()
                aria_sel = (rt.first.get_attribute("aria-selected") or "").lower()
                if "ui-tabs-active" not in cls and aria_sel != "true":
                    rt.first.click()
                    self._wait_for_settle()

        medical_present = self._has_tab(self.selectors.medical_tab_selector)
        addl_purchase_present = self._has_tab(self.selectors.additional_purchase_tab_selector)

        if self.selectors.info_table_selector and (
            self._any_visible(self.selectors.service_elig_table_selector)
            or self._any_visible(self.selectors.benefits_table_selector)
        ):
            info_map = self._extract_info_table()
            elig_rows = self._extract_service_elig_rows()
            benefits_rows, declining_rows = self._extract_member_benefits_tables()
            # Re-check tabs after benefits table finishes rendering (catches async tab injection)
            medical_present = medical_present or self._has_tab(self.selectors.medical_tab_selector)
            addl_purchase_present = addl_purchase_present or self._has_tab(
                self.selectors.additional_purchase_tab_selector
            )
            try:
                plan = parse_eyemed_detail_tables(
                    info_map,
                    elig_rows,
                    benefits_rows,
                    declining_rows,
                    medical_tab_present=medical_present,
                    additional_purchase_tab_present=addl_purchase_present,
                    fallback_member_id=row.member_id,
                    fallback_plan_name=row.plan_name,
                )
            except ValueError as exc:
                diag = (
                    f"URL: {self.page.url}\n"
                    f"info_map={info_map}\n"
                    f"elig_rows={elig_rows}\n"
                    f"benefits_rows={benefits_rows}\n"
                    f"declining_rows={declining_rows}\n\n"
                    f"{self.capture_raw_page_text()}"
                )
                raise PortalParseError(str(exc), raw_text=diag) from exc

            if not row.already_on_detail and self.selectors.back_to_results_selector:
                back = self.page.locator(self.selectors.back_to_results_selector)
                if back.count() > 0 and back.first.is_visible():
                    back.first.click()
                    self._wait_for_settle()
            return plan

        if live_table_mode:
            controls_diag = _collect_controls_across_frames(
                self.page, "select, button, input[type='submit']"
            )
            diag = (
                f"URL: {self.page.url}\n"
                f"Expected #facetsElig or .member-benefits-table did not appear.\n"
                f"Visible controls: {json.dumps(controls_diag)}\n\n"
                f"{self.capture_raw_page_text()}"
            )
            raise PortalParseError(
                "Eligibility / benefits tables did not become visible on Member Details.",
                raw_text=diag,
            )

        # Legacy per-field selector extraction path (for explicit selector-based mocks)

        plan_name = self._page_text(self.selectors.detail_plan_name_selector) or row.plan_name
        member_id = self._page_text(self.selectors.detail_member_id_selector) or row.member_id
        group = self._page_text(self.selectors.detail_group_selector) or None
        network_access = self._page_text(self.selectors.detail_network_access_selector) or None
        benefit_level = self._page_text(self.selectors.detail_benefit_level_selector) or None
        subscriber = self._page_text(self.selectors.detail_subscriber_selector) or None
        address = self._page_text(self.selectors.detail_address_selector) or None
        plan_status_txt = (
            self._page_text(self.selectors.detail_plan_status_selector) or row.status_text
        )
        plan_inactive = "inactive" in plan_status_txt.lower()

        # Exam
        exam_elig_txt = self._page_text(self.selectors.detail_exam_eligible_selector)
        exam_copay_txt = self._page_text(self.selectors.detail_exam_copay_selector)
        exam_freq_txt = self._page_text(self.selectors.detail_exam_frequency_selector) or None
        exam_next_txt = self._page_text(self.selectors.detail_exam_next_eligible_selector) or None

        exam_elig_bool: bool | None = None
        if exam_elig_txt:
            low = exam_elig_txt.lower()
            if low in {"yes", "eligible", "true", "active"}:
                exam_elig_bool = True
            elif low in {"no", "not eligible", "ineligible", "false", "inactive"}:
                exam_elig_bool = False
        if plan_inactive:
            exam_elig_bool = False

        exam: ExamBenefit = parse_exam_text(
            exam_copay_txt or exam_elig_txt,
            eligible=exam_elig_bool,
            frequency=exam_freq_txt,
            next_eligible=exam_next_txt,
        )

        # CLE
        cle_std_txt = self._page_text(self.selectors.detail_cle_standard_selector)
        cle_prem_txt = self._page_text(self.selectors.detail_cle_premium_selector)
        cl_fit: ClFitBenefit | None = None
        if cle_std_txt or cle_prem_txt:
            cl_fit = parse_cle_text(cle_std_txt, cle_prem_txt)

        # Frame
        frame_txt = self._page_text(self.selectors.detail_frame_text_selector)
        frame_elig_txt = self._page_text(self.selectors.detail_frame_eligible_selector)
        frame_next_txt = self._page_text(self.selectors.detail_frame_next_eligible_selector) or None
        frame: FrameBenefit | None = None
        if frame_txt:
            f_elig = frame_elig_txt.lower() not in {"no", "not eligible", "false"} if frame_elig_txt else True
            frame = parse_frame_text(frame_txt, eligible=f_elig, next_eligible=frame_next_txt)

        # SV
        sv_txt = self._page_text(self.selectors.detail_sv_text_selector)
        sv_elig_txt = self._page_text(self.selectors.detail_sv_eligible_selector)
        sv_next_txt = self._page_text(self.selectors.detail_sv_next_eligible_selector) or None
        sv: SvBenefit | None = None
        if sv_txt:
            s_elig = sv_elig_txt.lower() not in {"no", "not eligible", "false"} if sv_elig_txt else True
            sv = parse_sv_text(sv_txt, eligible=s_elig, next_eligible=sv_next_txt)

        # Contacts
        cls_txt = self._page_text(self.selectors.detail_contacts_text_selector)
        cls_conv = self._page_text(self.selectors.detail_contacts_conventional_selector) or None
        cls_disp = self._page_text(self.selectors.detail_contacts_disposable_selector) or None
        cls_med = self._page_text(self.selectors.detail_contacts_med_necessary_selector) or None
        cls_elig_txt = self._page_text(self.selectors.detail_contacts_eligible_selector)
        cls_next_txt = self._page_text(self.selectors.detail_contacts_next_eligible_selector) or None
        contacts: ContactsBenefit | None = None
        if any((cls_txt, cls_conv, cls_disp, cls_med)):
            c_elig = cls_elig_txt.lower() not in {"no", "not eligible", "false"} if cls_elig_txt else True
            contacts = parse_contacts_text(
                cls_txt,
                conventional=cls_conv,
                disposable=cls_disp,
                medically_necessary=cls_med,
                eligible=c_elig,
                next_eligible=cls_next_txt,
            )

        # Retinal imaging (Optos)
        optos_txt = self._page_text(self.selectors.detail_retinal_imaging_selector)
        retinal_imaging: int | float | None = 39
        if optos_txt:
            parsed_optos = parse_sv_text(optos_txt).copay
            if parsed_optos is not None:
                retinal_imaging = parsed_optos

        # Declining balance
        db_start_txt = self._page_text(self.selectors.detail_declining_starting_selector)
        db_rem_txt = self._page_text(self.selectors.detail_declining_remaining_selector)
        db_dt_txt = self._page_text(self.selectors.detail_declining_eligible_date_selector) or None
        db_shared_txt = self._page_text(self.selectors.detail_declining_shared_cle_selector)
        declining_balance: DecliningBalance | None = None
        if db_start_txt or db_rem_txt:
            declining_balance = DecliningBalance(
                starting=parse_sv_text(db_start_txt).copay if db_start_txt else None,
                remaining=parse_sv_text(db_rem_txt).copay if db_rem_txt else None,
                eligible_date=parse_date(db_dt_txt) if db_dt_txt else None,
                shared_with_cle=db_shared_txt.lower() in {"yes", "true", "shared"} if db_shared_txt else False,
            )

        # Return to results list so subsequent rows can be inspected cleanly
        if self.selectors.back_to_results_selector:
            back = self.page.locator(self.selectors.back_to_results_selector)
            if back.count() > 0:
                back.first.click()
                self._wait_for_settle()

        return PlanBenefit(
            plan_name=plan_name,
            member_id=member_id,
            group=group,
            network_access=network_access,
            benefit_level=benefit_level,
            subscriber=subscriber,
            member_address=address,
            plan_inactive=plan_inactive,
            exam=exam,
            cl_fit=cl_fit,
            frame=frame,
            sv=sv,
            contacts=contacts,
            retinal_imaging=retinal_imaging,
            declining_balance=declining_balance,
            medical_tab_present=medical_present,
            additional_purchase_tab_present=addl_purchase_present,
        )

    def capture_raw_page_text(self) -> str:
        try:
            body = self.page.locator("body")
            if body.count() > 0:
                return body.first.inner_text()
        except Exception:
            pass
        return ""


def _active_page(context: Any) -> Any:
    """Return the most recently opened non-closed page in the browser context."""
    open_pages = [p for p in context.pages if not p.is_closed()]
    if not open_pages:
        raise RuntimeError("No open browser tabs found in the discovery browser window.")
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


def _launch_discovery_context(
    pw: Any,
    profile_dir: str | Path | None,
) -> tuple[Any, Any, Any]:
    """Open headed Chromium using persistent profile_dir if given, else ephemeral context."""
    if profile_dir:
        profile_path = Path(profile_dir)
        profile_path.mkdir(parents=True, exist_ok=True)
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_path),
            headless=False,
        )
        page = context.pages[0] if context.pages else context.new_page()
        return context, page, context
    browser = pw.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()
    return context, page, browser


def run_supervised_discovery(
    output_dir: str | Path | None = None,
    start_url: str | None = None,
    profile_dir: str | Path | None = None,
) -> Path:
    """Interactive supervised discovery helper for the first live run (§1.2, §1.3, §2.3, §5).

    Opens the portal in a headed browser, pauses while the operator signs in and opens
    the member eligibility search form (NO patient data entered!), and records observed
    navigation links, form input attributes, and URLs so [TO CONFIRM] items can be filled in.
    Handles portals that open new tabs or render inside iframes.
    """
    from playwright.sync_api import sync_playwright

    default_dir = Path(__file__).resolve().parent.parent / "runs"
    out_dir = Path(output_dir) if output_dir else default_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = out_dir / f"discovery_{ts}.json"
    target_url = start_url or DEFAULT_LIVE_SELECTORS.start_url

    with sync_playwright() as pw:
        context, page, close_target = _launch_discovery_context(pw, profile_dir)
        try:
            page.goto(target_url, wait_until="domcontentloaded")

            print("\n=== EyeMed Supervised First-Run Discovery (§1.2 / §1.3 / §5) ===")
            print(f"Opened: {target_url} (landed on: {page.url})")
            print("1. Sign in manually in the browser window (keep the signed-in tab open).")
            input("2. Once you are on the signed-in Portal Home screen, press ENTER here... ")

            home_page = _active_page(context)
            home_url = home_page.url
            home_links = [
                x
                for x in _collect_controls_across_frames(
                    home_page, "a, button, [role='menuitem'], [role='link']"
                )
                if x.get("text")
            ]
            print(f"Captured Portal Home URL: {home_url} ({len(home_links)} nav controls)")

            two_fa_ans = input(
                "Did the portal prompt for 2FA during sign-in? (no / describe challenge): "
            ).strip()
            print(
                "\n3. In the browser, click into the Member Eligibility / Member Search screen (DO NOT enter patient data)."
            )
            nav_label = input(
                "4. Once the Eligibility Search form is visible, type the menu label you clicked and press ENTER: "
            ).strip()

            search_page = _active_page(context)
            search_url = search_page.url
            form_inputs = _collect_controls_across_frames(
                search_page, "input, select, button[type='submit'], button"
            )
            print(f"Captured Eligibility Search URL: {search_url} ({len(form_inputs)} form controls)")

            report = {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "requested_start_url": target_url,
                "two_factor_observed": two_fa_ans or "none reported",
                "home_url": home_url,
                "all_open_tab_urls_at_home": [p.url for p in context.pages if not p.is_closed()],
                "home_navigation_elements": home_links,
                "operator_clicked_nav_label": nav_label,
                "eligibility_search_url": search_url,
                "eligibility_form_controls": form_inputs,
            }
            report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        finally:
            close_target.close()

    print(f"\nSaved sanitized DOM discovery report (no patient data) to: {report_path}")
    return report_path


def _collect_sanitized_structure(page: Any) -> dict[str, Any]:
    """Capture DOM structure (tags, ids, classes, roles, headers, tabs, labels) WITHOUT any patient values."""
    frames_data: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            info = frame.evaluate(
                """() => {
                    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 100);
                    const cleanHeader = (th) => {
                        const clone = th.cloneNode(true);
                        clone.querySelectorAll('select, option').forEach(el => el.remove());
                        return clean(clone.innerText || clone.textContent);
                    };
                    const tables = Array.from(document.querySelectorAll('table')).map(tbl => ({
                        id: tbl.id || null,
                        className: tbl.className || null,
                        headers: Array.from(tbl.querySelectorAll('th')).map(th => cleanHeader(th)),
                        rowSelectorsHint: Array.from(tbl.querySelectorAll('tbody tr')).slice(0, 1).map(tr => ({
                            id: tr.id || null,
                            className: tr.className || null,
                            cellMeta: Array.from(tr.children).map(td => ({
                                tag: td.tagName.toLowerCase(),
                                id: td.id || null,
                                className: td.className || null,
                                actionLinks: Array.from(td.querySelectorAll('a, button')).map(a => ({
                                    tag: a.tagName.toLowerCase(),
                                    id: a.id || null,
                                    className: a.className || null,
                                    hasHref: Boolean(a.getAttribute('href')),
                                    hasOnclick: Boolean(a.getAttribute('onclick'))
                                }))
                            }))
                        }))
                    }));
                    const tabs = Array.from(document.querySelectorAll('[role="tab"], .nav-tabs a, .nav-tabs button, .tabs a, .tabs button, ul.tabs li a')).map(el => ({
                        tag: el.tagName.toLowerCase(),
                        id: el.id || null,
                        className: el.className || null,
                        role: el.getAttribute('role') || null,
                        href: el.getAttribute('href') || null,
                        text: clean(el.innerText || el.textContent)
                    }));
                    const headingsAndLabels = Array.from(document.querySelectorAll('h1, h2, h3, h4, label, legend, .section-title, .panel-title')).map(el => ({
                        tag: el.tagName.toLowerCase(),
                        id: el.id || null,
                        className: el.className || null,
                        forAttr: el.getAttribute('for') || null,
                        text: clean(el.innerText || el.textContent)
                    })).filter(x => x.text);
                    const emptyOrAlertBanners = Array.from(document.querySelectorAll('.alert, .error, .message, [role="alert"], .no-results, .empty')).map(el => ({
                        tag: el.tagName.toLowerCase(),
                        id: el.id || null,
                        className: el.className || null,
                        text: clean(el.innerText || el.textContent)
                    })).filter(x => x.text);
                    return { tables, tabs, headingsAndLabels, emptyOrAlertBanners };
                }"""
            )
            info["frame_url"] = frame.url
            frames_data.append(info)
        except Exception:
            continue
    return {"page_url": page.url, "frames": frames_data}


def run_supervised_detail_discovery(
    output_dir: str | Path | None = None,
    start_url: str | None = None,
    profile_dir: str | Path | None = None,
) -> Path:
    """Phase-2 supervised discovery (§1.3, §2.2, §2.3, §5):
    Captures Member ID Search tab inputs (zero PHI) and sanitized DOM structure for
    the search results/no-results view and Eligibility Detail (Routine/Medical/Additional Purchase tabs).
    """
    from playwright.sync_api import sync_playwright

    default_dir = Path(__file__).resolve().parent.parent / "runs"
    out_dir = Path(output_dir) if output_dir else default_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = out_dir / f"discovery_detail_{ts}.json"
    target_url = start_url or DEFAULT_LIVE_SELECTORS.start_url

    with sync_playwright() as pw:
        context, page, close_target = _launch_discovery_context(pw, profile_dir)
        try:
            page.goto(target_url, wait_until="domcontentloaded")

            print("\n=== EyeMed Phase-2 Supervised Detail Discovery (§1.3 / §2.2 / §2.3) ===")
            print(f"Opened: {target_url}")
            input("1. Sign in manually in the browser window, then press ENTER here... ")

            active = _active_page(context)
            if DEFAULT_LIVE_SELECTORS.cookie_accept_selector:
                cookie_btn = active.locator(DEFAULT_LIVE_SELECTORS.cookie_accept_selector)
                if cookie_btn.count() > 0 and cookie_btn.first.is_visible():
                    cookie_btn.first.click()
                    active.wait_for_load_state("domcontentloaded")

            # Click Member ID Search tab automatically if visible, then unconditionally capture controls (zero PHI)
            if DEFAULT_LIVE_SELECTORS.member_id_tab_selector:
                tab = active.locator(DEFAULT_LIVE_SELECTORS.member_id_tab_selector)
                if tab.count() > 0 and tab.first.is_visible():
                    tab.first.click()
                    active.wait_for_load_state("domcontentloaded")
            active = _active_page(context)
            member_id_tab_url: str | None = active.url
            member_id_controls: list[dict[str, Any]] = _collect_controls_across_frames(
                active, "input, select, button[type='submit'], button"
            )
            print(
                f"Captured Member ID Search tab URL: {member_id_tab_url} "
                f"({len(member_id_controls)} controls)"
            )

            capture_results = (
                input(
                    "\n2. Optionally perform a supervised search in the browser until the Results / No-Results "
                    "screen is visible, then press ENTER (or type 'skip' to finish now): "
                )
                .strip()
                .lower()
            )
            results_structure: dict[str, Any] | None = None
            detail_structure: dict[str, Any] | None = None
            addl_purchase_needed: str = ""

            if capture_results != "skip":
                results_page = _active_page(context)
                results_structure = _collect_sanitized_structure(results_page)
                print("Captured sanitized Results/No-Results DOM structure.")

                capture_detail = (
                    input(
                        "\n3. Open one Eligibility Detail screen (Routine tab) in the browser, then press ENTER "
                        "(or type 'skip' if no result was opened): "
                    )
                    .strip()
                    .lower()
                )
                if capture_detail != "skip":
                    detail_page = _active_page(context)
                    detail_structure = _collect_sanitized_structure(detail_page)
                    print("Captured sanitized Eligibility Detail DOM structure.")
                    addl_purchase_needed = input(
                        "4. Is anything on the 'Additional Purchase' tab ever needed (§2.3)? (no / explain): "
                    ).strip()

            report = {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "member_id_tab_url": member_id_tab_url,
                "member_id_form_controls": member_id_controls,
                "results_structure": results_structure,
                "detail_structure": detail_structure,
                "additional_purchase_tab_needed": addl_purchase_needed or "not answered",
            }
            report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        finally:
            close_target.close()

    print(f"\nSaved sanitized Phase-2 discovery report to: {report_path}")
    return report_path
