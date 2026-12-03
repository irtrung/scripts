# Insurance claims workflow — Playwright spec

Provider: Dr. David Nguyen, Target Optical store 9669, 533 Coleman Ave, San Jose, CA 95110.
Scope: assignment claims filing on the EyeMed site, authorizing in RevolutionEHR, and recording payments in RevolutionEHR for EyeMed-plan and assignment claims that are Paid.
All patient names, dates, IDs, and claim numbers in this document are fake/dummy data for examples only. No real patient information is in this spec.

## 0. Definitions & Operator Decisions

- Assignment claim = any plan besides EyeMed/Aetna, filed on the EyeMed site as an assignment plan. Includes VSP, Spectera, Davis, MetLife, Superior, FEP Blue Cross Blue Shield (Davis), and similar.
- EyeMed-plan claim = a claim under an EyeMed plan (including Aetna plans checked first on the EyeMed portal). These are NOT assignment claims.
- Aetna rule: check the regular EyeMed portal first with name/DOB. Only call it Aetna if the Aetna ID is required to find benefits on the Aetna page.
- Do Davis/MetLife too. If no MetLife plan is found, use the corresponding VSP plan.
- Cadence: no weekly filing; one-off runs only.
- Payout timing: EyeMed-plan claims usually pay out in a few days. Assignment claims take about 2 weeks. A Paid check a few days after filing is normal for EyeMed-plan claims; about 2 weeks for assignment claims. Do not flag an assignment claim as overdue before 2 weeks.

### Operator Implementation Decisions
1. **Wrong plan (§2.5):** Automatically void the wrong-plan claim and resubmit under the correct VCP plan. Never leave a wrong-plan claim in place, never file a duplicate without voiding first, and authorize ONLY the resubmitted claim in RevolutionEHR (never the voided one). Check prior-run claims against VCP before filing new ones.
2. **Quota (§2.6, §4.1):** Quota tracking and token-limit stops are ignored for this local Playwright script (no 40% stop, no subscription-status snapshot, omit quota line from the report header).
3. **Input & output directories (§1.9, §4):** Default inputs to `Scripts/Claims/inputs/` (Rev Pending CSV, Rev Authorized CSV, `filing-extract-YYYY-MM-DD-thru-YYYY-MM-DD.md`) and default outputs to `Scripts/Claims/runs/` (`claims-filed-YYYY-MM-DD.md` and JSONL run logs), while keeping CLI flags (`--inputs-dir`, `--pending-csv`, `--authorized-csv`, `--extract`, `--output-dir`, `--ignore-list`) so any folder or file can be overridden at runtime.
4. **Private ignore list (§3.1):** Store at `Scripts/Claims/ignore-list.json` (git-ignored, never committed). Each entry holds `patient`, `dos`, `rev_invoice`, `reason`, and `date`. Matching records are skipped automatically and logged as `"skipped per ignore list"` without re-flagging them.

## 1. Portal / EHR navigation

### 1.1 Sites and starting URLs

| System | Starting URL | Purpose |
|---|---|---|
| EyeMed provider portal | https://claims.eyemedvisioncare.com/claims/loginForm.emvc (bare `https://claims.eyemedvisioncare.com/` redirects to `eyemed.com`) | File assignment claims, check claim status / Paid, check Submitted Requests and Pending Payment |
| Assignment Group Search | https://claims.eyemedvisioncare.com/claims/assignmentplan.emvc | Look up assignment plan details by group name. Use this page, NOT the left-menu 'Groups' link (`a[href='plansearch.emvc']`) |
| EyeMed Claim Search | https://claims.eyemedvisioncare.com/claims/claimstatus.emvc | Check Paid / Pending Payment by Claim Number, Provider Location, or Assignment Claim tab |
| Luxottica Vision Care Portal (VCP) | https://luxotticavisioncareportal.com/luxvisioncare/loginForm.emvc | VCP detail page: DOB, member ID, exact plan, Auth. VSP searches go through VCP first |
| RevolutionEHR | https://revolutionehr.com/pms/index.html | Pending invoices list, authorize invoices, record payments |
| Total Recall / TAB | https://examappointments.com/totalrecall (sign-in via b2clogin.com) | Schedule / patient info source for the filing extract. examappointments.com alone shows only a bare welcome page |

