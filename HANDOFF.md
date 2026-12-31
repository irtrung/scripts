# Cross-Machine Handoff

- **Date:** 2026-12-30
- **Last updated from:** Office Windows PC (`C:\Users\irtru\OneDrive\Desktop\Scripts`)

## Completed (Office PC, 2026-12-30)
- **Notes-column (`N. Notes`) listed-plan `not found` & exam-only copays guards (`Eyemed/`, `Assignment/`, `TabNotes/`):**
  - `Eyemed/eyemed_verifier/formatter.py`, `Assignment/assignment_verifier/formatter.py`, `Eyemed/SPEC.md`, and `Assignment/SPEC.md`: `<INITIALS> EM not found.` / `<INITIALS> VSP not found.` are written to `N. Notes` only when EyeMed / VSP is the listed TAB plan; omitted otherwise (appointment text-box notes unchanged; Dec 28 `OOP unconfirmed` rule preserved).
  - `TabNotes/tab_notes/note_engine.py`: enforces the same listed-plan check for `EM not found.` / `VSP not found.` in `N. Notes` (leaving `base_col_note=None` untouched when no `N. Notes` text is supplied), and rejects any materials tokens (`F<n>`, `SV<n>`, `CLS<n>`, `F/CLS<n>`) in `notes_column_note`.
  - **Tests verified:** `Eyemed` **38/38 OK**, `Assignment` **52/52 OK**, `TabNotes` **45/45 OK** (updated to **47/47 OK** below).
- **`TabNotes` `N. Notes` `-A` sign-off, obsolete-note cleanup & bottom-box texting strip (`TabNotes/`):**
  - `TabNotes/tab_notes/note_engine.py` & `TabNotes/SPEC.md`: appends ` -A` to Antigravity-written `N. Notes` entries (normalizing incoming trailing `-D`, removing validator rejection of `-A`/`-D` in `notes_column_note`, and stripping trailing `-[AD]` for `identical_muse_note` comparison).
  - `TabNotes/tab_notes/note_engine.py`: added `OBSOLETE_INS_NOT_FOUND_RE` and per-box `replace_old` (`sym_replace_old` / `pat_replace_old`) so obsolete `not found` / `need ID` / `missing info` lines are deleted from both `Symptoms` and `Patient Notes` when a plan is later found.
  - `TabNotes/tab_notes/note_engine.py`: added `BOTTOM_BOX_TEXTING_LINE_RE` and `strip_all_texting_lines=True` / `strip_unverified_texts=True` on `Patient Notes` so notes about texting patients live only in the top `Symptoms` box.
  - **Tests verified:** `TabNotes` **47/47 OK** (`tests/test_note_engine.py`, `tests/test_playwright_dom.py`).

## Completed (Office PC, 2026-12-29)
- **Unspecified-carrier insured patients routed to VSP (`schedule_watcher.py`):**
  - `_read_new_appointment_detail()` now reads `will_use_insurance` from `select[name='cashPatient']` and passes it into `build_assignment_patient_from_detail()`; `filter_vcp_eligible_patients()` routes unverified future patients with no carrier specified, `will_use_insurance=Yes`, and missing `member_id` to VCP as `VSP` (using the `vsp_fallback_0000` path).
  - Updated `Assignment/tests/test_schedule_watcher_vcp.py` (`7/7` OK).
- **VSP `0000` fallback tracking, tail-4 SSN fallback & not-found ID retries (`Assignment/`):**
  - `Assignment/assignment_verifier/runner.py`:
    - Added VSP full-ID `#lastSsn` tail-4 fallback in `submit_search()` (prevents VCP `"SSN must be populated"` error when TAB has a >4-digit VSP member ID and no separate SSN last 4).
    - Added automatic `VcpMemberNotFoundError` retry chain in `run_batch()`: strips trailing zeroes (`len >= 6`, e.g. UHC/Spectera) and falls back to name/DOB (`#insuranceNotAvailable`) for non-VSP carriers.
    - Live-verified `3/3` (`100%`) known eligible VSP patients pull up full benefits in VCP using `ID=0000`; wired `0000` fallback for VSP (and MetLife → VSP) when no real ID is found, tagged with `vsp_fallback_0000` in `flags` and `id_source_field` for ongoing hit-rate tracking (weekly Friday 9:00 AM report scheduled).
  - Added synthetic test `test_vsp_missing_id_falls_back_to_0000_and_tracks_flag` in `Assignment/tests/test_runner_and_playwright_dom.py` (`12/12` `TestBatchRunnerAsyncAndGotchas` OK).
- **Claims exam-only invoice guard & EOD automation consolidation (`Claims/`):**
  - Hardened `fetch_rev_invoice_details()` in `Claims/claims_workflow/runner.py` to detect all `92xxx`, `99xxx`, `76514`, `S0620`/`S0621`/`S05xx`, `V2xxx`, second exam codes, and Rev `MM/DD/YYYY <CODE>` line items so any invoice with codes besides a single `92004`/`92014` exam is held (`other_cpt_codes_hold`) and never submitted; documented in `Claims/SPEC.md` and added `test_fetch_rev_invoice_details_blocks_any_non_exam_code` in `Claims/tests/test_runner_and_playwright_dom.py` (`39/39` OK, zero warnings).
  - Consolidated the two EOD Claims scheduled automations into one `eod-claims-filing` sidecar (`EOD Claims (Filing + Payments)`, 7:00 PM Pacific Mon/Thu/Fri/Sat, `--reuse-conversation`, running `--mode file` then `--mode payments --max-provider-location 0` sequentially), removed `eod-claims-payments`, and archived the two auto-spawned sidebar chats.
- **VCP synchronous `"No Member found"` detection, transient poll retry & missing-row auto-resubmit (`Assignment/`):**
  - `Assignment/assignment_verifier/runner.py`: added `VcpMemberNotFoundError` and broadened post-submit checks in `submit_search()` (`.error`, `.alert`, `[id*='error' i]`, `[class*='error' i]`, `[id*='msg' i]`, `[class*='msg' i]`, and body text) to catch synchronous VCP `"No Member found matching this criteria."` rejections (e.g. UHC/Spectera) immediately as `status=not_found` (`Tried ID = ...` + `eyemed_check_before_text`) instead of polling 4 hours for a never-created row.
  - Added transient `refresh_submitted_requests()` timeout retry (`poll_refresh_error`) and 2-poll missing-row verification + single auto-resubmit (`vcp_resubmitted_missing_row`) in `run_batch()`.
  - Added synthetic tests `test_missing_submitted_row_resubmits_once_and_completes` and `test_sync_member_not_found_on_submit_resolves_without_polling` in `Assignment/tests/test_runner_and_playwright_dom.py` (`11/11` `TestBatchRunnerAsyncAndGotchas` OK).
