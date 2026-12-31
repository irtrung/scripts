# EyeMed Insurance Verification — Playwright Script Spec

## 0. Scope and safety rules

- **Scope: EyeMed plans only.** This spec covers verification of EyeMed vision plans on the EyeMed provider portal. It does NOT cover Aetna (separate portal page), assignment plans (VSP, Spectera, Superior, Davis, MetLife — filed/verified through the Luxottica Vision Care Portal), or the VSP Eyefinity fallback.
- **Read-only verification.** The script verifies benefits and outputs note text. It does NOT file claims, place orders, send texts, or write anything into Total Recall (TAB) — TAB note entry stays a human step.
- **Routing note (input filtering):** a patient whose TAB record says Aetna or Cigna is still checked on the EyeMed portal first (by name/DOB) — if EyeMed pulls them up, it is EyeMed (label `EM`). Only if EyeMed finds nothing is it out of scope (`route_to_aetna` or `route_to_cigna` with `carrier_label: "Cigna"` — label just `"Cigna"`, never the full plan name, and do not label `EM`). Humana Vision, Anthem Blue View, and Microsoft General ARE EyeMed plans — label `EM`.
- **Credentials:** never hardcode usernames, passwords, or 2FA secrets in code, config, logs, or screenshots. Credentials come from the secure vault / operator handoff at runtime. The script must pause for manual sign-in when the portal presents a login or 2FA challenge (see §1.2).
- **Test data only until the first supervised live run.** All development and testing uses the fake/dummy patients in §4.4. No real patient names, DOBs, member IDs, or phone numbers in code, tests, fixtures, or the repo.
- **One patient at a time, human pace.** Sequential processing only, one signed-in session, no parallel sessions or concurrent logins. Do not hammer sign-in: at most one fresh re-sign-in after a failure (see §3.1), then stop and report.
- **Stop conditions:** any portal error the spec does not cover, a sign-in that fails twice, or a result the script cannot classify with confidence → stop that patient, record `status: needs_review` with the raw page text, and move on to the next patient. Never guess a benefit value.

## 1. Portal navigation & login

### 1.1 Starting URL

- Start at `https://claims.eyemedvisioncare.com/claims/loginForm.emvc` — the EyeMed provider portal login/member eligibility entry point (note: bare `https://claims.eyemedvisioncare.com/` redirects to `eyemed.com`).
- Saved login: the operator's EyeMed provider login (in this practice the account signs in and the header reads "Welcome David Nguyen" — use the operator's own name as the expected greeting, do not hardcode a name).

### 1.2 Login flow and pause points

1. Load the start URL. If a sign-in form is shown, **PAUSE for the operator** (or vault autofill): the script fills username/password only from the vault, never from code.
2. **PAUSE POINT 1 — sign-in / 2FA.** If the portal presents any second-factor / verification challenge, the script must pause and hand control to the operator. **Confirmed on first live run:** no 2FA challenge was presented during sign-in (the pause-on-2FA guard remains in place as a safety fallback).
3. Success criterion: the portal home loads and shows the signed-in operator greeting. If instead the page shows **"You currently have no active associations"**, see §3.1 — this error is intermittent, not permanent.
4. **PAUSE POINT 2 — session expiry.** If the session expires mid-batch (redirect to sign-in, or eligibility calls start failing with an auth error), pause, re-sign in once, and resume from the next unprocessed patient. Do not re-submit patients already completed in this run.

### 1.3 Reaching the eligibility search

