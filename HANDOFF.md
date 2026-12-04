# Cross-Machine Handoff

- **Date:** 2026-12-04
- **Last updated from:** Office Windows PC (`C:\Users\irtru\OneDrive\Desktop\Scripts`)

## Completed (Office PC, 2026-12-04)
- Added `shared_creds.autofill_login()` (best-effort OS-vault login autofill; never raises, never logs secrets; falls back to manual sign-in) and wired it into `WorkSchedule` (TAB; also used by `schedule_watcher.py`), `TabNotes` (TAB), `CL_Trials` (Luna/Luxottica login page), and `Claims` (VCP, RevolutionEHR, TAB). Added `save_logins.py` (`--only tab revolution luna vcp eyefinity`, `--clear`) to save logins in one pass. Test suites pass; TAB headless autofill verified live.
- Saved EyeMed, TAB, RevolutionEHR, Luna, VCP, Eyefinity logins to Windows Credential Manager (per-machine; not in git).
- `schedule_watcher.py`: login verified, dry-run OK, baseline recorded in `seen_appointments.json`; created Windows Task Scheduler job "Total Recall Schedule Watcher" (every 10 min, while logged in, no overlap, 8 min limit).

## Completed (Office PC, earlier)
- Pulled `CL_Trials` Luna dropdown/AJAX hardening from Mac (`main`).
- Created the 7 matching project conversations under `Scripts` in Antigravity on the Office PC.
- Enabled persistent browser login profiles across all 7 tasks:
  - `WorkSchedule/check_work_schedule.py` + `work_schedule/runner.py`: added `--profile-dir` (defaulting to `WorkSchedule/browser_state/tab_profile`) and `--fresh-session` opt-out for both normal runs and `--discover`.
  - `CL_Trials/order_cl_trials.py` + `cl_trials_orderer/runner.py`: changed `--profile-dir` default to absolute `CL_Trials/browser_state/luna` and wired it into `--discover`.
  - `Eyemed/verify_eyemed.py` + `eyemed_verifier/runner.py`: wired persistent `--profile-dir` into `--discover` and `--discover-detail`.
- Added native Windows Credential Manager support (`advapi32.dll`) to `Eyemed/eyemed_verifier/vault.py` and `Assignment/assignment_verifier/vault.py` (+ `default_credential_vault()` in `Assignment/verify_assignment.py`) so `--save-login` / `--clear-login` and automatic vault login work on Windows as well as macOS.
- Added unit tests for the new CLI persistence defaults and Windows Credential Manager round-trips; verified all 6 project test suites pass on Office PC.

## Completed (Mac)
- Pulled `AGENTS.md` and `HANDOFF.md` onto Mac (`main`).
- Hardened `CL_Trials/cl_trials_orderer/runner.py` (`PlaywrightLunaBackend`) against Luna portal `ProductName` blur and cascading jQuery AJAX resets.
- Added DOM integration test `test_product_blur_and_ajax_reset_before_review_preserves_qty_and_rx` in `CL_Trials/tests/test_runner_and_playwright_dom.py`.

## Completed (Office PC initial setup)
- Cloned `https://github.com/irtrung/scripts.git` (`main`) to `C:\Users\irtru\OneDrive\Desktop\Scripts` and added `Scripts` as a Project in Antigravity.
- Verified Python `3.15.2` (`C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe`), `playwright` (`1.65.1`) + Chromium, and installed `python-dotenv` (`1.2.4`).
- Created and populated local `.env` (gitignored).
- Added `AGENTS.md` and `HANDOFF.md` for Git-based cross-machine handoff (`handoff` / `resume`).

## Open Items / Next Steps (Office PC)
1. Confirm the Task Scheduler job runs cleanly (Last Run Result 0) and that a real new booking sends `NEW MM/DD`.
2. Live-test vault autofill for CL_Trials (Luna), Claims (VCP/Rev), and TabNotes on first real runs; 2FA still needs manual input. Claims does not autofill EyeMed yet.

## Open Items / Next Steps (Mac)
- Pull the persistent login, vault, and `autofill_login`/`save_logins.py` updates (`resume`), then run `python3 save_logins.py` on Mac.
- Updated `Assignment/README.md` to describe the cross-platform OS credential vault (Windows Credential Manager / macOS Keychain). Credentials are per-machine: run `--save-login` / `--login` on each machine; they do not sync via git.
- Added `shared_creds/` package (unified OS credential store helper: Windows Credential Manager / macOS Keychain). Not wired into any project yet.
- Confirm live Luna `CL_Trials` Review Order transition on the next trial order run if needed.
