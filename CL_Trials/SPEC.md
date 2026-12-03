# Contact Lens Trial Ordering — Playwright Script Spec

## 0. Scope and safety rules

- **Scope: trial contact lens orders in the Luna Partner Order Portal, for Target Optical store 9669, plus recording the order on the SJ Trials sheet.** Two order types: **patient trials** (lenses for a named patient, from a Contact Lens Rx) and **stock trials** (office stock, no patient). Both are placed in Luna the same way; they differ only in Comments and in the sheet step (§2.5, §4).
- **Out of scope:** the SJ Trials daily status check (separate scheduled job — it only reads Luna and updates the sheet's Ship status column), claims filing, benefits verification, TAB notes, and sending texts to patients.
- **Never order without an instruction from David.** Every trial order starts from David's own instruction in the Order CL trials chat (or WhatsApp for stock orders) — a patient name + Rx, or a table of stock lines, plus a quantity and any instructions. The script never invents an order from the sheet alone: an active sheet row means a trial is being tracked, not that it still needs ordering. If there is no instruction, there is no order.
- **No substitutions, ever.** If the exact product, power, base curve, diameter, or axis is not in the Luna catalog, do not order a near match. Record the line as not ordered and report it (§3).
- **Credentials:** never hardcode usernames, passwords, or 2FA secrets in code, config, logs, or screenshots. Credentials come from the secure vault / operator handoff at runtime. The script must pause for manual sign-in when the portal presents a login challenge (see §1.2).
- **Test data only until the first supervised live run.** All development and testing uses the fake/dummy patients in §4.4. No real patient names, DOBs, member IDs, phone numbers, or Rx values in code, tests, fixtures, or the repo.
- **One order at a time, human pace.** Sequential processing only, one signed-in Luna session, no parallel sessions. Do not hammer sign-in: at most one fresh re-sign-in after a failure (see §3.1), then stop and report.
- **Stop conditions:** any portal error the spec does not cover, a sign-in that fails twice, a product that cannot be found exactly, or an order the script cannot classify with confidence → stop that line/patient, record `status: needs_review` with the raw page text, and move on to the next line. Never guess a parameter value.

## 1. Input source & portal navigation

### 1.1 Where the order list comes from

| Order type | Input source | What David sends |
|---|---|---|
| Patient trial | David's message in the **Order CL trials** chat, usually with a **Contact Lens Rx screenshot** attached | Patient name, patient number, Rx (brand, BC, sphere, cyl, axis, diameter per eye), quantity in pairs, and instructions (e.g. "order 12 pairs and record on sheet. instructions = MNCL dispense") |
| Stock trial | David's message (e.g. WhatsApp / chat) with a **table of lines** | Product + power per line, quantity 1–2 lenses per line, no patient named |

- **The SJ Trials sheet is the log, not the input.** After a patient trial is ordered, a row is added to the sheet (§4.2). Before ordering, check the sheet for an existing active row for the same patient + lens + powers (§3.5 / §2.5) — a prior row may be a separate earlier order, not a duplicate to skip blindly.
- **The Rx screenshot is the source of truth for a patient trial.** Read brand, BC, sphere, cyl, axis, and diameter per eye from it. If any value is unreadable, stop that patient and ask David — do not guess a power.
- Patient number comes from TAB / RevolutionEHR (the Rx screenshot also shows it). It is needed for the sheet entry (§4.2), not for the Luna order itself.

### 1.2 Portal navigation & login

**Never start at the Premium Vision login page, and never sign in via Microsoft.** The only route into Luna is through the Luxottica EyeCare internal site:

1. Load `https://luxotticaeyecare.luxottica.com/dal/internal/` — the Luxottica EyeCare internal site.
2. Sign in at `https://luxotticaeyecare.luxottica.com/dynamic/action/dal/internal-login/login/6176/login/` (saved Luxottica login, vault only).
   - **PAUSE POINT 1 — sign-in.** If the internal site presents any additional verification challenge, pause and hand control to the operator.
   - **Do NOT use the MyEssilorLuxottica sign-in at `b2clogin.com`** — the saved Luxottica login does not cover it, and that route does not reach the Target portal.
3. From the internal site (e.g. `https://luxotticaeyecare.luxottica.com/dal/internal/search/?q=order`), follow the **"Order Trial Contact Lenses"** link into Luna (`target="_blank"`, opens a new tab). **There are two identically titled links — pick the right one:**
   - The link dated **24 March 2023** (`24 Mar 2023`) with `href` `/api/ssojwt?url=https%3A%2F%2Ftarget.premiumvision.com%2FPartnerOrderPortal%2F1%2FSearch` opens the **Target portal (store 9669)** — use this one.
   - The link dated **28 April 2023** (`28 Apr 2023`) with `href` `/api/ssojwt?url=https%3A%2F%2Fpearle.premiumvision.com%2FPartnerOrderPortal%2F1%2FSearch` opens the **Pearle portal (no store 9669)** — **never use it.**
4. The SSO jump redirects to `https://www.premiumvision.com/PartnerOrderPortal/1/History/Search` with `Selected Location:` (`#locationSelect`) set to **`Target - 9669`** (`value="2135"`).
5. Success criterion: Luna loads showing `Target - 9669` in `#locationSelect` / page header. If it shows a different store, or a Pearle portal, stop — the script took the wrong link. Go back to step 3 and pick the `24 March 2023` link.
6. **PAUSE POINT 2 — Luna login timeout.** If Luna redirects to `https://login.premiumvision.com/` or says the login has timed out, **start from the beginning** (step 1: sign in at the internal site, then use the `ssojwt` link into Luna). **Do not** try to refresh or re-sign in from inside the timed-out portal — that does not work.
7. **PAUSE POINT 3 — session expiry mid-order.** If the session expires while lines are being entered, pause, re-sign in once from the beginning (step 1), and resume from the next unentered line. Do not re-submit lines already confirmed in this run.

### 1.3 Reaching the order form (CONFIRMED on live discovery 2026-12-01)

- **Landing / Order History page:** `https://www.premiumvision.com/PartnerOrderPortal/1/History/Search`. Search controls: `#search-form-start`, `#search-form-end`, `#OrderStatus`, `#DeliveryType`, `#OrderNumberOrPersonName`, order-type checkboxes `#orderType0` (`Customer`), `#orderType1` (`Store Stock`), `#orderType2` (`Dx/Trials`), and `#searchButton` (`Search`).
- **Trials Order Create page:** From the top navigation, hover/click **New Order** (`#newOrderMenu`) → **Trials** (`#PlaceStoreStockOrder`, `href="/PartnerOrderPortal/1/StoreOrder/Create"`). Heading reads `Trials Lens - New Order`.
- **Multi-row order table:** Rows are indexed `Products[0]`, `Products[1]`, … (5 rows pre-rendered; `#addLensLink` **"Add Another Lens"** adds more). Columns: `PRODUCT | QTY | SPH | BC | DIA | CYL | AXIS | Comments` (no visible Eye dropdown; `Products[i].Eye` is hidden).
  - Product autocomplete: `input[name="Products[i].ProductName"]` (jQuery UI `ul.ui-autocomplete li a`).
  - Line dropdowns: `select[name="Products[i].Quantity"]`, `.Power` (`0.00` = `Plano`, `-0.25`, …), `.BaseCurve`, `.Diameter`, `.Cylinder` (`""` = `-`), `.Axis` (`10`–`180`, `""` = `-`).
  - Per-line Comments: `input[name="Products[i].PatientName"]`.
  - Check Stock button: `#checkStockBtn` (`Check Stock`); filter checkboxes include `#filterTrialsOnly` (`Trials Only`).
- **Order-level controls & Review flow:**
  - Shipping (`#shippingMethod`, `name="ShippingOptionId"`): select **`Economy`** (`value="25"`).
  - Order Note (`#Note`, `name="Note"`): leave blank.
  - Click **`Review Order >`** (`#reviewOrderBtn`) → navigates to `/PartnerOrderPortal/1/StoreOrder/Review?h=...` (`Trials Lens - Order Review`).
  - **`Direct (no merge)`** is **read-only text** under `Ship To Address:` (`Target Optical 9669 / 533 COLEMAN AVE / SAN JOSE, CA, 95110 / Direct (no merge)`), not an interactive control.
  - On the Review page, `Low Stock` appears inline on any low-stock product row alongside `"In the rare case that an item is out-of-stock it will not delay the rest of the order."`
  - Final submit button on Review: **`Place Order`** (`#saveOrderBtn`; `< Edit Order` is `#backBtn`).
- **No payment approval has ever appeared** on a trial order. If one does appear, **pause for the operator** — do not approve a payment on the script's own authority.

## 2. Required order fields

### 2.1 Per-line fields (every line)

| Field | Required | Format / conversion before entry |
|---|---|---|
| Product / brand | Yes | **The exact Luna catalog listing name**, not the Rx brand name — see §2.3 for the naming map. Never type a brand name the catalog does not list. |
| Eye | Yes | OD and OS are **separate lines**. A quantity is per eye, never combined. |
| Sphere (SPH) | Yes | As on the Rx, 2 decimals, signed: e.g. `-8.00`, `-5.50`, `+4.75` |
| Cylinder (CYL) | For toric lines | As on the Rx, 2 decimals, signed: e.g. `-2.25`, `-1.75`. Sphere-only lines have no CYL/axis. |
| Axis | For toric lines | Integer degrees, no decimals: e.g. `180`, `170`, `020`. Keep the leading zero in the sheet note (§4.2); **CONFIRMED:** Luna's `Products[i].Axis` select expects unpadded integers (`10`, `20`, …, `180`, `""` for `-`). |
| Add power | For multifocal lines only | As on the Rx (e.g. `MF D` / `MF N`). Only multifocal listings take it. |
| Base curve (BC) | Yes | As on the Rx, 2 decimals: e.g. `8.70` |
| Diameter (DIA) | Yes | As on the Rx, 1 decimal: e.g. `14.5` |
| Quantity | Yes | **Number of lenses (units), not boxes, not pairs.** Luna packs are 1 lens per pack (`1p`) for the toric listings observed, so quantity = lenses. See §2.2. |
| Comments | Per order type | Patient trials: §2.4. Stock trials: blank (§2.4). |
| Shipping | Yes | Economy, to store 9669. |
| Order note field | — | **Leave blank.** Never write anything here — no `-S`, no patient name, nothing (§2.4). |

### 2.2 Quantities — pairs, lenses, and packs

- David states patient quantities in **pairs**: `"order 12 pairs"` = **12 lenses OD + 12 lenses OS = 24 lenses total**, entered as quantity `12` on the OD line and `12` on the OS line.
- Stock quantities are stated in **lenses per line** (e.g. 1–2 per line).
- **Do not apply a box conversion.** The Luna listings observed are `1p` = 1 lens per pack/unit, so the quantity entered is the lens count. If a listing ever shows a different pack size (e.g. `6p`, or MyDay `5pk` observed on `up&up perf/MyDay 5pk (Dx) (Dx)` and `up&up perf astig/MyDay Trc 5pk (Dx)`), **pause** — do not assume the conversion; ask the operator (or pass explicit `confirmed_pack_size` / `--allow-pack-sizes` after operator confirmation).
- `"OD -8.50-1.75x020 (and x030)"` **means two OD lines:** order the OD lens in **both** axes, `020` and `030`, as separate lines with their own quantities. Same rule any time David lists two axes for one eye.

### 2.3 Product naming — Rx brand vs Luna catalog listing

| Rx / common name | Luna catalog listing | Notes |
|---|---|---|
| Biofinity Toric (CooperVision) | `up&up Mon Perf Ast/Biof Tor 1p (Dx)` | Up&Up Monthly Performance for Astigmatism / Biofinity Toric. **Plain "Biofinity Toric" is NOT in the Luna catalog** — only Biofinity Toric MF D Trial, MF N Trial, and XR show up. A plain Biofinity Toric line cannot be ordered in Luna (§3.3). |
| MyDay daily disposable (sphere) | `up&up perf/MyDay 5pk (Dx) (Dx)` | Confirmed Target up&up MyDay sphere listing in Luna autocomplete (note `5pk` pack label). |
| MyDay daily disposable toric | `up&up perf astig/MyDay Trc 5pk (Dx)` | Confirmed Target up&up MyDay toric listing in Luna autocomplete (note `5pk` pack label). |
| Acuvue Oasys 1-Day with HydraLuxe for Astigmatism | As listed in Luna (`Acuvue Oasys 1-Day Astigmatism`) | Confirm the exact listing string on the first live run. |

- **GP lenses are not in the Luna catalog.** Record `status: not_in_catalog` and report it.
- **Arise ortho-k is not in Luna either.** Same handling as GP.
- If a product search returns several similar listings (e.g. `MF D` vs `MF N` vs `XR`), stop and ask the operator which one — never pick a multifocal variant on a guess.

### 2.4 Comments and note fields

- **Patient trials:** Comments on **each line** = first 2 letters of the last name, comma, first 2 letters of the first name, lowercase, no spaces — general form `<last 2>,<first 2>` (e.g. `el,jo` for Ellis, Jordan).
- **Stock trials:** **Comments blank** on every line. Do **not** add `-S` or anything else.
  - **CONFIRMED (live discovery 2026-12-01):** leaving `Products[i].PatientName` (Comments) blank on `/StoreOrder/Create` automatically renders **`"For Office Stock"`** on `/StoreOrder/Review`. The script leaves Comments blank and never enters `-S`.
- **Order note field** (the separate note field on the order, not per-line Comments): **leave blank** on both order types. No `-S`, no patient name, nothing.

### 2.5 Pre-order duplicate check

Before entering any line, run these two checks:

1. **Luna Order History:** search Order History for an open/confirmed order for the same patient (patient trials) or the same product + powers (stock trials). If an open order already covers the same lenses, **pause for the operator** — do not place a second order. An order that was **cancelled** does not block a reorder, but only David re-orders it.
2. **SJ Trials sheet:** look for an existing row for the same patient + lens + powers. Rule: if the prior row is **active** (`H Lenses` filled, `I Received?` empty, `L Complete?` empty — §4.2) with the **same** lens/powers, pause for the operator. If it is received/complete, proceed and add a new row.

## 3. Edge cases & portal gotchas

| # | Condition | How to detect | Script action |
|---|---|---|---|
| 3.1 | Sign-in fails / Luna timeout | Login error, redirect to sign-in, or "login timed out" message | Re-sign in once **from the beginning** (§1.2 step 1). If it fails twice, stop the run and report. Never refresh/re-sign in from inside the timed-out portal. |
| 3.2 | Wrong portal (Pearle) | Header/store is not Target 9669 | Stop. Go back to the internal site and pick the **24 Mar 2023** "Order Trial Contact Lenses" link. Never order from the Pearle portal. |
| 3.3 | Product not in catalog | Catalog search returns no exact match (plain Biofinity Toric; GP; Arise) | **Do not substitute.** Record the line `status: not_in_catalog`, order the lines that did match, and report the failed lines to David. |
| 3.4 | Low stock flag at ordering | Portal flags a line "Low Stock" while entering it | **Proceed — do not stop the order.** Low stock means the line ships when available and does **not** delay the rest of the order. Record `flag: low_stock` on that line and report it. |
| 3.5 | Backordered line | Portal shows a backorder / "back ordered, expected on (date)" note for a line | Record the expected date, proceed with the rest of the order, and report the backorder with its date. Do not cancel the line unless David says so. |
| 3.6 | Discontinued product | Catalog marks the product discontinued, or it no longer appears | Treat as not in catalog (§3.3): no substitute, report the line. |
| 3.7 | Doctor override required | Portal asks for a doctor override / authorization to proceed | **PAUSE POINT — stop and hand to the operator.** Do not override on the script's own authority. Record the exact prompt text. |
| 3.8 | Payment approval appears | Any payment / approval dialog appears before submit | **PAUSE POINT — stop and hand to the operator.** Do not approve a payment on the script's own authority. |
| 3.9 | Duplicate / already-open order | Order History or the sheet shows an open order for the same patient + lenses (§2.5) | **Pause for the operator.** Do not place a second order. |
| 3.10 | Two axes for one eye | Instruction lists two axes, e.g. `(and x030)` | Enter **two separate lines** for that eye, one per axis (§2.2). |
| 3.11 | OD/OS powers differ | Rx shows different powers per eye | Enter **separate lines per eye** with each eye's own power/cyl/axis — never copy one eye's values to the other. |
| 3.12 | Sheet row already exists, active | Same patient + lens + powers already has an active sheet row | Pause for the operator (§2.5). If the prior row is received/complete, proceed and add a new row. |
| 3.13 | Luna unreachable | Portal will not load | Stop the run and report. Do not retry more than once in the same run. |
| 3.14 | Partial order — some lines fail | Some lines go through, others do not (catalog miss, error) | **Complete the order with the lines that succeeded** and report the confirmation with the failed lines listed separately. Do not abandon the whole order because one line failed. |
| 3.15 | Line quantity unclear | David's quantity is ambiguous (pairs vs lenses vs boxes) | Pause and ask. Never assume: patient quantities are pairs, stock quantities are lenses (§2.2). |

### Manual-review pause points (summary)
1. Sign-in / any verification challenge (§1.2).
2. Luna timeout / session expiry — restart from the internal site (§1.2).
3. Doctor override requested (§3.7).
4. Payment approval appears (§3.8).
5. Possible duplicate order (§2.5, §3.9).
6. Product listing ambiguous (e.g. MF D vs MF N vs XR) (§2.3).
7. Pack size is not 1 lens per pack (§2.2).
8. Any portal error the spec does not cover — stop that line, record `needs_review`, move on.

## 4. Exact output & log format

### 4.1 Output record (JSON, one per order)

```json
{
  "order_type": "patient | stock",
  "patient": "string or null — last name, first name (patient trials only)",
  "patient_number": "string or null",
  "order_date": "YYYY-MM-DD",
  "confirmation": "PV######## or null",
  "store": "9669",
  "shipping": "Economy",
  "lines": [
    {
      "product_luna": "string — exact Luna catalog listing",
      "product_rx": "string — brand as on the Rx / instruction",
      "eye": "OD | OS",
      "sph": -4.00,
      "cyl": -1.25,
      "axis": 180,
      "add": "string or null",
      "bc": 8.70,
      "dia": 14.5,
      "quantity_lenses": 12,
      "comments": "el,jo | (blank for stock)",
      "status": "ordered | low_stock | not_in_catalog | needs_review",
      "note": "string or null — e.g. low-stock flag, backorder expected date"
    }
  ],
  "lines_ordered": 2,
  "lines_failed": 0,
  "lenses_total": 24,
  "sheet_row": 252,
  "sheet_row_added": true,
  "status": "completed | partial | needs_review",
  "flags": ["low_stock | duplicate_check_paused | ..."]
}
```

### 4.2 SJ Trials sheet entry (patient trials only)

Stock orders are **not** entered on the SJ Trials sheet (no patient). For a patient trial, after the Luna order confirms, add a row at the **next blank row** (always read the sheet to find the actual last row).

Sheet: `https://docs.google.com/spreadsheets/d/14uoU5TLUMIcMyyQ2LHejmL7kGQxwjCjVAAPS_RLGsDc/edit`

| Column | Value |
|---|---|
| B Date | Order date, `M/D/YY` (e.g. `12/1/26`) |
| C Age | Copy the formula from previous rows (`=today()-B<row>`, days since order date) — do not type a number |
| D Last name | Patient last name |
| E First name | Patient first name |
| F Number | Patient number from TAB/Rev (e.g. `111222333`) |
| H Lenses | Brand on its own line, then one line per eye: e.g. `Biofinity Toric / OD -4.00-1.25x180 / OS -3.50-1.25x170`. Power format: `OD <sph>-<cyl>x<axis>` with axis zero-padded to 3 digits (`x020`, `x170`). |
| I Received? | Leave blank |
| J In Optical | **Never fill** |
| K Ship status | Leave blank at entry (no ship status is known yet — the daily check fills it later) |
| L Complete? | **Never fill** — L is David's to fill |
| O Instructions/Notes | Instructions exactly as David gave them (e.g. `MNCL dispense`) |

- **Verify the row by reading it back after writing it.** If there is any mismatch, clear, re-enter, and re-verify.
- If a row for this patient + lens already exists and is **received/complete**, still add a new row. If it is **active**, pause (§2.5).
- The sheet's magenta rule, contact columns `P–T`, and the daily check's `K` updates are **not** part of ordering — do not touch them.

### 4.3 Confirmation message to David (exact format)

Report in the Order CL trials chat, in normal sentence case (no all caps anywhere; code abbreviations `PV`, `UPS`, `OD`, `OS`, `BC`, `DIA` stay capitalized). One message per order.

### 4.4 Examples (ALL DATA FICTITIOUS — invented names, DOBs, numbers, and powers for testing only)

- **Example 1 — patient trial, toric, 12 pairs:** Jordan Ellis, number `111222333`, Rx Biofinity Toric, OD `-4.00-1.25x180`, OS `-3.50-1.25x170`, BC `8.70`, DIA `14.5`, `"order 12 pairs and record on sheet. instructions = MNCL dispense."`, fake confirmation `PV00000001`.
- **Example 2 — stock trial, partial (catalog miss):** 3 lines Acuvue Oasys 1-Day Astigmatism (qty 1 each), 2 lines plain Biofinity Toric (qty 1 each), fake confirmation `PV00000002`.
- **Example 3 — two axes for one eye:** Sam Ortiz, Rx OD `-6.00-1.75x020 (and x030)`, OS `-6.00-1.75x180`, `"order 2 pairs"` → 3 Luna lines (6 lenses total).

## 5. Run log and first-live-run checklist

- Log per order: instruction source (chat + timestamp), lines entered with exact Luna listing names and parameters, confirmation number, low-stock/backorder flags, failed lines with reasons, sheet row added (patient trials), and elapsed time. Keep the Luna confirmation page/PDF.
- **First live discovery run completed 2026-12-01 (`--discover`):** all `[TO CONFIRM]` items are now verified and recorded in `cl_trials_orderer/selectors.py` (`confirmed_on_live_run = True`) and above:
  1. Luna Order History (`/PartnerOrderPortal/1/History/Search`), Trials Create (`/PartnerOrderPortal/1/StoreOrder/Create`, `Products[i]` table), and Order Review (`/PartnerOrderPortal/1/StoreOrder/Review`, `#saveOrderBtn` `Place Order`) selectors (§1.3)
  2. Unpadded Axis select values (`10`, `20`, …, `180`) (§2.1)
  3. `"Direct (no merge)"` confirmed as read-only Ship To Address text on Review (§1.3)
  4. Blank stock Comments confirmed to render `"For Office Stock"` on Review (§2.4)
- Never include real patient data in the repo, logs committed to version control, or test fixtures.
