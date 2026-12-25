from datetime import date, datetime
from functools import wraps
import io

from flask import render_template, request, jsonify, session, redirect, url_for, Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

from .. import bp
from database import get_user_permissions
from ..daily_ops.views import _fetch_mbc_status
from .model import (
    STANDARD_MBC_STATUSES,
    normalize_report_date,
    extract_base_mbc_name,
    sort_mbc_status_rows,
    reconcile_mbc_status_overrides,
    upsert_mbc_status_overrides,
    delete_mbc_status_override,
)


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def _get_perms():
    if session.get("is_admin"):
        return {"can_read": 1, "can_add": 1, "can_edit": 1, "can_delete": 1}
    return get_user_permissions(session.get("user_id"), "RP01")


def _can_edit(perms):
    return bool(perms and (perms.get("can_edit") or perms.get("can_add")))


def _build_mbc_status_payload(report_date):
    """Combine daily_ops MBC status rows with stored overrides for report_date."""
    live_rows = _fetch_mbc_status(report_date, apply_overrides=False)
    overrides = reconcile_mbc_status_overrides(report_date, live_rows)

    combined = []
    seen_bases = set()

    for r in live_rows:
        base_name = (r.get("base_mbc_name") or extract_base_mbc_name(r.get("mbc_name"))).strip()
        base_key = base_name.upper()
        seen_bases.add(base_key)

        auto_status = (r.get("mbc_status") or "").strip()
        ov = overrides.get(base_key)
        effective_status = (ov.get("mbc_status") or auto_status).strip() if ov else auto_status
        updated_at = ov.get("updated_at") if ov else None

        combined.append({
            "base_mbc_name": base_name,
            "mbc_name": (r.get("mbc_name") or base_name).strip(),
            "auto_status": auto_status,
            "mbc_status": effective_status,
            "original_status": (ov.get("original_status") or auto_status).strip() if ov else auto_status,
            "is_edited": bool(ov),
            "updated_by": ov.get("updated_by") if ov else None,
            "updated_at": updated_at.strftime("%d-%m-%Y %H:%M") if isinstance(updated_at, datetime) else (str(updated_at) if updated_at else None),
        })

    for base_key, ov in overrides.items():
        if base_key in seen_bases:
            continue
        updated_at = ov.get("updated_at")
        combined.append({
            "base_mbc_name": (ov.get("base_mbc_name") or "").strip(),
            "mbc_name": (ov.get("mbc_name") or ov.get("base_mbc_name") or "").strip(),
            "auto_status": (ov.get("original_status") or "NA").strip(),
            "mbc_status": (ov.get("mbc_status") or "").strip(),
            "original_status": (ov.get("original_status") or "NA").strip(),
            "is_edited": True,
            "updated_by": ov.get("updated_by"),
            "updated_at": updated_at.strftime("%d-%m-%Y %H:%M") if isinstance(updated_at, datetime) else (str(updated_at) if updated_at else None),
        })

    sorted_rows = sort_mbc_status_rows(combined)
    edited_count = sum(1 for row in sorted_rows if row.get("is_edited"))

    return {
        "report_date": report_date.strftime("%Y-%m-%d"),
        "rows": sorted_rows,
        "statuses": STANDARD_MBC_STATUSES,
        "total_count": len(sorted_rows),
        "edited_count": edited_count,
    }


@bp.route("/module/RP01/mbc-status/")
@login_required
def mbc_status_index():
    perms = _get_perms()
    if not perms or not perms.get("can_read"):
        return render_template("no_access.html"), 403
    return render_template(
        "mbc_status/mbc_status.html",
        username=session.get("username"),
        permissions=perms,
        today=date.today().strftime("%Y-%m-%d"),
    )


@bp.route("/api/module/RP01/mbc-status/data", methods=["GET"])
@login_required
def mbc_status_data():
    perms = _get_perms()
    if not perms or not perms.get("can_read"):
        return jsonify({"error": "No read permission for RP01"}), 403

    date_str = request.args.get("report_date") or date.today().strftime("%Y-%m-%d")
    report_date = normalize_report_date(date_str)
    if not report_date:
        return jsonify({"error": "Invalid report_date. Expected YYYY-MM-DD."}), 400

    payload = _build_mbc_status_payload(report_date)
    payload["can_edit"] = _can_edit(perms)
    return jsonify(payload)


