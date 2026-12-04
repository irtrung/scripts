"""Playwright Luna Partner Order Portal backend and TrialOrderBatchRunner (§1–§5)."""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urljoin

from .catalog import (
    check_pack_size_is_single_lens,
    expand_order_lines,
    is_ambiguous_catalog_matches,
)
from .formatter import (
    build_sheet_row_record,
    format_confirmation_message,
    format_sheet_lenses_cell,
)
from .io_loader import MissingInstructionError
from .models import (
    ExpandedOrderLine,
    LunaOrderLineResult,
    OrderHistoryRecord,
    TrialOrderRequest,
    TrialOrderResult,
    format_axis_portal,
    format_bc,
    format_dia,
    format_diopter,
)
from .run_logger import OrderRunLogEntry, RunLogger
from .selectors import (
    DEFAULT_LIVE_SELECTORS,
    EXPECTED_STORE_ID,
    FORBIDDEN_LOGIN_HOSTS,
    LUNA_TIMEOUT_HOST,
    LUXOTTICA_INTERNAL_URL,
    PEARLE_LINK_DATE,
    PEARLE_LINK_DATES,
    TARGET_LINK_DATE,
    TARGET_LINK_DATES,
    TARGET_LINK_TEXT,
    LunaPortalSelectors,
)
from .sheet_client import (
    SheetReadBackMismatchError,
    SjTrialsSheetClient,
    find_active_duplicate_sheet_rows,
    write_and_verify_sheet_row,
)

_CONFIRMATION_RE = re.compile(r"\bPV\d{6,12}\b")
_BACKORDER_DATE_RE = re.compile(
    r"back\s*-?\s*ordered[^.\n]*?(?:expected(?:\s+on)?\s+([A-Za-z0-9/,-]+(?:\s+\d{1,2}(?:,\s*\d{4})?)?))",
    re.IGNORECASE,
)


class UnconfirmedSelectorsError(RuntimeError):
    """Raised if live portal ordering is attempted before [TO CONFIRM] selectors are verified."""


class ForbiddenLoginRouteError(RuntimeError):
    """Raised if navigation hits b2clogin.com / Microsoft SSO (§1.2)."""


class WrongPortalError(RuntimeError):
    """Raised if Luna opens Pearle or a store other than Target 9669 (§1.2 & §3.2)."""


class LunaTimeoutError(RuntimeError):
    """Raised when Luna login times out or session expires — must restart from internal site (§1.2)."""


class LunaUnreachableError(RuntimeError):
    """Raised when the Luna portal cannot be reached (§3.13)."""


class SignInFailedError(RuntimeError):
    """Raised when sign-in fails twice (§0 & §3.1)."""


class DoctorOverrideRequiredError(RuntimeError):
    """PAUSE POINT (§3.7): portal requested a doctor override / authorization."""


class PaymentApprovalRequiredError(RuntimeError):
    """PAUSE POINT (§3.8): portal displayed a payment approval dialog."""


class AmbiguousCatalogListingError(RuntimeError):
    """PAUSE POINT (§2.3): catalog search returned multiple ambiguous listings."""


class NonSinglePackSizeError(RuntimeError):
    """PAUSE POINT (§2.2): catalog listing pack size is not 1 lens per pack (1p)."""


class StoppedAtReviewNotice(RuntimeError):
    """Intentional safe stop on Luna Order Review (--stop-at-review) before clicking Place Order."""

    def __init__(self, message: str, *, review_snapshot_path: str | None = None) -> None:
        super().__init__(message)
        self.review_snapshot_path = review_snapshot_path


class PortalOrderError(RuntimeError):
    """Unclassified portal error — stop line, record needs_review with raw page text (§0)."""


class LunaPortalBackend(Protocol):
    """Abstract portal backend implemented by PlaywrightLunaBackend (and fakes in unit tests)."""

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]: ...

    def restart_from_internal_site(self) -> dict[str, Any]: ...

    def check_order_history(
        self, request: TrialOrderRequest, lines: list[ExpandedOrderLine]
    ) -> list[OrderHistoryRecord]: ...

    def enter_order_line(self, line: ExpandedOrderLine) -> LunaOrderLineResult: ...

    def submit_order(
        self,
        request: TrialOrderRequest,
        *,
        confirmation_pdf_path: Path | None = None,
    ) -> tuple[str, str | None]: ...

    def capture_raw_page_text(self) -> str: ...


def _default_operator_pause(message: str) -> str:
    print(f"\n[OPERATOR PAUSE] {message}")
    return input("Press Enter to continue (or type 'abort' to stop): ").strip()


def _check_forbidden_host(url: str) -> None:
    lower = url.lower()
    for host in FORBIDDEN_LOGIN_HOSTS:
        if host in lower:
            raise ForbiddenLoginRouteError(
                f"Forbidden login host detected ({host}) — never sign in via Microsoft/b2clogin (§1.2)."
            )


def _extract_backorder_date(text: str) -> str | None:
    m = _BACKORDER_DATE_RE.search(text)
    if m and m.group(1):
        return m.group(1).strip().rstrip(".,)")
    return None