- **6-rule truncated/incomplete TAB note fixes (`Eyemed/`, `Assignment/`, `TabNotes/`):**
  - **No bare/incomplete `CLE`:**
    - `Eyemed/` (`models.py`, `parsers.py`, `formatter.py`): added `premium_uc_allowance` (`CLE 0/UC-$60`); `format_cle_token()` returns `None` instead of emitting bare `CLE` or defaulting missing premium to `/0`.
    - `Assignment/` (`models.py`, `parsers.py`, `runner.py`, `formatter.py`): added `ClFitBenefit` and `parse_vcp_cle_benefit()` (two-part `CLE std/prem` and flat allowance `CLE 60`), extracted from VCP `table#eligibility` / `table#memberBenefitsDisplayTable`.
    - `TabNotes/tab_notes/note_engine.py`: rejects bare `CLE.`, trailing-slash `CLE 55/.`, and single-number `CLE` on EyeMed notes.
  - **Full assignment plan names & allowance-only materials:**
    - `Assignment/assignment_verifier/formatter.py`: `N. Notes` uses the full normalized plan name (e.g. `2HX AFLAC DAVIS CL 180`, `SPECTERA IM`) + copay + `CLE` token, trimming trailing plan words only if over 50 chars so copay and `CLE` stay intact.
    - `Assignment/` & `Eyemed/` `parsers.py`: added allowance/copay dollar extraction ignoring `%` discount text (e.g. `"15% discount; $180 allowance"` → `CLS180`).
    - `TabNotes/tab_notes/note_engine.py`: allows verbatim ALL-CAPS VCP plan headers in the header slot while still rejecting ALL-CAPS prose.
  - **Complete text-box notes, `$0` kept, trailing order & VSP exam fixes:**
    - `Assignment/assignment_verifier/formatter.py`: trailing order is `Primary` (if dependent) → `ID` → `Auth` (non-VSP only) → `-D` (normalized to `-A` in `TabNotes`).
    - `Assignment/assignment_verifier/parsers.py`: future dates in VCP's `Member is Eligible?` column (e.g. `01/01/2027`) parse as `eligible=False, next_eligible=<date>` instead of `eligible=True`.
    - `Assignment/assignment_verifier/runner.py`: only reads VSP exam reimbursement from `VSP EXAM $<n> ALLOW`, never from `CONTACT` / `FRAME` plan names.
    - `Assignment/assignment_verifier/formatter.py`: refuses to guess `E0` when `exam.eligible=True` and `copay=None` (`needs_review` + `missing_exam_copay`).
  - **`N. Notes` cross-check, missing-segment flags & EyeMed table wait:**
    - `TabNotes/tab_notes/note_engine.py`, `models.py`, `io_loader.py`: rejects `N. Notes` dropping `CLE` present in `appointment_note`; propagates upstream `missing_*`, `assignment_lookup_needed`, and `blank_tab_insurer_check_other_carriers` flags into `flags` and `warnings`.
    - `Eyemed/eyemed_verifier/runner.py`: waits up to 5s (and clicks `Show Member Benefits` if visible) when `#facetsElig` appears before `.member-benefits-table` finishes rendering.
  - Updated `Eyemed/SPEC.md`, `Assignment/SPEC.md`, and `TabNotes/SPEC.md`.
  - **Tests verified:** `Eyemed` **37/37 OK**, `Assignment` **49/49 OK**, `TabNotes` **42/42 OK** (updated to **43/43 OK** below).
- **`TabNotes` jammed-line splitter & new RevolutionEHR login check (`TabNotes/`, OS vault):**
  - Added `_split_jammed_note_lines()` (`JAMMED_SIGNOFF_SPLIT_RE`) in `TabNotes/tab_notes/note_engine.py` and used it in `_apply_note_lifecycle()` and `_already_has_practice_note()` so existing `-A`/`-D` sign-offs jammed against `Together:`, `2D text`, `1/2D text`, `SD text`, `Ins text`, or a leading date (`MM/DD/YY`) are split onto separate lines and replaced instead of duplicated. Added regression test in `TabNotes/tests/test_note_engine.py` (**43/43 OK**).
  - Verified the new `scripts.revolution` login in Windows Credential Manager via a read-only fresh headless Chromium check (`signed_in: True`, no 2FA or live-session prompt). `Claims/browser_state/chromium_profile` was not wiped since it is shared with EyeMed/VCP/TAB.
- **Wed–Sat catch-up run status (Office PC, 2026-12-29, zero-PHI summary):**
  - `Assignment` (VCP) `--read-only-submitted --write-tab-notes` for `2026-12-30`–`2027-01-01` (12 records): exit `0` — `3` `eligible` (`TabNotes`: `2` skipped `already_approved`, `1` `needs_review` no schedule match), `3` `portal_error`, `6` `not_submitted_in_vcp`.
  - `Eyemed` catch-up (`2026_12_30`–`2027_01_02`, `--headless --delay 6`): aborted cleanly on `2026_12_30` with exit code `2` (`AccountLockedError` — temporary EyeMed search-volume lock detected; zero retries; `2026_12_31`–`2027_01_02` not attempted).
  - Note: EyeMed anti-lockout (`00587a0`) and typo matching (`ba3ae4d`) were already committed on `main`. Unrelated local edits in `Claims/` and untracked `Eyemed/em_scorecard.py` were left unstaged.

## Completed (Office PC, 2026-12-28)
- **Not-using-insurance `OOP unconfirmed` & `-D/-A` sign-off guard (`TabNotes/`, `Eyemed/`, `Assignment/`):**
  - Updated `TabNotes/tab_notes/note_engine.py`, `TabNotes/SPEC.md`, and `TabNotes/tests/test_note_engine.py`: patients marked `cashPatient = No` with all insurance fields blank (and unconfirmed OOP) now write `<M/D/YY> EM not found. -A` in both appointment text boxes (or keep the incoming `EM not found.` note) and `<initials> OOP unconfirmed` in `N. Notes` (`30/30` unit tests passing).
  - Updated `Eyemed/eyemed_verifier/parsers.py` (`ALREADY_VERIFIED_NOTE_RE`) and `Assignment/assignment_verifier/parsers.py` (`PRACTICE_VERIFIED_NOTE_RE`) to require `-D` or `-A` sign-off (`-[AD]`) so staff-written `EM`/assignment notes marked `Approved` are not skipped (`18/18` EyeMed, `14/14` Assignment tests passing).

