"""Data models and formatting helpers for Contact Lens Trial Ordering (§2 & §4)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any


def format_diopter(value: float) -> str:
    """Format sphere/cylinder as signed 2-decimal string (e.g. -8.00, +4.75, -0.75)."""
    sign = "+" if value > 0 else "-" if value < 0 else "+"
    return f"{sign}{abs(value):.2f}"


def format_bc(value: float) -> str:
    """Format base curve to 2 decimals (e.g. 8.70)."""
    return f"{value:.2f}"


def format_dia(value: float) -> str:
    """Format diameter to 1 decimal (e.g. 14.5)."""
    return f"{value:.1f}"


def format_axis_3digit(axis: int) -> str:
    """Format axis as zero-padded 3-digit integer for sheet/notes (e.g. 020, 170, 180)."""
    return f"{int(axis):03d}"


def format_axis_portal(axis: int, *, zero_padded: bool = False) -> str:
    """Format axis for Luna portal entry (§2.1 [TO CONFIRM] 20 vs 020)."""
    return format_axis_3digit(axis) if zero_padded else str(int(axis))


def format_patient_comments(last_name: str, first_name: str) -> str:
    """Patient trial Comments format (§2.4): <last 2>,<first 2>, lowercase, no spaces."""
    last_clean = "".join(ch for ch in last_name.strip().lower() if ch.isalpha())
    first_clean = "".join(ch for ch in first_name.strip().lower() if ch.isalpha())
    return f"{last_clean[:2]},{first_clean[:2]}"


def format_power_string(sph: float, cyl: float | None, axis: int | None) -> str:
    """Format power string for sheet & messages: -4.00-1.25x180 or -4.00."""
    base = format_diopter(sph)
    if cyl is not None and axis is not None:
        return f"{base}{format_diopter(cyl)}x{format_axis_3digit(axis)}"
    return base


@dataclass(slots=True)
class TrialOrderLineInput:
    """Single requested lens line (before or after multi-axis expansion)."""

    product_rx: str
    eye: str  # "OD" or "OS"
    sph: float
    bc: float
    dia: float
    cyl: float | None = None
    axis: int | None = None
    axes: list[int] | None = None  # e.g. [20, 30] for "OD -6.00-1.75x020 (and x030)" (§2.2, §3.10)
    add: str | None = None
    quantity_lenses: int | None = None
    quantity_unit_ambiguous: bool = False  # triggers §3.15 pause
    raw_quantity_text: str | None = None
    confirmed_pack_size: int | None = None  # explicit operator override for non-1p packs (e.g. 5 for MyDay 5pk)


@dataclass(slots=True)
class TrialOrderRequest:
    """Order request originating from David's explicit instruction (§0 & §1.1)."""

    order_type: str  # "patient" or "stock"
    instruction_source: str  # REQUIRED: e.g. "Order CL trials chat 2026-12-01 09:00"
    lines: list[TrialOrderLineInput]
    instruction_text: str = ""
    patient_first_name: str | None = None
    patient_last_name: str | None = None
    patient_number: str | None = None
    quantity_pairs: int | None = None  # Patient trials: pairs -> quantity_lenses per eye (§2.2)
    instructions: str = ""  # Verbatim for SJ Trials sheet column O (§4.2)
    order_date: date | None = None
    quantity_ambiguous: bool = False  # triggers §3.15 pause

    @property
    def patient_display_name(self) -> str | None:
        if self.order_type != "patient":
            return None
        if not self.patient_last_name or not self.patient_first_name:
            return None
        return f"{self.patient_last_name.strip()}, {self.patient_first_name.strip()}"

    @property
    def comments_value(self) -> str:
        """Per-line Comments value (§2.4): '<last 2>,<first 2>' for patient, '' for stock."""
        if self.order_type == "patient" and self.patient_last_name and self.patient_first_name:
            return format_patient_comments(self.patient_last_name, self.patient_first_name)
        return ""


@dataclass(slots=True)
class ExpandedOrderLine:
    """Normalized, single-axis, single-eye order line ready for Luna portal entry."""

    product_rx: str
    product_luna: str | None
    eye: str
    sph: float
    cyl: float | None
    axis: int | None
    add: str | None
    bc: float
    dia: float
    quantity_lenses: int
    comments: str
    catalog_blocked_reason: str | None = None  # Set if known not_in_catalog (GP, Arise, plain Biof)
    confirmed_pack_size: int | None = None

    @property
    def power_summary(self) -> str:
        return format_power_string(self.sph, self.cyl, self.axis)