### 1.2 Sign-in — pause points

- Each site needs its own sign-in with the saved login. Pause for manual sign-in / 2FA if a sign-in challenge appears; do not hard-code credentials in the script. The script must stop and wait at a sign-in challenge, not retry blindly.
- EyeMed saved login sometimes shows "You currently have no active associations" — this error is INTERMITTENT, not permanent. On that error, log out and sign in again fresh (retry once with a fresh sign-in) rather than treating the login as broken.
- TAB sign-in quirks (for reference, if the script ever touches TAB): a fresh sign-in is slow — the first Sign In click looks unresponsive (~30 seconds to submit), the first redirect can fail with "Failed to validate data received – Jwt Token isn't valid", and clicking "< Back To Home" (or a tab reload) re-runs the flow and loads the schedule. Do not hammer a failed sign-in: repeated failed sign-ins locked the account Oct 30–31, 2026, and unlocking requires the location's Admin Account holder. TAB stall rule: if TAB stalls, the sign-in fails, or the site says it is in use, close the browser session immediately, wait 15 minutes idle with no browser open, then open a fresh session and try once more. If the second attempt also fails, stop the run and report it.
- TO CONFIRM on first live run: whether EyeMed, VCP, or RevolutionEHR ever show a 2FA challenge, and the exact menu label / click path to the EyeMed eligibility / claim search if it differs from the paths below.

### 1.3 RevolutionEHR — reach the pending list

1. Sign in at https://revolutionehr.com/pms/index.html (saved login).
2. Left menu: Accounting > Invoices > Pending > Insurance.
3. Click Export. Save the CSV.
4. Work from the CSV rows oldest first. Match every patient against both the pending list and the CSV before filing anything.

### 1.4 RevolutionEHR — authorize an invoice

1. Accounting > Invoices, find the invoice by patient name + DOS.
2. If name + DOS match more than one invoice, use the exam code as tiebreaker.
3. Change the invoice from Pending to Authorized.
4. Reload / re-open the invoice and verify the status is Authorized before reporting it done.
5. Never authorize an invoice only because a patient with the same name was filed on another date.

### 1.5 RevolutionEHR — record a payment

1. Accounting > Invoices.
2. Click Receive Payment for: Insurance.
3. Click a plan, then check the box for the invoice — the box autofills the full payment for the balance.
4. Enter the total payment amount in the header. It has to match the sum of the per-invoice payments before pressing Apply Payments.
5. Payment Date = the payment / disbursement date. Method = Check. No check number is needed — just match patient name / DOS.
6. Press Apply Payments. (Save as Pending only saves a draft — do not use it as a completed posting.)
7. Verify after posting: the invoice balance goes to $0.00 and status is PAID. Check the Payment History tab.

### 1.6 EyeMed — reach Claim Search and check status / Paid

1. Sign in at https://claims.eyemedvisioncare.com/claims/loginForm.emvc (saved login).
2. Click Claims (`a[href='claimstatus.emvc']`) to open Claim Search at https://claims.eyemedvisioncare.com/claims/claimstatus.emvc
3. Three tabs:
   - Claim Number tab (EyeMed-plan claims): this tab only displays the 100 most recent claims. Use the Filter box to filter by status, e.g. "Paid". It offers no status search, only the Filter box.
   - Provider Location tab: search form with Provider, Location, Claim Status, Member's Last Name, Member ID, and Date of Service fields. Use this when a claim/payment does not show up in the 100-entries list — that means the claim is older. Search by DOS or last name / Member ID. TO CONFIRM: this route hung on "Updating..." for several minutes in one session and could not be verified end-to-end; the script must time-box it and fall back to the other tabs, not wait indefinitely.
   - Assignment Claim tab: server search by Claim Status, e.g. Paid. Shows "Showing 1 to 100 of N". Use the 100-entries-per-page view.
4. Do NOT use disbursement history to check payments — use the claims page only.
5. Click into a claim detail to read: claim number, patient, DOS, Member ID, total charges, write-off / Discount, EyeMed paid, member responsibility, status, entry date, disbursement info if shown. Assignment detail pages show "Discount" instead of a labelled write-off; Total Payment to Provider = Usual − Discount; EyeMed Reimbursement + Calculated Member Payment = Total.
6. Disbursement links do not reliably give a check number / date — do not depend on them for payment recording. Payment recording needs no check number.

