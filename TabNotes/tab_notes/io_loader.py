"""JSON loader and writer for TAB Notes input (§4.1) and output (§4.2) records."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import (
    NsRsFlag,
    PatientFlags,
    SameDayCancelFlag,
    TabNoteInput,
    TabNoteOutput,
    TabState,
    TextSentRecord,
    VerificationRecord,
    WithPatientFlag,
)


def _parse_verification(raw: dict[str, Any] | None) -> VerificationRecord | None:
    if not raw:
        return None
    return VerificationRecord(
        status=str(raw.get("status", "needs_review")).strip(),
        carrier=raw.get("carrier"),
        appointment_note=raw.get("appointment_note"),
        notes_column_note=raw.get("notes_column_note"),
        tab_status=raw.get("tab_status"),
        source=raw.get("source"),
        materials_only=bool(raw.get("materials_only", False)),
    )


def _parse_tab_state(raw: dict[str, Any] | None) -> TabState | None:
    if not raw:
        return None
    return TabState(
        appointment_status=str(raw.get("appointment_status") or "Confirmed"),
        symptoms_text=str(raw.get("symptoms_text") or ""),
        patient_notes_text=str(raw.get("patient_notes_text") or ""),
        notes_column_text=raw.get("notes_column_text"),
        primary_insurance_name=raw.get("primary_insurance_name"),
        member_number=raw.get("member_number"),
        group_number=raw.get("group_number"),
        ssn_last4=raw.get("ssn_last4"),
        intake_forms=raw.get("intake_forms"),
        text_pref=raw.get("text_pref"),
        text_number=raw.get("text_number"),
        phone_number=raw.get("phone_number"),
        two_way_text=raw.get("two_way_text"),
        mail=raw.get("mail"),
        street_address=raw.get("street_address"),
        will_use_insurance=raw.get("will_use_insurance"),
        insurance_status=raw.get("insurance_status"),
        in_check_column=bool(raw.get("in_check_column", False)),
        has_finished_button=bool(raw.get("has_finished_button", True)),
        dif_email_available=bool(raw.get("dif_email_available", True)),
        dif_text_available=bool(raw.get("dif_text_available", True)),
        audit_history=[str(x) for x in (raw.get("audit_history") or [])],
        last_audit_timestamp=raw.get("last_audit_timestamp"),
        raw_page_text=raw.get("raw_page_text"),
    )


def _parse_flags(raw: dict[str, Any] | list[str] | None) -> PatientFlags:
    if not raw:
        return PatientFlags()
    if isinstance(raw, list):
        raw = {str(item): True for item in raw if isinstance(item, str)}

    with_raw = raw.get("with_patient")
    with_flag = (
        WithPatientFlag(
            initials=str(with_raw["initials"]),
            time=str(with_raw["time"]),
            unsure=bool(with_raw.get("unsure", False)),
        )
        if isinstance(with_raw, dict) and with_raw.get("initials") and with_raw.get("time")
        else None
    )

    texts_sent = [
        TextSentRecord(
            code=str(t["code"]),
            date=t.get("date"),
            time=str(t["time"]),
        )
        for t in (raw.get("texts_sent") or [])
        if isinstance(t, dict) and t.get("code") and t.get("time")
    ]

    cancel_raw = raw.get("same_day_cancel")
    cancel_flag = (
        SameDayCancelFlag(
            action=str(cancel_raw["action"]),
            at_time=str(cancel_raw["at_time"]),
            new_date=cancel_raw.get("new_date"),
            cancel_date=cancel_raw.get("cancel_date"),
        )
        if isinstance(cancel_raw, dict) and cancel_raw.get("action") and cancel_raw.get("at_time")
        else None
    )

    ns_raw = raw.get("ns_rs")
    ns_flag = (
        NsRsFlag(
            type=str(ns_raw["type"]),
            confirmed=bool(ns_raw.get("confirmed", True)),
            came_in_since=bool(ns_raw.get("came_in_since", False)),
            move_immediately=bool(ns_raw.get("move_immediately", False)),
            from_staff_notes=bool(ns_raw.get("from_staff_notes", True)),
            date=ns_raw.get("date"),
        )
        if isinstance(ns_raw, dict) and ns_raw.get("type")
        else None
    )

    known_flag_keys = {
        "rev_duplicate", "duplicate_file_names", "id_mismatch", "tab_member_id",
        "portal_member_id", "check_dob_copay", "out_of_state_address",
        "eyemed_checked", "materials_only", "needs_exam_oop_confirmation",
        "lee", "needs_lee_check", "together_group", "with_patient", "texts_sent",
        "same_day_cancel", "ns_rs", "oop_confirmed_by_text",
        "subscriber_dob_default_1900", "portal_first_name_note", "is_medi_cal",
        "is_recheck", "extra_flags",
    }
    propagated_extra: list[str] = [str(x) for x in (raw.get("extra_flags") or [])]
    for k, v in raw.items():
        if k in known_flag_keys or not v:
            continue
        if k.startswith("missing_") or k in {
            "assignment_lookup_needed",
            "blank_tab_insurer_check_other_carriers",
        }:
            if k not in propagated_extra:
                propagated_extra.append(k)

    return PatientFlags(
        rev_duplicate=bool(raw.get("rev_duplicate", False)),
        duplicate_file_names=[str(x) for x in (raw.get("duplicate_file_names") or [])],
        id_mismatch=bool(raw.get("id_mismatch", False)),
        tab_member_id=raw.get("tab_member_id"),
        portal_member_id=raw.get("portal_member_id"),
        check_dob_copay=bool(raw.get("check_dob_copay", False)),
        out_of_state_address=bool(raw.get("out_of_state_address", False)),
        eyemed_checked=bool(raw.get("eyemed_checked", False)),
        materials_only=bool(raw.get("materials_only", False)),
        needs_exam_oop_confirmation=bool(raw.get("needs_exam_oop_confirmation", False)),
        lee=raw.get("lee"),
        needs_lee_check=bool(raw.get("needs_lee_check", False)),
        together_group=list(raw["together_group"]) if raw.get("together_group") else None,
        with_patient=with_flag,
        texts_sent=texts_sent,
        same_day_cancel=cancel_flag,
        ns_rs=ns_flag,
        oop_confirmed_by_text=bool(raw.get("oop_confirmed_by_text", False)),
        subscriber_dob_default_1900=bool(raw.get("subscriber_dob_default_1900", False)),
        portal_first_name_note=raw.get("portal_first_name_note"),
        is_medi_cal=bool(raw.get("is_medi_cal", False)),
        is_recheck=bool(raw.get("is_recheck", False)),
        extra_flags=propagated_extra,
    )


def parse_input_record(raw: dict[str, Any]) -> TabNoteInput:
    """Parse one §4.1 JSON dict (or flat Eyemed/Assignment output dict) into a TabNoteInput."""
    verif_raw = raw.get("verification")
    if verif_raw is None and "status" in raw:
        source_guess = raw.get("source")
        if not source_guess:
            source_guess = "assignment" if "vcp_submission" in raw else "eyemed"
        carrier_guess = raw.get("carrier")
        if not carrier_guess and "search" in raw:
            carrier_guess = "EM"
        verif_raw = {
            "status": raw.get("status"),
            "carrier": carrier_guess,
            "appointment_note": raw.get("appointment_note"),
            "notes_column_note": raw.get("notes_column_note"),
            "tab_status": raw.get("tab_status"),
            "source": source_guess,
            "materials_only": raw.get("materials_only", False),
        }

    verification = _parse_verification(verif_raw)
    tab_state = _parse_tab_state(raw.get("tab_state"))
    flags = _parse_flags(raw.get("flags"))
    if raw.get("eyemed_checked"):
        flags.eyemed_checked = True
    if verification and verification.source == "eyemed":
        flags.eyemed_checked = True
    if verification and "em not found" in (verification.appointment_note or "").lower():
        flags.eyemed_checked = True
    if verification and verification.materials_only:
        flags.materials_only = True

    appt_date = str(raw.get("appointment_date") or raw.get("date_of_service") or "").strip()
    appt_time = str(raw.get("appointment_time") or "").strip()
    raw_exam = str(raw.get("exam_type") or "").strip().upper()
    if not raw_exam and appt_time and tab_state is not None:
        raw_exam = "NP"

    return TabNoteInput(
        patient=str(raw["patient"]).strip(),
        dob=str(raw.get("dob") or "").strip(),
        appointment_date=appt_date,
        appointment_time=appt_time,
        exam_type=raw_exam,
        verification=verification,
        tab_state=tab_state,
        flags=flags,
        verification_date=raw.get("verification_date") or raw.get("date_of_service"),
    )


def load_inputs(path: str | Path) -> list[TabNoteInput]:
    """Load a list of §4.1 patient input records from a JSON file."""
    src = Path(path)
    payload = json.loads(src.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        if "patients" in payload and isinstance(payload["patients"], list):
            items = payload["patients"]
        else:
            items = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError(f"Unsupported JSON root type in {src}: {type(payload).__name__}")
    return [parse_input_record(item) for item in items]


def write_outputs_json(outputs: list[TabNoteOutput], path: str | Path) -> None:
    """Write §4.2 output records to JSON."""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(
        json.dumps([o.to_dict() for o in outputs], indent=2) + "\n",
        encoding="utf-8",
    )
