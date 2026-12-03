# Work Schedule Check — Playwright Script Spec

## 0. Scope and safety rules

- **Scope: the Total Recall (TAB) schedule only.** This spec covers reading the TAB schedule and producing the nightly schedule summary, the first-patient check, the fully-booked / last-3-full check, and the same-day patient-initiated removal sweep. It does NOT cover benefits verification (EyeMed / VCP / Eyefinity — separate specs), TAB note writing, confirmation-text drafting or sending, trial-lens orders, or claims filing.
- **Read-only, with one narrow exception.** The schedule check itself only reads. The single write it may ever do is the same-day removal note event described in §2.7 (a note in the Notes column, not an appointment edit). It does NOT file claims, place orders, send texts, change appointment types, move appointments, or merge files.
- **Credentials:** never hardcode usernames, passwords, or 2FA secrets in code, config, logs, or screenshots. Credentials come from the secure vault / operator handoff at runtime. The script must pause for manual sign-in when TAB presents a login challenge (see §1.2).
- **Test data only until the first supervised live run.** All development and testing uses the fake/dummy patients in §4.4. No real patient names, DOBs, member IDs, or phone numbers in code, tests, fixtures, or the repo.
- **One signed-in session, human pace.** Sequential processing only, one browser session per run, no parallel sessions or concurrent logins. Do not hammer sign-in: at most one fresh retry after a failure (see §3.1), then stop and report.
- **Stop conditions:** any schedule state the spec does not cover, a sign-in that fails twice, or a result the script cannot classify with confidence → stop that day, record `status: needs_review` with the raw page text, and move on. Never guess a time, a status, or a patient identity.
- **Never print private contact details.** The output never includes addresses, phone numbers, or email addresses — only names and which detail matched (see §2.4).

## 1. Navigation & login

### 1.1 Starting URL

- Start at `https://examappointments.com/totalrecall` — Total Recall (TAB), the practice scheduling system for Target Optical store 9669, 533 Coleman Ave, San Jose.
- Do NOT start at `examappointments.com` alone: that loads only a bare welcome page with no sign-in.

### 1.2 Login flow and pause points

1. Load the start URL. Sign-in goes through `b2clogin.com` with the saved sjdoc login. The saved `examappointments.com` login does NOT cover that sign-in.
2. **Sign-in quirks (observed, real behaviour — code for them):**
   - A fresh sign-in is slow: the first Sign In click looks unresponsive (about 30 seconds to submit). Wait, do not click again.
   - The first redirect can fail with `Failed to validate data received – Jwt Token isn't valid`. Clicking `< Back To Home` (or a tab reload) re-runs the flow and loads the schedule.
   - Repeated failed sign-ins locked the sjdoc account once (Oct 30–31, 2026); unlocking requires the location's Admin Account holder.
3. **PAUSE POINT 1 — sign-in / verification.** If TAB presents any sign-in or verification challenge, the script must pause and hand control to the operator. **Confirmed on first live run (2026-12-01):** no 2FA challenge appears after `b2clogin.com` sign-in (`lrtabb2cp01.b2clogin.com` → `Eppointments Plus`). Keep PAUSE POINT 1 for manual credential/vault entry and any unexpected verification prompt.
4. **Stall rule (operator rule, Nov 19, 2026):** if TAB stalls, the sign-in fails, or the site says it is in use, close the browser session immediately — do not sit on the page waiting, that burns quota while the page is polled. Wait 15 minutes idle with no browser open, then open a fresh session and try once more. If the second attempt also fails, stop the run and report the exact stalled state.
5. **PAUSE POINT 2 — session expiry.** If the session expires mid-run (redirect to sign-in), pause, re-sign in once, and resume from the next unprocessed day. A run riding the operator's live session does NOT verify the saved login — only a fresh sign-in verifies it.
6. Success criterion: the schedule grid loads for the requested date. A live browser session closes after about 2 hours idle — never pre-fill a form and park it.

### 1.3 Loading the schedule view

