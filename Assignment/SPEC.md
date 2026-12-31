# Assignment / VSP Insurance Verification — Playwright Script Spec

## 0. Scope and safety rules

- **Scope: assignment plans and VSP, verified through the Luxottica Vision Care Portal (VCP), plus the Eyefinity fallback for VSP only.** "Assignment" = any plan besides EyeMed/Aetna — VSP, Spectera (United Healthcare), Superior Vision, Davis Vision, MetLife, and the other VCP carriers listed in §2.1.
- **Out of scope:** EyeMed/Aetna verification (separate spec), claims filing on the EyeMed claims site (separate workflow — this script only verifies benefits and outputs the filing extract fields), and TAB note entry (human step).
- **Read-only verification.** The script verifies benefits and outputs note text. It does NOT file claims, place orders, send texts, or write anything into Total Recall (TAB).
- **VSP goes through VCP first, always.** Never open sso.vspvision.com or vspvision.com for a VSP search except for the Eyefinity fallback in §2.6. If the VCP sign-in fails, report the failure — do not reroute to another VSP site.
- **Credentials:** never hardcode usernames, passwords, Lux IDs, store IDs, or 2FA secrets in code, config, logs, or screenshots. Credentials come from the secure vault / operator handoff at runtime. The script must pause for manual sign-in when a portal presents a login challenge (see §1.2, §2.6).
- **Test data only until the first supervised live run.** All development and testing uses the fake/dummy patients in §4.4. No real patient names, DOBs, member IDs, SSNs, or phone numbers in code, tests, fixtures, or the repo.
- **VCP searches are asynchronous.** Submitting a search does not return results — results arrive minutes to hours later in Submitted Requests. The script must submit first, then poll (§2.4). Never conclude "not found" or "failed" from a search that is still pending.
- **One signed-in session, sequential work.** One VCP session covers all patients in a run. Do not hammer sign-in: at most one fresh re-sign-in after a failure, then stop and report.
- **Stop conditions:** any portal error the spec does not cover, a sign-in that fails twice, or a result the script cannot classify with confidence → stop that patient, record `status: needs_review` with the raw page text, and move on. Never guess a benefit value.

## 1. Portal navigation & login (VCP)

### 1.1 Starting URL

- Start at `https://luxotticavisioncareportal.com/luxvisioncare/loginForm.emvc` — the Luxottica Vision Care Portal.
- After sign-in the header reads `TARGET OPTICAL - 9669` (Store Id 9669). If the header shows a different store, stop — the script is signed in to the wrong location.

### 1.2 Login flow and pause points

1. Load the start URL. The sign-in needs a **6-digit Lux ID + password + 4-digit Store ID 9669, entered manually (not auto-filled)**.
2. **PAUSE POINT 1 — sign-in.** The script fills credentials only from the vault; the Store ID must be entered as part of sign-in. If the portal presents any additional verification challenge, pause and hand control to the operator. (**Confirmed Dec 1, 2026:** VCP presented no extra 2FA/login challenge during supervised discovery.)
3. Success criterion: the portal home loads with header `TARGET OPTICAL - 9669` (**confirmed Dec 1, 2026**). Top nav links render inside VCP's frame (`membersearch.emvc`): `Log Out` (`/luxvisioncare/j_spring_security_logout.emvc`), `Home` (`/luxvisioncare/membersearch.emvc`), and `Submitted Request` (`/luxvisioncare/submittedrequest.emvc`, singular label).
4. If sign-in fails, retry once with a fresh sign-in. If it fails twice, stop the run and report — do not keep retrying, and do not reroute to any other VSP site.
5. **PAUSE POINT 2 — session expiry.** If the session expires mid-batch, pause, re-sign in once, and resume from the next unprocessed patient. Do not re-submit searches that are already pending in Submitted Requests.

### 1.3 Carriers available in VCP

