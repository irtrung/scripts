"""Portal URLs and DOM selectors for Luxottica Internal -> Luna Partner Order Portal (§1 & §2).

All [TO CONFIRM] selectors and behaviors from §1.3, §2.1, §2.4, and §5 were confirmed
via supervised live discovery (`python3 order_cl_trials.py --discover`) on 2026-12-01.
"""

from __future__ import annotations

from dataclasses import dataclass

# §1.2 Mandatory entry route — NEVER start at Premium Vision login or Microsoft b2clogin.com
LUXOTTICA_INTERNAL_URL = "https://luxotticaeyecare.luxottica.com/dal/internal/"
LUXOTTICA_INTERNAL_SEARCH_URL = "https://luxotticaeyecare.luxottica.com/dal/internal/search/?q=order"
LUXOTTICA_LOGIN_URL = (
    "https://luxotticaeyecare.luxottica.com/dynamic/action/dal/internal-login/login/6176/login/"
)
FORBIDDEN_LOGIN_HOSTS = ("b2clogin.com", "login.microsoftonline.com")

# §1.2 Exact link discrimination on internal site (live site renders full month names)
TARGET_LINK_TEXT = "Order Trial Contact Lenses"
TARGET_LINK_DATE = "24 March 2023"  # Target portal (store 9669) — USE THIS ONE
PEARLE_LINK_DATE = "28 April 2023"  # Pearle portal (no store 9669) — NEVER USE
TARGET_LINK_DATES = ("24 March 2023", "24 Mar 2023")
PEARLE_LINK_DATES = ("28 April 2023", "28 Apr 2023")

EXPECTED_LUNA_SSO_URL_PREFIX = (
    "https://luxotticaeyecare.luxottica.com/api/ssojwt"
    "?url=https%3A%2F%2Ftarget.premiumvision.com%2FPartnerOrderPortal%2F1%2FSearch"
)
EXPECTED_TARGET_HOST = "target.premiumvision.com"
EXPECTED_LUNA_HOST = "www.premiumvision.com"
LUNA_TIMEOUT_HOST = "login.premiumvision.com"
LUNA_TRIALS_CREATE_PATH = "/PartnerOrderPortal/1/StoreOrder/Create"
LUNA_HISTORY_PATH = "/PartnerOrderPortal/1/History/Search"
EXPECTED_STORE_ID = "9669"

# §4.2 SJ Trials Google Sheet
SJ_TRIALS_SHEET_URL = (
    "https://docs.google.com/spreadsheets/d/14uoU5TLUMIcMyyQ2LHejmL7kGQxwjCjVAAPS_RLGsDc/edit"
)


@dataclass(slots=True)
class LunaPortalSelectors:
    """Isolated selector configuration for Luxottica internal site, Luna portal, and DOM tests."""

    internal_start_url: str = LUXOTTICA_INTERNAL_URL
    internal_search_url: str = LUXOTTICA_INTERNAL_SEARCH_URL
    internal_login_url: str = LUXOTTICA_LOGIN_URL

    # Confirmed via supervised live discovery (§5)
    confirmed_on_live_run: bool = True

    # Confirmed §2.1: Luna Products[i].Axis select uses unpadded integers ("10", "20", ..., "180")
    axis_zero_padded: bool = False

    # Confirmed §2.4: leaving Products[i].PatientName blank displays "For Office Stock" on Review
    stock_comments_blank_confirmed: bool = True

    # §1.2 Auth & portal guards
    login_form_selector: str = "input[type='password'], form[action*='login' i]"
    verification_challenge_selector: str = (
        "[data-testid*='mfa' i], [id*='otp' i], input[name*='code' i], input[autocomplete='one-time-code']"
    )
    internal_trial_link_container_selector: str = "a, li, tr, div"
    luna_timeout_text: str = "timed out"
    pearle_indicator_text: str = "pearle"
    target_store_indicator_text: str = "9669"
    location_select_selector: str = "#locationSelect"

    # Confirmed §1.3 Navigation: Order History & New Order -> Trials
    order_history_nav_selector: str = "a[href='/PartnerOrderPortal/1/History/Search']"
    new_order_menu_selector: str = "#newOrderMenu"
    trials_order_nav_selector: str = "#PlaceStoreStockOrder"

    # Confirmed §1.3 Order History search & table
    order_history_search_input_selector: str = "#OrderNumberOrPersonName"
    order_history_trials_checkbox_selector: str = "#orderType2"
    order_history_search_button_selector: str = "#searchButton"
    order_history_row_selector: str = "table tbody tr"

    # Confirmed §1.3 & §2.1 Multi-row Trials order form (/PartnerOrderPortal/1/StoreOrder/Create)
    row_product_input_template: str = "input[name='Products[{i}].ProductName']"
    row_qty_select_template: str = "select[name='Products[{i}].Quantity']"
    row_sph_select_template: str = "select[name='Products[{i}].Power']"
    row_bc_select_template: str = "select[name='Products[{i}].BaseCurve']"
    row_dia_select_template: str = "select[name='Products[{i}].Diameter']"
    row_cyl_select_template: str = "select[name='Products[{i}].Cylinder']"
    row_axis_select_template: str = "select[name='Products[{i}].Axis']"
    row_add_select_template: str = "select[name='Products[{i}].Add'], select[name='Products[{i}].Addition']"
    row_comments_input_template: str = "input[name='Products[{i}].PatientName']"

    autocomplete_item_selector: str = "ul.ui-autocomplete li a"
    catalog_discontinued_text: str = "discontinued"
    add_another_lens_button_selector: str = "#addLensLink"
    check_stock_button_selector: str = "#checkStockBtn"

    # Confirmed §1.3 & §2.4 Order-level controls (Create -> Review -> Place Order)
    order_note_input_selector: str = "#Note"  # MUST remain blank (§2.4)
    shipping_select_selector: str = "#shippingMethod"  # value="25" ("Economy")
    shipping_economy_value: str = "25"
    review_order_button_selector: str = "#reviewOrderBtn"
    edit_order_button_selector: str = "#backBtn"
    place_order_button_selector: str = "#saveOrderBtn"
    review_row_selector: str = "table tbody tr"

    # §3.4, §3.5, §3.7, §3.8 status/modal detectors
    low_stock_badge_selector: str = ""
    backorder_notice_selector: str = ""
    doctor_override_modal_selector: str = ""
    payment_approval_modal_selector: str = ""
    confirmation_number_selector: str = ""


DEFAULT_LIVE_SELECTORS = LunaPortalSelectors()