## Completed (Office PC, 2026-12-24)
- **Live Superior Vision & Eyefinity VSP Plan Summary fixes (`Assignment/assignment_verifier/runner.py`):**
  - Live-verified Superior Vision on VCP (`Completed` / `eligible`, extracting plan name, exam, frame, CLS, ID, and Auth) and live-verified Eyefinity VSP exam copay extraction end-to-end (`found=True, exam_eligible=True, exam_copay=25`, matching VCP).
  - Fixed 4 live Eyefinity issues in `Assignment/assignment_verifier/runner.py`: Angular SPA waits after Search click (`mat-row` renders asynchronously) and `patient-selection` → `coverage-summary` (`#coverage-summary-vsp-plan-summary-link`), masked birth-year matching (`_dob_matches()` for `MM/DD/XXXX` instead of crashing `parse_date()`), and `networkidle` + `#accordion-title-1` expansion (with `text_content()` fallback) in `_extract_exam_copay_from_plan_summary_popup()`.
  - Verified Eyefinity Playwright mock-DOM test (`OK`) and `Assignment/tests/` (`48/48` OK prior to popup tweak).
- **Wired `--write-tab-notes` into `Assignment/VCP` & re-enabled Muse Mail triggers (`Assignment/`, `schedule_watcher.py`):**
  - Added `--write-tab-notes` and `--tab-notes-root` to `Assignment/verify_assignment.py` to invoke `TabNotes/run_tab_notes.py` for writable results (`eligible`, `not_eligible`, `not_found`, `need_id`) **before** `--notify-muse-on-complete`.
  - Updated `launch_background_vcp_verifier()` in `schedule_watcher.py` to pass `--write-tab-notes` by default (`write_tab_notes=write_tab_notes`, opt-out via `--no-write-tab-notes` / `SCHEDULE_WATCHER_WRITE_TAB_NOTES=0`).
  - Updated `Assignment/tests/test_schedule_watcher_vcp.py` (`7/7` OK), ran headless `TabNotes` on `12/24` VSP results, sent `NEW 12/24` Muse trigger, and re-enabled automatic Muse Mail triggers (`SCHEDULE_WATCHER_SEND_EMAIL=1` in local `.env`).
- **EyeMed `"Member Extended Search"` modal/overlay dismissal & visible-aware waits (`Eyemed/`):**
  - Root cause: on `"Member not found."`, EyeMed opens a jQuery UI `"Member Extended Search"` dialog with a full-viewport `.ui-widget-overlay` that intercepted subsequent `a[href='membersearch.emvc']` clicks until the 30s timeout (`portal_error`). Additionally, `results_container_selector` used `.first.wait_for(state="visible")`, which timed out if a hidden no-results banner preceded a visible results/details section in DOM order.
  - `Eyemed/eyemed_verifier/selectors.py`: added `modal_overlay_selector` (`.ui-widget-overlay, .ui-dialog:visible`) and `extended_search_no_selector` targeting visible `"No"` buttons / `.ui-dialog-titlebar-close` inside `.ui-dialog:visible`.
  - `Eyemed/eyemed_verifier/runner.py`: added `_dismiss_blocking_modals()` (clicks visible `"No"` — never `"Yes"` — waits up to `2000ms` for `.ui-widget-overlay` hidden, falls back to `Escape` with `1500ms` wait), called it on both no-results branches in `_collect_search_rows()` and before clicking `new_search_selector` in `_prepare_clean_search_form()` (with direct `href` `urljoin` `goto` fallback if click is still intercepted), and added `_wait_for_any_visible()` (50ms poll) replacing `.first.wait_for(state="visible")` and `no_res.first.is_visible()` in `_collect_search_rows()`.
  - `Eyemed/tests/test_runner_and_playwright_dom.py`: added synthetic test `test_extended_search_modal_overlay_dismissed_allows_search_b_and_not_found_retry` asserting `.ui-widget-overlay` / `"Member Extended Search"` dismissal via `"No"` (`yes_clicked == 0`, `no_clicked == 4`), stale-ID Search B recovery to `eligible`, and absent patient completion as `not_found`.
  - Verified `Eyemed` offline test suite (`31/31` OK) and read-only live re-verification of all 3 previously modal-blocked cases (`0` `portal_error`, `0` `needs_review`: `2` `eligible` via Search B recovery, `1` `not_found` headless via Windows Credential Manager auto-login retry).
  - Kept `Eyemed/em_scorecard.py` untracked (not bundled into this commit).

## Completed (Office PC, 2026-12-23)
- **Claims read-only TAB fallback & sign-in hardening (`Claims/`):**
  - Added `VSP_EXAM_GROUP_MAP` and `parse_tab_plan_note()` in `Claims/claims_workflow/rules.py` to fall back to read-only TAB appointment notes and `birthDate` when VCP returns `vcp_not_found`, `vcp_not_eligible`, or `missing_vcp_dob`: extracts `VCP name:` (re-queries VCP), member `ID`, `Auth`, `Primary` subscriber, and VSP exam copay (`$55` total payment rule with `$0/$55` → `$0/$50` `1840183` fallback); never invents `Auth "1"` for non-VSP carriers.
  - Added confirmed read-only TAB selectors (`appDate`, `go`, `scheduleForm`, `birthDate`, `notes`, `reason`) in `Claims/claims_workflow/selectors.py`, implemented `lookup_tab_plan_detail()` in `Claims/claims_workflow/runner.py` (never clicks `finished`/`save`, scoped to `a[href^="javascript:edit('a',"]`, strips trailing exam markers + suffixes like `EP E`/`NP EEX`, logs `[tab-fallback]` diagnostics), and documented the fallback in `Claims/SPEC.md` (zero PHI).
  - Hardened `ensure_tab_signed_in()` in `Claims/claims_workflow/runner.py` to wait for `b2clogin.com` redirect, run `_vault_autofill(page, "scripts.tab")`, and handle post-login JWT retry (matching `TabNotes`).
  - Added `test_parse_tab_plan_note_vsp_55_rule_alt_name_and_non_vsp_guard` in `Claims/tests/test_io_rules_and_formatter.py` (`36/36` unit & Playwright DOM tests passing, zero warnings). Completed live `--mode file` runs (`36` filed on Dec 22; `5` filed on Dec 23).