Confirmed `#carrierCombo` option labels (Dec 1, 2026):
`Aetna`, `Aflac Savings`, `Avesis`, `Community Eyecare (CEC)`, `DAVIS (NON FEP TO)`, `EyeMed`, `FEP (Davis TO)`, `GVS (Use VBA to Search Members)`, `GVS DIRECT`, `HERITAGE VISION`, `META EMPLOYEE USE VSP (TO)`, `METLIFE (Target)`, `NATIONS BENEFITS`, `NATIONS FLEX CARD`, `NVA (CIAO ONLY)`, `Superior Vision`, `UNITED HEALTH CARE (SPECTERA)`, `VBA (Routine Vision)`, `VBA (Sun)`, `VSP (TARGET OPTICAL)`, plus Medicaid / void options (`X-NEVADA MEDICAID`, `X-VBA`, `X-VIRGINIA MEDICAID`, `X-Void *`).

- **Cigna, Aetna, EyeMed, Humana Vision, and Anthem Blue View Vision route to EyeMed first (`out_of_scope` / `route_to_eyemed`)** — check on EyeMed by name + DOB before flagging/labeling (e.g. just `"Cigna"` if not pulled up). **FEP Blue** routes to `Davis` (`FEP (Davis TO)`). Non-FEP/non-Blue-View **BCBS** is NOT in VCP (`status: no_portal`, `flag: verify_by_phone`).
- **MetLife:** if no matching MetLife plan is listed when submitting, use VSP instead (keep rule).
- **Davis / Superior run on Versant systems.** If Versant is down, VCP searches for those carriers fail or return nothing — output `status: needs_review` with `flag: versant_down`, do not mark the patient not found.

## 2. Search inputs & data to extract

### 2.1 Search inputs (per patient) — VCP `membersearch.emvc` selectors & `#carrierCombo` options confirmed Dec 1, 2026

| Field | Required | Notes / Confirmed VCP Control |
|---|---|---|
| Carrier / plan | Yes | `select#carrierCombo` (Select2 `#s2id_autogen1` wrapper); exact options confirmed in §1.3 |
| Patient first + last name | Yes | `#memberFirstName` (`customerFirstName`), `#memberLastName` (`customerLastName`) |
| Patient DOB | Yes | `#memberDob` (`customerDob`, `MM/DD/YYYY`) |
| Member ID, or SSN last 4 | Varies | `#insurance` (`insuranceID`, full member ID + uncheck `#insuranceNotAvailable`) or `#lastSsn` (`customerSSN`, SSN last 4). If both full ID and SSN last 4 exist, VCP uses full ID in `#insurance` (and optionally SSN last 4 in `#lastSsn`). Also `#memberId`, `#aarpMemberIdInput`, `#aetnaId`. |
| Subscriber name + DOB | When the patient is a dependent | Dependent radios `#sameascustomerno` / `#sameascustomeryes` (`tempSubscriberSameAsCustomer`); `input[name='subscriberFirstName']` (DOM id typo `#SFirsttName`), `#SLastName` (`subscriberLastName`), `#SDateOfBirth` (`subscriberDob`), `#SLastSsn` (`subscriberSSN`) |
| Subscriber Employer | Now required by the form | `#Employer` (`subscriberEmployer`) — see §2.3 |
| Date span | Yes | 6-day span max, ending with the appointment date or today's date (§2.4) — confirmed on `submittedrequest.emvc`: `#datepickerfrom` (`requestFromDate`), `#datepickerto` (`requestToDate`), `#MainContentbtnSearch` (`searchRequest`) |
| Submit button & modals | — | `#submitRequest` (`_eventId_submitRequest`); carrier/modal popups confirmed: `#assignmentPopup` -> `#assignSubmitRequest`, `#superiorPopup` -> `#superiorSubmitRequest`, `#UHCpopup` -> `#UHCPhoneSubmitRequest` |

### 2.2 VSP member-ID hunt (before searching)

Before writing "VSP need ID" or concluding a member ID is missing, check ALL of these fields in TAB for a member ID and the plan name: Member Number, SSN last 4, Primary Insurance Name (staff sometimes append the last 4 with or without a space, e.g. `"VSP 5231"` or `"VSP5231"`), Group Number, Patient Notes, Symptoms, and prior appointments / history notes. The ID may be in any of them.

