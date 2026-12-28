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


@bp.route("/api/module/BRN01/cell/save", methods=["POST"])
@login_required
def brn01_cell_save():
    perms = _get_perms()
    if not _can_edit(perms):
        return jsonify({"error": "No edit permission for BRN01"}), 403

    data = request.get_json(silent=True) or {}
    berth_used = (data.get("berth_used") or "").strip()
    route_used = (data.get("route_used") or "").strip()
    cargo_type = (data.get("cargo_type") or "").strip()
    cargo_category = (data.get("cargo_category") or "").strip()
    tph = data.get("tph")
    username = session.get("username") or "unknown"

    try:
        model.upsert_cell_cargo_norm(
            berth_used=berth_used,
            route_used=route_used,
            cargo_type=cargo_type,
            cargo_category=cargo_category,
            tph=tph,
            username=username,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    payload = model.get_matrix_data(
        berth_filter=(data.get("berth_filter") or "").strip() or None,
        route_filter=(data.get("route_filter") or "").strip() or None,
    )
    payload["permissions"] = perms
    return jsonify(payload)


@bp.route("/api/module/BRN01/cell/delete", methods=["POST"])
@login_required
def brn01_cell_delete():
    perms = _get_perms()
    if not perms or not (perms.get("can_delete") or perms.get("can_edit")):
        return jsonify({"error": "No delete/edit permission for BRN01"}), 403

    data = request.get_json(silent=True) or {}
    berth_used = (data.get("berth_used") or "").strip()
    route_used = (data.get("route_used") or "").strip()
    cargo_type = (data.get("cargo_type") or "").strip()
    cargo_category = (data.get("cargo_category") or "").strip()
    username = session.get("username") or "unknown"

    try:
        deleted = model.delete_cell_cargo_norm(
            berth_used=berth_used,
            route_used=route_used,
            cargo_type=cargo_type,
            cargo_category=cargo_category,
            username=username,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    payload = model.get_matrix_data(
        berth_filter=(data.get("berth_filter") or "").strip() or None,
        route_filter=(data.get("route_filter") or "").strip() or None,
    )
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
    berths = payload["berths"]
    routes = payload["routes"]
    cells = payload["cells"]

    wb = Workbook()
    ws = wb.active
    ws.title = "Berth Route Norms"

    thin = Side(style="thin", color="334155")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    berth_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

    hdr_berth = ws.cell(row=1, column=1, value="Berth Used")
    hdr_berth.font = Font(name="Calibri", size=11, bold=True)
    hdr_berth.fill = hdr_fill
    hdr_berth.alignment = Alignment(horizontal="center", vertical="center")
    hdr_berth.border = border

    for idx, rt in enumerate(routes, start=2):
        c = ws.cell(row=1, column=idx, value=rt["route_name"])
        c.font = Font(name="Calibri", size=11, bold=True)
        c.fill = hdr_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws.row_dimensions[1].height = 24

    for r_idx, b in enumerate(berths, start=2):
        b_name = b["berth_name"]
        b_cell = ws.cell(row=r_idx, column=1, value=b_name)
        b_cell.font = Font(name="Calibri", size=10, bold=True)
        b_cell.fill = berth_fill
        b_cell.alignment = Alignment(horizontal="center", vertical="center")
        b_cell.border = border

        max_lines = 1
        b_map = cells.get(b_name, {})
        for c_idx, rt in enumerate(routes, start=2):
            entries = b_map.get(rt["route_name"], [])
            text = "\n".join(f"{e['cargo_type']}, {e['cargo_category']}, {e['tph']}" for e in entries)
            max_lines = max(max_lines, len(entries) or 1)
            cell = ws.cell(row=r_idx, column=c_idx, value=text or "-")
            cell.font = Font(name="Calibri", size=10)
            cell.alignment = Alignment(horizontal="left" if entries else "center", vertical="top", wrap_text=True)
            cell.border = border

        ws.row_dimensions[r_idx].height = max(22, max_lines * 15)

    ws.column_dimensions["A"].width = 14
    for c_idx in range(2, len(routes) + 2):
        ws.column_dimensions[get_column_letter(c_idx)].width = 24

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Berth_Route_Norms.xlsx"},
    )
