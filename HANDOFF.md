# Cross-Machine Handoff

- **Date:** 2026-12-03
- **Last updated from:** Mac (`~/Desktop/Scripts`)

## Completed (Mac)
- Pulled `AGENTS.md` and `HANDOFF.md` onto Mac (`main`).
- Hardened `CL_Trials/cl_trials_orderer/runner.py` (`PlaywrightLunaBackend`) against Luna portal `ProductName` blur and cascading jQuery AJAX resets:
  - Blurs `ProductName` right after autocomplete selection and waits for jQuery AJAX idle (`_wait_for_ajax_idle`).
  - Sets row comments before Rx dropdowns so focusing comments cannot trigger a late product blur.
  - Verifies row DOM state (`_read_row_state`, `_row_matches_line`) after dropdown entry (re-applying once via `_apply_row_dropdowns` if reset) and again before clicking Review Order, with pre/post-review diagnostics on failure.
  - Skips redundant writes to `#Note` and `#shippingMethod` when already set.
- Added DOM integration test `test_product_blur_and_ajax_reset_before_review_preserves_qty_and_rx` in `CL_Trials/tests/test_runner_and_playwright_dom.py`.
- Verified `CL_Trials` test suite (`cd CL_Trials && python3 -m unittest discover -s tests`): 33/33 tests passing.

## Completed (Office PC setup)
- Cloned `https://github.com/irtrung/scripts.git` (`main`) to `C:\Users\irtru\OneDrive\Desktop\Scripts` and added `Scripts` as a Project in Antigravity.
- Verified Python `3.15.2` (`C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe`), `playwright` (`1.65.1`) + Chromium, and installed `python-dotenv` (`1.2.4`).
- Created and populated local `.env` (gitignored).
- Added `AGENTS.md` and `HANDOFF.md` for Git-based cross-machine handoff (`handoff` / `resume`).

## Open Items / Next Steps (Office PC)
1. Run `git pull --ff-only` (or say `resume` in Antigravity under `Scripts`) to pull the `CL_Trials` Luna dropdown/AJAX hardening.
2. Run `python schedule_watcher.py --login` to sign in to Total Recall and save `browser_profile/`.
3. Run `python schedule_watcher.py --dry-run` to confirm schedule scanning works without sending emails.
4. Run `python schedule_watcher.py` once to record the initial `seen_appointments.json` baseline (no emails sent on first run).
5. Set up the 10-minute Windows Task Scheduler job using `C:\Users\irtru\AppData\Local\Python\pythoncore-3.15-64\python.exe` with Start-in directory `C:\Users\irtru\OneDrive\Desktop\Scripts`.

## Open Items / Next Steps (Mac)
- None currently blocking; confirm live Luna `CL_Trials` Review Order transition on the next trial order run if needed.