### 1.7 EyeMed — file an assignment claim

1. Sign in at https://claims.eyemedvisioncare.com/claims/loginForm.emvc (saved login).
2. Open **Assignment Groups** (`a[href='assignmentplan.emvc']`) and enter Tax ID, Provider, Location, and Plan Name to pull up the plan and open the assignment claim filing form.
3. Enter provider: David N. Nguyen, 533 Coleman Ave, San Jose, CA 95110.
4. Enter the exam and claim fields in Section 2 below.
5. Submit. Record the EyeMed claim number and the Ref number returned.
6. Re-check Submitted Requests and Pending Payment before reporting a claim with a server error or a Not Submitted result as still outstanding — such a claim may already have filed.

### 1.8 VCP — look up a patient / plan

1. Sign in at the Luxottica Vision Care Portal (saved login).
2. Submit a search for the patient (see the VCP search rules in the benefits spec for the date window and refresh behaviour: click Submitted Requests again to refresh before concluding no results — the status does not update on its own).
3. Open the detail page. Take DOB from the VCP detail page ONLY — never from TAB or Rev alone for filing.
4. Record: exact plan name and group/Plan ID, member ID, Auth, exam copay / allowance, materials benefits.
5. VCP is authoritative for the plan. Use the plan shown in VCP for every assignment claim.
6. If assignment plan benefits are unclear, check the Assignment Group Search page (Section 1.1, execution e2s1) by entering group name = the full plan name found in VCP, and pull up the details there.

### 1.9 Filing extract — input source

- Primary input: the slim filing extract (`filing-extract-YYYY-MM-DD-thru-YYYY-MM-DD.md`), stored in `Scripts/Claims/inputs/` by default (or via `--extract`). Assignment patients only: name, DOS, plan, member ID, Auth, DOB. Filing draws from that extract first instead of TAB.
- Use the extracted schedule printouts only where the extract is missing a DOB or Auth.
- Pull a missing schedule from RevolutionEHR or look up VCP only for a CSV date with no extracted printout.
- Never bill a patient who appears on a printout but not in the CSV — schedule no-shows must not be billed.

## 2. Data fields & action rules

### 2.1 Filing list — which claims to file

- Source of truth for what is owed: the RevolutionEHR pending list (Accounting > Invoices > Pending > Insurance, Export). File only CSV rows, oldest first.
- Before filing any patient/DOS, check for an existing RevolutionEHR invoice AND a prior filing for the same patient and date, so you do not file a duplicate. Check EyeMed Claim Search / Submitted Requests first for each patient/DOS.
- Skip a claim if there is no Rev invoice for that patient/DOS. Report it as "no Rev invoice found, not filed".
- Skip a claim if it was already filed (verified in a prior run or found in Submitted Requests). Report it as already filed with its claim number.

### 2.2 Filing fields — exact values

| Field | Value / rule |
|---|---|
| Provider | David N. Nguyen, 533 Coleman Ave, San Jose, CA 95110 |
| Exam charge | $100 |
| Exam code | Match the Rev invoice exam code: 92004 new, 92014 established. Do not default to 92004 if Rev shows 92014 |
| Diagnosis | H52.13 |
| Gender | Match the Rev gender if available; otherwise Female for all |
| Relation | Self for all, even dependents — unless the actual subscriber is already available in inputs |
| Auth | Auth 1 for VSP claims. Actual exam auth for Spectera claims (from VCP / the filing extract) |
| DOB | From the VCP detail page only |
| Member ID | From VCP / the filing extract. If TAB and the portal disagree on a member ID, use whichever ID pulls up the patient in EyeMed/VCP — do not ask, just use the one that works; still flag the mismatch in TAB and at check-in |
| Plan / group | Use the plan in VCP exactly. Group ID = the VCP Plan ID for that patient |
| Usual charges | $100 exam. If EyeMed returns "Update UC Charges is failed." at the Usual Charges step, record the exact error and move on (see Section 3) |

### 2.3 Claim statuses — what to filter for