- **Headless `TabNotes` login wait, `BCBS` routing & VCP submit hardening (`TabNotes/`, `Assignment/`):**
  - `TabNotes/tab_notes/runner.py`: added post-autofill B2C redirect/schedule poll loop (up to 45s, 500ms interval) in `ensure_signed_in()` so headless EyeMed -> TAB note writes no longer stall on `signin_stalled`; verified live headless `--dry-run-live` (`exit 0`, `<10s`).
  - `Assignment/assignment_verifier/parsers.py`: added `"bluecross"` and `"blueshield"` to `classify_carrier()` so non-FEP/non-Blue-View BCBS variants route to `no_portal` (`verify_by_phone`) instead of VCP dropdown timeout; verified live `--read-only-submitted`.
  - `Assignment/assignment_verifier/runner.py`: defaulted missing dependent `subscriber_dob` to `"01/01/1900"` in `#SDateOfBirth` and added pre-submit visible-empty name re-fill guard (`#memberLastName`, `#SLastName`, subscriber first name) for carrier-change JS resets; verified live headless VSP dependent submission (`Completed` / `eligible`).
  - Added synthetic tests in `Assignment/tests/test_formatter_and_parsers.py` and `Assignment/tests/test_runner_and_playwright_dom.py`; verified `Assignment/` (`48/48` OK) and `TabNotes/` (`39/39` OK).
- **Headless `TabNotes` cookie reuse & EyeMed `"Member not found."` fix (`TabNotes/`, `Eyemed/`):**
  - Updated `TabNotes/run_tab_notes.py`: added `--storage-state-file` (defaulting to root `playwright_state.json`, refreshed every 10 minutes by `schedule_watcher.py`) and `_restore_session_cookies()` so headless `TabNotes` stays signed into TAB automatically instead of stalling at manual sign-in.
  - Updated `Eyemed/eyemed_verifier/selectors.py` and `Eyemed/eyemed_verifier/runner.py`: added `:text('Member not found')` / `:text('No active members were found')` to `results_container_selector` and `no_results_selector` (and matching phrases in `_collect_search_rows()`) so non-EyeMed patients return clean `not_found` / `out_of_scope` instead of timing out as `portal_error`.
  - Verified `Eyemed` (`30/30` OK), `TabNotes` (`39/39` OK), live headless `--dry-run-live`, and 2 live headless TAB note writes with `read_back_verified=True`.