1. **Confirmed on supervised live runs:** Signing in at `https://claims.eyemedvisioncare.com/claims/loginForm.emvc` lands directly on the Member Search / Eligibility screen (`https://claims.eyemedvisioncare.com/claims/membersearch.emvc?execution=e1s1`; top-nav link `"Members"` → `a[href='membersearch.emvc']`). A cookie consent banner (`button:has-text('ACCEPT COOKIES')`) may appear and is dismissed automatically.
2. **Confirmed Search tabs, results, & Member Details DOM selectors:**
   - **Name/DOB search (default tab):** `#lastName`, `#firstName`, `#dob`, `#dateOfService`, submit `input[name='_eventId_search']`.
   - **Member ID Search tab:** `a[href*='searchType=MEMBERID']` (`"Member ID Search"`, `execution=e1s2`), inputs `#memberId`, `#dateOfService`, submit `input[name='_eventId_search']`.
   - **Post-search Spring Web Flow states:** A single-match search may land directly on `<h1>Member Details</h1>` (`table.info-table` for member/plan metadata + `table#related-members.rows-table` for related members/plans), while multi-row searches show `table.rows-table`.
   - **Provider / Location & Eligibility Detail:** On `Member Details`, `#selectedPal` / `#providerSelect` (Provider) and `#selectedLocIdx` (Location) select dropdowns may need selection to render `table#facetsElig.rows-table` (`.svc-type`, `.svc-eligible`, `.svc-next-date`, `.svc-frequency`), and `"Show Member Benefits"` may need to be clicked to reveal `table.member-benefits-table` (Declining Balance Package + Vision Care Services / In-Network Member Cost). Benefit tabs use `li[role='tab']` (`Routine`, `Additional Purchase`, and `Medical` when present); wait for tables and tabs to settle before checking `medical_tab_present`.
3. The eligibility search form takes a **date of service (DOS)** and patient identifiers (see §2.1). DOS is always **today** — the portal cannot take a future date, even when the appointment is days ahead.

## 2. Search inputs & data to extract

### 2.1 Search inputs (per patient)

| Field | Required | Notes |
|---|---|---|
| First name | Yes | Two-letter prefix search is the default; full name is the retry (see §2.2) |
| Last name | Yes | The last name on the portal record MUST match the patient's last name, or the result is unusable |
| Date of birth | Yes | MM/DD/YYYY |
| Member ID | No | Used for Search A when TAB has one; never required — EyeMed needs name/DOB only |
| Date of service | Yes | Always today |

### 2.2 The two searches — both are mandatory

- **Search A — member ID.** If TAB has a member ID, search by it first. A member-ID search returns ONLY the plan tied to that ID. It can never surface a second plan under a different member ID.
- **Search B — name/DOB. ALWAYS run, even when Search A already found an eligible plan.** This is the rule that catches second plans (real case: a member-ID search found only the BVV plan; the Ameritas Access Plan surfaced only by name/DOB, and TAB had no member ID at all).
  - Default: enter the **first two letters of the first name + first two letters of the last name** + DOB.
  - If the two-letter search returns no one, retry with the **full first and last name** + DOB (full name is sometimes required).
  - The result list can contain several rows: the patient, plus family members on the same plan. Select rows by matching **last name + DOB**. Never use a family member's row for the patient.
  - If Search B returns two or more plans for the same patient, extract ALL of them (see §2.4).

### 2.3 Eligibility detail — fields to extract (Routine tab)

Open the patient's eligibility detail. The page has three tabs: **Routine, Medical, Additional Purchase**.

- **Routine tab (read fully).** Extract per plan:
  - Plan name (record internally; do NOT print it in the note unless there are multiple plans)
  - Member ID
  - Group number, Network Access, Benefit Level (record internally)
  - Subscriber / responsible member: name and member ID (record internally; the Primary clause NEVER goes on EyeMed notes, even for dependents)
  - Member address (record internally if needed; do NOT flag out-of-state addresses in notes or reports)
  - **Exam:** eligible? (Yes/No), copay $, frequency (e.g. every 12 months / once every calendar year), next eligible date (if not eligible)
  - **Contact lens fit (CLE):** standard-fit copay $, premium-fit % of retail, any allowance subtracted from the premium figure (e.g. "10% off retail less $55 allowance")
  - **Frame:** allowance $, copay $, % off balance over the allowance
  - **Single vision lenses (SV):** copay $
  - **Contact lenses (CLS):** allowance $, copay $; conventional / disposable / medically necessary breakdowns (copay or % of balance over the allowance)
  - **Retinal imaging (Optos):** amount (usually up to $39)
  - **Declining Balance Package (shared materials):** starting amount, remaining amount, eligible date, and the member-pay % over the balance for frame / SV / contacts
- **Medical tab (DO NOT click, DO NOT read).** The medical benefit is always the same (a diabetic exam covered). Record only a boolean: `medical_tab_present`. If the Medical tab is present at all, the patient has medical benefits.
- **Additional Purchase tab (DO NOT click, DO NOT read — ignored).** Record only whether the tab is present (`additional_purchase_tab_present`). **Confirmed with operator:** nothing on the Additional Purchase tab is ever needed.

### 2.4 Interpretation rules (apply exactly)

