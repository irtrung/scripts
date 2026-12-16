"""TAB (Total Recall) URLs and DOM selectors (§1 & §5).

Confirmed on read-only discovery runs (task-127, task-213, and Dec 11, 2026 live probes)
and supervised live write verification (Dec 11, 2026, Apache Struts DOM):
- Schedule (`form[name='scheduleForm'][action*='schedulelist']`), grid columns:
  0=Time, 1=Exam, 2=Middle check (never write), 3=N. Notes, 4=Next EE, 5=Time
- Update Appointment (`form[name='scheduleForm'][action*='appt/edit']`), including:
  `textarea[name='reason']`, `textarea[name='notes']`, radio `insStatus`,
  `select[name='cashPatient']` (`'0'='Yes'` using insurance, `'1'='No'` OOP),
  `Status:` row, `Intake Forms` row (`Completed` / `Incomplete`), DIF `Send Email Reminder`
  (`a.text-underline-link[onclick*='sendEmail']`), Audit History, `< back` (`doPrevious`),
  and `finished` (`validationInsuranceParams` — confirmed to commit edits verified by read-back).
- Notes-column EventForm (`form[name='EventForm'][action*='EditEvent']`) — `save` commits
  `input[name='eventName']` verified by schedule read-back.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class TabSelectors:
    """Isolated selector configuration for Total Recall (TAB) & offline DOM tests."""

    # §1.1: MUST be /totalrecall, NEVER bare examappointments.com
    start_url: str = "https://examappointments.com/totalrecall"

    # Confirmed on supervised live discovery & live write verification (Dec 11, 2026).
    confirmed_on_live_run: bool = True

    # §1.1 Sign-in / Azure B2C / quirk detection
    b2c_host_fragment: str = "b2clogin.com"
    login_form_selector: str = (
        "input[type='password'], input[name*='user' i], input[id*='signInName' i], form[action*='b2c' i]"
    )
    jwt_error_text: str = "Failed to validate data received"
    jwt_token_invalid_text: str = "Jwt Token isn't valid"
    back_to_home_selector: str = (
        "a:has-text('Back To Home'), button:has-text('Back To Home'), a:has-text('< Back To Home')"
    )
    site_in_use_text: str = "in use"
    home_logo_selector: str = "a.body-text:has-text('Home')"

    # Account verification banner (§1.1 — values come from env/config, never hardcoded)
    account_banner_selector: str = ""

    # §1.2 Schedule & date navigation (confirmed via task-127 & task-213)
    schedule_container_selector: str = "form[name='scheduleForm'][action*='schedulelist']"
    schedule_table_selector: str = (
        "table:has(> tbody > tr > td.header.body-text:has-text('N. Notes')), "
        "table:has(> tr > td.header.body-text:has-text('N. Notes'))"
    )
    date_input_selector: str = "input[name='appDate']"
    date_go_button_selector: str = "input[type='button'][value='go']"

    # Schedule columns & appointment click targets (grid lookup via schedule_table_selector when blank)
    exam_column_selector: str = ""
    middle_check_column_selector: str = ""  # Read-only / migration only (§1.2)
    notes_column_selector: str = ""
    appointment_block_selector: str = ""  # Optional override; otherwise matched in Exam col via schedule_table_selector

    # §1.3 Update Appointment form fields (confirmed via task-127 & task-213)
    update_form_container_selector: str = "form[name='scheduleForm'][action*='appt/edit']"
    appointment_status_selector: str = "tr:has(> td:text-is('Status:')) > td:nth-child(2)"
    birth_date_selector: str = "input[name='birthDate']"
    app_type_selector: str = "select[name='appType']"
    symptoms_textarea_selector: str = "textarea[name='reason']"
    patient_notes_textarea_selector: str = "textarea[name='notes']"
    primary_insurance_name_selector: str = "input[name='primeInsName']"
    member_number_selector: str = "input[name='primePolicy']"
    group_number_selector: str = "input[name='primeGroup']"
    ssn_last4_selector: str = "input[name='primaryMemberSSN']"
    # Radio buttons with values: "" | "PENDING" | "APPROVE" | "DECLINE"
    insurance_status_selector: str = "input[type='radio'][name='insStatus']"
    # Select options: "" | "0" ("Yes" = using insurance) | "1" ("No" = cash/OOP)
    will_use_insurance_selector: str = "select[name='cashPatient']"
    intake_forms_status_selector: str = (
        "tr:has(> td > span:text-is('Intake Forms')) > td:first-child > span:nth-of-type(2)"
    )

    # Text / Mail preference fields (§1.3 & §2.4 — confirmed via task-127)
    text_pref_selector: str = "select[name='smsOpt']"
    text_number_selector: str = "input[name='smsNumber']"
    phone_number_selector: str = "input[name='primaryPhone']"
    two_way_text_selector: str = "select[name='twoWayOpt']"
    mail_pref_selector: str = "select[name='mailOpt']"
    street_address_selector: str = "input[name='address']"

    # DIF send links (§1.3 & §1.4 step 6 — NEVER reminder texts!)
    dif_send_email_selector: str = (
        "tr:has(> td > span:text-is('Intake Forms')) :is(a, span, button, input):has-text('Send Email Reminder')"
    )
    dif_send_text_selector: str = (
        "tr:has(> td > span:text-is('Intake Forms')) :is(a, span, button, input):has-text('Send Text Reminder')"
    )

    # Audit History (read-only, bottom of Update Appointment form — confirmed via task-127)
    audit_history_container_selector: str = "table.schedule-table.update-appointment.schedule-table-no-border"
    audit_history_row_selector: str = "table.schedule-table.update-appointment.schedule-table-no-border tr:not(:first-child)"

    # §1.3 Form exit / save controls (`finished` -> validationInsuranceParams; `< back` -> doPrevious)
    back_button_selector: str = "form[name='scheduleForm'] input[type='button'][value='< back']"
    finished_button_selector: str = "form[name='scheduleForm'] input[type='button'][value='finished']"
    commit_notes_with_finished: bool = True

    # §1.3 Notes column (3rd column) event slots & EventForm modal
    notes_slot_selector_template: str = ""  # Optional override; otherwise matched in N. Notes col via schedule_table_selector
    notes_all_slots_selector: str = ""
    notes_event_list_selector: str = "form[name='EventForm'] select[name='eventList']"
    notes_event_title_selector: str = "form[name='EventForm'] input[name='eventName']"
    notes_event_body_selector: str = "form[name='EventForm'] textarea[name='notes']"  # Empty on normal writes; full note on §3.2 fallback
    notes_event_save_selector: str = "form[name='EventForm'] input[type='submit'][value='save']"
    notes_event_delete_selector: str = (
        "form[name='EventForm'] input[type='button'][value*='delete' i], "
        "form[name='EventForm'] input[type='submit'][value*='delete' i]"
    )
    notes_event_cancel_selector: str = "form[name='EventForm'] input[type='button'][value='< back']"


DEFAULT_LIVE_SELECTORS = TabSelectors()