## Completed (Office PC, 2026-12-22)
- **Claims live payments recording, `Always Vision` skip & EOD automations (`Claims/`):**
  - Added `Always Vision` (`Alwaysvision` / `AlwaysCare`) as an `"other_portal"` carrier in `Claims/claims_workflow/rules.py`, `runner.py`, and `SPEC.md` so EyeMed assignment filing skips it cleanly without calling VCP or EyeMed.
  - Fixed RevolutionEHR live payment batching and posting in `Claims/claims_workflow/rules.py`, `selectors.py`, and `runner.py`: kept `Aetna` in its own payment batch (separate from `Eyemed` in Rev's payer picker), deduplicated `post_decisions` by Rev invoice number, wired real `Accounting -> Payments -> Insurance` navigation and payer-filter modal, implemented multi-pass `cb.focus()` + `Space` virtual-scroll AG-Grid selection (with `.ag-checkbox-input-wrapper` `force=True` fallback and fail-loud missing-invoice guard), and verified live `Apply Payments` completion.
  - Verified `35/35` unit & Playwright mock-DOM tests passing (`Claims/tests/`, zero warnings) and completed a live `--mode payments --max-provider-location 0` run posting `70` invoices (`$3,168.00` total across `Eyemed` 68, `Davis` 1, `Aetna` 1; `0` errors).
  - Created two **DISABLED** EOD scheduled automations on the Office PC (`EOD Claims Filing` at 7:00 PM Pacific and `EOD Claims Payments` at 7:20 PM Pacific on Mon/Thu/Fri/Sat).
- **Assignment VCP `last_name_mismatch` handling (`Assignment/`):**
  - Updated `Assignment/assignment_verifier/formatter.py`, `Assignment/assignment_verifier/runner.py`, `Assignment/SPEC.md`, and `Assignment/tests/test_runner_and_playwright_dom.py` so `last_name_mismatch` no longer halts at `needs_review`, retains `last_name_mismatch` in `flags`, allows VSP Eyefinity fallback if VCP shows exam ineligible, and appends `VCP name: <VCP Name>.` (title-cased) to `appointment_note`.
  - Added synthetic unit test `test_last_name_mismatch_proceeds_and_records_vcp_name` and verified `47/47` tests passing (`Assignment/tests/`).
- **WorkSchedule headless redacted screenshot email mode, scheduled tasks & exam counter fix (`WorkSchedule/`):**
  - Added `--mode redacted-screenshot` in `WorkSchedule/check_work_schedule.py` + `WorkSchedule/work_schedule/redacted_screenshot.py`: runs headless by default (`--headed` opt-in), redacts patient names from the TAB grid while keeping color-coded statuses, exam types (preserving `CL` modifiers like `NP CL`), patient ages from TAB DOB (`birthDate`), and actual `N. Notes` column text (with roster patient names scrubbed), verifies zero patient names before capture, and emails the PNG + zero-PHI summary via Gmail SMTP (`--email-to`, `--screenshot-out`, `--no-email`, `--tomorrow`, `--workdays-only`).
  - Registered 3 Windows Task Scheduler jobs on the Office PC (`WorkSchedule_RedactedEmail_Nightly10PM` daily 10 PM for tomorrow workdays, `WorkSchedule_RedactedEmail_Weekday9AM` Mon/Thu/Fri 9 AM, `WorkSchedule_RedactedEmail_Saturday8AM` Sat 8 AM).
  - Fixed exam counting in `WorkSchedule/work_schedule/classifier.py` (`parse_tab_cell_text` + `classify_appointment_type`) to handle `CL` modifiers (`NP CL`, `EP/CL`, etc.), trailing markers, and descriptive appointment type strings; verified `29/29` unit + Playwright DOM tests passing (`WorkSchedule/tests/`) and confirmed live headless `--no-email` count matches all 5 exams on `2026-12-24`.
- **Schedule Watcher -> Headless EyeMed -> Headless TAB Notes pipeline (`schedule_watcher.py`, `Eyemed/`, `TabNotes/`):**
  - Added `--headless` support to `Eyemed/verify_eyemed.py` and `TabNotes/run_tab_notes.py` (unattended fail-fast `SignInFailedError` / `SignInStalledError` when manual login or 2FA is needed).
  - Preserved `appointment_date` and `appointment_time` through `Eyemed/eyemed_verifier/models.py`, `io_loader.py`, and `formatter.py` onto every `VerificationResult` JSON record so `TabNotes` resolves the exact slot.
  - Added `--write-tab-notes` (and `--tab-notes-root`) to `Eyemed/verify_eyemed.py` to hand writable verified records (`eligible`, `not_eligible`, `materials_only`, `not_found`) to `TabNotes/run_tab_notes.py` (logging to git-ignored `TabNotes/inputs/eyemed_<ts>.json` and `TabNotes/runs/tab_results_eyemed_<ts>.json`).
  - Wired `filter_eyemed_eligible_patients()` and `launch_background_eyemed_verifier()` into `schedule_watcher.py` (default enabled; opt-out via `--no-pull-eyemed` / `SCHEDULE_WATCHER_PULL_EYEMED=0` and `--no-write-tab-notes` / `SCHEDULE_WATCHER_WRITE_TAB_NOTES=0`), plus `--pause-muse` / `--no-email` (`SCHEDULE_WATCHER_SEND_EMAIL=0` currently set in local `.env` to suppress Muse Mail `NEW MM/DD` and VCP completion emails).
  - Added unit tests in `Eyemed/tests/test_runner_and_playwright_dom.py` (strictly synthetic data); verified `Eyemed` (`30/30` OK), `TabNotes` (`39/39` OK), and live read-only `schedule_watcher.py --dry-run --pause-muse` (exit 0).
- **Schedule Watcher exam-type name cleanup (`schedule_watcher.py`, `Assignment/tests/test_schedule_watcher_vcp.py`):**
  - Fixed exam-type tokens (e.g. `NP`, `EP`, `CL`) leaking into patient names sent to VCP by reading clean TAB form fields (`firstName`/`lastName`/`patientName`) in `_read_new_appointment_detail()` and stripping leading/trailing exam-type markers via `_strip_exam_type_markers()` in `_split_person_name()` and `build_assignment_patient_from_detail()`.
  - Added `test_strips_exam_type_markers_and_prefers_form_overrides` in `Assignment/tests/test_schedule_watcher_vcp.py` (`7/7` OK); re-ran `Total Recall Schedule Watcher` and launched a cleaned headless VCP re-run for the 8 affected `12/22`–`12/23` watcher rows (`Assignment/inputs/rerun_cleaned_20261222.json`; 5 older `12/24` and `12/28` rows with `EP <1-char>` trailing artifacts left out pending a live TAB re-read).
- **Schedule Watcher all-calendar-day scan (`schedule_watcher.py`, `Assignment/tests/test_schedule_watcher_vcp.py`):**
  - Updated `get_target_workdays()` (committed in `2faa532`) to scan every calendar day from `today` through `today + 6 days` so occasional Tue/Wed/Sun clinic days with booked patients are covered automatically.
  - Added regression test `test_get_target_workdays_includes_all_calendar_days` in `Assignment/tests/test_schedule_watcher_vcp.py` (`6/6` OK) and verified live 7-day `schedule_watcher.py --dry-run` (exit 0).

## Completed (Office PC, 2026-12-18)
- **Claims live filing, void-and-resubmit, duplicate protection & Rev authorization (`Claims/`):**
  - Wired full live EyeMed Assignment Claim 4-step wizard (`Create Claim` -> `Exam / Diagnosis` with `#selectedExamType`, `#selectedDiagnosisCode = H52.13`, `#diseaseReporting = "false"` -> `Usual Charges` `input[name='ucItems[0].charges'] = 100` -> `Review` POS guard verifying `$100.00` sum, Insurance Payment `> $0.00`, Member Resp `< $100.00`, and no `"Service not covered by plan"` remark -> single `#submitClaimButton` click -> `2001xxxxxxxx` Claim # capture).
  - Wired EyeMed Void Confirmation controls (`#selectedVoidReasonCode = 'na5'` `'Claim Submitted In Error'`, `#ackId` checkbox, enabled `#voidClaim`) and optional `patient_name`/`dos` filtering in `void_eyemed_claim`.
  - Fixed EyeMed duplicate check (`search_eyemed_submitted_and_pending`): switches to `Assignment Claim` tab, paginates `#facetsClaimSearchResults_next`, caches `Pending Payment` + `Paid`, retries once and aborts with `SignInFailedError` if `Pending Payment` returns `0 rows`, and falls back to filtered `(patient_name, dos)` search to defeat EyeMed's 100-row unfiltered cap.
  - Fixed VCP detail extraction (`lookup_vcp_detail`): parses `#benefitDetailsModel` in DOM order to select the `Exam :` section (avoiding duplicate-ID `VSP CONTACT` and `Frame/Lens` blocks while allowing non-VSP `CONTACT ALLOWANCE` exam plans), skips `"Member was not found"` / `"dependent was not found"` rows when later valid `Completed` rows exist (reloading `submittedrequest.emvc` between rows), marks standalone not-found rows `vcp_eligible=False`, and widens `_compute_vcp_search_windows` to ~15 days before DOS + 3 days after.
  - Added `non_exam_plan_hold` (VSP contacts-only) and `other_cpt_codes_hold` in `rules.py`, plus `SPEC.md` updates (including VSP *"VCP ineligible, but VSP site eligible"* `$55` total payment rule with `$0/$50` `1840183` fallback when `$0/$55` is unavailable).
  - Fixed RevolutionEHR invoice authorization (`div.btn.active` toggle selectors; removed raw body-text `\bAuthorized\b` false positive), added `AlreadyFiledItem.authorized_verified` tracking in `models.py`/`formatter.py`, and added `--max-filings 0` authorize-only pass plus `--max-filings N` attempt cap.
  - Launched headed Chromium with `--start-minimized` and removed unconditional `bring_to_front()` calls (retaining `bring_to_front()` + saved-password autofill retry only when a live login form isn't auto-populated).
  - Verified `35/35` unit & Playwright mock-DOM tests passing (`Claims/tests/`, zero warnings) and completed full 47-row Dec 17 Pending live batch (`47/47` filed & verified `Authorized` in Rev; 3 wrong-plan `VSP CONTACT` claims voided & resubmitted under `VSP EXAM` groups; 3 duplicates voided leaving only original `Paid` claim).
- **Schedule Watcher -> Headless VCP trigger & Muse completion loop (`schedule_watcher.py`, `Assignment/`):**
  - Wired `schedule_watcher.py` to detect newly booked TAB appointments, extract details for new VCP-eligible slots only (keeping `seen_appointments.json` strictly zero-PHI and keeping immediate `NEW MM/DD` Muse Mail triggers), and launch detached headless `Assignment/verify_assignment.py --headless --ephemeral --state-file Assignment/runs/state.json --poll-interval 120 --poll-timeout 14400 --notify-muse-on-complete` (opt-out via `--no-pull-vcp` or `SCHEDULE_WATCHER_PULL_VCP=0`).
  - Added `--headless`, `--notify-muse-on-complete`, and `--notify-muse-prefix` (default `NEW`) to `Assignment/verify_assignment.py` so Muse Mail receives one zero-PHI `NEW MM/DD` trigger per distinct appointment date when VCP finishes (`eligible`, `not_eligible`, `not_found`, or `incomplete_missing_employer`); skips SMTP when only `pending`/`skip_already_verified`/`out_of_scope`/`no_portal`.
  - Added unit tests in `Assignment/tests/test_schedule_watcher_vcp.py`. Verified `44/44` offline unit + Playwright mock-DOM tests passing (`Assignment/tests/`) and live `schedule_watcher.py --dry-run` passing cleanly (`0` errors, `0` new).
  - Coordination agreed with user: this script owns VCP submission; Muse stays read-only on VCP `Submitted Request` and keeps owning the EyeMed-before-texting gate (`eyemed_check_before_text`).

## Completed (Office PC, 2026-12-17)
- **TAB Notes Dec 17 rule deltas (`TabNotes/`):**
  - EM materials-only (`note_engine.py`, `models.py`, `io_loader.py`, `SPEC.md`): sets `insStatus = Approved`, leaves `cashPatient` untouched, and emits `needs_exam_oop_confirmation`.
  - Concatenated VSP last-4 ID hunt (`hunt_vsp_member_id` in `note_engine.py`): matches `(?<!\d)(\d{4,})(?!\d)` on `primary_insurance_name` (e.g. `VSP1302`), rejecting all-zeros (`0000`).
  - Optos validator (`validate_verification_notes` in `note_engine.py`): rejects `Optos` in both `appointment_note` and `notes_column_note` when exam is `not_eligible` or `materials_only`.
  - Verified `39/39` offline unit + Playwright DOM tests passing (`TabNotes/tests/`).

## Completed (Office PC, 2026-12-16 / 2026-12-15)
- **Assignment / VSP verifier Dec 14 rule alignment & live hardening (`Assignment/`):**
  - Updated `Assignment/assignment_verifier/formatter.py`, `parsers.py`, `models.py`, `io_loader.py`, `runner.py`, `verify_assignment.py`, `SPEC.md`, and `README.md` for Dec 14 Muse rules and decisions (#1–#12, #14):
    - Eyefinity fallback triggers on **any** VCP VSP exam not-eligible result (with or without `next_eligible`) or VCP not-found, plus the step-12 safety guard (`eyefinity_fallback_required`).
    - Carrier routing: `Cigna`, `Aetna`, `EyeMed`, `Humana Vision`, and `Anthem Blue View Vision` -> `out_of_scope` (`route_to_eyemed`); `FEP Blue` -> `Davis` (`FEP (Davis TO)`); non-FEP/non-Blue-View `BCBS` -> `no_portal` (`verify_by_phone`).
    - Removed `id_mismatch` and `id_mismatch_detail`; retained MetLife -> VSP auto-substitution when no matching MetLife plan lists.
    - ID hunt parses concatenated carrier+digits (`VSP5231`, trailing digits) and checks `prior_appointment_notes` before `need_id`; VCP uses full ID in `#insurance` (+ optional `#lastSsn`), while Eyefinity uses separate `#member-search-full-id` vs `#member-search-last-four`.
    - Non-EyeMed `not_found` notes include `Tried ID = ...`; `need_id`, `not_found`, and `not_eligible` set `flag: eyemed_check_before_text`; `Primary` clauses title-case names with `M/D/YY` DOB; multi-word last names take all initials; VSP filing extract emits `Auth 1` (while JSON `plans[].auth_id` preserves VCP `auth_id`); `--read-only-submitted` (`allow_submit=False`) and pre-submit newest-row attachment prevent double-submitting against office staff.
  - Hardened live VCP & Eyefinity Playwright backends (`runner.py`, `selectors.py`, `verify_assignment.py`):
    - VCP: plain-text `#benefitDetailsModel` header regex fallbacks + `N/A` regex fix, `"member was not found"` footer detection (covering both `"with the information provided"` and Superior Vision `"using information provided"`), `Contact Lens Fit & Follow-up` non-leak, blank `SvBenefit` suppression, 6-day `Submitted Request` date-window filter (`#datepickerfrom`/`#datepickerto`/`#MainContentbtnSearch`), `"In Process"` / `"queued"` status normalization to `Pending`, post-popup dialog dismissal + `membersearch.emvc` direct fallback in `submit_search()`, VCP login redirect wait, placeholder `0000` ID override with `hunted_id`, multi-word portal last-name reconciliation, and anchored `Assignment/runs/` default paths.
    - Eyefinity: confirmed live selectors (`EyefinitySelectors.confirmed_on_live_run = True`, `[id='0-availability-0']`), Angular keystroke+`Tab` fallback, two-step `patient-selection` -> `coverage-summary` navigation, `about:blank` `VSP Plan Summary` exam-copay-only popup extraction, closed-tab recovery, `secure-welcome`/`login-forward` redirect wait, and `input[id*='otp' i]` fix avoiding false OTP trigger on `forgotPasswordLink`.
  - Verified `39/39` offline unit + Playwright mock-DOM tests passing (`Assignment/tests/`), live 22-patient `--read-only-submitted` run, live Eyefinity vault auto-login without manual pause, and multi-carrier live VCP submission test (`VSP`, `SPECTERA`, `Superior Vision`, `MetLife`, `Davis Vision` diagnostics).
- **TAB Notes rule alignment, pipeline bridge, performance & live verification (`TabNotes/`):**
  - Updated `TabNotes/tab_notes/note_engine.py`, `models.py`, and `SPEC.md` for Dec 4–14 Muse rules:
    - Fixed `Complete` status guard (`{"complete", "completed", "checked out"}` + `not has_finished_button`) on same-day cancels.
    - Deprecated `out_of_state_address` and `id_mismatch` to no-ops (no note, flag, or `Check DOB, copay.`; `Check DOB, copay.` gated to `check_dob_copay`).
    - Placed `LEE` in `notes_column_note` only (never `appointment_note`).
    - Added EM `materials_only` support (never forces `cashPatient = Yes`) and Dec 14 EyeMed-check gate (`eyemed_checked` / `EM not found`) before VSP `need_id` / `not_found`.
    - Added validator checks rejecting `Auth` on VSP, plan names on single-plan EM notes, and portal explanatory sentences.
  - Hardened `TabNotes/tab_notes/runner.py` & `selectors.py`: DIF clicks run before any form edits (with dialog handling + reopen on reload), §3.2 form-save fallback writes full note to `EventForm` bottom `textarea[name="notes"]`, locked `N. Notes` slot retries twice then falls back to adjacent slot below, duplicate `N. Notes` cleanup + stray middle-column note migration.
  - Added flat `Eyemed` / `Assignment` JSON ingestion (`io_loader.py`), `--date YYYY-MM-DD` override (`run_tab_notes.py`), and `resolve_schedule_match` (`name + DOB` schedule bridge, emitting `needs_review` on missing/ambiguous matches) using a single-IPC schedule snapshot + cached resolved state.
  - Switched Antigravity-written `TabNotes` sign-off from `-D` to `-A` (`_normalize_signoff_to_a`, rejecting `-A`/`-D` in `N. Notes`) and added identical Muse `-D` note skipping (`identical_muse_note`, preserving Muse's `-D` when note content matches regardless of date).
  - Verified `38/38` offline unit + Playwright DOM tests passing, `--dry-run-demo` (`4/4`), 22-patient `--dry-run-live` against flat `Assignment` output, and live `--supervised` write on an `eligible`/`Approved` EyeMed patient (`insStatus='Approved'`, `cashPatient='Yes'`, `finished` + `EventForm save` read-back verified).
- **EyeMed cross-check & rule updates (`Eyemed/`):**
  - Updated `eyemed_verifier/formatter.py` and `Eyemed/SPEC.md`:
    - Multi-plan format: `MM/DD/YY <N> EM plans.` header line, one plan per line starting `EM <trimmed name> ... ID <id>.` (lower exam copay first, labels trimmed only when needed to stay `<= 100` chars, single trailing `-D` on the last line); Notes column uses the lower-copay eligible plan's Optos (`< $39`) + CLE.
    - Removed `id_mismatch` flag and `id_mismatch_detail` output completely.
    - Added Cigna routing (`cigna_check_eyemed_first`): check EyeMed by name/DOB first; if not found, `status="out_of_scope"`, `flags=["route_to_cigna"]`, `carrier_label="Cigna"`.
    - Added materials-only support (`EM materials only.` + `status="materials_only"`, `tab_status=None`, `flags=["needs_exam_oop_confirmation"]`).
    - 3-way declining-balance formatting: Microsoft General `F/CLS500.` (no `combined` line), shared CLE+materials `CLE/materials combined <amt>.`, and non-CLE combined materials `F/SV/CLS<amt> combined.` (or `F/CLS<amt> combined.` when SV has its own copay).
    - Omit `Optos` in both notes when exam is not eligible or materials-only; keep trailing CLE premium allowances (`0/90%-40`, `0/90%-55`).
  - Updated `eyemed_verifier/parsers.py` and `eyemed_verifier/models.py`: percentage exam copays (`E10%` / `10%`), standard CLE `"Not covered"` / `"100% of retail"` (`CLE 100%/90%.`), Optos `"Covered in full"` / `"Paid in full"` → `Optos 0.`, materials-only table/text parsing, and multi-word/hyphenated last-name initials in `PatientInput.initials`.
  - Updated `eyemed_verifier/runner.py`: hard-gated waiting for `#facetsElig` / `.member-benefits-table` / Routine tab before checking `medical_tab_present`.
  - Updated `Eyemed/tests/test_formatter_and_parsers.py` and `Eyemed/tests/test_runner_and_playwright_dom.py` (`27/27` offline unit + Playwright DOM tests passing, strictly synthetic data).

## Completed (Office PC, 2026-12-12 / 2026-12-11)
- **TAB Notes live verification & dry-run tooling (`TabNotes/`):**
  - Confirmed `Intake Forms` (`Incomplete`) row and DIF `Send Email Reminder` (`a.text-underline-link[onclick*="sendEmail"]`) selector on a live Incomplete NP appointment (`--discover-details`).
  - Confirmed `finished` (`validationInsuranceParams`) commits Update Appointment edits (`reason`, `notes`) and `EventForm` `save` commits `N. Notes` (`eventName`) with read-back verified on a supervised live write (`--supervised`).
  - Updated `TabNotes/tab_notes/selectors.py` (`confirmed_on_live_run = True`) and `TabNotes/SPEC.md` (§1.3 & §5).
  - Verified Windows Credential Manager (`SITE_TAB`) autofill + persistent `browser_state/tab_profile` login reuse across live runs.
  - Added `--dry-run-live` mode in `TabNotes/run_tab_notes.py` and `TabNotes/tab_notes/runner.py` (`TabNotesBatchRunner(..., dry_run=True)`) for strictly read-only Current TAB vs. Planned diffs without saving or clicking DIF links.
  - Updated `_parse_flags()` in `TabNotes/tab_notes/io_loader.py` to accept `list[str]` flags emitted by `Assignment` and `Eyemed` outputs.
  - Verified `TabNotes` offline unit + Playwright DOM suite (`22/22` passing, including `test_dry_run_live_never_writes_and_returns_planned_diff`), `--dry-run-demo` (`4/4`), and a 22-patient live `--dry-run-live` shadow run across two clinic dates (zero errors, zero unintended writes).

## Completed (Office PC, 2026-12-10)
- **EyeMed live portal fixes & verification (`Eyemed/`):**
  - Updated `eyemed_verifier/selectors.py` (`provider_select_selector` to support `#providerSelect` / `select[name='provIdx']` and added `show_benefits_link_selector`) and `eyemed_verifier/runner.py` (automatically click `"Show Member Benefits"` when `table.member-benefits-table` is hidden).
  - Updated `eyemed_verifier/parsers.py`: added generational last-name suffix matching (`jr`, `sr`, `ii`, `iii`, `iv`, `v`, including concatenated suffixes) in `filter_matching_rows`, and updated `normalize_plan_name_case` to strip trailing parenthetical numeric group IDs while preserving EyeMed plan-code acronyms.
  - Updated `eyemed_verifier/formatter.py` and `Eyemed/SPEC.md` for the Dec 10, 2026 note rules:
    - `Optos <amount>.` placed right after exam copay in both `appointment_note` and `notes_column_note` when under `$39` (omitted at `$39+`).
    - Dropped `out_of_state_address` flagging from verification output and reports.
    - Emit discount-only contacts (`CLS<pct>% off retail.`) when no CLS dollar allowance exists (excluding declining-balance/Microsoft General plans).
    - Microsoft General `$500` exception: emits `F/CLS500.` with no `CLE/materials combined` line (other shared declining balances retain `CLE/materials combined <amount>.`).
  - Updated `Eyemed/tests/test_formatter_and_parsers.py` (`26/26` offline unit + Playwright DOM tests passing) and confirmed live batch + single-patient suffix verification against `claims.eyemedvisioncare.com`.

## Completed (Office PC, 2026-12-04)
- Added `shared_creds.autofill_login()` (best-effort OS-vault login autofill; never raises, never logs secrets; falls back to manual sign-in) and wired it into `WorkSchedule` (TAB; also used by `schedule_watcher.py`), `TabNotes` (TAB), `CL_Trials` (Luna/Luxottica login page), and `Claims` (VCP, RevolutionEHR, TAB). Added `save_logins.py` (`--only tab revolution luna vcp eyefinity`, `--clear`) to save logins in one pass. Test suites pass; TAB headless autofill verified live.
- Saved EyeMed, TAB, RevolutionEHR, Luna, VCP, Eyefinity logins to Windows Credential Manager (per-machine; not in git).
- `schedule_watcher.py`: login verified, dry-run OK, baseline recorded in `seen_appointments.json`; created Windows Task Scheduler job "Total Recall Schedule Watcher" (every 10 min, while logged in, no overlap, 8 min limit).

## Completed (Office PC, earlier)
- Pulled `CL_Trials` Luna dropdown/AJAX hardening from Mac (`main`).
- Created the 7 matching project conversations under `Scripts` in Antigravity on the Office PC.
- Enabled persistent browser login profiles across all 7 tasks:
  - `WorkSchedule/check_work_schedule.py` + `work_schedule/runner.py`: added `--profile-dir` (defaulting to `WorkSchedule/browser_state/tab_profile`) and `--fresh-session` opt-out for both normal runs and `--discover`.
  - `CL_Trials/order_cl_trials.py` + `cl_trials_orderer/runner.py`: changed `--profile-dir` default to absolute `CL_Trials/browser_state/luna` and wired it into `--discover`.
  - `Eyemed/verify_eyemed.py` + `eyemed_verifier/runner.py`: wired persistent `--profile-dir` into `--discover` and `--discover-detail`.
- Added native Windows Credential Manager support (`advapi32.dll`) to `Eyemed/eyemed_verifier/vault.py` and `Assignment/assignment_verifier/vault.py` (+ `default_credential_vault()` in `Assignment/verify_assignment.py`) so `--save-login` / `--clear-login` and automatic vault login work on Windows as well as macOS.
- Added unit tests for the new CLI persistence defaults and Windows Credential Manager round-trips; verified all 6 project test suites pass on Office PC.

## Completed (Mac)
- Pulled `AGENTS.md` and `HANDOFF.md` onto Mac (`main`).
- Hardened `CL_Trials/cl_trials_orderer/runner.py` (`PlaywrightLunaBackend`) against Luna portal `ProductName` blur and cascading jQuery AJAX resets.
- Added DOM integration test `test_product_blur_and_ajax_reset_before_review_preserves_qty_and_rx` in `CL_Trials/tests/test_runner_and_playwright_dom.py`.

## Completed (Office PC initial setup)
- Cloned `https://github.com/irtrung/scripts.git` (`main`) to `C:\Users\irtru\OneDrive\Desktop\Scripts` and added `Scripts` as a Project in Antigravity.
- Verified Python `3.15.2` (`C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe`), `playwright` (`1.65.1`) + Chromium, and installed `python-dotenv` (`1.2.4`).
- Created and populated local `.env` (gitignored).
- Added `AGENTS.md` and `HANDOFF.md` for Git-based cross-machine handoff (`handoff` / `resume`).

## Open Items / Next Steps (Office PC)
0. Once EyeMed's temporary search-volume lock clears, run Wed–Sat EyeMed catch-up (`inputs/eyemed_2026_12_30.json` through `eyemed_2027_01_02.json`) one day at a time with `--delay 6 --write-tab-notes`, and review the `3` `portal_error` + `6` `not_submitted_in_vcp` VCP items from the `2026-12-30`–`2027-01-01` run.
1. Run and spot-check `Claims` `--mode payments --dry-run-live` and live batched payment recording in RevolutionEHR.
2. Confirm the Task Scheduler job runs cleanly (Last Run Result 0) and that a real new booking sends `NEW MM/DD`.
3. `TabNotes` is ready for live use; optional spot-check: run `--supervised` once on an `Incomplete` NP appointment to observe the live `Send Email Reminder` click.
4. Live-test vault autofill for CL_Trials (Luna) on next real run; 2FA still needs manual input.

## Open Items / Next Steps (Mac)
- Pull the persistent login, vault, and `autofill_login`/`save_logins.py` updates (`resume`), then run `python3 save_logins.py` on Mac.
- Updated `Assignment/README.md` to describe the cross-platform OS credential vault (Windows Credential Manager / macOS Keychain). Credentials are per-machine: run `--save-login` / `--login` on each machine; they do not sync via git.
- Added `shared_creds/` package (unified OS credential store helper: Windows Credential Manager / macOS Keychain). Not wired into any project yet.
- Confirm live Luna `CL_Trials` Review Order transition on the next trial order run if needed.