- **"10% off retail" on a premium fit means the patient pays 90%.** Write `/90%`, never `/10%`.
- **CLE:** both numbers are what the patient pays — standard $ copay (or `%` if not covered / percentage) first, premium % of retail (or `$` copay / `UC-$<amt>` allowance) second. Never emit bare `CLE` without both figures; if either figure is missing, omit the token and emit `missing_cle`. `"Not covered"` / `"100% of retail"` on standard fit → `100%` (`CLE 100%/90%.`). Keep a trailing allowance after the percent when the portal shows one (e.g. `0/90%-55`, `0/90%-40`, `40/90%`).
- **Exam copay:** supports dollar copays (`E10`) and percentage copays (`E10%` in Appointment note, `10%` in Notes column).
- **Materials-only plans (exam not covered):** write `EM materials only.` followed by materials segments + Medical + ID + `-D` (Notes column: `<INITIALS> EM materials only.`, flag `needs_exam_oop_confirmation`).
- **Frame / CLS:** when there is an allowance and no copay, write the **allowance amount** (`F200`, `CLS150`). Never write the percent off balance over the allowance as the benefit. When a plan has no dollar allowance and only a retail discount, write the discount segment (e.g. `F35% off retail.`, `CLS15% off retail.`).
- **Same amount for frame and CLS → combine:** `F/CLS150.` instead of `F150. CLS150.`
- **Declining balance:**
  - **Shared CL fit + materials:** keep CLE and materials segments as written and append `CLE/materials combined <amount>.`
  - **Combined materials without CLE:** write `F/SV/CLS<amount> combined.` (or `F/CLS<amount> combined.` if SV has its own copay).
  - **Exception — Microsoft General ($500):** not a shared declining balance ($500 for CLS or frame, not both); write `F/CLS500.` with no `combined` line.
- **J&J covered:** if the portal says an annual supply of J&J lenses is covered, write CLS as `J&J covered`, not a dollar amount.
- **Optos:** spelled `Optos` (never `Opto`). `"Covered in full"` / `"Paid in full"` counts as `$0` (`Optos 0.`). Include `Optos <amount>.` right after the exam copay in **both** the appointment text-box note and the Notes-column note when the **exam is eligible** and the Optos copay is under $39 (e.g. `Optos 0.`); omit at $39 or more, and omit when exam is not eligible or materials-only.
- **Ignore occupational / computer-vision plans** (e.g. a VDT computer-glasses plan) entirely — never include them in any note.
- **Per-benefit eligibility is independent.** Exam, frame, SV, and CLS each have their own eligible flag and next eligible date. Capture each separately.
- **Multiple plans:** if Search B returns two plans for the same patient, extract both. The appointment note lists both (primary first, each plan on its own line — see §4.2). The Notes-column note uses only the **lower exam copay**.
- **Plan name in the note:** never, for a single plan — the note just says EM. Only when there are multiple plans are the plan names listed.
- **Member ID in the note:** always at the END, after the benefits, labelled `ID ...`. Never right after the insurer code.
- **Never use benefits from a record whose last name differs** from the patient's last name.

## 3. Edge cases & portal gotchas

