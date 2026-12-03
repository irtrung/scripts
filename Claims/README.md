# Claims Workflow — EyeMed Assignment Filing, Rev Auth & Payments

Playwright automation for filing assignment claims on `claims.eyemedvisioncare.com`, looking up authoritative plan details on Luxottica VCP, authorizing invoices in RevolutionEHR, and recording Paid payments in RevolutionEHR, built from [SPEC.md](SPEC.md).

## Safety & Rules Summary
- **No hardcoded credentials or PHI:** Browser launches headed and pauses for manual sign-in / 2FA. Session cookies and browser-saved passwords persist locally in the git-ignored Chromium profile at `Claims/browser_state/chromium_profile/` (override with `--profile-dir` or disable with `--ephemeral`). All `inputs/`, `runs/`, `browser_state/`, `ignore-list.json`, and CSV exports are git-ignored.
- **Wrong-plan auto void & resubmit (§2.5):** If a filed claim's group differs from VCP, the runner voids the wrong-plan claim first, resubmits under the VCP plan, and authorizes only the resubmitted claim.
- **Never submit test/dummy claims live:** `LiveDummyDataGuardError` blocks fictitious data during live runs.
- **Private ignore list (`ignore-list.json`):** Local-only file matching `patient`, `dos`, and/or `rev_invoice`; matched entries are skipped automatically and logged as `"skipped per ignore list"`.
- **Quota tracking omitted:** No token/quota limits or snapshots are used in this local script.

## Folder Defaults & Overrides
- Default inputs folder: `Claims/inputs/` (Rev Pending CSV, Rev Authorized CSV, `filing-extract-YYYY-MM-DD-thru-YYYY-MM-DD.md`)
- Default outputs folder: `Claims/runs/` (`claims-filed-YYYY-MM-DD.md` and `run-YYYYMMDD-HHMMSS.jsonl`)
- Default ignore list: `Claims/ignore-list.json`

All paths can be overridden on the CLI (`--inputs-dir`, `--pending-csv`, `--authorized-csv`, `--extract`, `--output-dir`, `--ignore-list`).

## Quick Commands

### 1. Offline Demo (fictitious §4 fixtures)
```bash
python3 run_claims.py --dry-run-demo
```

### 2. Offline Unit & Local Playwright DOM Tests
```bash
python3 -m unittest discover -s tests -v
```

### 3. Supervised First Live Discovery (§5 `[TO CONFIRM]` selectors)
```bash
python3 run_claims.py --discover
```

### 4. Live Run (default `inputs/` -> `runs/`)
```bash
python3 run_claims.py --mode all
```

### 5. Live Run with Custom Folders / Files
```bash
python3 run_claims.py --mode all \
  --inputs-dir /path/to/your/inputs \
  --output-dir /path/to/your/reports \
  --extract /path/to/filing-extract-2026-11-20-thru-2026-11-27.md
```
