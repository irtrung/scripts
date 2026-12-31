"""Portal URLs and DOM selectors for EyeMed provider portal (§1 & §2).

IMPORTANT (§1.3 & §5):
Items marked [TO CONFIRM] must be verified by direct observation during the first
supervised live run (`python3 verify_eyemed.py --discover`) and updated here and in
SPEC.md before unattended batch runs. Never guess live portal selectors.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class PortalSelectors:
    """Isolated selector configuration for EyeMed provider portal & offline DOM tests."""

    start_url: str = "https://claims.eyemedvisioncare.com/claims/loginForm.emvc"

    # Confirmed on supervised live runs (§1.1, §1.2, §1.3, §2.1, §2.2, §2.3)
    confirmed_on_live_run: bool = True

    # §1.2 / §3.1 auth & error detection
    login_form_selector: str = (
        "input[type='password'], form[action*='login' i], input[name*='user' i]"
    )
    two_factor_selector: str = (
        "[data-testid*='mfa' i], [id*='otp' i], input[name*='code' i], input[autocomplete='one-time-code']"
    )
    no_active_associations_text: str = "You currently have no active associations"
    logout_selector: str = "a[href='/claims/logoutConfirmation.emvc'], a:has-text('Log Out'), a:has-text('Logout'), button:has-text('Log Out'), button:has-text('Sign Out')"
    cookie_accept_selector: str = "button:has-text('ACCEPT COOKIES')"
    modal_overlay_selector: str = ".ui-widget-overlay, .ui-dialog:visible"
    extended_search_no_selector: str = (
        ".ui-dialog:visible button:has-text('No'), "
        ".ui-dialog:visible input[value='No' i], "
        ".ui-dialog:visible a:has-text('No'), "
        ".ui-dialog:visible .ui-dialog-titlebar-close"
    )
    modal_ok_selector: str = (
        ".ui-dialog:visible button:has-text('Ok'), "
        ".ui-dialog:visible input[value='Ok' i], "
        ".ui-dialog:visible a:has-text('Ok')"
    )

    # Confirmed §1.3: signing in lands on membersearch.emvc; 'Members' nav link returns to it
    eligibility_nav_selector: str | None = "a[href='membersearch.emvc']"
    member_id_tab_selector: str = "a[href*='searchType=MEMBERID']"
    name_dob_tab_selector: str = "a[href='membersearch.emvc']"

    # Confirmed §1.3 & §2.1: Name/DOB tab & Member ID tab
    dos_input_selector: str = "#dateOfService"
    member_id_input_selector: str = "#memberId"
    first_name_input_selector: str = "#firstName"
    last_name_input_selector: str = "#lastName"
    dob_input_selector: str = "#dob"
    search_submit_selector: str = "input[name='_eventId_search']"
    new_search_selector: str = "a[href='membersearch.emvc']"

    # Confirmed §2.2 & §3.12: Search results state & rows
    loading_spinner_selector: str = ".spinner, .loading, [aria-busy='true']"
    results_container_selector: str = "table.rows-table, h1:has-text('Member Details'), .alert, .error, .message, :text('Member not found'), :text('No active members were found')"
    no_results_selector: str = ".no-results, .empty, .dataTables_empty, :text('Member not found'), :text('No active members were found')"
    result_row_selector: str = "table.rows-table tbody tr"
    row_first_name_selector: str = ""
    row_last_name_selector: str = ""
    row_dob_selector: str = ""
    row_member_id_selector: str = ""
    row_plan_name_selector: str = ""
    row_status_selector: str = ""
    row_open_detail_selector: str = ""

    # Confirmed §2.3: EyeMed Spring Web Flow Member Details & Routine/Medical/Additional Purchase tabs
    provider_select_selector: str = "#selectedPal, #providerSelect, select[name='provIdx']"
    location_select_selector: str = "#selectedLocIdx"
    member_details_heading_selector: str = "h1:has-text('Member Details')"
    info_table_selector: str = "table.info-table"
    service_elig_table_selector: str = "table#facetsElig"
    benefits_table_selector: str = "table.member-benefits-table"
    show_benefits_link_selector: str = (
        "a:has-text('Show Member Benefits'), button:has-text('Show Member Benefits'), input[value*='Show Member Benefits' i]"
    )
    related_members_table_selector: str = "table#related-members"

    detail_container_selector: str = "h1:has-text('Member Details'), table.member-benefits-table"
    routine_tab_selector: str = "li[role='tab']:has-text('Routine')"
    # DO NOT click Medical or Additional Purchase tabs (§2.3) — presence check only!
    medical_tab_selector: str = (
        "li[role='tab']:has-text('Medical'), "
        "a[role='tab']:has-text('Medical'), "
        "ul.ui-tabs-nav li:has-text('Medical'), "
        "a.ui-tabs-anchor:has-text('Medical'), "
        "button[role='tab']:has-text('Medical')"
    )
    additional_purchase_tab_selector: str = "li[role='tab']:has-text('Additional Purchase')"
    back_to_results_selector: str = ""

    # [TO CONFIRM §2.3] Routine tab benefit field selectors
    detail_plan_name_selector: str = ""
    detail_member_id_selector: str = ""
    detail_group_selector: str = ""
    detail_network_access_selector: str = ""
    detail_benefit_level_selector: str = ""
    detail_subscriber_selector: str = ""
    detail_address_selector: str = ""
    detail_plan_status_selector: str = ""

    detail_exam_eligible_selector: str = ""
    detail_exam_copay_selector: str = ""
    detail_exam_frequency_selector: str = ""
    detail_exam_next_eligible_selector: str = ""

    detail_cle_standard_selector: str = ""
    detail_cle_premium_selector: str = ""

    detail_frame_text_selector: str = ""
    detail_frame_eligible_selector: str = ""
    detail_frame_next_eligible_selector: str = ""

    detail_sv_text_selector: str = ""
    detail_sv_eligible_selector: str = ""
    detail_sv_next_eligible_selector: str = ""

    detail_contacts_text_selector: str = ""
    detail_contacts_conventional_selector: str = ""
    detail_contacts_disposable_selector: str = ""
    detail_contacts_med_necessary_selector: str = ""
    detail_contacts_eligible_selector: str = ""
    detail_contacts_next_eligible_selector: str = ""

    detail_retinal_imaging_selector: str = ""

    detail_declining_starting_selector: str = ""
    detail_declining_remaining_selector: str = ""
    detail_declining_eligible_date_selector: str = ""
    detail_declining_shared_cle_selector: str = ""


DEFAULT_LIVE_SELECTORS = PortalSelectors()