| # | Condition | How to detect | Script action |
|---|---|---|---|
| 3.1 | "No active associations" | Eligibility page shows "You currently have no active associations" instead of search/results | Log out and sign in again fresh, once. If it clears, continue. If it appears again after one fresh re-sign-in, stop the run and report it — do not keep retrying. (This error is INTERMITTENT, not permanent; most runs sign in first try.) |
| 3.2 | Not found | No plan record at all for the search | Mark `status: not_found`. Output the not-found note (§4.3). Do NOT write "not eligible", "inactive", or any benefit figure. "Not found" ≠ "not eligible". |
| 3.3 | Found but exam not eligible | Plan record exists; exam benefit shows not eligible | Capture the next eligible date. Output the not-eligible note (§4.3). If the patient is a returning patient, flag `needs_lee_check: true` — the last-exam-date lookup lives in RevolutionEHR and is OUT of scope for this script; the operator does it. |
| 3.4 | Inactive plan | Plan shows inactive, or two inactive records, no renewal date | Record as not eligible with `plan_inactive: true` and no next eligible date. Do not invent a date. Output the not-eligible note with no date. |
| 3.5 | Multiple plans on one profile | Search B returns 2+ plans for the same patient (same DOB, same last name) | Extract every plan. Output the two-plan note format (§4.2). Notes-column note uses the lower exam copay. |
| 3.6 | Member-ID search misses a second plan | Search A found a plan; Search B finds another | This is expected behavior, not an error — it is why Search B is mandatory. Merge both plans into one output record. |
| 3.7 | Result list includes family members | Rows with the same last name but different first names / DOBs | Filter by DOB + last name. Never copy benefits from a family member's row. |
| 3.8 | Two-letter name search returns nothing | Empty result list | Retry with the full first and last name + DOB before concluding not found. |
| 3.9 | TAB vs portal member-ID mismatch | Search A by TAB ID fails, or Search B returns a different member ID than TAB | Use whichever ID pulls up the patient in the portal. Do NOT flag or write any note for ID mismatches. |
| 3.10 | DOB mismatch | Portal DOB differs from TAB DOB | Mark `status: needs_review`, `flag: dob_mismatch`. Do not guess which is right and do not write a benefits note from the mismatched record. |
| 3.11 | Portal name has two first names | Portal shows e.g. first name "TIFFANY UYEN" | Do not infer a last name from a portal name. Match on the TAB last name only. |
| 3.12 | Slow-loading results table | Results area still loading / spinner | Wait for the results container to settle (explicit wait, then a bounded retry) before reading. Never conclude "not found" from a loading state. |
| 3.13 | Session timeout mid-batch | Redirect to sign-in or auth errors on eligibility calls | Pause, re-sign in once (PAUSE POINT 2), resume from the next unprocessed patient. Never re-submit completed patients. |
| 3.14 | Declining balance $0 remaining | Materials balance shows $0 remaining with a future eligible date | Materials are not eligible until that date — capture it per benefit; do not write the allowance as available. |
| 3.15 | Out-of-state address on the profile | Member address is outside California | Do NOT flag out-of-state portal addresses in TAB notes or reports. If RevolutionEHR and EyeMed addresses conflict, write no TAB note about it. |
| 3.16 | Exam eligible, materials not eligible (or vice versa) | Per-benefit flags differ | Capture each benefit's own eligibility/date. The note format handles mixed eligibility (§4.3). |
| 3.17 | Patient already verified | Input record is already Approved in TAB with a dated note in the practice format | Output `status: skip_already_verified` and do nothing. (Input lists should normally exclude these patients.) |
| 3.18 | Occupational plan alongside a vision plan | An occupational/computer-vision plan appears in the same profile | Ignore the occupational plan completely; verify and report only the vision plan. |

## 4. Exact output & note format

### 4.1 Output record (JSON, one per patient)

```json
{
  "patient": "string — last name, first name (as in TAB)",
  "dob": "YYYY-MM-DD",
  "date_of_service": "YYYY-MM-DD (always today)",
  "search": { "by_id": "member ID used or null", "by_name_dob": true },
  "plans": [
    {
      "plan_name": "string (internal use; not printed unless multiple plans)",
      "member_id": "string",
      "group": "string or null",
      "network_access": "string or null",
      "benefit_level": "string or null",
      "subscriber": "string or null",
      "exam": { "eligible": true, "copay": 0, "frequency": "every 12 months", "next_eligible": "YYYY-MM-DD or null" },
      "cl_fit": { "standard_copay": 40, "premium_pct": 90, "premium_allowance": 55 },
      "frame": { "allowance": 150, "copay": 0, "over_allowance_pct": 20 },
      "sv": { "copay": 10 },
      "contacts": { "allowance": 150, "copay": 0, "conventional": "string or null", "disposable": "string or null", "medically_necessary": "string or null" },
      "retinal_imaging": 39,
      "declining_balance": { "starting": 500, "remaining": 500, "eligible_date": "YYYY-MM-DD or null" },
      "medical_tab_present": true
    }
  ],
  "status": "eligible | not_eligible | materials_only | not_found | needs_review | out_of_scope | skip_already_verified",
  "tab_status": "Approved | Declined | null",
  "appointment_note": "string — exact text for the TAB text boxes (§4.2)",
  "notes_column_note": "string — exact text for the TAB Notes column (§4.2)",
  "flags": ["dob_mismatch | needs_lee_check | needs_exam_oop_confirmation | route_to_aetna | route_to_cigna | ..."],
  "carrier_label": "string or null (e.g. 'Cigna')"
}
```