- If no ID or last 4 is listed anywhere, **STOP — do not search**. Output the VSP-need-ID note (§4.3). Never search VSP with 0000.
- For other (non-VSP) plans with no ID, zeros may be tried.
- Identify VSP patients/notes by the **subscriber's SSN (last 4)** when the subscriber differs from the patient.

### 2.3 Subscriber Employer

- The VCP submission form now requires Subscriber Employer, which is often in neither TAB nor any intake form.
- **Superior Vision:** set employer to `work`. If no last 4 is listed, try `0000`.
- **Other carriers:** if TAB lists no employer, enter `Unknown`.
- If a submission comes back **Incomplete** for a missing employer and no value can be found in TAB or the intake form, record `status: incomplete_missing_employer`, do NOT mark the patient not found, and flag it for the operator. (A parallel session's submissions went through while another run's were all Incomplete for this reason — Incomplete is a form problem, not a benefits result.)

### 2.4 Submitting searches and polling Submitted Requests — CONFIRMED Dec 1, 2026

1. **Submit VSP searches first** — they take the longest. **Ownership / double-submit guard:** before submitting, inspect `Submitted Request` and attach any existing `Pending`/`Completed` row for that patient + carrier (selecting the newest row) instead of double-submitting. Use `--read-only-submitted` when another operator submits searches in VCP and the script should only read `Submitted Request` rows (unsubmitted patients are marked `needs_review` with `flag: not_submitted_in_vcp`).
2. **Date window:** search in 6-day spans (not 7 — e.g. Nov 6–12 works, Nov 6–13 is rejected), ending with either the appointment date or today's date. Only search further back rarely (e.g. the patient rescheduled to a later date after insurance was already verified). Confirmed date-filter inputs on `submittedrequest.emvc`: `#datepickerfrom` (`requestFromDate`), `#datepickerto` (`requestToDate`), `#MainContentbtnSearch` (`searchRequest`).
3. After submitting, the result is NOT immediate. Open **Submitted Request** (`/luxvisioncare/submittedrequest.emvc`, table `table#submittedRequest` with columns `1=Request | 2=Response | 3=Patient Name | 4=Carrier | 5=Store | 6=Status` where col 6 holds the clickable `<a>` `_eventId=getBenefitDetails` link and status text e.g. `Completed`, confirmed Dec 1, 2026) and check the status. **The status does not update on its own — wait a few minutes, then click Submitted Request again to see the updated status.**
4. **Polling:** re-check Submitted Request on a polling loop until each submission is Completed or Incomplete. Typical waits: VSP ~4 hours early morning, ~17–19 minutes later same-day (2–5 minutes observed on some days). The script must support long polling with a configurable timeout and must record each submission's ID, submit time, and status transitions. If a search is still pending at the end of the run, output `status: pending` and re-check it on the next run — do not conclude it failed.
5. Open a Completed result to read the eligibility detail (§2.5).

### 2.5 Eligibility detail — fields to extract (VCP result page) — CONFIRMED Dec 1, 2026 (`#benefitDetailsModel`)

Confirmed VCP detail DOM (`#benefitDetailsModel`): subscriber/DOB header in `.benefit_det_container`, summary table (`label#planName`, `Authorization ID:`, `label#providerPlanID`), `table#eligibility` (`Service | Member is Eligible? | Remaining Allowance`), `table#memberBenefitsDisplayTable` (`Exam` `"Copay $X and $Y Allowance"`, `Frame` `"$Z Allowance"`), `table#benefitDetails` (`#category-0Row td.member-pays` with async `#category-0LoadText` spinner), and `input#close` / `a[href='/luxvisioncare/submittedrequest.emvc']` to return.

Extract per patient:

