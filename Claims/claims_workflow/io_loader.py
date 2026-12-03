"""Input loaders and normalizers for RevolutionEHR CSVs, filing extracts, and ignore-list.json."""

from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .models import FilingExtractRow, IgnoreEntry, RevInvoice

_EXAM_CODES = ("92004", "92014")

_MONTH_ABBR = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def parse_name_parts(name: str) -> tuple[str, str]:
    """Return lowercase (first, last) tokens from 'Last, First' or 'First Last'."""
    cleaned = normalize_whitespace(name).replace(".", "")
    if not cleaned:
        return ("", "")
    if "," in cleaned:
        last_part, first_part = [p.strip() for p in cleaned.split(",", 1)]
        first_tokens = first_part.split()
        last_tokens = last_part.split()
        first = first_tokens[0].lower() if first_tokens else ""
        last = " ".join(last_tokens).lower()
        return (first, last)
    tokens = cleaned.split()
    if len(tokens) == 1:
        return ("", tokens[0].lower())
    return (tokens[0].lower(), " ".join(tokens[1:]).lower())


def names_match(name_a: str, name_b: str) -> bool:
    """Match patient names across 'Last, First', 'First Last', and case/punctuation variants."""
    norm_a = normalize_whitespace(name_a).lower()
    norm_b = normalize_whitespace(name_b).lower()
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    first_a, last_a = parse_name_parts(name_a)
    first_b, last_b = parse_name_parts(name_b)
    if first_a and first_b:
        return first_a == first_b and last_a == last_b
    # Single-token name (e.g., last name only) matches only if last names match
    return bool(last_a and last_b and last_a == last_b)


def parse_flexible_date(raw: str | date | None, *, default_year: int | None = None) -> date | None:
    """Parse ISO, US slash, or 'Nov 20' style dates."""
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    text = normalize_whitespace(str(raw))
    if not text:
        return None

    for fmt in (
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%m-%d-%Y",
        "%b %d, %Y",
        "%B %d, %Y",
        "%b %d %Y",
        "%B %d %Y",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass

    m = re.match(r"^([A-Za-z]+)\s+(\d{1,2})$", text)
    if m:
        month = _MONTH_ABBR.get(m.group(1).lower())
        if month:
            yr = default_year or date.today().year
            return date(yr, month, int(m.group(2)))
    return None


def parse_currency(raw: str | int | float | Decimal | None) -> Decimal:
    """Parse '$35.00', '-$55.00', '($55.00)', or '35' into Decimal."""
    if raw is None:
        return Decimal("0.00")
    if isinstance(raw, Decimal):
        return raw.quantize(Decimal("0.01"))
    text = normalize_whitespace(str(raw))
    if not text:
        return Decimal("0.00")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    if text.startswith("-"):
        negative = True
        text = text[1:].strip()
    cleaned = re.sub(r"[$,\s]", "", text)
    if not cleaned:
        return Decimal("0.00")
    try:
        val = Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid currency value: {raw!r}") from exc
    return -val if negative else val


def _extract_codes(codes_raw: str) -> tuple[str, list[str]]:
    """Split CPT/procedure codes into primary exam_code (92004/92014) and other_codes."""
    if not codes_raw:
        return ("", [])
    tokens = [t.strip().upper() for t in re.split(r"[,;\s/|]+", codes_raw) if t.strip()]
    exam_code = ""
    other: list[str] = []
    for tok in tokens:
        if tok in _EXAM_CODES and not exam_code:
            exam_code = tok
        elif tok not in _EXAM_CODES:
            other.append(tok)
    return (exam_code, other)


def _lookup_col(row: dict[str, str], aliases: tuple[str, ...]) -> str:
    lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k is not None}
    for alias in aliases:
        if alias in lowered and lowered[alias] != "":
            return lowered[alias]
    return ""