1. After sign-in, the schedule grid for the current day loads by default.
2. Navigate to the target date (see §1.4 for which dates each run covers).
3. **Confirmed date-navigation controls (2026-12-01 discovery, `task-105`):**
   - Schedule URL: `https://examappointments.com/totalrecall/action/schedulelist` (page title `Eppointments Plus`).
   - Filter bar (`table.filter-table`): clinic dropdown `select[name='clinicId']` (`TG9669 Dr. David Nguyen and Associates`), date input `input[name='appDate']` (`MM/DD/YYYY`, e.g. `12/03/2026`), go button `input[name='button'][value='go']`, previous-day `input[name='prev'][value='<']`, today `input[name='today'][value='today']`, next-day `input[name='next'][value='>']`, calendar `input[name='calendar'][value='calendar']`.
   - Escape / session links: Home `a[href='/totalrecall/action/home?option=today']` and `a[href='/totalrecall/action/home']`; Logoff `a[href='/totalrecall/action/signoff']`.
4. **Confirmed grid & Update Appointment selectors (2026-12-01 discoveries, `task-105` & `task-185`):**
   - Grid container: `table.schedule-table:has(tr.fixed-header)` (`table.schedule-table.table-bold-header`, 70 rows in 10-minute increments starting `08:00 AM`). Note: `:has(tr.fixed-header)` is required because the Update Appointment screen also uses `table.schedule-table` for its Audit History table.
   - Header row (`tr.fixed-header`): `col 0` = `Time` (`td.header`), `col 1` = `D. Nguyen` (exam column), `col 2` = `D. Nguyen` (check column), `col 3` = `N. Notes` (notes column), `col 4` = `Next EE`, `col 5` = `Time` (`td.time`).
   - Cell CSS classes & links: `td.a0` (`rgb(255, 0, 0)` unconfirmed), `td.a1` (`rgb(153, 0, 0)` confirmed), `td.a5` (`rgb(0, 204, 0)` online unconfirmed), `td.ev` (`rgb(255, 255, 102)` event/block: `javascript:edit('r', <id>)` recurring/No Doctor, `javascript:edit('e', <id>)` one-time event/note), `td.t0` (`rgb(193, 222, 251)` light-blue open start in col 1 with `(a)` `javascript:appt(r,1)` or `(ck)` slot in col 2 with `javascript:appt(r,2)`), `td.em` (`rgb(255, 255, 255)` white unscheduled row/second half with `(a)` and `(e)` `javascript:event(r,c)`). Multi-row 20-min appointments repeat `javascript:edit('a', <id>)` across consecutive 10-min `tr` rows.
   - Update Appointment screen (`Eppointments Plus-Update Appointment`, opened via `javascript:edit('a', <id>)`): `input[name='confirmed']` + hidden `input[name='patientConfirm']` (no separate Status dropdown), `select[name='appType']`, `input[name='birthDate']`, `input[name='guardianFirst']`, `input[name='guardianLast']`, `input[name='email']`, `input[name='primaryPhone']`, `input[name='address']`/`address2`/`city`/`state`/`zip`, `textarea[name='reason']` (Symptoms), `textarea[name='notes']` (Patient Notes), `input[name='primeInsName']`, `input[name='primePolicy']` (Member Number), `input[name='primeGroup']` (Group Number), `input[name='primaryMemberFirstName']`/`primaryMemberLastName` (Subscriber), buttons `< back` / `cancel` / `cut` / `finished`, hidden `readOnly`, and appointment-level Audit History `table.schedule-table.update-appointment.schedule-table-no-border` (`table.schedule-table:not(:has(tr.fixed-header))`; columns `Last Update`, `Notification Type`, `User ID`, `User Role`).
   - Notes-column `(e)` Event Editor (`Eppointments Plus-Schedule Event`, confirmed 2026-12-01 `task-254`): `select[name='eventList']` (options include `Break`, `Lunch`, `Meeting`, `No Doctor`, `Purchase`, `Other`), `input[name='eventName']` (title), `select[name='durationStr']`, `select[name='fill']`, `textarea[name='notes'].note-text-area` (body), `input[type='submit'][value='save']`, and `input[name='SUBMIT'][value='< back']`.
5. Wait for the grid to settle before reading it (explicit wait on the grid container, then a bounded retry). Never conclude "no patients" or "fully booked" from a loading state.

### 1.4 Which days, which columns, which date range