- Plan name — the **specific plan name from VCP, not just the carrier** (e.g. `SPECTERA IM`, `SPECTERA U6`, `SPECTERA 7P`). Record it exactly as VCP shows it; the note uses it verbatim.
- Member ID
- Authorization ID (Auth) — shown for most plans. **Record it always; whether it goes in the note depends on the carrier (§4.2).**
- Subscriber name and DOB. **Watch for a subscriber DOB of 01/01/1900 — that is a system default, not a real DOB.** Set `flag: confirm_primary_dob` and do not treat 1/1/00 as real (the real DOB must come from the patient/TAB before any claim filing).
- **Exam:** copay $, eligible? (Yes/No), next eligible date (if not eligible)
- **Exam reimbursement (VSP only):** the second number in the exam figure (e.g. `E10/45` = $10 copay, $45 reimbursement). VCP is the only source for this — Eyefinity does not show it.
- **Frame:** allowance $
- **Single vision lenses (SV):** copay $
- **Contact lenses (CLS):** allowance $
- Per-benefit next eligible dates (frame / SV / CLS can each differ from the exam date).
- **Portal name quirk:** a portal name may carry two first names (e.g. first name "TIFFANY UYEN"). Do not infer a last name from it — match on the TAB last name only. If multiple plans exist and VCP names one differently, record which plan it is (e.g. `VCP VSP: FN = Tiffany Uyen`).
- **VCP last-name mismatch:** if VCP returns a different last name than TAB, do not halt at `needs_review` — still extract and evaluate the VCP benefits, retain `last_name_mismatch` in `flags`, and append `VCP name: <VCP Name>.` to `appointment_note`.
- **DOB from the VCP detail page only** for the filing extract — never guess a DOB.
- **Assignment-plan benefits unclear?** If the VCP detail does not list assignment plan details, look them up on the Assignment Group Search page at `https://claims.eyemedvisioncare.com/claims/assignmentplan.emvc?execution=e2s1` — enter the group name = the full plan name found in VCP. (NOT the left-menu 'Groups' link.) This is a lookup aid for the operator; the script records `flag: assignment_lookup_needed` if the detail is missing.

### 2.6 Eyefinity fallback (VSP only) — CONFIRMED Dec 15, 2026 (`VSP Plan Summary` popup)

Trigger — **any VCP VSP not-eligible result (with or without a next eligible date) or when VCP returns no plan record.**

1. Verify on the actual VSP site: start at `https://portal.eyefinity.com/secure-ecp-central/home`, member search at `https://eclaim.eyefinity.com/secure/eInsurance/member-search`.
2. Login: saved Eyefinity login (sso.vspvision.com, username + password, saved Nov 30, 2026). Vault only; **PAUSE POINT** if a sign-in challenge appears. (**Confirmed Dec 1, 2026:** Eyefinity presented no 2FA/login challenge during supervised discovery; signed-in header includes `#header-top-row-profile` and `#header-home-link`.)
3. **Search by the primary subscriber, not the patient.** On a VSP plan the member has to be found through the primary — a patient-direct search can return nothing while the subscriber search lists them as a dependent (e.g. spouse). Confirmed member-search form controls: `#member-search-dos`, `#member-search-first-name`, `#member-search-last-name`, `#member-search-dob`, `#member-search-last-four` (SSN last 4), `#member-search-full-id` (full member ID), `#member-search-search-button`. Eyefinity uses separate fields for full ID (`#member-search-full-id`) vs SSN last 4 (`#member-search-last-four`). Angular inputs require keystrokes + `Tab` blur when `.fill()` leaves search disabled. Clicking a `mat-row` opens the `patient-selection` view (select the matching row under `View Coverage Summary and Issue Authorization`) leading to `coverage-summary`. Confirmed `coverage-summary` controls: `[id='0-availability-0']` (`Authorized`) and `#coverage-summary-vsp-plan-summary-link` (`VSP Plan Summary`), which opens an `about:blank` popup tab containing the `WellVision® Exam` copay (`$`).
4. Extract **only the exam copay** (from the `VSP Plan Summary` popup if eligible and inline copay is blank, then close the popup tab). Eyefinity's other benefit details show **in-network coverage, which is not accurate for Target (out of network)** — do not use its frame / SV / CLS figures in any note.
5. Eyefinity shows **no exam reimbursement figure** — write `E<copay>` with no `/reimbursement`. The member ID in the note is the member ID / SSN last 4 on file.
6. If VCP can't find the VSP plan (or says VSP not eligible) and Eyefinity shows exam eligible, the note is the exam-copay-only form (§4.3).
7. Eyefinity is a fallback for that case only. All other VSP searches still go through VCP first.