class PlaywrightLunaBackend:
    """Real Playwright implementation for Luxottica Internal -> Luna Partner Order Portal."""

    def __init__(
        self,
        page: Any,
        *,
        selectors: LunaPortalSelectors = DEFAULT_LIVE_SELECTORS,
        pause_callback: Callable[[str], str] | None = _default_operator_pause,
        timeout_ms: int = 15_000,
        stop_at_review: bool = False,
        confirm_before_submit: bool = False,
        allowed_pack_sizes: set[int] | None = None,
        interactive_pack_confirm: bool = False,
    ) -> None:
        self.page = page
        self.selectors = selectors
        self.pause_callback = pause_callback
        self.timeout_ms = timeout_ms
        self.stop_at_review = stop_at_review
        self.confirm_before_submit = confirm_before_submit
        self.allowed_pack_sizes = set(allowed_pack_sizes) if allowed_pack_sizes is not None else {1}
        self.interactive_pack_confirm = interactive_pack_confirm
        self._row_index = 0
        self._entered_lines: list[tuple[int, ExpandedOrderLine]] = []
        self._review_line_notices: list[dict[str, str | None]] = []

    def consume_review_line_notices(self) -> list[dict[str, str | None]]:
        notices = list(self._review_line_notices)
        self._review_line_notices.clear()
        return notices

    def _assert_selectors_confirmed(self) -> None:
        if not self.selectors.confirmed_on_live_run:
            raise UnconfirmedSelectorsError(
                "Luna [TO CONFIRM] selectors (§1.3, §2.1, §2.4) are not yet confirmed. "
                "Run `python3 order_cl_trials.py --discover` on the first supervised live run "
                "and update cl_trials_orderer/selectors.py + SPEC.md first."
            )

    def _is_visible(self, selector: str) -> bool:
        if not selector:
            return False
        try:
            return self.page.locator(selector).first.is_visible(timeout=500)
        except Exception:
            return False

    def capture_raw_page_text(self) -> str:
        try:
            return str(self.page.locator("body").inner_text(timeout=3000))
        except Exception:
            return ""

    def _check_portal_health_and_store(self) -> None:
        url = str(getattr(self.page, "url", "") or "")
        _check_forbidden_host(url)
        if LUNA_TIMEOUT_HOST in url.lower():
            raise LunaTimeoutError(
                "Luna portal session timed out (login.premiumvision.com) — must restart from Luxottica internal site (§1.2)."
            )
        body = self.capture_raw_page_text()
        body_lower = body.lower()

        if self.selectors.luna_timeout_text.lower() in body_lower:
            raise LunaTimeoutError(
                "Luna portal login timed out — must restart from Luxottica internal site (§1.2)."
            )
        if self.selectors.pearle_indicator_text.lower() in body_lower or "pearle" in url.lower():
            raise WrongPortalError(
                "Loaded Pearle portal instead of Target 9669! Go back and pick the 24 March 2023 link (§1.2, §3.2)."
            )

        store_ok = self.selectors.target_store_indicator_text in body
        if not store_ok and self.selectors.location_select_selector:
            try:
                loc_text = self.page.locator(self.selectors.location_select_selector).first.inner_text(
                    timeout=1000
                )
                store_ok = self.selectors.target_store_indicator_text in loc_text
            except Exception:
                store_ok = False
        if not store_ok:
            preview = " ".join(body.split())[:160]
            raise WrongPortalError(
                f"Expected Target Optical store {EXPECTED_STORE_ID} in Luna header, not found "
                f"(url={url!r}, body_preview={preview!r}) (§1.2, §3.2)."
            )

    def _click_target_24_mar_2023_link(self) -> None:
        """Select the 'Order Trial Contact Lenses' link dated 24 March 2023, NEVER 28 April 2023 (§1.2)."""
        links = self.page.locator(f"a:has-text('{TARGET_LINK_TEXT}')")
        count = links.count()
        if count == 0 and self.selectors.internal_search_url:
            self.page.goto(self.selectors.internal_search_url, timeout=self.timeout_ms)
            self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
            links = self.page.locator(f"a:has-text('{TARGET_LINK_TEXT}')")
            count = links.count()

        if count == 0:
            raise PortalOrderError(
                f"Could not find '{TARGET_LINK_TEXT}' link on Luxottica internal site (§1.2)."
            )

        chosen_idx: int | None = None
        for idx in range(count):
            link = links.nth(idx)
            href = (link.get_attribute("href") or "").lower()
            context_text = ""
            try:
                context_text = link.evaluate(
                    "el => (el.closest('tr, li, div, article') || el.parentElement || el).innerText || el.innerText || ''"
                )
            except Exception:
                context_text = link.inner_text()
            ctx_lower = context_text.lower()

            if "pearle" in href or any(d.lower() in ctx_lower for d in PEARLE_LINK_DATES):
                continue
            if "target.premiumvision.com" in href or any(
                d.lower() in ctx_lower for d in TARGET_LINK_DATES
            ):
                chosen_idx = idx
                break

        if chosen_idx is None:
            raise WrongPortalError(
                f"Found {count} '{TARGET_LINK_TEXT}' link(s), but none matching Target / '{TARGET_LINK_DATE}' "
                f"(refusing to click '{PEARLE_LINK_DATE}' Pearle link per §1.2)."
            )

        chosen_link = links.nth(chosen_idx)
        raw_href = (chosen_link.get_attribute("href") or "").strip()
        if raw_href and not raw_href.startswith("#") and not raw_href.lower().startswith("javascript:"):
            referer = str(self.page.url)
            target_url = urljoin(referer, raw_href)
            self.page.goto(target_url, referer=referer, wait_until="load", timeout=self.timeout_ms)
            try:
                self.page.wait_for_function(
                    """() => {
                        const txt = (document.body && document.body.innerText) ? document.body.innerText : '';
                        const lower = txt.toLowerCase();
                        const host = (window.location && window.location.hostname || '').toLowerCase();
                        return !!document.querySelector('#locationSelect')
                            || txt.includes('9669')
                            || lower.includes('pearle')
                            || lower.includes('timed out')
                            || host.includes('login.premiumvision.com');
                    }""",
                    timeout=self.timeout_ms,
                )
            except Exception:
                pass
            return

        ctx = getattr(self.page, "context", None)
        pages_before = list(ctx.pages) if ctx is not None else []
        chosen_link.evaluate("el => el.click()")
        self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
        if ctx is not None and len(ctx.pages) > len(pages_before):
            self.page = ctx.pages[-1]
            self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)

    def _select_target_store_if_prompted(self) -> None:
        """Handle Luna's 'Search Location — No location selected' screen (/PartnerOrderPortal/1/Search)."""
        url = str(getattr(self.page, "url", "") or "").lower()
        body = self.capture_raw_page_text()
        body_lower = body.lower()
        needs_store = "no location selected" in body_lower or (
            "/partnerorderportal/1/search" in url and self.selectors.target_store_indicator_text not in body
        )
        if not needs_store:
            return

        try:
            loc_input = self.page.locator(
                "input[type='text']:visible, input:not([type]):visible, input[type='search']:visible"
            ).first
            if loc_input.count() > 0:
                loc_input.fill(EXPECTED_STORE_ID)
                search_btn = self.page.locator(
                    "button:has-text('Search'):visible, input[type='submit']:visible, button[type='submit']:visible"
                ).first
                if search_btn.count() > 0:
                    search_btn.click()
                else:
                    loc_input.press("Enter")

                matches = self.page.locator(
                    f"a:has-text('{EXPECTED_STORE_ID}'), tr:has-text('{EXPECTED_STORE_ID}') a, "
                    f"button:has-text('{EXPECTED_STORE_ID}'), li:has-text('{EXPECTED_STORE_ID}')"
                )
                try:
                    matches.first.wait_for(state="visible", timeout=4000)
                except Exception:
                    pass
                for idx in range(matches.count()):
                    cand = matches.nth(idx)
                    try:
                        if not cand.is_visible(timeout=200):
                            continue
                        txt = cand.inner_text().lower()
                    except Exception:
                        continue
                    if "pearle" in txt:
                        continue
                    cand.click()
                    self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
                    break
        except Exception:
            pass

        # Verify whether Target 9669 is now selected; if still on Search Location, pause once for operator
        body_after = self.capture_raw_page_text()
        still_unselected = "no location selected" in body_after.lower()
        if still_unselected and self.interactive_pack_confirm and self.pause_callback is not None:
            self.pause_callback(
                "Luna opened 'Search Location' (No location selected). Please select Target - 9669 in the browser window, then press Enter:"
            )

    def ensure_signed_in(self, *, is_retry: bool = False) -> dict[str, Any]:
        """Step 1–5 of §1.2: Internal site -> Luxottica login -> 24 Mar 2023 SSO jump -> Target 9669."""
        self._assert_selectors_confirmed()
        try:
            self.page.goto(self.selectors.internal_start_url, timeout=self.timeout_ms)
        except Exception as exc:
            raise LunaUnreachableError(f"Could not load Luxottica internal site: {exc}") from exc

        _check_forbidden_host(str(self.page.url))
        verification_observed = False

        if self._is_visible(self.selectors.login_form_selector):
            _vault_autofill(self.page, "scripts.luna")
        if self._is_visible(self.selectors.login_form_selector) or self._is_visible(
            self.selectors.verification_challenge_selector
        ):
            verification_observed = self._is_visible(self.selectors.verification_challenge_selector)
            if self.pause_callback is None:
                raise SignInFailedError("Sign-in required but no pause_callback configured.")
            resp = self.pause_callback(
                "Sign in to the Luxottica EyeCare internal site using your saved vault credentials "
                "(do NOT use b2clogin.com / Microsoft). Complete any verification challenge, then press Enter."
            )
            if resp.lower() == "abort":
                raise SignInFailedError("Operator aborted during sign-in.")
            _check_forbidden_host(str(self.page.url))

        already_in_luna = False
        ctx = getattr(self.page, "context", None)
        if ctx is not None:
            for p in ctx.pages:
                p_url = str(getattr(p, "url", "") or "").lower()
                if "premiumvision.com" in p_url and LUNA_TIMEOUT_HOST not in p_url:
                    self.page = p
                    self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
                    already_in_luna = True
                    break

        if not already_in_luna:
            self._click_target_24_mar_2023_link()
        self._select_target_store_if_prompted()
        self._check_portal_health_and_store()
        return {
            "is_retry": is_retry,
            "verification_observed": verification_observed,
            "landing_url": str(self.page.url),
        }

    def restart_from_internal_site(self) -> dict[str, Any]:
        """PAUSE POINT 2/3 (§1.2): Always restart from step 1, never refresh inside timed-out Luna."""
        return self.ensure_signed_in(is_retry=True)

    def begin_new_trials_order(self) -> None:
        """Navigate via New Order -> Trials (/PartnerOrderPortal/1/StoreOrder/Create) and reset row index."""
        self._check_portal_health_and_store()
        if self.selectors.new_order_menu_selector:
            try:
                self.page.locator(self.selectors.new_order_menu_selector).first.hover(timeout=1500)
                if not self._is_visible(self.selectors.trials_order_nav_selector):
                    self.page.locator(self.selectors.new_order_menu_selector).first.click(timeout=1500)
            except Exception:
                pass

        if self.selectors.trials_order_nav_selector and self._is_visible(
            self.selectors.trials_order_nav_selector
        ):
            self.page.locator(self.selectors.trials_order_nav_selector).first.click()
        else:
            fallback = self.page.locator("a[href*='/StoreOrder/Create']").first
            fallback.click()

        self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
        self._check_portal_health_and_store()
        self._row_index = 0
        self._entered_lines = []
        self._review_line_notices = []

    def check_order_history(
        self, request: TrialOrderRequest, lines: list[ExpandedOrderLine]
    ) -> list[OrderHistoryRecord]:
        """Check Luna Order History for open/confirmed duplicates before ordering (§2.5)."""
        self._check_portal_health_and_store()
        if self.selectors.order_history_nav_selector and "/history/search" not in str(
            getattr(self.page, "url", "")
        ).lower():
            self.page.locator(self.selectors.order_history_nav_selector).first.click()
            self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
            self._check_portal_health_and_store()

        # Filter Order History if search controls are present (confirmed on live portal)
        if (
            self.selectors.order_history_search_input_selector
            and self.selectors.order_history_search_button_selector
            and self._is_visible(self.selectors.order_history_search_input_selector)
        ):
            query = request.comments_value if request.order_type == "patient" else ""
            if query:
                self.page.locator(self.selectors.order_history_search_input_selector).first.fill(query)
                if self.selectors.order_history_trials_checkbox_selector and self._is_visible(
                    self.selectors.order_history_trials_checkbox_selector
                ):
                    try:
                        self.page.locator(
                            self.selectors.order_history_trials_checkbox_selector
                        ).first.check()
                    except Exception:
                        pass
                self.page.locator(self.selectors.order_history_search_button_selector).first.click()
                self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
                self._check_portal_health_and_store()

        records: list[OrderHistoryRecord] = []
        if self.selectors.order_history_row_selector:
            rows = self.page.locator(self.selectors.order_history_row_selector)
            for idx in range(rows.count()):
                row = rows.nth(idx)
                raw = row.inner_text()
                if not raw.strip() or ("order date" in raw.lower() and "order #" in raw.lower()):
                    continue
                conf_m = _CONFIRMATION_RE.search(raw)
                conf = conf_m.group(0) if conf_m else ""
                status = "cancelled" if "cancel" in raw.lower() else (
                    "shipped" if "shipped" in raw.lower() else "open"
                )
                comments = row.get_attribute("data-comments") or ""
                product = row.get_attribute("data-product") or ""
                power = row.get_attribute("data-power") or ""
                records.append(
                    OrderHistoryRecord(
                        confirmation=conf,
                        status=status,
                        comments=comments,
                        product_luna=product,
                        power_summary=power,
                        raw_text=raw,
                    )
                )

        # Navigate to New Order -> Trials (/PartnerOrderPortal/1/StoreOrder/Create) for line entry
        self.begin_new_trials_order()
        return records

    @staticmethod
    def _parse_opt_float(raw: str) -> float | None:
        s = str(raw).strip()
        if not s or s == "-":
            return None
        if s.lower() == "plano":
            return 0.0
        try:
            return float(s.replace("+", ""))
        except ValueError:
            return None

    def _select_exact_option(
        self,
        select_locator: Any,
        *,
        float_target: float | None = None,
        text_targets: tuple[str, ...] = (),
    ) -> bool:
        """Select an exact matching <option> by numeric equality or exact text; returns False if absent."""
        options = select_locator.evaluate(
            """sel => Array.from(sel.options || []).map(o => ({
                value: o.value,
                text: (o.text || '').trim()
            }))"""
        )
        if float_target is not None:
            for opt in options:
                for raw in (opt["value"], opt["text"]):
                    val = self._parse_opt_float(str(raw))
                    if val is not None and abs(val - float_target) < 1e-6:
                        select_locator.select_option(opt["value"])
                        return True
            return False

        norm_targets = {t.strip().lower() for t in text_targets if t is not None and t.strip()}
        for opt in options:
            if opt["value"].strip().lower() in norm_targets or opt["text"].strip().lower() in norm_targets:
                select_locator.select_option(opt["value"])
                return True
        return False

    def _wait_for_ajax_idle(self, settle_ms: int = 150) -> None:
        """Wait for fixed settle interval and any active jQuery AJAX requests to finish."""
        if settle_ms > 0:
            self.page.wait_for_timeout(settle_ms)
        try:
            self.page.wait_for_function(
                "() => typeof window.jQuery === 'undefined' || window.jQuery.active === 0",
                timeout=min(self.timeout_ms, 5000),
            )
        except Exception:
            pass

    def _read_row_state(self, row_idx: int) -> dict[str, str]:
        """Safely read current DOM input/select values for row `row_idx`."""
        selectors_map = {
            "ProductName": self.selectors.row_product_input_template.format(i=row_idx),
            "Quantity": self.selectors.row_qty_select_template.format(i=row_idx),
            "Power": self.selectors.row_sph_select_template.format(i=row_idx),
            "BaseCurve": self.selectors.row_bc_select_template.format(i=row_idx),
            "Diameter": self.selectors.row_dia_select_template.format(i=row_idx),
            "Cylinder": self.selectors.row_cyl_select_template.format(i=row_idx),
            "Axis": self.selectors.row_axis_select_template.format(i=row_idx),
            "Add": self.selectors.row_add_select_template.format(i=row_idx),
            "PatientName": self.selectors.row_comments_input_template.format(i=row_idx),
        }
        return self.page.evaluate(
            """mapping => {
                const out = {};
                for (const [key, sel] of Object.entries(mapping)) {
                    try {
                        const el = sel ? document.querySelector(sel) : null;
                        out[key] = el && el.value !== undefined && el.value !== null ? String(el.value) : "";
                    } catch (_) {
                        out[key] = "";
                    }
                }
                return out;
            }""",
            selectors_map,
        )

    def _row_matches_line(self, row_idx: int, line: ExpandedOrderLine) -> bool:
        """Return True iff row `row_idx` DOM values still match all parameters of `line`."""
        state = self._read_row_state(row_idx)
        if state.get("Quantity", "").strip() != str(line.quantity_lenses):
            return False

        sph_val = self._parse_opt_float(state.get("Power", ""))
        bc_val = self._parse_opt_float(state.get("BaseCurve", ""))
        dia_val = self._parse_opt_float(state.get("Diameter", ""))
        if sph_val is None or abs(sph_val - line.sph) >= 1e-6:
            return False
        if bc_val is None or abs(bc_val - line.bc) >= 1e-6:
            return False
        if dia_val is None or abs(dia_val - line.dia) >= 1e-6:
            return False

        cyl_sel = self.selectors.row_cyl_select_template.format(i=row_idx)
        if line.cyl is not None and self._is_visible(cyl_sel):
            cyl_val = self._parse_opt_float(state.get("Cylinder", ""))
            if cyl_val is None or abs(cyl_val - line.cyl) >= 1e-6:
                return False

        axis_sel = self.selectors.row_axis_select_template.format(i=row_idx)
        if line.axis is not None and self._is_visible(axis_sel):
            axis_raw = state.get("Axis", "").strip()
            axis_val = self._parse_opt_float(axis_raw)
            axis_str = format_axis_portal(line.axis, zero_padded=self.selectors.axis_zero_padded)
            if (axis_val is None or abs(axis_val - float(line.axis)) >= 1e-6) and axis_raw != axis_str:
                return False

        add_sel = self.selectors.row_add_select_template.format(i=row_idx)
        if line.add and self._is_visible(add_sel):
            if state.get("Add", "").strip().lower() != line.add.strip().lower():
                return False

        return True

    def _apply_row_dropdowns(
        self,
        row_idx: int,
        line: ExpandedOrderLine,
        product_input: Any,
    ) -> LunaOrderLineResult | None:
        """Select SPH, BC, DIA, CYL, Axis, Add, and Quantity LAST; returns failure result or None."""
        qty_sel = self.selectors.row_qty_select_template.format(i=row_idx)
        sph_sel = self.selectors.row_sph_select_template.format(i=row_idx)
        bc_sel = self.selectors.row_bc_select_template.format(i=row_idx)
        dia_sel = self.selectors.row_dia_select_template.format(i=row_idx)
        cyl_sel = self.selectors.row_cyl_select_template.format(i=row_idx)
        axis_sel = self.selectors.row_axis_select_template.format(i=row_idx)
        add_sel = self.selectors.row_add_select_template.format(i=row_idx)

        if not self._select_exact_option(self.page.locator(sph_sel).first, float_target=line.sph):
            product_input.fill("")
            return self._not_in_catalog_result(
                line,
                f"SPH {format_diopter(line.sph)} not in catalog for {line.product_rx}, no substitute ordered",
            )
        self._wait_for_ajax_idle(150)

        if not self._select_exact_option(self.page.locator(bc_sel).first, float_target=line.bc):
            product_input.fill("")
            return self._not_in_catalog_result(
                line,
                f"BC {format_bc(line.bc)} not in catalog for {line.product_rx}, no substitute ordered",
            )
        self._wait_for_ajax_idle(150)

        if not self._select_exact_option(self.page.locator(dia_sel).first, float_target=line.dia):
            product_input.fill("")
            return self._not_in_catalog_result(
                line,
                f"DIA {format_dia(line.dia)} not in catalog for {line.product_rx}, no substitute ordered",
            )
        self._wait_for_ajax_idle(150)

        if line.cyl is not None and self._is_visible(cyl_sel):
            if not self._select_exact_option(self.page.locator(cyl_sel).first, float_target=line.cyl):
                product_input.fill("")
                return self._not_in_catalog_result(
                    line,
                    f"CYL {format_diopter(line.cyl)} not in catalog for {line.product_rx}, no substitute ordered",
                )
            self._wait_for_ajax_idle(150)

        if line.axis is not None and self._is_visible(axis_sel):
            axis_str = format_axis_portal(line.axis, zero_padded=self.selectors.axis_zero_padded)
            if not self._select_exact_option(
                self.page.locator(axis_sel).first, float_target=float(line.axis), text_targets=(axis_str,)
            ):
                product_input.fill("")
                return self._not_in_catalog_result(
                    line,
                    f"Axis {axis_str} not in catalog for {line.product_rx}, no substitute ordered",
                )
            self._wait_for_ajax_idle(100)

        if line.add and self._is_visible(add_sel):
            if not self._select_exact_option(self.page.locator(add_sel).first, text_targets=(line.add,)):
                product_input.fill("")
                return self._not_in_catalog_result(
                    line,
                    f"Add {line.add} not in catalog for {line.product_rx}, no substitute ordered",
                )
            self._wait_for_ajax_idle(100)

        # Select Quantity LAST because Luna's cascading Rx dropdown AJAX resets QTY back to 0.
        if not self._select_exact_option(
            self.page.locator(qty_sel).first, text_targets=(str(line.quantity_lenses),)
        ):
            product_input.fill("")
            return self._not_in_catalog_result(
                line, f"quantity {line.quantity_lenses} unavailable for {line.product_rx}, no substitute ordered"
            )
        self._wait_for_ajax_idle(150)
        return None

    def _ensure_row_visible(self, row_idx: int) -> str:
        """Ensure Products[row_idx].ProductName is visible, clicking #addLensLink if needed."""
        product_sel = self.selectors.row_product_input_template.format(i=row_idx)
        if self._is_visible(product_sel):
            return product_sel
        if self.selectors.add_another_lens_button_selector and self._is_visible(
            self.selectors.add_another_lens_button_selector
        ):
            self.page.locator(self.selectors.add_another_lens_button_selector).first.click()
            self.page.locator(product_sel).first.wait_for(state="visible", timeout=self.timeout_ms)
            return product_sel
        raise PortalOrderError(f"Row {row_idx} ({product_sel}) is not visible and cannot add row.")

    def _not_in_catalog_result(self, line: ExpandedOrderLine, note: str) -> LunaOrderLineResult:
        return LunaOrderLineResult(
            product_luna=line.product_luna,
            product_rx=line.product_rx,
            eye=line.eye,
            sph=line.sph,
            cyl=line.cyl,
            axis=line.axis,
            add=line.add,
            bc=line.bc,
            dia=line.dia,
            quantity_lenses=line.quantity_lenses,
            comments=line.comments,
            status="not_in_catalog",
            note=note,
        )

    def enter_order_line(self, line: ExpandedOrderLine) -> LunaOrderLineResult:
        """Fill one Products[i] row on /StoreOrder/Create with exact catalog & Rx parameters (§2.1–§2.4)."""
        self._check_portal_health_and_store()
        if not line.product_luna:
            return self._not_in_catalog_result(
                line, line.catalog_blocked_reason or "not in the Luna catalog, no substitute ordered"
            )

        i = self._row_index
        product_sel = self._ensure_row_visible(i)
        product_input = self.page.locator(product_sel).first
        product_input.click()
        product_input.fill("")
        product_input.press_sequentially(line.product_luna, delay=15)
        # Trigger jQuery UI autocomplete listeners
        try:
            product_input.dispatch_event("input")
            product_input.dispatch_event("keyup")
        except Exception:
            pass

        items = self.page.locator(self.selectors.autocomplete_item_selector)
        try:
            items.first.wait_for(state="visible", timeout=3500)
        except Exception:
            pass

        self._check_portal_health_and_store()
        candidates: list[tuple[int, str]] = []
        for idx in range(items.count()):
            item_loc = items.nth(idx)
            try:
                if not item_loc.is_visible(timeout=200):
                    continue
                txt = item_loc.inner_text().strip()
            except Exception:
                continue
            if txt:
                candidates.append((idx, txt))

        if not candidates:
            product_input.fill("")
            return self._not_in_catalog_result(
                line, f"{line.product_rx} is not in the Luna catalog, no substitute ordered"
            )

        candidate_texts = [c[1] for c in candidates]
        chosen: tuple[int, str] | None = None
        if is_ambiguous_catalog_matches(
            line.product_luna, candidate_texts, is_multifocal_rx=bool(line.add)
        ):
            if self.interactive_pack_confirm and self.pause_callback is not None:
                numbered = "\n".join(
                    f"  {num}. {txt}" for num, txt in enumerate(candidate_texts, start=1)
                )
                resp = self.pause_callback(
                    f"Multiple Luna catalog listings matched '{line.product_luna}':\n{numbered}\n"
                    "Enter the number to pick (or press Enter to stop):"
                )
                if resp.strip().isdigit():
                    pick = int(resp.strip())
                    if 1 <= pick <= len(candidates):
                        chosen = candidates[pick - 1]
                if chosen is None:
                    raise AmbiguousCatalogListingError(
                        f"Ambiguous Luna catalog results for '{line.product_luna}': {candidate_texts} (§2.3)."
                    )
            else:
                raise AmbiguousCatalogListingError(
                    f"Ambiguous Luna catalog results for '{line.product_luna}': {candidate_texts} (§2.3)."
                )

        # Exact match selection (never substitute a different product)
        if chosen is None:
            norm_target = " ".join(line.product_luna.strip().lower().split())
            for idx, txt in candidates:
                if norm_target in " ".join(txt.lower().split()):
                    chosen = (idx, txt)
                    break

        if chosen is None:
            product_input.fill("")
            return self._not_in_catalog_result(
                line,
                f"exact match for {line.product_rx} not in the Luna catalog, no substitute ordered",
            )

        chosen_idx, chosen_text = chosen
        if self.selectors.catalog_discontinued_text.lower() in chosen_text.lower():
            product_input.fill("")
            return self._not_in_catalog_result(
                line, f"{line.product_rx} is discontinued in Luna, no substitute ordered"
            )

        pack_ok, pack_size = check_pack_size_is_single_lens(chosen_text)
        pack_note: str | None = None
        if not pack_ok and pack_size is not None:
            if pack_size in self.allowed_pack_sizes or line.confirmed_pack_size == pack_size:
                pack_note = f"pack size {pack_size}p allowed"
            elif self.interactive_pack_confirm and self.pause_callback is not None:
                total_lenses = line.quantity_lenses * pack_size
                resp = self.pause_callback(
                    f"Catalog listing '{chosen_text}' has pack size {pack_size}p (not 1p). "
                    f"Qty {line.quantity_lenses} pack(s) = {total_lenses} lenses. "
                    "Type 'ok' to proceed with this pack size, or Enter to pause/stop (§2.2):"
                )
                if resp.strip().lower() in {"ok", "yes", "y"}:
                    pack_note = f"pack size {pack_size}p confirmed by operator"
                else:
                    raise NonSinglePackSizeError(
                        f"Catalog listing '{chosen_text}' has pack size {pack_size}p (expected 1p) — operator declined (§2.2)."
                    )
            else:
                raise NonSinglePackSizeError(
                    f"Catalog listing '{chosen_text}' has pack size {pack_size}p (expected 1p) — pause for operator (§2.2)."
                )

        items.nth(chosen_idx).click()
        try:
            product_input.blur()
        except Exception:
            pass
        self._wait_for_ajax_idle(200)

        # Fill row parameter dropdowns — exact match only, never substitute (§0 & §2.1)
        sph_sel = self.selectors.row_sph_select_template.format(i=i)

        # Wait briefly for live Luna AJAX dropdowns to populate after clicking autocomplete
        try:
            self.page.wait_for_function(
                """sel => {
                    const el = document.querySelector(sel);
                    return !!el && el.options && el.options.length > 0;
                }""",
                arg=sph_sel,
                timeout=min(self.timeout_ms, 5000),
            )
        except Exception:
            pass
        self._wait_for_ajax_idle(150)

        # §2.4: Patient = '<last 2>,<first 2>', Stock = '' (NEVER '-S')
        # Set comments BEFORE selecting dropdowns so focusing comments cannot fire a late ProductName blur.
        comments_sel = self.selectors.row_comments_input_template.format(i=i)
        comments_loc = self.page.locator(comments_sel).first
        if comments_loc.input_value() != line.comments:
            comments_loc.fill(line.comments)

        err = self._apply_row_dropdowns(i, line, product_input)
        if err is not None:
            return err

        self._wait_for_ajax_idle(200)
        if not self._row_matches_line(i, line):
            self._wait_for_ajax_idle(300)
            err = self._apply_row_dropdowns(i, line, product_input)
            if err is not None:
                return err
            self._wait_for_ajax_idle(200)
            if not self._row_matches_line(i, line):
                raise PortalOrderError(
                    f"Row {i} parameters did not stick after selection: {self._read_row_state(i)}"
                )

        self._entered_lines.append((i, line))
        self._row_index += 1

        # Check pause conditions & any immediate stock/backorder indicators
        self._check_portal_health_and_store()
        if self._is_visible(self.selectors.doctor_override_modal_selector):
            prompt = self.page.locator(self.selectors.doctor_override_modal_selector).first.inner_text()
            raise DoctorOverrideRequiredError(
                f"Doctor override required by portal (§3.7): {prompt.strip()}"
            )

        is_low_stock = self._is_visible(self.selectors.low_stock_badge_selector)
        backorder_date: str | None = None
        note: str | None = None
        if self._is_visible(self.selectors.backorder_notice_selector):
            bo_text = self.page.locator(self.selectors.backorder_notice_selector).first.inner_text()
            backorder_date = _extract_backorder_date(bo_text) or "date unspecified"
            note = f"backordered, expected on {backorder_date}"

        if is_low_stock:
            low_note = "flagged Low Stock at ordering, ships when available, does not delay the rest"
            note = f"{low_note}; {note}" if note else low_note
        if pack_note:
            note = f"{note}; {pack_note}" if note else pack_note

        return LunaOrderLineResult(
            product_luna=chosen_text,
            product_rx=line.product_rx,
            eye=line.eye,
            sph=line.sph,
            cyl=line.cyl,
            axis=line.axis,
            add=line.add,
            bc=line.bc,
            dia=line.dia,
            quantity_lenses=line.quantity_lenses,
            comments=line.comments,
            status="low_stock" if is_low_stock else "ordered",
            note=note,
            backorder_expected_date=backorder_date,
        )

    def _inspect_review_page_notices(self) -> list[dict[str, str | None]]:
        """Read per-row Low Stock / backorder notices shown on /StoreOrder/Review (§3.4 & §3.5)."""
        notices: list[dict[str, str | None]] = []
        if not self.selectors.review_row_selector:
            return notices
        rows = self.page.locator(self.selectors.review_row_selector)
        for idx in range(rows.count()):
            row = rows.nth(idx)
            # Skip header rows (no <td> cells)
            if row.locator("td").count() == 0:
                continue
            txt = row.inner_text()
            low = "low stock" in txt.lower()
            bo_date = _extract_backorder_date(txt) if "back" in txt.lower() and "order" in txt.lower() else None
            notices.append(
                {
                    "low_stock": "true" if low else None,
                    "backorder_date": bo_date,
                }
            )
        return notices

    def _save_confirmation_snapshot(self, confirmation_pdf_path: Path | None) -> str | None:
        if confirmation_pdf_path is None:
            return None
        confirmation_pdf_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.page.pdf(path=str(confirmation_pdf_path))
            return str(confirmation_pdf_path)
        except Exception:
            # Headed Chromium does not support page.pdf(); save HTML snapshot as fallback
            html_fallback = confirmation_pdf_path.with_suffix(".html")
            html_fallback.write_text(self.page.content(), encoding="utf-8")
            return str(html_fallback)

    def submit_order(
        self,
        request: TrialOrderRequest,
        *,
        confirmation_pdf_path: Path | None = None,
    ) -> tuple[str, str | None]:
        """Set Economy shipping, enforce blank Order Note (§2.4), Review -> Place Order, check payment gate (§3.8)."""
        self._check_portal_health_and_store()
        self._review_line_notices = []

        # §2.4: Order note field (#Note) MUST remain blank on both order types (never '-S', no patient name)
        if self.selectors.order_note_input_selector:
            note_loc = self.page.locator(self.selectors.order_note_input_selector).first
            if note_loc.input_value() != "":
                note_loc.fill("")

        # §1.3 & §2.1: Economy shipping (#shippingMethod value="25" / label="Economy") to store 9669
        if self.selectors.shipping_select_selector:
            ship_loc = self.page.locator(self.selectors.shipping_select_selector).first
            if ship_loc.input_value() != self.selectors.shipping_economy_value:
                if not self._select_exact_option(
                    ship_loc,
                    text_targets=(self.selectors.shipping_economy_value, "Economy"),
                ):
                    ship_loc.select_option("Economy")
                self._wait_for_ajax_idle(150)

        # §3.7 & §3.8: Pause before Review if doctor override or payment approval appears
        if self._is_visible(self.selectors.doctor_override_modal_selector):
            prompt = self.page.locator(self.selectors.doctor_override_modal_selector).first.inner_text()
            raise DoctorOverrideRequiredError(
                f"Doctor override required before review (§3.7): {prompt.strip()}"
            )
        if self._is_visible(self.selectors.payment_approval_modal_selector):
            prompt = self.page.locator(self.selectors.payment_approval_modal_selector).first.inner_text()
            raise PaymentApprovalRequiredError(
                f"Payment approval dialog appeared (§3.8) — never approve automatically: {prompt.strip()}"
            )

        # Step 1: Create -> Review Order (#reviewOrderBtn -> /PartnerOrderPortal/1/StoreOrder/Review)
        if self.selectors.review_order_button_selector and self._is_visible(
            self.selectors.review_order_button_selector
        ):
            self._wait_for_ajax_idle(150)
            for row_idx, entered_line in self._entered_lines:
                if not self._row_matches_line(row_idx, entered_line):
                    row_product_loc = self.page.locator(
                        self.selectors.row_product_input_template.format(i=row_idx)
                    ).first
                    err = self._apply_row_dropdowns(row_idx, entered_line, row_product_loc)
                    if err is not None:
                        raise PortalOrderError(
                            f"Row {row_idx} could not be re-applied before Review Order: {err.note}"
                        )
                    self._wait_for_ajax_idle(200)
            pre_review_states = [self._read_row_state(idx) for idx, _ in self._entered_lines]
            self.page.locator(self.selectors.review_order_button_selector).first.click()
            self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
            if self.selectors.place_order_button_selector:
                try:
                    self.page.locator(self.selectors.place_order_button_selector).first.wait_for(
                        state="visible", timeout=self.timeout_ms
                    )
                except Exception as exc:
                    post_states = [self._read_row_state(idx) for idx, _ in self._entered_lines]
                    raise PortalOrderError(
                        f"Clicking Review Order did not advance to Order Review (url={self.page.url!r}); "
                        f"pre_review_states={pre_review_states}; post_states={post_states}; "
                        f"page_text={self.capture_raw_page_text()[:300]!r}"
                    ) from exc
            self._check_portal_health_and_store()
            self._review_line_notices = self._inspect_review_page_notices()

        # §3.7 & §3.8: Pause on Review page before Place Order if doctor override or payment approval appears
        if self._is_visible(self.selectors.doctor_override_modal_selector):
            prompt = self.page.locator(self.selectors.doctor_override_modal_selector).first.inner_text()
            raise DoctorOverrideRequiredError(
                f"Doctor override required on review (§3.7): {prompt.strip()}"
            )
        if self._is_visible(self.selectors.payment_approval_modal_selector):
            prompt = self.page.locator(self.selectors.payment_approval_modal_selector).first.inner_text()
            raise PaymentApprovalRequiredError(
                f"Payment approval dialog appeared (§3.8) — never approve automatically: {prompt.strip()}"
            )

        # --stop-at-review safety stop before clicking Place Order (#saveOrderBtn)
        if self.stop_at_review:
            review_path = (
                confirmation_pdf_path.with_name(
                    confirmation_pdf_path.stem + "-review" + confirmation_pdf_path.suffix
                )
                if confirmation_pdf_path is not None
                else None
            )
            saved_review = self._save_confirmation_snapshot(review_path)
            if self.pause_callback is not None:
                self.pause_callback(
                    "Stopped at Luna Order Review (--stop-at-review). Verify all lines, Comments, and "
                    "Economy shipping in the browser; Place Order (#saveOrderBtn) was NOT clicked. Press Enter to finish."
                )
            raise StoppedAtReviewNotice(
                "Stopped at Luna Order Review before clicking Place Order (--stop-at-review).",
                review_snapshot_path=saved_review,
            )

        # --confirm-before-submit interactive gate on Review before clicking Place Order
        if self.confirm_before_submit and self.pause_callback is not None:
            review_preview = self.capture_raw_page_text()[:1200]
            print(f"\n--- Luna Order Review Preview ---\n{review_preview}\n---------------------------------")
            resp = self.pause_callback(
                "On Luna Order Review. Verify lines, For Office Stock, Economy shipping, and Store 9669 above. "
                "Type 'place' to click Place Order (#saveOrderBtn), or press Enter to abort without submitting:"
            )
            if resp.strip().lower() != "place":
                review_path = (
                    confirmation_pdf_path.with_name(
                        confirmation_pdf_path.stem + "-review" + confirmation_pdf_path.suffix
                    )
                    if confirmation_pdf_path is not None
                    else None
                )
                saved_review = self._save_confirmation_snapshot(review_path)
                raise StoppedAtReviewNotice(
                    "Operator did not confirm 'place' on Order Review.",
                    review_snapshot_path=saved_review,
                )

        # Step 2: Click Place Order (#saveOrderBtn)
        self.page.locator(self.selectors.place_order_button_selector).first.click()
        self.page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
        self._check_portal_health_and_store()

        # Check again post-click in case modal triggers on submit
        if self._is_visible(self.selectors.payment_approval_modal_selector):
            prompt = self.page.locator(self.selectors.payment_approval_modal_selector).first.inner_text()
            raise PaymentApprovalRequiredError(
                f"Payment approval dialog appeared on submit (§3.8): {prompt.strip()}"
            )

        conf_text = ""
        if self.selectors.confirmation_number_selector and self._is_visible(
            self.selectors.confirmation_number_selector
        ):
            conf_text = self.page.locator(self.selectors.confirmation_number_selector).first.inner_text()
        else:
            conf_text = self.capture_raw_page_text()

        m = _CONFIRMATION_RE.search(conf_text)
        if not m:
            raise PortalOrderError(
                f"Order submitted but no PV######## confirmation number found on page: {conf_text[:200]!r}"
            )
        confirmation = m.group(0)
        saved_pdf = self._save_confirmation_snapshot(confirmation_pdf_path)
        return confirmation, saved_pdf