def load_rev_csv(path: str | Path, *, default_year: int | None = None) -> list[RevInvoice]:
    """Load RevolutionEHR Accounting > Invoices CSV export, sorted oldest first (§1.3, §2.1)."""
    csv_path = Path(path)
    invoices: list[RevInvoice] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            inv_num = _lookup_col(
                row,
                ("invoice #", "invoice number", "invoice", "invoice_number", "inv #", "id"),
            )
            patient = _lookup_col(row, ("patient", "patient name", "patient_name", "name"))
            dos_raw = _lookup_col(row, ("dos", "date of service", "service date", "date"))
            dos = parse_flexible_date(dos_raw, default_year=default_year)
            if not patient or dos is None:
                continue

            status = _lookup_col(row, ("status", "invoice status")) or "Pending"
            active_raw = _lookup_col(row, ("active", "is active", "is_active"))
            active = active_raw.lower() not in ("false", "0", "no", "inactive", "void", "voided")

            payer = _lookup_col(row, ("payer", "insurance", "plan", "carrier", "insurance plan"))
            codes_raw = _lookup_col(
                row,
                ("cpt", "codes", "procedure codes", "exam code", "exam_code", "service codes"),
            )
            exam_code, other_codes = _extract_codes(codes_raw)
            explicit_exam = _lookup_col(row, ("exam", "exam_code"))
            if explicit_exam in _EXAM_CODES and not exam_code:
                exam_code = explicit_exam

            balance_due = parse_currency(
                _lookup_col(row, ("balance", "balance due", "balance_due", "amount due"))
            )
            write_off = parse_currency(
                _lookup_col(row, ("write-off", "write off", "write_off", "adjustment", "adj"))
            )
            total_charge = parse_currency(
                _lookup_col(row, ("total", "charges", "total charge", "total_charge", "fee"))
            )
            gender = _lookup_col(row, ("gender", "sex"))
            subscriber = _lookup_col(row, ("subscriber", "subscriber name", "insured"))
            sec_raw = _lookup_col(row, ("secondary", "secondary insurance", "has_secondary"))
            has_secondary = sec_raw.lower() in ("yes", "true", "1", "y") or (
                bool(sec_raw) and sec_raw.lower() not in ("no", "false", "0", "n", "none")
            )

            invoices.append(
                RevInvoice(
                    invoice_number=inv_num,
                    patient_name=normalize_whitespace(patient),
                    dos=dos,
                    status=normalize_whitespace(status),
                    active=active,
                    payer=normalize_whitespace(payer),
                    exam_code=exam_code,
                    other_codes=other_codes,
                    balance_due=balance_due,
                    write_off=write_off,
                    total_charge=total_charge,
                    gender=normalize_whitespace(gender),
                    subscriber_name=normalize_whitespace(subscriber),
                    has_secondary_insurance=has_secondary,
                    raw=dict(row),
                )
            )

    invoices.sort(key=lambda inv: (inv.dos, inv.invoice_number))
    return invoices


def load_filing_extract(
    path: str | Path, *, default_year: int | None = None
) -> list[FilingExtractRow]:
    """Load slim filing extract from markdown (pipe table or key/value blocks) or JSON (§1.9)."""
    extract_path = Path(path)
    text = extract_path.read_text(encoding="utf-8")

    if extract_path.suffix.lower() == ".json":
        payload = json.loads(text)
        raw_rows = payload.get("patients", payload) if isinstance(payload, dict) else payload
        return [_extract_row_from_dict(r, default_year=default_year) for r in raw_rows]

    # Parse markdown pipe tables if present
    rows: list[FilingExtractRow] = []
    table_lines = [line.strip() for line in text.splitlines() if line.strip().startswith("|")]
    if len(table_lines) >= 3:
        headers = [h.strip().lower() for h in table_lines[0].strip("|").split("|")]
        for line in table_lines[2:]:
            if set(line.replace("|", "").replace("-", "").replace(":", "").strip()) == set():
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) != len(headers):
                continue
            row_dict = dict(zip(headers, cells))
            parsed = _extract_row_from_dict(row_dict, default_year=default_year)
            if parsed.patient_name:
                rows.append(parsed)
        if rows:
            return rows

    # Fallback: parse markdown bullet/section blocks (`Patient: ...`, `DOS: ...`, etc.)
    current: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("## ") or line.startswith("### "):
            if current.get("patient"):
                rows.append(_extract_row_from_dict(current, default_year=default_year))
                current = {}
            header_name = line.lstrip("#").strip()
            if header_name:
                current["patient"] = header_name
            continue
        m = re.match(r"^(?:[-*]\s*)?([A-Za-z0-9 _/#-]+?):\s*(.+)$", line)
        if m:
            key = m.group(1).strip().lower()
            val = m.group(2).strip()
            if key in ("patient", "name", "patient name") and current.get("patient"):
                rows.append(_extract_row_from_dict(current, default_year=default_year))
                current = {}
            current[key] = val
    if current.get("patient"):
        rows.append(_extract_row_from_dict(current, default_year=default_year))
    return rows