- **Work days: Monday, Thursday, Friday, Saturday only.** The office is closed Sunday–Wednesday for this provider (no doctor scheduled; on Sundays the columns show another provider and a full-day No Doctor block — that is not a work day).
- **Hours:** the office opens 9:00 AM. Patient care starts after 10:00 AM on weekdays; Saturdays start at 9:00 AM. The provider arrives 10:00 AM (9:00 AM Saturdays).
- **Provider column:** read the **D. Nguyen** column only. Other provider columns on the same grid are out of scope. Note events sitting in other columns are excluded.
- **Date ranges by run:**
  - **Nightly summary (daily ~21:15 PT):** tomorrow only, and only if tomorrow is a work day with patients booked — otherwise skip silently and stop (Step 0, the tomorrow gate). The fill check inside the same run also reads the next 3 work days starting tomorrow (today excluded; only Mon/Thu/Fri/Sat count).
  - **First-patient check (Mon/Thu/Fri/Sat 09:00 PT):** today only.
  - **Intraday schedule diffs (12:00, 15:00, 17:00 PT, Mon–Sat):** today + tomorrow, diffed against the stored snapshot (see §2.7). These run as part of the benefits checks; the schedule portion is the roster diff and the same-day removal check only.
  - **End-of-day sweep (inside the nightly run):** today only, diffed against today's snapshot.

## 2. What to extract & flag

### 2.1 Reading the grid — columns, rows, cells