@dataclass(slots=True)
class LunaOrderLineResult:
    """Outcome of a single line in §4.1 JSON output."""

    product_luna: str | None
    product_rx: str
    eye: str
    sph: float
    cyl: float | None
    axis: int | None
    add: str | None
    bc: float
    dia: float
    quantity_lenses: int
    comments: str
    status: str  # "ordered" | "low_stock" | "not_in_catalog" | "needs_review"
    note: str | None = None
    backorder_expected_date: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_luna": self.product_luna,
            "product_rx": self.product_rx,
            "eye": self.eye,
            "sph": round(self.sph, 2),
            "cyl": round(self.cyl, 2) if self.cyl is not None else None,
            "axis": int(self.axis) if self.axis is not None else None,
            "add": self.add,
            "bc": round(self.bc, 2),
            "dia": round(self.dia, 1),
            "quantity_lenses": int(self.quantity_lenses),
            "comments": self.comments,
            "status": self.status,
            "note": self.note,
        }


@dataclass(slots=True)
class OrderHistoryRecord:
    """Summary of an existing order in Luna Order History (§2.5)."""

    confirmation: str
    status: str  # "open" | "confirmed" | "shipped" | "cancelled"
    comments: str = ""
    product_luna: str = ""
    power_summary: str = ""
    order_date: str = ""
    raw_text: str = ""

    @property
    def is_cancelled(self) -> bool:
        return "cancel" in self.status.strip().lower()

    @property
    def is_open_or_confirmed(self) -> bool:
        s = self.status.strip().lower()
        return not self.is_cancelled and s in {"open", "confirmed", "pending", "processing", "backordered"}


@dataclass(slots=True)
class SheetRowRecord:
    """Representation of a row on the SJ Trials sheet (§2.5 & §4.2)."""

    row_number: int
    date_str: str = ""       # Col B
    age_formula: str = ""    # Col C (=today()-B<row>)
    last_name: str = ""      # Col D
    first_name: str = ""     # Col E
    patient_number: str = "" # Col F
    lenses: str = ""         # Col H
    received: str = ""       # Col I (blank on insert)
    in_optical: str = ""     # Col J (NEVER fill)
    ship_status: str = ""    # Col K (blank on insert)
    complete: str = ""       # Col L (NEVER fill)
    instructions: str = ""   # Col O

    @property
    def is_active(self) -> bool:
        """Per §2.5: active = H Lenses filled, I Received empty, L Complete empty."""
        return (
            bool(self.lenses.strip())
            and not bool(self.received.strip())
            and not bool(self.complete.strip())
        )


@dataclass(slots=True)
class TrialOrderResult:
    """Exact JSON output record per order (§4.1)."""

    order_type: str
    patient: str | None
    patient_number: str | None
    order_date: str
    confirmation: str | None
    store: str
    shipping: str
    lines: list[LunaOrderLineResult]
    lines_ordered: int
    lines_failed: int
    lenses_total: int
    sheet_row: int | None
    sheet_row_added: bool
    status: str  # "completed" | "partial" | "needs_review"
    flags: list[str] = field(default_factory=list)
    confirmation_message: str | None = None
    confirmation_pdf_path: str | None = None
    raw_portal_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "order_type": self.order_type,
            "patient": self.patient,
            "patient_number": self.patient_number,
            "order_date": self.order_date,
            "confirmation": self.confirmation,
            "store": self.store,
            "shipping": self.shipping,
            "lines": [line.to_dict() for line in self.lines],
            "lines_ordered": self.lines_ordered,
            "lines_failed": self.lines_failed,
            "lenses_total": self.lenses_total,
            "sheet_row": self.sheet_row,
            "sheet_row_added": self.sheet_row_added,
            "status": self.status,
            "flags": list(self.flags),
        }
        if self.confirmation_pdf_path:
            payload["confirmation_pdf_path"] = self.confirmation_pdf_path
        if self.raw_portal_text:
            payload["raw_portal_text"] = self.raw_portal_text
        return payload