## 3. Edge cases & portal gotchas

| # | Condition | How to detect | Script action |
|---|---|---|---|
| 3.1 | VSP, no ID or last 4 anywhere | ID hunt (§2.2) finds nothing | STOP searching. Output the VSP-need-ID note (§4.3). Never search with 0000. |
| 3.2 | Submission Incomplete (missing employer) | Submitted Requests status = Incomplete | `status: incomplete_missing_employer`. Not a benefits result. Flag for the operator. |
| 3.3 | Search still pending | Submitted Requests status = Pending after the polling window | `status: pending`. Re-check on the next run. Never conclude failure. |
| 3.4 | VCP says not eligible (VSP, date or no date) | Completed result, exam not eligible (with or without `next_eligible`) | Run the Eyefinity fallback (§2.6). Do not write "not eligible" from VCP alone — VCP is sometimes wrong here. |
| 3.5 | VCP can't find the plan, Eyefinity can (VSP) | VCP not found/ineligible + Eyefinity eligible | Exam copay only (§4.3). Do not use Eyefinity's frame/SV/CLS (in-network figures). |
| 3.6 | Eyefinity also confirms not eligible (dated) | VCP + Eyefinity show not eligible with a date | Output the not-eligible note with the date (§4.3) and `flag: eyemed_check_before_text`. |
| 3.7 | Not found vs not eligible | No plan record at all vs plan found but exam not eligible | Distinguish them in `status` and in the note. Non-EyeMed `not_found` includes `Tried ID = ...`, plus `flag: eyemed_check_before_text`. |
| 3.8 | Not-found re-check | Patient was not found on a previous run | Re-check in VCP ONLY if something changed in TAB since the last check (notes, prior appointment notes, appointment, approval status, ID, DOB). If nothing changed, output `status: skip_no_change`. |
| 3.9 | EyeMed / Cigna / Aetna / Humana / Blue View vs non-FEP BCBS | Carrier routing | Cigna, Aetna, Humana Vision, EyeMed, and Anthem Blue View Vision -> `out_of_scope` (`flag: route_to_eyemed`); FEP Blue -> `Davis` (`FEP (Davis TO)`); non-FEP/non-Blue-View BCBS -> `no_portal` (`flag: verify_by_phone`). |
| 3.10 | Versant down (Davis / Superior) | VCP searches for Davis/Superior fail or return nothing | `status: needs_review`, `flag: versant_down`. Do not mark not found. |
| 3.11 | Subscriber DOB 01/01/1900 | VCP detail shows 1/1/00 | System default, not real. `flag: confirm_primary_dob`. Operator note: "Confirm primary DOB, VCP shows 1/1/00 likely a default. -D". |
| 3.12 | TAB vs VCP member-ID differences | Search by TAB ID fails, or VCP returns a different member ID | Use whichever ID pulls up the patient. No mismatch flag or note anywhere. |
| 3.13 | Portal name has two first names | First-name field contains two names | Do not infer a last name. Match on TAB last name. Record `VCP <carrier>: FN = <names>` when plans differ. |
| 3.14 | VSP is out of network | Always, at Target | Never write that VSP is in-network, never write that it is not accepted, and never cancel/flag an appointment because VSP is OON. Exam benefits and copay are usually the same in/out of network; materials differ. |
| 3.15 | Occupational plan in the result | A VDT / computer-vision plan appears | Ignore it entirely; report only the vision plan. |
| 3.16 | No matching MetLife plan | MetLife submission lists no matching plan | Use VSP instead (per practice rule). Record the substitution in `flags`. |
| 3.17 | Exam eligible, materials not eligible (or vice versa) | Per-benefit flags differ | Capture each benefit's own eligibility/date. The note format handles mixed eligibility (§4.3). |
| 3.18 | Patient already verified | Already Approved in TAB with a dated note in the practice format | Output `status: skip_already_verified` and do nothing. (Approved with an old staff note: verify once, rewrite, then skip in later runs — the operator decides; the script reports the note state it found.) |
| 3.19 | Session / sign-in failure | VCP sign-in fails twice | Stop the run and report. Do not reroute to another VSP site. |