def _history_matches_order(
    record: OrderHistoryRecord,
    request: TrialOrderRequest,
    expanded_lines: list[ExpandedOrderLine],
) -> bool:
    """Check whether an open/confirmed Order History record duplicates this order (§2.5)."""
    if not record.is_open_or_confirmed:
        return False

    if request.order_type == "patient":
        expected_comment = request.comments_value.lower()
        if expected_comment and expected_comment in (record.comments or record.raw_text).lower():
            return True
        return False

    # Stock trial: match same product + power
    rec_prod = (record.product_luna or record.raw_text).lower()
    rec_power = (record.power_summary or record.raw_text).lower()
    for line in expanded_lines:
        if line.product_luna and line.product_luna.lower() in rec_prod:
            if line.power_summary.lower() in rec_power:
                return True
    return False


class TrialOrderBatchRunner:
    """Sequential, human-paced orchestrator enforcing every rule in SPEC.md (§0–§5)."""

    def __init__(
        self,
        backend: LunaPortalBackend,
        *,
        sheet_client: SjTrialsSheetClient | None = None,
        logger: RunLogger | None = None,
        pause_callback: Callable[[str], str] | None = None,
        human_delay_sec: float = 1.0,
        confirmations_dir: str | Path | None = None,
        default_order_date: date | None = None,
    ) -> None:
        self.backend = backend
        self.sheet_client = sheet_client
        self.logger = logger or RunLogger()
        self.pause_callback = pause_callback
        self.human_delay_sec = human_delay_sec
        self.confirmations_dir = Path(confirmations_dir) if confirmations_dir else None
        self.default_order_date = default_order_date

    def _apply_review_notices(
        self, ordered_lines: list[LunaOrderLineResult], flags: list[str]
    ) -> None:
        """Propagate Low Stock / Backorder notices observed on /StoreOrder/Review (§3.4 & §3.5)."""
        consume_notices = getattr(self.backend, "consume_review_line_notices", None)
        if not callable(consume_notices):
            return
        notices = consume_notices()
        for line_res, notice in zip(ordered_lines, notices):
            if notice.get("low_stock") and line_res.status != "low_stock":
                line_res.status = "low_stock"
                low_note = "flagged Low Stock at ordering, ships when available, does not delay the rest"
                line_res.note = f"{low_note}; {line_res.note}" if line_res.note else low_note
                if "low_stock" not in flags:
                    flags.append("low_stock")
            bo_date = notice.get("backorder_date")
            if bo_date and not line_res.backorder_expected_date:
                line_res.backorder_expected_date = bo_date
                bo_note = f"backordered, expected on {bo_date}"
                line_res.note = f"{line_res.note}; {bo_note}" if line_res.note else bo_note
                if "backordered" not in flags:
                    flags.append("backordered")

    def _ensure_signed_in_with_single_retry(self) -> None:
        """Sign in via internal site -> 24 Mar 2023 Target link. At most 1 retry (§0 & §3.1)."""
        for attempt in (1, 2):
            try:
                info = self.backend.ensure_signed_in(is_retry=(attempt == 2))
                self.logger.log_session_event("sign_in_ok", attempt=attempt, **info)
                return
            except (LunaTimeoutError, WrongPortalError, LunaUnreachableError) as exc:
                self.logger.log_session_event(
                    "sign_in_retry_needed", attempt=attempt, error=str(exc)
                )
                if attempt == 2:
                    raise SignInFailedError(
                        f"Luna sign-in/navigation failed twice (§3.1): {exc}"
                    ) from exc

    def _build_needs_review_result(
        self,
        request: TrialOrderRequest,
        order_dt: date,
        flags: list[str],
        *,
        lines: list[LunaOrderLineResult] | None = None,
        raw_portal_text: str | None = None,
    ) -> TrialOrderResult:
        line_results = lines or []
        ordered_cnt = sum(1 for ln in line_results if ln.status in {"ordered", "low_stock"})
        failed_cnt = len(line_results) - ordered_cnt
        lenses_total = sum(
            ln.quantity_lenses for ln in line_results if ln.status in {"ordered", "low_stock"}
        )
        res = TrialOrderResult(
            order_type=request.order_type,
            patient=request.patient_display_name,
            patient_number=request.patient_number if request.order_type == "patient" else None,
            order_date=order_dt.isoformat(),
            confirmation=None,
            store=EXPECTED_STORE_ID,
            shipping="Economy",
            lines=line_results,
            lines_ordered=ordered_cnt,
            lines_failed=failed_cnt,
            lenses_total=lenses_total,
            sheet_row=None,
            sheet_row_added=False,
            status="needs_review",
            flags=flags,
            raw_portal_text=raw_portal_text,
        )
        res.confirmation_message = format_confirmation_message(
            res,
            order_date=order_dt,
            instructions=request.instructions,
            quantity_pairs=request.quantity_pairs,
        )
        return res

    def _process_single_order(
        self, request: TrialOrderRequest, *, order_dt: date
    ) -> TrialOrderResult:
        if not request.instruction_source or not request.instruction_source.strip():
            raise MissingInstructionError(
                "Refusing to place order without an explicit instruction_source from David (§0)."
            )

        # §3.15: Ambiguous quantity -> pause / needs_review
        if request.quantity_ambiguous or any(ln.quantity_unit_ambiguous for ln in request.lines):
            if self.pause_callback:
                self.pause_callback(
                    f"Quantity is ambiguous for {request.patient_display_name or 'stock order'} (§3.15). "
                    "Clarify pairs vs lenses vs boxes before ordering."
                )
            return self._build_needs_review_result(
                request, order_dt, ["quantity_unclear"]
            )

        try:
            expanded_lines = expand_order_lines(request)
        except ValueError as exc:
            return self._build_needs_review_result(
                request, order_dt, ["quantity_unclear"], raw_portal_text=str(exc)
            )

        # §2.5 Pre-order duplicate check 1: Luna Order History
        history = self.backend.check_order_history(request, expanded_lines)
        matching_history = [
            rec for rec in history if _history_matches_order(rec, request, expanded_lines)
        ]
        if matching_history:
            if self.pause_callback:
                confs = ", ".join(r.confirmation or "(open)" for r in matching_history)
                self.pause_callback(
                    f"Possible duplicate order in Luna Order History ({confs}) for "
                    f"{request.patient_display_name or 'stock order'} (§2.5, §3.9)."
                )
            return self._build_needs_review_result(
                request,
                order_dt,
                ["duplicate_check_paused", "duplicate_in_luna_history"],
            )

        # §2.5 Pre-order duplicate check 2: SJ Trials sheet active row (patient trials only)
        if request.order_type == "patient" and self.sheet_client is not None:
            preview_lines = [
                LunaOrderLineResult(
                    product_luna=el.product_luna,
                    product_rx=el.product_rx,
                    eye=el.eye,
                    sph=el.sph,
                    cyl=el.cyl,
                    axis=el.axis,
                    add=el.add,
                    bc=el.bc,
                    dia=el.dia,
                    quantity_lenses=el.quantity_lenses,
                    comments=el.comments,
                    status="ordered",
                )
                for el in expanded_lines
                if el.catalog_blocked_reason is None
            ]
            preview_lenses_cell = format_sheet_lenses_cell(preview_lines)
            existing_rows = self.sheet_client.read_all_rows()
            active_dups = find_active_duplicate_sheet_rows(
                existing_rows,
                last_name=request.patient_last_name or "",
                first_name=request.patient_first_name or "",
                lenses_text=preview_lenses_cell,
            )
            if active_dups:
                if self.pause_callback:
                    row_nums = ", ".join(str(r.row_number) for r in active_dups)
                    self.pause_callback(
                        f"Active SJ Trials sheet row(s) {row_nums} already exist for "
                        f"{request.patient_display_name} with same lens/powers (§2.5, §3.12)."
                    )
                return self._build_needs_review_result(
                    request,
                    order_dt,
                    ["duplicate_check_paused", "duplicate_active_sheet_row"],
                )

        # Enter lines sequentially (§0, §3.3, §3.4, §3.5, §3.14)
        line_results: list[LunaOrderLineResult] = []
        flags: list[str] = []
        relogin_used = False

        idx = 0
        while idx < len(expanded_lines):
            line = expanded_lines[idx]
            if line.catalog_blocked_reason:
                line_results.append(
                    LunaOrderLineResult(
                        product_luna=None,
                        product_rx=line.product_rx,
                        eye=line.eye,
                        sph=line.sph,
                        cyl=line.cyl,
                        axis=line.axis,
                        add=line.add,
                        bc=line.bc,
                        dia=line.dia,
                        quantity_lenses=line.quantity_lenses,
                        comments=line.comments,
                        status="not_in_catalog",
                        note=line.catalog_blocked_reason,
                    )
                )
                idx += 1
                continue

            try:
                res_line = self.backend.enter_order_line(line)
                line_results.append(res_line)
                if res_line.status == "low_stock" and "low_stock" not in flags:
                    flags.append("low_stock")
                if res_line.backorder_expected_date and "backordered" not in flags:
                    flags.append("backordered")
                idx += 1
            except LunaTimeoutError as exc:
                # PAUSE POINT 3 (§1.2): restart ONCE from internal site, resume next unentered line
                if relogin_used:
                    flags.append("session_expired_twice")
                    return self._build_needs_review_result(
                        request,
                        order_dt,
                        flags,
                        lines=line_results,
                        raw_portal_text=str(exc),
                    )
                relogin_used = True
                self.logger.log_session_event("mid_order_timeout_restart", line_index=idx)
                self.backend.restart_from_internal_site()
                # Retry this same unentered line (do NOT re-submit already-entered lines)
            except DoctorOverrideRequiredError as exc:
                flags.append("doctor_override_paused")
                if self.pause_callback:
                    self.pause_callback(str(exc))
                return self._build_needs_review_result(
                    request,
                    order_dt,
                    flags,
                    lines=line_results,
                    raw_portal_text=str(exc),
                )
            except AmbiguousCatalogListingError as exc:
                flags.append("ambiguous_catalog_listing")
                if self.pause_callback:
                    self.pause_callback(str(exc))
                line_results.append(
                    LunaOrderLineResult(
                        product_luna=line.product_luna,
                        product_rx=line.product_rx,
                        eye=line.eye,
                        sph=line.sph,
                        cyl=line.cyl,
                        axis=line.axis,
                        add=line.add,
                        bc=line.bc,
                        dia=line.dia,
                        quantity_lenses=line.quantity_lenses,
                        comments=line.comments,
                        status="needs_review",
                        note=str(exc),
                    )
                )
                idx += 1
            except NonSinglePackSizeError as exc:
                flags.append("non_1p_pack_size")
                if self.pause_callback:
                    self.pause_callback(str(exc))
                line_results.append(
                    LunaOrderLineResult(
                        product_luna=line.product_luna,
                        product_rx=line.product_rx,
                        eye=line.eye,
                        sph=line.sph,
                        cyl=line.cyl,
                        axis=line.axis,
                        add=line.add,
                        bc=line.bc,
                        dia=line.dia,
                        quantity_lenses=line.quantity_lenses,
                        comments=line.comments,
                        status="needs_review",
                        note=str(exc),
                    )
                )
                idx += 1
            except PortalOrderError as exc:
                flags.append("portal_error_line_needs_review")
                line_results.append(
                    LunaOrderLineResult(
                        product_luna=line.product_luna,
                        product_rx=line.product_rx,
                        eye=line.eye,
                        sph=line.sph,
                        cyl=line.cyl,
                        axis=line.axis,
                        add=line.add,
                        bc=line.bc,
                        dia=line.dia,
                        quantity_lenses=line.quantity_lenses,
                        comments=line.comments,
                        status="needs_review",
                        note=str(exc),
                    )
                )
                idx += 1

        ordered_lines = [ln for ln in line_results if ln.status in {"ordered", "low_stock"}]
        failed_lines = [ln for ln in line_results if ln.status not in {"ordered", "low_stock"}]

        if not ordered_lines:
            flags.append("no_lines_ordered")
            return self._build_needs_review_result(
                request,
                order_dt,
                flags,
                lines=line_results,
                raw_portal_text=self.backend.capture_raw_page_text(),
            )

        # Submit the order for all lines that succeeded (§3.14 partial order completion)
        pdf_path: Path | None = None
        if self.confirmations_dir is not None:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            pdf_path = self.confirmations_dir / f"trial-order-{ts}.pdf"

        try:
            confirmation, saved_pdf = self.backend.submit_order(
                request, confirmation_pdf_path=pdf_path
            )
        except StoppedAtReviewNotice as exc:
            self._apply_review_notices(ordered_lines, flags)
            flags.append("stopped_at_review")
            res = self._build_needs_review_result(
                request,
                order_dt,
                flags,
                lines=line_results,
                raw_portal_text=str(exc),
            )
            res.confirmation_pdf_path = exc.review_snapshot_path
            res.confirmation_message = (
                "Stopped on Luna Order Review (--stop-at-review) — order was not submitted "
                "and no SJ Trials sheet row was added."
            )
            return res
        except PaymentApprovalRequiredError as exc:
            flags.append("payment_approval_paused")
            if self.pause_callback:
                self.pause_callback(str(exc))
            return self._build_needs_review_result(
                request,
                order_dt,
                flags,
                lines=line_results,
                raw_portal_text=str(exc),
            )
        except DoctorOverrideRequiredError as exc:
            flags.append("doctor_override_paused")
            if self.pause_callback:
                self.pause_callback(str(exc))
            return self._build_needs_review_result(
                request,
                order_dt,
                flags,
                lines=line_results,
                raw_portal_text=str(exc),
            )

        self._apply_review_notices(ordered_lines, flags)

        # §4.2 SJ Trials sheet entry — patient trials ONLY (stock orders NEVER entered)
        sheet_row_num: int | None = None
        sheet_row_added = False
        if request.order_type == "patient" and self.sheet_client is not None:
            next_row = self.sheet_client.find_next_blank_row()
            row_record = build_sheet_row_record(
                row_number=next_row,
                order_date=order_dt,
                request=request,
                lines=line_results,
            )
            try:
                write_and_verify_sheet_row(self.sheet_client, row_record)
                sheet_row_num = next_row
                sheet_row_added = True
            except SheetReadBackMismatchError as exc:
                flags.append("sheet_readback_mismatch")
                self.logger.log_session_event("sheet_readback_error", error=str(exc))

        lenses_total = sum(ln.quantity_lenses for ln in ordered_lines)
        overall_status = "completed" if not failed_lines else "partial"

        result = TrialOrderResult(
            order_type=request.order_type,
            patient=request.patient_display_name,
            patient_number=request.patient_number if request.order_type == "patient" else None,
            order_date=order_dt.isoformat(),
            confirmation=confirmation,
            store=EXPECTED_STORE_ID,
            shipping="Economy",
            lines=line_results,
            lines_ordered=len(ordered_lines),
            lines_failed=len(failed_lines),
            lenses_total=lenses_total,
            sheet_row=sheet_row_num,
            sheet_row_added=sheet_row_added,
            status=overall_status,
            flags=flags,
            confirmation_pdf_path=saved_pdf,
        )
        result.confirmation_message = format_confirmation_message(
            result,
            order_date=order_dt,
            instructions=request.instructions,
            quantity_pairs=request.quantity_pairs,
        )
        return result

    def run_batch(self, requests: list[TrialOrderRequest]) -> list[TrialOrderResult]:
        """Process orders sequentially, one at a time, in a single Luna session (§0)."""
        if not requests:
            return []

        self._ensure_signed_in_with_single_retry()
        results: list[TrialOrderResult] = []

        for idx, req in enumerate(requests):
            t0 = time.monotonic()
            order_dt = req.order_date or self.default_order_date or date.today()
            res = self._process_single_order(req, order_dt=order_dt)
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            self.logger.log_order(
                OrderRunLogEntry(
                    timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    instruction_source=req.instruction_source,
                    order_type=req.order_type,
                    result=res,
                    elapsed_ms=elapsed_ms,
                )
            )
            results.append(res)

            if self.human_delay_sec > 0 and idx < len(requests) - 1:
                time.sleep(self.human_delay_sec)

        return results