EyeMed Claim Search:
- Pending Payment — filed, not yet paid. This is the normal state after filing; assignment claims take about 2 weeks to become Paid.
- Paid — paid by EyeMed. This is the trigger for payment recording in Rev.
- Not Submitted — claim was created but not submitted (e.g. after a server error). Re-check Submitted Requests and Pending Payment before reporting it as still outstanding.
- Pending (Rev invoice) — Rev invoice not yet Authorized.
- Authorized (Rev invoice) — Rev invoice authorized after filing. Authorized in Rev is how the office tells a claim was submitted.

RevolutionEHR invoices:
- Pending — not yet authorized.
- Authorized — authorized after filing.
- Active — invoice is open / active.
- PAID / $0.00 balance — after payment recording.

### 2.4 Payment recording — exact rules

- Only worry about active Authorized invoices when it comes to payment.
- Check Paid claims on the EyeMed Claim Search claims page only (Section 1.6). Do NOT use disbursement history.
- No check number is needed — just match patient name / DOS.
- For exam-only insurance invoices: check if it is Paid in EyeMed and enter payment for the Rev invoice balance (usually $30–60), mark paid.
- If an insurance invoice has other codes like CL fitting, a 99xxx code, or 92250, open it to confirm the amount paid. If it is within $10, that is fine — just enter payment equal to the Rev invoice balance and mark paid.
- If EyeMed's paid amount is more than $10 different from the Rev Balance Due, hold for review rather than posting. Flag it.
- The Rev invoice balance already reflects the write-off already posted in Rev (e.g. a -$55.00 write-off "Third party discount – Fee reduced/Participating Provider"). Do not post the write-off again. Post only the payment equal to the balance.
- VCP is authoritative for the plan amount. Example rule (fake numbers): if VCP says $50 correct and the claim was filed at $55, leave the claim as filed, do not refile over an amount difference; payment recording posts the Rev balance.
- After posting, verify the invoice balance is $0.00 and status is PAID.

### 2.5 Void and resubmit — wrong plan

- Use the plan in VCP. If a claim was filed under the wrong plan, automatically void the claim and resubmit under the correct VCP plan. Do not leave a claim filed under the wrong plan in place, and do not file a second claim without voiding the first.
- Check claims filed in an earlier run against VCP before the next filing run and void and resubmit any claim whose filed plan differs from the VCP plan. Authorize in RevolutionEHR only the resubmitted claim, never the voided one.
- Example (fake numbers): a claim filed under group 1840207 ($50 allow / $25 copay) when VCP shows group 1840328 ($45 allow / $10 copay) must be voided and resubmitted under 1840328.

## 3. Edge cases & stop conditions

Skip the claim (do not file, do not authorize, do not post a payment) and flag it for manual staff review when any of these apply. Record the exact reason in the report.

| Case | Action |
|---|---|
| No Rev invoice for that patient/DOS | Skip, report "no Rev invoice found, not filed" |
| Already filed for same patient/DOS | Skip, report existing EyeMed claim number, do NOT file a duplicate |
| Patient on a printout but not in the CSV | Never bill — skip, schedule no-show rule |
| Two identical Rev invoices and name + DOS + exam code together do not distinguish which one was filed | Leave the invoice Pending, flag it, do not guess |
| EyeMed returns a server error on filing, e.g. "Update UC Charges is failed." | Record the exact error, move to the next claim, do NOT retry it in that run. Retry in a next run |
| Claim created but Not Submitted | Re-check Submitted Requests and Pending Payment before reporting it as still outstanding — it may already have filed |
| VCP says the patient is not eligible / not found, and no other source confirms the plan | Skip filing, flag it; do not file on a guessed plan |
| Assignment plan benefits unclear | Check the Assignment Group Search page with group name = the full plan name found in VCP (Section 1.8 step 6) before filing; if still unclear, flag it |
| Filed under the wrong plan (VCP plan differs) | Void and resubmit under the correct VCP plan (Section 2.5). Do NOT file a duplicate without voiding |
| Payment: EyeMed paid differs from Rev Balance Due by more than $10 | Hold for review, do not post, flag it |
| Payment: Paid claim has no matching active Authorized Rev invoice | Do not post a payment for it. Report it as Paid with no matching invoice |
| Payment: claim is Pending Payment, not Paid | Do not post. Assignment claims take about 2 weeks; EyeMed-plan claims a few days |
| Denial / rejected claim | Flag for manual review; do not refile automatically |
| Secondary insurance on the invoice | Flag for manual review; do not assume the primary filing covers it |
| Mismatched totals: point-of-sale insurance/member/write-off does not match VCP copay or Rev balance | Flag the variance with all three figures. Do not "fix" it by refiling on the variance alone. Example rule: if VCP is probably wrong (per the office), the point-of-sale figures stand — record the office's call, do not decide it in the script |
| Gender / dependent subscriber mismatch | Do not refile on gender alone |
| Never submit a test or fictitious claim | Hard stop — never do this, in any run |

