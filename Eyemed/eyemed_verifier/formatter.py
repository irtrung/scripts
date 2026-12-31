"""Exact EyeMed note shorthand formatter and verification evaluator (§2.4, §3, §4.2, §4.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from .models import (
    ClFitBenefit,
    ExamBenefit,
    PatientInput,
    PlanBenefit,
    VerificationResult,
)
from .parsers import (
    classify_tab_insurer,
    format_future_eligible_date,
    format_verification_date,
    is_already_verified,
    is_occupational_plan,
    normalize_plan_name_case,
)


def _num_str(val: int | float | None, default: int = 0) -> str:
    if val is None:
        return str(default)
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _is_microsoft_general(plan: PlanBenefit) -> bool:
    """Return True if the plan is Microsoft General ($500 F-or-CLS allowance, not shared CLE)."""
    name = (plan.plan_name or "").lower()
    grp = (plan.group or "").lower()
    return "microsoft general" in name or "microsoft general" in grp


def _format_exam_copay_value(exam: ExamBenefit) -> str:
    """Format exam copay as dollar number or percentage (e.g. '10' or '10%')."""
    s = _num_str(exam.copay, default=0)
    return f"{s}%" if exam.copay_is_pct else s


def _format_optos_token(retinal_imaging: int | float | None) -> str | None:
    """Format Optos segment when copay is under $39; omit at $39 or more."""
    if retinal_imaging is None or float(retinal_imaging) >= 39.0:
        return None
    return f"Optos {_num_str(retinal_imaging)}"


@dataclass(slots=True)
class _MaterialItem:
    kind: str  # 'F', 'F/CLS', 'SV', 'CLS'
    token: str
    allowance_amount: int | float | None
    eligible: bool
    next_eligible: date | None


def format_cle_token(cl_fit: ClFitBenefit) -> str | None:
    """Format CLE segment token, e.g. 'CLE 0/90%-55', 'CLE 40/90%', 'CLE 0/UC-$60', or 'CLE 0/0'.

    Returns None if either standard or premium figure is missing (never emit bare 'CLE' or fake '/0').
    """
    if cl_fit.standard_copay is None:
        return None
    std = _num_str(cl_fit.standard_copay)
    if cl_fit.standard_is_pct:
        std = f"{std}%"
    if cl_fit.premium_pct is not None:
        prem = f"{_num_str(cl_fit.premium_pct)}%"
        if cl_fit.premium_allowance is not None and cl_fit.premium_allowance > 0:
            prem = f"{prem}-{_num_str(cl_fit.premium_allowance)}"
    elif cl_fit.premium_uc_allowance is not None:
        prem = f"UC-${_num_str(cl_fit.premium_uc_allowance)}"
    elif cl_fit.premium_copay is not None:
        prem = _num_str(cl_fit.premium_copay)
    else:
        return None

    token = f"CLE {std}/{prem}"
    if not cl_fit.eligible and cl_fit.next_eligible is not None:
        token = f"{token} eligible {format_future_eligible_date(cl_fit.next_eligible)}"
    return token


def _apply_declining_balance_zero_rule(plan: PlanBenefit) -> PlanBenefit:
    """Apply §3.14: if declining balance has $0 remaining + future eligible date,
    materials are not eligible until that date (do not write allowance as available today).
    """
    db = plan.declining_balance
    if (
        db is None
        or db.remaining is None
        or db.remaining > 0
        or db.eligible_date is None
    ):
        return plan

    future_dt = db.eligible_date
    new_frame = (
        replace(plan.frame, eligible=False, next_eligible=future_dt)
        if plan.frame and plan.frame.eligible
        else plan.frame
    )
    new_sv = (
        replace(plan.sv, eligible=False, next_eligible=future_dt)
        if plan.sv and plan.sv.eligible
        else plan.sv
    )
    new_contacts = (
        replace(plan.contacts, eligible=False, next_eligible=future_dt)
        if plan.contacts and plan.contacts.eligible
        else plan.contacts
    )
    return replace(plan, frame=new_frame, sv=new_sv, contacts=new_contacts)


def _build_material_items(
    plan: PlanBenefit,
    *,
    combine_equal_frame_cls: bool = True,
) -> list[_MaterialItem]:
    items: list[_MaterialItem] = []

    if plan.frame is not None:
        if plan.frame.allowance is not None:
            items.append(
                _MaterialItem(
                    kind="F",
                    token=f"F{_num_str(plan.frame.allowance)}",
                    allowance_amount=plan.frame.allowance,
                    eligible=plan.frame.eligible,
                    next_eligible=plan.frame.next_eligible,
                )
            )
        elif plan.frame.discount_only_text:
            items.append(
                _MaterialItem(
                    kind="F",
                    token=f"F{plan.frame.discount_only_text.strip()}",
                    allowance_amount=None,
                    eligible=plan.frame.eligible,
                    next_eligible=plan.frame.next_eligible,
                )
            )

    if plan.sv is not None:
        if plan.sv.copay is not None:
            items.append(
                _MaterialItem(
                    kind="SV",
                    token=f"SV{_num_str(plan.sv.copay)}",
                    allowance_amount=None,
                    eligible=plan.sv.eligible,
                    next_eligible=plan.sv.next_eligible,
                )
            )
        elif plan.sv.discount_only_text:
            items.append(
                _MaterialItem(
                    kind="SV",
                    token=f"SV{plan.sv.discount_only_text.strip()}",
                    allowance_amount=None,
                    eligible=plan.sv.eligible,
                    next_eligible=plan.sv.next_eligible,
                )
            )

    if plan.contacts is not None:
        if plan.contacts.jnj_covered:
            items.append(
                _MaterialItem(
                    kind="CLS",
                    token="CLS J&J covered",
                    allowance_amount=None,
                    eligible=plan.contacts.eligible,
                    next_eligible=plan.contacts.next_eligible,
                )
            )
        elif plan.contacts.allowance is not None:
            items.append(
                _MaterialItem(
                    kind="CLS",
                    token=f"CLS{_num_str(plan.contacts.allowance)}",
                    allowance_amount=plan.contacts.allowance,
                    eligible=plan.contacts.eligible,
                    next_eligible=plan.contacts.next_eligible,
                )
            )
        elif (
            plan.contacts.conventional
            and not _is_microsoft_general(plan)
            and plan.declining_balance is None
        ):
            m_disc = re.search(
                r"(\d+\s*%\s*off\s*retail)",
                plan.contacts.conventional,
                re.IGNORECASE,
            )
            if m_disc:
                disc = " ".join(m_disc.group(1).lower().split())
                items.append(
                    _MaterialItem(
                        kind="CLS",
                        token=f"CLS{disc}",
                        allowance_amount=None,
                        eligible=plan.contacts.eligible,
                        next_eligible=plan.contacts.next_eligible,
                    )
                )

    # §2.4: Same amount for frame and CLS -> combine as 'F/CLS150.' instead of 'F150. CLS150.'
    # Only combine when both have identical numeric allowance AND identical eligibility state.
    if combine_equal_frame_cls:
        f_idx = next((i for i, it in enumerate(items) if it.kind == "F"), None)
        c_idx = next((i for i, it in enumerate(items) if it.kind == "CLS"), None)
        if f_idx is not None and c_idx is not None:
            f_it = items[f_idx]
            c_it = items[c_idx]
            if (
                f_it.allowance_amount is not None
                and c_it.allowance_amount is not None
                and float(f_it.allowance_amount) == float(c_it.allowance_amount)
                and f_it.eligible == c_it.eligible
                and f_it.next_eligible == c_it.next_eligible
            ):
                items[f_idx] = _MaterialItem(
                    kind="F/CLS",
                    token=f"F/CLS{_num_str(f_it.allowance_amount)}",
                    allowance_amount=f_it.allowance_amount,
                    eligible=f_it.eligible,
                    next_eligible=f_it.next_eligible,
                )
                items.pop(c_idx)

    return items


def _render_material_segments(items: list[_MaterialItem]) -> list[str]:
    """Render material items, grouping items that share the exact same future eligibility date (§4.2)."""
    segments: list[str] = []
    consumed: set[int] = set()

    for idx, item in enumerate(items):
        if idx in consumed:
            continue
        if item.eligible:
            segments.append(item.token)
            consumed.add(idx)
        elif item.next_eligible is not None:
            # Group all items sharing this exact future date in canonical order
            same_date_indices = [
                j
                for j in range(idx, len(items))
                if j not in consumed
                and not items[j].eligible
                and items[j].next_eligible == item.next_eligible
            ]
            combined_tokens = ", ".join(items[j].token for j in same_date_indices)
            segments.append(
                f"{combined_tokens} eligible {format_future_eligible_date(item.next_eligible)}"
            )
            consumed.update(same_date_indices)
        else:
            segments.append(f"{item.token} not eligible")
            consumed.add(idx)

    return segments


def format_plan_segments(
    plan: PlanBenefit,
    *,
    combine_equal_frame_cls: bool = True,
) -> list[str]:
    """Build ordered segments for a single plan (without leading date/EM/plan name or trailing -D)."""
    effective_plan = _apply_declining_balance_zero_rule(plan)

    # §3.4: Inactive plan with no renewal date
    if effective_plan.plan_inactive:
        segs = ["not eligible"]
        if effective_plan.member_id and effective_plan.member_id.strip():
            segs.append(f"ID {effective_plan.member_id.strip()}")
        return segs

    mat_items = _build_material_items(
        effective_plan, combine_equal_frame_cls=combine_equal_frame_cls
    )

    # §4.2: "If both exam and materials are not eligible, write EM exam, materials eligible <date>."
    if (
        not effective_plan.exam.eligible
        and effective_plan.exam.next_eligible is not None
        and mat_items
        and all(
            (not m.eligible and m.next_eligible == effective_plan.exam.next_eligible)
            for m in mat_items
        )
    ):
        segs = [
            f"exam, materials eligible {format_future_eligible_date(effective_plan.exam.next_eligible)}"
        ]
        if effective_plan.medical_tab_present:
            segs.append("Medical (diabetic) exam covered")
        if effective_plan.member_id and effective_plan.member_id.strip():
            segs.append(f"ID {effective_plan.member_id.strip()}")
        return segs

    segs: list[str] = []

    # 1. Exam
    if effective_plan.exam.not_covered:
        segs.append("materials only")
    elif effective_plan.exam.eligible:
        segs.append(f"E{_format_exam_copay_value(effective_plan.exam)}")
    elif effective_plan.exam.next_eligible is not None:
        segs.append(
            f"exam eligible {format_future_eligible_date(effective_plan.exam.next_eligible)}"
        )
    else:
        segs.append("not eligible")

    has_benefit_or_date = (
        effective_plan.exam.eligible
        or effective_plan.exam.not_covered
        or effective_plan.exam.next_eligible is not None
        or any(m.eligible or m.next_eligible is not None for m in mat_items)
    )

    # 2. Optos / Retinal imaging (include ONLY when exam is eligible and copay is under $39)
    optos_tok = (
        _format_optos_token(effective_plan.retinal_imaging)
        if effective_plan.exam.eligible and not effective_plan.exam.not_covered
        else None
    )
    if optos_tok is not None:
        segs.append(optos_tok)

    # 3. CLE (only if complete with both standard and premium figures; never emit bare 'CLE')
    if effective_plan.cl_fit is not None and has_benefit_or_date:
        cle_tok = format_cle_token(effective_plan.cl_fit)
        if cle_tok is not None:
            segs.append(cle_tok)

    # 4. Materials (F, SV, CLS) + Microsoft General / declining balance
    db = effective_plan.declining_balance
    is_msft = _is_microsoft_general(effective_plan)
    db_amt = (db.remaining if db.remaining is not None else db.starting) if db is not None else None
    has_fc_item = any(m.kind in {"F", "CLS", "F/CLS"} for m in mat_items)
    if has_benefit_or_date:
        segs.extend(_render_material_segments(mat_items))
        if is_msft and db_amt is not None and db_amt > 0 and not has_fc_item:
            segs.append(f"F/CLS{_num_str(db_amt)}")
        elif not is_msft and db is not None and not db.shared_with_cle and db_amt is not None and db_amt > 0 and not has_fc_item:
            if any(m.kind == "SV" for m in mat_items):
                segs.append(f"F/CLS{_num_str(db_amt)} combined")
            else:
                segs.append(f"F/SV/CLS{_num_str(db_amt)} combined")

    if not is_msft and db is not None and db.shared_with_cle:
        if db_amt is not None and db_amt > 0:
            segs.append(f"CLE/materials combined {_num_str(db_amt)}")

    # 5. Medical tab (§2.3 & §4.2)
    if effective_plan.medical_tab_present:
        segs.append("Medical (diabetic) exam covered")

    # 7. Member ID always at the very end (§2.4 & §4.2)
    if effective_plan.member_id and effective_plan.member_id.strip():
        segs.append(f"ID {effective_plan.member_id.strip()}")

    return segs


def _plan_sort_key(plan: PlanBenefit) -> tuple[int, float]:
    """Sort eligible plans first, then ascending exam copay (lower exam copay first)."""
    elig_rank = 0 if (plan.exam.eligible and not plan.plan_inactive) else 1
    copay_val = float(plan.exam.copay) if plan.exam.copay is not None else float("inf")
    return (elig_rank, copay_val)


def _trim_plan_labels(labels: list[str], bodies: list[str], max_len: int = 100) -> list[str]:
    """Trim plan labels only when a multi-plan line exceeds max_len while staying distinguishable."""
    def _line_len(idx: int, lbl: str) -> int:
        suffix = " -D" if idx == len(labels) - 1 else ""
        return len(f"EM {lbl} {bodies[idx]}.{suffix}")

    if all(_line_len(i, lbl) <= max_len for i, lbl in enumerate(labels)):
        return labels

    tok_lists = [lbl.split() for lbl in labels]
    # 1. Drop shared leading tokens if every label keeps at least 1 token
    while len(tok_lists) > 1 and all(len(tl) > 1 for tl in tok_lists):
        first = tok_lists[0][0].lower()
        if all(tl[0].lower() == first for tl in tok_lists[1:]):
            tok_lists = [tl[1:] for tl in tok_lists]
        else:
            break

    trimmed = [" ".join(tl) for tl in tok_lists]
    if all(_line_len(i, lbl) <= max_len for i, lbl in enumerate(trimmed)):
        return trimmed

    # 2. Drop generic filler words if still over 100 chars and labels stay distinct & non-empty
    fillers = {"plan", "vision", "insurance", "eyemed", "benefit", "benefits"}
    for i, tl in enumerate(tok_lists):
        if _line_len(i, " ".join(tl)) <= max_len:
            continue
        no_fill = [t for t in tl if t.lower() not in fillers]
        if no_fill:
            cand = " ".join(no_fill)
            others = {" ".join(tok_lists[j]).lower() for j in range(len(tok_lists)) if j != i}
            if cand.lower() not in others:
                tok_lists[i] = no_fill

    # 3. Trim trailing tokens on any line still > 100 chars while remaining distinct from other labels
    for i, tl in enumerate(tok_lists):
        while len(tl) > 1 and _line_len(i, " ".join(tl)) > max_len:
            cand_tokens = tl[:-1]
            cand = " ".join(cand_tokens)
            others = {" ".join(tok_lists[j]).lower() for j in range(len(tok_lists)) if j != i}
            if cand.lower() in others:
                break
            tl = cand_tokens
        tok_lists[i] = tl

    return [" ".join(tl) for tl in tok_lists]


def format_appointment_note(
    plans: list[PlanBenefit],
    verification_date: date,
    *,
    combine_equal_frame_cls: bool = True,
) -> str:
    """Format the full Appointment text box note (§4.2)."""
    verif_str = format_verification_date(verification_date)

    if not plans:
        return f"{verif_str} EM not found. -D"

    if len(plans) == 1:
        segs = format_plan_segments(
            plans[0], combine_equal_frame_cls=combine_equal_frame_cls
        )
        body = ". ".join(segs)
        return f"{verif_str} EM {body}. -D"

    # Multiple plans (§4.2): header line + one plan per line starting 'EM <name> ...',
    # lower exam copay first, trimmed to fit <= 100 chars per line, single -D on final line.
    ordered_plans = sorted(plans, key=_plan_sort_key)
    raw_labels = [normalize_plan_name_case(p.plan_name) for p in ordered_plans]
    bodies = [
        ". ".join(format_plan_segments(p, combine_equal_frame_cls=combine_equal_frame_cls))
        for p in ordered_plans
    ]
    labels = _trim_plan_labels(raw_labels, bodies, max_len=100)

    lines: list[str] = [f"{verif_str} {len(ordered_plans)} EM plans."]
    for idx, (plan_label, body) in enumerate(zip(labels, bodies)):
        suffix = " -D" if idx == len(ordered_plans) - 1 else ""
        lines.append(f"EM {plan_label} {body}.{suffix}")
    return "\n".join(lines)


def format_notes_column(patient: PatientInput, plans: list[PlanBenefit]) -> str | None:
    """Format the TAB third-column Notes entry (§4.2, §4.4)."""
    initials = patient.initials
    if not plans:
        tab_ins = (patient.tab_insurer or "").strip().lower()
        if any(k in tab_ins for k in ("eyemed", "eye med", "humana", "blue view", "anthem", "microsoft")) or bool(
            re.search(r"\bem\b", tab_ins)
        ):
            return f"{initials} EM not found."
        return None

    eligible_plans = [
        p for p in plans if p.exam.eligible and not p.plan_inactive
    ]
    if not eligible_plans:
        if any(p.exam.not_covered and not p.plan_inactive for p in plans):
            return f"{initials} EM materials only."
        return f"{initials} EM not eligible."

    # §2.4 & §4.2: For multiple plans, use the lower exam copay among eligible plans
    chosen = min(
        eligible_plans,
        key=lambda p: float(p.exam.copay if p.exam.copay is not None else 0),
    )
    copay_str = _format_exam_copay_value(chosen.exam)
    parts = [f"{initials} EM {copay_str}"]
    optos_tok = _format_optos_token(chosen.retinal_imaging)
    if optos_tok is not None:
        parts.append(optos_tok)
    if chosen.cl_fit is not None:
        cle_tok = format_cle_token(chosen.cl_fit)
        if cle_tok is not None:
            parts.append(cle_tok)
    return ". ".join(parts) + "."


def evaluate_verification(
    patient: PatientInput,
    extracted_plans: list[PlanBenefit],
    *,
    verification_date: date,
    search_by_id: str | None = None,
    search_by_name_dob: bool = True,
    pre_flags: list[str] | None = None,
    raw_portal_text: str | None = None,
    combine_equal_frame_cls: bool = True,
) -> VerificationResult:
    """Evaluate extracted plans and flags into the final §4.1 VerificationResult."""
    dos_iso = verification_date.isoformat()
    flags: list[str] = list(pre_flags or [])

    # 1. Pre-check §3.17 already verified
    if is_already_verified(patient):
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            search={"by_id": None, "by_name_dob": False},
            plans=[],
            status="skip_already_verified",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            appointment_date=patient.appointment_date,
            appointment_time=patient.appointment_time,
        )

    # 2. Pre-check §0 out-of-scope assignment plans (VSP, Spectera, Superior, Davis, MetLife)
    insurer_route = classify_tab_insurer(patient.tab_insurer)
    if insurer_route == "out_of_scope":
        if "out_of_scope_insurer" not in flags:
            flags.append("out_of_scope_insurer")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            search={"by_id": None, "by_name_dob": False},
            plans=[],
            status="out_of_scope",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            appointment_date=patient.appointment_date,
            appointment_time=patient.appointment_time,
        )

    search_meta = {"by_id": search_by_id, "by_name_dob": search_by_name_dob}

    # 3. Stop/review flags (§0, §3.10 DOB mismatch, last name mismatch, portal parse error)
    review_blockers = {"dob_mismatch", "last_name_mismatch", "unclassifiable_portal_result", "portal_error"}
    if any(f in review_blockers for f in flags):
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            search=search_meta,
            plans=[],
            status="needs_review",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            appointment_date=patient.appointment_date,
            appointment_time=patient.appointment_time,
            raw_portal_text=raw_portal_text,
        )

    # 4. Filter out occupational / computer-vision plans (§2.4, §3.18)
    vision_plans = [
        p
        for p in extracted_plans
        if not is_occupational_plan(p.plan_name, p.benefit_level)
    ]

    # 5. Not found (§3.2) + Aetna/Cigna routing (§0)
    if not vision_plans:
        if insurer_route == "aetna_check_eyemed_first":
            # §0: Only if EyeMed finds nothing is it Aetna -> OUT of scope, do NOT label EM
            if "route_to_aetna" not in flags:
                flags.append("route_to_aetna")
            return VerificationResult(
                patient=patient.tab_display_name,
                dob=patient.dob_iso,
                date_of_service=dos_iso,
                search=search_meta,
                plans=[],
                status="out_of_scope",
                tab_status=None,
                appointment_note=None,
                notes_column_note=None,
                flags=flags,
                appointment_date=patient.appointment_date,
                appointment_time=patient.appointment_time,
            )

        if insurer_route == "cigna_check_eyemed_first":
            if "route_to_cigna" not in flags:
                flags.append("route_to_cigna")
            return VerificationResult(
                patient=patient.tab_display_name,
                dob=patient.dob_iso,
                date_of_service=dos_iso,
                search=search_meta,
                plans=[],
                status="out_of_scope",
                tab_status=None,
                appointment_note=None,
                notes_column_note=None,
                flags=flags,
                carrier_label="Cigna",
                appointment_date=patient.appointment_date,
                appointment_time=patient.appointment_time,
            )

        if not (patient.tab_insurer or "").strip():
            if "blank_tab_insurer_check_other_carriers" not in flags:
                flags.append("blank_tab_insurer_check_other_carriers")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            search=search_meta,
            plans=[],
            status="not_found",
            tab_status=None,
            appointment_note=format_appointment_note([], verification_date),
            notes_column_note=format_notes_column(patient, []),
            flags=flags,
            appointment_date=patient.appointment_date,
            appointment_time=patient.appointment_time,
        )

    # 5b. Guard §0 ("Never guess a benefit value"): eligible exam must have a parsed copay
    if any(p.exam.eligible and not p.plan_inactive and p.exam.copay is None for p in vision_plans):
        if "missing_exam_copay" not in flags:
            flags.append("missing_exam_copay")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            search=search_meta,
            plans=vision_plans,
            status="needs_review",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            appointment_date=patient.appointment_date,
            appointment_time=patient.appointment_time,
            raw_portal_text=raw_portal_text,
        )

    # 6. Check §3.4 inactive plan
    if all(p.plan_inactive for p in vision_plans):
        if "plan_inactive" not in flags:
            flags.append("plan_inactive")

    # 7. Determine eligibility status & §3.3 returning-patient LEE flag
    any_exam_eligible = any(
        p.exam.eligible and not p.plan_inactive for p in vision_plans
    )
    if any_exam_eligible:
        status = "eligible"
        tab_status = "Approved"
    elif any(p.exam.not_covered and not p.plan_inactive for p in vision_plans):
        status = "materials_only"
        tab_status = None
        if "needs_exam_oop_confirmation" not in flags:
            flags.append("needs_exam_oop_confirmation")
    else:
        status = "not_eligible"
        tab_status = "Declined"
        if patient.is_returning_patient and "needs_lee_check" not in flags:
            flags.append("needs_lee_check")

    # Rule 5: Flag genuinely missing/unknown segments on eligible non-inactive plans
    for p in vision_plans:
        if p.plan_inactive or not p.exam.eligible:
            continue
        if p.cl_fit is None or format_cle_token(p.cl_fit) is None:
            if "missing_cle" not in flags:
                flags.append("missing_cle")
        if p.declining_balance is None:
            has_frame = p.frame is not None and (
                p.frame.allowance is not None or bool(p.frame.discount_only_text)
            )
            has_sv = p.sv is not None and (
                p.sv.copay is not None or bool(p.sv.discount_only_text)
            )
            has_cls = p.contacts is not None and (
                p.contacts.allowance is not None
                or p.contacts.jnj_covered
                or bool(
                    p.contacts.conventional
                    and re.search(r"\d+\s*%\s*off\s*retail", p.contacts.conventional, re.IGNORECASE)
                )
            )
            if not has_frame and "missing_frame" not in flags:
                flags.append("missing_frame")
            if not has_sv and "missing_sv" not in flags:
                flags.append("missing_sv")
            if not has_cls and "missing_cls" not in flags:
                flags.append("missing_cls")
        if not (p.member_id or "").strip() and "missing_member_id" not in flags:
            flags.append("missing_member_id")

    appt_note = format_appointment_note(
        vision_plans,
        verification_date,
        combine_equal_frame_cls=combine_equal_frame_cls,
    )
    notes_col = format_notes_column(patient, vision_plans)

    return VerificationResult(
        patient=patient.tab_display_name,
        dob=patient.dob_iso,
        date_of_service=dos_iso,
        search=search_meta,
        plans=vision_plans,
        status=status,
        tab_status=tab_status,
        appointment_note=appt_note,
        notes_column_note=notes_col,
        flags=flags,
        appointment_date=patient.appointment_date,
        appointment_time=patient.appointment_time,
        raw_portal_text=raw_portal_text if status == "needs_review" else None,
    )