def _snapshot_discovery_tabs(context: Any) -> list[dict[str, Any]]:
    """Collect URLs, titles, trial links, and interactive DOM elements across all tabs & frames."""
    tabs: list[dict[str, Any]] = []
    for tab_idx, p in enumerate(context.pages):
        try:
            title = p.title()
        except Exception:
            title = ""
        try:
            body_preview = (p.locator("body").inner_text(timeout=2000) or "")[:800]
        except Exception:
            body_preview = ""

        frames_data: list[dict[str, Any]] = []
        for frame_idx, frame in enumerate(p.frames):
            try:
                frame_info = frame.evaluate(
                    """() => {
                        const labelFor = (el) => {
                            if (el.id) {
                                const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                                if (lbl) return (lbl.innerText || '').trim();
                            }
                            const parentLbl = el.closest('label');
                            return parentLbl ? (parentLbl.innerText || '').trim() : '';
                        };
                        const isVisible = (el) => {
                            const rect = el.getBoundingClientRect();
                            const style = window.getComputedStyle(el);
                            return style.visibility !== 'hidden' && style.display !== 'none' && (rect.width > 0 || rect.height > 0);
                        };
                        const trialLinks = Array.from(document.querySelectorAll('a'))
                            .filter(a => (a.innerText || '').includes('Order Trial Contact Lenses'))
                            .map(a => {
                                let node = a;
                                const ancestors = [];
                                for (let i = 0; i < 3 && node && node.parentElement; i++) {
                                    node = node.parentElement;
                                    ancestors.push((node.innerText || '').trim().slice(0, 200));
                                }
                                return {
                                    text: (a.innerText || '').trim(),
                                    href: a.getAttribute('href') || '',
                                    target: a.getAttribute('target') || '',
                                    ancestor_text: ancestors[ancestors.length - 1] || ancestors[0] || ''
                                };
                            });
                        const elements = Array.from(
                            document.querySelectorAll("input, select, textarea, button, a, [role='tab'], [role='button']")
                        ).slice(0, 200).map(el => {
                            const item = {
                                tag: el.tagName.toLowerCase(),
                                id: el.id || '',
                                name: el.getAttribute('name') || '',
                                type: el.getAttribute('type') || '',
                                role: el.getAttribute('role') || '',
                                ariaLabel: el.getAttribute('aria-label') || '',
                                placeholder: el.getAttribute('placeholder') || '',
                                labelText: labelFor(el),
                                text: (el.innerText || '').trim().slice(0, 80),
                                href: el.getAttribute('href') || '',
                                visible: isVisible(el),
                            };
                            if (el.tagName.toLowerCase() === 'select') {
                                item.options = Array.from(el.options || []).slice(0, 20).map(o => ({
                                    value: o.value,
                                    text: (o.text || '').trim()
                                }));
                            }
                            return item;
                        });
                        return { trialLinks, elements };
                    }"""
                )
            except Exception as exc:
                frame_info = {"error": str(exc), "trialLinks": [], "elements": []}

            frames_data.append(
                {
                    "frame_index": frame_idx,
                    "frame_url": frame.url,
                    "trial_links": frame_info.get("trialLinks", []),
                    "elements": frame_info.get("elements", []),
                }
            )

        tabs.append(
            {
                "tab_index": tab_idx,
                "url": p.url,
                "title": title,
                "body_preview": body_preview,
                "frames": frames_data,
            }
        )
    return tabs


