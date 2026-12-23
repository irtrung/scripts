"""Portal URLs, timeouts, and DOM selectors for EyeMed, VCP, RevolutionEHR, and TAB (§1 & §5).

Items marked [TO CONFIRM §5] must be verified during the first supervised live run
(`python3 run_claims.py --discover`) before unattended live write operations.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ClaimsPortalSelectors:
    """Isolated URLs and CSS/Playwright selectors across all four systems."""

    # §1.1 Starting URLs (note: bare claims.eyemedvisioncare.com/ redirects to eyemed.com)
    eyemed_url: str = "https://claims.eyemedvisioncare.com/claims/loginForm.emvc"
    eyemed_assignment_group_search_url: str = (
        "https://claims.eyemedvisioncare.com/claims/assignmentplan.emvc"
    )
    eyemed_claim_search_url: str = "https://claims.eyemedvisioncare.com/claims/claimstatus.emvc"
    vcp_url: str = "https://luxotticavisioncareportal.com/luxvisioncare/loginForm.emvc"
    rev_url: str = "https://revolutionehr.com/pms/index.html"
    tab_url: str = "https://examappointments.com/totalrecall"

    # Confirmed during Dec 2026 live discovery + shadow runs
    # (local mock HTML tests also set this True on their test selector instance).
    confirmed_on_live_run: bool = True

    # Timeouts & cooldowns (§1.2, §1.6, §3.2, §5)
    provider_location_timeout_ms: int = 30_000
    tab_stall_cooldown_seconds: int = 900  # 15 minutes idle with no browser open

    # Shared login / 2FA detection (§1.2)
    login_form_selector: str = (
        "input[type='password'], form[action*='login' i], input[name*='user' i], #login-form"
    )
    two_factor_selector: str = (
        "[data-testid*='mfa' i], [id*='otp' i], input[name*='code' i], input[autocomplete='one-time-code']"
    )
    eyemed_no_associations_text: str = "You currently have no active associations"
    eyemed_logout_selector: str = (
        "a[href='/claims/logoutConfirmation.emvc'], a:has-text('Log Out'), a:has-text('Logout'), button:has-text('Log Out'), button:has-text('Sign Out')"
    )
    eyemed_home_ready_selector: str = "#eyemed-home, a[href='claimstatus.emvc'], a:has-text('Claims')"

    # Confirmed on 2026-12-01 discovery: EyeMed Claim Search & Assignment Group Search
    eyemed_claims_nav_selector: str = "a[href='claimstatus.emvc'], a:has-text('Claims')"
    eyemed_claim_number_tab_selector: str = "[data-tab='claim-number'], button:has-text('Claim Number'), a:has-text('Claim Number')"
    eyemed_claim_number_filter_selector: str = "#facetsClaimSearchResults_filter input, #claim-number-filter"
    eyemed_provider_location_tab_selector: str = "a[href*='searchOption=PROVIDER'], [data-tab='provider-location'], button:has-text('Provider Location')"
    eyemed_provider_select: str = "#selectedProvider"
    eyemed_location_select: str = "#selectLocationOption"
    eyemed_search_last_name: str = "#memberLastName"
    eyemed_search_member_id: str = "#memberId"
    eyemed_search_dos: str = "#serviceDate"
    eyemed_provider_location_search_btn: str = "#search[name='_eventId_showSearchResults'], #provider-location-search"
    eyemed_provider_location_spinner: str = "#facetsClaimSearchWaiting, #updatingDialog, #provider-location-updating, .updating-spinner"
    eyemed_assignment_tab_selector: str = "a[href*='searchOption=ASSIGNMENT_CLAIM'], [data-tab='assignment-claim'], button:has-text('Assignment Claim')"
    eyemed_assignment_tax_select: str = "#selectedAssignmentTax"
    eyemed_assignment_location_select: str = "#selectAssignmentLocationOption"
    eyemed_assignment_provider_select: str = "#selectAssignmentProviderOption"
    eyemed_assignment_status_select: str = "#claimStatus, #assignment-status-select"
    eyemed_assignment_search_btn: str = "#search[name='_eventId_showSearchResults'], #assignment-search-btn"
    eyemed_assignment_per_page_select: str = "select[name='facetsClaimSearchResults_length'], #assignment-per-page"
    eyemed_results_table_selector: str = "#facetsClaimSearchResults"
    eyemed_results_info_selector: str = "#facetsClaimSearchResults_info"
    eyemed_results_next_selector: str = "#facetsClaimSearchResults_next"
    eyemed_claim_row_selector: str = ".claim-result-row"
    eyemed_claim_detail_selector: str = "#claim-detail-panel"
    eyemed_submitted_requests_nav: str = "a:has-text('Submitted Requests')"
    eyemed_pending_payment_nav: str = "a:has-text('Pending Payment')"

    # Confirmed on 2026-12-02 discovery: EyeMed Assignment Claim Filing Form (#facetsGroupAssignmentClaimModel)
    # Reached via Assignment Groups (a[href='assignmentplan.emvc']) -> select row -> #createAssignmentClaim
    eyemed_assignment_file_nav: str = "a[href='assignmentplan.emvc'], a:has-text('Assignment Groups'), a:has-text('File Assignment Claim')"
    eyemed_create_assignment_claim_btn: str = "#createAssignmentClaim[name='_eventId_createAssignmentClaim']"
    eyemed_form_exam_eligible: str = "#examEligible"
    eyemed_form_exam_filing: str = "#examFiling"
    eyemed_form_provider_name: str = "#selectProviderId, #provider-name"
    eyemed_form_provider_address: str = "#selectLocationOption, #provider-address"
    eyemed_form_patient_name: str = "#patientFirstName, #patient-name"
    eyemed_form_patient_last_name: str = "#patientLastName"
    eyemed_form_patient_address: str = "#patientAddress"
    eyemed_form_patient_city: str = "#patientCity"
    eyemed_form_patient_state: str = "#patientStateKey"
    eyemed_form_patient_zip: str = "#patientZipCode"
    eyemed_form_dob: str = "#patientDateOfBirth, #patient-dob"
    eyemed_form_dos: str = "#dateOfService, #service-dos"
    eyemed_form_member_id: str = "#patientCustomerNum, #member-id"
    eyemed_form_group_id: str = "#group-id"
    eyemed_form_exam_code: str = "#exam-code"
    eyemed_form_diagnosis: str = "#diagnosis-code"
    eyemed_form_gender: str = "#patientGenderKey, #patient-gender"
    eyemed_form_relation: str = "#selectPatientRelation, #patient-relation"
    eyemed_form_patient_relation_check: str = "#patientRelationCheck"
    eyemed_form_subscriber: str = "#insuredFirstName, #subscriber-name"
    eyemed_form_subscriber_last_name: str = "#insuredLastName"
    eyemed_form_insured_address: str = "#insuredAddress"
    eyemed_form_insured_city: str = "#insuredCity"
    eyemed_form_insured_state: str = "#insuredStateKey"
    eyemed_form_insured_zip: str = "#insuredZipCode"
    eyemed_form_insured_dob: str = "#insuredDateOfBirth"
    eyemed_form_insured_gender: str = "#insuredGenderKey"
    eyemed_form_auth: str = "#authNumber, #auth-number"
    eyemed_form_usual_charge: str = "#usual-charge"
    eyemed_form_submit_btn: str = "input[type='submit'][name='_eventId_createClaim'], #submit-assignment-claim"
    eyemed_step2_exam_type: str = "#selectedExamType"
    eyemed_step2_diagnosis: str = "#selectedDiagnosisCode"
    eyemed_step2_disease_reporting: str = "#diseaseReporting"
    eyemed_step2_next_btn: str = "#nextPageButton, input[type='submit'][name='_eventId_nextPage']"
    eyemed_step3_usual_charge: str = "input[name='ucItems[0].charges']"
    eyemed_step3_next_btn: str = "#nextPageButton, input[name='_eventId_nextPage']"
    eyemed_step4_submit_btn: str = "#submitClaimButton, input[type='submit'][value='Submit Claim']"
    eyemed_form_error_banner: str = "#claim-error-banner"
    eyemed_form_confirmation_claim: str = "#confirmed-claim-number"
    eyemed_form_confirmation_ref: str = "#confirmed-ref-number"
    eyemed_void_claim_btn: str = "input[type='submit'][name='_eventId_voidClaim'], input[value='Void Claim'], #void-claim-btn"
    eyemed_void_reason_select: str = "#selectedVoidReasonCode"
    eyemed_void_ack_checkbox: str = "#ackId, input[name='hasAck']"
    eyemed_void_confirm_btn: str = "#voidClaim, input[type='submit'][name='_eventId_voidConfirmed'], #confirm-void-btn"
    eyemed_void_status_text: str = "#orderDetailClaimStatus, #claim-detail-status"

    # Confirmed on 2026-12-01/02 discovery: Assignment Group Search (#assignmentPlanModel & #facetsGroupResults)
    eyemed_group_tax_input: str = "#taxId"
    eyemed_group_provider_select: str = "#selectProviderId"
    eyemed_group_location_select: str = "#selectLocationOption"
    eyemed_group_dos_input: str = "#dateOfService"
    eyemed_group_search_input: str = "#planName, #assignment-group-name-input"
    eyemed_group_search_submit: str = "#submit[name='_eventId_search'], #assignment-group-search-btn"
    eyemed_group_results_table: str = "#facetsGroupResults"
    eyemed_group_search_result: str = "#facetsGroupResults, #assignmentPlanSearch, #assignment, #assignment-group-search-result"

    # Confirmed on 2026-12-01/02 discovery: VCP Member Search (#memberSearchForm) & Detail (#benefitDetailsModel)
    vcp_default_store_id: str = "9669"
    vcp_login_store_id_selector: str = "input[name*='store' i], input[id*='store' i], input#storeExternalID"
    vcp_post_login_store_input_selector: str = "#storeExternalID, input[name='storeExternalID']"
    vcp_post_login_store_submit_selector: str = "#setStore, button:has-text('Set Store'), input[value*='Set Store' i]"
    vcp_member_search_url: str = "https://luxotticavisioncareportal.com/luxvisioncare/membersearch.emvc"
    vcp_submitted_requests_url: str = "https://luxotticavisioncareportal.com/luxvisioncare/submittedrequest.emvc"
    vcp_home_ready_selector: str = "a[href='/luxvisioncare/submittedrequest.emvc'], a[href='/luxvisioncare/membersearch.emvc'], #vcp-home"
    vcp_carrier_select_selector: str = "select#carrierCombo"
    vcp_member_first_name_selector: str = "#memberFirstName"
    vcp_patient_search_input: str = "#memberLastName, #vcp-patient-search"
    vcp_member_dob_selector: str = "#memberDob"
    vcp_member_id_input_selector: str = "#insurance, #memberId"
    vcp_search_submit_btn: str = "#submitRequest[name='_eventId_submitRequest'], #MainContentbtnSearch, #vcp-search-submit"
    vcp_submitted_requests_refresh_btn: str = "a[href='/luxvisioncare/submittedrequest.emvc'], #vcp-submitted-requests-refresh"
    vcp_date_from_selector: str = "#datepickerfrom"
    vcp_date_to_selector: str = "#datepickerto"
    vcp_submitted_search_btn: str = "#MainContentbtnSearch"
    vcp_dialog_close_selector: str = ".ui-dialog-titlebar-close, input#close"
    vcp_submitted_table_selector: str = "table#submittedRequest"
    vcp_submitted_row_selector: str = "table#submittedRequest tbody tr"
    vcp_detail_container_selector: str = "#benefitDetailsModel"
    vcp_detail_dob_selector: str = "#vcp-detail-dob"
    vcp_detail_member_id_selector: str = "#memberValue, #vcp-detail-member-id"
    vcp_detail_plan_name_selector: str = "#planName, #vcp-detail-plan-name"
    vcp_detail_plan_id_selector: str = "#planId, #providerPlanID, #vcp-detail-plan-id"
    vcp_detail_auth_selector: str = "#vcp-detail-auth"
    vcp_detail_eligible_selector: str = "#eligibility, #vcp-detail-eligible"

    # Confirmed on 2026-12-01/02 discovery: RevolutionEHR AngularJS + EJ2 + AG-Grid SPA (§1.3–§1.5, §5)
    rev_home_ready_selector: str = "a:has-text('Accounting'), #rev-home"
    rev_invoices_dashboard_hash: str = "#/accounting/invoices/dashboard"
    rev_receive_payment_hash: str = "#/accounting/payments/dashboard"
    rev_status_pending_btn: str = "button.enum-select-option[aria-label='Pending'], button:has-text('Pending')"
    rev_status_authorized_btn: str = "button.enum-select-option[aria-label='Authorized'], button:has-text('Authorized')"
    rev_payer_type_input: str = "span[formcontrolname='payerType'], span.e-ddl:has(input[placeholder='All Payer Types']), input[placeholder='All Payer Types']"
    rev_search_submit_btn: str = "button[type='submit']:has-text('Search')"
    rev_actions_btn: str = "button:has-text('Actions')"
    rev_export_menu_item: str = "button.maj-toolbar-btn:has(.fa-download), button:has(.fa-download), a:has-text('Export'), button:has-text('Export'), li:has-text('Export')"
    rev_invoice_search_input: str = "input[placeholder='Patient Search'], #rev-invoice-search"
    rev_invoice_authorize_btn: str = "div.btn:text-is('Authorized'), button:text-is('Authorize'), button:text-is('Authorized')"
    rev_invoice_authorized_active_selector: str = "div.btn.active:text-is('Authorized'), button.active:text-is('Authorized')"
    rev_invoice_pending_active_selector: str = "div.btn.active:text-is('Pending'), button.active:text-is('Pending')"
    rev_invoice_status_select: str = "#rev-invoice-status"
    rev_invoice_save_btn: str = "#rev-invoice-save"
    rev_invoice_reload_btn: str = "button:has(.fa-refresh), #rev-invoice-reload"
    rev_receive_payment_nav: str = "button[data-test-id='receivePaymentInsuranceButton'], #rev-receive-payment-insurance"
    rev_payment_payer_select: str = "input[placeholder='Filter by Payer Name'], #rev-payment-payer"
    rev_payment_amount_input: str = "input[type='number'], #rev-payment-header-total"
    rev_payment_header_total: str = "#rev-payment-header-total"
    rev_payment_date_input: str = "input[placeholder='mm/dd/yyyy'], #rev-payment-date"
    rev_payment_method_select: str = "input[placeholder='Select Method'], #rev-payment-method"
    rev_payment_apply_btn: str = "button[data-test-id='applyPaymentsButton'], button:has-text('Apply Payments'), #rev-apply-payments"  # NEVER use Save as Pending
    rev_payment_save_pending_btn: str = "button[data-test-id='paymentSaveAsPendingButton'], button:has-text('Save as Pending'), #rev-save-pending"
    rev_invoice_balance_after: str = "#rev-invoice-balance"
    rev_payment_history_tab: str = "#rev-payment-history"

    # TAB / Total Recall (§1.2, read-only fallback)
    tab_home_ready_selector: str = "input[name='appDate'], #tab-schedule"
    tab_date_input_selector: str = "input[name='appDate']"
    tab_date_go_btn: str = "input[type='button'][value='go']"
    tab_update_form_selector: str = "form[name='scheduleForm'][action*='appt/edit']"
    tab_birth_date_selector: str = "input[name='birthDate']"
    tab_notes_textarea_selector: str = "textarea[name='notes']"
    tab_reason_textarea_selector: str = "textarea[name='reason']"
    tab_jwt_error_text: str = "Failed to validate data received"
    tab_back_to_home_selector: str = "a:has-text('< Back To Home'), button:has-text('Back To Home')"
    tab_in_use_text: str = "in use"


DEFAULT_LIVE_SELECTORS = ClaimsPortalSelectors()
