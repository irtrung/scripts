# TAB Notes — Total Recall Playwright Script

Playwright automation script for reading Total Recall (TAB) appointment state and placing verified insurance benefit notes, status updates, and communication flags in TAB (`https://examappointments.com/totalrecall`), built strictly from [SPEC.md](SPEC.md).

## Safety & Scope Guarantees
- **TAB notes only:** Consumes pre-verified output records from the EyeMed and Assignment/VSP verification scripts; never runs portal verification itself and never invents benefit values.
- **Never sends reminder texts:** Only triggers DIF email/text links for new patients when not already recorded in Audit History (§1.4 step 6). Never touches the SMS reminder queue.
- **No hardcoded credentials or PHI:** Launches a headed Chromium window and pauses at `b2clogin.com` (PAUSE POINT 1) for operator sign-in / vault autofill. Expected account info is read from environment variables (`TAB_EXPECTED_NAME`, `TAB_EXPECTED_USER_ID`, `TAB_EXPECTED_OFFICE`). All `runs/`, `inputs/`, and live patient files are git-ignored.
- **Verify after every write:** Re-reads Symptoms, Patient Notes, and the Notes column after every save and automatically handles the known TAB form-save bug (§3.2 Notes-column fallback) and Symptoms case-only discard quirk (§3.3).
- **One patient at a time, human pace:** Sequential processing only, with at most one fresh re-sign-in after a 15-minute cooldown if sign-in stalls (§1.1, §3.17).

## Quick Commands

### 1. Run the offline demo (fictitious §4.4 examples)
```bash
python3 run_tab_notes.py --dry-run-demo
```

### 2. Run the offline test suite (unit + local Playwright DOM integration tests)
```bash
python3 -m unittest discover -s tests -v
```

### 3. Supervised First Live Run — Confirm `[TO CONFIRM]` Selectors (§1.2, §1.3, §5)
Before running a live patient batch, run discovery mode so we can observe the `b2clogin.com` sign-in flow and record the exact schedule date navigation, appointment block, Update Appointment form, Insurance Status, and save (`< Back` vs `Finished`) selectors without writing any notes:
```bash
python3 run_tab_notes.py --discover
```
After confirming selectors and updating `tab_notes/selectors.py` (`confirmed_on_live_run = True`) and `SPEC.md`:

### 4. Process a batch of verified patient records
```bash
TAB_EXPECTED_NAME="Doc, Eye" TAB_EXPECTED_USER_ID="SJDOC" TAB_EXPECTED_OFFICE="TG9669" \
  python3 run_tab_notes.py --input path/to/verified_patients.json
```
