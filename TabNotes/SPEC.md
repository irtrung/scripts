# TAB Notes — Playwright Script Spec

## 0. Scope and safety rules

- **Scope: Total Recall (TAB) notes only.** This spec covers reading appointment data from TAB and writing notes into TAB: the two appointment text boxes (Symptoms and Patient Notes) and the third-column Notes column. It does NOT verify benefits — benefit verification lives in the EyeMed spec (`eyemed-verification-playwright-spec.md`) and the assignment/VSP spec (`assignment-vsp-verification-playwright-spec.md`). This script consumes those specs' output records (verified benefits + pre-composed note strings) and places them correctly in TAB.
- **This script DOES write into TAB.** Unlike the verification specs, which are read-only, the note-placement step writes notes, sets insurance status, and sets communication flags — exactly as the manual benefits runs do. The first live run is supervised by the operator, and every write is verified by reading the note back before the patient is marked done.
- **Never send reminder texts.** The only outbound sends in this workflow are the DIF (digital intake form) email/text links for new patients (§1.4, step 6), each guarded by the audit history. The script never sends a reminder text, never queues one, and never touches the SMS send queue.
- **Credentials:** never hardcode usernames, passwords, or 2FA secrets in code, config, logs, or screenshots. TAB sign-in goes through the saved sjdoc login; the script must pause for manual sign-in when the b2clogin.com challenge appears (see §1.1). Never re-save or replace a password from code.
- **Test data only until the first supervised live run.** All development and testing uses the fake/dummy patients in §4.4. No real patient names, DOBs, member IDs, or phone numbers in code, tests, fixtures, or the repo.
- **One patient at a time, human pace.** Sequential processing only, one signed-in session per day, no parallel sessions or concurrent logins. Do not hammer sign-in: at most one fresh re-sign-in after a failure (see §3.17), then stop and report.
- **Verify after every write.** After writing any note or flag, re-read the appointment / Notes-column event and confirm the text persisted exactly. A write that does not survive read-back is a failed write — follow §3.2 (Notes-column fallback) or report it, never assume it saved.
- **Stop conditions:** any TAB state the spec does not cover, a sign-in that fails twice, a form that will not save even via the Notes-column fallback, or a result the script cannot classify with confidence → stop that patient, record `status: needs_review` with the raw page text, and move on to the next patient. Never guess a note value.

## 1. Navigation & where notes live

### 1.1 Starting URL and sign-in