## 4. Exact output & note format

### 4.1 Output record (JSON, one per patient)

```json
{
  "patient": "string — last name, first name (as in TAB)",
  "dob": "YYYY-MM-DD",
  "date_of_service": "YYYY-MM-DD",
  "carrier": "VSP | SPECTERA | Superior | Davis | MetLife | ...",
  "vcp_submission": { "submitted_at": "ISO timestamp", "status": "Completed | Pending | Incomplete", "date_span": "YYYY-MM-DD to YYYY-MM-DD" },
  "plans": [
    {
      "plan_name": "string — specific plan name from VCP, e.g. SPECTERA IM",
      "member_id": "string",
      "auth_id": "string or null (recorded always; printed only for non-VSP)",
      "subscriber": "string or null",
      "subscriber_dob": "YYYY-MM-DD or null (null + flag if 01/01/1900)",
      "exam": { "eligible": true, "copay": 10, "reimbursement": 45, "next_eligible": "YYYY-MM-DD or null" },
      "frame": { "allowance": 70, "next_eligible": "YYYY-MM-DD or null" },
      "sv": { "copay": 50, "next_eligible": "YYYY-MM-DD or null" },
      "contacts": { "allowance": 105, "next_eligible": "YYYY-MM-DD or null" },
      "verified_via": "VCP | Eyefinity",
      "filing": { "member_id": "string", "auth_id": "string or null", "dob": "YYYY-MM-DD" }
    }
  ],
  "status": "eligible | not_eligible | not_found | need_id | pending | incomplete_missing_employer | no_portal | needs_review | skip_already_verified | skip_no_change",
  "tab_status": "Approved | Declined",
  "appointment_note": "string — exact text for the TAB text boxes (§4.2)",
  "notes_column_note": "string — exact text for the TAB Notes column (§4.2)",
  "flags": ["eyemed_check_before_text | route_to_eyemed | confirm_primary_dob | verify_by_phone | versant_down | ..."]
}
```

The `filing` block and filing extract cover assignment plans (including VSP, which uses `Auth 1` in the filing extract while JSON keeps the real VCP `auth_id`; non-VSP keeps its VCP `Auth <id>`, and DOB always comes from VCP detail only). Mark not-eligible / not-found patients `do_not_file: true`. **EM-before-texting gate:** `need_id`, `not_found`, and `not_eligible` outcomes set `flag: eyemed_check_before_text` so the TAB orchestrator enforces an EyeMed name/DOB check before any texting.

### 4.2 Note format (exact shorthand)

General rules, all notes:

