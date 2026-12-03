"""SJ Trials Google Sheet client interface, duplicate check, and read-back verifier (§2.5 & §4.2)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol

from .models import SheetRowRecord

SJ_TRIALS_SPREADSHEET_ID = "14uoU5TLUMIcMyyQ2LHejmL7kGQxwjCjVAAPS_RLGsDc"
_SHEETS_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)
_SHEETS_EPOCH = date(1899, 12, 30)
_NUMERIC_SERIAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_DATA_COL_INDICES = (0, 2, 3, 4, 6)  # B, D, E, F, H (ignores formula-only C)


class SheetReadBackMismatchError(RuntimeError):
    """Raised when a written SJ Trials sheet row fails read-back verification even after retry."""


class SheetWritePolicyError(ValueError):
    """Raised if code ever attempts to populate forbidden columns (I, J, K, L)."""


def _normalize_text(text: str) -> str:
    return " ".join(text.strip().lower().split())


def validate_sheet_row_policy(row: SheetRowRecord) -> None:
    """Enforce §4.2 column rules: I (Received?), J (In Optical), K (Ship status), L (Complete?) MUST stay blank."""
    if row.received.strip():
        raise SheetWritePolicyError("Column I (Received?) must be left blank at order entry (§4.2).")
    if row.in_optical.strip():
        raise SheetWritePolicyError("Column J (In Optical) must NEVER be filled (§4.2).")
    if row.ship_status.strip():
        raise SheetWritePolicyError("Column K (Ship status) must be left blank at order entry (§4.2).")
    if row.complete.strip():
        raise SheetWritePolicyError("Column L (Complete?) must NEVER be filled (§4.2).")
    expected_formula = f"=today()-B{row.row_number}"
    if row.age_formula.strip().lower() != expected_formula.lower():
        raise SheetWritePolicyError(
            f"Column C (Age) must be formula '{expected_formula}', got '{row.age_formula}' (§4.2)."
        )


def rows_match_for_verification(expected: SheetRowRecord, actual: SheetRowRecord) -> bool:
    """Exact read-back check (§4.2 — catches keystroke errors like x1700 vs x170)."""
    return (
        expected.row_number == actual.row_number
        and expected.date_str.strip() == actual.date_str.strip()
        and expected.age_formula.strip().lower() == actual.age_formula.strip().lower()
        and expected.last_name.strip() == actual.last_name.strip()
        and expected.first_name.strip() == actual.first_name.strip()
        and expected.patient_number.strip() == actual.patient_number.strip()
        and expected.lenses.strip() == actual.lenses.strip()
        and actual.received.strip() == ""
        and actual.in_optical.strip() == ""
        and actual.ship_status.strip() == ""
        and actual.complete.strip() == ""
        and expected.instructions.strip() == actual.instructions.strip()
    )


class SjTrialsSheetClient(Protocol):
    """Abstract interface for reading/writing the SJ Trials sheet (§2.5 & §4.2)."""

    def read_all_rows(self) -> list[SheetRowRecord]: ...

    def find_next_blank_row(self) -> int: ...

    def write_row(self, row: SheetRowRecord) -> None: ...

    def clear_row(self, row_number: int) -> None: ...

    def read_row(self, row_number: int) -> SheetRowRecord | None: ...


def find_active_duplicate_sheet_rows(
    rows: list[SheetRowRecord],
    *,
    last_name: str,
    first_name: str,
    lenses_text: str,
) -> list[SheetRowRecord]:
    """Find active rows matching the same patient + lens + powers (§2.5 & §3.12).

    A prior row that is received (I filled) or complete (L filled) is NOT active and does NOT block.
    """
    target_last = _normalize_text(last_name)
    target_first = _normalize_text(first_name)
    target_lenses = _normalize_text(lenses_text)

    matches: list[SheetRowRecord] = []
    for row in rows:
        if not row.is_active:
            continue
        if (
            _normalize_text(row.last_name) == target_last
            and _normalize_text(row.first_name) == target_first
            and _normalize_text(row.lenses) == target_lenses
        ):
            matches.append(row)
    return matches


def write_and_verify_sheet_row(
    client: SjTrialsSheetClient,
    row: SheetRowRecord,
    *,
    max_attempts: int = 2,
) -> SheetRowRecord:
    """Write a patient trial row and verify it by reading it back (§4.2).

    If read-back detects a typo/mismatch (e.g. x1700 vs x170), clears the row, re-enters,
    and re-verifies up to `max_attempts`.
    """
    validate_sheet_row_policy(row)
    last_actual: SheetRowRecord | None = None
    for attempt in range(1, max_attempts + 1):
        client.write_row(row)
        actual = client.read_row(row.row_number)
        last_actual = actual
        if actual is not None and rows_match_for_verification(row, actual):
            return actual
        if attempt < max_attempts:
            client.clear_row(row.row_number)
    raise SheetReadBackMismatchError(
        f"SJ Trials sheet row {row.row_number} failed read-back verification after {max_attempts} attempt(s). "
        f"Expected lenses={row.lenses!r}, got={last_actual.lenses if last_actual else None!r}"
    )


class InMemorySheetClient:
    """In-memory SJ Trials sheet implementation for offline demos and unit tests."""

    def __init__(
        self,
        initial_rows: list[SheetRowRecord] | None = None,
        *,
        start_row_if_empty: int = 252,
        corrupt_first_write_lenses: str | None = None,
    ) -> None:
        self._rows: dict[int, SheetRowRecord] = {}
        self._start_row_if_empty = start_row_if_empty
        self._corrupt_first_write_lenses = corrupt_first_write_lenses
        self.write_calls = 0
        self.clear_calls = 0
        for r in initial_rows or []:
            self._rows[r.row_number] = r

    def read_all_rows(self) -> list[SheetRowRecord]:
        return [self._rows[k] for k in sorted(self._rows)]

    def find_next_blank_row(self) -> int:
        if not self._rows:
            return self._start_row_if_empty
        return max(self._rows) + 1

    def write_row(self, row: SheetRowRecord) -> None:
        self.write_calls += 1
        stored = SheetRowRecord(
            row_number=row.row_number,
            date_str=row.date_str,
            age_formula=row.age_formula,
            last_name=row.last_name,
            first_name=row.first_name,
            patient_number=row.patient_number,
            lenses=(
                self._corrupt_first_write_lenses
                if self.write_calls == 1 and self._corrupt_first_write_lenses is not None
                else row.lenses
            ),
            received=row.received,
            in_optical=row.in_optical,
            ship_status=row.ship_status,
            complete=row.complete,
            instructions=row.instructions,
        )
        self._rows[row.row_number] = stored

    def clear_row(self, row_number: int) -> None:
        self.clear_calls += 1
        self._rows.pop(row_number, None)

    def read_row(self, row_number: int) -> SheetRowRecord | None:
        return self._rows.get(row_number)


def _decode_cell_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    return str(raw)


def _decode_sheets_date(raw: Any) -> str:
    """Decode Google Sheets serial date numbers (when reading with FORMULA) back to M/D/YY."""
    if raw is None:
        return ""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if raw >= 20000:
            d = _SHEETS_EPOCH + timedelta(days=int(round(raw)))
            return f"{d.month}/{d.day}/{d.strftime('%y')}"
        return _decode_cell_str(raw).strip()
    s = str(raw).strip()
    if _NUMERIC_SERIAL_RE.match(s):
        val = float(s)
        if val >= 20000:
            d = _SHEETS_EPOCH + timedelta(days=int(round(val)))
            return f"{d.month}/{d.day}/{d.strftime('%y')}"
    return s


def _find_next_blank_row_from_grid(raw_rows: list[list[Any]]) -> int:
    """Find highest row containing real data (B, D, E, F, H), ignoring pre-filled Age formulas in C."""
    last_data_row = 1
    for row_num, vals in enumerate(raw_rows, start=1):
        if row_num == 1:
            continue
        if any(
            idx < len(vals) and _decode_cell_str(vals[idx]).strip()
            for idx in _DATA_COL_INDICES
        ):
            last_data_row = row_num
    return max(last_data_row + 1, 2)


def _row_values_to_record(row_number: int, values: list[Any]) -> SheetRowRecord | None:
    """Convert a B:O row slice (14 columns max) into SheetRowRecord, or None if all blank."""
    padded = [_decode_cell_str(values[i]) if i < len(values) else "" for i in range(14)]
    padded[0] = _decode_sheets_date(values[0]) if len(values) > 0 else ""
    if not any(cell.strip() for cell in padded):
        return None
    return SheetRowRecord(
        row_number=row_number,
        date_str=padded[0],
        age_formula=padded[1],
        last_name=padded[2],
        first_name=padded[3],
        patient_number=padded[4],
        # index 5 = G (unused)
        lenses=padded[6],       # index 6 = H
        received=padded[7],     # index 7 = I
        in_optical=padded[8],   # index 8 = J
        ship_status=padded[9],  # index 9 = K
        complete=padded[10],    # index 10 = L
        # index 11 = M, 12 = N
        instructions=padded[13],  # index 13 = O
    )


class JsonFileSheetClient:
    """Local JSON-backed SJ Trials sheet implementation for offline end-to-end verification."""

    def __init__(self, path: str | Path, *, start_row_if_empty: int = 252) -> None:
        self.path = Path(path)
        self._start_row_if_empty = start_row_if_empty
        self._rows: dict[int, SheetRowRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        for item in raw:
            rec = SheetRowRecord(
                row_number=int(item["row_number"]),
                date_str=str(item.get("date_str", "")),
                age_formula=str(item.get("age_formula", "")),
                last_name=str(item.get("last_name", "")),
                first_name=str(item.get("first_name", "")),
                patient_number=str(item.get("patient_number", "")),
                lenses=str(item.get("lenses", "")),
                received=str(item.get("received", "")),
                in_optical=str(item.get("in_optical", "")),
                ship_status=str(item.get("ship_status", "")),
                complete=str(item.get("complete", "")),
                instructions=str(item.get("instructions", "")),
            )
            self._rows[rec.row_number] = rec

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {
                "row_number": r.row_number,
                "date_str": r.date_str,
                "age_formula": r.age_formula,
                "last_name": r.last_name,
                "first_name": r.first_name,
                "patient_number": r.patient_number,
                "lenses": r.lenses,
                "received": r.received,
                "in_optical": r.in_optical,
                "ship_status": r.ship_status,
                "complete": r.complete,
                "instructions": r.instructions,
            }
            for r in self.read_all_rows()
        ]
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def read_all_rows(self) -> list[SheetRowRecord]:
        return [self._rows[k] for k in sorted(self._rows)]

    def find_next_blank_row(self) -> int:
        if not self._rows:
            return self._start_row_if_empty
        return max(self._rows) + 1

    def write_row(self, row: SheetRowRecord) -> None:
        validate_sheet_row_policy(row)
        self._rows[row.row_number] = row
        self._save()

    def clear_row(self, row_number: int) -> None:
        self._rows.pop(row_number, None)
        self._save()

    def read_row(self, row_number: int) -> SheetRowRecord | None:
        return self._rows.get(row_number)


class GoogleSheetsApiClient:
    """Google Sheets API client for the SJ Trials sheet (§2.5 & §4.2).

    Writes ONLY columns B, C, D, E, F, H, and O. Never touches I, J, K, L, or P–T.
    """

    def __init__(
        self,
        *,
        spreadsheet_id: str = SJ_TRIALS_SPREADSHEET_ID,
        credentials_path: str | Path | None = None,
        worksheet_name: str | None = None,
        worksheet: Any | None = None,
    ) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.credentials_path = Path(credentials_path) if credentials_path else None
        self.worksheet_name = worksheet_name
        self._worksheet = worksheet

    def _get_worksheet(self) -> Any:
        if self._worksheet is not None:
            return self._worksheet

        try:
            import gspread
            from google.oauth2.service_account import Credentials
        except ImportError as exc:
            raise RuntimeError(
                "Google Sheets support requires 'gspread' and 'google-auth'. "
                "Install them with: pip install gspread google-auth"
            ) from exc

        cred_file: Path | None = self.credentials_path
        if cred_file is None:
            env_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
            if env_path:
                cred_file = Path(env_path)
        if cred_file is None or not cred_file.exists():
            raise RuntimeError(
                "Google Sheets credentials JSON not found. Pass --sheet-credentials <path> "
                "or set GOOGLE_APPLICATION_CREDENTIALS."
            )

        creds = Credentials.from_service_account_file(str(cred_file), scopes=list(_SHEETS_SCOPES))
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(self.spreadsheet_id)
        self._worksheet = sh.worksheet(self.worksheet_name) if self.worksheet_name else sh.sheet1
        return self._worksheet

    def read_all_rows(self) -> list[SheetRowRecord]:
        ws = self._get_worksheet()
        raw_rows = ws.get("B1:O", value_render_option="FORMULA")
        records: list[SheetRowRecord] = []
        for row_num, vals in enumerate(raw_rows, start=1):
            if row_num == 1:
                continue  # header row
            rec = _row_values_to_record(row_num, vals)
            if rec is not None:
                records.append(rec)
        return records

    def find_next_blank_row(self) -> int:
        ws = self._get_worksheet()
        raw_rows = ws.get("B1:O", value_render_option="FORMULA")
        return _find_next_blank_row_from_grid(raw_rows)

    def write_row(self, row: SheetRowRecord) -> None:
        validate_sheet_row_policy(row)
        ws = self._get_worksheet()
        r = row.row_number
        ws.batch_update(
            [
                {"range": f"B{r}", "values": [[row.date_str]]},
                {"range": f"C{r}", "values": [[row.age_formula]]},
                {"range": f"D{r}", "values": [[row.last_name]]},
                {"range": f"E{r}", "values": [[row.first_name]]},
                {"range": f"F{r}", "values": [[row.patient_number]]},
                {"range": f"H{r}", "values": [[row.lenses]]},
                {"range": f"O{r}", "values": [[row.instructions]]},
            ],
            value_input_option="USER_ENTERED",
        )

    def clear_row(self, row_number: int) -> None:
        ws = self._get_worksheet()
        r = row_number
        ws.batch_clear([f"B{r}:F{r}", f"H{r}", f"O{r}"])

    def read_row(self, row_number: int) -> SheetRowRecord | None:
        ws = self._get_worksheet()
        raw_rows = ws.get(f"B{row_number}:O{row_number}", value_render_option="FORMULA")
        if not raw_rows:
            return None
        return _row_values_to_record(row_number, raw_rows[0])


class GSheetsCliClient:
    """SJ Trials sheet client powered by Antigravity's authenticated `gsheets` CLI (§2.5 & §4.2).

    Writes ONLY columns B, C, D, E, F, H, and O via `gsheets mutate batch`.
    Never touches I, J, K, L, or P–T.
    """

    def __init__(
        self,
        *,
        spreadsheet_id: str = SJ_TRIALS_SPREADSHEET_ID,
        sheet_name: str = "Sheet1",
        gsheets_bin: str = "gsheets",
        command_runner: Callable[[list[str]], str] | None = None,
    ) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.sheet_name = sheet_name.strip() or "Sheet1"
        self.gsheets_bin = gsheets_bin
        self._command_runner = command_runner

    def _range(self, a1: str) -> str:
        if any(ch.isspace() for ch in self.sheet_name):
            escaped = self.sheet_name.replace("'", "''")
            return f"'{escaped}'!{a1}"
        return f"{self.sheet_name}!{a1}"

    def _resolve_bin(self) -> str:
        found = shutil.which(self.gsheets_bin)
        if found:
            return found
        fallback = Path.home() / ".gemini" / "antigravity" / "bin" / self.gsheets_bin
        if fallback.exists():
            return str(fallback)
        return self.gsheets_bin

    def _run_cli(self, args: list[str]) -> str:
        if self._command_runner is not None:
            return self._command_runner(args)
        bin_path = self._resolve_bin()
        try:
            proc = subprocess.run(
                [bin_path, *args],
                check=True,
                capture_output=True,
                text=True,
            )
            return proc.stdout
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Could not find '{self.gsheets_bin}' CLI. Ensure the gsheets plugin is installed."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            detail = stderr or stdout or str(exc)
            raise RuntimeError(f"gsheets command failed ({' '.join(args)}): {detail}") from exc

    def _read_range_formula(self, a1: str) -> list[list[Any]]:
        out = self._run_cli(
            [
                "readonly",
                "read",
                self.spreadsheet_id,
                self._range(a1),
                "--value-render-option",
                "FORMULA",
                "--json",
            ]
        ).strip()
        if not out or out == "null":
            return []
        parsed = json.loads(out)
        if parsed is None:
            return []
        return parsed

    def _run_batch_ops(self, ops: list[dict[str, Any]]) -> None:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", encoding="utf-8", delete=False
        ) as tf:
            json.dump(ops, tf)
            tmp_path = Path(tf.name)
        try:
            self._run_cli(["mutate", "batch", self.spreadsheet_id, "-f", str(tmp_path)])
        finally:
            tmp_path.unlink(missing_ok=True)

    def read_all_rows(self) -> list[SheetRowRecord]:
        raw_rows = self._read_range_formula("B1:O")
        records: list[SheetRowRecord] = []
        for row_num, vals in enumerate(raw_rows, start=1):
            if row_num == 1:
                continue  # header row
            rec = _row_values_to_record(row_num, vals)
            if rec is not None:
                records.append(rec)
        return records

    def find_next_blank_row(self) -> int:
        raw_rows = self._read_range_formula("B1:O")
        return _find_next_blank_row_from_grid(raw_rows)

    def write_row(self, row: SheetRowRecord) -> None:
        validate_sheet_row_policy(row)
        r = row.row_number
        ops = [
            {"op": "write", "range": self._range(f"B{r}"), "data": [[row.date_str]]},
            {"op": "write", "range": self._range(f"C{r}"), "data": [[row.age_formula]]},
            {"op": "write", "range": self._range(f"D{r}"), "data": [[row.last_name]]},
            {"op": "write", "range": self._range(f"E{r}"), "data": [[row.first_name]]},
            {"op": "write", "range": self._range(f"F{r}"), "data": [[row.patient_number]]},
            {"op": "write", "range": self._range(f"H{r}"), "data": [[row.lenses]]},
            {"op": "write", "range": self._range(f"O{r}"), "data": [[row.instructions]]},
        ]
        self._run_batch_ops(ops)

    def clear_row(self, row_number: int) -> None:
        r = row_number
        ops = [
            {"op": "clear", "range": self._range(f"B{r}:F{r}")},
            {"op": "clear", "range": self._range(f"H{r}")},
            {"op": "clear", "range": self._range(f"O{r}")},
        ]
        self._run_batch_ops(ops)

    def read_row(self, row_number: int) -> SheetRowRecord | None:
        raw_rows = self._read_range_formula(f"B{row_number}:O{row_number}")
        if not raw_rows:
            return None
        return _row_values_to_record(row_number, raw_rows[0])
