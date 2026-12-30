from functools import wraps
import io

from flask import Blueprint, render_template, request, jsonify, session, redirect, url_for, Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from database import get_user_permissions
from . import model

bp = Blueprint("BRN01", __name__, template_folder=".")

MODULE_CODE = "BRN01"
MODULE_INFO = {
    "code": MODULE_CODE,
    "name": "Berth Route Norms",
    "table": "operation_berth_route_norms",
}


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
    return get_user_permissions(session.get("user_id"), MODULE_CODE)


def _can_edit(perms):
    return bool(perms and (perms.get("can_edit") or perms.get("can_add")))


@bp.route("/module/BRN01/")
@login_required
def brn01_index():
    perms = _get_perms()
    if not perms or not perms.get("can_read"):
        return render_template("no_access.html"), 403
    return render_template("brn01.html", username=session.get("username"), permissions=perms)


@bp.route("/api/module/BRN01/data", methods=["GET"])
@login_required
def brn01_data():
    perms = _get_perms()
    if not perms or not perms.get("can_read"):
        return jsonify({"error": "No read permission for BRN01"}), 403

    berth = request.args.get("berth", "").strip()
    route = request.args.get("route", "").strip()
    payload = model.get_matrix_data(berth_filter=berth or None, route_filter=route or None)
    payload["permissions"] = perms
    return jsonify(payload)