- One line, segments separated by `. ` with a trailing period. Normal sentence/title case — **no all caps anywhere**. Code abbreviations stay capitalized: VSP, EM, F, SV, CLS, OOP, DIF.
- `E` = exam copay, `F` = frame allowance, `SV` = single-vision lens copay, `CLS` = contact lens allowance.
- The date on the note is the **verification date** (the VCP submission date), format `M/D/YY`.
- **Appointment text boxes** (Symptoms AND Patient Notes, new note on the top line): every note ends with ` -D`. No patient initials. Order: E, F, SV, CLS, then (VSP dependents only) Primary, then `ID ...` at the very end. This script produces the base benefit notes; `[DIF]` prefix, `With ...` fragment, `Together:` lines, note-scan dedup, Rev duplicate, and OOP handling are applied by the TAB-writing orchestrator (`TabNotes`).
- **Notes column** (third column, at the appointment time): full plan name (for non-VSP assignment plans; `VSP` for VSP), exam copay, and `CLE` token when present — no reimbursement, no frame/CLS, no ID, no Auth, no `-D`. If longer than 50 chars, trim trailing words from the plan name only so copay and CLE figures are never truncated. Start with all patient initials (multi-word last names take all initials, e.g., `ARG`). Eligible: date is MM/DD only, no year. Future eligibility date: include the year.
- **TAB status:** exam eligible → Approved. Found but exam not eligible → Declined/Rejected.
- **Eligible-date wording:** when a benefit has a future eligibility date, write `eligible M/D/YY`, never "not eligible until...". If several benefits share the same eligibility date, combine them into one segment (e.g. `SV0, CLS150 eligible 7/28/27.`).
- **Assignment notes include the FULL materials benefits** from the VCP detail (frame, SV, CLS), not just the exam copay. Never write an exam-only note when the detail shows materials figures.
- **VSP:** member ID at the END, labelled `ID ...`. **NO Auth for VSP note lines** (and `Auth 1` in filing extract), even though VCP shows an auth ID. VSP text-box notes DO include the reimbursement (`E10/45`); only the Notes-column note drops it.
- **Non-VSP assignment plans:** full plan name in both Appointment and Notes column (e.g. `SPECTERA IM`, `2HX AFLAC DAVIS CL 180`), `CLE <std>/<prem>` or `CLE <allowance>` right after `E` when available (never bare `CLE`), allowance-only materials (ignore `%` discount), and trailing order `Primary <Last>, <First> <M/D/YY>.` (if dependent) → `ID <member ID>.` → `Auth <auth ID>.`
- **VSP dependents:** the appointment note lists the primary's info — `Primary <Last>, <First> <M/D/YY>.` (title-cased name, 2-digit year) — after the benefits, before the ID. (This is the VSP exception; on EyeMed notes the Primary clause never appears.)
- **Specific plan name for ALL assignment plans** — e.g. `SPECTERA IM`, not just `SPECTERA`. Spectera is labelled `SPECTERA` only, never `UHC/SPECTERA`.
- **Missing segments:** if any expected segment is genuinely absent from the portal (e.g. CLE/SV/F/CLS/Auth/reimbursement), write what is present and emit `missing_*` (plus `assignment_lookup_needed` for missing non-VSP CLE) — never guess `E0` or bare `CLE`.

Templates:

```
VSP eligible:
  Appointment: MM/DD/YY VSP E<copay>/<reimbursement>. F<frame>. SV<sv>. CLS<cls>. ID <member ID>. -D
  Notes col:   <INITIALS> VSP <copay>.

VSP dependent (primary info):
  Appointment: MM/DD/YY VSP E<copay>/<reimbursement>. F<frame>. SV<sv>. CLS<cls>. Primary <Last>, <First> <M/D/YY>. ID <member ID>. -D

Non-VSP assignment eligible:
  Appointment: MM/DD/YY <PLAN NAME> E<copay>. F<frame>. SV<sv>. CLS<cls>. ID <member ID>. Auth <auth ID>. -D
  Notes col:   <INITIALS> <Carrier> <copay>.

VSP need ID:
  Appointment: MM/DD/YY VSP need ID. -D
  Notes col:   <INITIALS> VSP need ID.

VSP, VCP miss / Eyefinity hit (exam copay only):
  Appointment: MM/DD/YY VSP E<copay>. VCP ineligible, but VSP site eligible. [Primary <Last>, <First> <M/D/YY>.] ID <member ID>. -D
  Notes col:   <INITIALS> VSP <copay>.

Exam not eligible, dated:
  Appointment: MM/DD/YY VSP exam eligible M/D/YY. -D   (materials segments follow the exam portion when present)
  Notes col:   <INITIALS> VSP exam eligible M/D/YY.

Not found:
  Appointment: MM/DD/YY VSP not found. Tried ID = <id1>, <id2>. -D   (or "<PLAN> not found. Tried ID = ... -D" when IDs were tried)
  Notes col:   <INITIALS> VSP not found.   (only when VSP is the listed TAB plan; omitted otherwise)
```

