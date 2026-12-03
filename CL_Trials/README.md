# Contact Lens Trial Ordering Script

Playwright automation script for ordering trial contact lenses in the **Luna Partner Order Portal** (Target Optical store `9669`) and logging patient trials to the **SJ Trials** Google Sheet, built strictly from [SPEC.md](SPEC.md).

## Safety & Scope Guarantees
- **Never orders without an explicit instruction from David (§0):** Every order requires an `instruction_source` (chat/WhatsApp + timestamp). The script never invents orders from the SJ Trials sheet.
- **No substitutions, ever (§0 & §3.3):** If the exact product, power, BC, DIA, or axis is missing in Luna (e.g. plain Biofinity Toric, GP, Arise ortho-k), the line is marked `not_in_catalog` and reported — never substituted.
- **No hardcoded credentials or PHI (§0 & §5):** Launches a headed Chromium window via the Luxottica EyeCare internal site (`https://luxotticaeyecare.luxottica.com/dal/internal/`), selects the **24 Mar 2023** "Order Trial Contact Lenses" link (never the 28 Apr 2023 Pearle link), and pauses for manual sign-in / vault autofill / verification challenges. All `runs/`, `inputs/`, `confirmations/`, and live order files are git-ignored.
- **Pre-order duplicate checks (§2.5):** Checks Luna Order History and active SJ Trials sheet rows before entering lines, pausing for the operator if an active/open match exists.
- **Mandatory pause points (§3):** Pauses on sign-in/2FA, Luna login timeout (restarts from internal site), doctor override prompts, payment approval dialogs, ambiguous catalog listings, non-`1p` pack sizes, and ambiguous quantities.
- **Sheet read-back verification (§4.2):** Patient trials only (never stock orders); writes to the next blank row, preserves `=today()-B<row>` in column `C`, never touches columns `I`, `J`, `K`, `L`, `P–T`, and verifies the written row by reading it back.

## Quick Commands

### 1. Run the offline demo (fictitious §4.4 examples)
```bash
python3 order_cl_trials.py --dry-run-demo
```

### 2. Run the offline test suite (unit + local Playwright DOM integration tests)
```bash
python3 -m unittest discover -s tests -v
```

### 3. Live Selector Status (§1.2, §1.3, §2.1, §2.4, §5)
Live Luna selectors (`History/Search`, `StoreOrder/Create` `Products[i]` table, unpadded Axis `10`–`180`, `#shippingMethod` Economy `25`, `#Note`, `#reviewOrderBtn`, `StoreOrder/Review` `#saveOrderBtn` "Place Order", read-only `Direct (no merge)`, and blank stock Comments -> `"For Office Stock"`) are confirmed in `cl_trials_orderer/selectors.py` (`confirmed_on_live_run = True`) and [SPEC.md](SPEC.md). To re-inspect tabs/selectors anytime without submitting orders:
```bash
python3 order_cl_trials.py --discover
```

### 4. Place a trial order batch from JSON or CSV
```bash
# Safe dry-check on Luna Order Review (fills lines & shipping, stops before clicking Place Order)
python3 order_cl_trials.py --input path/to/orders.json --stop-at-review

# Live run writing patient trial rows to the SJ Trials sheet via Antigravity's gsheets CLI (default tab: Sheet1)
python3 order_cl_trials.py --input path/to/orders.json --sheet-mode gsheets

# Or via Google service-account API (requires gspread + google-auth)
python3 order_cl_trials.py --input path/to/orders.json \
  --sheet-mode google --sheet-credentials path/to/service_account.json

# Offline local JSON sheet log + explicitly allowing MyDay 5pk listings
python3 order_cl_trials.py --input path/to/orders.json \
  --sheet-mode file --sheet-file runs/sj_trials_sheet.json \
  --allow-pack-sizes 1,5
```
*Saved session:* `order_cl_trials.py` uses a persistent local Chromium profile in git-ignored `browser_state/luna` so your Luxottica cookies and saved browser passwords stay remembered across runs (pass `--fresh-session` for a clean temporary browser).
