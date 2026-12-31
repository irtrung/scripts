---
trigger: always_on
---

# Clinic Workflow Rules — Dec 29, 2026

Apply all of the following to every script that touches TAB, EyeMed, VCP/Assignment, Rev, claims, or watcher triggers. Where an older rule conflicts, this update wins. Confirm back per section: implemented + tests, or blocked + why. Do not commit/push until David approves the diff report, except where a section says otherwise.

## 1. TAB notes — completeness (truncated notes bug)

- Notes are being written incomplete/truncated (Dec 29 audit: mostly "-A", some "-D"). This is NOT the 50-character Notes-column limit — segments are missing at write time. Examples: "EM 10 CLE." missing CLE numbers/F/SV/CLS; "VSP 10." missing reimbursement/F/SV/CLS; "Davis 0 CLE." wrong/short plan + missing CLE/materials; "EM not found." on a patient actually VSP eligible.
- Never write "CLE" without BOTH numbers (standard-fit $ and premium %/terms, e.g. CLE 55/10%, CLE 0/0, CLE 0/UC-$60). If the portal detail doesn't show CLE, look it up (assignment plans: EyeMed assignment-plan portal, section 5) — never emit a partial note.
- Every benefits note is complete shorthand: one line, ". "-separated, trailing period, member ID at the END labelled "ID ...", never after the insurer code. Single EyeMed plan is just "EM", never the plan name.
- Every note on its own separate line in EVERY text box (Symptoms and bottom/Patient Notes), verified on read-back. Most recent benefits note on top, Together under it, text-sent last. Preserve every existing line, especially David's personal bottom-box notes — read before writing, verify personal lines survive.
- Notes column: exam-related copays only — exam, CLE, Optos. No frame/SV/CLS/materials there (materials in text boxes only). Future appointments only; don't rewrite past/seen.
- Notes column not-found: never write "EM not found"/"VSP not found" in the Notes column unless that is the patient's listed plan. Upfront/other-plan not-found goes in text boxes only.
- When insurance is found after a need-ID/not-found note, DELETE that obsolete line from both text boxes entirely — never leave it under the found note.
- When a patient moves/cancels/leaves the schedule, delete their obsolete Notes-column note at the old slot (future only; past/seen left alone). Deletion unresponsive = rename "Delete note" for workstation deletion.
- Insurance Status: need ID / missing info / not found = Unknown, NOT Pending. Pending only when a VCP search is actually pending/submitted or staff already contacted the patient.
- Never write "Not using insurance" unverified. Not-using-insurance with no details = Notes column "<initials> OOP unconfirmed".
- No double-book lines in patient notes (chat alerts only).
- "[DIF]" before the Notes-column note when intake completed. Text-box notes end "-A" (AG) / "-D" (Muse); Notes-column notes never carry the signature.
- Dated "-A" notes in correct shorthand count as verified like "-D": Muse will not re-check or rewrite them; if one looks wrong/different, Muse flags it and leaves it untouched. Same courtesy back: do not overwrite/re-sign a correct dated "-D" note.

## 2. EyeMed

- Match requires the portal member NAME to match the patient. Matching DOB alone is NEVER a match.
- Medical/diabetic segment (still owed): if the Medical tab is present on the eligibility page, the note MUST include "Medical (diabetic) exam covered." after CLS/materials, before ID. Audit Dec 23–29 eligible runs: count `medical_tab_present=true` vs segment actually rendered/written to TAB, fix wherever it's dropped (parser/renderer/TabNotes/dedupe), offline tests + supervised read-only verify, report counts/root cause/diff before commit. Past appointments — do not edit unless David directs.
- Optos: EyeMed only, "Optos <amt>." right after exam copay in both boxes + Notes column when copay < $39; omit at $39+ and omit when exam not eligible.
- Not-using-insurance patients: AG MAY EyeMed-check them (no token cost; Muse leaves them alone). "-A" EM note there is acceptable. Not found = no flag, no insurance text, status stays Unknown unless you set otherwise, OOP still unconfirmed. Eligible = note normally.
- Materials-only is only for NO exam benefit at all. Exam benefit not yet eligible = "exam eligible <M/D/YY>." with materials after it.
- LEE: returning patient not eligible for an exam, last Rev exam in same calendar year as appointment or <10 months before it = "LEE (M/D/YY)." exact last-exam date in Symptoms top box AND Notes column, not Patient Notes.

## 3. Assignment / VSP / VCP

