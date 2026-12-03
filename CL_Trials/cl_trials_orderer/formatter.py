"""Formatters for SJ Trials sheet cells (§4.2) and David's confirmation messages (§4.3)."""

from __future__ import annotations

from collections import Counter
from datetime import date

from .models import (
    LunaOrderLineResult,
    SheetRowRecord,
    TrialOrderRequest,
    TrialOrderResult,
    format_bc,
    format_dia,
    format_power_string,
)


def format_sheet_date(order_date: date) -> str:
    """Format order date as M/D/YY with no leading zeros (e.g. 11/17/26, 12/1/26)."""
    return f"{order_date.month}/{order_date.day}/{order_date.strftime('%y')}"


def format_message_date(order_date: date) -> str:
    """Format short month + day without leading zero (e.g. Nov 17, Dec 1)."""
    return f"{order_date.strftime('%b')} {order_date.day}"


def format_sheet_lenses_cell(lines: list[LunaOrderLineResult]) -> str:
    """Format column H (Lenses) per §4.2.

    Brand on its own line, then one line per eye:
      Biofinity Toric
      OD -4.00-1.25x180
      OS -3.50-1.25x170
    Only includes lines that were actually ordered (ordered / low_stock).
    """
    ordered = [ln for ln in lines if ln.status in {"ordered", "low_stock"}]
    if not ordered:
        return ""

    blocks: list[str] = []
    current_brand: str | None = None
    for ln in ordered:
        brand = ln.product_rx.strip()
        if brand != current_brand:
            blocks.append(brand)
            current_brand = brand
        power = format_power_string(ln.sph, ln.cyl, ln.axis)
        suffix = f" {ln.add}" if ln.add else ""
        blocks.append(f"{ln.eye} {power}{suffix}")
    return "\n".join(blocks)


def build_sheet_row_record(
    *,
    row_number: int,
    order_date: date,
    request: TrialOrderRequest,
    lines: list[LunaOrderLineResult],
) -> SheetRowRecord:
    """Build the exact SJ Trials sheet row per §4.2.

    Guarantees columns I (Received?), J (In Optical), K (Ship status), and L (Complete?)
    are ALWAYS left blank.
    """
    return SheetRowRecord(
        row_number=row_number,
        date_str=format_sheet_date(order_date),
        age_formula=f"=today()-B{row_number}",
        last_name=(request.patient_last_name or "").strip(),
        first_name=(request.patient_first_name or "").strip(),
        patient_number=(request.patient_number or "").strip(),
        lenses=format_sheet_lenses_cell(lines),
        received="",
        in_optical="",
        ship_status="",
        complete="",
        instructions=(request.instructions or "").strip(),
    )


def _format_failed_lines_section(failed: list[LunaOrderLineResult]) -> str:
    if not failed:
        return ""

    reasons = {ln.note or "not in the Luna catalog, no substitute ordered" for ln in failed}
    if len(reasons) == 1:
        reason_summary = next(iter(reasons))
        header = f"Did not go through ({len(failed)} lines — {reason_summary}):"
    else:
        header = f"Did not go through ({len(failed)} lines — no substitute ordered):"

    bullets: list[str] = []
    for ln in failed:
        power = format_power_string(ln.sph, ln.cyl, ln.axis)
        reason = f" ({ln.note})" if ln.note and len(reasons) > 1 else ""
        bullets.append(f"- {ln.product_rx} {ln.eye} {power}{reason}")
    return "\n".join([header, *bullets])


def format_confirmation_message(
    result: TrialOrderResult,
    *,
    order_date: date,
    instructions: str = "",
    quantity_pairs: int | None = None,
) -> str:
    """Format the confirmation message to David per §4.3.

    Normal sentence case (no all caps; abbreviations PV, UPS, OD, OS, BC, DIA stay capitalized).
    """
    date_label = format_message_date(order_date)
    ordered = [ln for ln in result.lines if ln.status in {"ordered", "low_stock"}]
    failed = [ln for ln in result.lines if ln.status not in {"ordered", "low_stock"}]

    if not result.confirmation:
        parts = [
            f"Trial order needs review ({date_label}) — no confirmation number returned."
        ]
        if result.flags:
            parts.append(f"Flags: {', '.join(result.flags)}.")
        if failed:
            parts.append(_format_failed_lines_section(failed))
        return "\n\n".join(parts)

    shipping_lower = result.shipping.strip().lower()
    header = (
        f"Trial order placed — confirmation {result.confirmation}, {date_label}, "
        f"{shipping_lower} shipping to store {result.store}. No payment approval came up."
    )

    sections: list[str] = [header]

    if result.order_type == "patient":
        if quantity_pairs is not None:
            pair_word = "pair" if quantity_pairs == 1 else "pairs"
            qty_header = f"Ordered {quantity_pairs} {pair_word} ({result.lenses_total} lenses total):"
        else:
            qty_header = f"Ordered {len(ordered)} line(s) ({result.lenses_total} lenses total):"

        line_bullets: list[str] = [qty_header]
        for ln in ordered:
            power = format_power_string(ln.sph, ln.cyl, ln.axis)
            luna_label = f" ({ln.product_luna})" if ln.product_luna and ln.product_luna != ln.product_rx else ""
            if ln.status == "low_stock":
                stock_note = "flagged Low Stock at ordering, ships when available, does not delay the rest."
            elif ln.backorder_expected_date:
                stock_note = f"backordered, expected on {ln.backorder_expected_date}."
            else:
                stock_note = "in stock."
            line_bullets.append(
                f"- {ln.eye}: {ln.product_rx}{luna_label}, {power}, "
                f"BC {format_bc(ln.bc)}, DIA {format_dia(ln.dia)}, qty {ln.quantity_lenses}, "
                f"Comments {ln.comments} — {stock_note}"
            )
        sections.append("\n".join(line_bullets))

        if failed:
            sections.append(_format_failed_lines_section(failed))

        if result.sheet_row_added and result.sheet_row is not None:
            inst_suffix = f" Instructions: {instructions.strip()}." if instructions.strip() else ""
            sections.append(f"Recorded on the SJ Trials sheet, row {result.sheet_row}.{inst_suffix}")
        else:
            sections.append("Not yet recorded on the SJ Trials sheet.")
    else:
        total_requested = len(result.lines)
        brand_counts = Counter(ln.product_rx for ln in ordered)
        breakdown = ", ".join(f"{cnt} {brand}" for brand, cnt in brand_counts.items())
        summary = (
            f"{len(ordered)} of {total_requested} lines went through, "
            f"{result.lenses_total} lenses total"
        )
        if breakdown:
            summary += f": {breakdown}"
        summary += ". Comments blank (stock)."
        sections.append(summary)

        low_stock_lines = [ln for ln in ordered if ln.status == "low_stock"]
        if low_stock_lines:
            sections.append(
                f"Low stock at ordering ({len(low_stock_lines)} line(s) — ships when available, does not delay the rest)."
            )

        backordered = [ln for ln in ordered if ln.backorder_expected_date]
        if backordered:
            bo_notes = "; ".join(
                f"{ln.product_rx} {ln.eye} {format_power_string(ln.sph, ln.cyl, ln.axis)} expected {ln.backorder_expected_date}"
                for ln in backordered
            )
            sections.append(f"Backordered: {bo_notes}.")

        if failed:
            sections.append(_format_failed_lines_section(failed))

    return "\n\n".join(sections)
