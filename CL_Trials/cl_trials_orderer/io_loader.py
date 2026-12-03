"""Load TrialOrderRequest batches from JSON/CSV and write §4.1 JSON results."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
from typing import Any

from .models import TrialOrderLineInput, TrialOrderRequest, TrialOrderResult


class MissingInstructionError(ValueError):
    """Raised when an order lacks an explicit instruction source from David (§0)."""


def _parse_optional_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return float(s)


def _parse_optional_int(val: Any) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return int(s)


def _parse_order_date(val: Any) -> date | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    return date.fromisoformat(s)


def _line_from_dict(item: dict[str, Any]) -> TrialOrderLineInput:
    axes_raw = item.get("axes")
    axes: list[int] | None = None
    if isinstance(axes_raw, list) and axes_raw:
        axes = [int(a) for a in axes_raw]

    return TrialOrderLineInput(
        product_rx=str(item["product_rx"]).strip(),
        eye=str(item["eye"]).strip().upper(),
        sph=float(item["sph"]),
        cyl=_parse_optional_float(item.get("cyl")),
        axis=_parse_optional_int(item.get("axis")),
        axes=axes,
        add=str(item["add"]).strip() if item.get("add") else None,
        bc=float(item["bc"]),
        dia=float(item["dia"]),
        quantity_lenses=_parse_optional_int(item.get("quantity_lenses")),
        quantity_unit_ambiguous=bool(item.get("quantity_unit_ambiguous", False)),
        raw_quantity_text=str(item["raw_quantity_text"]) if item.get("raw_quantity_text") else None,
        confirmed_pack_size=_parse_optional_int(item.get("confirmed_pack_size")),
    )


def load_orders_json(path: str | Path) -> list[TrialOrderRequest]:
    """Load one or more TrialOrderRequest entries from a JSON file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("Orders JSON must be an object or array of order objects.")

    requests: list[TrialOrderRequest] = []
    for item in items:
        source = str(item.get("instruction_source") or "").strip()
        if not source:
            raise MissingInstructionError(
                "Every trial order requires an explicit instruction_source from David (§0)."
            )
        order_type = str(item.get("order_type") or "").strip().lower()
        if order_type not in {"patient", "stock"}:
            raise ValueError(f"Unsupported order_type '{order_type}': must be 'patient' or 'stock'")

        lines = [_line_from_dict(ln) for ln in item.get("lines", [])]
        if not lines:
            raise ValueError("Trial order must contain at least one lens line.")

        requests.append(
            TrialOrderRequest(
                order_type=order_type,
                instruction_source=source,
                instruction_text=str(item.get("instruction_text") or "").strip(),
                patient_first_name=item.get("patient_first_name"),
                patient_last_name=item.get("patient_last_name"),
                patient_number=str(item["patient_number"]).strip()
                if item.get("patient_number") is not None
                else None,
                quantity_pairs=_parse_optional_int(item.get("quantity_pairs")),
                instructions=str(item.get("instructions") or "").strip(),
                order_date=_parse_order_date(item.get("order_date")),
                quantity_ambiguous=bool(item.get("quantity_ambiguous", False)),
                lines=lines,
            )
        )
    return requests


def load_stock_order_csv(
    path: str | Path,
    *,
    instruction_source: str,
    instruction_text: str = "",
) -> TrialOrderRequest:
    """Load a stock trial order table from CSV (§1.1)."""
    if not instruction_source or not instruction_source.strip():
        raise MissingInstructionError(
            "Stock order CSV requires an explicit --instruction-source from David (§0)."
        )

    lines: list[TrialOrderLineInput] = []
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not any((v or "").strip() for v in row.values()):
                continue
            lines.append(_line_from_dict(row))

    if not lines:
        raise ValueError(f"No order lines found in {path}")

    return TrialOrderRequest(
        order_type="stock",
        instruction_source=instruction_source.strip(),
        instruction_text=instruction_text.strip(),
        lines=lines,
    )


def write_results_json(results: list[TrialOrderResult], path: str | Path) -> None:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps([r.to_dict() for r in results], indent=2) + "\n",
        encoding="utf-8",
    )
