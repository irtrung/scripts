# Claims Workflow — EyeMed Assignment Filing, Rev Auth & Payments

Playwright automation for filing assignment claims on `claims.eyemedvisioncare.com`, looking up authoritative plan details on Luxottica VCP, authorizing invoices in RevolutionEHR, and recording Paid payments in RevolutionEHR, built from [SPEC.md](SPEC.md).

## Safety & Rules Summary
- **No hardcoded credentials or PHI:** Browser launches headed and pauses for manual sign-in / 2FA. OS-vault autofill is wired for EyeMed (`eyemed-verifier-portal`), VCP (`assignment_verifier.vcp`), RevolutionEHR (`scripts.revolution`), and TAB (`scripts.tab`). Session cookies and browser-saved passwords persist locally in the git-ignored Chromium profile at `Claims/browser_state/chromium_profile/` (override with `--profile-dir` or disable with `--ephemeral`). All `inputs/`, `runs/`, `browser_state/`, `ignore-list.json`, and CSV exports are git-ignored.
- **Automated Rev CSV export & strict schema validation:** Live runs automatically export Pending & Authorized insurance CSVs from RevolutionEHR into `Claims/inputs/` (with manual drop fallback or `--no-auto-export`). `CsvSchemaError` fails loud if required columns are missing, and missing optional fields (`exam_code`, `gender`, `write_off`, `secondary`) are fetched from the Rev invoice detail page rather than guessed.
- **Never submit claims in RevolutionEHR:** Authorizing a Rev invoice creates an internal `Ready to submit` Rev claim (expected behavior); claim filing occurs strictly on the EyeMed site.
- **Batched payments & `$10` tolerance:** Matched Paid invoices are posted as one combined `Check` payment per `(payer, payment_date)` batch (`Apply Payments`). `|EyeMed paid − Rev balance| <= $10.00` posts full Rev balance (exam-only and multi-code); `> $10.00` holds for review.
- **Wrong-plan auto void & resubmit (§2.5):** Intersects live EyeMed `Pending Payment` assignment claims with prior run reports in `--prior-runs-dir` (default `Claims/runs/`). If a filed claim's group differs from VCP (including duplicates found during filing), the runner voids the wrong-plan claim first, resubmits under the VCP plan, and authorizes only the resubmitted claim.
- **Safety run modes:** `--dry-run-live` performs read-only lookups against live portals and logs planned actions without any writes (`DryRunWriteBlockedError` blocks backend writes); `--supervised` prompts `[y/N]` before every live write.
- **Never submit test/dummy claims live:** `LiveDummyDataGuardError` blocks fictitious data during live runs.
- **Private ignore list (`ignore-list.json`):** Local-only file matching `patient`, `dos`, and/or `rev_invoice`; matched entries are skipped automatically and logged as `"skipped per ignore list"`.
- **Quota tracking omitted:** No token/quota limits or snapshots are used in this local script.

## Folder Defaults & Overrides
- Default inputs folder: `Claims/inputs/` (Rev Pending CSV, Rev Authorized CSV, `filing-extract-YYYY-MM-DD-thru-YYYY-MM-DD.md`)
- Default outputs folder: `Claims/runs/` (`claims-filed-YYYY-MM-DD.md` and `run-YYYYMMDD-HHMMSS.jsonl`)
- Default ignore list: `Claims/ignore-list.json`

All path defaults and runtime flags can be overridden on the CLI (`--inputs-dir`, `--pending-csv`, `--authorized-csv`, `--extract`, `--output-dir`, `--prior-runs-dir`, `--ignore-list`, `--dry-run-live`, `--supervised`, `--no-auto-export`).

## Quick Commands

### 1. Offline Demo (fictitious §4 fixtures)
```bash
python3 run_claims.py --dry-run-demo
```

### 2. Offline Unit & Local Playwright DOM Tests
```bash
python3 -m unittest discover -s tests -v
```

### 3. Supervised Final Discovery (§5 `[TO CONFIRM]` selectors)
```bash
python3 run_claims.py --discover --discover-profile final-3
```

### 4. Read-Only Live Shadow Run (`--dry-run-live`)
```bash
python3 run_claims.py --mode all --dry-run-live
```

### 5. Supervised Live Run (`--supervised`)
```bash
python3 run_claims.py --mode all --supervised
```

### 6. Live Run (default `inputs/` -> `runs/`)
```bash
python3 run_claims.py --mode all
```

### 7. Live Run with Custom Folders / Files (Manual CSV Drop)
```bash
python3 run_claims.py --mode all --no-auto-export \
  --inputs-dir /path/to/your/inputs \
  --output-dir /path/to/your/reports \
  --extract /path/to/filing-extract-2026-11-20-thru-2026-11-27.md
```
