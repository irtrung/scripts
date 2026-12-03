# Scripts Workspace Rules

## Repository Overview
- `schedule_watcher.py` — Lightweight Playwright watcher for Total Recall (TAB) that detects newly booked appointments across upcoming clinic workdays and sends zero-PHI `NEW MM/DD` Gmail SMTP triggers to Muse Mail.
- `WorkSchedule/` — `check_work_schedule.py`: Read-only (with one narrow Notes-column exception) Total Recall schedule check script.
- `Eyemed/` — `verify_eyemed.py`: Read-only Playwright verification script for EyeMed vision plans.
- `Assignment/` — `verify_assignment.py`: Read-only Playwright verification script for VSP and Assignment vision plans (Luxottica VCP + Eyefinity fallback for VSP).
- `TabNotes/` — `run_tab_notes.py`: Playwright automation for reading TAB appointment state and placing verified benefit notes, status updates, and communication flags.
- `Claims/` — `run_claims.py`: Playwright workflow for filing EyeMed assignment claims, looking up VCP details, and authorizing/recording payments in RevolutionEHR.
- `CL_Trials/` — `order_cl_trials.py`: Playwright automation for ordering trial contact lenses in the Luna Partner Order Portal and logging trials to the SJ Trials Google Sheet.

Each subfolder's `SPEC.md` and `README.md` are authoritative for that project's workflow, selectors, and safety constraints.

## Safety, Secrets & Zero-PHI Rules
- **Never commit** `.env`, `seen_appointments.json`, `browser_profile/`, `browser_state/`, `playwright_state.json`, `runs/`, `inputs/`, `output/`, `logs/`, `screenshots/`, or patient CSV/JSON files (`patients*.csv`, `patients*.json`).
- **Zero PHI & zero secrets in tracked files:** Never write patient names, DOBs, contact info, claim numbers, passwords, or API/app tokens into `AGENTS.md`, `HANDOFF.md`, commit messages, or any tracked file.
- Never print or expose `.env` values in chat or logs.

## Machine Environments
- **Mac (development):** `~/Desktop/Scripts`
- **Office Windows PC (live runner):** `C:\Users\irtru\OneDrive\Desktop\Scripts` (Desktop is under OneDrive on this PC).
  - Python executable: `C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe`
  - Prefer `python -m pip` and `python -m playwright` (bare `playwright` may not be on `PATH`).
  - Use the full `python.exe` path above when configuring Windows Task Scheduler.
- **Clinic workdays:** Monday, Thursday, Friday, Saturday (provider: `D. Nguyen`).

## Cross-Machine Handoff Commands
- **`handoff`**:
  1. Update `HANDOFF.md` with what was completed, open items/blockers, and exact next steps (strictly zero-PHI and zero-secrets).
  2. Run `git status` and `git diff` to verify no secrets, PHI, or runtime artifacts are included.
  3. Explicitly stage only the intended tracked files, commit with a clear message, and run `git push origin main`.
- **`resume`**:
  1. Run `git pull --ff-only` (if there are local uncommitted changes or merge conflicts, stop and ask before proceeding).
  2. Read `HANDOFF.md` and summarize the current status and next action.