@bp.route("/api/module/BRN01/save", methods=["POST"])
@login_required
def brn01_save():
    perms = _get_perms()
    if not _can_edit(perms):
        return jsonify({"error": "No edit permission for BRN01"}), 403

    data = request.get_json(silent=True) or {}
    username = session.get("username") or "unknown"

    if isinstance(data.get("rows"), list):
        updated = model.save_matrix_rows(data["rows"], username=username)
        payload = model.get_matrix_data(
            berth_filter=(data.get("berth_filter") or "").strip() or None,
            route_filter=(data.get("route_filter") or "").strip() or None,
        )
        payload["permissions"] = perms
        payload["updated_count"] = updated
        return jsonify(payload)

    berth_used = (data.get("berth_used") or "").strip()
    route_used = (data.get("route_used") or "").strip()
    cargo_values = data.get("cargo_values")
    if not berth_used or not route_used or not isinstance(cargo_values, dict):
        return jsonify({"error": "Provide rows[] or berth_used, route_used, cargo_values."}), 400

    try:
        row_id = model.save_berth_route_cargo_values(
            berth_used=berth_used,
            route_used=route_used,
            cargo_values=cargo_values,
            username=username,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    payload = model.get_matrix_data(
        berth_filter=(data.get("berth_filter") or "").strip() or None,
        route_filter=(data.get("route_filter") or "").strip() or None,
    )
    payload["permissions"] = perms
    payload["saved_id"] = row_id
    return jsonify(payload)


@bp.route("/api/module/BRN01/add", methods=["POST"])
@login_required
def brn01_add():
    perms = _get_perms()
    if not _can_edit(perms):
        return jsonify({"error": "No add permission for BRN01"}), 403

    data = request.get_json(silent=True) or {}
    berth_used = (data.get("berth_used") or "").strip()
    route_used = (data.get("route_used") or "").strip()
    username = session.get("username") or "unknown"

    try:
        new_id = model.add_berth_route(berth_used, route_used, username=username)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    payload = model.get_matrix_data(
        berth_filter=(data.get("berth_filter") or "").strip() or None,
        route_filter=(data.get("route_filter") or "").strip() or None,
    )
    payload["permissions"] = perms
    payload["new_id"] = new_id
    return jsonify(payload), 201


@bp.route("/api/module/BRN01/delete", methods=["POST"])
@login_required
def brn01_delete():
    perms = _get_perms()
    if not perms or not perms.get("can_delete"):
        return jsonify({"error": "No delete permission for BRN01"}), 403

    data = request.get_json(silent=True) or {}
    row_id = data.get("id")
    if not row_id:
        return jsonify({"error": "id is required"}), 400

    deleted = model.delete_berth_route_row(row_id)
    if not deleted:
        return jsonify({"error": "Row not found"}), 404

    payload = model.get_matrix_data()
    payload["permissions"] = perms
    payload["deleted_count"] = deleted
    return jsonify(payload)


@bp.route("/api/module/BRN01/excel", methods=["GET"])
@login_required
def brn01_excel():
    perms = _get_perms()
    if not perms or not perms.get("can_read"):
        return jsonify({"error": "No read permission for BRN01"}), 403

    berth = request.args.get("berth", "").strip() or None
    route = request.args.get("route", "").strip() or None
    payload = model.get_matrix_data(berth_filter=berth, route_filter=route)
    groups = payload["cargo_groups"]
    rows = payload["rows"]

    wb = Workbook()
    ws = wb.active
    ws.title = "Berth Route Norms"

    thin = Side(style="thin", color="334155")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    subhdr_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")

    ws.merge_cells("A1:A2")
    ws["A1"] = "Berth Used"
    ws.merge_cells("B1:B2")
    ws["B1"] = "Route Used"

    col_cursor = 3
    flat_cols = []
    for grp in groups:
        cats = grp["categories"]
        if not cats:
            continue
        start_col = col_cursor
        end_col = col_cursor + len(cats) - 1
        if end_col > start_col:
            ws.merge_cells(start_row=1, start_column=start_col, end_row=1, end_column=end_col)
        top_cell = ws.cell(row=1, column=start_col, value=grp["cargo_type"])
        top_cell.font = Font(name="Calibri", size=11, bold=True)
        top_cell.fill = hdr_fill
        top_cell.alignment = Alignment(horizontal="center", vertical="center")

        for cat in cats:
            sub_cell = ws.cell(row=2, column=col_cursor, value=cat)
            sub_cell.font = Font(name="Calibri", size=10, bold=True)
            sub_cell.fill = subhdr_fill
            sub_cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            flat_cols.append((grp["cargo_type"], cat))
            col_cursor += 1

    total_cols = max(2, col_cursor - 1)
    for r_idx in (1, 2):
        for c_idx in range(1, total_cols + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.border = border
            if c_idx <= 2:
                cell.fill = hdr_fill
                cell.font = Font(name="Calibri", size=11, bold=True)
                cell.alignment = Alignment(horizontal="center", vertical="center")

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 28

    start_row = 3
    idx = 0
    while idx < len(rows):
        berth_name = rows[idx]["berth_used"]
        span_end = idx
        while span_end + 1 < len(rows) and rows[span_end + 1]["berth_used"] == berth_name:
            span_end += 1

        excel_start = start_row + idx
        excel_end = start_row + span_end

        for offset in range(idx, span_end + 1):
            r_data = rows[offset]
            excel_r = start_row + offset
            ws.cell(row=excel_r, column=1, value=berth_name).alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(row=excel_r, column=2, value=r_data["route_used"]).alignment = Alignment(horizontal="left", vertical="center")

            cvals = r_data.get("cargo_values") or {}
            for c_offset, (ctype, ccat) in enumerate(flat_cols):
                val = (cvals.get(ctype) or {}).get(ccat)
                cell = ws.cell(row=excel_r, column=3 + c_offset, value=val if val is not None else "-")
                cell.alignment = Alignment(horizontal="center", vertical="center")

            for c_idx in range(1, total_cols + 1):
                c = ws.cell(row=excel_r, column=c_idx)
                c.font = Font(name="Calibri", size=10)
                c.border = border
            ws.row_dimensions[excel_r].height = 20

        if excel_end > excel_start:
            ws.merge_cells(start_row=excel_start, start_column=1, end_row=excel_end, end_column=1)

        idx = span_end + 1

    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 20
    for c_idx in range(3, total_cols + 1):
        ws.column_dimensions[get_column_letter(c_idx)].width = 14

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Berth_Route_Norms.xlsx"},
    )