### 3.1 Private ignore list (`ignore-list.json`, never committed)

- Do NOT file, flag, or reconcile entries matching `Scripts/Claims/ignore-list.json` (covering twice-filed patients under two member IDs, accepted balance variances, accepted first-name differences, or accepted gender mismatches).
- Log matched items cleanly as `"skipped per ignore list"` without putting them in Flag or Deviations.

### 3.2 Stop conditions for the whole run

- A sign-in fails twice (fresh sign-in retry once, then stop and report the exact error).
- TAB stalls / site in use: close the session immediately, wait 15 minutes idle with no browser open, try once more in a fresh session; if that fails, stop and report.
- The user says Stop / Hold mid-run: halt the named task at once, close the browser work, issue no further fetch, edit, report, or browser instruction on it, then wait for the user's correction.

## 4. Exact output & audit format

Save the report under `Scripts/Claims/runs/claims-filed-YYYY-MM-DD.md` (or `--output-dir`). All data below is fake/dummy.

### 4.1 Header

```
# EyeMed Assignment Claims Filed + Payments Recorded — [fake date, e.g. Fri Dec 4, 2026]

Provider: Dr. David Nguyen, OD — 533 Coleman Ave, San Jose, CA 95110. [Run type], [times]. All work on claims.eyemedvisioncare.com (EyeMed), luxotticavisioncareportal.com (VCP), and revolutionehr.com, with saved logins.
```

### 4.2 Totals

```
## Totals
- Claims filed in this run: [N] ([N] in pass 1, [N] in pass 2). All show Pending Payment on EyeMed.
- Rev invoices authorized in this run: [N] (verified after reload).
- Payments recorded in Rev: [N] claims, $[total] total. All [N] invoices now PAID, $0.00 balance.
- None of the [N] assignment claims filed [prior run date] is Paid yet.
```

### 4.3 Claims filed table (fake data)

```
## Claims filed — pass 1 (DOS [fake range])
Exam $100, diagnosis H52.13, Gender [Female / Rev match], Relation [Self / subscriber], Auth 1 for VSP unless noted. No prior EyeMed claim existed for any patient/DOS.

| # | Patient | DOS | Exam | EyeMed claim | Ref | Group | Auth | POS Ins / Member / Write-off |
|---|---|---|---|---|---|---|---|---|
| 1 | Doe, Jane | Nov 20 | 92014 | 200100000001 | 900100000001 | 1840999 FAKE VSP EXAM $45 ALLOW $10 CPY TARGET | 111111111111 | $45 / $10 / $45 |
| 2 | Smith, John | Nov 20 | 92004 | 200100000002 | 900100000002 | 1840999 | 111111111112 | $45 / $10 / $45 |
```

Include a matching "Rev invoices authorized" line listing invoice numbers, e.g.:
```
Rev invoices authorized (pass 1): 344000001 Doe, 344000002 Smith.
```

Repeat the same table format for pass 2 (older pending invoices), with Plan column added (VSP / Spectera / Davis / MetLife).

### 4.4 Payments recorded table (fake data)

```
## Payments recorded in RevolutionEHR
One Eyemed insurance payment, $[total] total, payment date [date], method Check, no check number. Each invoice verified PAID with $0.00 balance after posting.

| EyeMed claim | Patient | DOS | EyeMed paid | Member resp | Rev invoice | Rev payment entered | Balance after |
|---|---|---|---|---|---|---|---|
| 124600000001 | Doe, Jane | Nov 24 | $35.00 | $10.00 | 344000001 (92004 exam-only, -$55.00 adj) | $35.00 | $0.00 |
| 124600000002 | Smith, John | Nov 24 | $45.00 | $0.00 | 344000002 (92004 exam-only, -$55.00 adj) | $45.00 | $0.00 |
```