- VSP is out of network at Target but ACCEPTED. Never say not accepted, never cancel for OON. No auth, never write an Auth for VSP.
- NO medical segment on VSP ever: Primary EyeCare is in-network only. Never write "Medical exam covered."/Primary EyeCare on a VSP note even if VCP/Eyefinity shows it. (EyeMed only.)
- Exceptions NOT accepted even OON: VSP Walmart plan and VSP MediCal/Medicaid. MediCal = dated "VSP MediCal. -A", Declined, Notes "<initials> VSP MediCal.", even if Eyefinity says eligible. Walmart is usually copay $4: VSP E4 ALWAYS gets an Eyefinity Client Name check before Approved; Client Name Walmart = Declined/not accepted.
- Any VCP "VSP not eligible" triggers Eyefinity; one fresh-session retry on Eyefinity failure. Eyefinity-eligible but VCP does not confirm = exact segment "VCP ineligible, but VSP site eligible." in BOTH TAB boxes, after benefits/Primary, before ID. Compare TAB vs VCP vs Eyefinity name order/spelling, patient/subscriber DOB, ID last 4, and record any specific inconsistency in both boxes.
- VCP direct only (luxotticavisioncareportal.com), never via Luxottica internal site (Luna/trials only). Cigna and BCBS are NOT in VCP. Subscriber Employer unknown = placeholder "work", never block.
- Missing VCP submission: AG/staff submit first; if no submission exists, Muse now submits it itself that run (Dec 25) instead of flagging scripts owe it. Check Submitted Requests first — no duplicates; pending = wait.
- VSP need-ID: ID hunt first, including concatenated trailing digits in Primary Insurance Name (VSP1234) and prior appointment/Patient Notes history. VSP lookup order (approved by David Dec 30): VCP with real ID first → VCP `0000` → Eyefinity without last4 → Eyefinity with last4; exact name/DOB match required before Approved, never writing `0000` in TAB.
- Relative lookup: established patient, insurance unknown/need-ID/not-found — before concluding, search TAB for a relative sharing email/phone, check their history for plan/ID/primary. Lead only: portal-verify the patient before Approved, never copy a relative's benefits/ID unconfirmed. Primary clause "Primary <Last>, <First> <M/D/YY>." when subscriber differs (assignment plans incl. VSP).
- Before any need-ID/not-found conclusion: ID hunt + relative lookup + upfront EyeMed check recorded in TAB + wait for pending VCP. Sequence: VCP pending = wait; only not-found/not-eligible/no-ID triggers upfront EyeMed, still before any insurance text.

## 4. Davis / assignment shorthand

- Full specific plan name in text boxes, never short "Davis" there. Notes column says "Davis", not the plan acronym.
- Full materials from VCP detail (F, SV, CLS) — never exam-only when materials exist. Materials: write allowance only, ignore % off balance (CLS180, not CLS130).
- CLE $0 copay + 100% off balance over $60 allowance = "CLE 0/UC-$60" (UC not U&C; CLE is not fully covered).
- A Davis retinal discount shown in plan detail (e.g. Opto 29) IS written, not stripped by the EyeMed-only Optos habit.

## 5. Incomplete VCP detail

- VCP detail incomplete = look the plan up on the EyeMed assignment-plan portal for all details, especially CLE.
- Premium CLE detail not listed = create a test claim for premium CLE, enter 100 for the CLE fee, read coverage/copay, then VOID it. Never submit the test claim.

## 6. TAB / Rev sync

- TAB wins. Any TAB schedule change = sync Rev to TAB (add/move appointment).
- Rev Quick View copy is BENEFITS LINE ONLY. Personal TAB bottom-box notes, text-sent lines, and old notes stay in TAB only — never copy them to Rev (they print on the Rev schedule). Something re-copied a whole bottom box Dec 29 — find and stop that path if it's AG.
- Dedupe guard: read existing Quick View first; same dated benefits note in any variant = replace that line, never append a second copy; identical = write nothing.
- Add-patient defaults: same day, NP EEX, placeholders for the rest (Unknown / San Jose / CA / 95110, Sex Unknown), Rev first, do not ask.
- Completed DIF: save intake address in TAB (Mail=Yes, trailing space + Finished), replace any Rev placeholder address with it.
- Rev-only appointments: report for David's call, do not auto-cancel.
- Do not preappoint communications-disabled patients (only the "chooses not to receive communications" checkbox / all-No counts).
- Only Muse and AG use the Rev/TAB logins — session kicks are AG vs Muse. Avoid overlapping Rev/TAB sessions where possible; backup-login allocation is David's pending decision, do not assume it.

## 7. Claims

- Assignment plans (anything besides EyeMed/Aetna) filed on the EyeMed site; VCP authoritative for plan/amount. Match Rev exam code (92004 new / 92014 established), duplicate check before filing, authorize Rev only after claim reaches Pending Payment.
- Payments reconciliation missing-invoice blocker (grid 13/14 Dec 24, 19/20 Dec 25, 0 submitted): identify the missing invoice before any rerun; do not rerun blindly.
- No-show fees are Wave, not RevPay. December invoicing complete — do not re-invoice/re-text. November list held until David verifies — do not invoice.

## 8. Watcher / texts / misc

- Schedule watcher: same-day bookings verified silently at once; future bookings wait for batch; no routine pings. "NEW MM/DD" is a silent trigger, not a question.
- Arrive 15 minutes early in texts through Dec 31, 2026; back to 10 from Jan 1, 2027. (Muse sends texts; AG does not text patients.)
- TAB save always Finished, never < Back. TAB admin login exists (Complete/past editable).
- Contact lens trials: do not fill In Optical (J) or Complete? (L) — L is David's. Trial restock check stays disabled.
- Decision 5 still stands: supervised live spot-checks before unattended runs of any new/changed workflow.
