# Assignment / VSP Insurance Verification Script

Read-only Playwright verification script for VSP and Assignment vision plans via the **Luxottica Vision Care Portal (VCP)** (`luxotticavisioncareportal.com`) plus the **Eyefinity fallback for VSP only**, built strictly from [SPEC.md](SPEC.md).

## Safety & Scope Guarantees
- **Read-only (§0):** Never files claims, places orders, sends texts, or writes anything into Total Recall (TAB).
- **VCP-first always (§0, §1.1, §1.2, §3.19):** All VSP searches go through VCP first. Verifies the signed-in store header reads `TARGET OPTICAL - 9669` and stops immediately if signed into a different location. If VCP sign-in fails twice, stops and reports — never reroutes to `sso.vspvision.com` or `vspvision.com`.
- **No hardcoded credentials or PHI (§0):** Launches a headed Chromium browser and pauses at sign-in so the operator can manually enter the 6-digit Lux ID, vault password, and 4-digit Store ID (`9669`), plus complete any verification challenge. To avoid re-entering credentials on every run, logins persist across runs via the git-ignored Chromium profile (`browser_state/profile`) and an optional encrypted OS credential vault fallback (Windows Credential Manager on the office PC, macOS Keychain on Mac) (`--save-login` / `--clear-login`, opt-out via `--ephemeral` / `--no-keychain`) with zero secrets written to code, config, or logs. All `runs/`, `inputs/`, `state/`, `browser_state/`, and live patient files are git-ignored.
- **Asynchronous VCP submission & polling (§2.4):** Submits **VSP searches first** (using a max 6-day date span), then clicks **Submitted Requests** on a configurable polling loop (`--poll-interval`, `--poll-timeout`), tracking status transitions and persisting `pending` submissions to `runs/state.json` for the next run without re-submitting.
- **VSP Member-ID hunt (§2.2 & §3.1):** Hunts across Member Number, Subscriber/Patient SSN last 4, Primary Insurance Name (e.g. `"VSP 5231"` or `"VSP5231"`), Group Number, Patient Notes, Symptoms, and prior appointment notes before outputting `VSP need ID. -D`. Never searches VSP with `0000`.
- **Eyefinity VSP-only fallback (§2.6, §3.4, §3.5):** Triggered whenever VCP reports a VSP patient not eligible for the exam (with or without a next eligible date) or VCP cannot find the VSP plan. Searches Eyefinity by the **primary subscriber**, extracts **only the exam copay** (from `VSP Plan Summary` popup when needed), and never uses Eyefinity's in-network frame/SV/CLS figures.
- **Ownership & double-submit guard (§2.4):** Checks existing `Submitted Requests` (newest matching row wins) before submitting, and supports `--read-only-submitted` when another operator submits VCP searches.

## Quick Commands

### 1. Run the offline demo (fictitious §4.4 examples)
```bash
python3 verify_assignment.py --dry-run-demo
```

### 2. Run the offline test suite (unit + runner edge cases + local Playwright mock VCP/Eyefinity DOM tests)
```bash
python3 -m unittest discover -s tests -v
```

### 3. Supervised First Live Run — Confirm `[TO CONFIRM]` Selectors (§2.1, §2.4, §2.6, §5)
Before running a live batch, run supervised discovery mode to confirm the exact VCP search-form field labels, Submitted Requests status strings, and Eyefinity sign-in challenge behavior without submitting patient PHI:
```bash
python3 verify_assignment.py --discover
```
After confirming selectors and updating `assignment_verifier/selectors.py` (`confirmed_on_live_run = True`) and `SPEC.md`:

### 4. Save or clear persistent portal login (optional)
Saves VCP (and optional Eyefinity) credentials in your OS credential vault (Windows Credential Manager or macOS Keychain) for auto-login when `browser_state/profile` cookies expire:
```bash
# Save login interactively in Terminal (input hidden)
python3 verify_assignment.py --save-login

# Remove saved credentials from the OS credential vault
python3 verify_assignment.py --clear-login
```

### 5. Verify a CSV or JSON batch (or single patient)
```bash
# Batch CSV or JSON
python3 verify_assignment.py --input path/to/patients.csv

# Batch CSV or JSON (read existing Submitted Requests only, do not submit new VCP searches)
python3 verify_assignment.py --input path/to/patients.csv --read-only-submitted

# Single patient via CLI flags
python3 verify_assignment.py \
  --first-name Jordan --last-name Ellis --dob 06/14/1988 --carrier VSP --member-id 5678
```
