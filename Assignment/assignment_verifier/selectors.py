"""Portal URLs and DOM selectors for Luxottica Vision Care Portal (VCP) & Eyefinity fallback (§1, §2, §5).

IMPORTANT (§5):
Items marked [TO CONFIRM] must be verified by direct observation during the first
supervised live run (`python3 verify_assignment.py --discover`) and updated here and in
SPEC.md before unattended batch runs. Never guess live portal selectors.
"""

from __future__ import annotations

from dataclasses import dataclass

ASSIGNMENT_GROUP_LOOKUP_URL = (
    "https://claims.eyemedvisioncare.com/claims/assignmentplan.emvc?execution=e2s1"
)


@dataclass(slots=True)
class VcpSelectors:
    """Isolated selector configuration for Luxottica Vision Care Portal (VCP) & offline DOM tests."""

    start_url: str = "https://luxotticavisioncareportal.com/luxvisioncare/loginForm.emvc"

    # Confirmed Dec 1, 2026 via supervised VCP discovery (`discovery_20261201_013851.json` +
    # `discovery_detail_20261201_151336.json`).
    confirmed_on_live_run: bool = True

    # §1.1 & §1.2 Login, challenge & store-header verification (confirmed: no sign-in challenge observed)
    login_form_selector: str = (
        "form[action*='login' i], input[type='password'], input[name*='lux' i], input[name*='store' i]"
    )
    login_username_selector: str = (
        "input[name='j_username'], input[name*='lux' i], input[id*='lux' i], "
        "input[name*='user' i], input[id*='user' i], input[type='text']:not([name*='store' i])"
    )
    login_password_selector: str = "input[name='j_password'], input[type='password']"
    login_store_id_selector: str = (
        "input[name*='store' i], input[id*='store' i], input#storeExternalID"
    )
    login_submit_selector: str = (
        "button[type='submit'], input[type='submit'], button:has-text('Sign In'), "
        "button:has-text('Log In'), button:has-text('Login'), #loginBtn"
    )
    post_login_store_input_selector: str = "#storeExternalID, input[name='storeExternalID']"
    post_login_store_submit_selector: str = "#setStore, button:has-text('Set Store'), input[value*='Set Store' i]"
    challenge_selector: str = (
        "[data-testid*='mfa' i], input[id*='otp' i], input[name*='code' i], input[autocomplete='one-time-code']"
    )
    store_header_selector: str = "header, .header, #header, .store-info, body"
    logout_selector: str = "a[href='/luxvisioncare/j_spring_security_logout.emvc'], a:has-text('Log Out')"
    loading_spinner_selector: str = ".spinner, .loading, [aria-busy='true']"

    # Confirmed §2.1 / §2.4 Navigation to New Eligibility Request & Submitted Request (singular link text)
    new_request_nav_selector: str = "a[href='/luxvisioncare/membersearch.emvc']"
    submitted_requests_nav_selector: str = "a[href='/luxvisioncare/submittedrequest.emvc']"

    # Confirmed §2.1 VCP search submission form inputs (membersearch.emvc iframe)
    # [TO CONFIRM] Full #carrierCombo option labels & carrier-specific popups (#assignSubmitRequest, #superiorSubmitRequest, #UHCPhoneSubmitRequest)
    carrier_select_selector: str = "select#carrierCombo"
    plan_select_selector: str = ""
    patient_first_name_selector: str = "#memberFirstName"
    patient_last_name_selector: str = "#memberLastName"
    patient_dob_selector: str = "#memberDob"
    member_id_selector: str = "#insurance, #memberId"
    insurance_not_available_selector: str = "#insuranceNotAvailable"
    ssn_last4_selector: str = "#lastSsn"
    is_dependent_selector: str = "#sameascustomerno"
    subscriber_same_as_customer_yes_selector: str = "#sameascustomeryes"
    # Note: DOM id has double 't' typo (#SFirsttName), so target stable name attribute
    subscriber_first_name_selector: str = "input[name='subscriberFirstName']"
    subscriber_last_name_selector: str = "#SLastName"
    subscriber_dob_selector: str = "#SDateOfBirth"
    subscriber_ssn_last4_selector: str = "#SLastSsn"
    subscriber_employer_selector: str = "#Employer"
    # Confirmed Dec 1, 2026: date-span filter inputs live on submittedrequest.emvc
    date_span_start_selector: str = "#datepickerfrom"
    date_span_end_selector: str = "#datepickerto"
    submitted_search_button_selector: str = "#MainContentbtnSearch"
    submit_request_selector: str = "#submitRequest"
    # Confirmed carrier-specific confirmation popups in membersearch.emvc DOM
    assignment_popup_selector: str = "#assignmentPopup"
    assignment_popup_submit_selector: str = "#assignSubmitRequest"
    superior_popup_selector: str = "#superiorPopup"
    superior_popup_submit_selector: str = "#superiorSubmitRequest"
    uhc_popup_selector: str = "#UHCpopup"
    uhc_popup_submit_selector: str = "#UHCPhoneSubmitRequest"
    # [TO CONFIRM §2.4] Confirmation message / ID element after submit
    submission_confirmation_id_selector: str = ""

    # §1.3 / §3.10 Versant system outage banner/message detection
    versant_down_text_patterns: tuple[str, ...] = (
        "versant is down",
        "versant system unavailable",
        "versant unavailable",
        "carrier system unavailable",
        "unable to connect to versant",
    )

    # Confirmed §2.4 Submitted Requests table (submittedrequest.emvc iframe)
    # Columns: 1=Request, 2=Response, 3=Patient Name, 4=Carrier, 5=Store, 6=Status (clickable <a>)
    submitted_table_selector: str = "table#submittedRequest"
    submitted_row_selector: str = "table#submittedRequest tbody tr"
    row_submission_id_selector: str = "td:nth-child(1)"
    row_patient_name_selector: str = "td:nth-child(3)"
    row_patient_first_selector: str = ""
    row_patient_last_selector: str = ""
    row_carrier_selector: str = "td:nth-child(4)"
    row_status_selector: str = "td:nth-child(6)"
    row_open_detail_selector: str = "td:nth-child(6) a"

    # Status label mapping in Submitted Requests
    completed_status_labels: tuple[str, ...] = ("completed", "complete")
    pending_status_labels: tuple[str, ...] = ("pending", "in process", "in progress", "submitted", "processing", "queued")
    incomplete_status_labels: tuple[str, ...] = ("incomplete",)

    # Confirmed §2.5 Completed VCP Eligibility Detail selectors (`#benefitDetailsModel`)
    detail_container_selector: str = "#benefitDetailsModel"
    detail_not_found_selector: str = ""
    detail_plan_block_selector: str = ""  # Optional repeated block if multiple plans appear on detail
    detail_plan_name_selector: str = "label#planName"
    detail_eligibility_table_selector: str = "table#eligibility"
    detail_benefits_table_selector: str = "table#memberBenefitsDisplayTable"
    detail_lens_table_selector: str = "table#benefitDetails"
    detail_lens_loading_selector: str = "#category-0LoadText"
    detail_sv_member_pays_selector: str = "#category-0Row td.member-pays"
    detail_member_id_selector: str = ""
    detail_auth_id_selector: str = ""
    detail_patient_first_name_selector: str = ""
    detail_patient_last_name_selector: str = ""
    detail_patient_dob_selector: str = ""  # §2.5 Filing DOB strictly from here!
    detail_subscriber_name_selector: str = ""
    detail_subscriber_dob_selector: str = ""
    detail_benefit_level_selector: str = ""

    detail_exam_eligible_selector: str = ""
    detail_exam_copay_selector: str = ""
    detail_exam_reimbursement_selector: str = ""
    detail_exam_next_eligible_selector: str = ""

    detail_frame_allowance_selector: str = ""
    detail_frame_eligible_selector: str = ""
    detail_frame_next_eligible_selector: str = ""

    detail_sv_copay_selector: str = ""
    detail_sv_eligible_selector: str = ""
    detail_sv_next_eligible_selector: str = ""

    detail_contacts_allowance_selector: str = ""
    detail_contacts_eligible_selector: str = ""
    detail_contacts_next_eligible_selector: str = ""

    back_to_submitted_selector: str = "input#close, a[href='/luxvisioncare/submittedrequest.emvc']"