Note any $10-rule cases in one line under the table, e.g.: "Doe: EyeMed paid was $10.00 below the Rev balance — within the $10 rule, so the full Rev balance was posted."

### 4.5 Paid check

```
## Paid check (EyeMed Claim Search, claims page only)
- Assignment Claim tab, status Paid ([N] total): filter "[prefix]" returned [N] records. [None / N] of the [N] assignment claims filed [prior run date] is Paid yet.
- Claim Number tab (100 most recent EyeMed-plan claims): [N] Paid, [N] Pending Payment, [N] Adjusted. Only the [N] claims above matched an active Authorized Eyemed invoice by patient + DOS, so only those [N] were posted. The other [N] Paid claims had no matching Authorized Rev invoice in the [date range] Authorized export — no payment recorded for them.
```

### 4.6 Flag section (fake data)

```
## FLAG — [short title]
```

### 4.7 Errors / not filed

```
## Errors / not filed
- Doe, Jane (Spectera, DOS [date], Rev [invoice], $[amount]): claim created under group [group], Ref [ref], but EyeMed returned the exact error "[exact error text]" at the [step] step. Not retried in this run. Claim remains Not Submitted; Rev invoice left Pending.
- No other claim errored in this run.
```

### 4.8 Deviations / variances (fake data)

```
## Deviations / variances to note (not corrected in this run)
- Doe, Jane ([claim]): filed Gender [X] (her Rev record shows [Y]), against the standing rule.
- Smith, John ([claim]): filed Relation Dependent with insured [subscriber], against the standing "Relation Self for all" rule.
- Doe, Jane: point of sale $45 insurance vs Rev balance $40.00 — $5 variance to reconcile.
```

### 4.9 Already filed — verified, not filed in this run

```
## Already filed [date] — verified in pass 2 (not filed in this run)
EyeMed Assignment Claim search, DOS [date], all Pending Payment, entry date [date]. Their Rev invoices were already Authorized before this run.
- Doe, Jane — [claim], Member ID [fake], Rev [invoice].
```

### 4.10 Still open

```
## Still open
- Doe, Jane (VSP, DOS [date], Rev [invoice], $[amount]): invoice is Authorized in Rev but NO EyeMed claim was found for her. Needs filing in a next run — VCP lookup for member ID / Auth / DOB first.
- Smith, John: retry the errored claim in a next run.
- Skipped, no Rev invoice found in either export (not filed): [patients].
- [Date] patients were not filed — exams have not happened yet.
```

## 5. TO CONFIRM on first live run

### Confirmed in 2026-12-01 & 2026-12-02 discovery (`discovery_20261201_014710.json`, `discovery_20261201_150444.json`, `discovery_20261202_142115.json`)
- **EyeMed Home & 2FA:** No 2FA challenge observed at `https://claims.eyemedvisioncare.com/claims/loginForm.emvc`; login lands on `membersearch.emvc`. Nav links confirmed: `Claims` (`a[href='claimstatus.emvc']`), `Assignment Groups` (`a[href='assignmentplan.emvc']`), `Log Out` (`a[href='/claims/logoutConfirmation.emvc']`).
- **EyeMed Claim Search (`claimstatus.emvc`):**
  - Claim Number tab: `#claimSearchModel`, `#claimId`, `#search` (`_eventId_showSearchResults`), `select[name='facetsClaimSearchResults_length']` (`10/25/50/100`), DataTables filter box.
  - Provider Location tab (`a[href*='searchOption=PROVIDER']`): `#selectedProvider`, `#selectLocationOption`, `#claimStatus`, `#memberLastName`, `#memberId`, `#serviceDate`, `#search` (`_eventId_showSearchResults`).
  - Assignment Claim tab (`a[href*='searchOption=ASSIGNMENT_CLAIM']`): `#selectedAssignmentTax`, `#selectAssignmentLocationOption`, `#selectAssignmentProviderOption`, `#assignmentClaimId`, `#claimStatus`, `#memberLastName`, `#memberId`, `#serviceDate`, `#search` (`_eventId_showSearchResults`).
