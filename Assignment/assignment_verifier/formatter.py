"""Exact Assignment / VSP shorthand note formatter, filing extract builder, and evaluator (§4.1–§4.4)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from .models import (
    ClFitBenefit,
    PatientInput,
    PlanBenefit,
    VcpSubmissionInfo,
    VerificationResult,
)
from .parsers import (
    CarrierRouting,
    check_already_verified_state,
    classify_carrier,
    format_future_eligible_date,
    format_primary_dob,
    format_subscriber_last_first,
    format_verification_date,
    has_extra_portal_first_name,
    hunt_member_id,
    is_occupational_plan,
    is_subscriber_different_from_patient,
    normalize_assignment_plan_name,
    normalize_person_name_case,
    should_skip_not_found_recheck,
)

DEFAULT_1900_OPERATOR_NOTE = "Confirm primary DOB, VCP shows 1/1/00 likely a default. -D"


def _num_str(val: int | float | None, default: int = 0) -> str:
    if val is None:
        return str(default)
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def format_cle_token(cl_fit: ClFitBenefit) -> str | None:
    """Format CLE token for VCP/assignment plans. Never emits bare 'CLE' without figures."""
    if cl_fit.standard_copay is not None:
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
        tok = f"CLE {std}/{prem}"
    elif cl_fit.flat_allowance is not None:
        tok = f"CLE {_num_str(cl_fit.flat_allowance)}"
    else:
        return None

    if not cl_fit.eligible and cl_fit.next_eligible is not None:
        tok = f"{tok} eligible {format_future_eligible_date(cl_fit.next_eligible)}"
    return tok


def _trim_plan_for_notes_col(initials: str, plan_label: str, tail: str, max_len: int = 50) -> str:
    """Format '<initials> <plan_label> <tail>', trimming ONLY trailing plan words if > max_len."""
    full = f"{initials} {plan_label} {tail}"
    if len(full) <= max_len:
        return full
    words = plan_label.split()
    while len(words) > 1:
        words.pop()
        cand = f"{initials} {' '.join(words)} {tail}"
        if len(cand) <= max_len:
            return cand
    return f"{initials} {words[0]} {tail}"


@dataclass(slots=True)
class _MatItem:
    token: str
    eligible: bool
    next_eligible: date | None


def _build_material_segments(plan: PlanBenefit) -> list[str]:
    """Render F, SV, CLS segments in order, combining benefits sharing the same future eligibility date (§4.2)."""
    items: list[_MatItem] = []

    if plan.frame is not None and (plan.frame.allowance is not None or plan.frame.next_eligible is not None):
        tok = f"F{_num_str(plan.frame.allowance)}" if plan.frame.allowance is not None else "F"
        items.append(
            _MatItem(
                token=tok,
                eligible=plan.frame.eligible and plan.frame.next_eligible is None,
                next_eligible=plan.frame.next_eligible if not plan.frame.eligible or plan.frame.next_eligible else None,
            )
        )

    if plan.sv is not None and (plan.sv.copay is not None or plan.sv.next_eligible is not None):
        tok = f"SV{_num_str(plan.sv.copay)}" if plan.sv.copay is not None else "SV"
        items.append(
            _MatItem(
                token=tok,
                eligible=plan.sv.eligible and plan.sv.next_eligible is None,
                next_eligible=plan.sv.next_eligible if not plan.sv.eligible or plan.sv.next_eligible else None,
            )
        )

    if plan.contacts is not None and (plan.contacts.allowance is not None or plan.contacts.next_eligible is not None):
        tok = f"CLS{_num_str(plan.contacts.allowance)}" if plan.contacts.allowance is not None else "CLS"
        items.append(
            _MatItem(
                token=tok,
                eligible=plan.contacts.eligible and plan.contacts.next_eligible is None,
                next_eligible=plan.contacts.next_eligible if not plan.contacts.eligible or plan.contacts.next_eligible else None,
            )
        )

    segments: list[str] = []
    consumed: set[int] = set()
    for i, item in enumerate(items):
        if i in consumed:
            continue
        if item.eligible:
            segments.append(item.token)
            consumed.add(i)
        elif item.next_eligible is not None:
            same_dt = [
                j
                for j in range(i, len(items))
                if j not in consumed
                and not items[j].eligible
                and items[j].next_eligible == item.next_eligible
            ]
            joined = ", ".join(items[j].token for j in same_dt)
            segments.append(f"{joined} eligible {format_future_eligible_date(item.next_eligible)}")
            consumed.update(same_dt)
        else:
            segments.append(f"{item.token} not eligible")
            consumed.add(i)
    return segments


def _build_primary_segment(
    patient: PatientInput,
    plan: PlanBenefit,
    *,
    primary_dob_four_digit_year: bool = False,
) -> str | None:
    """Build `Primary <Last>, <First> <DOB>` when patient is a dependent (§4.2 & §4.4 Example 3)."""
    if not is_subscriber_different_from_patient(patient, plan.subscriber):
        return None

    sub_name = format_subscriber_last_first(
        plan.subscriber,
        fallback_first=patient.subscriber_first_name,
        fallback_last=patient.subscriber_last_name,
    )
    if not sub_name:
        return None

    # Never print 01/01/1900 as a real DOB (§2.5 & §3.11)
    effective_dob: date | None = None
    if not plan.subscriber_dob_is_default_1900 and plan.subscriber_dob and plan.subscriber_dob != date(1900, 1, 1):
        effective_dob = plan.subscriber_dob
    elif patient.subscriber_dob and patient.subscriber_dob != date(1900, 1, 1):
        effective_dob = patient.subscriber_dob

    if effective_dob is not None:
        dob_str = format_primary_dob(effective_dob, four_digit_year=primary_dob_four_digit_year)
        return f"Primary {sub_name} {dob_str}"
    return f"Primary {sub_name}"


def format_single_plan_appointment_line(
    patient: PatientInput,
    plan: PlanBenefit,
    routing: CarrierRouting,
    verification_date: date,
    *,
    include_leading_date: bool = True,
    primary_dob_four_digit_year: bool = False,
) -> str:
    """Format one plan line for the TAB Appointment text boxes (§4.2, §4.3, §4.4)."""
    prefix_date = f"{format_verification_date(verification_date)} " if include_leading_date else ""
    is_vsp_plan = routing.is_vsp or plan.plan_name.strip().upper().startswith("VSP")
    plan_header = "VSP" if is_vsp_plan else normalize_assignment_plan_name(plan.plan_name, routing)

    # Case A: VSP verified via Eyefinity fallback (§2.6, §3.4, §3.5, §4.2, §4.4 Example 3)
    # Exam copay ONLY — NO reimbursement, NO frame/SV/CLS, NO Auth!
    if is_vsp_plan and plan.verified_via == "Eyefinity" and plan.exam.eligible:
        segs: list[str] = [
            f"E{_num_str(plan.exam.copay, default=0)}",
            "VCP ineligible, but VSP site eligible",
        ]
        primary_seg = _build_primary_segment(
            patient, plan, primary_dob_four_digit_year=primary_dob_four_digit_year
        )
        if primary_seg:
            segs.append(primary_seg)
        if plan.member_id and plan.member_id.strip():
            segs.append(f"ID {plan.member_id.strip()}")
        return f"{prefix_date}VSP {'. '.join(segs)}. -D"

    segs = []

    # 1. Exam segment
    if plan.exam.eligible:
        if is_vsp_plan and plan.exam.reimbursement is not None:
            segs.append(f"E{_num_str(plan.exam.copay, default=0)}/{_num_str(plan.exam.reimbursement)}")
        else:
            segs.append(f"E{_num_str(plan.exam.copay, default=0)}")
    elif plan.exam.next_eligible is not None:
        segs.append(f"exam eligible {format_future_eligible_date(plan.exam.next_eligible)}")
    else:
        segs.append("not eligible")

    # 2. CLE (only when complete figures exist — never emit bare 'CLE')
    if plan.verified_via != "Eyefinity" and plan.cl_fit is not None:
        cle_tok = format_cle_token(plan.cl_fit)
        if cle_tok is not None:
            segs.append(cle_tok)

    # 3. Materials segments (F, SV, CLS) — ALWAYS included for VCP plans when present (§4.2)
    if plan.verified_via != "Eyefinity":
        segs.extend(_build_material_segments(plan))

    primary_seg = _build_primary_segment(
        patient, plan, primary_dob_four_digit_year=primary_dob_four_digit_year
    )

    # 4. Trailing order (Rule 3): Primary (if dependent), then ID, then Auth (non-VSP only).
    if primary_seg:
        segs.append(primary_seg)
    if plan.member_id and plan.member_id.strip():
        segs.append(f"ID {plan.member_id.strip()}")
    if not is_vsp_plan and plan.auth_id and plan.auth_id.strip():
        segs.append(f"Auth {plan.auth_id.strip()}")

    return f"{prefix_date}{plan_header} {'. '.join(segs)}. -D"


def format_appointment_note(
    patient: PatientInput,
    plans: list[PlanBenefit],
    routing: CarrierRouting,
    verification_date: date,
    *,
    status: str,
    primary_dob_four_digit_year: bool = False,
    tried_ids: list[str] | None = None,
    flags: list[str] | None = None,
) -> str | None:
    """Format the full Appointment text-box note for Symptoms & Patient Notes (§4.2 & §4.3)."""
    verif_str = format_verification_date(verification_date)

    if status == "need_id":
        return f"{verif_str} VSP need ID. -D"

    if status == "not_found":
        label = "VSP" if routing.is_vsp else routing.canonical_carrier
        unique_ids = list(dict.fromkeys(t.strip() for t in (tried_ids or []) if t and t.strip()))
        if unique_ids and routing.route != "out_of_scope":
            return f"{verif_str} {label} not found. Tried ID = {', '.join(unique_ids)}. -D"
        return f"{verif_str} {label} not found. -D"

    if status not in {"eligible", "not_eligible"} or not plans:
        return None

    lines: list[str] = []
    for idx, plan in enumerate(plans):
        lines.append(
            format_single_plan_appointment_line(
                patient,
                plan,
                routing,
                verification_date,
                include_leading_date=(idx == 0),
                primary_dob_four_digit_year=primary_dob_four_digit_year,
            )
        )

    # §3.11 Operator note when VCP showed 01/01/1900 default subscriber DOB
    if any(
        p.subscriber_dob_is_default_1900 or p.subscriber_dob == date(1900, 1, 1)
        for p in plans
    ):
        lines.append(DEFAULT_1900_OPERATOR_NOTE)

    # Record VCP name when portal last name differed from TAB
    if "last_name_mismatch" in (flags or []):
        for p in plans:
            raw_vcp_name = " ".join(
                x for x in (p.portal_first_name or "", p.portal_last_name or "") if x.strip()
            ).strip()
            if raw_vcp_name:
                lines.append(f"VCP name: {normalize_person_name_case(raw_vcp_name)}.")
                break

    return "\n".join(lines)


def format_notes_column(
    patient: PatientInput,
    plans: list[PlanBenefit],
    routing: CarrierRouting,
    *,
    status: str,
) -> str | None:
    """Format the TAB third-column Notes entry (§4.2, §4.3, §4.4)."""
    initials = patient.initials
    carrier_lbl = "VSP" if routing.is_vsp else routing.notes_col_label

    if status == "need_id":
        return f"{initials} VSP need ID."

    if status == "not_found":
        if routing.is_vsp or carrier_lbl == "VSP":
            listed = " ".join(
                p.strip() for p in (patient.primary_insurance_name, patient.carrier) if p and p.strip()
            ).lower()
            if "vsp" in listed or "eyefinity" in listed:
                return f"{initials} VSP not found."
            return None
        return f"{initials} {carrier_lbl} not found."

    if status not in {"eligible", "not_eligible"} or not plans:
        return None

    eligible_plans = [p for p in plans if p.exam.eligible]
    if eligible_plans:
        chosen = min(
            eligible_plans,
            key=lambda p: float(p.exam.copay if p.exam.copay is not None else 0),
        )
        copay_str = _num_str(chosen.exam.copay, default=0)
        cle_tok = format_cle_token(chosen.cl_fit) if (chosen.verified_via != "Eyefinity" and chosen.cl_fit is not None) else None
        tail = f"{copay_str}. {cle_tok}." if cle_tok is not None else f"{copay_str}."
        is_vsp_chosen = routing.is_vsp or chosen.plan_name.strip().upper().startswith("VSP")
        if is_vsp_chosen:
            return f"{initials} VSP {tail}"
        is_davis_chosen = (
            carrier_lbl.strip().lower() == "davis"
            or "davis" in chosen.plan_name.strip().lower()
        )
        if is_davis_chosen:
            return f"{initials} Davis {tail}"
        chosen_lbl = normalize_assignment_plan_name(chosen.plan_name, routing)
        return _trim_plan_for_notes_col(initials, chosen_lbl, tail, max_len=50)

    # Exam not eligible: include future eligibility date when present (§4.2)
    dated_plans = [p for p in plans if p.exam.next_eligible is not None]
    if dated_plans:
        earliest = min(dated_plans, key=lambda p: p.exam.next_eligible)  # type: ignore[arg-type, return-value]
        assert earliest.exam.next_eligible is not None
        return (
            f"{initials} {carrier_lbl} exam eligible "
            f"{format_future_eligible_date(earliest.exam.next_eligible)}."
        )

    return f"{initials} {carrier_lbl} not eligible."


def format_filing_extract_line(
    patient: PatientInput,
    plans: list[PlanBenefit],
    dos: date,
    *,
    status: str,
) -> str | None:
    """Build slim one-line filing extract (§4.1 & §4.4 Example 2).

    Format: `<First> <Last> | DOS MM/DD/YY | <PLAN NAME> | ID <id> | Auth <auth> | DOB <MM/DD/YYYY>`
    Marks not-eligible / not-found patients `DO NOT FILE`.
    """
    dos_str = format_verification_date(dos)
    if status in {"not_eligible", "not_found"}:
        plan_part = plans[0].plan_name if plans else "NO PLAN"
        return f"DO NOT FILE | {patient.first_last_name} | DOS {dos_str} | {plan_part} ({status})"

    if status != "eligible" or not plans:
        return None

    eligible_plans = [p for p in plans if p.exam.eligible]
    chosen = eligible_plans[0] if eligible_plans else plans[0]

    # §2.5: DOB strictly from VCP detail page ONLY — never guess from TAB!
    if chosen.verified_via == "VCP" and chosen.vcp_patient_dob and chosen.vcp_patient_dob != date(1900, 1, 1):
        dob_part = f"DOB {chosen.vcp_patient_dob.strftime('%m/%d/%Y')}"
    else:
        dob_part = "DOB (confirm from VCP detail)"

    auth_part = (
        "Auth 1"
        if chosen.plan_name.strip().upper().startswith("VSP")
        else (f"Auth {chosen.auth_id}" if chosen.auth_id else "Auth none")
    )
    return (
        f"{patient.first_last_name} | DOS {dos_str} | {chosen.plan_name} | "
        f"ID {chosen.member_id} | {auth_part} | {dob_part}"
    )


def evaluate_verification(
    patient: PatientInput,
    extracted_plans: list[PlanBenefit],
    *,
    verification_date: date,
    routing: CarrierRouting | None = None,
    vcp_submission: VcpSubmissionInfo | None = None,
    hunted_id: str | None = None,
    pre_flags: list[str] | None = None,
    raw_portal_text: str | None = None,
    primary_dob_four_digit_year: bool = False,
    tried_ids: list[str] | None = None,
) -> VerificationResult:
    """Evaluate pre-checks, VCP submission state, and extracted plans into the §4.1 JSON record."""
    effective_routing = routing or classify_carrier(patient.carrier, patient.primary_insurance_name)
    dos = patient.appointment_date or verification_date
    dos_iso = dos.isoformat()
    flags: list[str] = list(pre_flags or [])

    # Normalize SPECTERA plan names cleanly on extracted plans (§2.5 & §4.2)
    for p in extracted_plans:
        if not effective_routing.is_vsp and not p.plan_name.strip().upper().startswith("VSP"):
            p.plan_name = normalize_assignment_plan_name(p.plan_name, effective_routing)

    # 1. §3.18 Already verified in TAB with dated practice note
    skip_verified, old_staff_note = check_already_verified_state(patient)
    if skip_verified:
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=None,
            plans=[],
            status="skip_already_verified",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
        )
    if old_staff_note and "approved_with_old_staff_note" not in flags:
        flags.append("approved_with_old_staff_note")

    # 2. §0 & §1.3 Out of scope (EyeMed / Aetna / Humana Vision)
    if effective_routing.route == "out_of_scope":
        if "route_to_eyemed" not in flags:
            flags.append("route_to_eyemed")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=None,
            plans=[],
            status="out_of_scope",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
        )

    # 3. §1.3 & §3.9 Cigna / BCBS -> status: no_portal, flag: verify_by_phone
    if effective_routing.route == "no_portal":
        if "verify_by_phone" not in flags:
            flags.append("verify_by_phone")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=None,
            plans=[],
            status="no_portal",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
        )

    # 4. §3.8 Previous not-found with zero TAB changes -> skip_no_change
    if should_skip_not_found_recheck(patient) and vcp_submission is None and not extracted_plans:
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=None,
            plans=[],
            status="skip_no_change",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
        )

    # 5. §2.2 & §3.1 VSP missing ID / last 4 -> STOP, output VSP need ID note
    resolved_id = hunted_id
    if resolved_id is None and vcp_submission is None and not extracted_plans:
        resolved_id, _ = hunt_member_id(patient, effective_routing)
    if effective_routing.is_vsp and resolved_id is None and not extracted_plans and "not_submitted_in_vcp" not in flags:
        if "eyemed_check_before_text" not in flags:
            flags.append("eyemed_check_before_text")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier="VSP",
            vcp_submission=None,
            plans=[],
            status="need_id",
            tab_status=None,
            appointment_note=format_appointment_note(
                patient, [], effective_routing, verification_date, status="need_id"
            ),
            notes_column_note=format_notes_column(
                patient, [], effective_routing, status="need_id"
            ),
            flags=flags,
        )

    # 6. §0, §3.10 Stop / review blockers (Versant down, DOB mismatch, portal parse error)
    review_blockers = {
        "versant_down",
        "dob_mismatch",
        "unclassifiable_portal_result",
        "portal_error",
        "not_submitted_in_vcp",
    }
    if any(f in review_blockers for f in flags):
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=vcp_submission,
            plans=[],
            status="needs_review",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            raw_portal_text=raw_portal_text,
        )

    # 7. §2.3 & §3.2 VCP Submission Incomplete (missing employer)
    if vcp_submission is not None and vcp_submission.status.lower() == "incomplete":
        if "missing_employer" not in flags:
            flags.append("missing_employer")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=vcp_submission,
            plans=[],
            status="incomplete_missing_employer",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
        )

    # 8. §2.4 & §3.3 VCP Submission still Pending after polling window
    if vcp_submission is not None and vcp_submission.status.lower() == "pending":
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_routing.canonical_carrier,
            vcp_submission=vcp_submission,
            plans=[],
            status="pending",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
        )

    # 9. §3.15 Filter out occupational / VDT plans completely
    vision_plans = [
        p for p in extracted_plans if not is_occupational_plan(p.plan_name, p.benefit_level)
    ]

    # Effective carrier if MetLife substituted VSP (§1.3 & §3.16)
    effective_carrier = (
        "VSP" if "metlife_substituted_vsp" in flags else effective_routing.canonical_carrier
    )
    if effective_carrier == "VSP" and not effective_routing.is_vsp:
        effective_routing = classify_carrier("VSP")

    # 10. §3.7 Not found (no vision plan record at all)
    if not vision_plans:
        effective_tried = list(tried_ids or ([resolved_id] if resolved_id else []))
        if "eyemed_check_before_text" not in flags:
            flags.append("eyemed_check_before_text")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_carrier,
            vcp_submission=vcp_submission,
            plans=[],
            status="not_found",
            tab_status=None,
            appointment_note=format_appointment_note(
                patient,
                [],
                effective_routing,
                verification_date,
                status="not_found",
                tried_ids=effective_tried,
            ),
            notes_column_note=format_notes_column(
                patient, [], effective_routing, status="not_found"
            ),
            flags=flags,
            do_not_file=True,
            filing_line=format_filing_extract_line(patient, [], dos, status="not_found"),
        )

    # 11. Plan-level flags:
    #   - §2.5 / §3.11: Subscriber DOB 01/01/1900 -> confirm_primary_dob
    if any(
        p.subscriber_dob_is_default_1900 or p.subscriber_dob == date(1900, 1, 1)
        for p in vision_plans
    ):
        if "confirm_primary_dob" not in flags:
            flags.append("confirm_primary_dob")

    #   - §2.5 / §3.13: Two first names / differing portal first names across plans
    distinct_portal_fns = {
        normalize_person_name_case(p.portal_first_name)
        for p in vision_plans
        if p.portal_first_name and p.portal_first_name.strip()
    }
    for p in vision_plans:
        if has_extra_portal_first_name(patient.first_name, p.portal_first_name) or len(distinct_portal_fns) > 1:
            if p.portal_first_name:
                carrier_tag = "VSP" if effective_routing.is_vsp else p.plan_name
                note_tag = f"VCP {carrier_tag}: FN = {normalize_person_name_case(p.portal_first_name)}"
                if note_tag not in flags:
                    flags.append(note_tag)

    #   - §2.5: VCP DOB mismatch check against TAB DOB (if VCP detail DOB is present and differs)
    for p in vision_plans:
        if (
            p.verified_via == "VCP"
            and p.vcp_patient_dob is not None
            and p.vcp_patient_dob != date(1900, 1, 1)
            and p.vcp_patient_dob != patient.dob
        ):
            if "dob_mismatch" not in flags:
                flags.append("dob_mismatch")
            return VerificationResult(
                patient=patient.tab_display_name,
                dob=patient.dob_iso,
                date_of_service=dos_iso,
                carrier=effective_carrier,
                vcp_submission=vcp_submission,
                plans=[],
                status="needs_review",
                tab_status=None,
                appointment_note=None,
                notes_column_note=None,
                flags=flags,
                raw_portal_text=raw_portal_text,
            )

    #   - §2.5: Assignment-plan benefits unclear? -> assignment_lookup_needed
    for p in vision_plans:
        is_vsp_plan = effective_routing.is_vsp or p.plan_name.strip().upper().startswith("VSP")
        missing_all_materials = p.frame is None and p.sv is None and p.contacts is None
        if not is_vsp_plan and p.verified_via == "VCP" and (
            p.assignment_details_unclear
            or (p.exam.eligible and (p.exam.copay is None or missing_all_materials))
        ):
            if "assignment_lookup_needed" not in flags:
                flags.append("assignment_lookup_needed")

    # 12. Dec 14 rule: ANY VCP "VSP not eligible" (with or without next_eligible date) triggers Eyefinity.
    #     Safety check: if Eyefinity has NOT been run yet, mark needs_review rather than concluding not_eligible from VCP alone.
    if (
        effective_routing.is_vsp
        and all(not p.exam.eligible and p.verified_via == "VCP" for p in vision_plans)
        and "eyefinity_checked" not in flags
    ):
        if "eyefinity_fallback_required" not in flags:
            flags.append("eyefinity_fallback_required")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier="VSP",
            vcp_submission=vcp_submission,
            plans=vision_plans,
            status="needs_review",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            raw_portal_text=raw_portal_text,
        )

    # Guard: never silently guess E0 when an eligible exam is missing its copay
    if any(p.exam.eligible and p.exam.copay is None for p in vision_plans):
        if "missing_exam_copay" not in flags:
            flags.append("missing_exam_copay")
        return VerificationResult(
            patient=patient.tab_display_name,
            dob=patient.dob_iso,
            date_of_service=dos_iso,
            carrier=effective_carrier,
            vcp_submission=vcp_submission,
            plans=vision_plans,
            status="needs_review",
            tab_status=None,
            appointment_note=None,
            notes_column_note=None,
            flags=flags,
            raw_portal_text=raw_portal_text,
        )

    # Remove internal bookkeeping marker from external output flags if present
    flags = [f for f in flags if f != "eyefinity_checked"]

    any_exam_eligible = any(p.exam.eligible for p in vision_plans)
    status = "eligible" if any_exam_eligible else "not_eligible"
    tab_status = "Approved" if any_exam_eligible else "Declined"
    if status == "not_eligible" and "eyemed_check_before_text" not in flags:
        flags.append("eyemed_check_before_text")

    # Rule 5: Flag genuinely missing/unknown segments on eligible VCP plans
    if status == "eligible":
        for p in vision_plans:
            if not p.exam.eligible or p.verified_via != "VCP":
                continue
            is_vsp_plan = effective_routing.is_vsp or p.plan_name.strip().upper().startswith("VSP")
            if is_vsp_plan and p.exam.reimbursement is None and "missing_exam_reimbursement" not in flags:
                flags.append("missing_exam_reimbursement")
            if (p.frame is None or (p.frame.allowance is None and p.frame.next_eligible is None)) and "missing_frame" not in flags:
                flags.append("missing_frame")
            if (p.sv is None or (p.sv.copay is None and p.sv.next_eligible is None)) and "missing_sv" not in flags:
                flags.append("missing_sv")
            if (p.contacts is None or (p.contacts.allowance is None and p.contacts.next_eligible is None)) and "missing_cls" not in flags:
                flags.append("missing_cls")
            if not is_vsp_plan:
                if p.cl_fit is None or format_cle_token(p.cl_fit) is None:
                    if "missing_cle" not in flags:
                        flags.append("missing_cle")
                    if "assignment_lookup_needed" not in flags:
                        flags.append("assignment_lookup_needed")
                if not (p.auth_id or "").strip() and "missing_auth_id" not in flags:
                    flags.append("missing_auth_id")
            if not (p.member_id or "").strip() and "missing_member_id" not in flags:
                flags.append("missing_member_id")

    # Use VCP submission date if available, else verification_date (§4.2: "verification date (the VCP submission date)")
    note_verif_date = verification_date
    if vcp_submission and vcp_submission.submitted_at:
        try:
            note_verif_date = date.fromisoformat(vcp_submission.submitted_at[:10])
        except ValueError:
            note_verif_date = verification_date

    appt_note = format_appointment_note(
        patient,
        vision_plans,
        effective_routing,
        note_verif_date,
        status=status,
        primary_dob_four_digit_year=primary_dob_four_digit_year,
        flags=flags,
    )
    notes_col = format_notes_column(
        patient,
        vision_plans,
        effective_routing,
        status=status,
    )
    filing_line = format_filing_extract_line(
        patient,
        vision_plans,
        dos,
        status=status,
    )

    return VerificationResult(
        patient=patient.tab_display_name,
        dob=patient.dob_iso,
        date_of_service=dos_iso,
        carrier=effective_carrier,
        vcp_submission=vcp_submission,
        plans=vision_plans,
        status=status,
        tab_status=tab_status,
        appointment_note=appt_note,
        notes_column_note=notes_col,
        flags=flags,
        do_not_file=(status != "eligible"),
        filing_line=filing_line,
    )