@dataclass(slots=True)
class EyefinitySelectors:
    """Selector configuration for Eyefinity VSP-only fallback (§2.6)."""

    start_url: str = "https://portal.eyefinity.com/secure-ecp-central/home"
    member_search_url: str = "https://eclaim.eyefinity.com/secure/eInsurance/member-search"

    # Confirmed Dec 15, 2026: sign-in, Angular member-search typing, two-step patient-selection -> coverage-summary,
    # [id='0-availability-0'], and #coverage-summary-vsp-plan-summary-link about:blank Plan Summary popup.
    confirmed_on_live_run: bool = True

    login_form_selector: str = (
        "input[type='password'], form[action*='login' i], form[action*='sso' i], input[name*='username' i]"
    )
    login_username_selector: str = (
        "input[name*='username' i], input[id*='username' i], input[name*='user' i], "
        "input[type='email'], input[name*='email' i], input[type='text']"
    )
    login_password_selector: str = "input[type='password']"
    login_submit_selector: str = (
        "button[type='submit'], input[type='submit'], button:has-text('Sign In'), "
        "button:has-text('Log In'), button:has-text('Login')"
    )
    challenge_selector: str = (
        "[data-testid*='mfa' i], input[id*='otp' i], input[name*='code' i], input[autocomplete='one-time-code']"
    )
    signed_in_indicator_selector: str = "#header-top-row-profile, #header-home-link"
    loading_spinner_selector: str = ".spinner, .loading, [aria-busy='true']"

    # Confirmed §2.6 item 3: Search by PRIMARY SUBSCRIBER (not patient directly)
    subscriber_first_name_selector: str = "#member-search-first-name"
    subscriber_last_name_selector: str = "#member-search-last-name"
    subscriber_dob_selector: str = "#member-search-dob"
    subscriber_ssn_last4_selector: str = "#member-search-last-four"
    subscriber_member_id_selector: str = "#member-search-full-id"
    dos_selector: str = "#member-search-dos"
    search_submit_selector: str = "#member-search-search-button"

    # Confirmed §2.6: Result grid (mat-row) & coverage-summary selectors
    # [TO CONFIRM §2.6] Unobserved exam copay ($) selector inside VSP Plan Summary
    no_results_selector: str = ""
    member_row_selector: str = "mat-row"
    member_row_name_selector: str = ".mat-column-name, [id^='member-search-result-name-data']"
    member_row_first_name_selector: str = ""
    member_row_last_name_selector: str = ""
    member_row_dob_selector: str = ".mat-column-dateOfBirth, [id^='member-search-result-dob-data']"
    member_row_open_selector: str = ".mat-column-name, [id^='member-search-result-name-data']"

    # §2.6 item 4: Extract ONLY exam eligibility & exam copay — NEVER frame/SV/CLS!
    # Note: CSS IDs starting with a digit (#0-...) require [id='0-...'] in querySelectorAll.
    exam_eligible_selector: str = "[id='0-availability-0']"
    vsp_plan_summary_link_selector: str = "#coverage-summary-vsp-plan-summary-link"
    exam_copay_selector: str = ""
    exam_next_eligible_selector: str = ""
    plan_name_selector: str = ""


DEFAULT_VCP_SELECTORS = VcpSelectors()
DEFAULT_EYEFINITY_SELECTORS = EyefinitySelectors()
