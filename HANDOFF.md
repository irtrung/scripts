# Cross-Machine Handoff

- **Date:** 2026-12-03
- **Last updated from:** Office Windows PC

## Completed (Office PC setup)
- Cloned `https://github.com/irtrung/scripts.git` (`main`) to `C:\Users\irtru\OneDrive\Desktop\Scripts` and added `Scripts` as a Project in Antigravity.
- Verified Python `3.15.2` (`C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe`), `playwright` (`1.65.1`) + Chromium, and installed `python-dotenv` (`1.2.4`).
- Created and populated local `.env` (gitignored).
- Added `AGENTS.md` and `HANDOFF.md` for Git-based cross-machine handoff (`handoff` / `resume`).

## Next Steps (Office PC)
1. Run `python schedule_watcher.py --login` to sign in to Total Recall and save `browser_profile/`.
2. Run `python schedule_watcher.py --dry-run` to confirm schedule scanning works without sending emails.
3. Run `python schedule_watcher.py` once to record the initial `seen_appointments.json` baseline (no emails sent on first run).
4. Set up the 10-minute Windows Task Scheduler job using `C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe` with Start-in directory `C:\Users\irtru\OneDrive\Desktop\Scripts`.

## Next Steps (Mac)
- Run `git pull` in `~/Desktop/Scripts` (or say `resume` in an Antigravity chat under `Scripts`).
