"""Luna catalog product naming map, pack-size checks, and line expansion (§2.2 & §2.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import ExpandedOrderLine, TrialOrderLineInput, TrialOrderRequest


@dataclass(frozen=True, slots=True)
class CatalogResolution:
    """Result of resolving an Rx brand name to a Luna catalog listing."""

    product_luna: str | None
    blocked_reason: str | None = None


# Confirmed mappings from §2.3 (normalized lowercase keys -> exact Luna catalog listing)
CONFIRMED_PRODUCT_MAP: dict[str, str] = {
    "biofinity toric": "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
    "biofinity toric (coopervision)": "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
    "coopervision biofinity toric": "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
    "up&up mon perf ast/biof tor 1p (dx)": "up&up Mon Perf Ast/Biof Tor 1p (Dx)",
    "myday": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "myday sphere": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "myday daily disposable": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "myday daily disposable (sphere)": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "myday daily disposable sphere": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "up&up perf": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "up&up perf/myday 5pk (dx) (dx)": "up&up perf/MyDay 5pk (Dx) (Dx)",
    "myday toric": "up&up perf astig/MyDay Trc 5pk (Dx)",
    "myday daily disposable toric": "up&up perf astig/MyDay Trc 5pk (Dx)",
    "myday astigmatism": "up&up perf astig/MyDay Trc 5pk (Dx)",
    "up&up perf astig": "up&up perf astig/MyDay Trc 5pk (Dx)",
    "up&up perf astig/myday trc 5pk (dx)": "up&up perf astig/MyDay Trc 5pk (Dx)",
    "acuvue oasys 1-day with hydraluxe for astigmatism": "Acuvue Oasys 1-Day Astigmatism",
    "acuvue oasys 1-day astigmatism": "Acuvue Oasys 1-Day Astigmatism",
    "acuvue oasys 1-day for astigmatism": "Acuvue Oasys 1-Day Astigmatism",
}

# Products confirmed NOT in the Luna catalog (§2.3 & §3.3) — never substitute
_NOT_IN_CATALOG_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\bplain\s+biofinity\s+toric\b", re.IGNORECASE),
        "plain Biofinity Toric is not in the Luna catalog, no substitute ordered",
    ),
    (
        re.compile(r"\b(gp|rgp|gas\s+permeable)\b", re.IGNORECASE),
        "GP lenses are not in the Luna catalog, no substitute ordered",
    ),
    (
        re.compile(r"\barise(\s+ortho-?k)?\b", re.IGNORECASE),
        "Arise ortho-k is not in the Luna catalog, no substitute ordered",
    ),
]

_PACK_SIZE_RE = re.compile(r"\b(\d+)\s*(?:p|pk|pack)\b", re.IGNORECASE)
_MULTIFOCAL_VARIANT_RE = re.compile(r"\b(MF\s*D|MF\s*N|XR|multifocal)\b", re.IGNORECASE)


def resolve_luna_product(product_rx: str) -> CatalogResolution:
    """Resolve an Rx/common brand name to its confirmed Luna catalog listing (§2.3)."""
    cleaned = " ".join(product_rx.strip().split())
    if not cleaned:
        return CatalogResolution(
            product_luna=None,
            blocked_reason="missing product name",
        )

    for pattern, reason in _NOT_IN_CATALOG_PATTERNS:
        if pattern.search(cleaned):
            return CatalogResolution(product_luna=None, blocked_reason=reason)

    mapped = CONFIRMED_PRODUCT_MAP.get(cleaned.lower())
    if mapped is not None:
        return CatalogResolution(product_luna=mapped)

    # Pass through unmapped brand verbatim so the Luna catalog search can check exact match
    return CatalogResolution(product_luna=cleaned)


def check_pack_size_is_single_lens(listing_name: str) -> tuple[bool, int | None]:
    """Verify pack size is 1 lens per pack (1p) per §2.2.

    Returns (ok, detected_pack_size). If a pack size > 1 (e.g. 6p, 30p) is detected,
    returns (False, pack_size) so the runner pauses for the operator instead of assuming conversion.
    """
    m = _PACK_SIZE_RE.search(listing_name)
    if not m:
        return True, None
    size = int(m.group(1))
    return size == 1, size


def is_ambiguous_catalog_matches(
    requested_luna: str,
    candidates: list[str],
    *,
    is_multifocal_rx: bool = False,
) -> bool:
    """Detect ambiguous multi-listing results (e.g. MF D vs MF N vs XR) per §2.3."""
    if len(candidates) <= 1:
        return False
    norm_req = " ".join(requested_luna.strip().lower().split())
    exact = [c for c in candidates if " ".join(c.strip().lower().split()) == norm_req]
    if len(exact) == 1:
        return False
    # Multiple non-exact matches (especially MF D / MF N / XR variants) -> ambiguous!
    if not is_multifocal_rx and any(_MULTIFOCAL_VARIANT_RE.search(c) for c in candidates):
        return True
    return True


def expand_order_lines(request: TrialOrderRequest) -> list[ExpandedOrderLine]:
    """Expand a TrialOrderRequest into normalized single-eye, single-axis Luna lines (§2.1–§2.4).

    Rules enforced:
    - Patient trials: quantity_pairs applies to EACH eye line (12 pairs -> qty 12 OD + qty 12 OS).
    - Stock trials: quantity_lenses per line.
    - Two axes for one eye (e.g. axes=[20, 30]) -> two separate lines for that eye (§2.2, §3.10).
    - OD/OS remain separate lines (§2.1, §3.11).
    - Comments: '<last 2>,<first 2>' for patient trials, '' for stock trials (§2.4).
    """
    comments = request.comments_value
    expanded: list[ExpandedOrderLine] = []

    for raw_line in request.lines:
        eye = raw_line.eye.strip().upper()
        if eye not in {"OD", "OS"}:
            raise ValueError(f"Invalid eye '{raw_line.eye}': must be 'OD' or 'OS'")

        if raw_line.quantity_lenses is not None:
            qty = int(raw_line.quantity_lenses)
        elif request.order_type == "patient" and request.quantity_pairs is not None:
            qty = int(request.quantity_pairs)
        else:
            raise ValueError(
                f"Ambiguous or missing quantity for {raw_line.product_rx} {eye} (§3.15)"
            )

        if qty <= 0:
            raise ValueError(f"Quantity must be positive, got {qty}")

        resolution = resolve_luna_product(raw_line.product_rx)
        axis_list: list[int | None]
        if raw_line.axes:
            axis_list = [int(a) for a in raw_line.axes]
        else:
            axis_list = [int(raw_line.axis)] if raw_line.axis is not None else [None]

        for ax in axis_list:
            expanded.append(
                ExpandedOrderLine(
                    product_rx=raw_line.product_rx.strip(),
                    product_luna=resolution.product_luna,
                    eye=eye,
                    sph=float(raw_line.sph),
                    cyl=float(raw_line.cyl) if raw_line.cyl is not None else None,
                    axis=ax,
                    add=raw_line.add.strip() if raw_line.add else None,
                    bc=float(raw_line.bc),
                    dia=float(raw_line.dia),
                    quantity_lenses=qty,
                    comments=comments,
                    catalog_blocked_reason=resolution.blocked_reason,
                    confirmed_pack_size=raw_line.confirmed_pack_size,
                )
            )

    return expanded