- **Grid layout:** time rows in 10-minute increments (pre-open rows run 8:00–8:50 AM). Three columns matter:
  - **Left column — exam appointments** (the provider's exam column).
  - **Right column — check appointments** (the check column).
  - **Third column — "Notes" (N. Notes).** This is where check-column notes live. Never write a note in the middle check column.
- **Appointment cell contents:** start time, patient name, appointment type code, and a status colour (see §2.2). Clicking a cell opens the Update Appointment page, which carries the Status field, the 24-hour call checkbox, and the Symptoms and Patient Notes text boxes.
- **Note-only cells:** cells in the Notes column (or check column) that hold only a note, with no patient, are skipped — they are not appointments and are not checks.
- **Appointment types (observed):** `NP` (new patient exam), `EP` (established patient exam), `EEX` (established extended exam), `CL CK` (contact lens check), `CL FIT` (contact lens fitting), `ORTHO CS` / `ORTHO CK` (orthokeratology consult / check), `RX CK` (prescription check), `OV` (office visit). The schedule check covers all booked appointments and checks; only NP/EP exams go on to benefits verification (separate spec).
- **Durations:** a standard exam occupies a 20-minute start; a check is typically 10 minutes. Single 10-minute gaps between exams are buffers, not open slots (see §2.3).

### 2.2 Status colours — how to tell booked, open, and blocked apart

Legend as confirmed on the live grid (Nov 29, 2026). The script must classify by the cell's status/colour, not by guessing from text:

| Cell appearance | Meaning |
|---|---|
| Bright red | Unconfirmed appointment |
| Dark red | Confirmed appointment |
| Bright green | Online Unconfirmed |
| Very dark green | Online Confirmed |
| Purple | Checked In |
| Blue | Checked Out |
| Yellow | Event / block |
| Empty blue cell in the **exam** column | **Open slot** — bookable |
| Empty light-blue `(ck)` cell in the **check** column | Open check slot — does NOT count as an open slot for any check in this spec |

- **Confirmed test (do not use the label alone):** an appointment counts as confirmed only when the Status field on its Update Appointment page shows confirmed (not Active / bright green) AND the 24-hour call is checked. The page label "Online Appointment Confirmed" is NOT reliable — it appears on unconfirmed appointments too. A schedule cell that is bright green (Online Unconfirmed) while its appointment page says Status Confirmed is a known display discrepancy: flag it as a note, do not resolve it.
- **Exam vs check is decided by appointment TYPE, not column.** An exam (NP, EP, etc.) sitting in the right check column counts as an exam appointment, listed in the Appointments column of the summary. A genuine check (CL CK, ORTHO CK, etc.) counts as a check, wherever it sits.
- **Checks column of the summary lists ONLY booked checks with a patient.** Note-only cells are skipped.

### 2.3 Counts, times, and open slots (per day)

For each day read, extract:

- **Patient count**, broken out as appointments (exams) + checks.
- **First visit time** (earliest booked appointment or check) and **last visit time** (latest booked start time; record the end time too when the grid shows it).
- **Open blue slots:** the list of start times of empty cells in the exam column that can host a 20-minute exam. Rules:
  - Only blue slots count as open. `(ck)` slots and No Doctor blocks never count.
  - A single 10-minute gap cannot host a 20-minute exam — it is a buffer, not an open slot. (Real example: a day with 10-minute gaps at 10:50, 11:40, 12:30, 1:20, 2:10, 2:30, 3:00, 3:50, 4:10, 4:40 AM/PM and no empty 20-minute start has **0** open slots.)
  - Pre-open rows (8:00–8:50 AM) are not open slots.
- **One-time blocks:** include them in the read (they occupy the grid), **except No Doctor blocks — ignore No Doctor blocks entirely, do not list them** (operator rule, Nov 20, 2026). Recurring blocks are excluded. A one-time block whose title cannot be read (links do not open) is recorded as `block_unreadable` with its time range, not guessed at.
- **Roster:** for every booked appointment/check, time, patient name, and type code, in time order.

### 2.4 Related patients

- **Confirmed related:** same-day patients sharing obvious demographic matches — insurance info (same subscriber / plan / member), address, phone, or email. The alert applies to ANY appointment times within the same day, not only appointments close together. One notice per group.
- **Likely relatives (fallback, ONLY when there is no obvious demographic match):** booked within a few minutes of each other AND ages similar (within ~10 years) or ~20–40 years apart (parent/child), using DOB from the appointment records.
- **Ethnicity filter (applies ONLY to the likely-relative flag, never to confirmed groups):** if the names suggest different likely ethnic backgrounds, do not flag. Never print ethnicity labels in the output; use it only as a filter to not flag.
- **Output:** names + which detail matched only. Never print addresses, phone numbers, or emails.
- **TAB side-effect (operator step, not this script):** for related patients where the match is certain (same phone, address, or email), the operator adds a `Together: ` note in BOTH appointment text boxes (Symptoms + Patient Notes), on the line directly under the benefits note — first names for members sharing a last name, then the shared last name, then full names for members with a different last name (e.g. `Together: Vinal, Ivana, Neev Kavra, Prapti Agrawal. -D`). Related patients also get a `With [initials] [time]` fragment in the Notes-column note and in Symptoms, never in Patient Notes. If a patient moves, the `With...` note must be updated to the new time.

### 2.5 Flags to pull from the appointment records

Open each appointment (or read its text boxes from the grid view where the page exposes them) and flag:

| Flag | Source | Rule |
|---|---|---|
| NS / RS history | Patient Notes / Symptoms text boxes ONLY — never Audit History | Flag only if the patient has NOT come in since that NS/RS (check appointment history / RevolutionEHR). An old NS followed by a later visit means no flag. Format in output: `MM/DD/YY Day NS, unconfirmed.` — include `, unconfirmed` only if the appointment was unconfirmed. |
| Minor / guardian | Appointment record (age from DOB; guardian field) | Flag minors with guardian name when present; flag it when the guardian info is blank. |
| Double-booked slot | Two exams sharing the same start time (same or different columns) | Record as a neutral Notes bullet (two patients, one time). Do NOT escalate it and do NOT move anything: the provider sometimes double-books on purpose (family, or a patient with a previous NS/RS). |
| `Rev duplicate?` | RevolutionEHR cross-check (EP patients; asterisk next to a name in Rev) | Flag only — never label the patient first-time, never change the exam type, never merge files. The Rev task itself is an operator step. If Rev shows an appointment TAB does not have, treat it as a **ghost**: do not flag it, do not create a Rev task, do not change the TAB schedule. TAB is typically more accurate. |
| 2x book / no optos | Patient Notes / Symptoms text | Scan for `2x book`, `2xbook`, `double book`, `book w/`, `booked w/`, `together`, `book fam`, `family in`, `no optos`, `no optomap`. Alert one short line per visit, once per appointment. |
| Stale `With...` note | Notes-column note / Symptoms vs the current roster | If the `With [initials] [time]` fragment names a patient who is no longer on that day at that time, flag it (the operator removes the stale fragment). |
| Roster changes (intraday) | Diff against the stored snapshot | Added, moved (old → new time), or removed appointments since the last check. Report adds/moves; removals go through the same-day sweep rules in §2.7, not the plain diff. |
| Never checked in | End-of-day state | A Confirmed appointment that never checked in by the nightly run is a possible no-show — flag it in the run log. No TAB edit is made for it (day-of skip rule). |

- **What is NOT flagged:** Notes-column notes changing or disappearing after appointment time — that is normal staff work; day-of checks skip those patients entirely. A patient moved to the check column is not a removal. A staff change, or a change whose initiator is unclear, is not a patient-initiated removal.

### 2.6 Fully-booked and last-3-full check

- **When:** inside the nightly run, for the next 3 work days starting tomorrow (today excluded; only Mon/Thu/Fri/Sat count). No separate fully-booked watch job exists and none must be created; no intraday fill alerts.
- **Fully-booked:** a day with **0 open blue slots** (per §2.3).
- **Last-3-full:** the last 3 appointment slots of the day per the day's template are all booked. `(ck)` and No Doctor slots are excluded; an exam in the check column counts as a booked exam. Count template slots, not 10-minute grid rows — a trailing 10-minute gap that cannot host a 20-minute exam does not break last-3-full.
- **Dedup:** state lives in `workspace/goals/work-schedule-fully-booked-watch/hidden_files/fully-booked-state.json` (`reported` and `last3_reported` lists). Report one line per newly triggered day in the nightly summary. If nothing newly triggers, say nothing about fill. A day that opens up again is removed from the lists so it can re-notify.

### 2.7 Same-day removal sweep

- **When:** inside the nightly run (today's schedule vs the snapshot) and inside the intraday checks.
- **Snapshot:** `workspace/goals/work-schedule-fully-booked-watch/hidden_files/schedule-snapshots.json` holds one patient-name list per date. Diff today's grid against it; seed the next day's baseline at the end of the run.
- **Alert ONLY when ALL of these hold:**
  1. The appointment was cancelled or rescheduled **ON the appointment day** (audit timestamp date == appointment date). A cancel from an earlier day is ignored even if only noticed today.
  2. TAB Audit History clearly shows the patient initiated it: User ID `PATIENT@` or `PATIENT#`, Role `ONLINE`.
  3. The patient was not moved to the check column, and was not already checked in or past their appointment time.
- **Never alert for:** staff changes, unclear initiator, moved-to-check-column, checked-in / past-time patients.
- **Dedup:** once per removal (record reported removals in the snapshot file's `removal_reported` list).
- **Delivery:** Work schedule check chat ONLY, never the main chat. Format: `9:10AM Loeza, Brenda cancel @ 4:09PM` or `9:10AM Loeza, Brenda RS to 11/17 @ 4:09PM` (first time = appointment time, `@` time = when the patient cancelled/rescheduled). If too long, use initials in the title and write the full name in the note details.
- **Note (the one permitted write):** for each reported removal, also add a Notes-column note at the top — 9:00 AM slot on weekdays (typically empty); on Saturdays use the 5:30 PM slot or later where there is space.
- **Audit History caveat (observed Nov 27, 2026):** the Audit History report can appear scoped to SJDOC only (no Role column; the User ID filter offers no other user). The schedule diff is the primary evidence; appointment-level trails may show other users' activity. Do not conclude "no removals" from the Audit History report alone — the diff must also show no removals.

### 2.8 First-patient check

- **When:** Mon/Thu/Fri/Sat at 09:00 PT. Today only.
- **First patient =** booked in any exam slot **9:10–9:50 AM**, booked/confirmed exam slots only. No Doctor blocks and `(ck)` slots count neither as open nor as a first patient. (Wording note: the job text says "blue slots only", but a confirmed booked slot is dark red, not blue — count any booked exam slot in the window, which is the job's intent; a checked-out patient at 9:10 AM would be impossible at day start.)
- **Output:** ping in the **main chat** ONLY when there is no first patient; silent otherwise. No summary, no table.

### 2.9 What the summary must NOT contain

- **No insurance / payment info.** No eligibility, copays, allowances, OOP/self-pay, materials eligibility, VSP/EM approved/declined/not found, or payment amounts. Notes cover only non-insurance items (NS/RS, double-book / no optos, minor/guardian, Rev duplicate?, etc.). Insurance/payment info stays in the Insurance benefits chat and in TAB.
- **No all caps anywhere.** Normal sentence case throughout — header, table, blocks, Related, Notes, Fill check. Code abbreviations stay capitalized (EM, CLE, F, SV, CLS, VSP, OOP, DIF, NP, EP, EEX, CL, NW) and patient names in normal case.
- **No No Doctor blocks.** Ignored entirely, never listed.

## 3. Edge cases & gotchas

| # | Condition | How to detect | Script action |
|---|---|---|---|
| 3.1 | TAB stall / sign-in failure / "in use" | Page stalls, sign-in fails, or site says it is in use | Close the session immediately. Wait 15 minutes idle with no browser open, then one fresh retry. Second failure → stop and report the exact stalled state. Never hammer sign-in. |
| 3.2 | Jwt Token redirect failure | `Failed to validate data received – Jwt Token isn't valid` | Click `< Back To Home` (or reload the tab) to re-run the flow. Do not treat as a failed sign-in. |
| 3.3 | Stuck in a notes / appointment screen | Navigation does not return to the grid | Click the home button or the TAB logo at the top left to get out. |
| 3.4 | Completed appointment | Update Appointment page shows Status Complete and no Finished button | Read-only. Never attempt an edit — it will not save. Hand corrected text back to the operator for the clinical record instead. |
| 3.5 | Exam in the check column | Exam type code (NP/EP/...) in the right column | Count as an exam appointment, list in the Appointments column. Do not count it as a check. |
| 3.6 | Check in the exam column | Check type code (CL CK, ORTHO CK, ...) in the left column | Count as a check, list in the Checks column. |
| 3.7 | Note-only cells | Cell holds only note text, no patient | Skip — not an appointment, not a check. |
| 3.8 | Double-booked slot | Two patients, same start time | Neutral Notes bullet only. Do not escalate, do not move anything. |
| 3.9 | Patient moved to another time | Roster diff shows the same patient at a new time | Report as a move (old → new time). The operator updates any `With...` note to the new time. |
| 3.10 | Ghost appointment in Rev | Rev lists an appointment TAB does not have | Do not flag, do not create a Rev task, do not change the TAB schedule. TAB is typically more accurate. |
| 3.11 | Audit History scoped to one user | Report shows only SJDOC records, no Role column | Do not rely on it alone — the schedule diff is primary evidence (see §2.7). |
| 3.12 | "Online Appointment Confirmed" label | Label present on the appointment page | Do not trust it alone — confirmation needs Status = confirmed AND the 24-hour call checked (§2.2). |
| 3.13 | Schedule cell vs appointment page disagree | Cell colour says one status, page Status says another | Flag the discrepancy as a note. Do not resolve it and do not change the Status. |
| 3.14 | Slow-loading grid | Grid container still loading / spinner | Explicit wait, then a bounded retry, before reading. Never conclude "no patients" or "fully booked" from a loading state. |
| 3.15 | Session closes after ~2h idle | Browser session ends mid-run | Re-sign in once (PAUSE POINT 2) and resume from the next unprocessed day. Never pre-fill and park a form. |
| 3.16 | Unreadable one-time block | Yellow event block whose title/links will not open | Record `block_unreadable` with its time range. Do not guess the title. |
| 3.17 | Tomorrow is not a work day / no patients | Tomorrow gate fails (Step 0) | Skip silently. No TAB check beyond the gate, no message, stop. |
| 3.18 | A day opens up after being reported full | Open blue slot appears on a day in `reported` / `last3_reported` | Remove that day from the lists so it can re-notify if it fills again. |
| 3.19 | Notes-column note changes after appointment time | A morning note is gone or different by the afternoon check | Normal staff work — do not flag, do not recreate the note. Day-of checks skip those patients entirely. |
| 3.20 | Cut / paste links unresponsive | `(a)` / `(p)` links or Cut do not respond | Do not force it. Record the attempt and leave the move for the operator. (Moves are operator steps, not this script's.) |

## 4. Exact output & summary format

### 4.1 Output record (JSON, one per day read)

```json
{
  "date": "YYYY-MM-DD",
  "is_work_day": true,
  "patients": { "total": 0, "exams": 0, "checks": 0 },
  "first_visit": "HH:MM AM/PM or null",
  "last_visit": "HH:MM AM/PM or null",
  "open_blue_slots": ["HH:MM AM/PM"],
  "appointments": [
    { "time": "HH:MM AM/PM", "patient": "Last, First", "type": "NP", "column": "exam", "status": "confirmed | unconfirmed | online_unconfirmed | online_confirmed | checked_in | checked_out" }
  ],
  "checks": [
    { "time": "HH:MM AM/PM", "patient": "Last, First", "type": "CL CK", "column": "check", "status": "confirmed" }
  ],
  "one_time_blocks": [{ "start": "HH:MM AM/PM", "end": "HH:MM AM/PM", "title": "string or block_unreadable" }],
  "related": [{ "patients": ["Last, First"], "matched_on": "shared phone" }],
  "notes": ["string — one bullet each, see §4.2"],
  "fill": { "fully_booked": false, "last3_full": false, "newly_triggered": [] },
  "roster_changes": [{ "patient": "Last, First", "change": "added | moved | removed", "from": "HH:MM AM/PM or null", "to": "HH:MM AM/PM or null" }],
  "same_day_removals": [{ "patient": "Last, First", "appointment_time": "HH:MM AM/PM", "action": "cancel | reschedule", "at": "HH:MM AM/PM", "rescheduled_to": "YYYY-MM-DD or null" }],
  "status": "ok | needs_review | skipped_not_work_day | skipped_no_patients"
}
```

### 4.2 Nightly summary format (exact layout)

- Header line: `Day, Mon DD — N patients: X exams, Y checks. First H:MM AM/PM, last H:MM AM/PM. N open blue slot(s): <times>.`
- Two-column table, Appointments left, Checks right. Rows in time order; a check with no matching appointment row gets `None` in the Checks column on the first row only, and empty cells after that. Exam type code follows the name (e.g. `10:10 AM — Alex Rivera, NP`). An exam in the check column is marked `(check column)`; a check in the exam column is still listed under Checks.
- Sections, in this order, each a bullet list — one bullet per item/group/day, never a paragraph:
  - `Related:` — one bullet per related group / likely-relative pair, names + matched detail only.
  - `Notes:` — one bullet per note (NS/RS, 2x book / no optos, minor/guardian, Rev duplicate?, double-booked slot, stale With note, status discrepancy, roster adds/moves). No insurance/payment info.
  - `Fill check:` — one bullet per newly triggered day only. If nothing newly triggers, omit the whole section.
- If a section has nothing to report, write the section header with `None.` (Related / Notes) — except Fill check, which is omitted entirely when nothing triggers.
- Delivery: the nightly summary goes to the **Work schedule check** chat as plain text (no screenshot). The first-patient ping goes to the **main chat**. Same-day removal alerts go to the **Work schedule check** chat only.

## 5. Run log and first-live-run checklist

- Log per run: date(s) read, sign-in outcome, grid load time, roster counts, open slots, related groups, flags, fill triggers, removals checked/reported, snapshot and state-file updates, elapsed time. Keep the raw grid text for any `needs_review` day.
- State files the script reads/writes (paths as observed — note the goal folder name differs from the schedule-check goal):
  - `workspace/goals/work-schedule-fully-booked-watch/hidden_files/schedule-snapshots.json` — one patient-name list per date, plus `removal_reported`.
  - `workspace/goals/work-schedule-fully-booked-watch/hidden_files/fully-booked-state.json` — `reported` and `last3_reported` lists.
  - Working notes per run: `workspace/goals/work-schedule-fully-booked-watch/hidden_files/nightly-run-YYYY-MM-DD-notes.md` (nightly) and the equivalent `12pm-run-` / `3pm-run-` / `5pm-run-` notes files for intraday runs.
- **First live run selector checklist (completed 2026-12-01 via `task-58`, `task-105`, `task-185`, `task-254`):** all §1.2 (no 2FA challenge), §1.3 (date-navigation & Struts grid selectors), §2.1/§2.2 (Update Appointment & Audit History table selectors), and §2.7 (`Schedule Event` `(e)` Notes-column editor selectors) items are confirmed and recorded in [selectors.py](work_schedule/selectors.py).
- Never include real patient data in the repo, logs committed to version control, or test fixtures.
