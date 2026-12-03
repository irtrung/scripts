"""Total Recall (TAB) URLs and DOM selectors (§1 & §2).

IMPORTANT (§1.3 & §5):
Items marked [TO CONFIRM] must be verified by direct observation during the first
supervised live run (`python3 check_work_schedule.py --discover`) and updated here
and in SPEC.md before unattended runs. Never guess live portal selectors.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class TabSelectors:
    """Isolated selector configuration for Total Recall (TAB) & offline DOM tests."""

    # §1.1 Starting URL — NEVER use bare examappointments.com
    start_url: str = "https://examappointments.com/totalrecall"
    schedule_url: str = "https://examappointments.com/totalrecall/action/schedulelist"
    provider_name: str = "D. Nguyen"

    # Confirmed 2026-12-01 (task-105, task-185, task-254): schedule grid, date navigation,
    # Update Appointment, Audit History table, and Notes-column (e) Event Editor selectors.
    confirmed_on_live_run: bool = True

    # §1.2 Sign-in / b2clogin / Jwt Token quirk / Stall detection
    b2c_login_url_fragment: str = "b2clogin.com"
    login_form_selector: str = (
        "input[type='password'], form[action*='b2clogin' i], input[name*='logon' i], "
        "input[id*='signInName' i], button#next"
    )
    two_factor_selector: str = (
        "[data-testid*='mfa' i], [id*='otp' i], input[name*='code' i], "
        "input[autocomplete='one-time-code'], input[id*='verificationCode' i]"
    )
    jwt_error_text: str = "Failed to validate data received"
    jwt_token_error_fragment: str = "Jwt Token isn't valid"
    back_to_home_selector: str = "a:has-text('Back To Home'), button:has-text('Back To Home')"
    in_use_text: str = "in use"
    # §3.3 Escape hatch when stuck in a notes/appointment screen
    home_escape_selector: str = "a[href='/totalrecall/action/home?option=today'], a[href='/totalrecall/action/home'], a:has-text('Home')"

    # §1.3 Date-navigation & filter controls (confirmed 2026-12-01, task-105)
    filter_table_selector: str = "table.filter-table"
    clinic_select_selector: str = "select[name='clinicId']"
    date_header_selector: str = ""
    date_input_selector: str = "input[name='appDate']"  # MM/DD/YYYY format
    date_go_button_selector: str = "table.filter-table input[name='button'][value='go']"
    next_day_button_selector: str = "input[name='next']"
    prev_day_button_selector: str = "input[name='prev']"
    today_button_selector: str = "input[name='today']"

    # §1.3 & §3.14 Schedule grid container & loading indicators (confirmed 2026-12-01, task-105 & task-185)
    # Note: Update Appointment ALSO renders a `table.schedule-table` for appointment Audit History,
    # so `:has(tr.fixed-header)` ensures we only match the actual Schedule Grid.
    loading_spinner_selector: str = ".spinner, .loading, [aria-busy='true']"
    grid_container_selector: str = "table.schedule-table:has(tr.fixed-header)"
    provider_column_selector: str = "table.schedule-table tr.fixed-header td"
    time_row_selector: str = "table.schedule-table:has(tr.fixed-header) tr:not(.fixed-header)"
    time_label_selector: str = "td.header"

    # §1.3 & §2.1 Grid cells inside D. Nguyen's columns (left=col 1, right=col 2, N. Notes=col 3)
    exam_cell_selector: str = ""
    check_cell_selector: str = ""
    notes_cell_selector: str = ""
    add_link_selector: str = "a[href^='javascript:appt(']"  # (a) / (ck) link
    event_add_link_selector: str = "a[href^='javascript:event(']"  # (e) link
    paste_link_selector: str = ""  # (p) link

    # §2.1 & §2.2 Update Appointment detail page selectors (confirmed 2026-12-01, task-105 & task-185)
    # Confirmation on this form is `input[name='confirmed']` + hidden `input[name='patientConfirm']` (no Status dropdown).
    # Must target visible elements only (NOT hidden `input[name='patientName']`).
    detail_container_selector: str = "table.top-edit-table, select[name='appType'], input[type='button'][value='< back']"
    detail_status_selector: str = ""
    detail_call_24h_checkbox_selector: str = "input[name='confirmed']"
    detail_online_confirmed_label_selector: str = ""
    detail_finished_button_selector: str = "input[type='button'][value='finished']"
    detail_symptoms_selector: str = "textarea[name='reason']"
    detail_patient_notes_selector: str = "textarea[name='notes']"
    detail_dob_selector: str = "input[name='birthDate']"
    detail_guardian_selector: str = "input[name='guardianFirst']"
    detail_guardian_last_selector: str = "input[name='guardianLast']"
    detail_phone_selector: str = "input[name='primaryPhone']"
    detail_email_selector: str = "input[name='email']"
    detail_address_selector: str = "input[name='address']"
    detail_insurance_subscriber_selector: str = "input[name='primaryMemberFirstName']"
    detail_insurance_subscriber_last_selector: str = "input[name='primaryMemberLastName']"
    detail_insurance_plan_selector: str = "input[name='primeInsName']"
    detail_insurance_member_id_selector: str = "input[name='primePolicy']"
    detail_insurance_group_selector: str = "input[name='primeGroup']"
    detail_audit_table_selector: str = "table.schedule-table:not(:has(tr.fixed-header))"
    detail_back_to_grid_selector: str = "input[type='button'][value='< back']"

    # §2.7 Notes-column note creation (the single permitted write; opened via javascript:event(...) -> Schedule Event)
    note_editor_event_list_selector: str = "select[name='eventList']"
    note_editor_title_selector: str = "input[name='eventName']"
    note_editor_body_selector: str = "textarea.note-text-area[name='notes']"
    note_editor_save_selector: str = "input[type='submit'][value='save']"
    note_editor_back_selector: str = "input[name='SUBMIT'][value='< back']"


DEFAULT_LIVE_SELECTORS = TabSelectors()