@bp.route("/api/module/RP01/mbc-status/save", methods=["POST"])
@login_required
def mbc_status_save():
    perms = _get_perms()
    if not _can_edit(perms):
        return jsonify({"error": "No edit permission for RP01"}), 403

    data = request.get_json(silent=True) or {}
    report_date = normalize_report_date(data.get("report_date"))
    if not report_date:
        return jsonify({"error": "Invalid report_date. Expected YYYY-MM-DD."}), 400

    rows = data.get("rows")
    if not isinstance(rows, list):
        return jsonify({"error": "rows must be a list"}), 400

    username = session.get("username") or "unknown"
    result = upsert_mbc_status_overrides(report_date, rows, username=username)

    payload = _build_mbc_status_payload(report_date)
    payload["can_edit"] = True
    payload["saved_count"] = result["saved"]
    payload["deleted_count"] = result["deleted"]
    return jsonify(payload)


@bp.route("/api/module/RP01/mbc-status/reset", methods=["POST"])
@login_required
def mbc_status_reset():
    perms = _get_perms()
    if not _can_edit(perms):
        return jsonify({"error": "No edit permission for RP01"}), 403

    data = request.get_json(silent=True) or {}
    report_date = normalize_report_date(data.get("report_date"))
    if not report_date:
        return jsonify({"error": "Invalid report_date. Expected YYYY-MM-DD."}), 400

    base_mbc_name = (data.get("base_mbc_name") or "").strip() or None
    username = session.get("username") or "unknown"
    deleted = delete_mbc_status_override(report_date, base_mbc_name=base_mbc_name, username=username)

    payload = _build_mbc_status_payload(report_date)
    payload["can_edit"] = True
    payload["deleted_count"] = deleted
    return jsonify(payload)


@bp.route("/api/module/RP01/mbc-status/excel", methods=["GET"])
@login_required
def mbc_status_excel():
    perms = _get_perms()
    if not perms or not perms.get("can_read"):
        return jsonify({"error": "No read permission for RP01"}), 403

    date_str = request.args.get("report_date") or date.today().strftime("%Y-%m-%d")
    report_date = normalize_report_date(date_str)
    if not report_date:
        return jsonify({"error": "Invalid report_date. Expected YYYY-MM-DD."}), 400

    payload = _build_mbc_status_payload(report_date)

    wb = Workbook()
    ws = wb.active
    ws.title = "MBC Status"

    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    title_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    header_fill = PatternFill(start_color="D9EAF7", end_color="D9EAF7", fill_type="solid")
    edited_fill = PatternFill(start_color="FEF9C3", end_color="FEF9C3", fill_type="solid")

    ws.merge_cells("A1:F1")
    title_cell = ws["A1"]
    title_cell.value = f"MBC Status Report — {report_date.strftime('%d-%m-%Y')}"
    title_cell.font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    title_cell.fill = title_fill
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    headers = ["Sr.", "MBC Name", "Status", "Daily Ops Status", "Source", "Updated By / At"]
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=2, column=col_idx, value=header)
        cell.font = Font(name="Calibri", size=11, bold=True, color="1E293B")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center" if col_idx in (1, 5) else "left", vertical="center")
        cell.border = border
    ws.row_dimensions[2].height = 22

    for idx, row in enumerate(payload["rows"], start=1):
        r_idx = idx + 2
        source_label = "Edited" if row.get("is_edited") else "Daily Ops"
        updated_meta = ""
        if row.get("is_edited"):
            parts = [p for p in (row.get("updated_by"), row.get("updated_at")) if p]
            updated_meta = " • ".join(parts)

        values = [
            idx,
            row.get("mbc_name") or "",
            row.get("mbc_status") or "",
            row.get("auto_status") or "",
            source_label,
            updated_meta,
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=r_idx, column=col_idx, value=val)
            cell.font = Font(name="Calibri", size=10, bold=(col_idx == 2))
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if col_idx in (1, 5) else "left",
                vertical="center",
            )
            if row.get("is_edited"):
                cell.fill = edited_fill
        ws.row_dimensions[r_idx].height = 20

    widths = [6, 36, 36, 34, 14, 28]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + idx)].width = width

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"MBC_Status_{report_date.strftime('%d_%m_%Y')}.xlsx"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
