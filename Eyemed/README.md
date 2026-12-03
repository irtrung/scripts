# EyeMed Insurance Verification Script

Read-only Playwright verification script for EyeMed vision plans (`claims.eyemedvisioncare.com`), built strictly from [SPEC.md](SPEC.md).

## Safety & Scope Guarantees
- **Read-only:** Never files claims, places orders, sends texts, or modifies Total Recall (TAB).
- **No hardcoded credentials or PHI:** Launches a headed Chromium window and pauses for manual sign-in / browser password-manager autofill / 2FA challenge. All `runs/`, `inputs/`, and live patient files are git-ignored.
- **Mandatory dual search (§2.2):** Runs Search A (by Member ID when present) **and always** Search B (by 2-letter First/Last prefix + DOB, with automatic full-name retry) so secondary plans under different member IDs are never missed.
- **Medical & Additional Purchase tabs (§2.3):** Checks tab presence only (`medical_tab_present`) without clicking or reading them.

## Quick Commands

### 1. Run the offline demo (fictitious §4.4 data)
```bash
python3 verify_eyemed.py --dry-run-demo
```

### 2. Run the offline test suite (unit + local Playwright DOM integration tests)
```bash
python3 -m unittest discover -s tests -v
```

### 3. Supervised First Live Run — Confirm `[TO CONFIRM]` Selectors (§1.2, §1.3, §2.3, §5)
Before running a live patient batch, run discovery mode so we can observe any 2FA challenge and record the exact menu label and form selectors on `claims.eyemedvisioncare.com` without submitting patient data:
```bash
python3 verify_eyemed.py --discover
```
After confirming selectors and updating `eyemed_verifier/selectors.py` (`confirmed_on_live_run = True`) and `SPEC.md`:

### 4. Verify a CSV or JSON batch (or single patient)
```bash
# Batch CSV or JSON
EYEMED_OPERATOR_GREETING="Welcome" python3 verify_eyemed.py --input path/to/patients.csv

# Single patient via CLI flags
EYEMED_OPERATOR_GREETING="Welcome" python3 verify_eyemed.py \
  --first-name Jane --last-name Roe --dob 04/12/1985 --member-id 12345678901
```