def _extract_row_from_dict(
    data: dict[str, Any], *, default_year: int | None = None
) -> FilingExtractRow:
    lowered = {str(k).strip().lower(): str(v).strip() for k, v in data.items() if v is not None}

    def pick(*keys: str) -> str:
        for k in keys:
            if k in lowered and lowered[k]:
                return lowered[k]
        return ""

    dos = parse_flexible_date(pick("dos", "date of service", "service date"), default_year=default_year)
    dob = parse_flexible_date(pick("dob", "date of birth", "birth date"), default_year=default_year)
    dob_src = pick("dob_source", "dob source") or ("vcp" if dob is not None else "")

    copay_raw = pick("exam_copay", "exam copay", "copay")
    allow_raw = pick("exam_allowance", "exam allowance", "allowance")
    eligible_raw = pick("vcp_eligible", "eligible", "eligibility")
    vcp_eligible: bool | None = True
    if eligible_raw:
        vcp_eligible = eligible_raw.lower() not in ("false", "no", "0", "ineligible", "not eligible", "not found")

    unclear_raw = pick("benefits_unclear", "unclear")
    benefits_unclear = unclear_raw.lower() in ("true", "yes", "1")

    sub_name = pick("subscriber", "subscriber_name", "subscriber name")
    dep_raw = pick("is_dependent", "dependent", "relation")
    is_dependent = dep_raw.lower() in ("true", "yes", "1", "dependent") or bool(sub_name)

    return FilingExtractRow(
        patient_name=normalize_whitespace(pick("patient", "patient_name", "patient name", "name")),
        dos=dos or date.today(),
        plan_name=normalize_whitespace(pick("plan", "plan_name", "plan name")),
        plan_id=normalize_whitespace(pick("plan_id", "plan id", "group", "group_id", "group id")),
        carrier=normalize_whitespace(pick("carrier", "insurer")),
        member_id=normalize_whitespace(pick("member_id", "member id", "id")),
        auth=normalize_whitespace(pick("auth", "auth #", "authorization")),
        dob=dob,
        dob_source=dob_src.lower(),
        exam_copay=parse_currency(copay_raw) if copay_raw else None,
        exam_allowance=parse_currency(allow_raw) if allow_raw else None,
        subscriber_name=normalize_whitespace(sub_name),
        is_dependent=is_dependent,
        tab_member_id=normalize_whitespace(pick("tab_member_id", "tab member id")),
        vcp_eligible=vcp_eligible,
        benefits_unclear=benefits_unclear,
    )


def load_ignore_list(path: str | Path) -> list[IgnoreEntry]:
    """Load private ignore-list.json (§3.1). Missing file yields []."""
    ignore_path = Path(path)
    if not ignore_path.exists():
        return []
    raw = json.loads(ignore_path.read_text(encoding="utf-8"))
    items = raw.get("entries", []) if isinstance(raw, dict) else raw
    entries: list[IgnoreEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entries.append(
            IgnoreEntry(
                patient=normalize_whitespace(str(item.get("patient", ""))),
                dos=normalize_whitespace(str(item.get("dos", ""))),
                rev_invoice=normalize_whitespace(str(item.get("rev_invoice", ""))),
                reason=normalize_whitespace(str(item.get("reason", ""))),
                date=normalize_whitespace(str(item.get("date", ""))),
                category=normalize_whitespace(str(item.get("category", ""))),
                notes=normalize_whitespace(str(item.get("notes", ""))),
            )
        )
    return entries


def discover_input_files(inputs_dir: str | Path) -> dict[str, Path | None]:
    """Auto-discover newest Pending CSV, Authorized CSV, and filing-extract-*.md in inputs_dir."""
    root = Path(inputs_dir)
    result: dict[str, Path | None] = {
        "pending_csv": None,
        "authorized_csv": None,
        "extract": None,
    }
    if not root.exists():
        return result

    csv_files = sorted(root.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    for csv_path in csv_files:
        lower = csv_path.name.lower()
        if "authorized" in lower and result["authorized_csv"] is None:
            result["authorized_csv"] = csv_path
        elif ("pending" in lower or result["pending_csv"] is None) and "authorized" not in lower:
            if result["pending_csv"] is None:
                result["pending_csv"] = csv_path

    extracts = sorted(
        list(root.glob("filing-extract-*.md")) + list(root.glob("filing-extract-*.json")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if extracts:
        result["extract"] = extracts[0]
    return result