- Start at `https://examappointments.com/totalrecall` — Total Recall. Do NOT start at `examappointments.com` alone: that loads only a bare welcome page with no sign-in.
- Sign-in goes through **b2clogin.com** with the saved **sjdoc** login. The saved examappointments.com login does NOT cover that Azure B2C sign-in.
- Expected account after sign-in: "Doc, Eye", User ID SJDOC, office TG9669. Use the operator's own account details as the expected values; do not hardcode them in code — read them from the vault/operator config.
- Sign-in quirks (the script must tolerate all of these):
  - A fresh sign-in is slow — the first Sign In click looks unresponsive for about 30 seconds before it submits. Wait for it; do not click again.
  - The first redirect can fail with **"Failed to validate data received – Jwt Token isn't valid"**. On that error, click **"< Back To Home"** (or reload the tab) to re-run the flow; it normally loads the schedule on the retry.
  - If the site says it is in use, or the sign-in stalls, or the page hangs: **close the browser session immediately** — do not sit on the page waiting. Then wait **15 minutes idle with no browser open**, open a fresh session, and try once more. If the second attempt also fails, stop the run and report the exact stalled state. Do not keep retrying or re-save the password. (Repeated failed sign-ins locked the sjdoc account Oct 30–31, 2026; unlocking requires the location's Admin Account holder.)
  - A run riding the operator's live session does NOT verify the saved login — only a fresh sign-in verifies it.
- **PAUSE POINT 1 — sign-in.** If a sign-in form or verification challenge is shown, the script must pause and hand control to the operator (or vault autofill). The script fills username/password only from the vault, never from code.
- **Session lifetime:** one browser session per day, kept for the whole day's work. A live browser session closes after about 2 hours idle — never pre-fill a form and park it.
- If the script gets stuck in a notes or appointment screen, click the **home button or the TAB logo at the top left** to get out.

### 1.2 Opening the schedule and an appointment

1. After sign-in, open the schedule for the date being checked (`form[name="scheduleForm"]`, action `.../action/schedulelist`).
2. **Confirmed date navigation:** The top-right `Weekday | Month D, YYYY` header displays static today's date, while the active loaded schedule date is held in `input[name="appDate"]` (`MM/DD/YYYY`). Single-day navigation uses `input[name="prev"][value="<"]`, `input[name="today"][value="today"]`, and `input[name="next"][value=">"]` (`input[name="endDate"]` + `input[type="button"][value="go"]` is *"Jump Ahead: N weeks"*, not a single-day submit for `appDate`).
3. The schedule has three columns:
   - **Exam column** — appointments. This is where the script clicks to open an appointment.
   - **Middle check column** — never write here. No notes go in the middle check column (retired Nov 24, 2026). If a note is still sitting in the middle column, move it to the Notes column (§1.3).
   - **Third column, "Notes" (header "N. Notes")** — this is where every check-column note goes.
4. Click the appointment block in the exam column to open the **Update Appointment** form (`form[name="scheduleForm"]`, action `.../action/appt/edit`).
5. **Confirmed schedule structure & grid columns:** Schedule rows sit inside the inner schedule table (`td.header.body-text` header row: `colIdx 0 = Time`, `colIdx 1 = Exam`, `colIdx 2 = Middle check`, `colIdx 3 = N. Notes`, `colIdx 4 = Next EE`, `colIdx 5 = Time`), with `td.time` time cells, empty slots `td.em` containing `(a)`/`(e)` links, and event/appointment slots `td.ev`.

### 1.3 The fields — read and write map

| Location | Field | Access | Notes |
|---|---|---|---|
| Update Appointment form | Symptoms (top text box) | Read + write | `textarea[name="reason"]`. Full dated benefits note. Every Antigravity-written note ends ` -A` (distinguishes from Muse's ` -D`; existing ` -D` lines recognized). Most recent note on the TOP line. |
| Update Appointment form | Patient Notes (bottom text box) | Read + write | `textarea[name="notes"]`. Same full dated benefits note as Symptoms. Every Antigravity-written note ends ` -A`. Most recent note on the TOP line. |
| Update Appointment form | Primary Insurance Name | Read | `input[name="primeInsName"]`. Plan name. Staff sometimes append the last 4 here (e.g. "vsp 2278") — that IS the member ID / last 4. Also check Member Number, SSN last 4, and Group Number for IDs before concluding an ID is missing (§2.3). |
| Update Appointment form | Member Number, Group Number, SSN | Read | `input[name="primePolicy"]`, `input[name="primeGroup"]`, `input[name="primaryMemberSSN"]`. Member ID sources for the VSP ID hunt (§2.3). |
| Update Appointment form | Insurance Status | Read + write | Radio buttons `input[type="radio"][name="insStatus"]` with values `""`, `"PENDING"`, `"APPROVE"`, `"DECLINE"`. Eligible → `APPROVE` (green). Found but not eligible → `DECLINE` (red). Search running → `PENDING` (yellow). |
| Update Appointment form | "Will patient be using insurance for this exam?" | Read + write | `select[name="cashPatient"]` (`value=""`, `"0"` = `Yes` using insurance, `"1"` = `No` cash/OOP). Set to **Yes** when the exam is eligible; set to **No** only when OOP is confirmed (§2.2). |
| Update Appointment form | Text number / text communication preference / 2-way text | Read + write | `select[name="smsOpt"]`, `input[name="smsNumber"]`, `input[name="primaryPhone"]`, `select[name="twoWayOpt"]`. If the text communication preference is blank (new patient), set it to Yes, add the phone number, set 2-way text to Yes, then click `finished` to save. |
| Update Appointment form | Mail | Read + write | `select[name="mailOpt"]`, `input[name="address"]`. If Intake Forms says Completed and Mail is blank, set Mail to Yes, add a single space at the end of the street address to trigger a save, then click `finished`. TAB only syncs the address with RevolutionEHR if a change is made. |
| Update Appointment form | Intake Forms status | Read | `tr:has(> td > span:text-is('Intake Forms')) > td:first-child > span:nth-of-type(2)` (`Completed` / `Incomplete`). Completed → add the `[DIF]` prefix to the Notes-column note (§2.2) and run the DIF send step (§1.4, step 6). |
| Update Appointment form | Audit History (bottom of the form) | Read only | `table.schedule-table.update-appointment.schedule-table-no-border` (`Last Update`, `Notification Type`, `User ID`, `User Role`) and `table.border-spacing` (`Create Date:`, `Last Update:`). DIF send history per method (text vs email); who changed what and when; patient-initiated cancel/reschedule detection (User ID `PATIENT@` or `PATIENT#`, Role `ONLINE`); save verification (last update time). Never use Audit History to flag NS/RS — NS/RS comes only from staff notes (§2.2). |
| Update Appointment form | Appointment Status | Read | `tr:has(> td:text-is('Status:')) > td:nth-child(2)` (`Confirmed`, `Active`, `Complete`, etc.). **Complete / Completed / checked out (or no `finished` button) → NO TAB edits at all** (§3.1, including same-day cancels). Confirmed / Active → editable. Always check status BEFORE opening the form to edit. |
| Update Appointment form | Send email / send text reminder links | Click (DIF only) | Links/controls inside the `Intake Forms` row (`Complete Form` + `a.text-underline-link[onclick*="sendEmail"]` `Send Email Reminder` confirmed on Incomplete NP appointment). New patients, first time opening the appointment, click the links **before any form edits** (or after save + reopen) — never between edits and `finished`, and skip if audit history shows it was already sent through that specific method. The send option is sometimes N/A (no number / no email); then skip that method. |
| Update Appointment form | "< Back" / Finished | Click | `input[type="button"][value="< back"]` (`onclick="doPrevious(...)"`), `input[type="button"][value="finished"]` (`onclick="validationInsuranceParams(...)"`), plus `cancel`, `cut`. **Confirmed on supervised live write (Dec 11, 2026):** `finished` commits edited `Symptoms` / `Patient Notes` and flags verified by read-back. A Complete appointment's form shows only Back, Help, and Switch To FR — no Finished button. |
| Notes column (3rd column) | Note event at the appointment time | Read + write | `form[name="EventForm"]` (`.../action/EditEvent`): `select[name="eventList"]` (`Other...`), `input[name="eventName"]`, `select[name="durationStr"]`, `select[name="fill"]`, `textarea[name="notes"].note-text-area`, `input[type="submit"][value="save"]`, `input[type="button"][value="< back"]`. **Normal writes go ONLY in `input[name="eventName"]` (`textarea[name="notes"]` stays empty); §3.2 form-save fallback writes the full note into `textarea[name="notes"]`.** If the target slot is locked after 2 tries or occupied by another patient, use the adjacent empty slot below; keep only 1 `N. Notes` entry per appointment (remove or mark duplicates `Delete note`). |
| Notes column | Event-name field | Read + write | `input[name="eventName"]` — truncates at **50 characters**; verify the ending survived after saving. |
| Text boxes | Note lines | Read + write | TAB caps a note line at **100 characters**. Two-plan notes go on separate lines (§2.1). |

### 1.4 What the script does per patient (Pass 1 — TAB only)

The TAB script runs Pass 1. Pass 2 (portal verification) is the EyeMed / assignment-VSP specs; the TAB script consumes their output records.

1. **Select the patient list:** upcoming NP and EP exams only. Never check benefits for check appointments or office visits.
2. **Check appointment status first.** If Status is Completed / checked out, skip TAB editing entirely (§3.1) and output the corrected note text for the clinical record instead.
3. **Open the appointment** and read: plan, member ID, DOB, subscriber, phone, Primary Insurance Name, Member Number, SSN last 4, Group Number, Patient Notes (historical insurance info is often there), Symptoms, Intake Forms status, text/mail flags, Audit History.
4. **Leave a Need ID note where required** — only for plans that require a member ID (e.g. VSP). **NEVER for EyeMed**: EyeMed searches by name/DOB only and a blank member ID is not missing info. If insurance is later found, remove any Need ID notes.
5. **Set text and mail flags when blank** (§1.3).
6. **DIF send (new patients only):** when first opening a new patient's appointment, click the send email and text reminder links to send the DIF — unless the audit history shows it was already sent through that specific method. Every new patient gets both text and email once, when available.
7. **Write the notes** from the verification output record (§2), then **verify by read-back** (§0).
8. **Record the output record** (§4.1) and move to the next patient.

## 2. Rules & triggers

### 2.1 Note format — universal rules (apply to every note the script writes)

- One line per plan. Segments separated by `. ` with a trailing period.
- Normal sentence case — **no all caps anywhere**. Code abbreviations stay capitalized: EM, CLE, F, SV, CLS, VSP, OOP, DIF.
- `E` = exam copay, `CLE` = contact lens eval (what the patient pays), `F` = frame allowance, `SV` = single-vision lens copay, `CLS` = contact lens allowance.
- **ASCII only** in TAB.
- **Appointment text boxes** (Symptoms AND Patient Notes): every Antigravity-written note ends with ` -A` (incoming ` -D` notes from `Eyemed`/`Assignment` are normalized to ` -A`, and existing ` -D` lines in TAB are recognized; if TAB already has an identical Muse ` -D` note, `TabNotes` skips overwriting it and skips the edit as `identical_muse_note` when status/`N. Notes`/flags already match). No patient initials. Order: E, CLE, F, SV, CLS, then the Medical line, then `ID ...` / `Auth ...` at the very end. The same full note goes in BOTH boxes. Single-plan EyeMed notes omit the plan name (`MM/DD/YY EM E10...`), and portal explanatory sentences are rejected.
- **Notes column** (third column): exam copay (+ CLE + Optos under \$39 for EyeMed; full normalized plan name + copay + CLE for non-VSP assignment) only — no frame/CLS figures, no materials eligibility dates, no ID, no Auth. Antigravity-written `N. Notes` entries end with ` -A` (distinct from Muse). Validator rejects bare/incomplete `CLE` tokens in both boxes, single-number `CLE` on EyeMed notes, and `N. Notes` entries that drop `CLE` details present in `appointment_note`; verbatim VCP ALL-CAPS plan headers (e.g. `2HX AFLAC DAVIS CL 180`) are allowed while ALL-CAPS prose remains rejected. Upstream `missing_*` / `assignment_lookup_needed` / `blank_tab_insurer_check_other_carriers` flags propagate into `flags` and `warnings`. Eligible-exam notes start with the patient initials. Eligible date is MM/DD only, no year; use a year only for a future eligibility date in a not-eligible note. `LEE` goes in `N. Notes` only, never in `appointment_note`.
- **The date on a TAB insurance note is the verification date** (M/D/YY) — the date the insurance was verified on the portal — not the date it was last reviewed. That is how the VCP entry is found by its submission date.
- **Most recent note always on the TOP line.** Every note on its own line; never run two notes together on one line. When a note is added, or an existing note is rewritten or aligned to the practice format, it goes on top.
- **Eligible-date wording:** when a benefit is not eligible until a future date, write `eligible M/D/YY` instead of "not eligible until..." (e.g. `F150 eligible 7/28/28.`, `EM exam eligible 1/1/27.`). If multiple benefits share the same eligibility date, combine them into one segment (e.g. `SV0, CLS150 eligible 7/28/27.`). A not-eligible benefit with no date stays as-is (e.g. `JK EM not eligible. LEE May 2026.`).
- **Line caps:** 100 characters per note line (two-plan notes: one plan per line); 50 characters for the Notes-column event-name field — verify the ending survived after saving.
- **Together & text-sent order:** in `Symptoms`, order is `benefits -> Together: ... -> text-sent line` (`Together` stays directly under benefits).
- **Member ID always at the END**, after the benefits, labelled `ID ...`, for every plan. Never right after the insurer code. Assignment non-VSP plans: `ID <member ID>. Auth <auth ID>.` at the end. VSP: ID at the end, **NO Auth** for VSP plans (validated). EyeMed: ID after the benefits on that plan's line.
- **Two EyeMed plans:** the appointment note still starts with `EM` after the date, then lists both plan names with their benefits, primary plan first, each plan on its own line (100-character cap), member ID after the benefits on that plan's line. The Notes-column note uses only the **lower exam copay** (and that plan's Optos if under \$39).
- **Ignore occupational / computer-vision plans** (e.g. a VDT computer-glasses plan) entirely — never include them in any note.

### 2.2 What gets written — decision table

The script receives, per patient, a verification output record (EyeMed spec §4.1 / assignment-VSP spec §4.1, either nested or flat JSON joined to the live TAB schedule by name + DOB). The script validates those strings against §2.1 (length, `-D`, case, no `Auth` on VSP, no single-plan EM plan name, no portal explanatory sentences) and places them. It never composes benefit values itself — if the verification record is missing or unclassifiable, or if a flat schedule join is missing/ambiguous, the patient is `needs_review`.

- **Dropped/deprecated flags (Dec 4–10):** `out_of_state_address` produces no note or flag anywhere; `id_mismatch` produces no note or flag anywhere (`Check DOB, copay.` in `N. Notes` is emitted only for `check_dob_copay`).
- **EM materials-only (Dec 17):** Places notes as given, sets `insStatus = Approved`, leaves `cashPatient` untouched (staff set it after exam-OOP confirmation), and emits `needs_exam_oop_confirmation`. Optos is rejected on `not_eligible` and `materials_only` notes.
- **Not using ins + blank ins fields (unconfirmed OOP, Dec 28):** Writes `<M/D/YY> EM not found. -A` in both appointment text boxes (or keeps the incoming `EM not found.` note) and `<initials> OOP unconfirmed` in `N. Notes`.
- **Dec 14 EyeMed gate:** Non-EyeMed `need_id` / `not_found` (including `VSP need ID`) requires `eyemed_checked=True` (or `EM not found` in the note) unless OOP is confirmed; otherwise `needs_review`.

(See full decision table rules 2.2.1–2.2.25 in original prompt; implemented in `tab_notes/note_engine.py`.)

## 5. Run log and first-live-run checklist

- Log per patient: TAB fields read, verification record consumed, notes written (before/after text), flags set, read-back verification result, alerts, and elapsed time. Keep the raw TAB text for any `needs_review` patient.
- **First live run is supervised by the operator.** Read-only discovery runs (`task-127` and `task-213`) confirmed the Struts form/field selectors for Schedule (`scheduleForm`, columns `0=Time`, `1=Exam`, `2=Middle check`, `3=N. Notes`), Update Appointment (`reason`, `notes`, `insStatus` radio buttons, `cashPatient` `'0'='Yes'`/`'1'='No'`, `Status:` row, `Intake Forms` row, `smsOpt`/`twoWayOpt`/`smsNumber`/`mailOpt`/`address`, `primeInsName`/`primePolicy`/`primeGroup`/`primaryMemberSSN`, Audit History, `< back` `doPrevious` / `finished` `validationInsuranceParams`), and `EventForm` (`eventList`, `eventName`, `notes`, `save`).
- **Live-run checklist confirmed (`confirmed_on_live_run = True`, Dec 11, 2026):**
  1. Confirmed `Intake Forms` (`Incomplete`) row and DIF `Send Email Reminder` (`a.text-underline-link[onclick*="sendEmail"]`) selector on a live Incomplete NP appointment (`--discover-details`).
  2. Confirmed `finished` (`validationInsuranceParams`) commits Update Appointment edits (`reason`, `notes`) with read-back verified, and `EventForm` `save` commits `N. Notes` (`eventName`) with read-back verified on a supervised live write (`--supervised`). (Note: DIF click execution on an NP appointment and the §3.2 Notes-column fallback remain guarded by read-back verification / Audit History.)
- The script processes one day's patient list per run, in one signed-in session. Scheduling (8am / 12pm / 3pm / 5pm runs) stays with the existing jobs; this spec covers what happens inside a run.
- Never include real patient data in the repo, logs committed to version control, or test fixtures.