### 4.2 Note format (exact shorthand)

General rules, all notes:

- One line, segments separated by `. ` with a trailing period. Normal sentence case — **no all caps anywhere**. Code abbreviations stay capitalized: EM, CLE, F, SV, CLS, OPT, OOP, DIF.
- `E` = exam copay, `CLE` = contact lens eval (patient pays), `F` = frame allowance, `SV` = single-vision lens copay, `CLS` = contact lens allowance.
- The date on the note is the **verification date** (today), format `M/D/YY`.
- **Appointment text boxes** (Symptoms AND Patient Notes, new note on the top line): every note ends with ` -D`. No patient initials. Order: E, Optos (if `< $39`), CLE, F, SV, CLS, then Medical line, then `ID ...` at the very end.
- **Notes column** (third column, at the appointment time): exam copay, Optos (if exam eligible and `< $39`), and CLE only — no frame/CLS figures, no materials eligibility dates, no ID, no `-D`. Start with patient initials (multi-word/hyphenated last names include each last-name token initial, e.g. `AMG`, `MMP`). Eligible: date is MM/DD only, no year. Future eligibility date: include the year. (e.g. `AB EM 10. Optos 0. CLE 40/90%.`) Orchestrator-side additions outside this read-only script: `[DIF]` prefix, `With` fragment, `LEE <Month YYYY>` for returning not-eligible patients, EM-upfront gate, and rewriting Approved legacy staff notes once before skipping.
- **TAB status:** exam eligible → Approved. Found but exam not eligible → Declined/Rejected.
- **Eligible-date wording:** when a benefit has a future eligibility date, write `eligible M/D/YY`, never "not eligible until...". If several benefits share the same eligibility date, combine them into one segment (e.g. `SV0, CLS150 eligible 7/28/27.`).
- **Medical:** if `medical_tab_present` is true, add the segment `Medical (diabetic) exam covered.` after CLS and before the ID.
- **Two plans:** start with a header line `MM/DD/YY <N> EM plans.`, then **one plan per line** starting with `EM <plan name> ...` (lower exam copay first; TAB caps a note line at 100 characters, so trim plan names to just enough to distinguish when needed). Drop parenthetical group numbers from plan names and keep uppercase acronyms as-is (e.g. `BVV CA FS EP CUST`, never `BVV CA Fs Ep Cust`). The member ID goes AFTER the other benefits on each plan's line, labelled `ID ...`, with ` -D` on the final line only. The Notes-column note uses the lower-exam-copay eligible plan (including its Optos if `< $39` and its CLE).
- **Not eligible:** keep the appointment note concise — exam portion first, materials benefits after it. If both exam and materials are not eligible, write `EM exam, materials eligible <date>.`
- **Not found:** dated issue message, no benefit figures.
- **Never** put a Primary clause on an EyeMed note, even for dependents.

Templates:

```
Eligible, single plan:
  Appointment: MM/DD/YY EM E<copay>. CLE <std>/<prem>%. F<allowance>. SV<copay>. CLS<allowance>. ID <member ID>. -D
  Notes col:   <INITIALS> EM <copay>. CLE <std>/<prem>%.

Eligible + medical:
  Appointment: MM/DD/YY EM E<copay>. CLE <std>/<prem>%. F<allowance>. SV<copay>. CLS<allowance>. Medical (diabetic) exam covered. ID <member ID>. -D

Exam not eligible, dated:
  Appointment: MM/DD/YY EM exam eligible M/D/YY. <materials segments>. ID <member ID>. -D
  Notes col:   <INITIALS> EM not eligible.   (add "LEE Month YYYY" only after the operator's Rev last-exam check)

Not found:
  Appointment: MM/DD/YY EM not found. -D
  Notes col:   <INITIALS> EM not found.   (only when EyeMed is the listed TAB plan; omitted otherwise)

Materials only (exam not covered):
  Appointment: MM/DD/YY EM materials only. F<allowance>. SV<copay>. CLS<allowance>. ID <member ID>. -D
  Notes col:   <INITIALS> EM materials only.

Two plans:
  Appointment: MM/DD/YY 2 EM plans.
               EM <Lower-copay plan name> E<copay>. CLE ... F... SV... CLS... ID <id 1>.
               EM <Second plan name> E<copay>. CLE ... F... SV... CLS... ID <id 2>. -D
  Notes col:   <INITIALS> EM <lower exam copay>. [Optos <amt>.] CLE <std>/<prem>%.
```