### 4.3 Status mapping

| VCP / Eyefinity result | `status` | `tab_status` | Appointment note |
|---|---|---|---|
| Exam eligible (VCP) | eligible | Approved | Full benefits note |
| Exam eligible (Eyefinity only) | eligible | Approved | Exam-copay-only note (§4.2) |
| Plan found, exam not eligible (dated) | not_eligible | Declined | `VSP exam eligible <date>.` + materials (after Eyefinity check for VSP) |
| Plan found, exam not eligible (VSP) | — | — | Run the Eyefinity fallback (§2.6) before concluding (date or not) |
| No plan record at all | not_found | (leave as-is) | `<Carrier> not found. Tried ID = ... -D` |
| No ID / last 4 (VSP) | need_id | (leave as-is) | `VSP need ID.` |
| Search still pending | pending | (leave as-is) | None — re-check next run |
| Incomplete (missing employer) | incomplete_missing_employer | (leave as-is) | None — flag only |
| EyeMed / Cigna / Aetna / Humana / Blue View | out_of_scope | (leave as-is) | None — `route_to_eyemed` |
| Non-FEP/non-Blue-View BCBS | no_portal | (leave as-is) | None — verify by phone |

### 4.4 Examples (ALL DATA FICTITIOUS — invented names, DOBs, and IDs for testing only)

**Example 1 — VSP eligible, single plan.**

Portal (fake): VSP Choice Plan, member 5678 (SSN last 4), subscriber Jordan Ellis, exam $10 copay / $45 reimbursement, frame $70 allowance, SV $50, contacts $105 allowance, all eligible.

```
Appointment: 12/01/26 VSP E10/45. F70. SV50. CLS105. ID 5678. -D
Notes col:   JE VSP 10.
Tab status:  Approved
```

**Example 2 — Spectera eligible, with Auth and specific plan name.**

Portal (fake): SPECTERA IM, member 987654321, Auth 123456789, subscriber Priya Nair (self), exam $10 copay, frame $200 allowance, SV $20, contacts $150 allowance, all eligible.

```
Appointment: 12/01/26 SPECTERA IM E10. F200. SV20. CLS150. ID 987654321. Auth 123456789. -D
Notes col:   PN SPECTERA IM 10.
Tab status:  Approved
Filing:      Priya Nair | DOS 12/01/26 | SPECTERA IM | ID 987654321 | Auth 123456789 | DOB (from VCP detail)
```

**Example 3 — VSP, VCP miss / Eyefinity hit, dependent patient (exam copay only).**

Portal (fake): VCP says not eligible, no next eligible date. Eyefinity member search by subscriber Maria Chen finds the patient (spouse) on a VSP Choice Plan, exam $0 copay. Eyefinity's frame/SV/CLS figures are in-network and are NOT used. Member ID on file is SSN last 4, 4321.

```
Appointment: 12/01/26 VSP E0. VCP ineligible, but VSP site eligible. Primary Chen, Maria 5/4/80. ID 4321. -D
Notes col:   DC VSP 0.
Tab status:  Approved
```

## 5. Run log and first-live-run checklist

- Log per patient: carrier, search inputs, submission ID + submit time, status transitions with timestamps, detail values captured, note strings produced, flags, and elapsed time. Keep the raw VCP result text for any `needs_review` patient.
- **Confirmed live portal coverage:** Supervised discovery on Dec 1, 2026 confirmed VCP selectors (`VcpSelectors.confirmed_on_live_run = True`), and Dec 15, 2026 live inspection confirmed Eyefinity `VSP Plan Summary` `about:blank` popup extraction (`EyefinitySelectors.confirmed_on_live_run = True`), two-step `patient-selection` -> `coverage-summary` navigation, `[id='0-availability-0']` (`Authorized`), Spectera/MetLife plain-text `#benefitDetailsModel` headers, `"Member was not found with the information provided."` footer detection, and `"Contact Lens Fit & Follow-up"` separation from contact lens allowances.
- Never include real patient data in the repo, logs committed to version control, or test fixtures.
