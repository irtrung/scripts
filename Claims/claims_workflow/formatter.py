"""Exact §4 markdown report renderer for claims-filed-YYYY-MM-DD.md."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from .models import ClaimsRunReport, FiledClaimOutcome


def _fmt_short_date(dt: date | None) -> str:
    if dt is None:
        return "Unknown"
    return f"{dt.strftime('%b')} {dt.day}"


def _fmt_header_date(dt: date) -> str:
    return f"{dt.strftime('%a %b')} {dt.day}, {dt.year}"


def _fmt_money(amount: Decimal) -> str:
    if amount == amount.to_integral_value():
        return f"${int(amount)}"
    return f"${amount:.2f}"


def _fmt_money_2dp(amount: Decimal) -> str:
    return f"${amount:.2f}"


def _render_claims_table(
    claims: list[FiledClaimOutcome],
    *,
    include_plan_col: bool,
) -> list[str]:
    lines: list[str] = []
    if include_plan_col:
        lines.append(
            "| # | Patient | DOS | Exam | Plan | EyeMed claim | Ref | Group | Auth | POS Ins / Member / Write-off |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|---|")
    else:
        lines.append(
            "| # | Patient | DOS | Exam | EyeMed claim | Ref | Group | Auth | POS Ins / Member / Write-off |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|")

    for idx, c in enumerate(claims, start=1):
        group_col = f"{c.group_id} {c.group_label}".strip() if c.group_label else c.group_id
        if c.voided_claim_number:
            group_col = f"{group_col} (voided {c.voided_claim_number}, resubmitted)".strip()
        pos_col = (
            f"{_fmt_money(c.pos_insurance)} / {_fmt_money(c.pos_member)} / {_fmt_money(c.pos_write_off)}"
        )
        if include_plan_col:
            lines.append(
                f"| {idx} | {c.patient_name} | {_fmt_short_date(c.dos)} | {c.exam_code} | "
                f"{c.plan_carrier} | {c.claim_number} | {c.ref_number} | {group_col} | {c.auth} | {pos_col} |"
            )
        else:
            lines.append(
                f"| {idx} | {c.patient_name} | {_fmt_short_date(c.dos)} | {c.exam_code} | "
                f"{c.claim_number} | {c.ref_number} | {group_col} | {c.auth} | {pos_col} |"
            )
    return lines


def render_claims_report(report: ClaimsRunReport) -> str:
    """Render a ClaimsRunReport into the exact §4 markdown audit format (quota omitted)."""
    lines: list[str] = []

    # 4.1 Header (no quota line per operator decision #2)
    lines.append(
        f"# EyeMed Assignment Claims Filed + Payments Recorded — {_fmt_header_date(report.run_date)}"
    )
    lines.append("")
    time_part = f", {report.time_window}" if report.time_window else ""
    lines.append(
        f"Provider: {report.provider.display_name} — {report.provider.address}. "
        f"{report.run_type}{time_part}. All work on claims.eyemedvisioncare.com (EyeMed), "
        "luxotticavisioncareportal.com (VCP), and revolutionehr.com, with saved logins."
    )
    lines.append("")

    pass1 = [c for c in report.filed_claims if c.pass_number == 1]
    pass2 = [c for c in report.filed_claims if c.pass_number != 1]
    total_filed = len(report.filed_claims)
    auth_verified_count = sum(
        1 for c in report.filed_claims if c.authorized_verified
    ) + sum(1 for a in report.already_filed if a.authorized_verified)
    total_paid_amount = sum(
        (p.rev_payment_entered for p in report.payments_recorded),
        start=Decimal("0.00"),
    )

    # 4.2 Totals
    lines.append("## Totals")
    lines.append(
        f"- Claims filed in this run: {total_filed} ({len(pass1)} in pass 1, {len(pass2)} in pass 2). "
        "All show Pending Payment on EyeMed."
    )
    lines.append(
        f"- Rev invoices authorized in this run: {auth_verified_count} (verified after reload)."
    )
    lines.append(
        f"- Payments recorded in Rev: {len(report.payments_recorded)} claims, "
        f"{_fmt_money_2dp(total_paid_amount)} total. "
        f"All {len(report.payments_recorded)} invoices now PAID, $0.00 balance."
    )
    pc = report.paid_check
    if pc.prior_assignment_total > 0:
        paid_phrase = (
            f"None of the {pc.prior_assignment_total}"
            if pc.prior_assignment_paid_count == 0
            else f"{pc.prior_assignment_paid_count} of the {pc.prior_assignment_total}"
        )
        prior_dt = f" {pc.prior_assignment_date}" if pc.prior_assignment_date else ""
        verb = "is" if pc.prior_assignment_paid_count <= 1 else "are"
        lines.append(
            f"- {paid_phrase} assignment claims filed{prior_dt} {verb} Paid yet."
        )
    lines.append("")

    # 4.3 Claims filed — pass 1 & pass 2
    if pass1:
        dos_label = f" (DOS {report.pass1_dos_range})" if report.pass1_dos_range else ""
        lines.append(f"## Claims filed — pass 1{dos_label}")
        lines.append(
            "Exam $100, diagnosis H52.13, Gender [Female / Rev match], Relation [Self / subscriber], "
            "Auth 1 for VSP unless noted."
        )
        lines.append("")
        lines.extend(_render_claims_table(pass1, include_plan_col=False))
        lines.append("")
        auth_p1 = [
            f"{c.rev_invoice_number} {c.patient_name.split(',')[0]}"
            for c in pass1
            if c.authorized_verified and c.rev_invoice_number
        ]
        if auth_p1:
            lines.append(f"Rev invoices authorized (pass 1): {', '.join(auth_p1)}.")
            lines.append("")

    if pass2:
        dos_label = f" (DOS {report.pass2_dos_range})" if report.pass2_dos_range else ""
        lines.append(f"## Claims filed — pass 2{dos_label}")
        lines.append(
            "Exam $100, diagnosis H52.13, Gender [Female / Rev match], Relation [Self / subscriber], "
            "Auth 1 for VSP unless noted."
        )
        lines.append("")
        lines.extend(_render_claims_table(pass2, include_plan_col=True))
        lines.append("")
        auth_p2 = [
            f"{c.rev_invoice_number} {c.patient_name.split(',')[0]}"
            for c in pass2
            if c.authorized_verified and c.rev_invoice_number
        ]
        if auth_p2:
            lines.append(f"Rev invoices authorized (pass 2): {', '.join(auth_p2)}.")
            lines.append("")

    # 4.4 Payments recorded in RevolutionEHR
    lines.append("## Payments recorded in RevolutionEHR")
    if report.payments_recorded:
        distinct_dates = sorted({p.payment_date for p in report.payments_recorded})
        if len(distinct_dates) == 1:
            pay_date = _fmt_short_date(distinct_dates[0])
            lines.append(
                f"One Eyemed insurance payment, {_fmt_money_2dp(total_paid_amount)} total, "
                f"payment date {pay_date}, method Check, no check number. "
                "Each invoice verified PAID with $0.00 balance after posting."
            )
        else:
            batch_parts = []
            for dt in distinct_dates:
                dt_items = [p for p in report.payments_recorded if p.payment_date == dt]
                dt_total = sum((p.rev_payment_entered for p in dt_items), start=Decimal("0.00"))
                batch_parts.append(
                    f"{_fmt_short_date(dt)} ({len(dt_items)} invoices, {_fmt_money_2dp(dt_total)})"
                )
            lines.append(
                f"{len(distinct_dates)} combined Eyemed insurance payments ({', '.join(batch_parts)}), "
                f"{_fmt_money_2dp(total_paid_amount)} total, method Check, no check number. "
                "Each invoice verified PAID with $0.00 balance after posting."
            )
        lines.append("")
        lines.append(
            "| EyeMed claim | Patient | DOS | EyeMed paid | Member resp | Rev invoice | Rev payment entered | Balance after |"
        )
        lines.append("|---|---|---|---|---|---|---|---|")
        ten_dollar_notes: list[str] = []
        for p in report.payments_recorded:
            lines.append(
                f"| {p.claim_number} | {p.patient_name} | {_fmt_short_date(p.dos)} | "
                f"{_fmt_money_2dp(p.eyemed_paid)} | {_fmt_money_2dp(p.member_resp)} | "
                f"{p.invoice_summary} | {_fmt_money_2dp(p.rev_payment_entered)} | "
                f"{_fmt_money_2dp(p.balance_after)} |"
            )
            if p.within_ten_dollar_note:
                ten_dollar_notes.append(p.within_ten_dollar_note)
        for note in ten_dollar_notes:
            lines.append("")
            lines.append(note)
    else:
        lines.append("No payments recorded in this run.")
    lines.append("")

    # 4.5 Paid check
    lines.append("## Paid check (EyeMed Claim Search, claims page only)")
    prior_phrase = (
        f"None of the {pc.prior_assignment_total}"
        if pc.prior_assignment_paid_count == 0
        else f"{pc.prior_assignment_paid_count} of the {pc.prior_assignment_total}"
    )
    prior_dt = f" {pc.prior_assignment_date}" if pc.prior_assignment_date else ""
    lines.append(
        f"- Assignment Claim tab, status Paid ({pc.assignment_paid_total} total): "
        f'filter "{pc.assignment_filter_prefix}" returned {pc.assignment_filter_count} records. '
        f"{prior_phrase} assignment claims filed{prior_dt} is Paid yet."
    )
    lines.append(
        f"- Claim Number tab (100 most recent EyeMed-plan claims): "
        f"{pc.claim_number_paid_count} Paid, {pc.claim_number_pending_count} Pending Payment, "
        f"{pc.claim_number_adjusted_count} Adjusted. Only the {pc.matched_posted_count} claims above "
        "matched an active Authorized Eyemed invoice by patient + DOS, so only those "
        f"{pc.matched_posted_count} were posted. The other {pc.unmatched_paid_count} Paid claims "
        f"had no matching Authorized Rev invoice in the {pc.authorized_export_range or 'current'} "
        "Authorized export — no payment recorded for them."
    )
    lines.append("")

    # 4.6 Flag sections
    for flag in report.flags:
        lines.append(f"## FLAG — {flag.title}")
        if flag.summary:
            lines.append(flag.summary)
        for detail in flag.details:
            lines.append(f"- {detail}")
        lines.append("")

    # 4.7 Errors / not filed
    lines.append("## Errors / not filed")
    if report.errors:
        for err in report.errors:
            lines.append(
                f"- {err.patient_name} ({err.plan}, DOS {_fmt_short_date(err.dos)}, "
                f"Rev {err.rev_invoice_number}, {_fmt_money_2dp(err.amount)}): claim created under "
                f"group {err.group_id}, Ref {err.ref_number}, but EyeMed returned the exact error "
                f'"{err.error_text}" at the {err.step_name} step. Not retried in this run. '
                f"Claim remains {err.claim_status}; Rev invoice left {err.rev_status}."
            )
    else:
        lines.append("- No claims errored in this run.")
    lines.append("")

    # 4.8 Deviations / variances
    lines.append("## Deviations / variances to note (not corrected in this run)")
    if report.deviations:
        for dev in report.deviations:
            claim_part = f" ({dev.claim_number})" if dev.claim_number else ""
            lines.append(f"- {dev.patient_name}{claim_part}: {dev.message}")
    else:
        lines.append("- None.")
    lines.append("")

    # 4.9 Already filed — verified
    lines.append("## Already filed — verified (not filed in this run)")
    if report.already_filed:
        for item in report.already_filed:
            entry_info = (
                f", entry date {_fmt_short_date(item.entry_date)}" if item.entry_date else ""
            )
            lines.append(
                f"- {item.patient_name} (DOS {_fmt_short_date(item.dos)}, {item.status}{entry_info}) "
                f"— {item.claim_number}, Member ID {item.member_id}, Rev {item.rev_invoice_number}."
            )
    else:
        lines.append("- None.")
    lines.append("")

    # 4.10 Still open
    lines.append("## Still open")
    if report.still_open:
        for open_item in report.still_open:
            lines.append(f"- {open_item.message}")
    else:
        lines.append("- None.")
    lines.append("")

    # Planned actions for --dry-run-live
    if report.is_dry_run or report.dry_run_actions:
        lines.append("## Planned actions (dry-run-live — no writes performed)")
        if report.dry_run_actions:
            for act in report.dry_run_actions:
                dos_part = f" (DOS {_fmt_short_date(act.dos)})" if act.dos else ""
                lines.append(
                    f"- [{act.stage}] `{act.action}` — {act.patient_name}{dos_part}: {act.summary}"
                )
        else:
            lines.append("- No write actions planned.")
        lines.append("")

    # Skipped per ignore list (§3.1, kept separate from Flag and Deviations)
    if report.skipped_ignore:
        lines.append("## Skipped per ignore list")
        for skipped in report.skipped_ignore:
            inv_part = f", Rev {skipped.rev_invoice_number}" if skipped.rev_invoice_number else ""
            dos_part = f", DOS {skipped.dos}" if skipped.dos else ""
            ctx_part = f" [{skipped.context}]" if skipped.context else ""
            lines.append(
                f"- {skipped.patient_name or '(by invoice)'}{dos_part}{inv_part}{ctx_part}: "
                f"skipped per ignore list ({skipped.reason})"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