### 4.3 Status mapping

| Portal result | `status` | `tab_status` | Appointment note |
|---|---|---|---|
| Exam eligible | eligible | Approved | Full benefits note |
| Plan found, exam not eligible (dated) | not_eligible | Declined | `EM exam eligible <date>.` + materials |
| Plan found, exam not eligible (no date) | not_eligible | Declined | `EM not eligible.` (+ LEE after operator check) |
| Plan found, materials only (exam not covered) | materials_only | (leave as-is) | `EM materials only.` + materials (flag `needs_exam_oop_confirmation`) |
| No plan record at all | not_found | (leave as-is) | `EM not found.` |
| Aetna/Cigna on TAB, not found on EyeMed | out_of_scope | (leave as-is) | None (`route_to_aetna` / `route_to_cigna`) |
| DOB mismatch / unclassifiable | needs_review | (leave as-is) | None — flag only |
| Already Approved with dated note in format | skip_already_verified | (leave as-is) | None |

### 4.4 Examples (ALL DATA FICTITIOUS — invented names, DOBs, and IDs for testing only)

**Example 1 — eligible, single plan, with medical benefits.**

Portal (fake): plan "Acme Corp Standard", member 12345678901, group 555111, exam $10 copay eligible every 12 months, CL fit $0 standard / 90% of retail premium less $55 allowance, frame $200 allowance $0 copay, SV $10, contacts $150 allowance, retinal imaging $39, Medical tab present.

```
Appointment: 12/01/26 EM E10. CLE 0/90%-55. F200. SV10. CLS150. Medical (diabetic) exam covered. ID 12345678901. -D
Notes col:   JR EM 10. CLE 0/90%-55.
Tab status:  Approved
```

**Example 2 — exam not eligible until a future date, materials eligible, no medical.**

Portal (fake): exam $0 copay, not eligible until 01/01/27 (once every calendar year); CL fit $40 standard / 90% premium; frame $150 allowance eligible 07/28/28; SV $0 and CLS $150 both eligible 07/28/27; retinal imaging $39; no Medical tab.

```
Appointment: 12/01/26 EM exam eligible 1/1/27. CLE 40/90%. F150 eligible 7/28/28. SV0, CLS150 eligible 7/28/27. ID 12345678902. -D
Notes col:   TB EM not eligible.
Tab status:  Declined
```

**Example 3 — two plans, declining balance, second plan found only by name/DOB.**

Portal (fake): Search A by member ID 12345678903 finds Plan 1 ("Northgate PPO", exam $20, CL fit standard up to $55 / premium 10% off retail, frame 35% off retail, SV $50, contacts conventional 15% off retail). Search B by name/DOB additionally finds Plan 2 ("Harbor Access Plan", member 12345678904, exam $10 not eligible until 11/28/27, CL fit $0/$0, frame $130 allowance, SV $10, contacts $130 allowance, materials covered). No Medical tab on either.

```
Appointment: 12/01/26 2 EM plans.
             EM Harbor Access Plan E10. CLE 0/0. F130. SV10. CLS130. ID 12345678904.
             EM Northgate PPO E20. CLE 55/90%. F35% off retail. SV50. CLS15% off retail. ID 12345678903. -D
Notes col:   ML EM 10. CLE 0/0.
Tab status:  Approved (exam is eligible under both plans in Case A; lower exam copay E10 listed first)
```

Note on Example 3: the frame segment `F35% off retail` appears only because that plan has a percentage discount and NO allowance — the allowance-amount rule (§2.4) applies when an allowance exists. When a plan genuinely has no allowance and only a percentage discount, record the discount as the portal shows it.

## 5. Run log and first-live-run checklist

- Log per patient: searches run (A/B), rows returned, plan(s) selected, raw values captured, note strings produced, flags, and elapsed time. Keep the raw portal text for any `needs_review` patient.
- **First live run is supervised by the operator.** All prior `[TO CONFIRM]` items — whether a 2FA challenge exists (§1.2: none), the exact portal URLs/menu path/DOM selectors (§1.3), and whether the Additional Purchase tab is ever needed (§2.3: ignored) — have been confirmed.
- Keep selectors and this spec updated if the EyeMed portal DOM changes during live runs.
- Never include real patient data in the repo, logs committed to version control, or test fixtures.
