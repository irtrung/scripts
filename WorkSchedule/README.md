# Work Schedule Check — Total Recall (TAB) Playwright Script

Read-only (with one narrow Notes-column exception in §2.7) Playwright automation for the Total Recall (TAB) schedule (`https://examappointments.com/totalrecall`), built strictly from [SPEC.md](SPEC.md).

## Safety & Scope Guarantees
- **Scope:** Reads the **D. Nguyen** provider column only on work days (**Mon/Thu/Fri/Sat**).
- **Read-only with one narrow exception:** Never files claims, places orders, sends texts, edits appointments, or touches completed appointments (§3.4). The only permitted write (`--allow-removal-note-write`) is adding a Notes-column note for a verified same-day patient-initiated removal (§2.7).
- **No hardcoded credentials or PHI:** Launches headed Chromium and pauses at `PAUSE POINT 1` for operator `b2clogin.com` sign-in. Never prints addresses, phone numbers, emails, or insurance/payment details (§0, §2.4, §2.9).
- **Stall rule (§1.2, §3.1):** On stall, sign-in failure, or "in use", closes the browser immediately, waits 15 minutes idle with no browser open, and retries at most once before stopping.

## Quick Commands

### 1. Run the offline demo (fictitious §4.4 data)
```bash
python3 check_work_schedule.py --dry-run-demo
```

### 2. Run the offline test suite (unit + local Playwright DOM integration tests)
```bash
python3 -m unittest discover -s tests -v
```

### 3. Supervised First Live Run — Confirm `[TO CONFIRM]` Selectors (§1.2, §1.3, §5)
```bash
python3 check_work_schedule.py --discover
```
Record the observed date-navigation controls, grid selectors, and 2FA status in `work_schedule/selectors.py` (`confirmed_on_live_run = True`) and `SPEC.md` before unattended runs.

### 4. Run schedule checks
```bash
# Nightly summary + 3-work-day fill check + today end-of-day sweep
python3 check_work_schedule.py --mode nightly

# First-patient check (Mon/Thu/Fri/Sat 09:00 PT, today only)
python3 check_work_schedule.py --mode first-patient

# Intraday schedule diff & same-day removal sweep (12pm / 3pm / 5pm)
python3 check_work_schedule.py --mode intraday --slot-label 12pm
```