def run_supervised_discovery(profile_dir: str | Path | None = None) -> None:
    """Supervised first-live-run helper (§5) — inspects [TO CONFIRM] items without submitting orders."""
    from playwright.sync_api import sync_playwright

    print("=" * 78)
    print("Luna Contact Lens Trial Ordering — Supervised First-Live-Run Discovery (§5)")
    print("=" * 78)
    print("1. Opening Luxottica EyeCare internal site (NEVER b2clogin.com / Microsoft).")
    print("2. Sign in with your saved Luxottica vault credentials.")
    print(f"3. Click the '{TARGET_LINK_TEXT}' link dated '{TARGET_LINK_DATE}' (NOT '{PEARLE_LINK_DATE}').")
    print("4. Confirm Target Optical store 9669 loads — ZERO orders will be submitted.\n")

    runs_dir = Path("runs")
    runs_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        if profile_dir:
            profile_path = Path(profile_dir)
            profile_path.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_path),
                headless=False,
            )
            page = context.pages[0] if context.pages else context.new_page()
            close_target: Any = context
        else:
            browser = pw.chromium.launch(headless=False)
            context = browser.new_context()
            page = context.new_page()
            close_target = browser
        try:
            page.goto(LUXOTTICA_INTERNAL_URL, timeout=30_000)
            step = 1
            while True:
                resp = input(
                    "Press Enter to snapshot ALL open browser tabs (or type 'done' to close browser): "
                )
                if resp.strip().lower() in {"done", "q", "quit"}:
                    break

                tabs_snapshot = _snapshot_discovery_tabs(context)
                snap_path = runs_dir / f"discovery_step_{step}.json"
                snap_path.write_text(json.dumps(tabs_snapshot, indent=2), encoding="utf-8")

                print(f"\n--- Discovery Step {step} ({len(tabs_snapshot)} open tab(s)) ---")
                for tab in tabs_snapshot:
                    total_elems = sum(len(f.get("elements", [])) for f in tab["frames"])
                    print(
                        f"  [Tab {tab['tab_index']}] {tab['url']} | title={tab['title']!r} | elements={total_elems}"
                    )
                    for fr in tab["frames"]:
                        if fr.get("trial_links"):
                            print(f"    trial_links (frame {fr['frame_index']}): {fr['trial_links']}")
                print(f"  Saved snapshot: {snap_path}")
                print("\n[TO CONFIRM] Checklist (§5):")
                print("  - Exact Luna Search/order page labels and form field selectors (§1.3)")
                print("  - Whether axis expects '20' or '020' (§2.1)")
                print("  - What the 'Direct (no merge)' control is (§1.3)")
                print("  - Whether blank Comments on stock orders produces 'For Office Stock' (§2.4)\n")
                step += 1
        finally:
            close_target.close()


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