- **EyeMed Assignment Group Search & Filing Form (`assignmentplan.emvc`):**
  - Lookup form `#assignmentPlanModel`: `#taxId`, `#selectProviderId`, `#selectLocationOption`, `#planName`, `#carrierName`, `#dateOfService`, `#submit` (`_eventId_search`).
  - Results table `#facetsGroupResults` (`Group Name | Group Alias | Group ID | Group Type | Carrier`), plan detail screen with `#createAssignmentClaim[name='_eventId_createAssignmentClaim']`.
  - Assignment Claim filing form (`#facetsGroupAssignmentClaimModel`): `#examEligible`/`#examFiling`, `#authNumber`, `#pair1`/`#pair2`, `#patientFirstName`, `#patientMiddleName`, `#patientLastName`, `#patientAddress*`, `#patientCity`, `#patientStateKey`, `#patientZipCode`, `#patientCustomerNum`, `#patientDateOfBirth`, `#patientGenderKey`, `#selectPatientRelation` (`assignmentPatientRelationToInsuredKey`), `#insuredFirstName`, `#insuredLastName`, `#insuredDateOfBirth`, `#insuredGenderKey`, `#insuredEmployer`, and `input[type='submit'][name='_eventId_createClaim']`.
- **VCP (`luxvisioncare/loginForm.emvc`):** No 2FA challenge observed.
  - Member Search (`membersearch.emvc`, `#memberSearchForm`): `#carrierCombo`, `#memberId`, `#memberLastName`, `#memberFirstName`, `#memberDob`, `#lastSsn`, `#sameascustomeryes` / `#sameascustomerno`, `#SLastName`, `#SFirsttName`, `#SDateOfBirth`, `#SLastSsn`, `#Employer` (`subscriberEmployer`), `#Requested_0..4` (`Frame`, `Lens`, `Contacts`, `Fit`, `Exam`), `#submitRequest` (`_eventId_submitRequest`).
  - Submitted Requests (`a[href='/luxvisioncare/submittedrequest.emvc']`): `#submittedRequestModel`, `#datepickerfrom`, `#datepickerto`, `#MainContentbtnSearch`, `#storeExternalID`, `Completed` detail links (`a[href*='_eventId=getBenefitDetails']`).
  - Completed Detail (`#benefitDetailsModel`): `#planId`, `#planName`, `#providerPlanID`, `#memberValue`, `#eligibility`, `#benefitDetails`, plus labeled sections (`Subscriber :`, `Subscriber Date of Birth :`, `Insurance Id :`, `Plan Id :`, `Plan Name :`, `Authorization ID :`, `Independent Plan Id :`).
- **RevolutionEHR (`https://revolutionehr.com/pms/index.html` -> `https://revolutionehr.com/static/#/`):** AngularJS + Syncfusion EJ2 + AG-Grid SPA.
  - Accounting > Invoices dashboard (`#/accounting/invoices/dashboard`): `All` / `Authorized` / `Pending` status buttons, `Search` / `Clear`, `Actions` dropdown, `Insurance` / `Patient` / `Collections` receive-payment buttons, and AG-Grid row checkboxes.
  - Receive Payment (`#/accounting/invoices/payment/-1`): `Payment Amount` (`input[type='number']`), `Apply in Full`, `Payment Method` (`input[placeholder='Select Method']`, default `Check`), `Payment Date` (`input[placeholder='mm/dd/yyyy']`), `Location`, `Write-Off` (`Select Reason` + `Add`), per-invoice AG-Grid checkboxes + number inputs, and bottom buttons `Cancel`, `Save as Pending`, `Apply Payments`.

### Remaining to observe on first supervised live filing/payment (`confirmed_on_live_run = False`)
- EyeMed post-create **Usual Charges** step (`$100`), confirmation Claim#/Ref# screen, and **Void** button on an existing Pending claim detail.
- EyeMed **Provider Location** `"Updating..."` timeout behavior under a live search.
- RevolutionEHR single-invoice **Authorize** dropdown/Save controls (`#/accounting/invoices/invoice/<id>`) and whether Receive Payment (`#/accounting/invoices/payment/-1`) ever lists invoices for a payer other than Eyemed.
