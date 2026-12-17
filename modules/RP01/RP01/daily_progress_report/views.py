import openpyxl
from openpyxl.utils import column_index_from_string
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
import io
from flask import request, jsonify
from openpyxl.styles import PatternFill

import json
from ..daily_ops.views import _compute_fy_throughput
from ..daily_ops.model import fy_label
from ..port_overview.views import _cumulative_by_type, BASELINE_TILL_MAR_2026

from flask import Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
import io
from datetime import datetime, date, timedelta
from decimal import Decimal
from flask import (
    current_app,
    render_template,
    request,
    session,
    redirect,
    url_for,
    jsonify
)

from functools import wraps

from .. import bp
from database import get_db, get_cursor

_thin = Side(style='thin', color='C7CDD4')

_bdr = Border(
    left=_thin,
    right=_thin,
    top=_thin,
    bottom=_thin
)

thin_border = Border(
    left=Side(style='thin'),
    right=Side(style='thin'),
    top=Side(style='thin'),
    bottom=Side(style='thin')
)

_ctr = Alignment(
    horizontal='center',
    vertical='center',
    wrap_text=True
)

_left = Alignment(
    horizontal='left',
    vertical='center',
    wrap_text=True
)

_TITLE_FILL = 'F6F8FB'
_HEADER_FILL = 'EEF4FB'
_BODY_FILL = 'FFFFFF'
_TOTAL_FILL = 'E9EEF5'
_TEXT = '2C3E50'


def _fill(hex_color):

    return PatternFill(
        'solid',
        fgColor=hex_color
    )


def _parse_flexible_dt(raw, out_fmt):
    """Parse a stored timestamp string that may or may not include
    seconds/microseconds, and format it for display.

    Several tables store timestamps as free text (not real timestamp
    columns), and different rows have ended up with different levels
    of precision ("...T07:35" vs "...T07:35:00" vs "...T07:35:00.123").
    A fixed-format strptime blows up on whichever variant it wasn't
    written for, which throws inside the endpoint, makes the whole
    API call return success:false, and the frontend then silently
    skips rendering that entire report section. Always use this
    helper instead of a bare strptime() on these text columns.
    """
    if not raw:
        return ''
    s = str(raw).replace('T', ' ').strip()
    for f in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            return datetime.strptime(s, f).strftime(out_fmt)
        except ValueError:
            continue
    try:
        return datetime.strptime(s[:16], '%Y-%m-%d %H:%M').strftime(out_fmt)
    except ValueError:
        return s


def _font(
    bold=False,
    size=11,
    color='000000'
):

    return Font(
        name='Calibri',
        bold=bold,
        size=size,
        color=color
    )
def _cell(
    ws,
    row,
    col,
    value='',
    bold=False,
    fill_color='FFFFFF',
    align=_ctr,
    font_color='000000'
):

    cell = ws.cell(row, col, value)

    cell.font = _font(
        bold=bold,
        color=font_color
    )

    cell.fill = _fill(fill_color)

    cell.alignment = align

    cell.border = _bdr

    return cell
yellow_fill = PatternFill(
    start_color='FFFF00',
    end_color='FFFF00',
    fill_type='solid'
)

heading_font = Font(
    bold=True,
    size=14
)

sub_heading_font = Font(
    bold=True,
    size=11
)

# =========================================================
# LOGIN REQUIRED
# =========================================================

def login_required(f):

    @wraps(f)
    def decorated(*args, **kwargs):

        if 'user_id' not in session:
            return redirect(url_for('login'))

        return f(*args, **kwargs)

    return decorated


# =========================================================
# INDEX PAGE
# =========================================================

@bp.route(
    '/module/RP01/daily_progress_report/',
    endpoint='daily_progress_report_index'
)
@login_required
def daily_progress_report_index():

    return render_template(
        'daily_progress_report/daily_progress_report.html',
        username=session.get('username')
    )


# =========================================================
# DAILY PROGRESS REPORT API
# =========================================================

@bp.route(
    '/api/module/RP01/daily_progress_report',
    methods=['GET']
)

# Assumed already available in your project:
# from your_auth_module import login_required
# from your_db_module import get_db, get_cursor


@login_required
def daily_progress_report_data():

    report_date = request.args.get('report_date')

    print("\n========== DPR API START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:
        return jsonify({
            "success": False,
            "message": "Report date required"
        })

    conn = get_db()
    cur = get_cursor(conn)

    try:
        # ─────────────────────────────────────────────────────────────
        # REPORT WINDOW:
        #   A "report date" covers a 24-hour operational window ending
        #   at 08:00 on the selected date (i.e. 08:00 previous day ->
        #   08:00 selected day). window_end / window_start define that
        #   boundary and are used (instead of the raw date string) for
        #   all timestamp comparisons below.
        #
        # COLUMN MAPPING:
        #   ldud_anchorage.anchored            : anchorage arrival time
        #   ldud_anchorage.discharge_started   : discharge start time
        #   ldud_anchorage.discharge_commenced : misnamed column — it
        #                                        actually stores the
        #                                        DISCHARGE COMPLETED
        #                                        datetime.
        #
        # FILTER LOGIC:
        #   - Vessel's discharge must have STARTED before window_end.
        #   - Vessel must either still be discharging (no completion
        #     time yet) OR have COMPLETED at/after window_start (i.e.
        #     completed inside this reporting window), OR have an open
        #     barge line (no completed_discharge_berth / cast_off_berth)
        #     that keeps it "active" for this report regardless of date.
        #
        # SEQUENCE:
        #   Vessels are ordered purely chronologically by discharge
        #   start time — NOT by completed/in-progress status. A vessel
        #   that started discharging earlier always ranks higher,
        #   whether or not it has since completed.
        # ─────────────────────────────────────────────────────────────

        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year,
            report_dt.month,
            report_dt.day,
            8, 0, 0
        )

        window_start = window_end - timedelta(hours=24)

        query = """

        SELECT
            lh.id,
            lh.vessel_name,
            vcd.cargo_name,
            vcd.bl_quantity,
            first_anchor.arrived_mfl,
            first_anchor.arrived_mbpt,
            first_anchor.discharge_started,
            last_anchor.discharge_completed AS discharge_commenced

        FROM ldud_header lh

        LEFT JOIN LATERAL (

            SELECT
                STRING_AGG(
                    cargo_name,
                    ' + '
                    ORDER BY cargo_name
                ) AS cargo_name,

                SUM(bl_qty) AS bl_quantity

            FROM (

                SELECT
                    TRIM(cargo_name) AS cargo_name,
                    SUM(COALESCE(bl_quantity, 0)) AS bl_qty
                FROM vcn_cargo_declaration
                WHERE vcn_id = lh.vcn_id
                GROUP BY TRIM(cargo_name)

            ) cargo

        ) vcd ON TRUE

        LEFT JOIN LATERAL (

            SELECT
                MIN(
                    CASE
                        WHEN anchorage_name ILIKE '%%PLA%%'
                        THEN anchored
                    END
                ) AS arrived_mfl,

                MIN(
                    CASE
                        WHEN anchorage_name NOT ILIKE '%%PLA%%'
                        THEN anchored
                    END
                ) AS arrived_mbpt,

                MIN(discharge_started) AS discharge_started

            FROM ldud_anchorage
            WHERE ldud_id = lh.id

        ) first_anchor ON TRUE

        LEFT JOIN LATERAL (
            SELECT MIN(start_time) AS min_start
            FROM ldud_vessel_operations
            WHERE ldud_id = lh.id
        ) ops ON TRUE

        LEFT JOIN LATERAL (

            SELECT
                CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM ldud_anchorage x
                        WHERE x.ldud_id = lh.id
                        AND x.discharge_started IS NOT NULL
                        AND x.discharge_commenced IS NULL
                    )
                    THEN NULL
                    ELSE MAX(discharge_commenced)
                END AS discharge_completed

            FROM ldud_anchorage
            WHERE ldud_id = lh.id

        ) last_anchor ON TRUE

        WHERE
            (first_anchor.discharge_started IS NOT NULL OR ops.min_start IS NOT NULL)
            AND COALESCE(
                LEAST(first_anchor.discharge_started, ops.min_start::timestamp),
                first_anchor.discharge_started,
                ops.min_start::timestamp
            ) < %s

            AND (
                last_anchor.discharge_completed IS NULL
                OR last_anchor.discharge_completed >= %s
                OR EXISTS (
                    SELECT 1
                    FROM ldud_barge_lines b
                    WHERE b.ldud_id = lh.id
                    AND (
                        b.completed_discharge_berth IS NULL
                        OR b.cast_off_berth IS NULL
                    )
                )
            )

        ORDER BY
            UPPER(TRIM(lh.vessel_name)),
            lh.id

        """

        print("\nEXECUTING QUERY:")
        print(query)

        print("\nQUERY PARAMS:")
        print(window_end, window_start)

        cur.execute(
            query,
            (
                window_end,
                window_start
            )
        )

        rows = cur.fetchall()

        seq_map = {}

        for index, row in enumerate(rows, start=1):
            seq_map[row["id"]] = index

        print("SEQ MAP:", seq_map)

        print("\nTOTAL ROWS FETCHED:")
        print(len(rows))

        data = []

        for row in rows:

            print("\nROW:")
            print(row)

            vessel_name = row['vessel_name'] or ""
            cargo_name = row['cargo_name'] or ""
            bl_quantity = row['bl_quantity'] or ""

            arrived_mfl_raw = row['arrived_mfl']
            arrived_mbpt_raw = row['arrived_mbpt']

            # Actual discharge start
            discharge_start_raw = row['discharge_started']

            # Actual discharge completed (aliased from the misnamed column)
            discharge_completed_raw = row['discharge_commenced']

            arrived_mfl = (
                arrived_mfl_raw.strftime('%d-%m-%Y %H:%M')
                if arrived_mfl_raw else ""
            )

            arrived_mbpt = (
                arrived_mbpt_raw.strftime('%d-%m-%Y %H:%M')
                if arrived_mbpt_raw else ""
            )

            discharge_commenced = (
                discharge_start_raw.strftime('%d-%m-%Y %H:%M')
                if discharge_start_raw else ""
            )

            # Pre-Berthing Delay — fall back to the MbPT arrival time if
            # the vessel never anchored at MFL/PLA at all
            arrival_for_delay = arrived_mfl_raw or arrived_mbpt_raw

            pre_berthing_delay = ""
            if discharge_start_raw and arrival_for_delay:
                delay = discharge_start_raw - arrival_for_delay
                total_hours = round(delay.total_seconds() / 3600, 2)
                total_hours = max(total_hours, 0)
                pre_berthing_delay = f"{total_hours} Hrs"

            # Discharge Completed — only show the timestamp if completion
            # actually falls inside this report's 08:00-to-08:00 window
            discharge_completed = ""
            if discharge_completed_raw and window_start <= discharge_completed_raw < window_end:
                discharge_completed = discharge_completed_raw.strftime('%d-%m-%Y %H:%M')

            print("VESSEL:", vessel_name)
            print("CARGO:", cargo_name)
            print("BL:", bl_quantity)
            print("ARRIVED MFL:", arrived_mfl)
            print("ARRIVED MBPT:", arrived_mbpt)
            print("DISCHARGE COMMENCED:", discharge_commenced)
            print("PRE BERTHING DELAY:", pre_berthing_delay)
            print("DISCHARGE COMPLETED:", discharge_completed)

            data.append({
                "vessel_seq": seq_map[row["id"]],
                "vessel_name": vessel_name,
                "cargo_name": cargo_name,
                "bl_quantity": bl_quantity,
                "arrived_mfl": arrived_mfl,
                "arrived_mbpt": arrived_mbpt,
                "discharge_commenced": discharge_commenced,
                "pre_berthing_delay": pre_berthing_delay,
                "discharge_completed": discharge_completed
            })

        print("\nFINAL JSON DATA:")
        print(data)

        print("\n========== DPR API END ==========\n")

        return jsonify({
            "success": True,
            "data": data
        })

    except Exception as e:
        print("\n========== DPR ERROR ==========")
        print(str(e))
        print("========== DPR ERROR END ==========\n")

        return jsonify({
            "success": False,
            "message": str(e)
        })

    finally:
        cur.close()
        conn.close()


@bp.route(
    '/api/module/RP01/monthly_cargo_report',
    methods=['GET']
)
@login_required
def monthly_cargo_report():

    report_date = request.args.get('report_date')

    print("\n========== MONTHLY REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:
        return jsonify({"success": False, "message": "Report date required"})

    conn = get_db()
    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year, report_dt.month, report_dt.day, 8, 0, 0
        )
        window_start = window_end - timedelta(hours=24)
        cutoff_date = (report_dt - timedelta(days=1)).strftime('%Y-%m-%d')

        def format_hrs_to_hms(hours):
            """Convert decimal hours (e.g. 13.75) to 'H:MM:SS' string."""
            if hours is None:
                return "-"
            total_seconds = int(round(hours * 3600))
            h = total_seconds // 3600
            m = (total_seconds % 3600) // 60
            s = total_seconds % 60
            return f"{h}:{m:02d}:{s:02d}"

        query = """
        WITH vessel_order AS (
            SELECT
                lh.id,
                lh.vcn_id,
                lh.vessel_name,
                COALESCE(
                    first_anchor.discharge_started,
                    ops.min_start::timestamp
                ) AS discharge_started,
                last_anchor.discharge_completed,

                CASE
                    WHEN last_anchor.discharge_completed IS NOT NULL
                    THEN 0
                    ELSE 1
                END AS sort_order,

                ROW_NUMBER() OVER (
                    ORDER BY
                        COALESCE(
                            first_anchor.discharge_started,
                            ops.min_start::timestamp
                        ),
                        lh.id
                ) AS vessel_seq

            FROM ldud_header lh

            LEFT JOIN LATERAL (
                SELECT MIN(discharge_started) AS discharge_started
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
            ) first_anchor ON TRUE

            LEFT JOIN LATERAL (
                SELECT MIN(start_time) AS min_start
                FROM ldud_vessel_operations
                WHERE ldud_id = lh.id
            ) ops ON TRUE

            -- FIX: A vessel can have several ldud_anchorage rows (one per
            -- hold/leg). The old version took MAX(discharge_commenced)
            -- across any leg that already had a completion value, which
            -- closed the vessel off as soon as ONE leg finished, even
            -- while other legs were still actively being discharged.
            -- That premature "discharge_completed" date then cut off
            -- later daily cargo rows (blank qty) and broke the W/W Hrs
            -- math (0:00:00), because both use this value as a cutoff.
            --
            -- Fix: only treat the vessel as "completed" once EVERY leg
            -- that has started also has a completion timestamp. If any
            -- leg is still open, discharge_completed = NULL (still in
            -- progress) for the whole vessel. This mirrors the logic
            -- already used correctly in daily_progress_report_data().
            LEFT JOIN LATERAL (
                SELECT
                    CASE
                        WHEN EXISTS (
                            SELECT 1
                            FROM ldud_anchorage x
                            WHERE x.ldud_id = lh.id
                            AND x.discharge_started IS NOT NULL
                            AND x.discharge_commenced IS NULL
                        )
                        THEN NULL
                        ELSE MAX(discharge_commenced)
                    END AS discharge_completed
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
            ) last_anchor ON TRUE

            WHERE
                (first_anchor.discharge_started IS NOT NULL OR ops.min_start IS NOT NULL)
                AND COALESCE(
                    first_anchor.discharge_started,
                    ops.min_start::timestamp
                ) < %s
                AND (
                    last_anchor.discharge_completed IS NULL
                    OR last_anchor.discharge_completed >= %s
                    OR EXISTS (
                        SELECT 1
                        FROM ldud_barge_lines b
                        WHERE b.ldud_id = lh.id
                        AND (
                            b.completed_discharge_berth IS NULL
                            OR b.cast_off_berth IS NULL
                        )
                    )
                )
        ),

        vessel_list AS (
            SELECT DISTINCT
                vo.id,
                vo.vcn_id,
                vo.vessel_name,
                vo.vessel_seq,
                vo.sort_order,
                vo.discharge_started,
                vo.discharge_completed,
                TRIM(vcd.cargo_name) AS cargo_name
            FROM vessel_order vo
            LEFT JOIN vcn_cargo_declaration vcd
                ON vcd.vcn_id = vo.vcn_id
        )

        SELECT
            vl.id,
            vl.vcn_id,
            vl.vessel_name,
            vl.cargo_name,
            vl.vessel_seq,
            vl.sort_order,
            vl.discharge_started,
            vl.discharge_completed,

            DATE(lco.start_time) AS cargo_date,
            TO_CHAR(DATE(lco.start_time), 'DD-MM-YYYY') AS day_label,

            COALESCE(SUM(lco.quantity),0) AS total_qty

        FROM vessel_list vl

        LEFT JOIN ldud_vessel_operations lco
    ON lco.ldud_id = vl.id
   AND LOWER(TRIM(lco.cargo_name)) = LOWER(TRIM(vl.cargo_name))
   AND DATE(lco.start_time) <= %s::date
   AND (
        vl.discharge_completed IS NULL
        OR DATE(lco.start_time) <= DATE(vl.discharge_completed)
   )

        GROUP BY
            vl.id,
            vl.vcn_id,
            vl.vessel_name,
            vl.cargo_name,
            vl.vessel_seq,
            vl.sort_order,
            vl.discharge_started,
            vl.discharge_completed,
            DATE(lco.start_time)

        ORDER BY
            vl.vessel_seq,
            vl.cargo_name,
            DATE(lco.start_time)
        """

        cur.execute(
            query,
            (
                window_end,
                window_start,
                cutoff_date
            )
        )
        rows = cur.fetchall()

        # NOTE: Total MV is no longer sourced from lueu_lines.
        # It is now derived from the vessel quantities actually shown on the UI
        # (see cumulative calculation further below, after report_data is built).

        # --- Combined BL + Discharged + Balance, computed directly in SQL per vcn_id ---
        vcn_ids = list({r["vcn_id"] for r in rows if r["vcn_id"]})

        bl_map = {}

        if vcn_ids:
            cur.execute("""
                SELECT
                    vcn_id,
                    COALESCE(SUM(bl_quantity), 0) AS total_bl
                FROM vcn_cargo_declaration
                WHERE vcn_id = ANY(%s)
                GROUP BY vcn_id
            """, (vcn_ids,))

            for r in cur.fetchall():
                bl_map[r["vcn_id"]] = float(r["total_bl"])

        # --- Fetch delay windows (Mother Vessel Agent / Force Majeure / MBP) ---
        # NOTE: ldud_delays has no FK to vessel_delay_types, so we join on name (TRIMmed).
        # type mapping:
        #   MOTHER VESSEL ACCOUNT -> "Mother Vessel Agent"
        #   FORCE MAJEURE         -> "Force Majeure"
        #   MbPT                  -> "MBP"
        ldud_ids = list({row["id"] for row in rows})

        delay_map = {}  # { ldud_id: [ (start_dt, end_dt), ... ] }

        if ldud_ids:
            cur.execute("""
    SELECT
    d.ldud_id,
    d.start_datetime,
    d.end_datetime,
    d.crane_number,
    vdt.type AS delay_type
    FROM ldud_delays d
    JOIN vessel_delay_types vdt
        ON TRIM(LOWER(vdt.name)) = TRIM(LOWER(d.delay_name))
    WHERE d.ldud_id = ANY(%s)
      AND vdt.type IN (
            'MOTHER VESSEL ACCOUNT',
            'FORCE MAJEURE',
            'MbPT'
      )
      AND d.start_datetime IS NOT NULL
      AND d.end_datetime IS NOT NULL
""", (ldud_ids,))

            for r in cur.fetchall():
                try:
                    d_start = datetime.fromisoformat(r["start_datetime"])
                    d_end = datetime.fromisoformat(r["end_datetime"])
                except (ValueError, TypeError):
                    continue

                # Count number of cranes from values like:
                # "1", "1, 2", "2, 3, 4", "1, 2, 3, 4"

                crane_str = (r["crane_number"] or "").strip()

                if crane_str:
                    crane_count = len([
                        c.strip()
                        for c in crane_str.split(",")
                        if c.strip()
                    ])
                else:
                    crane_count = 0

                print(f"Crane Number: {crane_str} -> Crane Count: {crane_count}")

                delay_map.setdefault(
                    r["ldud_id"],
                    []
                ).append(
                    (
                        d_start,
                        d_end,
                        crane_count
                    )
                )

        print("\nTOTAL ROWS:", len(rows))
        print("VCN IDS:", vcn_ids)
        print("BL MAP:", bl_map)
        print("DELAY MAP:", delay_map)

        report_data = {}

        for row in rows:
            vessel_name          = row['vessel_name']       or '-'
            cargo_name           = row['cargo_name']        or '-'
            vessel_seq           = row['vessel_seq']
            sort_order           = row['sort_order']
            discharge_started    = row['discharge_started']
            discharge_completed  = row['discharge_completed']

            key = f"{row['id']}"

            if key not in report_data:
                bl_qty = bl_map.get(row["vcn_id"], 0)

                report_data[key] = {
                    "ldud_id": row["id"],
                    "vessel_name": vessel_name,
                    "cargo_names": [],
                    "vessel_seq": vessel_seq,
                    "sort_order": sort_order,
                    "discharge_started": discharge_started,
                    "discharge_completed_dt": discharge_completed,
                    "discharge_completed": str(discharge_completed) if discharge_completed else "",

                    "bl_quantity": bl_qty,
                    "discharged_quantity": 0,
                    "balance_on_board": 0,

                    "daily_data": {}
                }
            if cargo_name != "-":
                if cargo_name not in report_data[key]["cargo_names"]:
                    report_data[key]["cargo_names"].append(cargo_name)

            if row["day_label"]:
                day = row["day_label"]

                if day not in report_data[key]["daily_data"]:
                    report_data[key]["daily_data"][day] = {
                        "date_day": day,
                        "cargo_name": "",
                        "total_qty": 0,
                        "ww_hrs": "-",
                        "total_mv": 0  # filled in later via cumulative calculation
                    }

                report_data[key]["daily_data"][day]["total_qty"] += float(row["total_qty"] or 0)

        # Collect all recorded days across vessels and generate continuous sequence
        all_recorded_days = set()
        for vessel in report_data.values():
            for day_key in vessel["daily_data"].keys():
                all_recorded_days.add(day_key)

        if all_recorded_days:
            sorted_days = sorted(
                all_recorded_days,
                key=lambda s: datetime.strptime(s, "%d-%m-%Y")
            )
            start_dt = datetime.strptime(sorted_days[0], "%d-%m-%Y").date()
            end_dt = datetime.strptime(sorted_days[-1], "%d-%m-%Y").date()

            full_days_seq = []
            curr_dt = start_dt
            while curr_dt <= end_dt:
                full_days_seq.append(curr_dt.strftime("%d-%m-%Y"))
                curr_dt += timedelta(days=1)
        else:
            full_days_seq = []

        for vessel in report_data.values():

            # Fill missing sequential dates with 0 qty
            for day in full_days_seq:
                if day not in vessel["daily_data"]:
                    vessel["daily_data"][day] = {
                        "date_day": day,
                        "cargo_name": "",
                        "total_qty": 0,
                        "ww_hrs": "-",
                        "total_mv": 0
                    }

            vessel["cargo_name"] = " + ".join(sorted(vessel["cargo_names"]))

            vessel["daily_data"] = [vessel["daily_data"][d] for d in full_days_seq]

            total_discharged = sum(
                float(d["total_qty"] or 0)
                for d in vessel["daily_data"]
            )

            vessel["discharged_quantity"] = total_discharged

            vessel["balance_on_board"] = max(
                vessel["bl_quantity"] - total_discharged,
                0
            )

            # ---------- W/W HRS CALCULATION ----------
            # Window for a given day_label D is 8:00 AM (D) -> 8:00 AM (D+1)
            d_start = vessel["discharge_started"]
            d_end = vessel["discharge_completed_dt"]  # None if still discharging
            vessel_id = vessel["ldud_id"]
            vessel_delays = delay_map.get(vessel_id, [])

            total_ww_hours = 0.0

            for day in vessel["daily_data"]:

                day_win_start = datetime.strptime(
                    day["date_day"], "%d-%m-%Y"
                ).replace(
                    hour=8,
                    minute=0,
                    second=0,
                    microsecond=0
                )

                day_win_end = day_win_start + timedelta(hours=24)

                if d_start is None or day_win_end <= d_start or (d_end and day_win_start >= d_end):
                    day["ww_hrs"] = "-"
                    day["total_delay"] = "-"
                    continue

                # ---------------- Gross Working Hours ----------------
                gross_start = max(d_start, day_win_start)
                gross_end = min(d_end, day_win_end) if d_end else day_win_end

                gross_hours = max(
                    (gross_end - gross_start).total_seconds() / 3600,
                    0
                )
                gross_hours = min(gross_hours, 24)

                if gross_hours <= 0:
                    day["ww_hrs"] = "-"
                    day["total_delay"] = "-"
                    continue
                # ---------------- Total Delay Hours ----------------
                deduction_hours = 0.0

                for delay_start, delay_end, crane_count in vessel_delays:

                    if not delay_start or not delay_end:
                        continue

                    overlap_start = max(delay_start, day_win_start)
                    overlap_end = min(delay_end, day_win_end)

                    if overlap_end <= overlap_start:
                        continue

                    overlap_hours = (
                        overlap_end - overlap_start
                    ).total_seconds() / 3600

                    # Crane-wise adjustment
                    if crane_count == 1:
                        adjusted_hours = overlap_hours / 4

                    elif crane_count == 2:
                        adjusted_hours = overlap_hours / 2

                    elif crane_count == 3:
                        adjusted_hours = overlap_hours * 3 / 4

                    else:       # 4 cranes
                        adjusted_hours = overlap_hours

                    deduction_hours += adjusted_hours

                # Do not allow deduction greater than gross working hours
                deduction_hours = min(deduction_hours, gross_hours)

                day["total_delay"] = format_hrs_to_hms(deduction_hours)

                ww_hours = gross_hours - deduction_hours

                total_ww_hours += ww_hours

                day["ww_hrs"] = format_hrs_to_hms(ww_hours)

            # TOTAL W/W Hours
            vessel["ww_hrs_total"] = (
                format_hrs_to_hms(total_ww_hours)
                if total_ww_hours > 0
                else "-"
            )

            # ---------- AVG DISCHARGE RATE PWWD ----------
            # = total discharged quantity / total W/W hours
            if total_ww_hours > 0:
                vessel["avg_discharge_rate"] = round(total_discharged / total_ww_hours, 2)*24
            else:
                vessel["avg_discharge_rate"] = 0

            del vessel["cargo_names"]
            del vessel["discharge_started"]
            del vessel["discharge_completed_dt"]
            del vessel["ldud_id"]

               # ==================================================================
        # TOTAL MV
        # Source: ldud_vessel_operations
        #
        # The Date / Day shown in the report is used directly.
        #
        # Example:
        #   08-09-2026 -> quantity from 08-09-2026
        #   09-09-2026 -> quantity from 09-09-2026
        #
        # start_time is TEXT, therefore it is converted to timestamp.
        # ==================================================================

        mv_map = {}

        # Get all dates displayed in the report
        report_days = sorted({
            datetime.strptime(
                day["date_day"],
                "%d-%m-%Y"
            ).date()
            for vessel in report_data.values()
            for day in vessel["daily_data"]
        })

        print("\n========== FETCHING TOTAL MV ==========")
        print("REPORT DAYS:", report_days)

        for report_day in report_days:

            # Exact calendar date
            day_start = datetime.combine(
                report_day,
                datetime.min.time()
            )

            day_end = day_start + timedelta(days=1)

            print("\n----------------------------------------")
            print("TOTAL MV DATE:", report_day)
            print("DAY START:", day_start)
            print("DAY END:", day_end)

            # ==============================================================
            # Fetch Total MV from ldud_vessel_operations
            #
            # start_time is TEXT.
            #
            # LEFT 5 characters after date gives:
            #   YYYY-MM-DD
            #
            # We compare the DATE portion directly.
            #
            # This avoids timestamp-format problems and works for:
            #   2026-05-27T00:00
            #   2026-05-27T00:00:00
            #   2026-05-27 00:00
            # ==============================================================

            cur.execute("""
                SELECT
                    COALESCE(SUM(quantity), 0) AS total_mv
                FROM ldud_vessel_operations
                WHERE NULLIF(TRIM(start_time), '') IS NOT NULL
                  AND TRIM(start_time)::date = %s
            """, (
                report_day,
            ))

            result = cur.fetchone()

            total_mv = float(
                result["total_mv"] or 0
            )

            date_key = report_day.strftime("%d-%m-%Y")

            mv_map[date_key] = total_mv

            print(
                "TOTAL MV FROM ldud_vessel_operations:",
                date_key,
                "=>",
                total_mv
            )

        print("\n========== TOTAL MV MAP ==========")
        print(mv_map)

        # ==================================================================
        # Assign Total MV to each daily row
        # ==================================================================

        for vessel in report_data.values():

            for day in vessel["daily_data"]:

                date_key = day["date_day"]

                day["total_mv"] = mv_map.get(
                    date_key,
                    0
                )

                print(
                    "DATE:",
                    date_key,
                    "| TOTAL MV:",
                    day["total_mv"]
                )

        # ==================================================================
        # SORT FINAL DATA
        # ==================================================================

        final_data = sorted(
            report_data.values(),
            key=lambda x: x["vessel_seq"]
        )

        # Sort daily data by date and cargo
        for item in final_data:

            item["daily_data"].sort(
                key=lambda d: (
                    datetime.strptime(
                        d["date_day"],
                        "%d-%m-%Y"
                    ),
                    d["cargo_name"]
                )
            )

        # ==================================================================
        # FINAL DEBUG OUTPUT
        # ==================================================================

        print(
            "\nFINAL DATA COUNT:",
            len(final_data)
        )

        for item in final_data:

            print(
                f"[seq={item['vessel_seq']}]"
                f"[sort_order={item['sort_order']}]"
                f"[discharge_completed={item['discharge_completed']}]",
                item['vessel_name'],
                item['cargo_name'],
                "BL:",
                item['bl_quantity'],
                "Discharged:",
                item['discharged_quantity'],
                "Balance:",
                item['balance_on_board'],
                "WW Total:",
                item['ww_hrs_total'],
                "Avg Rate:",
                item['avg_discharge_rate']
            )

            for d in item['daily_data']:

                print(
                    "   ",
                    d['date_day'],
                    "qty:",
                    d['total_qty'],
                    "ww_hrs:",
                    d['ww_hrs'],
                    "total_mv:",
                    d['total_mv']
                )

        print(
            "\n========== MONTHLY REPORT END ==========\n"
        )

        return jsonify({
            "success": True,
            "data": final_data
        })

    except Exception as e:

        import traceback
        traceback.print_exc()

        print(
            "\n========== MONTHLY REPORT ERROR =========="
        )

        print(str(e))

        print(
            "========== ERROR END ==========\n"
        )

        return jsonify({
            "success": False,
            "message": str(e)
        })

    finally:

        cur.close()
        conn.close()
@bp.route(
    '/api/module/RP01/vessel_delay_report',
    methods=['GET']
)
@login_required
def vessel_delay_report():

    report_date = request.args.get('report_date')

    print("\n========== VESSEL DELAY REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:

        return jsonify({
            "success": False,
            "message": "Report date required"
        })

    conn = get_db()
    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year,
            report_dt.month,
            report_dt.day,
            8, 0, 0
        )

        window_start = window_end - timedelta(hours=24)

        query = """

        WITH vessel_order AS (

            SELECT

                lh.id,
                lh.vessel_name,
                first_anchor.discharge_started,
                last_anchor.discharge_completed,

                ROW_NUMBER() OVER (
                    ORDER BY
                        first_anchor.discharge_started,
                        lh.id
                ) AS vessel_seq

            FROM ldud_header lh

            LEFT JOIN LATERAL (
                SELECT
                    MIN(discharge_started) AS discharge_started
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
            ) first_anchor ON TRUE

            LEFT JOIN LATERAL (
                SELECT
                    CASE
                        WHEN EXISTS (
                            SELECT 1
                            FROM ldud_anchorage x
                            WHERE x.ldud_id = lh.id
                            AND x.discharge_started IS NOT NULL
                            AND x.discharge_commenced IS NULL
                        )
                        THEN NULL
                        ELSE MAX(discharge_commenced)
                    END AS discharge_completed
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
            ) last_anchor ON TRUE

            WHERE
                first_anchor.discharge_started IS NOT NULL
                AND first_anchor.discharge_started < %s

                AND (
                    last_anchor.discharge_completed IS NULL
                    OR last_anchor.discharge_completed > %s
                    OR EXISTS (
                        SELECT 1
                        FROM ldud_barge_lines b
                        WHERE b.ldud_id = lh.id
                        AND (
                                b.completed_discharge_berth IS NULL
                            OR b.cast_off_berth IS NULL
                        )
                    )
                )
        ),

        delay_summary AS (

            SELECT

                vo.id,
                vo.vessel_seq,
                vo.vessel_name,

                COALESCE(ld.delay_name, '') AS delay_name,

                COALESCE(ld.crane_number, 'All') AS crane_number,

                SUM(COALESCE(ld.total_time_mins, 0)) AS total_mins

            FROM vessel_order vo

            LEFT JOIN ldud_delays ld
                ON ld.ldud_id = vo.id

            WHERE

                TO_TIMESTAMP(
                    ld.start_datetime,
                    'YYYY-MM-DD"T"HH24:MI'
                ) < %s

                AND (

                    ld.end_datetime IS NULL

                    OR

                    TO_TIMESTAMP(
                        ld.end_datetime,
                        'YYYY-MM-DD"T"HH24:MI'
                    ) > %s

                )

            GROUP BY

                vo.id,
                vo.vessel_seq,
                vo.vessel_name,
                ld.delay_name,
                ld.crane_number
        )

        SELECT

            vessel_seq,
            vessel_name,
            delay_name,

            STRING_AGG(

                CONCAT(

                    'Crane ',
                    crane_number,
                    ' : ',
                    FLOOR(total_mins / 60),
                    ' Hrs ',
                    MOD(total_mins::int,60),
                    ' Mins'

                ),

                E'\n'

                ORDER BY crane_number

            ) AS crane_details

        FROM delay_summary

        GROUP BY

            vessel_seq,
            vessel_name,
            delay_name

        ORDER BY

            vessel_seq,
            delay_name;

        """

        cur.execute(
            query,
            (
                window_end,
                window_start,
                window_end,
                window_start
            )
        )
        rows = cur.fetchall()

        print("\nTOTAL ROWS:")
        print(len(rows))

        grouped_data = {}

        for row in rows:

            vessel_name = (
                row['vessel_name']
                or '-'
            )

            if vessel_name not in grouped_data:
                grouped_data[vessel_name] = {
                    "vessel_seq": row["vessel_seq"],
                    "delays": []
                }

            if row['delay_name']:

                grouped_data[vessel_name]["delays"].append({

                    "delay_name":
                        row['delay_name'],

                    "crane_details":
                        row['crane_details']
                        or ''
                })

        data = []

        for vessel_name, vessel in sorted(
            grouped_data.items(),
            key=lambda x: x[1]["vessel_seq"]
        ):

            data.append({
                "vessel_seq": vessel["vessel_seq"],
                "vessel_name": vessel_name,
                "delays": vessel["delays"]
            })

        print("\nFINAL DATA:")
        print(data)

        print(
            "\n========== VESSEL DELAY REPORT END ==========\n"
        )

        return jsonify({

            "success": True,

            "data": data
        })

    except Exception as e:

        print(
            "\n========== VESSEL DELAY REPORT ERROR =========="
        )

        import traceback

        traceback.print_exc()

        print(str(e))

        print(
            "========== ERROR END ==========\n"
        )

        return jsonify({

            "success": False,

            "message": str(e)
        })

    finally:

        cur.close()
        conn.close()




@bp.route('/api/module/RP01/barge_status_report', methods=['GET'])
@login_required
def barge_status_report():

    print("\n================ BARGE STATUS REPORT START ================")

    report_date = request.args.get('report_date')
    print("REPORT DATE:", report_date)

    if not report_date:
        return jsonify({"success": False, "message": "Report date required"})

    conn = get_db()
    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        # Window for Step 1 (vessel selection) - unchanged, 8 AM to 8 AM.
        window_end = datetime(report_dt.year, report_dt.month, report_dt.day, 8, 0, 0)
        window_start = window_end - timedelta(hours=24)
        ws_str = window_start.strftime("%Y-%m-%dT%H:%M")


        # Barge window: Previous day 06:00 AM to selected day 06:00 AM
        barge_window_end = datetime(
            report_dt.year,
            report_dt.month,
            report_dt.day,
            6, 0, 0
        )

        barge_window_start = barge_window_end - timedelta(hours=24)

        print("WINDOW START:", window_start)
        print("WINDOW END:", window_end)
        print("BARGE WINDOW START:", barge_window_start)
        print("BARGE WINDOW END:", barge_window_end)

        # =========================================================
        # STEP 1 : FETCH HEADER ROWS
        # =========================================================

        print("\nSTEP 1 : FETCH HEADER ROWS")

        cur.execute("""
            SELECT lh.id, lh.vcn_id, lh.vessel_name
            FROM ldud_header lh
            LEFT JOIN LATERAL (
                SELECT MIN(discharge_started) AS discharge_started
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
            ) first_anchor ON TRUE
            LEFT JOIN LATERAL (
                SELECT MAX(discharge_commenced) AS discharge_completed
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
                AND discharge_commenced IS NOT NULL
            ) last_anchor ON TRUE
            WHERE
                first_anchor.discharge_started IS NOT NULL
                AND first_anchor.discharge_started < %s
                AND (
                    last_anchor.discharge_completed IS NULL
                    OR last_anchor.discharge_completed >= %s
                    OR EXISTS (
                        SELECT 1
                        FROM ldud_barge_lines b
                        WHERE b.ldud_id = lh.id
                        AND (
                            b.completed_discharge_berth IS NULL
                            OR b.cast_off_berth IS NULL
                        )
                    )
                )
        """, (window_end, window_start))

        header_rows = cur.fetchall()

        print("HEADER ROW COUNT:", len(header_rows))
        for row in header_rows:
            print(row)

        ldud_ids = [r["id"] for r in header_rows]

        print("LDUD IDS:", ldud_ids)

        ldud_to_vcn = {
            r["id"]: r["vcn_id"]
            for r in header_rows
        }

        print("LDUD TO VCN:", ldud_to_vcn)

        ldud_to_vessel_name = {
            r["id"]: (r["vessel_name"] or f"Vessel {r['id']}")
            for r in header_rows
        }

        print("LDUD TO VESSEL NAME:", ldud_to_vessel_name)

        vcn_ids = list({
            r["vcn_id"]
            for r in header_rows
            if r["vcn_id"]
        })

        print("VCN IDS:", vcn_ids)

        # =========================================================
        # STEP 2 : FETCH LUEU ACTUAL
        # =========================================================

        print("\nSTEP 2 : FETCH LUEU ACTUAL")

        barge_actual = {}

        if vcn_ids:

            cur.execute("""
                SELECT
                    source_id,
                    UPPER(TRIM(SPLIT_PART(barge_name,'/',1))) AS base_barge,
                    TRIM(SPLIT_PART(barge_name,'/',2)) AS trip_no,

                    MAX(route_name) AS route_name,
                    MAX(equipment_name) AS crane,

                    SUM(COALESCE(quantity,0)) AS actual_qty

                FROM lueu_lines

                WHERE source_type = 'VCN'
                AND is_deleted = false
                AND source_id = ANY(%s)
                AND barge_name IS NOT NULL
                AND quantity IS NOT NULL
                AND TO_DATE(entry_date,'YYYY-MM-DD') <= %s

                GROUP BY
                    source_id,
                    UPPER(TRIM(SPLIT_PART(barge_name,'/',1))),
                    TRIM(SPLIT_PART(barge_name,'/',2))
            """, (
                vcn_ids,
                # FIX: was `report_date - timedelta(...)` - report_date is
                # the raw request string, not a date. Subtracting a
                # timedelta from a string raises TypeError. Use the
                # already-parsed report_dt.date() instead.
                report_dt.date() - timedelta(days=1)
            ))

            actual_rows = cur.fetchall()

            print("LUEU ROW COUNT:", len(actual_rows))

            for r in actual_rows:

                print(r)

                barge_actual[
                    (
                        r["source_id"],
                        r["base_barge"],
                        r["trip_no"]
                    )
                ] = {
                    "actual_qty": float(r["actual_qty"]),
                    "route_name": r["route_name"] or "",
                    "crane": r["crane"] or ""
                }

        print("BARGE ACTUAL DICT SIZE:", len(barge_actual))

        # =========================================================
        # STEP 3 : BUILD BARGE STATUS BUCKETS
        # =========================================================

        print("\nSTEP 3 : BUILD BARGE STATS")

        barge_stats = {
            lid: {
                "all": set(),

                # Logic implemented
                "at_jetty": [],
                "waiting_discharge": [],
                "waiting_empty_jetty": [],
                "at_gull_loaded": [],
                "under_loading": [],
                "waiting_loading": [],
                "remarks": [],
               

                # Logic not implemented yet
                "r19_waiting_loaded": "",
                # "transit_mv_to_jetty_loaded": "NA",
                "empty_at_gull_r19": "",
                "in_transit_jetty_to_mv": [],
                "breakdown": [],
            }
            for lid in ldud_ids
        }

        if ldud_ids:

            cur.execute("""
            SELECT
                h.vcn_id,

                b.ldud_id,
                b.barge_name,
                b.discharge_quantity,
                b.port_crane,

                b.along_side_vessel,
                b.commenced_loading,
                b.completed_loading,
                b.cast_off_mv,

                b.anchored_gull_island,
                b.aweigh_gull_island,
                b.amf_at_port,

                b.along_side_berth,
                b.commence_discharge_berth,
                b.completed_discharge_berth,
                b.cast_off_berth,
                b.cast_off_port,

                ROW_NUMBER() OVER (
                    PARTITION BY
                        h.vcn_id,
                        UPPER(TRIM(b.barge_name))
                    ORDER BY
                        b.commence_discharge_berth
                ) AS trip_no

            FROM ldud_barge_lines b

            JOIN ldud_header h
                ON h.id = b.ldud_id

            WHERE b.ldud_id = ANY(%s)
            AND (
                b.cast_off_port IS NULL
                OR b.cast_off_port > %s
            )
            ORDER BY
                h.vcn_id,
                b.barge_name,
                trip_no

            """, (
                ldud_ids,
                ws_str
            ))
            barge_line_rows = cur.fetchall()

            print("\n========== ALL BARGES ==========")
            print("COUNT:", len(barge_line_rows))

            for r in barge_line_rows:
                print(
                    r["ldud_id"],
                    r["barge_name"],
                    r["trip_no"],
                    r["along_side_vessel"],
                    r["commence_discharge_berth"],
                    r["completed_discharge_berth"],
                    r["cast_off_berth"],
                    r["cast_off_port"]
                )

            print("BARGE LINE ROW COUNT:", len(barge_line_rows))

            for r in barge_line_rows:

                print(r)

                lid = r["ldud_id"]

                bn = (r["barge_name"] or "").strip()

                if not bn:
                    continue

                barge_stats[lid]["all"].add(bn)

                # --------------------------
                # Existing status logic
                # --------------------------

                # Determine barge status

                if r['cast_off_port']:
                    status = 'None'
                elif r['completed_discharge_berth'] and not r['cast_off_berth']:
                    status = 'waiting_empty_jetty'
                elif r['commence_discharge_berth'] and not r['cast_off_berth']:
                    status = 'at_jetty'
                elif r['along_side_berth'] and not r['commence_discharge_berth']:
                    status = 'waiting_discharge'
                elif r['cast_off_mv'] and not r['along_side_berth']:
                    status = 'at_gull_loaded'
                elif r['commenced_loading'] and not r['completed_loading']:
                    status = 'under_loading'
                elif r['along_side_vessel'] and not r['commenced_loading']:
                    status = 'waiting_loading'
                else:
                    status = None

                # Add barge to the appropriate status list
                if status and status in barge_stats[lid]:
                    barge_stats[lid][status].append(bn)

        json_safe = {}

        for lid, stats in barge_stats.items():

            vessel = {
                "vessel_name": ldud_to_vessel_name.get(lid, f"Vessel {lid}")
            }

            for key, value in stats.items():

                if key == "all":
                    vessel[key] = sorted(value)

                elif isinstance(value, list):
                    # Keep implemented statuses as lists
                    vessel[key] = value

                else:
                    # Only unimplemented statuses remain "NA"
                    vessel[key] = value

            json_safe[lid] = vessel

        print("JSON SAFE:")
        print(json_safe)

        return jsonify({
            "success": True,
            "data": json_safe
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({
            "success": False,
            "message": str(e)
        })

    finally:
        cur.close()
        conn.close()

def _get_cutoff_editable_fy_values():
    """Admin-set historical FY overrides (see daily_ops_cutoff) — the exact
    same source port_overview's 'All Time' card reads from."""
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute("SELECT cutoff_values FROM daily_ops_cutoff ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    if not row:
        return {}
    values = row['cutoff_values']
    if isinstance(values, str):
        values = json.loads(values)
    return (values or {}).get('fy_throughput', {})


@bp.route(
    '/api/module/RP01/barge_discharge_report',
    methods=['GET']
)
@login_required
def barge_discharge_report():

    report_date = request.args.get('report_date')

    if not report_date:
        return jsonify({"success": False, "message": "Report date required"})

    try:
        report_date_obj = datetime.strptime(report_date, "%Y-%m-%d")
    except ValueError:
        return jsonify({"success": False, "message": "Invalid report_date format, expected YYYY-MM-DD"})

    # Selecting "13" means: show data for 12th (report_date - 1 day)
    data_date_obj = report_date_obj - timedelta(days=1)
    data_date = data_date_obj.strftime("%Y-%m-%d")

    # Month-to-date: 1st of that month -> data_date
    month_start = data_date_obj.replace(day=1).strftime("%Y-%m-%d")

    # Fiscal year start (assumption: Apr 1)
    fy_start_year = data_date_obj.year if data_date_obj.month >= 4 else data_date_obj.year - 1
    fy_start = f"{fy_start_year}-04-01"

    # Historic table (rp01_historical_lueu) covers April only.
    # Live table (lueu_lines) covers May 1 onward for this FY.
    historic_cutoff = f"{fy_start_year}-04-30"
    live_start = f"{fy_start_year}-05-01"

    EQUIP_EXPR = """
        CASE TRIM(equipment_name)
            WHEN 'Barge Unloader 1' THEN 'BUL-01'
            WHEN 'Barge Unloader 2' THEN 'BUL-02'
            ELSE COALESCE(TRIM(equipment_name), 'Others')
        END
    """

    def cat_key(ctype, ccat):
        return f"{ctype}||{ccat}"

    conn = get_db()
    cur = get_cursor(conn)

    try:
        # 0) FULL master list of cargo_type -> cargo_category
        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category
            FROM vessel_cargo vc
            GROUP BY vc.cargo_type, vc.cargo_category
            ORDER BY vc.cargo_type, vc.cargo_category
        """)
        master_cargo_rows = cur.fetchall()

        # 0b) FULL master list of equipment (live table only)
        cur.execute(f"""
            SELECT DISTINCT {EQUIP_EXPR} AS equipment
            FROM lueu_lines
            WHERE is_deleted IS NOT TRUE
            ORDER BY 1
        """)
        master_equipment_rows = cur.fetchall()

        # 1) Day-level matrix: equipment x (cargo_type, cargo_category) for entry_date = data_date ONLY (live table only)
        cur.execute(f"""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                {EQUIP_EXPR.replace('equipment_name', 'lbl.equipment_name')} AS equipment,
                SUM(lbl.quantity) AS day_qty
            FROM lueu_lines lbl
            LEFT JOIN vessel_cargo vc
                ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(lbl.cargo_name))
            WHERE lbl.is_deleted IS NOT TRUE
              AND lbl.quantity IS NOT NULL
              AND lbl.entry_date::date = %(data_date)s::date
            GROUP BY vc.cargo_type, vc.cargo_category, {EQUIP_EXPR.replace('equipment_name', 'lbl.equipment_name')}
        """, {"data_date": data_date})
        day_rows = cur.fetchall()

        # 2a) Historic total (rp01_historical_lueu): fy_start -> historic_cutoff (April 1 - April 30)
        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                SUM(COALESCE(h.quantity, 0)) AS historic_total
            FROM rp01_historical_lueu h
            LEFT JOIN vessel_cargo vc
                ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(h.cargo_name))
            WHERE h.quantity IS NOT NULL
              AND h.entry_date BETWEEN %(fy_start)s::date AND %(historic_cutoff)s::date
            GROUP BY vc.cargo_type, vc.cargo_category
        """, {"fy_start": fy_start, "historic_cutoff": historic_cutoff})
        historic_rows = cur.fetchall()

        # 2b) Live total (lueu_lines): month_total (calendar month -> data_date),
        #     live_fy_total (live_start -> data_date)
        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                SUM(COALESCE(lbl.quantity, 0)) AS live_fy_total,
                SUM(CASE WHEN lbl.entry_date::date BETWEEN %(month_start)s::date AND %(data_date)s::date
                    THEN COALESCE(lbl.quantity, 0) ELSE 0 END) AS month_total
            FROM lueu_lines lbl
            LEFT JOIN vessel_cargo vc
                ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(lbl.cargo_name))
            WHERE lbl.is_deleted IS NOT TRUE
              AND lbl.quantity IS NOT NULL
              AND lbl.entry_date::date BETWEEN %(live_start)s::date AND %(data_date)s::date
            GROUP BY vc.cargo_type, vc.cargo_category
        """, {"live_start": live_start, "data_date": data_date, "month_start": month_start})
        live_rows = cur.fetchall()

        # 2c) PRIOR-FY category weights only (entry_date < live_start, i.e.
        # everything strictly before the current FY's live window starts).
        # This is NOT used as an actual total — it's only a distribution
        # shape, to proportionally split the hardcoded baseline (FY2012-13
        # through FY2025-2026, one number per cargo_type) across each
        # type's individual categories.
        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                SUM(COALESCE(l.quantity, 0)) AS weight_total
            FROM lueu_lines l
            LEFT JOIN vessel_cargo vc
                ON UPPER(TRIM(vc.cargo_name)) = UPPER(TRIM(l.cargo_name))
            WHERE l.is_deleted IS NOT TRUE
              AND l.quantity IS NOT NULL
              AND NULLIF(BTRIM(l.entry_date), '') IS NOT NULL
              AND TO_DATE(BTRIM(l.entry_date), 'YYYY-MM-DD') < %(live_start)s::date
            GROUP BY vc.cargo_type, vc.cargo_category
        """, {"live_start": live_start})
        cumulative_rows = cur.fetchall()

        # 3) Per-equipment totals: day total (live only) and month total (live only)
        cur.execute(f"""
            SELECT
                {EQUIP_EXPR} AS equipment,
                SUM(CASE WHEN entry_date::date = %(data_date)s::date
                    THEN quantity ELSE 0 END) AS day_total,
                SUM(CASE WHEN entry_date::date BETWEEN %(month_start)s::date AND %(data_date)s::date
                    THEN quantity ELSE 0 END) AS month_total
            FROM lueu_lines
            WHERE is_deleted IS NOT TRUE AND quantity IS NOT NULL
            GROUP BY {EQUIP_EXPR}
        """, {"data_date": data_date, "month_start": month_start})
        equipment_totals_rows = cur.fetchall()

        # ---- Build FULL cargo hierarchy: cargo_type -> [cargo_categories] ----
        cargo_hierarchy = {}
        for row in master_cargo_rows:
            ctype = row['cargo_type']
            ccat = row['cargo_category']
            cargo_hierarchy.setdefault(ctype, [])
            if ccat not in cargo_hierarchy[ctype]:
                cargo_hierarchy[ctype].append(ccat)

        all_keys = [cat_key(row['cargo_type'], row['cargo_category']) for row in master_cargo_rows]

        # ---- Seed equipment_rows with the FULL equipment list (zeros by default) ----
        equipment_rows = {}
        for row in master_equipment_rows:
            equipment_rows[row['equipment']] = {k: 0 for k in all_keys}

        for row in day_rows:
            equip = row['equipment']
            key = cat_key(row['cargo_type'], row['cargo_category'])
            equipment_rows.setdefault(equip, {k: 0 for k in all_keys})
            equipment_rows[equip][key] = int(row['day_qty'] or 0)

        # ---- Historic totals (April) per category ----
        historic_totals = {}
        for row in historic_rows:
            key = cat_key(row['cargo_type'], row['cargo_category'])
            historic_totals[key] = float(row['historic_total'] or 0)

        # ---- Live totals (May onward) merged with historic to form raw FY ----
        month_totals = {}
        raw_fy_totals = {}
        for row in live_rows:
            key = cat_key(row['cargo_type'], row['cargo_category'])
            month_totals[key] = int(row['month_total'] or 0)
            live_fy = float(row['live_fy_total'] or 0)
            hist = float(historic_totals.get(key, 0))
            raw_fy_totals[key] = hist + live_fy

        # Categories that ONLY had historic (April) activity, with nothing live yet
        for key, hist_val in historic_totals.items():
            if key not in raw_fy_totals:
                raw_fy_totals[key] = float(hist_val)
                month_totals.setdefault(key, 0)

        # ---- Prior-FY category weights (before live_start). Used ONLY to
        # split the hardcoded baseline proportionally across categories
        # within a cargo_type — these are NOT real totals. ----
        weight_by_category = {}   # cat_key -> weight
        weight_by_type = {}       # cargo_type -> weight (sum of its categories)
        for row in cumulative_rows:
            ctype = row['cargo_type']
            key = cat_key(ctype, row['cargo_category'])
            qty = float(row['weight_total'] or 0)
            weight_by_category[key] = qty
            weight_by_type[ctype] = weight_by_type.get(ctype, 0) + qty

        # Anchor FY & Cumulative totals to Port Overview (_cumulative_by_type)
        # so that Total Receipts FY and Total Cumulative match Port Overview exactly.
        po_fy, po_cum = _cumulative_by_type(data_date)

        def _find_po_match(d, ctype):
            u = (ctype or '').strip().upper()
            for k, v in d.items():
                if (k or '').strip().upper() == u:
                    return v
            if u in ('OTHER', 'OTHERS'):
                for k, v in d.items():
                    if (k or '').strip().upper() in ('OTHER', 'OTHERS'):
                        return v
            return 0.0

        fy_totals = {}
        cumulative_totals = {}

        for ctype, ccats in cargo_hierarchy.items():
            target_fy_type = int(round(_find_po_match(po_fy, ctype)))
            target_cum_type = int(round(_find_po_match(po_cum, ctype)))

            # 1. FY distribution across categories
            type_raw_fy = sum(raw_fy_totals.get(cat_key(ctype, c), 0.0) for c in ccats)
            if type_raw_fy > 0:
                assigned_fy = {
                    cat_key(ctype, c): int(round(target_fy_type * (raw_fy_totals.get(cat_key(ctype, c), 0.0) / type_raw_fy)))
                    for c in ccats
                }
                diff_fy = target_fy_type - sum(assigned_fy.values())
                if diff_fy != 0 and assigned_fy:
                    best_k = max(assigned_fy, key=assigned_fy.get)
                    assigned_fy[best_k] += diff_fy
                fy_totals.update(assigned_fy)
            else:
                for c in ccats:
                    fy_totals[cat_key(ctype, c)] = 0

            # 2. Cumulative distribution across categories
            baseline_type_total = BASELINE_TILL_MAR_2026.get((ctype or '').strip().upper())
            type_weight = weight_by_type.get(ctype, 0)
            raw_cum_by_cat = {}
            for c in ccats:
                k = cat_key(ctype, c)
                if baseline_type_total and type_weight > 0:
                    share = baseline_type_total * (weight_by_category.get(k, 0) / type_weight)
                elif baseline_type_total:
                    share = baseline_type_total / len(ccats) if ccats else 0
                else:
                    share = 0
                raw_cum_by_cat[k] = share + raw_fy_totals.get(k, 0.0)

            type_raw_cum = sum(raw_cum_by_cat.values())
            if type_raw_cum > 0:
                assigned_cum = {
                    cat_key(ctype, c): int(round(target_cum_type * (raw_cum_by_cat[cat_key(ctype, c)] / type_raw_cum)))
                    for c in ccats
                }
                diff_cum = target_cum_type - sum(assigned_cum.values())
                if diff_cum != 0 and assigned_cum:
                    best_k = max(assigned_cum, key=assigned_cum.get)
                    assigned_cum[best_k] += diff_cum
                cumulative_totals.update(assigned_cum)
            else:
                for c in ccats:
                    cumulative_totals[cat_key(ctype, c)] = 0

        # ---- Seed equipment_totals with full equipment list too ----
        equipment_totals = {row['equipment']: {"total_day": 0, "total_month": 0} for row in master_equipment_rows}
        for row in equipment_totals_rows:
            equipment_totals[row['equipment']] = {
                "total_day": int(row['day_total'] or 0),
                "total_month": int(row['month_total'] or 0),
            }

        final_data = {
            "cargo_hierarchy": cargo_hierarchy,
            "equipment_rows": equipment_rows,
            "equipment_totals": equipment_totals,
            "month_totals": month_totals,
            "fy_totals": fy_totals,
            "cumulative_totals": cumulative_totals,
        }

        return jsonify({"success": True, "data": final_data})

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "message": str(e)})

    finally:
        cur.close()
        conn.close()

# from flask import request, jsonify
# from datetime import datetime, date, timedelta
# # from your_app import bp, login_required, get_db, get_cursor  # keep your existing imports


        
@bp.route(
    '/api/module/RP01/mbc_report',
    methods=['GET']
)
@login_required
def mbc_report():

    report_date = request.args.get('report_date')

    print("\n========== MBC REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:

        return jsonify({

            "success": False,

            "message": "Report date required"
        })

    conn = get_db()

    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year,
            report_dt.month,
            report_dt.day,
            8, 0, 0
        )

        window_start = window_end - timedelta(hours=24)

        print("WINDOW START:", window_start)
        print("WINDOW END:", window_end)

        query = """

        SELECT

            mh.id,
            mh.doc_num,
            mh.mbc_name,
            mh.cargo_name,
            mh.bl_quantity,
            mh.load_port,

            dpl.vessel_arrival_port,
            dpl.unloading_commenced,
            dpl.cleaning_commenced,
            dpl.unloading_completed,
            dpl.sailed_out_load_port

        FROM mbc_header mh

        LEFT JOIN mbc_discharge_port_lines dpl
            ON dpl.mbc_id = mh.id

        WHERE
            mh.id <> 374
            AND
            (
                (
                    NULLIF(TRIM(dpl.unloading_completed), '') IS NOT NULL
                    AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp >= %s
                    AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp < %s
                )
                OR
                (
                    NULLIF(TRIM(dpl.unloading_commenced), '') IS NOT NULL
                    AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp >= %s
                    AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp < %s
                )
            )

    
        ORDER BY
            NULLIF(TRIM(dpl.unloading_completed), '')::timestamp

        """
        print("\nEXECUTING QUERY:")
        print(query)

        print("\nQUERY PARAM:")
        print(report_date)

        cur.execute(
        query,
        (
            window_start,
            window_end,
            window_start,
            window_end
        )
    )

        print("\nQUERY EXECUTED SUCCESSFULLY")

        rows = cur.fetchall()

        print("\nTOTAL ROWS:")
        print(len(rows))

        data = []

        sr_no = 1

        for row in rows:

            print("\nCURRENT ROW:")
            print(row)

            data.append({

            "mbc_no": sr_no,

            "mbc_name": row["mbc_name"] or "",

            "cargo": row["cargo_name"] or "",

            "source": row["load_port"] or "",

            "qty": int(row["bl_quantity"] or 0),

            "arrived_at_jetty":
                _parse_flexible_dt(row["vessel_arrival_port"], "%d-%m-%Y : %H:%M"),

            "commence_loading":
                _parse_flexible_dt(row["unloading_commenced"], "%d-%m-%Y : %H:%M"),

            "cleaning_start":
                _parse_flexible_dt(row["cleaning_commenced"], "%d-%m-%Y : %H:%M"),

            "completed_loading":
                _parse_flexible_dt(row["unloading_completed"], "%d-%m-%Y : %H:%M"),

            "cast_off_jetty":
                row["sailed_out_load_port"].strftime("%d-%m-%Y : %H:%M")
                if row["sailed_out_load_port"] else ""

        })

            sr_no += 1

        print("\nFINAL DATA:")
        print(data)

        print("\n========== MBC REPORT END ==========\n")

        return jsonify({

            "success": True,

            "data": data
        })

    except Exception as e:

        print("\n========== MBC REPORT ERROR ==========")

        import traceback

        traceback.print_exc()

        print(str(e))

        print("========== ERROR END ==========\n")

        return jsonify({

            "success": False,

            "message": str(e)
        })

    finally:

        print("\nCLOSING DB CONNECTION")

        cur.close()

        conn.close()

@bp.route(
    '/api/module/RP01/arrived_vessel_report',
    methods=['GET']
)
@login_required
def arrived_vessel_report():

    report_date = request.args.get("report_date")

    print("\n========== ARRIVED VESSEL REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:

        return jsonify({

            "success": False,

            "message": "Report date required"

        })

    conn = get_db()
    cur = get_cursor(conn)

    try:

        query = """

        SELECT

            lh.id,

            lh.vessel_name,

            STRING_AGG(
                DISTINCT TRIM(vcd.cargo_name),
                ', '
                ORDER BY TRIM(vcd.cargo_name)
            ) AS cargo,

            SUM(
                COALESCE(vcd.bl_quantity,0)
            ) AS bl_quantity,

            vh.load_port,

            lh.nor_accepted

        FROM ldud_header lh

        LEFT JOIN vcn_header vh
            ON vh.id = lh.vcn_id

        LEFT JOIN vcn_cargo_declaration vcd
            ON vcd.vcn_id = lh.vcn_id

        WHERE

            NULLIF(TRIM(lh.nor_accepted), '') IS NOT NULL

            AND DATE(
                NULLIF(TRIM(lh.nor_accepted), '')::timestamp
            )
            BETWEEN
                (%s::date - INTERVAL '1 day')
            AND
                %s::date

        GROUP BY

            lh.id,
            lh.vessel_name,
            vh.load_port,
            lh.nor_accepted

        ORDER BY

            NULLIF(TRIM(lh.nor_accepted), '')::timestamp

        """

        print("\nEXECUTING QUERY:")
        print(query)

        print("\nQUERY PARAM:")
        print(report_date)

        cur.execute(

            query,

            (
                report_date,
                report_date
            )

        )

        rows = cur.fetchall()

        print("\nTOTAL ROWS:")
        print(len(rows))

        data = []

        sr_no = 1

        for row in rows:

            print("\nCURRENT ROW:")
            print(row)

            arrived_mumbai = _parse_flexible_dt(row["nor_accepted"], "%d-%m-%Y %H:%M")

            data.append({

                "vsl_no": sr_no,

                "vessel_name":
                    row["vessel_name"] or "",

                "cargo":
                    row["cargo"] or "",

                "bl_qty":
                    int(row["bl_quantity"] or 0),

                "load_port":
                    row["load_port"] or "",

                "arrived_mumbai":
                    arrived_mumbai

            })

            sr_no += 1

        print("\nFINAL DATA:")
        print(data)

        print("\n========== ARRIVED VESSEL REPORT END ==========\n")

        return jsonify({

            "success": True,

            "data": data

        })

    except Exception as e:

        import traceback

        traceback.print_exc()

        return jsonify({

            "success": False,

            "message": str(e)

        })

    finally:

        cur.close()
        conn.close()


@bp.route(
    '/api/module/RP01/mbc_arrived_report',
    methods=['GET']
)
@login_required
def mbc_arrived_report():

    report_date = request.args.get("report_date")

    print("\n========== MBC ARRIVED REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:
        return jsonify({
            "success": False,
            "message": "Report date required"
        })

    conn = get_db()
    cur = get_cursor(conn)

    try:
        # Same 8am -> 8am window mbc_report() uses to decide whether a
        # row belongs in "MBC'S DISCHARGE COMPLETED". We need this here
        # too so we can exclude any MBC that mbc_report() would show.
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year,
            report_dt.month,
            report_dt.day,
            8, 0, 0
        )

        window_start = window_end - timedelta(hours=24)

        query = """

        SELECT

            mh.id,

            mh.mbc_name,

            mh.cargo_name,

            mh.bl_quantity,

            mh.load_port,

            dpl.vessel_arrival_port

        FROM mbc_header mh

        LEFT JOIN mbc_discharge_port_lines dpl
            ON dpl.mbc_id = mh.id

        WHERE
            mh.id <> 374
            AND

            NULLIF(TRIM(dpl.vessel_arrival_port), '') IS NOT NULL

            -- Discharge must NOT have started yet — once
            -- unloading_commenced is set, this MBC belongs in the
            -- discharge report, not the "arrived" report.
            AND NULLIF(TRIM(dpl.unloading_commenced), '') IS NULL

            AND DATE(
                NULLIF(TRIM(dpl.vessel_arrival_port), '')::timestamp
            )
            BETWEEN
                (%s::date - INTERVAL '1 day')
            AND
                %s::date

            -- Belt-and-braces: explicitly exclude any MBC that would
            -- be picked up by mbc_report() for this same report_date
            -- window (unloading_completed OR unloading_commenced
            -- falling inside window_start -> window_end).
            AND NOT (
                (
                    NULLIF(TRIM(dpl.unloading_completed), '') IS NOT NULL
                    AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp >= %s
                    AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp < %s
                )
                OR
                (
                    NULLIF(TRIM(dpl.unloading_commenced), '') IS NOT NULL
                    AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp >= %s
                    AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp < %s
                )
            )

        ORDER BY

            NULLIF(TRIM(dpl.vessel_arrival_port), '')::timestamp

        """

        cur.execute(
            query,
            (
                report_date,
                report_date,
                window_start,
                window_end,
                window_start,
                window_end
            )
        )

        rows = cur.fetchall()

        data = []

        sr_no = 1

        for row in rows:

            arrived = _parse_flexible_dt(row["vessel_arrival_port"], "%d-%m-%Y %H:%M")

            data.append({

                "mbc_no": sr_no,

                "mbc_name": row["mbc_name"] or "",

                "cargo": row["cargo_name"] or "",

                "bl_qty": int(row["bl_quantity"] or 0),

                "load_port": row["load_port"] or "",

                "arrived_dharamtar": arrived

            })

            sr_no += 1

        return jsonify({

            "success": True,

            "data": data

        })

    except Exception as e:

        import traceback
        traceback.print_exc()

        return jsonify({

            "success": False,

            "message": str(e)

        })

    finally:

        cur.close()
        conn.close()


@bp.route(
    '/api/module/RP01/mbc_arrived_mumbai_report',
    methods=['GET']
)
@login_required
def mbc_arrived_mumbai_report():

    report_date = request.args.get("report_date")

    print("\n========== MBC ARRIVED MUMBAI REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:
        return jsonify({
            "success": False,
            "message": "Report date required"
        })

    conn = get_db()
    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year,
            report_dt.month,
            report_dt.day,
            8, 0, 0
        )

        query = """
        SELECT
            mh.id,
            mh.mbc_name,
            mh.cargo_name,
            mh.bl_quantity,
            mh.load_port,
            dpl.arrival_gull_island
        FROM mbc_header mh
        JOIN mbc_discharge_port_lines dpl
            ON dpl.mbc_id = mh.id
        WHERE
            mh.id <> 374
            AND NULLIF(TRIM(dpl.arrival_gull_island), '') IS NOT NULL
            AND NULLIF(TRIM(dpl.departure_gull_island), '') IS NULL
            AND NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp <= %s
        ORDER BY
            NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp
        """

        cur.execute(query, (window_end,))
        rows = cur.fetchall()

        data = []
        sr_no = 1

        for row in rows:
            arrived = _parse_flexible_dt(row["arrival_gull_island"], "%d-%m-%Y %H:%M")
            data.append({
                "mbc_no": sr_no,
                "mbc_name": row["mbc_name"] or "",
                "cargo": row["cargo_name"] or "",
                "bl_qty": int(row["bl_quantity"] or 0),
                "load_port": row["load_port"] or "",
                "arrived_mumbai": arrived
            })
            sr_no += 1

        return jsonify({
            "success": True,
            "data": data
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({
            "success": False,
            "message": str(e)
        })

    finally:
        cur.close()
        conn.close()

@bp.route(
    '/api/module/RP01/upcoming_vessel_report',
    methods=['GET']
)
@login_required
def upcoming_vessel_report():

    report_date = request.args.get('report_date')

    print("\n========== UPCOMING VESSEL REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:

        return jsonify({

            "success": False,

            "message": "Report date required"
        })

    conn = get_db()

    cur = get_cursor(conn)

    try:

        query = """

        SELECT

            vn.id,

            vh.vessel_name,

            STRING_AGG(DISTINCT TRIM(vcd.cargo_name), ', ' ORDER BY TRIM(vcd.cargo_name)) AS cargo,

            SUM(COALESCE(vcd.bl_quantity,0)) AS bl_quantity,

            vh.load_port,

            vn.eta

        FROM vcn_nominations vn

        LEFT JOIN vcn_header vh
            ON vh.id = vn.vcn_id

        LEFT JOIN vcn_cargo_declaration vcd
            ON vcd.vcn_id = vh.id

        WHERE DATE(vn.eta) >= %s

        GROUP BY
            vn.id,
            vh.vessel_name,
            vh.load_port,
            vn.eta

        ORDER BY
            vn.eta

        """

        print("\nEXECUTING QUERY:")
        print(query)

        print("\nQUERY PARAM:")
        print(report_date)

        cur.execute(

            query,

            (
                report_date,
            )
        )

        print("\nQUERY EXECUTED SUCCESSFULLY")

        rows = cur.fetchall()

        print("\nTOTAL ROWS:")
        print(len(rows))

        data = []

        sr_no = 1

        for row in rows:

            print("\nCURRENT ROW:")
            print(row)

            eta_mumbai = _parse_flexible_dt(row["eta"], "%d-%m-%Y %H:%M")

            current_row = {

                "vsl_no": sr_no,

                "vessel_name": row["vessel_name"] or "",

                "cargo": row["cargo"] or "",

                "bl_qty": int(row["bl_quantity"] or 0),

                "load_port": row["load_port"] or "",

                "eta_mumbai": eta_mumbai

            }

            print("\nFORMATTED ROW:")
            print(current_row)

            data.append(current_row)

            sr_no += 1

        print("\nFINAL DATA:")
        print(data)

        print("\n========== UPCOMING VESSEL REPORT END ==========\n")

        return jsonify({

            "success": True,

            "data": data

        })

    except Exception as e:

        print("\n========== UPCOMING VESSEL REPORT ERROR ==========")

        import traceback

        traceback.print_exc()

        print(str(e))

        print("========== ERROR END ==========\n")

        return jsonify({

            "success": False,

            "message": str(e)

        })

    finally:

        print("\nCLOSING DB CONNECTION")

        cur.close()

        conn.close()

# @bp.route(
#     '/api/module/RP01/mbc_expected_report',
#     methods=['GET']
# )
# @login_required
# def mbc_expected_report():

#     report_date = request.args.get("report_date")

#     print("\n========== MBC EXPECTED REPORT START ==========")
#     print("REPORT DATE:", report_date)

#     if not report_date:

#         return jsonify({
#             "success": False,
#             "message": "Report date required"
#         })

#     conn = get_db()
#     cur = get_cursor(conn)

#     try:

#         query = """

#         SELECT

#             mh.id,

#             mh.mbc_name,

#             mh.cargo_name,

#             mh.bl_quantity,

#             mh.load_port,

#             dpl.arrival_gull_island

#         FROM mbc_header mh

#         LEFT JOIN mbc_discharge_port_lines dpl
#             ON dpl.mbc_id = mh.id

#         WHERE

#             NULLIF(TRIM(dpl.arrival_gull_island), '') IS NOT NULL

#             AND DATE(
#                 NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp
#             )
#             BETWEEN
#                 (%s::date - INTERVAL '1 day')
#             AND
#                 %s::date

#         ORDER BY

#             NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp

#         """

#         print(query)
#         print(report_date)

#         cur.execute(
#             query,
#             (
#                 report_date,
#                 report_date
#             )
#         )

#         rows = cur.fetchall()

#         print("TOTAL ROWS:", len(rows))

#         data = []

#         sr_no = 1

#         for row in rows:

#             eta_mumbai = _parse_flexible_dt(row["arrival_gull_island"], "%d-%m-%Y %H:%M")

#             data.append({

#                 "mbc_no": sr_no,

#                 "mbc_name": row["mbc_name"] or "",

#                 "cargo": row["cargo_name"] or "",

#                 "bl_qty": int(row["bl_quantity"] or 0),

#                 "load_port": row["load_port"] or "",

#                 "eta_mumbai": eta_mumbai

#             })

#             sr_no += 1

#         return jsonify({

#             "success": True,

#             "data": data

#         })

#     except Exception as e:

#         import traceback
#         traceback.print_exc()

#         return jsonify({

#             "success": False,

#             "message": str(e)

#         })

#     finally:

#         cur.close()
#         conn.close()

@bp.route(
    '/api/module/RP01/mbc_expected_report',
    methods=['GET']
)
@login_required
def mbc_expected_report():

    report_date = request.args.get("report_date")

    print("\n========== MBC EXPECTED REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:
        return jsonify({
            "success": False,
            "message": "Report date required"
        })

    conn = get_db()
    cur = get_cursor(conn)

    try:

        query = """

        SELECT
            mh.id,
            mh.mbc_name,
            mh.cargo_name,
            mh.bl_quantity,
            mh.load_port,
            lpl.eta

        FROM mbc_header mh

        LEFT JOIN mbc_discharge_port_lines dpl
            ON dpl.mbc_id = mh.id

        LEFT JOIN mbc_load_port_lines lpl
            ON lpl.mbc_id = mh.id

        WHERE
            mh.id <> 374
            AND

            -- Cast off from load port
            NULLIF(TRIM(lpl.cast_off_load_port), '') IS NOT NULL

            -- Not yet arrived at Gull Island
            AND NULLIF(TRIM(dpl.arrival_gull_island), '') IS NULL

            AND DATE(
                NULLIF(TRIM(lpl.cast_off_load_port), '')::timestamp
            )
            BETWEEN
                (%s::date - INTERVAL '1 day')
            AND
                %s::date

        ORDER BY
            NULLIF(TRIM(lpl.cast_off_load_port), '')::timestamp

        """

        print(query)
        print(report_date)

        cur.execute(
            query,
            (
                report_date,
                report_date
            )
        )

        rows = cur.fetchall()

        print("TOTAL ROWS:", len(rows))

        data = []

        sr_no = 1

        for row in rows:

            eta_gull = _parse_flexible_dt(
                row["eta"],
                "%d-%m-%Y %H:%M"
            )

            data.append({

                "mbc_no": sr_no,
                "mbc_name": row["mbc_name"] or "",
                "cargo": row["cargo_name"] or "",
                "bl_qty": int(row["bl_quantity"] or 0),
                "load_port": row["load_port"] or "",
                "eta_mumbai": eta_gull

            })

            sr_no += 1

        return jsonify({

            "success": True,
            "data": data

        })

    except Exception as e:

        import traceback
        traceback.print_exc()

        return jsonify({

            "success": False,
            "message": str(e)

        })

    finally:

        cur.close()
        conn.close()

@bp.route(
    '/api/module/RP01/tide_report',
    methods=['GET']
)
@login_required
def tide_report():

    report_date = request.args.get("report_date")

    print("\n========== TIDE REPORT START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:

        return jsonify({
            "success": False,
            "message": "Report date required"
        })

    conn = get_db()
    cur = get_cursor(conn)

    try:

        cur.execute("""

            SELECT

                tide_datetime,

                tide_meters

            FROM tide_master

            WHERE

                NULLIF(TRIM(tide_datetime), '') IS NOT NULL

                AND DATE(
                    NULLIF(TRIM(tide_datetime), '')::timestamp
                ) = %s

            ORDER BY

                NULLIF(TRIM(tide_datetime), '')::timestamp

        """, (report_date,))

        rows = cur.fetchall()

        print("ROWS:", rows)

        if not rows:

            return jsonify({
                "success": True,
                "data": []
            })

        heights = [float(r["tide_meters"] or 0) for r in rows]

        if len(heights) >= 2:
            current = "HW" if heights[0] > heights[1] else "LW"
        else:
            current = "HW"

        tide_data = []

        for row in rows:

            time_disp = _parse_flexible_dt(row["tide_datetime"], "%H:%M")

            tide_data.append({

                "type": current,

                "time": time_disp,

                "mtrs": float(row["tide_meters"] or 0)

            })

            current = "LW" if current == "HW" else "HW"

        print(tide_data)

        return jsonify({

            "success": True,

            "data": tide_data

        })

    except Exception as e:

        import traceback
        traceback.print_exc()

        return jsonify({

            "success": False,

            "message": str(e)

        })

    finally:

        cur.close()
        conn.close()


@bp.route(
    '/api/module/RP01/vessel_discharge_summary',
    methods=['GET']
)
@login_required
def vessel_discharge_summary():

    report_date = request.args.get('report_date')

    print("\n========== VESSEL DISCHARGE SUMMARY START ==========")
    print("REPORT DATE:", report_date)

    if not report_date:

        print("ERROR: REPORT DATE MISSING")

        return jsonify({

            "success": False,

            "message": "Report date required"
        })

    conn = get_db()

    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        # ----------------------------------------------------------------
        # WINDOW LOGIC
        #
        # window_end   = selected report_date at 08:00 AM
        # window_start = 1st of the "active" month at 08:00 AM
        #
        # If report_date is the 1st of a month, there is no "month to
        # date" data for the current month yet, so we roll back and show
        # the ENTIRE previous month instead.
        #
        # Example: report_date = 2026-07-01
        #   -> window_start = 2026-06-01 08:00:00
        #   -> window_end   = 2026-07-01 08:00:00   (covers all of June)
        #
        # Example: report_date = 2026-07-15
        #   -> window_start = 2026-07-01 08:00:00
        #   -> window_end   = 2026-07-15 08:00:00   (month-to-date)
        # ----------------------------------------------------------------

        if report_dt.day == 1:
            prev_month_last_day = report_dt.replace(day=1) - timedelta(days=1)
            month_start_date = prev_month_last_day.replace(day=1)
        else:
            month_start_date = report_dt.replace(day=1)

        window_start = month_start_date.replace(
            hour=8, minute=0, second=0, microsecond=0
        )

        window_end = report_dt.replace(
            hour=8, minute=0, second=0, microsecond=0
        )

        print("WINDOW START:", window_start)
        print("WINDOW END:", window_end)

        # ----------------------------------------------------------------
        # FIX: vcn_cargo_declaration (cargo lines) and ldud_anchorage
        # (anchorage/discharge legs) are BOTH one-to-many against
        # ldud_header. Joining them directly in the same query and then
        # SUM()-ing bl_quantity caused row fanout: if a vessel had 2
        # ldud_anchorage rows, every cargo row got duplicated once per
        # anchorage row, so SUM(bl_quantity) came out doubled (or worse).
        #
        # Fix: aggregate each side independently in its own LATERAL
        # subquery (one row per ldud_header row), THEN join those
        # pre-aggregated single rows together. No more fanout.
        # ----------------------------------------------------------------

        query = """

        SELECT

            lh.id,

            lh.vessel_name,

            vcd.cargo_name,

            vcd.bl_quantity,

            ----------------------------------------------------------------
            -- VCN DOC NUMBER
            ----------------------------------------------------------------
            vh.vcn_doc_num,

            ----------------------------------------------------------------
            -- LOAD PORT
            ----------------------------------------------------------------
            vh.load_port,

            ----------------------------------------------------------------
            -- DISCHARGE COMMENCED
            ----------------------------------------------------------------
            anch.discharge_commenced,

            ----------------------------------------------------------------
            -- DISCHARGE COMPLETED
            ----------------------------------------------------------------
            anch.discharge_completed,

            ----------------------------------------------------------------
            -- TIME TAKEN IN HOURS
            ----------------------------------------------------------------
            ROUND(

                EXTRACT(
                    EPOCH FROM
                    (
                        anch.discharge_completed
                        -
                        anch.discharge_commenced
                    )
                ) / 3600,

                2

            ) AS time_taken_hrs

        FROM ldud_header lh

        LEFT JOIN vcn_header vh
            ON vh.id = lh.vcn_id

        LEFT JOIN LATERAL (

            SELECT
                STRING_AGG(
                    DISTINCT TRIM(cargo_name),
                    ', '
                    ORDER BY TRIM(cargo_name)
                ) AS cargo_name,

                SUM(
                    COALESCE(bl_quantity, 0)
                ) AS bl_quantity

            FROM vcn_cargo_declaration
            WHERE vcn_id = lh.vcn_id

        ) vcd ON TRUE

        LEFT JOIN LATERAL (

            SELECT
                MIN(discharge_started)   AS discharge_commenced,
                MAX(discharge_commenced) AS discharge_completed

            FROM ldud_anchorage
            WHERE ldud_id = lh.id

        ) anch ON TRUE

        WHERE

        anch.discharge_completed IS NOT NULL

        AND anch.discharge_completed >= %s
        AND anch.discharge_completed <  %s

        ORDER BY

            anch.discharge_completed

        """

        print("\nEXECUTING QUERY:")
        print(query)

        print("\nQUERY PARAMS:")
        print(window_start, window_end)

        cur.execute(

            query,

            (
                window_start,
                window_end
            )

        )

        print("\nQUERY EXECUTED SUCCESSFULLY")

        rows = cur.fetchall()

        print("\nRAW FETCHED ROWS:")
        print(rows)

        print("\nTOTAL ROWS:")
        print(len(rows))

        data = []

        sr_no = 1

        for row in rows:

            print("\n========== CURRENT ROW ==========")
            print(row)

            discharge_commenced = ""

            if row['discharge_commenced']:

                discharge_commenced = (
                    row['discharge_commenced']
                    .strftime('%d-%m-%Y %H:%M')
                )

            discharge_completed = ""

            if row['discharge_completed']:

                discharge_completed = (
                    row['discharge_completed']
                    .strftime('%d-%m-%Y %H:%M')
                )

            current_row = {

                "vsl_no":
                    sr_no,

                "vessel_name":
                    row['vessel_name']
                    or "",

                "cargo":
                    row['cargo_name']
                    or "",

                "bl_qty":
                    int(
                        row['bl_quantity']
                        or 0
                    ),

                "load_port":
                    row['load_port']
                    or "",

                "vcn_call_no":
                    row['vcn_doc_num']
                    or "",

                "discharge_commenced":
                    discharge_commenced,

                "discharge_completed":
                    discharge_completed,

                "time_taken_hrs":
                    float(
                        row['time_taken_hrs']
                        or 0
                    )

            }

            print("\nFORMATTED ROW:")
            print(current_row)

            data.append(current_row)

            sr_no += 1

        print("\n========== FINAL RESPONSE ==========")

        print("\nTYPE OF DATA:")
        print(type(data))

        print("\nFINAL DATA:")
        print(data)

        print("\nTOTAL RECORDS:")
        print(len(data))

        print("\n========== VESSEL DISCHARGE SUMMARY END ==========\n")

        return jsonify({

            "success": True,

            "data": data

        })

    except Exception as e:

        print("\n========== VESSEL DISCHARGE SUMMARY ERROR ==========")

        import traceback

        traceback.print_exc()

        print(str(e))

        print("========== ERROR END ==========\n")

        return jsonify({

            "success": False,

            "message": str(e)

        })

    finally:

        print("\nCLOSING DB CONNECTION")

        cur.close()

        conn.close()

# =========================================================
# FULL DAILY MIS REPORT EXCEL
#
# Rebuilt to mirror the layout of the reference MIS workbook
# (single continuous sheet, no artificial "section title"
# banners like "MONTHLY CARGO REPORT" / "MBC REPORT" — only
# the row captions that genuinely appear in the reference,
# e.g. "MBC'S DISCHARGE COMPLETED").
#
# Anything the current schema has no data source for is left
# blank / "NA", same convention already used in
# barge_status_report() above, with a comment explaining why.
# =========================================================

# @bp.route(
#     '/api/module/RP01/daily_progress_report_excel',
#     methods=['GET', 'POST']
# )
# @login_required
# # def daily_progress_report_excel():

#     if request.method == 'POST':
#         payload = request.get_json(silent=True) or {}
#         report_date = payload.get('report_date')
#         barge_status_edits = payload.get('barge_status_edits', {}) or {}
#     else:
#         report_date = request.args.get('report_date')
#         barge_status_edits = {}

#     if not report_date:
#         return jsonify({
#             "success": False,
#             "message": "Report date required"
#         })

#     conn = get_db()
#     cur = get_cursor(conn)

#     try:
#         report_dt = datetime.strptime(report_date, "%Y-%m-%d")

#         window_end = datetime(
#             report_dt.year, report_dt.month, report_dt.day, 8, 0, 0
#         )
#         window_start = window_end - timedelta(hours=24)
#         month_start = report_dt.replace(day=1).date()

#         # =====================================================
#         # STYLES — matched cell-by-cell against the reference
#         # workbook (see header comment above for the mapping).
#         # =====================================================

#         thin = Side(style='thin', color='000000')
#         border = Border(left=thin, right=thin, top=thin, bottom=thin)

#         yellow_fill = PatternFill('solid', fgColor='FFFF00')
#         white_fill = PatternFill('solid', fgColor='FFFFFF')

#         center = Alignment(horizontal='center', vertical='center', wrap_text=True)
#         left = Alignment(horizontal='left', vertical='center', wrap_text=True)

#         title_font = Font(name='Calibri', bold=True, size=16)
#         caption_font = Font(name='Calibri', bold=False, size=16)
#         value_font = Font(name='Calibri', bold=False, size=12)
#         section_font = Font(name='Calibri', bold=True, size=16, color='FF0000')
#         delay_font = Font(name='Calibri', bold=True, size=16, color='000000')
#         TALL_ROW_HEIGHT = 60
#         header_font = Font(name='Calibri', bold=True, size=13)
#         data_font = Font(name='Calibri', bold=False, size=11)

#         # ---------------------------------------------------
#         # W/W Hrs formatting helper (decimal hours -> H:MM:SS)
#         # ---------------------------------------------------
#         def format_hrs_to_hms(hours):
#             if hours is None:
#                 return ''
#             total_seconds = int(round(hours * 3600))
#             h = total_seconds // 3600
#             m = (total_seconds % 3600) // 60
#             s = total_seconds % 60
#             return f"{h}:{m:02d}:{s:02d}"

#         def caption(row, col, text, span=1, font=caption_font, fill=white_fill, align=left):
#             """Plain (non-highlighted) row/column caption."""
#             if span > 1:
#                 ws.merge_cells(start_row=row, start_column=col,
#                                 end_row=row, end_column=col + span - 1)
#             c = ws.cell(row, col, text)
#             c.font = font
#             c.alignment = align
#             c.fill = fill
#             c.border = border
#             if span > 1:
#                 for extra in range(col + 1, col + span):
#                     ec = ws.cell(row, extra)
#                     ec.fill = fill
#                     ec.border = border
#             return c

#         def section(row, col, text, span=1, align=left):
#             """Bold red-on-yellow section header."""
#             return caption(row, col, text, span=span, font=section_font,
#                             fill=yellow_fill, align=align)

#         def value(row, col, val, span=1, font=value_font, align=center):
#             return caption(row, col, val, span=span, font=font,
#                             fill=white_fill, align=align)

#         def header(row, col, text, span=1, align=center):
#             return caption(row, col, text, span=span, font=header_font,
#                             fill=yellow_fill, align=align)

#         def data(row, col, val, align=center, span=1):
#             c = ws.cell(row, col, _clean_excel_val(val) if val not in (None, '') else '')
#             c.font = data_font
#             c.alignment = align
#             c.fill = white_fill
#             c.border = border
#             if span > 1:
#                 for extra in range(col + 1, col + span):
#                     ec = ws.cell(row, extra)
#                     ec.fill = white_fill
#                     ec.border = border
#             return c

#         def fmt_dt(dt_value):
#             if not dt_value:
#                 return ''
#             if hasattr(dt_value, 'strftime'):
#                 return dt_value.strftime('%d-%m-%Y %H:%M')
#             return _parse_flexible(str(dt_value), '%d-%m-%Y %H:%M')

#         def _parse_flexible(raw, out_fmt):
#             if not raw:
#                 return ''
#             s = str(raw).replace('T', ' ').strip()
#             for f in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
#                 try:
#                     return datetime.strptime(s, f).strftime(out_fmt)
#                 except ValueError:
#                     continue
#             try:
#                 return datetime.strptime(s[:16], '%Y-%m-%d %H:%M').strftime(out_fmt)
#             except ValueError:
#                 return s

#         wb = Workbook()
#         ws = wb.active
#         ws.title = "MIS"

#         # =====================================================
#         # TITLE BAR
#         # =====================================================

#         ws.merge_cells('A1:W1')
#         t = ws.cell(1, 1, 'DAILY REPORT OF JSW DHARAMTAR PORT OPERATIONS')
#         t.font = title_font
#         t.alignment = center
#         t.fill = yellow_fill
#         t.border = border
#         for c in range(2, 24):
#             cc = ws.cell(1, c)
#             cc.fill = yellow_fill
#             cc.border = border
#         caption(1, 24, 'Document No.OPE/0100/F/10', span=6, font=title_font, align=center)

#         # =====================================================
#         # REPORT DATE + DOCUMENT CONTROL ROW
#         # =====================================================

#         row_no = 2
#         caption(row_no, 1, 'Report Date :', font=title_font)
#         value(row_no, 16,
#               report_dt.strftime('%d/%m/%Y') + ' @ 06:00 Hrs',
#               span=6, align=center)
#         caption(row_no, 22, 'Rev. No: 00', span=2, font=title_font, align=center)
#         caption(row_no, 24, 'Issue No: 01', span=4, font=title_font, align=center)
#         caption(row_no, 28, 'Issue Date:10.12.2022', span=6, font=title_font, align=left)

#         row_no = 3

#         # =====================================================
#         # STEP 1: VESSEL LIST FOR THIS REPORT WINDOW
#         # =====================================================

#         vessel_query = """
#         SELECT
#             lh.id,
#             lh.vessel_name,
#             vcd.cargo_name,
#             vcd.bl_quantity,
#             first_anchor.arrived_mfl,
#             first_anchor.arrived_mbpt,
#             first_anchor.discharge_started,
#             last_anchor.discharge_completed AS discharge_commenced
#         FROM ldud_header lh
#         LEFT JOIN LATERAL (
#             SELECT
#                 STRING_AGG(cargo_name, ' + ' ORDER BY cargo_name) AS cargo_name,
#                 SUM(bl_qty) AS bl_quantity
#             FROM (
#                 SELECT TRIM(cargo_name) AS cargo_name,
#                        SUM(COALESCE(bl_quantity, 0)) AS bl_qty
#                 FROM vcn_cargo_declaration
#                 WHERE vcn_id = lh.vcn_id
#                 GROUP BY TRIM(cargo_name)
#             ) cargo
#         ) vcd ON TRUE
#         LEFT JOIN LATERAL (
#             SELECT
#                 MIN(CASE WHEN anchorage_name ILIKE '%%PLA%%' THEN anchored END) AS arrived_mfl,
#                 MIN(CASE WHEN anchorage_name NOT ILIKE '%%PLA%%' THEN anchored END) AS arrived_mbpt,
#                 MIN(discharge_started) AS discharge_started
#             FROM ldud_anchorage
#             WHERE ldud_id = lh.id
#         ) first_anchor ON TRUE
#         LEFT JOIN LATERAL (
#             SELECT
#                 CASE
#                     WHEN EXISTS (
#                         SELECT 1 FROM ldud_anchorage x
#                         WHERE x.ldud_id = lh.id
#                         AND x.discharge_started IS NOT NULL
#                         AND x.discharge_commenced IS NULL
#                     ) THEN NULL
#                     ELSE MAX(discharge_commenced)
#                 END AS discharge_completed
#             FROM ldud_anchorage
#             WHERE ldud_id = lh.id
#         ) last_anchor ON TRUE
#         WHERE
#             first_anchor.discharge_started IS NOT NULL
#             AND first_anchor.discharge_started < %s
#             AND (
#                 last_anchor.discharge_completed IS NULL
#                 OR last_anchor.discharge_completed >= %s
#                 OR EXISTS (
#                     SELECT 1 FROM ldud_barge_lines b
#                     WHERE b.ldud_id = lh.id
#                     AND (b.completed_discharge_berth IS NULL OR b.cast_off_berth IS NULL)
#                 )
#             )
#         ORDER BY first_anchor.discharge_started, lh.id
#         """

#         cur.execute(vessel_query, (window_end, window_start))
#         vessels = cur.fetchall()
#         vessel_ids = [v['id'] for v in vessels]

#         # =====================================================
#         # W/W HRS DEDUCTIONS: Mother Vessel Agent / Force Majeure / MBP
#         # Same logic as monthly_cargo_report — ldud_delays has no FK
#         # to vessel_delay_types, so join on name (TRIMmed/LOWERed).
#         #   MOTHER VESSEL ACCOUNT -> "Mother Vessel Agent"
#         #   FORCE MAJEURE         -> "Force Majeure"
#         #   MbPT                  -> "MBP"
#         # =====================================================

#         delay_map = {}  # { ldud_id: [ (start_dt, end_dt), ... ] }

#         if vessel_ids:
#             cur.execute("""
#                 SELECT
#                     d.ldud_id,
#                     d.start_datetime,
#                     d.end_datetime,
#                     vdt.type AS delay_type
#                 FROM ldud_delays d
#                 JOIN vessel_delay_types vdt
#                     ON TRIM(LOWER(vdt.name)) = TRIM(LOWER(d.delay_name))
#                 WHERE d.ldud_id = ANY(%s)
#                 AND vdt.type IN ('MOTHER VESSEL ACCOUNT', 'FORCE MAJEURE', 'MbPT')
#                 AND d.start_datetime IS NOT NULL
#                 AND d.end_datetime IS NOT NULL
#             """, (vessel_ids,))

#             for r in cur.fetchall():

#                 try:
#                     d_start = datetime.fromisoformat(r["start_datetime"])
#                     d_end = datetime.fromisoformat(r["end_datetime"])
#                 except (ValueError, TypeError):
#                     continue

#                 crane_text = (r["crane_number"] or "").strip()

#                 if crane_text:
#                     crane_count = len(
#                         [x for x in crane_text.split(",") if x.strip()]
#                     )
#                 else:
#                     crane_count = 0

#                 delay_map.setdefault(
#                     r["ldud_id"],
#                     []
#                 ).append(
#                     (
#                         d_start,
#                         d_end,
#                         crane_count
#                     )
#                 )

#         def compute_ww_hours(ldud_id, discharge_started, discharge_completed, day_label):
#             """Gross hours for the 8am(day_label)->8am(day_label+1) window,
#             clipped to [discharge_started, discharge_completed or ongoing],
#             minus overlapping Mother Vessel Agent / Force Majeure / MBP delay time."""
#             if discharge_started is None:
#                 return None

#             day_win_start = datetime.strptime(day_label, "%d-%m-%Y").replace(
#                 hour=8, minute=0, second=0, microsecond=0
#             )
#             day_win_end = day_win_start + timedelta(hours=24)

#             gross_start = max(discharge_started, day_win_start)
#             gross_end = min(discharge_completed, day_win_end) if discharge_completed else day_win_end

#             gross_seconds = (gross_end - gross_start).total_seconds()
#             gross_hours = max(gross_seconds / 3600, 0)
#             gross_hours = min(gross_hours, 24)

#             deduction_hours = 0
#             for delay_start, delay_end in delay_map.get(ldud_id, []):
#                 clip_start = max(delay_start, day_win_start)
#                 clip_end = min(delay_end, day_win_end)
#                 overlap = (clip_end - clip_start).total_seconds() / 3600
#                 if overlap > 0:
#                     deduction_hours += overlap

#             return max(gross_hours - deduction_hours, 0)

#         # =====================================================
#         # VESSEL DAILY GRID
#         # =====================================================

#         row_labels = [
#             'Vessel Name', 'Cargo / Source', 'B/L QTY.(MT) ',
#             'Arrived at MFL', 'Arrived at MbPT', 'Discharge Commenced ',
#             'Pre-Berthing Delay', 'Discharge Completed '
#         ]

#         VESSEL_BLOCK_WIDTH = 3

#         grid_start = row_no
#         for i, label in enumerate(row_labels):
#             caption(grid_start + i, 1, label, span=2)

#         col = 3
#         vessel_col_map = {}
#         for v in vessels:
#             vessel_col_map[v['id']] = col

#             arrival_for_delay = v['arrived_mfl'] or v['arrived_mbpt']
#             pre_delay = ''
#             if v['discharge_started'] and arrival_for_delay:
#                 hrs = round((v['discharge_started'] - arrival_for_delay).total_seconds() / 3600, 2)
#                 pre_delay = f"{hrs} Hrs"

#             discharge_completed_disp = ''
#             if v['discharge_commenced'] and window_start <= v['discharge_commenced'] < window_end:
#                 discharge_completed_disp = fmt_dt(v['discharge_commenced'])

#             values = [
#                 v['vessel_name'] or '',
#                 v['cargo_name'] or '',
#                 v['bl_quantity'] or '',
#                 fmt_dt(v['arrived_mfl']),
#                 fmt_dt(v['arrived_mbpt']),
#                 fmt_dt(v['discharge_started']),
#                 pre_delay,
#                 discharge_completed_disp,
#             ]

#             for r_off, v2 in enumerate(values):
#                 value(grid_start + r_off, col, v2, span=VESSEL_BLOCK_WIDTH)

#             col += VESSEL_BLOCK_WIDTH

#         row_no = grid_start + len(row_labels) + 1

#         # =====================================================
#         # STEP 2: DAILY CARGO QUANTITY PER VESSEL
#         # =====================================================

#         daily_query = """
#         SELECT
#             lh.id AS ldud_id,
#             TRIM(vcd.cargo_name) AS cargo_name,
#             TO_CHAR(DATE(lco.start_time), 'DD-MM-YYYY') AS day_label,
#             DATE(lco.start_time) AS cargo_date,
#             COALESCE(SUM(lco.quantity), 0) AS total_qty
#         FROM ldud_header lh
#         JOIN vcn_cargo_declaration vcd ON vcd.vcn_id = lh.vcn_id
#         LEFT JOIN LATERAL (
#     SELECT MIN(discharge_started) AS discharge_started
#     FROM ldud_anchorage
#     WHERE ldud_id = lh.id
# ) first_anchor ON TRUE

# LEFT JOIN ldud_vessel_operations lco
#     ON lco.ldud_id = lh.id
#     AND LOWER(TRIM(lco.cargo_name)) = LOWER(TRIM(vcd.cargo_name))
#     AND DATE(lco.start_time)
#         BETWEEN DATE(first_anchor.discharge_started) AND %s::date
#         WHERE lh.id = ANY(%s)
#         GROUP BY lh.id, TRIM(vcd.cargo_name), DATE(lco.start_time)
#         ORDER BY DATE(lco.start_time)
#         """

#         daily_by_vessel = {v['id']: {} for v in vessels}

#         if vessel_ids:
#             cur.execute(daily_query, (report_date, vessel_ids))
#             for r in cur.fetchall():
#                 if not r['day_label']:
#                     continue
#                 day = r['day_label']
#                 qty = float(r['total_qty'] or 0)
#                 if not qty:
#                     continue
#                 bucket = daily_by_vessel.setdefault(r['ldud_id'], {})
#                 entry = bucket.setdefault(day, {'qty': 0.0, 'cargoes': []})
#                 entry['qty'] += qty
#                 cname = r['cargo_name'] or ''
#                 if cname and cname not in entry['cargoes']:
#                     entry['cargoes'].append(cname)

#         all_days = sorted(
#             {d for bucket in daily_by_vessel.values() for d in bucket},
#             key=lambda s: datetime.strptime(s, '%d-%m-%Y')
#         )

#         # =====================================================
#         # DATE / DAY MATRIX
#         # =====================================================

#         matrix_header_row = row_no
#         section(matrix_header_row, 1, 'Date / Day')
#         caption(matrix_header_row, 2, 'Total MV Disch', font=header_font)

#         for v in vessels:
#             c = vessel_col_map[v['id']]
#             header(matrix_header_row, c, 'Cargo / Source')
#             header(matrix_header_row, c + 1, 'Qty in MT')
#             header(matrix_header_row, c + 2, 'W/W Hrs.')

#         matrix_row = matrix_header_row + 1
#         vessel_totals = {v['id']: 0.0 for v in vessels}
#         vessel_ww_totals = {v['id']: 0.0 for v in vessels}  # decimal hours, for TOTAL + Avg rows

#         for i, day in enumerate(all_days, start=1):
#             day_total = 0.0
#             caption(matrix_row, 1, f"{day}/{i:02d}", align=left)

#             for v in vessels:
#                 c = vessel_col_map[v['id']]
#                 entry = daily_by_vessel.get(v['id'], {}).get(day)
#                 qty = entry['qty'] if entry else 0
#                 cargo_text = ' + '.join(entry['cargoes']) if entry else ''
#                 if qty:
#                     data(matrix_row, c, cargo_text, align=left)
#                     data(matrix_row, c + 1, qty)
#                     day_total += qty
#                     vessel_totals[v['id']] += qty
#                 else:
#                     data(matrix_row, c, '')
#                     data(matrix_row, c + 1, '')

#                 # W/W Hrs — clipped to this day's 8am->8am window,
#                 # minus Mother Vessel Agent / Force Majeure / MBP delay time.
#                 ww_hours = compute_ww_hours(
#                     v['id'], v['discharge_started'], v['discharge_commenced'], day
#                 )
#                 if ww_hours and ww_hours > 0:
#                     data(matrix_row, c + 2, format_hrs_to_hms(ww_hours))
#                     vessel_ww_totals[v['id']] += ww_hours
#                 else:
#                     data(matrix_row, c + 2, '')

#             data(matrix_row, 2, day_total)
#             matrix_row += 1

#         # TOTAL row
#         caption(matrix_row, 2, 'TOTAL', font=header_font)
#         for v in vessels:
#             c = vessel_col_map[v['id']]
#             header(matrix_row, c, 'TOTAL')
#             data(matrix_row, c + 1, vessel_totals[v['id']])
#             total_ww = vessel_ww_totals[v['id']]
#             data(matrix_row, c + 2, format_hrs_to_hms(total_ww) if total_ww > 0 else '')
#         matrix_row += 1

#         # BALANCE ON BOARD row
#         caption(matrix_row, 2, 'Balance on Board', font=header_font)
#         for v in vessels:
#             c = vessel_col_map[v['id']]
#             bl_qty = float(v['bl_quantity'] or 0)
#             balance = max(bl_qty - vessel_totals[v['id']], 0)
#             header(matrix_row, c, 'Balance on Board')
#             data(matrix_row, c + 1, balance)
#             data(matrix_row, c + 2, '')
#         matrix_row += 1

#         # AVG DISCHARGE RATE PWWD row = total qty / total W/W hours
#         caption(matrix_row, 2, 'Avg Discharge Rate PWWD', font=header_font)
#         for v in vessels:
#             c = vessel_col_map[v['id']]
#             header(matrix_row, c, 'Avg Discharge Rate PWWD')
#             total_ww = vessel_ww_totals[v['id']]
#             if total_ww > 0:
#                 avg_rate = round(vessel_totals[v['id']] / total_ww, 2)
#             else:
#                 avg_rate = 'NA'
#             data(matrix_row, c + 1, avg_rate)
#             data(matrix_row, c + 2, '')
#         matrix_row += 1

#         # HOOKS AVAILABLE row — no data source in schema; left as NA.
#         caption(matrix_row, 2, 'Hooks Available', font=header_font)
#         for v in vessels:
#             c = vessel_col_map[v['id']]
#             header(matrix_row, c, 'Hooks Available')
#             data(matrix_row, c + 1, 'NA')
#             data(matrix_row, c + 2, '')
#         matrix_row += 1

#         # =====================================================
#         # DELAYS (per vessel) — display block, unrelated to the
#         # W/W deduction math above (this shows ALL delay types,
#         # not just the three deducted ones).
#         # =====================================================

#         delay_query = """
#         SELECT
#             ld.ldud_id,
#             COALESCE(ld.delay_name, '') AS delay_name,
#             COALESCE(ld.crane_number, 'All') AS crane_number,
#             SUM(COALESCE(ld.total_time_mins, 0)) AS total_mins
#         FROM ldud_delays ld
#         WHERE ld.ldud_id = ANY(%s)
#         AND TO_TIMESTAMP(ld.start_datetime, 'YYYY-MM-DD"T"HH24:MI') < %s
#         AND (
#             ld.end_datetime IS NULL
#             OR TO_TIMESTAMP(ld.end_datetime, 'YYYY-MM-DD"T"HH24:MI') >= %s
#         )
#         GROUP BY ld.ldud_id, ld.delay_name, ld.crane_number
#         ORDER BY ld.ldud_id, ld.delay_name, ld.crane_number
#         """

#         delay_text_by_vessel = {v['id']: [] for v in vessels}

#         if vessel_ids:
#             cur.execute(delay_query, (vessel_ids, window_end, window_start))
#             grouped = {}
#             for r in cur.fetchall():
#                 key = (r['ldud_id'], r['delay_name'])
#                 grouped.setdefault(key, []).append(
#                     f"Crane {r['crane_number']} : "
#                     f"{int(r['total_mins']) // 60} Hrs {int(r['total_mins']) % 60} Mins"
#                 )
#             for (ldud_id, delay_name), parts in grouped.items():
#                 if delay_name:
#                     delay_text_by_vessel[ldud_id].append(
#                         f"{delay_name} :  " + "  ".join(parts) + "."
#                     )

#         for v in vessels:
#             c = vessel_col_map[v['id']]
#             ws.merge_cells(start_row=matrix_row, start_column=c,
#                             end_row=matrix_row, end_column=c + VESSEL_BLOCK_WIDTH - 1)
#             text = "\n".join(delay_text_by_vessel[v['id']]) or 'NA'
#             cell = ws.cell(matrix_row, c, text)
#             cell.font = delay_font
#             cell.alignment = left
#             cell.fill = yellow_fill
#             cell.border = border
#             for extra in range(c + 1, c + VESSEL_BLOCK_WIDTH):
#                 ec = ws.cell(matrix_row, extra)
#                 ec.fill = yellow_fill
#                 ec.border = border

#         ws.row_dimensions[matrix_row].height = TALL_ROW_HEIGHT

#         matrix_row += 1

#         row_no = matrix_row

#         # =====================================================
#         # MOTHER VESSEL NAME ROW — section header (red/yellow)
#         # =====================================================

#         tall_block_start = row_no

#         section(row_no, 1, 'Mother Vessel Name', span=2)
#         for i, v in enumerate(vessels, start=1):
#             c = vessel_col_map[v['id']]
#             data(row_no, c, f'Vessel # {i} :', align=left)
#             ws.merge_cells(start_row=row_no, start_column=c + 1,
#                             end_row=row_no, end_column=c + VESSEL_BLOCK_WIDTH - 1)
#             value(row_no, c + 1, v['vessel_name'] or '', span=VESSEL_BLOCK_WIDTH - 1, align=left)
#         row_no += 1

# # =====================================================
#         # BARGE STATUS
#         # =====================================================

#         barge_status_rows = [
#             ('At Jetty -Under Discharge / Loading', 'at_jetty'),
#             ('At Jetty - Waiting for Discharge', 'waiting_discharge'),
#             ('At R-19 - Waiting (Loaded)', 'r19_waiting_loaded'),
#             ('In transit - From MV/Gull to Jetty (Loaded )', None),
#             ('At Gull - Waiting (Loaded)', 'at_gull_loaded'),
#             ('Under Loading at MV', 'under_loading'),
#             ('Waiting for loading', 'waiting_loading'),
#             ('Waiting at Jetty- Empty', 'waiting_empty_jetty'),
#             ('Empty at Gull / R-19', 'empty_at_gull_r19'),
#             ('In transit - from Jetty to  MV', 'in_transit_jetty_to_mv'),
#             ('Breakdown / Off Hired/ Coastal', 'breakdown'),
#             ('Remarks', 'remarks'),
#         ]

#         barge_stats = {
#             lid: {
#                 'at_jetty': [], 'waiting_discharge': [], 'waiting_empty_jetty': [],
#                 'at_gull_loaded': [], 'under_loading': [], 'waiting_loading': [],
#                 'in_transit_jetty_to_mv': [], 'breakdown': [], 'remarks': [],
#             }
#             for lid in vessel_ids
#         }

#         if vessel_ids:
#             ws_str = window_start.strftime('%Y-%m-%dT%H:%M')
#             cur.execute("""
#                 SELECT
#                     b.ldud_id, b.barge_name,
#                     b.along_side_vessel, b.commenced_loading, b.completed_loading,
#                     b.cast_off_mv, b.along_side_berth, b.commence_discharge_berth,
#                     b.completed_discharge_berth, b.cast_off_berth, b.cast_off_port
#                 FROM ldud_barge_lines b
#                 WHERE b.ldud_id = ANY(%s)
#                 AND (b.cast_off_port IS NULL OR b.cast_off_port > %s)
#             """, (vessel_ids, ws_str))

#             for r in cur.fetchall():
#                 bn = (r['barge_name'] or '').strip()
#                 if not bn:
#                     continue
#                 if r['cast_off_port']:
#                     status = None
#                 elif r['completed_discharge_berth'] and not r['cast_off_berth']:
#                     status = 'waiting_empty_jetty'
#                 elif r['commence_discharge_berth'] and not r['cast_off_berth']:
#                     status = 'at_jetty'
#                 elif r['along_side_berth'] and not r['commence_discharge_berth']:
#                     status = 'waiting_discharge'
#                 elif r['cast_off_mv'] and not r['along_side_berth']:
#                     status = 'at_gull_loaded'
#                 elif r['commenced_loading'] and not r['completed_loading']:
#                     status = 'under_loading'
#                 elif r['along_side_vessel'] and not r['commenced_loading']:
#                     status = 'waiting_loading'
#                 else:
#                     status = None
#                 if status:
#                     barge_stats[r['ldud_id']][status].append(bn)

#         EDITABLE_BARGE_KEYS = {
#             'r19_waiting_loaded',
#             'empty_at_gull_r19',
#             'in_transit_jetty_to_mv',
#             'breakdown',
#             'remarks',
#         }

#         remarks_row_no = None

#         for label, key in barge_status_rows:
#             caption(row_no, 1, label, span=2)
#             for v in vessels:
#                 c = vessel_col_map[v['id']]
#                 ws.merge_cells(start_row=row_no, start_column=c,
#                                 end_row=row_no, end_column=c + VESSEL_BLOCK_WIDTH - 1)

#                 text = None

#                 if key in EDITABLE_BARGE_KEYS:
#                     # Manual edit from the UI wins if present
#                     manual_value = (
#                         barge_status_edits.get(str(v['id']), {}).get(key)
#                     )
#                     if manual_value:
#                         text = manual_value
#                     elif key is not None:
#                         computed = barge_stats.get(v['id'], {}).get(key, [])
#                         text = ' + '.join(computed) if computed else None
#                 elif key is not None:
#                     computed = barge_stats.get(v['id'], {}).get(key, [])
#                     text = ' + '.join(computed) if computed else None

#                 data(row_no, c, text if text else 'NA', align=left, span=VESSEL_BLOCK_WIDTH)

#             if key == 'remarks':
#                 remarks_row_no = row_no

#             row_no += 1

#         tall_block_end = row_no - 1
#         for r in range(tall_block_start, tall_block_end + 1):
#             ws.row_dimensions[r].height = TALL_ROW_HEIGHT

#         # Style the Remarks row LAST so nothing overwrites it afterward
#         if remarks_row_no:
#             last_col = vessel_col_map[vessels[-1]['id']] + VESSEL_BLOCK_WIDTH - 1
#             for c2 in range(1, last_col + 1):
#                 ws.cell(row=remarks_row_no, column=c2).fill = yellow_fill
#             ws.row_dimensions[remarks_row_no].height = 20

#         row_no += 1

#         # =====================================================
#         # CARGO TYPE WISE DISCHARGE
#         # =====================================================

#         data_date_obj = report_dt - timedelta(days=1)
#         data_date = data_date_obj.strftime("%Y-%m-%d")
#         cargo_month_start = data_date_obj.replace(day=1).strftime("%Y-%m-%d")

#         fy_start_year = data_date_obj.year if data_date_obj.month >= 4 else data_date_obj.year - 1
#         fy_start = f"{fy_start_year}-04-01"
#         historic_cutoff = f"{fy_start_year}-04-30"
#         live_start = f"{fy_start_year}-05-01"

#         EQUIP_EXPR = """
#             CASE TRIM(equipment_name)
#                 WHEN 'Barge Unloader 1' THEN 'BUL-01'
#                 WHEN 'Barge Unloader 2' THEN 'BUL-02'
#                 ELSE COALESCE(TRIM(equipment_name), 'Others')
#             END
#         """

#         def cat_key(ctype, ccat):
#             return f"{ctype}||{ccat}"

#         cur.execute("""
#             SELECT
#                 COALESCE(vc.cargo_type, 'Others') AS cargo_type,
#                 COALESCE(vc.cargo_category, 'Others') AS cargo_category
#             FROM vessel_cargo vc
#             GROUP BY vc.cargo_type, vc.cargo_category
#             ORDER BY vc.cargo_type, vc.cargo_category
#         """)
#         master_cargo_rows = cur.fetchall()

#         cur.execute(f"""
#             SELECT DISTINCT {EQUIP_EXPR} AS equipment
#             FROM lueu_lines
#             WHERE is_deleted IS NOT TRUE
#             ORDER BY 1
#         """)
#         master_equipment_rows = cur.fetchall()

#         cur.execute(f"""
#             SELECT
#                 COALESCE(vc.cargo_type, 'Others') AS cargo_type,
#                 COALESCE(vc.cargo_category, 'Others') AS cargo_category,
#                 {EQUIP_EXPR.replace('equipment_name', 'lbl.equipment_name')} AS equipment,
#                 SUM(lbl.quantity) AS day_qty
#             FROM lueu_lines lbl
#             LEFT JOIN vessel_cargo vc
#                 ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(lbl.cargo_name))
#             WHERE lbl.is_deleted IS NOT TRUE
#               AND lbl.quantity IS NOT NULL
#               AND lbl.entry_date::date = %(data_date)s::date
#             GROUP BY vc.cargo_type, vc.cargo_category, {EQUIP_EXPR.replace('equipment_name', 'lbl.equipment_name')}
#         """, {"data_date": data_date})
#         cargo_day_rows = cur.fetchall()

#         cur.execute("""
#             SELECT
#                 COALESCE(vc.cargo_type, 'Others') AS cargo_type,
#                 COALESCE(vc.cargo_category, 'Others') AS cargo_category,
#                 SUM(COALESCE(h.quantity, 0)) AS historic_total
#             FROM rp01_historical_lueu h
#             LEFT JOIN vessel_cargo vc
#                 ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(h.cargo_name))
#             WHERE h.quantity IS NOT NULL
#               AND h.entry_date BETWEEN %(fy_start)s::date AND %(historic_cutoff)s::date
#             GROUP BY vc.cargo_type, vc.cargo_category
#         """, {"fy_start": fy_start, "historic_cutoff": historic_cutoff})
#         cargo_historic_rows = cur.fetchall()

#         cur.execute("""
#             SELECT
#                 COALESCE(vc.cargo_type, 'Others') AS cargo_type,
#                 COALESCE(vc.cargo_category, 'Others') AS cargo_category,
#                 SUM(COALESCE(lbl.quantity, 0)) AS live_fy_total,
#                 SUM(CASE WHEN lbl.entry_date::date BETWEEN %(month_start)s::date AND %(data_date)s::date
#                     THEN COALESCE(lbl.quantity, 0) ELSE 0 END) AS month_total
#             FROM lueu_lines lbl
#             LEFT JOIN vessel_cargo vc
#                 ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(lbl.cargo_name))
#             WHERE lbl.is_deleted IS NOT TRUE
#               AND lbl.quantity IS NOT NULL
#               AND lbl.entry_date::date BETWEEN %(live_start)s::date AND %(data_date)s::date
#             GROUP BY vc.cargo_type, vc.cargo_category
#         """, {"live_start": live_start, "data_date": data_date, "month_start": cargo_month_start})
#         cargo_live_rows = cur.fetchall()

#         cargo_hierarchy = {}
#         for r in master_cargo_rows:
#             ctype = r['cargo_type']
#             ccat = r['cargo_category']
#             cargo_hierarchy.setdefault(ctype, [])
#             if ccat not in cargo_hierarchy[ctype]:
#                 cargo_hierarchy[ctype].append(ccat)

#         # ---------------------------------------------------
#         # Force sequence for BOTH the top-level cargo_type
#         # groups (e.g. CBRM, Clinker, Finish Goods headers)
#         # and the categories within each group:
#         #   IBRM, CBRM, FLUXES, CLINKER, SLAG  -- in that order,
#         #   then everything else afterwards (alphabetical).
#         # Matching is case-insensitive.
#         # ---------------------------------------------------
#         PRIORITY_ORDER = ['IBRM', 'CBRM', 'FLUXES', 'CLINKER', 'SLAG']

#         def priority_sort_key(name):
#             normalized = (name or '').strip().upper()
#             if normalized in PRIORITY_ORDER:
#                 return (0, PRIORITY_ORDER.index(normalized))
#             return (1, normalized)

#         # Reorder the cargo_type groups themselves
#         cargo_hierarchy = dict(
#             sorted(cargo_hierarchy.items(), key=lambda item: priority_sort_key(item[0]))
#         )

#         # Reorder the categories within each cargo_type group
#         for ctype in cargo_hierarchy:
#             cargo_hierarchy[ctype].sort(key=priority_sort_key)

#         all_keys = [cat_key(r['cargo_type'], r['cargo_category']) for r in master_cargo_rows]

#         equipment_rows = {}
#         for r in master_equipment_rows:
#             equipment_rows[r['equipment']] = {k: 0 for k in all_keys}

#         for r in cargo_day_rows:
#             equip = r['equipment']
#             key = cat_key(r['cargo_type'], r['cargo_category'])
#             equipment_rows.setdefault(equip, {k: 0 for k in all_keys})
#             equipment_rows[equip][key] = int(r['day_qty'] or 0)

#         historic_totals = {}
#         for r in cargo_historic_rows:
#             key = cat_key(r['cargo_type'], r['cargo_category'])
#             historic_totals[key] = int(r['historic_total'] or 0)

#         month_totals = {}
#         year_totals = {}
#         for r in cargo_live_rows:
#             key = cat_key(r['cargo_type'], r['cargo_category'])
#             month_totals[key] = int(r['month_total'] or 0)
#             live_fy = int(r['live_fy_total'] or 0)
#             hist = historic_totals.get(key, 0)
#             year_totals[key] = hist + live_fy

#         for key, hist_val in historic_totals.items():
#             if key not in year_totals:
#                 year_totals[key] = hist_val
#                 month_totals.setdefault(key, 0)

#         cargo_columns = [
#             cat_key(ctype, ccat)
#             for ctype, ccats in cargo_hierarchy.items()
#             for ccat in ccats
#         ]
#         cargo_column_labels = {
#             cat_key(ctype, ccat): ccat
#             for ctype, ccats in cargo_hierarchy.items()
#             for ccat in ccats
#         }

#         if cargo_columns:
#             type_row = row_no
#             cname_row = row_no + 1
#             cur_col = 3
#             for ctype, ccats in cargo_hierarchy.items():
#                 span = len(ccats)
#                 if span:
#                     caption(type_row, cur_col, ctype, span=span,
#                             font=header_font, fill=yellow_fill)
#                 for ccat in ccats:
#                     header(cname_row, cur_col, ccat)
#                     cur_col += 1

#             row_no = cname_row + 1
#             for equipment, qty_map in equipment_rows.items():
#                 caption(row_no, 1, equipment, span=2)
#                 cur_col = 3
#                 for key in cargo_columns:
#                     data(row_no, cur_col, qty_map.get(key, 0))
#                     cur_col += 1
#                 row_no += 1

#             caption(row_no, 1, 'Total For The Day', span=2, font=header_font)
#             cur_col = 3
#             for key in cargo_columns:
#                 header(row_no, cur_col, sum(qm.get(key, 0) for qm in equipment_rows.values()))
#                 cur_col += 1
#             row_no += 1

#             caption(row_no, 1, 'Total Receipts for the Month', span=2, font=header_font)
#             cur_col = 3
#             for key in cargo_columns:
#                 header(row_no, cur_col, month_totals.get(key, 0))
#                 cur_col += 1
#             row_no += 1

#             fy_label = f"FY {str(fy_start_year)[-2:]}-{str(fy_start_year + 1)[-2:]}"
#             caption(row_no, 1, f'Total Receipts {fy_label}', span=2, font=header_font)
#             cur_col = 3
#             for key in cargo_columns:
#                 header(row_no, cur_col, year_totals.get(key, 0))
#                 cur_col += 1
#             row_no += 2
#         else:
#             caption(row_no, 1, 'No barge discharge recorded for this window', span=2)
#             row_no += 2

#         # =====================================================
#         # MBC'S DISCHARGE COMPLETED
#         # =====================================================

#         cur.execute("""
#             SELECT
#                 mh.mbc_name, mh.cargo_name, mh.bl_quantity, mh.load_port,
#                 dpl.vessel_arrival_port, dpl.unloading_commenced,
#                 dpl.cleaning_commenced, dpl.unloading_completed,
#                 dpl.sailed_out_load_port
#             FROM mbc_header mh
#             LEFT JOIN mbc_discharge_port_lines dpl ON dpl.mbc_id = mh.id
#             WHERE
#                 NULLIF(TRIM(dpl.unloading_completed), '') IS NOT NULL
#                 AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp >= %s
#                 AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp < %s
#             ORDER BY NULLIF(TRIM(dpl.unloading_completed), '')::timestamp
#         """, (window_start, window_end))

#         mbc_completed = cur.fetchall()

#         def str_to_disp(v):
#             return _parse_flexible(v, '%d-%m-%Y : %H:%M')

#         section(row_no, 1, "MBC'S DISCHARGE COMPLETED ", span=8)
#         row_no += 1
#         headers = ['MBC Name', 'Cargo', 'Source', 'Qty', 'Arrived at Jetty',
#                    'Unloading / Loading   Commence', 'Cleaning Start',
#                    'Unloading / Loading   Completed', 'C/off from Jetty']
#         for i, h in enumerate(headers):
#             header(row_no, 1 + i, h)
#         row_no += 1
#         if not mbc_completed:
#             ws.merge_cells(start_row=row_no, start_column=1, end_row=row_no, end_column=len(headers))
#             caption(row_no, 1, 'No records for this window', span=len(headers))
#             row_no += 1
#         for r in mbc_completed:
#             vals_row = [
#                 r['mbc_name'] or '', r['cargo_name'] or '', r['load_port'] or '',
#                 int(r['bl_quantity'] or 0), str_to_disp(r['vessel_arrival_port']),
#                 str_to_disp(r['unloading_commenced']), str_to_disp(r['cleaning_commenced']),
#                 str_to_disp(r['unloading_completed']),
#                 r['sailed_out_load_port'].strftime('%d-%m-%Y : %H:%M') if r['sailed_out_load_port'] else '',
#             ]
#             for i, v2 in enumerate(vals_row):
#                 data(row_no, 1 + i, v2)
#             row_no += 1
#         row_no += 1

#         # =====================================================
#         # VESSELS / MBC — ARRIVED, EXPECTED
#         # =====================================================

#         def simple_table(title, rows, headers, keys):
#             nonlocal row_no
#             caption(row_no, 1, title, span=len(headers), font=header_font)
#             row_no += 1
#             for i, h in enumerate(headers):
#                 header(row_no, 1 + i, h)
#             row_no += 1
#             if not rows:
#                 ws.merge_cells(start_row=row_no, start_column=1,
#                                 end_row=row_no, end_column=len(headers))
#                 caption(row_no, 1, 'No records for this window', span=len(headers))
#                 row_no += 1
#             for idx, r in enumerate(rows, start=1):
#                 data(row_no, 1, idx)
#                 for i, k in enumerate(keys):
#                     data(row_no, 2 + i, r.get(k, ''), align=left)
#                 row_no += 1
#             row_no += 1

#         cur.execute("""
#             SELECT
#                 lh.vessel_name,
#                 STRING_AGG(DISTINCT TRIM(vcd.cargo_name), ', ' ORDER BY TRIM(vcd.cargo_name)) AS cargo,
#                 SUM(COALESCE(vcd.bl_quantity, 0)) AS bl_quantity,
#                 vh.load_port, lh.nor_accepted
#             FROM ldud_header lh
#             LEFT JOIN vcn_header vh ON vh.id = lh.vcn_id
#             LEFT JOIN vcn_cargo_declaration vcd ON vcd.vcn_id = lh.vcn_id
#             WHERE
#                 NULLIF(TRIM(lh.nor_accepted), '') IS NOT NULL
#                 AND DATE(NULLIF(TRIM(lh.nor_accepted), '')::timestamp)
#                     BETWEEN (%s::date - INTERVAL '1 day') AND %s::date
#             GROUP BY lh.id, lh.vessel_name, vh.load_port, lh.nor_accepted
#             ORDER BY NULLIF(TRIM(lh.nor_accepted), '')::timestamp
#         """, (report_date, report_date))

#         arrived_rows = [{
#             "vessel_name": r["vessel_name"] or "",
#             "cargo": r["cargo"] or "",
#             "bl_qty": int(r["bl_quantity"] or 0),
#             "load_port": r["load_port"] or "",
#             "arrived_mumbai": _parse_flexible(r["nor_accepted"], "%d-%m-%Y %H:%M"),
#         } for r in cur.fetchall()]

#         simple_table(
#             "VESSELS ARRIVED AT MUMBAI",
#             arrived_rows,
#             ["SR.NO.", "M.Vessel Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "Arrived @ Mumbai"],
#             ["vessel_name", "cargo", "bl_qty", "load_port", "arrived_mumbai"],
#         )

#         cur.execute("""
#             SELECT mh.mbc_name, mh.cargo_name, mh.bl_quantity, mh.load_port,
#                    dpl.vessel_arrival_port
#             FROM mbc_header mh
#             LEFT JOIN mbc_discharge_port_lines dpl ON dpl.mbc_id = mh.id
#             WHERE
#                 NULLIF(TRIM(dpl.vessel_arrival_port), '') IS NOT NULL
#                 AND DATE(NULLIF(TRIM(dpl.vessel_arrival_port), '')::timestamp)
#                     BETWEEN (%s::date - INTERVAL '1 day') AND %s::date
#             ORDER BY NULLIF(TRIM(dpl.vessel_arrival_port), '')::timestamp
#         """, (report_date, report_date))

#         mbc_arrived_rows = [{
#             "mbc_name": r["mbc_name"] or "",
#             "cargo": r["cargo_name"] or "",
#             "bl_qty": int(r["bl_quantity"] or 0),
#             "load_port": r["load_port"] or "",
#             "arrived_dharamtar": _parse_flexible(r["vessel_arrival_port"], "%d-%m-%Y %H:%M"),
#         } for r in cur.fetchall()]

#         simple_table(
#             "MBC ARRIVED AT DHARAMTAR",
#             mbc_arrived_rows,
#             ["SR.NO.", "MBC Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "Arrived  @ Dharamtar"],
#             ["mbc_name", "cargo", "bl_qty", "load_port", "arrived_dharamtar"],
#         )

#         cur.execute("""
#             SELECT vn.id, vh.vessel_name,
#                    STRING_AGG(DISTINCT TRIM(vcd.cargo_name), ', ' ORDER BY TRIM(vcd.cargo_name)) AS cargo,
#                    SUM(COALESCE(vcd.bl_quantity, 0)) AS bl_quantity,
#                    vh.load_port, vn.eta
#             FROM vcn_nominations vn
#             LEFT JOIN vcn_header vh ON vh.id = vn.vcn_id
#             LEFT JOIN vcn_cargo_declaration vcd ON vcd.vcn_id = vh.id
#             WHERE DATE(vn.eta) >= %s
#             GROUP BY vn.id, vh.vessel_name, vh.load_port, vn.eta
#             ORDER BY vn.eta
#         """, (report_date,))

#         upcoming_rows = [{
#             "vessel_name": r["vessel_name"] or "",
#             "cargo": r["cargo"] or "",
#             "bl_qty": int(r["bl_quantity"] or 0),
#             "load_port": r["load_port"] or "",
#             "eta_mumbai": _parse_flexible(r["eta"], "%d-%m-%Y %H:%M"),
#         } for r in cur.fetchall()]

#         simple_table(
#             "VESSELS EXPECTED AT MUMBAI",
#             upcoming_rows,
#             ["SR.NO.","M.Vessel Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "ETA @ Mumbai"],
#             ["vessel_name", "cargo", "bl_qty", "load_port", "eta_mumbai"],
#         )

#         cur.execute("""
#             SELECT mh.mbc_name, mh.cargo_name, mh.bl_quantity, mh.load_port,
#                    dpl.arrival_gull_island
#             FROM mbc_header mh
#             LEFT JOIN mbc_discharge_port_lines dpl ON dpl.mbc_id = mh.id
#             WHERE
#                 NULLIF(TRIM(dpl.arrival_gull_island), '') IS NOT NULL
#                 AND DATE(NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp)
#                     BETWEEN (%s::date - INTERVAL '1 day') AND %s::date
#             ORDER BY NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp
#         """, (report_date, report_date))

#         mbc_expected_rows = [{
#             "mbc_name": r["mbc_name"] or "",
#             "cargo": r["cargo_name"] or "",
#             "bl_qty": int(r["bl_quantity"] or 0),
#             "load_port": r["load_port"] or "",
#             "eta_mumbai": _parse_flexible(r["arrival_gull_island"], "%d-%m-%Y %H:%M"),
#         } for r in cur.fetchall()]

#         simple_table(
#             "MBC EXPECTED AT MUMBAI",
#             mbc_expected_rows,
#             ["SR.NO.", "MBC Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "ETA @ Mumbai"],
#             ["mbc_name", "cargo", "bl_qty", "load_port", "eta_mumbai"],
#         )

#         # =====================================================
#         # TIDE TABLE
#         # =====================================================

#         cur.execute("""
#             SELECT tide_datetime, tide_meters
#             FROM tide_master
#             WHERE
#                 NULLIF(TRIM(tide_datetime), '') IS NOT NULL
#                 AND DATE(NULLIF(TRIM(tide_datetime), '')::timestamp) = %s
#             ORDER BY NULLIF(TRIM(tide_datetime), '')::timestamp
#         """, (report_date,))

#         tide_rows = cur.fetchall()

#         caption(row_no, 1, 'Tide Table', span=3, font=header_font)
#         row_no += 1
#         header(row_no, 1, 'Type'); header(row_no, 2, 'Time'); header(row_no, 3, 'Mtrs')
#         row_no += 1

#         if tide_rows:
#             heights = [float(r['tide_meters'] or 0) for r in tide_rows]
#             current = 'HW' if len(heights) >= 2 and heights[0] > heights[1] else 'HW'
#             for r in tide_rows:
#                 time_disp = _parse_flexible(r['tide_datetime'], '%H:%M')
#                 data(row_no, 1, current, align=left)
#                 data(row_no, 2, time_disp)
#                 data(row_no, 3, float(r['tide_meters'] or 0))
#                 current = 'LW' if current == 'HW' else 'HW'
#                 row_no += 1
#         else:
#             ws.merge_cells(start_row=row_no, start_column=1, end_row=row_no, end_column=3)
#             caption(row_no, 1, 'No tide data for this date', span=3)
#             row_no += 1
#         row_no += 1

#         # =====================================================
#         # VESSELS COMPLETED FOR THE MONTH
#         # =====================================================

#         cur.execute("""
#             SELECT
#                 lh.vessel_name,
#                 STRING_AGG(DISTINCT TRIM(vcd.cargo_name), ', ' ORDER BY TRIM(vcd.cargo_name)) AS cargo_name,
#                 SUM(COALESCE(vcd.bl_quantity, 0)) AS bl_quantity,
#                 vh.load_port, vh.vcn_doc_num,
#                 MIN(la.discharge_started) AS discharge_commenced,
#                 MAX(la.discharge_commenced) AS discharge_completed,
#                 ROUND(EXTRACT(EPOCH FROM (
#                     MAX(la.discharge_commenced) - MIN(la.discharge_started)
#                 )) / 3600, 2) AS time_taken_hrs
#             FROM ldud_header lh
#             LEFT JOIN vcn_cargo_declaration vcd ON lh.vcn_id = vcd.vcn_id
#             LEFT JOIN vcn_header vh ON vh.id = lh.vcn_id
#             LEFT JOIN ldud_anchorage la ON la.ldud_id = lh.id
#             WHERE
#                 la.discharge_commenced IS NOT NULL
#                 AND DATE(la.discharge_commenced) BETWEEN %s AND %s
#             GROUP BY lh.id, lh.vessel_name, vh.load_port, vh.vcn_doc_num
#             ORDER BY MAX(la.discharge_commenced)
#         """, (month_start, report_date))

#         completed_rows = [{
#             "vessel_name": r["vessel_name"] or "",
#             "cargo": r["cargo_name"] or "",
#             "bl_qty": int(r["bl_quantity"] or 0),
#             "load_port": r["load_port"] or "",
#             "vcn_call_no": r["vcn_doc_num"] or "",
#             "discharge_commenced": fmt_dt(r["discharge_commenced"]),
#             "discharge_completed": fmt_dt(r["discharge_completed"]),
#             "time_taken_hrs": float(r["time_taken_hrs"] or 0),
#         } for r in cur.fetchall() if r["discharge_completed"]]

#         month_label = report_dt.strftime('%B')

#         section(row_no, 1, f'Vessel Completed for The Month {month_label}', span=9)
#         row_no += 1
#         headers = ['SR.NO.', 'M.Vessel Name', 'Cargo ', 'B/L Qty. (MT)', 'Load  Port',
#                    'Discharge Commence', 'Discharge Completed', 'Time Taken (Hrs)']
#         for i, h in enumerate(headers):
#             header(row_no, 1 + i, h)
#         row_no += 1
#         if not completed_rows:
#             ws.merge_cells(start_row=row_no, start_column=1, end_row=row_no, end_column=len(headers))
#             caption(row_no, 1, 'No records for this window', span=len(headers))
#             row_no += 1
#         for idx, r in enumerate(completed_rows, start=1):
#             data(row_no, 1, idx)
#             data(row_no, 2, r['vessel_name'], align=left)
#             data(row_no, 3, r['cargo'], align=left)
#             data(row_no, 4, r['bl_qty'])
#             data(row_no, 5, r['load_port'], align=left)
#             data(row_no, 6, r['discharge_commenced'])
#             data(row_no, 7, r['discharge_completed'])
#             data(row_no, 8, r['time_taken_hrs'])
#             row_no += 1

#         # =====================================================
#         # COLUMN WIDTHS
#         # =====================================================

#         fixed_widths = {
#             'A': 28.33, 'B': 17.44, 'C': 34.66, 'D': 17.55, 'E': 21.0,
#             'F': 22.89, 'G': 19.55, 'H': 26.66, 'I': 22.33,
#         }
#         for letter, w in fixed_widths.items():
#             ws.column_dimensions[letter].width = w
#         for c in range(10, 60):
#             ws.column_dimensions[get_column_letter(c)].width = 20

#         # =====================================================
#         # GENERATE FILE
#         # =====================================================

#         output = io.BytesIO()
#         wb.save(output)
#         output.seek(0)

#         filename = f"Daily_MIS_Report_{report_date}.xlsx"

#         return Response(
#             output.getvalue(),
#             mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
#             headers={'Content-Disposition': f'attachment; filename="{filename}"'}
#         )

#     except Exception as e:
#         import traceback
#         traceback.print_exc()
#         return jsonify({"success": False, "message": str(e)})

#     finally:
#         cur.close()
#         conn.close()

def _build_vessel_discharge_progress_sheet(wb, cur, report_date):
    """
    Build 2nd worksheet: Vessel Discharge Progress Report.
    Matches layout, styling, and logic from the daily progress report reference image.
    """
    import calendar
    from datetime import datetime, date, timedelta
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    report_dt = datetime.strptime(report_date, "%Y-%m-%d")

    # Date range logic:
    # If 1st date of month is selected: report the entire previous month.
    # If day > 1 is selected: report the current month up to the day before report_date.
    if report_dt.day == 1:
        prev_month_last_day = report_dt.replace(day=1) - timedelta(days=1)
        target_year = prev_month_last_day.year
        target_month = prev_month_last_day.month
        month_start_date = date(target_year, target_month, 1)
        _, last_day_num = calendar.monthrange(target_year, target_month)
        month_end_date = date(target_year, target_month, last_day_num)

        eval_start = datetime(target_year, target_month, 1, 8, 0, 0)
        eval_end = datetime(report_dt.year, report_dt.month, report_dt.day, 8, 0, 0)

        prior_month_date = month_start_date - timedelta(days=1)
        prior_month_label = prior_month_date.strftime('%b-%y')

        data_cutoff_date = month_end_date
        top_timestamp = (report_dt - timedelta(days=1)).strftime('%d-%m-%Y 06:00')
    else:
        target_year = report_dt.year
        target_month = report_dt.month
        month_start_date = date(target_year, target_month, 1)
        _, last_day_num = calendar.monthrange(target_year, target_month)
        month_end_date = date(target_year, target_month, last_day_num)

        eval_start = datetime(target_year, target_month, 1, 8, 0, 0)
        eval_end = datetime(report_dt.year, report_dt.month, report_dt.day, 8, 0, 0)

        prior_month_date = month_start_date - timedelta(days=1)
        prior_month_label = prior_month_date.strftime('%b-%y')

        data_cutoff_date = report_dt.date() - timedelta(days=1)
        top_timestamp = report_dt.strftime('%d-%m-%Y 06:00')

    ws2 = wb.create_sheet(title="Discharge Progress")
    ws2.views.sheetView[0].showGridLines = True

    thin_side = Side(style='thin', color='A6A6A6')
    thin_bdr = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_fill = PatternFill('solid', fgColor='D4F4FA')

    font_reg = Font(name='Calibri', size=11, bold=False)
    font_bold = Font(name='Calibri', size=11, bold=True)
    font_banner = Font(name='Calibri', size=14, bold=True)

    align_center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    align_left = Alignment(horizontal='left', vertical='center', wrap_text=True)
    align_right = Alignment(horizontal='right', vertical='center', wrap_text=True)

    # 1. Query vessels active during evaluation window
    vessel_query = """
    SELECT
        lh.id,
        lh.vessel_name,
        vcd.cargo_name,
        vcd.bl_quantity,
        first_anchor.arrived_mfl,
        first_anchor.arrived_mbpt,
        first_anchor.discharge_started,
        last_anchor.discharge_completed
    FROM ldud_header lh
    LEFT JOIN LATERAL (
        SELECT
            STRING_AGG(cargo_name, ' + ' ORDER BY cargo_name) AS cargo_name,
            SUM(bl_qty) AS bl_quantity
        FROM (
            SELECT TRIM(cargo_name) AS cargo_name,
                   SUM(COALESCE(bl_quantity, 0)) AS bl_qty
            FROM vcn_cargo_declaration
            WHERE vcn_id = lh.vcn_id
            GROUP BY TRIM(cargo_name)
        ) cargo
    ) vcd ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            MIN(CASE WHEN anchorage_name ILIKE '%%PLA%%' THEN anchored END) AS arrived_mfl,
            MIN(CASE WHEN anchorage_name NOT ILIKE '%%PLA%%' THEN anchored END) AS arrived_mbpt,
            MIN(discharge_started) AS discharge_started
        FROM ldud_anchorage
        WHERE ldud_id = lh.id
    ) first_anchor ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            CASE
                WHEN EXISTS (
                    SELECT 1 FROM ldud_anchorage x
                    WHERE x.ldud_id = lh.id
                    AND x.discharge_started IS NOT NULL
                    AND x.discharge_commenced IS NULL
                ) THEN NULL
                ELSE MAX(discharge_commenced)
            END AS discharge_completed
        FROM ldud_anchorage
        WHERE ldud_id = lh.id
    ) last_anchor ON TRUE
    WHERE
        first_anchor.discharge_started IS NOT NULL
        AND first_anchor.discharge_started < %s
        AND (
            last_anchor.discharge_completed IS NULL
            OR last_anchor.discharge_completed >= %s
        )
    ORDER BY first_anchor.discharge_started, lh.id
    """
    cur.execute(vessel_query, (eval_end, eval_start))
    vessels = cur.fetchall()
    vessel_ids = [v['id'] for v in vessels]
    num_vessels = len(vessels)

    # 2. Prior month discharged quantities per vessel
    prior_qty_map = {}
    if vessel_ids:
        cur.execute("""
            SELECT ldud_id, COALESCE(SUM(quantity), 0) AS prior_qty
            FROM ldud_vessel_operations
            WHERE ldud_id = ANY(%s) AND DATE(start_time) < %s::date
            GROUP BY ldud_id
        """, (vessel_ids, month_start_date))
        for r in cur.fetchall():
            prior_qty_map[r['ldud_id']] = float(r['prior_qty'] or 0)

    # 3. Daily operations quantities per vessel
    daily_ops_map = {}
    if vessel_ids:
        cur.execute("""
            SELECT
                ldud_id,
                TO_CHAR(DATE(start_time), 'YYYY-MM-DD') AS op_day,
                COALESCE(SUM(quantity), 0) AS daily_qty
            FROM ldud_vessel_operations
            WHERE ldud_id = ANY(%s)
              AND DATE(start_time) >= %s::date
              AND DATE(start_time) <= %s::date
            GROUP BY ldud_id, DATE(start_time)
        """, (vessel_ids, month_start_date, data_cutoff_date))
        for r in cur.fetchall():
            daily_ops_map[(r['ldud_id'], r['op_day'])] = float(r['daily_qty'] or 0)

    # 4. Want of Barge (WOB) delay hours
    wob_map = {}
    if vessel_ids:
        cur.execute("""
            SELECT
                SUBSTRING(TRIM(start_datetime) FROM 1 FOR 10) AS delay_day,
                COALESCE(SUM(total_time_hrs), 0) AS wob_hrs
            FROM ldud_delays
            WHERE delay_name ILIKE '%%Want of Barge%%'
              AND ldud_id = ANY(%s)
              AND SUBSTRING(TRIM(start_datetime) FROM 1 FOR 10) >= %s
              AND SUBSTRING(TRIM(start_datetime) FROM 1 FOR 10) <= %s
            GROUP BY delay_day
        """, (vessel_ids, month_start_date.strftime('%Y-%m-%d'), data_cutoff_date.strftime('%Y-%m-%d')))
        for r in cur.fetchall():
            if r['delay_day']:
                wob_map[r['delay_day']] = float(r['wob_hrs'] or 0)

    wob_col = 3 + num_vessels
    act_col = 4 + num_vessels

    # Row 2: Top Timestamp
    ts_cell = ws2.cell(row=2, column=act_col, value=top_timestamp)
    ts_cell.font = font_bold
    ts_cell.alignment = align_right

    # Row 3: Vessel Name
    c_b3 = ws2.cell(row=3, column=2, value='Vessel Name')
    c_b3.font = font_bold
    c_b3.fill = header_fill
    c_b3.alignment = align_center
    c_b3.border = thin_bdr
    for idx, v in enumerate(vessels):
        c = ws2.cell(row=3, column=3 + idx, value=v['vessel_name'] or '')
        c.font = font_bold
        c.fill = header_fill
        c.alignment = align_center
        c.border = thin_bdr

    # Total Quantity Banner (Merged across WOB and Actual, Rows 3 to 7)
    ws2.merge_cells(start_row=3, start_column=wob_col, end_row=7, end_column=act_col)
    banner_cell = ws2.cell(row=3, column=wob_col, value="Total Quantity\n( in MTs )")
    banner_cell.font = font_banner
    banner_cell.fill = header_fill
    banner_cell.alignment = align_center
    for r in range(3, 8):
        for col_idx in (wob_col, act_col):
            cell = ws2.cell(row=r, column=col_idx)
            cell.fill = header_fill
            cell.border = thin_bdr

    # Row 4: Material
    c_b4 = ws2.cell(row=4, column=2, value='Material')
    c_b4.font = font_bold
    c_b4.alignment = align_left
    c_b4.border = thin_bdr
    for idx, v in enumerate(vessels):
        c = ws2.cell(row=4, column=3 + idx, value=v['cargo_name'] or '')
        c.font = font_reg
        c.alignment = align_center
        c.border = thin_bdr

    # Row 5: Total Qty (MT)
    c_b5 = ws2.cell(row=5, column=2, value='Total Qty (MT)')
    c_b5.font = font_bold
    c_b5.alignment = align_left
    c_b5.border = thin_bdr
    for idx, v in enumerate(vessels):
        bl_val = float(v['bl_quantity']) if v['bl_quantity'] is not None else ''
        c = ws2.cell(row=5, column=3 + idx, value=bl_val)
        c.font = font_bold
        c.alignment = align_center
        c.border = thin_bdr
        if isinstance(bl_val, (int, float)):
            c.number_format = '#,##0'

    # Row 6: Arrived Time
    c_b6 = ws2.cell(row=6, column=2, value='Arrived Time')
    c_b6.font = font_bold
    c_b6.alignment = align_left
    c_b6.border = thin_bdr
    for idx, v in enumerate(vessels):
        arr_dt = v['arrived_mfl'] or v['arrived_mbpt']
        arr_str = arr_dt.strftime('%d-%m-%Y %H:%M') if arr_dt else ''
        c = ws2.cell(row=6, column=3 + idx, value=arr_str)
        c.font = font_reg
        c.alignment = align_center
        c.border = thin_bdr

    # Row 7: Disch Comm
    c_b7 = ws2.cell(row=7, column=2, value='Disch Comm')
    c_b7.font = font_bold
    c_b7.alignment = align_left
    c_b7.border = thin_bdr
    for idx, v in enumerate(vessels):
        comm_dt = v['discharge_started']
        comm_str = comm_dt.strftime('%d-%m-%Y %H:%M') if comm_dt else ''
        c = ws2.cell(row=7, column=3 + idx, value=comm_str)
        c.font = font_reg
        c.alignment = align_center
        c.border = thin_bdr

    # Row 8: Pre-Berthing Delay
    c_b8 = ws2.cell(row=8, column=2, value='Pre-Berthing Delay')
    c_b8.font = font_bold
    c_b8.alignment = align_left
    c_b8.border = thin_bdr
    for idx, v in enumerate(vessels):
        arr_dt = v['arrived_mfl'] or v['arrived_mbpt']
        comm_dt = v['discharge_started']
        p_str = ''
        if arr_dt and comm_dt:
            diff_h = max((comm_dt - arr_dt).total_seconds() / 3600.0, 0)
            p_str = f'{diff_h:.2f} Hrs'
        c = ws2.cell(row=8, column=3 + idx, value=p_str)
        c.font = font_reg
        c.alignment = align_center
        c.border = thin_bdr
    c_wob8 = ws2.cell(row=8, column=wob_col, value='-')
    c_wob8.font = font_reg
    c_wob8.alignment = align_center
    c_wob8.border = thin_bdr
    c_act8 = ws2.cell(row=8, column=act_col, value='0 Hrs')
    c_act8.font = font_bold
    c_act8.alignment = align_center
    c_act8.border = thin_bdr

    # Row 9: Disch Compl.
    c_b9 = ws2.cell(row=9, column=2, value='Disch Compl.')
    c_b9.font = font_bold
    c_b9.alignment = align_left
    c_b9.border = thin_bdr
    for idx, v in enumerate(vessels):
        comp_dt = v['discharge_completed']
        comp_str = ''
        if comp_dt and comp_dt <= eval_end:
            comp_str = comp_dt.strftime('%d-%m-%Y %H:%M')
        c = ws2.cell(row=9, column=3 + idx, value=comp_str)
        c.font = font_reg
        c.alignment = align_center
        c.border = thin_bdr
    c_wob9 = ws2.cell(row=9, column=wob_col, value='WOB')
    c_wob9.font = font_bold
    c_wob9.alignment = align_center
    c_wob9.border = thin_bdr
    c_act9 = ws2.cell(row=9, column=act_col, value='Actual')
    c_act9.font = font_bold
    c_act9.alignment = align_center
    c_act9.border = thin_bdr

    # Row 10: Prior Month
    c_b10 = ws2.cell(row=10, column=2, value=prior_month_label)
    c_b10.font = font_bold
    c_b10.alignment = align_center
    c_b10.border = thin_bdr
    for idx, v in enumerate(vessels):
        p_qty = prior_qty_map.get(v['id'], 0)
        c = ws2.cell(row=10, column=3 + idx, value=p_qty if p_qty > 0 else '')
        c.font = font_reg
        c.alignment = align_right
        c.border = thin_bdr
        if p_qty > 0:
            c.number_format = '#,##0'
    c_wob10 = ws2.cell(row=10, column=wob_col, value='-')
    c_wob10.font = font_reg
    c_wob10.alignment = align_center
    c_wob10.border = thin_bdr
    c_act10 = ws2.cell(row=10, column=act_col, value='')
    c_act10.font = font_reg
    c_act10.alignment = align_center
    c_act10.border = thin_bdr

    # Rows 11 to 10 + last_day_num: Days of Month
    for day_num in range(1, last_day_num + 1):
        row_idx = 10 + day_num
        curr_d = date(target_year, target_month, day_num)
        curr_d_str = curr_d.strftime('%Y-%m-%d')
        day_disp = curr_d.strftime('%d-%b-%y')

        c_d = ws2.cell(row=row_idx, column=2, value=day_disp)
        c_d.font = font_reg
        c_d.alignment = align_center
        c_d.border = thin_bdr

        row_actual_sum = 0.0
        has_vessel_qty = False
        for idx, v in enumerate(vessels):
            c = ws2.cell(row=row_idx, column=3 + idx)
            c.font = font_reg
            c.alignment = align_right
            c.border = thin_bdr
            if curr_d <= data_cutoff_date:
                q = daily_ops_map.get((v['id'], curr_d_str), 0.0)
                if q > 0:
                    c.value = q
                    c.number_format = '#,##0'
                    row_actual_sum += q
                    has_vessel_qty = True
                else:
                    c.value = ''
            else:
                c.value = ''

        # WOB
        wob_val = wob_map.get(curr_d_str, 0.0) if curr_d <= data_cutoff_date else 0.0
        c_w = ws2.cell(row=row_idx, column=wob_col)
        c_w.border = thin_bdr
        if wob_val > 0:
            c_w.value = round(wob_val, 2)
            c_w.font = font_reg
            c_w.alignment = align_center
            c_w.number_format = '0.00'
        else:
            c_w.value = '-'
            c_w.font = font_reg
            c_w.alignment = align_center

        # Actual
        c_a = ws2.cell(row=row_idx, column=act_col)
        c_a.border = thin_bdr
        if has_vessel_qty:
            c_a.value = row_actual_sum
            c_a.font = font_reg
            c_a.alignment = align_right
            c_a.number_format = '#,##0'
        else:
            c_a.value = '-'
            c_a.font = font_reg
            c_a.alignment = align_center

    # Total Row
    tot_row = 11 + last_day_num
    c_tot_label = ws2.cell(row=tot_row, column=2, value='Total')
    c_tot_label.font = font_bold
    c_tot_label.alignment = align_center
    c_tot_label.border = thin_bdr

    for idx, v in enumerate(vessels):
        col_letter = get_column_letter(3 + idx)
        c = ws2.cell(row=tot_row, column=3 + idx)
        c.value = f'=SUM({col_letter}10:{col_letter}{tot_row - 1})'
        c.font = font_bold
        c.alignment = align_right
        c.border = thin_bdr
        c.number_format = '#,##0'

    wob_col_letter = get_column_letter(wob_col)
    c_w_tot = ws2.cell(row=tot_row, column=wob_col)
    c_w_tot.value = f'=SUM({wob_col_letter}11:{wob_col_letter}{tot_row - 1})'
    c_w_tot.font = font_bold
    c_w_tot.alignment = align_center
    c_w_tot.border = thin_bdr
    c_w_tot.number_format = '0.00'

    act_col_letter = get_column_letter(act_col)
    c_a_tot = ws2.cell(row=tot_row, column=act_col)
    c_a_tot.value = f'=SUM({act_col_letter}11:{act_col_letter}{tot_row - 1})'
    c_a_tot.font = font_bold
    c_a_tot.alignment = align_right
    c_a_tot.border = thin_bdr
    c_a_tot.number_format = '#,##0'

    # Column Widths
    ws2.column_dimensions['A'].width = 3
    ws2.column_dimensions['B'].width = 20
    for idx in range(num_vessels):
        ws2.column_dimensions[get_column_letter(3 + idx)].width = 25
    ws2.column_dimensions[wob_col_letter].width = 12
    ws2.column_dimensions[act_col_letter].width = 16


# ============================================================================
# 3RD SHEET: JETTY DISCHARGE REPORT (DAILY PROGRESS REPORT)
# ============================================================================

import calendar

def _load_dynamic_cargo_columns(cur):
    """
    Dynamically loads all cargo records from vessel_cargo and any unmapped active cargos
    from lueu_lines, without hardcoding cargo names or cargo types.
    """
    cur.execute("""
        SELECT 
            id, 
            COALESCE(TRIM(cargo_type), 'Other') as cargo_type, 
            COALESCE(TRIM(cargo_category), 'Other') as cargo_category, 
            TRIM(cargo_name) as cargo_name
        FROM vessel_cargo
        ORDER BY id ASC
    """)
    db_rows = cur.fetchall()

    # Also check if lueu_lines has any active cargo not in vessel_cargo
    cur.execute("""
        SELECT DISTINCT TRIM(cargo_name) AS cargo_name
        FROM lueu_lines
        WHERE cargo_name IS NOT NULL AND TRIM(cargo_name) != ''
          AND (is_deleted IS FALSE OR is_deleted IS NULL)
    """)
    raw_lines = cur.fetchall()
    line_cargos = []
    for r in raw_lines:
        cval = (r.get('cargo_name') or r.get('btrim')) if isinstance(r, dict) else r[0]
        if cval:
            line_cargos.append(str(cval).strip())

    existing_names = {r['cargo_name'].upper() for r in db_rows if r['cargo_name']}
    extra_rows = []
    next_id = 9000
    for lc in line_cargos:
        if lc.upper() not in existing_names:
            extra_rows.append({
                'id': next_id,
                'cargo_type': 'Other',
                'cargo_category': 'Other',
                'cargo_name': lc
            })
            existing_names.add(lc.upper())
            next_id += 1

    all_cargos = [dict(r) for r in db_rows] + extra_rows

    CANONICAL_CATEGORY_ORDER = [
        'Ore Fines',
        'CLO',
        'Pellets',
        'Pyrite',
        'Coking Coal',
        'Coke',
        'Limestone',
        'Dolomite',
        'Pyroxinite',
        'Bentonite_Quartzite',
        'HBI',
        'HMGP',
        'Clinker',
        'Olivine',
        'TMT',
        'Lumps',
        'Harsco Slag',
        'SLAG',
        'MOP & A/Sulphate',
    ]

    def _normalize_category(cat):
        c = str(cat or '').strip()
        if not c or c.lower() == 'other':
            return 'Other'
        if c.upper() in ('OTHER COAL', 'PCI COAL'):
            return 'Coking Coal'
        for can in CANONICAL_CATEGORY_ORDER:
            if c.upper() == can.upper():
                return can
        return c

    for c in all_cargos:
        c['cargo_category'] = _normalize_category(c.get('cargo_category') or c.get('cargo_type'))

    def _cat_sort_key(c):
        cat = c.get('cargo_category') or 'Other'
        c_id = c.get('id') if c.get('id') is not None else 99999
        try:
            cat_idx = CANONICAL_CATEGORY_ORDER.index(cat)
            return (0, cat_idx, c_id)
        except ValueError:
            return (1, cat.upper(), c_id)

    all_cargos.sort(key=_cat_sort_key)

    cargo_columns = []
    alias_map = {}
    for i, c in enumerate(all_cargos):
        col_letter = openpyxl.utils.get_column_letter(2 + i)
        c_name = c['cargo_name']
        c_type = c['cargo_type']
        c_cat = c['cargo_category']
        col_info = {
            'col_index': 2 + i,
            'col_letter': col_letter,
            'id': c['id'],
            'cargo_type': c_type,
            'cargo_category': c_cat,
            'cargo_name': c_name,
            'tuple': (col_letter, c_cat, c_name, c_type)
        }
        cargo_columns.append(col_info)
        alias_map[c_name.upper()] = col_letter

    cargo_groups = []
    current_grp = None
    for col in cargo_columns:
        grp_name = col['cargo_category'] or col['cargo_type'] or 'Other'
        if current_grp and current_grp['name'] == grp_name:
            current_grp['colspan'] += 1
            current_grp['end_col'] = col['col_letter']
            current_grp['end_idx'] = col['col_index']
        else:
            current_grp = {
                'name': grp_name,
                'cargo_type': col['cargo_type'],
                'colspan': 1,
                'start_col': col['col_letter'],
                'end_col': col['col_letter'],
                'start_idx': col['col_index'],
                'end_idx': col['col_index']
            }
            cargo_groups.append(current_grp)

    return cargo_columns, cargo_groups, alias_map


def _get_equipment_short_name(name):
    """Normalize equipment name into clean report short name."""
    import re
    n = str(name or '').strip()
    upper_n = n.upper()
    if 'BARGE UNLOADER 1' in upper_n: return 'BU 1'
    if 'BARGE UNLOADER 2' in upper_n: return 'BU 2'
    if 'BARGE UNLOADER' in upper_n: return upper_n.replace('BARGE UNLOADER', 'BU').strip()
    if 'SENNEBOGEN J1' in upper_n or 'SENNEBOGEN 01' in upper_n or 'SEN @ J-1' in upper_n: return 'Sen @ J-1'
    if 'SENNEBOGEN J5' in upper_n or 'SENNEBOGEN 05' in upper_n or 'SEN @ J-5' in upper_n: return 'Sen @ J-5'
    if '285' in upper_n: return 'Excavator 285'
    m = re.match(r'BUL[-_\s]*0*(\d+)', upper_n)
    if m:
        return f"BUL-{m.group(1)}"
    return n


def _load_dynamic_equipment_list(cur):
    """
    Dynamically loads all active equipment from table equipment (VEM01)
    and lueu_lines.
    """
    cur.execute("SELECT id, TRIM(name) as name FROM equipment WHERE name IS NOT NULL AND TRIM(name) != '' ORDER BY id, name")
    db_rows = cur.fetchall()

    cur.execute("""
        SELECT DISTINCT TRIM(equipment_name) as name
        FROM lueu_lines
        WHERE equipment_name IS NOT NULL AND TRIM(equipment_name) != ''
          AND (is_deleted IS FALSE OR is_deleted IS NULL)
    """)
    line_rows = cur.fetchall()

    existing = set()
    equipments = []
    for r in db_rows:
        raw_name = r['name']
        short_name = _get_equipment_short_name(raw_name)
        if short_name.upper() not in existing:
            existing.add(short_name.upper())
            equipments.append({'raw_name': raw_name, 'short_name': short_name})

    for r in line_rows:
        raw_name = r['name']
        short_name = _get_equipment_short_name(raw_name)
        if short_name.upper() not in existing:
            existing.add(short_name.upper())
            equipments.append({'raw_name': raw_name, 'short_name': short_name})

    CANONICAL_EQUIPMENT_ORDER = [
        'BU 1',
        'BU 2',
        'Sen @ J-1',
        'Sen @ J-5',
        'BUL-1',
        'BUL-2',
        'BUL-3',
        'BUL-4',
        'BUL-5',
        'Excavator 285'
    ]

    def _eq_order(eq):
        s = eq['short_name']
        try:
            return (0, CANONICAL_EQUIPMENT_ORDER.index(s))
        except ValueError:
            return (1, s)

    equipments.sort(key=_eq_order)
    return equipments


def _load_dynamic_delay_columns(cur):
    """
    Dynamically builds delay groups and equipment columns from the database,
    ordered in exact canonical report sequence.
    """
    equipments = _load_dynamic_equipment_list(cur)

    # 1. RMHS System (from conveyor_routes / port systems)
    rmhs_defs = [
        ('BX', 'C-131'),
        ('BY', 'C-131 A'),
        ('BZ', 'C-131 D / C 131 C'),
        ('CA', 'C 131 E'),
        ('CB', 'C 131 F'),
        ('CC', 'Stacker Route'),
        ('CD', 'Jetty Yard Sracker (LS1,LS2,LS3)'),
        ('CE', 'LS 5 /Cement- Plant')
    ]
    rmhs_cols = []
    delay_columns = []
    for k, name in rmhs_defs:
        col_item = (k, 'RMHS System', name)
        rmhs_cols.append(col_item)
        delay_columns.append(col_item)

    # 2. Equipments idle for DTC
    # Order: BUs, BU 1, BU 2, Sen @ J-1, Sen @ J-5, BUL-1, BUL-2, BUL-3, BUL-4, BUL-5
    dtc_cols = [('CF', 'Equipments idle for DTC', 'BUs')]
    delay_columns.append(dtc_cols[0])
    dtc_map = {}
    dtc_std = {
        'BU 1': 'CG', 'BU 2': 'CH',
        'Sen @ J-1': 'CI', 'Sen @ J-5': 'CJ',
        'BUL-1': 'CK', 'BUL-2': 'CL', 'BUL-3': 'CM', 'BUL-4': 'CN', 'BUL-5': 'CO'
    }
    idx_extra = 1
    for eq in equipments:
        s_name = eq['short_name']
        if s_name == 'Excavator 285':
            continue
        k = dtc_std.get(s_name) or f"DTC_X_{idx_extra}"
        if not dtc_std.get(s_name):
            idx_extra += 1
        dtc_map[s_name] = k
        col_item = (k, 'Equipments idle for DTC', s_name)
        dtc_cols.append(col_item)
        delay_columns.append(col_item)

    # 3. No Cargo
    # Order: BUs, BU 1, BU 2, Sen @ J-1, BU-1 + Sen J1, Sen @ J-5 / EX 650, BUL-1, BUL-2, BUL-3, BUL-4, BUL-5
    no_cargo_cols = [('CP', 'No Cargo', 'BUs')]
    delay_columns.append(no_cargo_cols[0])
    no_cargo_std = {
        'BU 1': 'CQ', 'BU 2': 'CR',
        'Sen @ J-1': 'CS',
        'BUL-1': 'CV', 'BUL-2': 'CW', 'BUL-3': 'CX', 'BUL-4': 'CY', 'BUL-5': 'CZ'
    }
    no_cargo_map = {
        'BUs': 'CP',
        'BU 1': 'CQ',
        'BU 2': 'CR',
        'Sen @ J-1': 'CS',
        'BU-1 + Sen J1': 'CT',
        'Sen @ J-5 / EX 650': 'CU',
        'Sen @ J-5': 'CU',
        'Excavator 285': 'CU'
    }

    for s_name in ['BU 1', 'BU 2', 'Sen @ J-1']:
        k = no_cargo_std.get(s_name)
        if k:
            col_item = (k, 'No Cargo', s_name)
            no_cargo_cols.append(col_item)
            delay_columns.append(col_item)

    col_ct = ('CT', 'No Cargo', 'BU-1 + Sen J1')
    col_cu = ('CU', 'No Cargo', 'Sen @ J-5 / EX 650')
    no_cargo_cols.extend([col_ct, col_cu])
    delay_columns.extend([col_ct, col_cu])

    idx_nc_extra = 1
    for eq in equipments:
        s_name = eq['short_name']
        if s_name in ['BU 1', 'BU 2', 'Sen @ J-1', 'Sen @ J-5', 'Excavator 285']:
            continue
        k = no_cargo_std.get(s_name) or f"NC_X_{idx_nc_extra}"
        if not no_cargo_std.get(s_name):
            idx_nc_extra += 1
        no_cargo_map[s_name] = k
        col_item = (k, 'No Cargo', s_name)
        no_cargo_cols.append(col_item)
        delay_columns.append(col_item)

    # 4. Non Availability of Equipments
    # Order: BUs, BU 1, BU 2, Sen @ J-1, Sen @ J-5, BUL-1, BUL-2, BUL-3, BUL-4, BUL-5, Excavator 285, Jetty Conveyors
    non_avail_cols = [('DA', 'Non Availability of Equipments', 'BUs')]
    delay_columns.append(non_avail_cols[0])
    non_avail_std = {
        'BU 1': 'DB', 'BU 2': 'DC',
        'Sen @ J-1': 'DD', 'Sen @ J-5': 'DE',
        'BUL-1': 'DF', 'BUL-2': 'DG', 'BUL-3': 'DH', 'BUL-4': 'DI', 'BUL-5': 'DJ',
        'Excavator 285': 'DK'
    }
    non_avail_map = {
        'BUs': 'DA',
        'Jetty Conveyors': 'DL'
    }
    idx_na_extra = 1
    for eq in equipments:
        s_name = eq['short_name']
        k = non_avail_std.get(s_name) or f"NA_X_{idx_na_extra}"
        if not non_avail_std.get(s_name):
            idx_na_extra += 1
        non_avail_map[s_name] = k
        col_item = (k, 'Non Availability of Equipments', s_name)
        non_avail_cols.append(col_item)
        delay_columns.append(col_item)

    col_dl = ('DL', 'Non Availability of Equipments', 'Jetty Conveyors')
    non_avail_cols.append(col_dl)
    delay_columns.append(col_dl)

    # 5. Idle Equipments
    idle_cols = []
    idle_map = {}
    for s_name, k in [('Sen @ J-1', 'DM'), ('Sen @ J-5', 'DN')]:
        col_item = (k, 'Idle Equipments', s_name)
        idle_cols.append(col_item)
        delay_columns.append(col_item)
        idle_map[s_name] = k

    delay_groups = [
        {'name': 'RMHS System', 'colspan': len(rmhs_cols), 'columns': rmhs_cols},
        {'name': 'Equipments idle for DTC', 'colspan': len(dtc_cols), 'columns': dtc_cols},
        {'name': 'No Cargo', 'colspan': len(no_cargo_cols), 'columns': no_cargo_cols},
        {'name': 'Non Availability of Equipments', 'colspan': len(non_avail_cols), 'columns': non_avail_cols},
        {'name': 'Idle Equipments', 'colspan': len(idle_cols), 'columns': idle_cols},
    ]

    dispatch_maps = {
        'rmhs_cols': rmhs_cols,
        'dtc_cols': dtc_cols,
        'no_cargo_cols': no_cargo_cols,
        'non_avail_cols': non_avail_cols,
        'idle_cols': idle_cols,
        'dtc_map': dtc_map,
        'no_cargo_map': no_cargo_map,
        'non_avail_map': non_avail_map,
        'idle_map': idle_map
    }

    return delay_columns, delay_groups, dispatch_maps


JETTY_YELLOW_COLUMNS = [
    ('DQ', 'Route Hrs'),
    ('DR', 'NO CARGO (Hrs)'),
    ('DS', 'RMHS (Hrs)'),
    ('DT', 'Cement_Plant (Hrs)'),
    ('DU', 'Bad Wx (Hrs)'),
    ('DV', 'Idle Eq of Sen J5 & J1 (Hrs)'),
    ('DW', 'Available Hours'),
    ('DX', 'Cargo Handled by Sen J5,J 1 & Excavator 650 (MT)'),
    ('DY', 'Cargo Handled Excluding J5 & J1 (MT)'),
    ('DZ', 'Total Cargo Handled'),
    ('EA', 'Net Discharge Rate / Day (MT)'),
    ('EB', 'Remarks'),
]

def _norm_equipment_name(eq_name):
    e = str(eq_name or '').strip().upper()
    if 'BARGE UNLOADER 1' in e or e == 'BU 1': return 'BU 1'
    if 'BARGE UNLOADER 2' in e or e == 'BU 2': return 'BU 2'
    if 'BUL-01' in e or 'BUL 01' in e or e == 'BUL-1': return 'BUL-1'
    if 'BUL-02' in e or 'BUL 02' in e or e == 'BUL-2': return 'BUL-2'
    if 'BUL-03' in e or 'BUL 03' in e or e == 'BUL-3': return 'BUL-3'
    if 'BUL-04' in e or 'BUL 04' in e or e == 'BUL-4': return 'BUL-4'
    if 'BUL-05' in e or 'BUL 05' in e or e == 'BUL-5': return 'BUL-5'
    if 'SENNEBOGEN 01' in e or 'SENNEBOGEN J1' in e or 'SEN @ J-1' in e: return 'Sen @ J-1'
    if 'SENNEBOGEN 05' in e or 'SENNEBOGEN J5' in e or 'SEN @ J-5' in e: return 'Sen @ J-5'
    if '285' in e or 'EXAVATOR' in e or 'EXCAVATOR' in e: return 'Excavator 285'
    return e

def _parse_time_diff_minutes(from_t, to_t):
    if not from_t or not to_t:
        return None
    try:
        f_str = str(from_t).strip()
        t_str = str(to_t).strip()
        if ' ' in f_str: f_str = f_str.split(' ')[1]
        if ' ' in t_str: t_str = t_str.split(' ')[1]
        fp = f_str.split(':')
        tp = t_str.split(':')
        f_min = int(fp[0]) * 60 + int(fp[1])
        t_min = int(tp[0]) * 60 + int(tp[1])
        if t_min <= f_min:
            t_min += 1440
        return t_min - f_min
    except Exception:
        return None

def _format_minutes_to_hms(mins):
    if mins is None or mins == 0:
        return '0:00:00'
    total_sec = int(round(mins * 60))
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    return f"{h}:{m:02d}:{s:02d}"

def _classify_delay(delay_name, eq_norm, system_name, dispatch_maps=None):
    dn = str(delay_name or '').strip().upper()
    sn = str(system_name or '').strip().upper()
    if dispatch_maps is None:
        dispatch_maps = {}
    dtc_map = dispatch_maps.get('dtc_map', {})
    no_cargo_map = dispatch_maps.get('no_cargo_map', {})
    non_avail_map = dispatch_maps.get('non_avail_map', {})
    idle_map = dispatch_maps.get('idle_map', {})

    if 'BAD WEATHER' in dn or 'WEATHER' in dn or 'RAIN' in dn:
        return ('BAD_WX', None)

    # 1. RMHS System
    if 'C-131 A' in dn or 'C 131 A' in dn or 'C-131 A' in sn:
        return ('RMHS', 'BY')
    elif 'C-131 C' in dn or 'C-131 D' in dn or 'C 131 C' in dn or 'C 131 D' in dn or 'C-131 C' in sn or 'C-131 D' in sn:
        return ('RMHS', 'BZ')
    elif 'C-131 E' in dn or 'C 131 E' in dn or 'C-131 E' in sn:
        return ('RMHS', 'CA')
    elif 'C-131 F' in dn or 'C 131 F' in dn or 'C-131 F' in sn:
        return ('RMHS', 'CB')
    elif 'C-131' in dn or 'C 131' in dn or 'C-131' in sn:
        return ('RMHS', 'BX')
    elif 'STACKER ROUTE' in dn or 'COAL STACKER' in dn:
        return ('RMHS', 'CC')
    elif any(x in dn for x in ['LS-1', 'LS-2', 'LS-3', 'LS 1', 'LS 2', 'LS 3']):
        return ('RMHS', 'CD')
    elif 'LS-5' in dn or 'LS 5' in dn or 'CEMENT' in dn:
        return ('RMHS', 'CE')

    # 2. Equipments idle for DTC (Different types of Cargo)
    if 'DIFFERENT TYPE' in dn or 'DIFFERENT CARGO' in dn or 'DTC' in dn or 'IDLE FOR DTC' in dn or 'IDLE DUE TO DTC' in dn:
        col_key = dtc_map.get(eq_norm, 'CF')
        return ('IDLE_DTC', col_key)

    # 3. No Cargo
    if 'NO CARGO' in dn or 'WANT OF CARGO' in dn or 'WAITING FOR CARGO' in dn:
        col_key = no_cargo_map.get(eq_norm, 'CP')
        return ('NO_CARGO', col_key)

    # 4. Non Availability of Equipments
    is_non_avail = (
        any(x in dn for x in ['BREAKDOWN', 'SHUTDOWN', 'MAINTENANCE', 'POWER FAILURE', 'JAMMING', 'FEEDER'])
        or (dn == 'IDLE' and eq_norm == 'Excavator 285')
        or (dn == 'NO OPERATOR' and eq_norm == 'Excavator 285')
    )
    if is_non_avail:
        is_jetty_conveyor = (
            any(sn.startswith(p) for p in ['DR', 'SC', 'C-103', 'DR-', 'SC-'])
            or any(x in sn for x in ['CONVEYOR', 'BELT', 'CHUTE', 'FEEDER', 'ROUTE'])
            or any(x in dn for x in ['CONVEYOR', 'BELT', 'CHUTE', 'FEEDER', 'TRACK CLEANING', 'JAMMING'])
        )
        if is_jetty_conveyor:
            return ('NON_AVAIL', 'DL')
        col_key = non_avail_map.get(eq_norm, 'DA')
        return ('NON_AVAIL', col_key)

    # 5. Idle Equipments
    if 'IDLE EQUIPMENT' in dn or 'IDLE EQUIPMENTS' in dn:
        if eq_norm in idle_map:
            return ('IDLE_EQ', idle_map[eq_norm])
        return ('IDLE_EQ', 'DM')

    return ('OTHER', None)


def _get_jetty_discharge_data(cur, report_date):
    """Fetch day-wise discharge, grades, delays, and yellow table calculations
    for the reporting month, dynamically deriving cargo and equipment/delay columns.
    """
    report_dt = datetime.strptime(report_date, "%Y-%m-%d")

    if report_dt.day == 1:
        prev_month_last_day = report_dt.replace(day=1) - timedelta(days=1)
        target_year = prev_month_last_day.year
        target_month = prev_month_last_day.month
        month_start_date = date(target_year, target_month, 1)
        _, last_day_num = calendar.monthrange(target_year, target_month)
        month_end_date = date(target_year, target_month, last_day_num)
        data_cutoff_date = month_end_date
    else:
        target_year = report_dt.year
        target_month = report_dt.month
        month_start_date = date(target_year, target_month, 1)
        _, last_day_num = calendar.monthrange(target_year, target_month)
        month_end_date = date(target_year, target_month, last_day_num)
        data_cutoff_date = report_dt.date() - timedelta(days=1)

    month_name = calendar.month_name[target_month]
    month_label = f"{month_name} :-{target_year}"

    # Load cargo columns dynamically from vessel_cargo
    cargo_columns, cargo_groups, cargo_alias_map = _load_dynamic_cargo_columns(cur)

    # Load equipment and delay columns dynamically from equipment & lueu_lines
    delay_columns, delay_groups, dispatch_maps = _load_dynamic_delay_columns(cur)
    no_cargo_cols = dispatch_maps.get('no_cargo_cols', [])
    idle_cols = dispatch_maps.get('idle_cols', [])

    # Fetch day-wise cargo quantities
    cur.execute("""
        SELECT 
            entry_date,
            TRIM(cargo_name) AS cargo_name,
            SUM(COALESCE(quantity, 0)) AS total_qty
        FROM lueu_lines
        WHERE entry_date >= %s AND entry_date <= %s
          AND is_deleted IS NOT TRUE
          AND cargo_name IS NOT NULL AND TRIM(cargo_name) != ''
        GROUP BY entry_date, TRIM(cargo_name)
    """, [month_start_date.strftime('%Y-%m-%d'), data_cutoff_date.strftime('%Y-%m-%d')])
    cargo_rows = cur.fetchall()

    # Fetch Sennebogen & Excavator quantities (for DX)
    cur.execute("""
        SELECT 
            entry_date,
            SUM(COALESCE(quantity, 0)) AS sen_qty
        FROM lueu_lines
        WHERE entry_date >= %s AND entry_date <= %s
          AND is_deleted IS NOT TRUE
          AND (
              UPPER(equipment_name) LIKE '%%SENNEBOGEN%%'
              OR UPPER(equipment_name) LIKE '%%SEN @ J%%'
              OR UPPER(equipment_name) LIKE '%%EXAVATOR%%'
              OR UPPER(equipment_name) LIKE '%%EXCAVATOR%%'
              OR UPPER(equipment_name) LIKE '%%285%%'
          )
        GROUP BY entry_date
    """, [month_start_date.strftime('%Y-%m-%d'), data_cutoff_date.strftime('%Y-%m-%d')])
    sen_rows = {str(r['entry_date'])[:10]: float(r.get('sen_qty') or 0) for r in cur.fetchall()}

    # Fetch delay rows
    cur.execute("""
        SELECT 
            entry_date,
            equipment_name,
            system_name,
            delay_name,
            from_time,
            to_time
        FROM lueu_lines
        WHERE entry_date >= %s AND entry_date <= %s
          AND is_deleted IS NOT TRUE
          AND delay_name IS NOT NULL AND TRIM(delay_name) != ''
          AND delay_name NOT IN ('Unloading', 'Dumper Loading')
    """, [month_start_date.strftime('%Y-%m-%d'), data_cutoff_date.strftime('%Y-%m-%d')])
    delay_rows = cur.fetchall()

    daily_cargos = {}
    daily_distinct_grades = {}
    for r in cargo_rows:
        entry_d = r['entry_date']
        cname = r['cargo_name']
        qty = r['total_qty']
        d_str = str(entry_d)[:10]
        q = float(qty or 0)
        cname_clean = str(cname).strip().upper()
        col_let = cargo_alias_map.get(cname_clean)
        if not col_let:
            for a_name, l_code in cargo_alias_map.items():
                if a_name in cname_clean or cname_clean in a_name:
                    col_let = l_code
                    break
        if not col_let and cargo_columns:
            col_let = cargo_columns[0]['col_letter']
        if col_let:
            daily_cargos.setdefault(d_str, {})
            daily_cargos[d_str][col_let] = daily_cargos[d_str].get(col_let, 0.0) + q
            if q > 0:
                daily_distinct_grades.setdefault(d_str, set()).add(cname_clean)

    daily_delays = {}
    daily_bad_wx = {}
    for r in delay_rows:
        entry_d = r['entry_date']
        eq = r['equipment_name']
        sn = r['system_name']
        dn = r['delay_name']
        ft = r['from_time']
        tt = r['to_time']
        d_str = str(entry_d)[:10]
        mins = _parse_time_diff_minutes(ft, tt)
        if mins is None:
            continue
        eq_n = _get_equipment_short_name(eq)
        cat, col_let = _classify_delay(dn, eq_n, sn, dispatch_maps)
        if cat == 'BAD_WX':
            daily_bad_wx[d_str] = daily_bad_wx.get(d_str, 0.0) + mins
        elif col_let:
            daily_delays.setdefault(d_str, {})
            daily_delays[d_str][col_let] = daily_delays[d_str].get(col_let, 0.0) + mins

    days_data = []
    active_days_count = 0
    total_cargo_sum = 0.0

    nc_keys = [c[0] for c in no_cargo_cols]
    idle_keys = [c[0] for c in idle_cols]

    for day_num in range(1, last_day_num + 1):
        cur_d = date(target_year, target_month, day_num)
        d_str = cur_d.strftime('%Y-%m-%d')
        d_label = cur_d.strftime('%d-%b-%y')
        is_active = (cur_d <= data_cutoff_date)

        day_obj = {
            'day': day_num,
            'date': d_str,
            'date_label': d_label,
            'is_active': is_active,
            'cargos': {},
            'delays': {},
            'delays_hms': {},
            'grade_count': 0,
            'grand_total': 0.0,
            'yellow': {}
        }

        if is_active:
            active_days_count += 1
            c_dict = daily_cargos.get(d_str, {})
            day_total = sum(c_dict.values())
            day_obj['cargos'] = c_dict
            day_obj['grade_count'] = len([col_k for col_k, col_v in c_dict.items() if col_v > 0])
            day_obj['grand_total'] = round(day_total, 2)
            total_cargo_sum += day_total

            d_dict = daily_delays.get(d_str, {})
            d_hms = {k: _format_minutes_to_hms(v) for k, v in d_dict.items()}
            day_obj['delays'] = d_dict
            day_obj['delays_hms'] = d_hms

            dq = 168.0

            # DR: NO CARGO (Hrs)
            cq_m = d_dict.get('CQ', 0.0)
            cr_m = d_dict.get('CR', 0.0)
            dr_other = sum(d_dict.get(k, 0.0) for k in nc_keys if k not in ('CQ', 'CR'))
            dr_mins = dr_other + (cq_m + cr_m) / 2.0
            dr = dr_mins / 60.0

            # DS: RMHS (Hrs)
            bx_m = d_dict.get('BX', 0.0)
            by_m = d_dict.get('BY', 0.0)
            bz_m = d_dict.get('BZ', 0.0)
            ca_m = d_dict.get('CA', 0.0)
            cb_m = d_dict.get('CB', 0.0)
            cc_m = d_dict.get('CC', 0.0)
            ds_mins = bx_m + by_m + bz_m + ca_m + cb_m + cc_m
            ds = ds_mins / 60.0

            # DT: Cement_Plant (Hrs)
            ce_m = d_dict.get('CE', 0.0)
            dt = ce_m / 60.0

            # DU: Bad Wx (Hrs)
            du = daily_bad_wx.get(d_str, 0.0) / 60.0

            # DV: Idle Eq of Sen J5 & J1
            dv_mins = sum(d_dict.get(k, 0.0) for k in idle_keys)
            dv = dv_mins / 60.0

            # DW: Available Hours = DQ - DR - DS - DU - DT
            dw = round(max(0.0, dq - dr - ds - du - dt), 2)

            # DX: Cargo Handled by Sen J5, J1 & Excavator 650
            dx = sen_rows.get(d_str, 0.0)

            # DY: Cargo Handled Excluding J5 & J1 = BW - DX
            dy = day_total - dx

            # DZ: Total Cargo Handled = BW
            dz = day_total

            # EA: Net Discharge Rate / Day = (DZ / DW) * DQ
            ea = ((dz / dw) * dq) if dw > 0 else 0.0

            day_obj['yellow'] = {
                'DQ': dq,
                'DR': round(dr, 2),
                'DS': round(ds, 2),
                'DT': round(dt, 2),
                'DU': round(du, 2),
                'DV': round(dv, 2),
                'DW': round(dw, 2),
                'DX': round(dx, 2),
                'DY': round(dy, 2),
                'DZ': round(dz, 2),
                'EA': round(ea, 2),
                'EB': '',
                'route_hrs': dq,
                'no_cargo_hrs': round(dr, 2),
                'rmhs_hrs': round(ds, 2),
                'cement_plant_hrs': round(dt, 2),
                'bad_wx_hrs': round(du, 2),
                'idle_sen_hrs': round(dv, 2),
                'avail_hrs': round(dw, 2),
                'sen_qty': round(dx, 2),
                'excl_sen_qty': round(dy, 2),
                'total_handled': round(dz, 2),
                'net_rate': round(ea, 2),
                'remarks': ''
            }

        days_data.append(day_obj)

    totals = {
        'cargos': {},
        'delays_minutes': {},
        'delays_hms': {},
        'grand_total': round(total_cargo_sum, 2),
        'yellow': {
            'DQ': sum(d['yellow'].get('DQ', 0.0) for d in days_data if d['is_active']),
            'DR': round(sum(d['yellow'].get('DR', 0.0) for d in days_data if d['is_active']), 2),
            'DS': round(sum(d['yellow'].get('DS', 0.0) for d in days_data if d['is_active']), 2),
            'DT': round(sum(d['yellow'].get('DT', 0.0) for d in days_data if d['is_active']), 2),
            'DU': round(sum(d['yellow'].get('DU', 0.0) for d in days_data if d['is_active']), 2),
            'DV': round(sum(d['yellow'].get('DV', 0.0) for d in days_data if d['is_active']), 2),
            'DW': round(sum(d['yellow'].get('DW', 0.0) for d in days_data if d['is_active']), 2),
            'DX': round(sum(d['yellow'].get('DX', 0.0) for d in days_data if d['is_active']), 2),
            'DY': round(sum(d['yellow'].get('DY', 0.0) for d in days_data if d['is_active']), 2),
            'DZ': round(sum(d['yellow'].get('DZ', 0.0) for d in days_data if d['is_active']), 2),
            'EA': 0.0,
            'EB': '',
            'route_hrs': sum(d['yellow'].get('DQ', 0.0) for d in days_data if d['is_active']),
            'no_cargo_hrs': round(sum(d['yellow'].get('DR', 0.0) for d in days_data if d['is_active']), 2),
            'rmhs_hrs': round(sum(d['yellow'].get('DS', 0.0) for d in days_data if d['is_active']), 2),
            'cement_plant_hrs': round(sum(d['yellow'].get('DT', 0.0) for d in days_data if d['is_active']), 2),
            'bad_wx_hrs': round(sum(d['yellow'].get('DU', 0.0) for d in days_data if d['is_active']), 2),
            'idle_sen_hrs': round(sum(d['yellow'].get('DV', 0.0) for d in days_data if d['is_active']), 2),
            'avail_hrs': round(sum(d['yellow'].get('DW', 0.0) for d in days_data if d['is_active']), 2),
            'sen_qty': round(sum(d['yellow'].get('DX', 0.0) for d in days_data if d['is_active']), 2),
            'excl_sen_qty': round(sum(d['yellow'].get('DY', 0.0) for d in days_data if d['is_active']), 2),
            'total_handled': round(sum(d['yellow'].get('DZ', 0.0) for d in days_data if d['is_active']), 2),
            'net_rate': 0.0,
            'remarks': ''
        }
    }

    for col in cargo_columns:
        col_letter = col['col_letter']
        col_sum = sum(d['cargos'].get(col_letter, 0.0) for d in days_data if d['is_active'])
        totals['cargos'][col_letter] = round(col_sum, 2)

    for col_key, grp, name in delay_columns:
        mins_sum = sum(d['delays'].get(col_key, 0.0) for d in days_data if d['is_active'])
        totals['delays_minutes'][col_key] = mins_sum
        totals['delays_hms'][col_key] = _format_minutes_to_hms(mins_sum)

    active_ea = [d['yellow']['EA'] for d in days_data if d['is_active'] and d['yellow'].get('EA', 0) > 0]
    ea_avg = round(sum(active_ea) / len(active_ea), 2) if active_ea else 0.0
    totals['yellow']['EA'] = ea_avg
    totals['yellow']['net_rate'] = ea_avg

    daily_avg_cargo = (total_cargo_sum / active_days_count) if active_days_count > 0 else 0.0

    group_delays_hms = {}
    for grp in delay_groups:
        g_mins = sum(totals['delays_minutes'].get(c[0], 0.0) for c in grp['columns'])
        group_delays_hms[grp['name']] = _format_minutes_to_hms(g_mins)

    averages = {
        'daily_avg_cargo': round(daily_avg_cargo, 2),
        'group_delays_hms': group_delays_hms,
        'rmhs_total_hms': group_delays_hms.get('RMHS System', '0:00:00'),
        'dtc_total_hms': group_delays_hms.get('Equipments idle for DTC', '0:00:00'),
        'no_cargo_total_hms': group_delays_hms.get('No Cargo', '0:00:00'),
        'non_avail_total_hms': group_delays_hms.get('Non Availability of Equipments', '0:00:00'),
        'idle_total_hms': group_delays_hms.get('Idle Equipments', '0:00:00'),
    }

    # Category Summary Table - Dynamically grouped by vessel_cargo.cargo_type
    type_map = {}
    for c in cargo_columns:
        ctype = c['cargo_type'] or 'Other'
        if ctype not in type_map:
            type_map[ctype] = []
        type_map[ctype].append(c['col_letter'])

    categories = []
    for ctype, cols in type_map.items():
        c_sum = sum(totals['cargos'].get(col, 0.0) for col in cols)
        categories.append({
            'name': ctype,
            'cargo_type': ctype,
            'mt': round(c_sum, 2),
            'pct': round((c_sum / total_cargo_sum * 100.0), 2) if total_cargo_sum > 0 else 0.0,
            'cols': cols
        })

    categories.append({
        'name': 'TOTAL',
        'cargo_type': 'TOTAL',
        'mt': round(total_cargo_sum, 2),
        'pct': 100.0,
        'cols': []
    })

    return {
        'month_label': month_label,
        'target_year': target_year,
        'target_month': target_month,
        'last_day_num': last_day_num,
        'data_cutoff_date': data_cutoff_date.strftime('%Y-%m-%d'),
        'cargo_columns': [(c['col_letter'], c['cargo_category'], c['cargo_name'], c['cargo_type']) for c in cargo_columns],
        'cargo_groups': cargo_groups,
        'delay_columns': delay_columns,
        'delay_groups': delay_groups,
        'yellow_columns': JETTY_YELLOW_COLUMNS,
        'days': days_data,
        'totals': totals,
        'averages': averages,
        'categories': categories
    }


def _build_jetty_discharge_report_sheet(wb, cur, report_date):
    """Build Sheet 3: Jetty Discharge Report with exact formatting, formulas,
    totals, and layout matching Sheet 3 of the reference Excel, dynamically
    deriving cargo columns and equipment/delay columns.
    """
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    import openpyxl.utils

    data = _get_jetty_discharge_data(cur, report_date)
    ws = wb.create_sheet(title="Jetty Disch ")
    ws.views.sheetView[0].showGridLines = True

    font_title = Font(name='Calibri', size=14, bold=True)
    font_bold = Font(name='Calibri', size=10, bold=True)
    font_bold_red = Font(name='Calibri', size=10, bold=True, color='FF0000')
    font_regular = Font(name='Calibri', size=9, bold=False)

    cyan_fill = PatternFill('solid', fgColor='D0F0F8')
    yellow_fill = PatternFill('solid', fgColor='FFFF00')
    total_fill = PatternFill('solid', fgColor='E9EEF5')

    thin_border = Border(
        left=Side(style='thin', color='B0B0B0'),
        right=Side(style='thin', color='B0B0B0'),
        top=Side(style='thin', color='B0B0B0'),
        bottom=Side(style='thin', color='B0B0B0')
    )

    align_center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    align_right = Alignment(horizontal='right', vertical='center')
    align_left = Alignment(horizontal='left', vertical='center')

    cargo_columns = data['cargo_columns']
    cargo_groups = data.get('cargo_groups', [])
    delay_columns = data['delay_columns']
    delay_groups = data.get('delay_groups', [])
    yellow_columns = data['yellow_columns']
    num_cargos = len(cargo_columns)

    first_cargo_col = cargo_columns[0][0]
    last_cargo_col = cargo_columns[-1][0]
    col_grades_idx = 2 + num_cargos
    col_grades_let = openpyxl.utils.get_column_letter(col_grades_idx)
    col_gt_idx = col_grades_idx + 1
    col_gt_let = openpyxl.utils.get_column_letter(col_gt_idx)

    delay_start_idx = col_gt_idx + 1
    yellow_start_idx = delay_start_idx + len(delay_columns)
    total_sheet_cols = yellow_start_idx + len(yellow_columns) - 1

    # Row 3: Title blocks
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=col_gt_idx)
    c_title = ws.cell(3, 1, f"Jetty Discharge For {data['month_label']}")
    c_title.font = font_title
    c_title.alignment = align_center
    c_title.fill = cyan_fill
    for ci in range(1, col_gt_idx + 1):
        ws.cell(3, ci).fill = cyan_fill
        ws.cell(3, ci).border = thin_border

    # Yellow Table Header Row 3 & 4
    yellow_excel_cols = {}
    for idx, (y_key, y_name) in enumerate(yellow_columns):
        c_idx = yellow_start_idx + idx
        y_let = openpyxl.utils.get_column_letter(c_idx)
        yellow_excel_cols[y_key] = y_let
        ws.merge_cells(start_row=3, start_column=c_idx, end_row=4, end_column=c_idx)
        cell = ws.cell(3, c_idx, y_name)
        cell.font = font_bold
        cell.alignment = align_center
        cell.fill = yellow_fill
        cell.border = thin_border
        c4 = ws.cell(4, c_idx)
        c4.fill = yellow_fill
        c4.border = thin_border

    # Delay Groups Header in Row 3 & 4 (Dynamic from delay_groups)
    cur_d_idx = delay_start_idx
    delay_excel_cols = {}
    for grp in delay_groups:
        s_c = cur_d_idx
        e_c = cur_d_idx + grp['colspan'] - 1
        if s_c < e_c:
            ws.merge_cells(start_row=3, start_column=s_c, end_row=4, end_column=e_c)
        c = ws.cell(3, s_c, grp['name'])
        c.font = font_bold
        c.alignment = align_center
        c.fill = cyan_fill
        for r in (3, 4):
            for ci in range(s_c, e_c + 1):
                ws.cell(r, ci).fill = cyan_fill
                ws.cell(r, ci).border = thin_border
        for col in grp['columns']:
            c_idx = cur_d_idx
            d_key = col[0]
            d_let = openpyxl.utils.get_column_letter(c_idx)
            delay_excel_cols[d_key] = d_let
            c_cell = ws.cell(5, c_idx, col[2])
            c_cell.font = font_bold
            c_cell.alignment = align_center
            c_cell.fill = cyan_fill
            c_cell.border = thin_border
            cur_d_idx += 1

    # Row 4 & 5: Date header
    ws.merge_cells('A4:A5')
    c_date = ws['A4']
    c_date.value = "Date"
    c_date.font = font_bold
    c_date.alignment = align_center
    c_date.fill = cyan_fill
    ws['A4'].border = thin_border
    ws['A5'].border = thin_border
    ws['A5'].fill = cyan_fill

    # Cargo Group Headers (Row 4) and Cargo Names (Row 5)
    for grp in cargo_groups:
        s_c = grp['start_idx']
        e_c = grp['end_idx']
        if s_c < e_c:
            ws.merge_cells(start_row=4, start_column=s_c, end_row=4, end_column=e_c)
        c = ws.cell(4, s_c, grp['name'])
        c.font = font_bold
        c.alignment = align_center
        c.fill = cyan_fill
        for ci in range(s_c, e_c + 1):
            ws.cell(4, ci).fill = cyan_fill
            ws.cell(4, ci).border = thin_border

    for col in cargo_columns:
        c_idx = openpyxl.utils.column_index_from_string(col[0])
        c = ws.cell(5, c_idx, col[2])
        c.font = font_bold
        c.alignment = align_center
        c.fill = cyan_fill
        c.border = thin_border

    # No. of Grades and GRAND TOTAL
    ws.merge_cells(start_row=4, start_column=col_grades_idx, end_row=5, end_column=col_grades_idx)
    c = ws.cell(4, col_grades_idx, "No. of Grades of Cargo")
    c.font = font_bold
    c.alignment = align_center
    c.fill = cyan_fill
    ws.cell(5, col_grades_idx).fill = cyan_fill
    ws.cell(4, col_grades_idx).border = thin_border
    ws.cell(5, col_grades_idx).border = thin_border

    ws.merge_cells(start_row=4, start_column=col_gt_idx, end_row=5, end_column=col_gt_idx)
    c = ws.cell(4, col_gt_idx, "GRAND TOTAL (MT)")
    c.font = font_bold_red
    c.alignment = align_center
    c.fill = cyan_fill
    ws.cell(5, col_gt_idx).fill = cyan_fill
    ws.cell(4, col_gt_idx).border = thin_border
    ws.cell(5, col_gt_idx).border = thin_border

    start_row = 6
    last_row = start_row + data['last_day_num'] - 1

    no_cargo_cols = next((g['columns'] for g in delay_groups if g['name'] == 'No Cargo'), [])
    idle_cols = next((g['columns'] for g in delay_groups if g['name'] == 'Idle Equipments'), [])

    for idx, day_obj in enumerate(data['days']):
        r = start_row + idx
        ws.cell(r, 1, day_obj['date_label']).alignment = align_center
        ws.cell(r, 1).border = thin_border
        ws.cell(r, 1).font = font_regular

        if not day_obj['is_active']:
            for c in range(2, total_sheet_cols + 1):
                cell = ws.cell(r, c)
                cell.border = thin_border
            continue

        for col in cargo_columns:
            col_letter = col[0]
            col_idx = openpyxl.utils.column_index_from_string(col_letter)
            val = day_obj['cargos'].get(col_letter)
            cell = ws.cell(r, col_idx)
            cell.border = thin_border
            cell.font = font_regular
            cell.alignment = align_right
            if val is not None and val > 0:
                cell.value = round(val, 2)
                cell.number_format = '#,##0' if val.is_integer() else '#,##0.00'

        bv_cell = ws.cell(r, col_grades_idx)
        bv_cell.value = f"=COUNT({first_cargo_col}{r}:{last_cargo_col}{r})"
        bv_cell.font = font_bold
        bv_cell.alignment = align_center
        bv_cell.border = thin_border

        bw_cell = ws.cell(r, col_gt_idx)
        bw_cell.value = f'=IF((SUM({first_cargo_col}{r}:{last_cargo_col}{r}))=0,"",(SUM({first_cargo_col}{r}:{last_cargo_col}{r})))'
        bw_cell.font = font_bold_red
        bw_cell.alignment = align_right
        bw_cell.number_format = '#,##0.00'
        bw_cell.border = thin_border

        for d_key, grp, name in delay_columns:
            col_let = delay_excel_cols[d_key]
            col_idx = openpyxl.utils.column_index_from_string(col_let)
            mins = day_obj['delays'].get(d_key)
            cell = ws.cell(r, col_idx)
            cell.border = thin_border
            cell.font = font_regular
            cell.alignment = align_center
            if mins is not None and mins > 0:
                cell.value = round(mins / 1440.0, 6)
                cell.number_format = '[h]:mm;@'

        # Yellow columns formulas
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DQ']), 168).number_format = '0'

        # DR: No Cargo
        nc_terms = []
        if 'CP' in delay_excel_cols: nc_terms.append(f"{delay_excel_cols['CP']}{r}")
        if 'CQ' in delay_excel_cols and 'CR' in delay_excel_cols:
            nc_terms.append(f"({delay_excel_cols['CQ']}{r}+{delay_excel_cols['CR']}{r})/2")
        elif 'CQ' in delay_excel_cols:
            nc_terms.append(f"{delay_excel_cols['CQ']}{r}")
        elif 'CR' in delay_excel_cols:
            nc_terms.append(f"{delay_excel_cols['CR']}{r}")

        for col in no_cargo_cols:
            k = col[0]
            if k not in ('CP', 'CQ', 'CR') and k in delay_excel_cols:
                nc_terms.append(f"{delay_excel_cols[k]}{r}")

        dr_formula = f"=({'+'.join(nc_terms)})*24" if nc_terms else "0.00"
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DR']), dr_formula).number_format = '0.00'

        # DS: RMHS
        ds_formula = f'=({delay_excel_cols["BY"]}{r}+{delay_excel_cols["BX"]}{r}+{delay_excel_cols["BZ"]}{r}+{delay_excel_cols["CA"]}{r}+{delay_excel_cols["CC"]}{r}+{delay_excel_cols["CB"]}{r})*24'
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DS']), ds_formula).number_format = '0.00'

        # DT: Cement
        dt_formula = f'=({delay_excel_cols["CE"]}{r})*24'
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DT']), dt_formula).number_format = '0.00'

        # DU: Bad Wx
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DU']), day_obj['yellow'].get('DU', 0.0)).number_format = '0.00'

        # DV: Idle Sen
        dv_terms = [f"{delay_excel_cols[c[0]]}{r}" for c in idle_cols if c[0] in delay_excel_cols]
        dv_formula = f"=({'+'.join(dv_terms)})*24" if dv_terms else "0.00"
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DV']), dv_formula).number_format = '0.00'

        # DW: Available Hours
        y_DQ = yellow_excel_cols['DQ']
        y_DR = yellow_excel_cols['DR']
        y_DS = yellow_excel_cols['DS']
        y_DU = yellow_excel_cols['DU']
        y_DT = yellow_excel_cols['DT']
        dw_formula = f'={y_DQ}{r}-{y_DR}{r}-{y_DS}{r}-{y_DU}{r}-{y_DT}{r}'
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DW']), dw_formula).number_format = '0.00'

        # DX: Sennebogen MT
        dx_val = day_obj['yellow'].get('DX', 0.0)
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DX']), dx_val if dx_val > 0 else 0).number_format = '#,##0'

        # DY: Cargo Excl J5 & J1
        y_DX = yellow_excel_cols['DX']
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DY']), f'={col_gt_let}{r}-{y_DX}{r}').number_format = '#,##0'

        # DZ: Total Cargo Handled
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['DZ']), f'={col_gt_let}{r}').number_format = '#,##0'

        # EA: Net Discharge Rate / Day
        y_DZ = yellow_excel_cols['DZ']
        y_DW = yellow_excel_cols['DW']
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['EA']), f'=({y_DZ}{r}/{y_DW}{r})*{y_DQ}{r}').number_format = '#,##0.00'
        ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols['EB']), '')

        for col_letter, _ in yellow_columns:
            c = ws.cell(r, openpyxl.utils.column_index_from_string(yellow_excel_cols[col_letter]))
            c.border = thin_border
            c.font = font_regular
            c.alignment = align_right if col_letter in ('DQ', 'DR', 'DS', 'DT', 'DU', 'DV', 'DW', 'DX', 'DY', 'DZ', 'EA') else align_left

    tot_row = last_row + 1
    ws.cell(tot_row, 1, 'Total').font = font_bold
    ws.cell(tot_row, 1).alignment = align_center
    ws.cell(tot_row, 1).border = thin_border
    ws.cell(tot_row, 1).fill = total_fill

    for col in cargo_columns:
        col_letter = col[0]
        col_idx = openpyxl.utils.column_index_from_string(col_letter)
        c = ws.cell(tot_row, col_idx, f"=SUM({col_letter}{start_row}:{col_letter}{last_row})")
        c.font = font_bold_red
        c.alignment = align_right
        c.number_format = '#,##0.0'
        c.border = thin_border
        c.fill = total_fill

    bw_tot = ws.cell(tot_row, col_gt_idx, f"=SUM({col_gt_let}{start_row}:{col_gt_let}{last_row})")
    bw_tot.font = font_bold_red
    bw_tot.alignment = align_right
    bw_tot.number_format = '#,##0.00'
    bw_tot.border = thin_border
    bw_tot.fill = total_fill

    for d_key, grp, name in delay_columns:
        col_let = delay_excel_cols[d_key]
        col_idx = openpyxl.utils.column_index_from_string(col_let)
        c = ws.cell(tot_row, col_idx, f"=SUM({col_let}{start_row}:{col_let}{last_row})")
        c.font = font_bold
        c.alignment = align_center
        c.number_format = '[h]:mm;@'
        c.border = thin_border
        c.fill = total_fill

    for y_key, _ in yellow_columns:
        col_let = yellow_excel_cols[y_key]
        col_idx = openpyxl.utils.column_index_from_string(col_let)
        c = ws.cell(tot_row, col_idx)
        c.font = font_bold
        c.alignment = align_right
        c.border = thin_border
        c.fill = total_fill
        if y_key == 'EA':
            c.value = f"=AVERAGE({col_let}{start_row}:{col_let}{last_row})"
            c.number_format = '#,##0'
        elif y_key != 'EB':
            c.value = f"=SUM({col_let}{start_row}:{col_let}{last_row})"
            c.number_format = '#,##0.00' if y_key in ('DR', 'DS', 'DT', 'DU', 'DV', 'DW') else '#,##0'

    avg_row = tot_row + 1
    bw_avg = ws.cell(avg_row, col_gt_idx, f"={col_gt_let}{tot_row}/COUNT({col_gt_let}{start_row}:{col_gt_let}{last_row})")
    bw_avg.font = font_bold
    bw_avg.alignment = align_right
    bw_avg.number_format = '#,##0.00'
    bw_avg.border = thin_border

    # Row 39 delay group sum formulas (Dynamic from delay_groups)
    for grp in delay_groups:
        if not grp['columns']:
            continue
        first_col_key = grp['columns'][0][0]
        last_col_key = grp['columns'][-1][0]
        start_c = delay_excel_cols[first_col_key]
        end_c = delay_excel_cols[last_col_key]
        s_idx = openpyxl.utils.column_index_from_string(start_c)
        e_idx = openpyxl.utils.column_index_from_string(end_c)
        if s_idx < e_idx:
            ws.merge_cells(start_row=avg_row, start_column=s_idx, end_row=avg_row, end_column=e_idx)
        c = ws.cell(avg_row, s_idx, f"=SUM({start_c}{tot_row}:{end_c}{tot_row})")
        c.font = font_bold
        c.alignment = align_center
        c.number_format = '[h]:mm;@'
        for ci in range(s_idx, e_idx + 1):
            ws.cell(avg_row, ci).border = thin_border


    ws.column_dimensions['A'].width = 12
    for c in range(2, num_cargos + 3):
        ws.column_dimensions[openpyxl.utils.get_column_letter(c)].width = 11
    ws.column_dimensions[col_gt_let].width = 14
    for c in range(delay_start_idx, yellow_start_idx):
        ws.column_dimensions[openpyxl.utils.get_column_letter(c)].width = 10
    for c in range(yellow_start_idx, total_sheet_cols + 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(c)].width = 14

    return ws


# ============================================================================
# 4TH SHEET: JETTY DISCHARGE REPORT BY CARGO CATEGORY & EQUIPMENT
# ============================================================================

def _get_category_and_equipment_meta(cur, month_start_date=None, data_cutoff_date=None):
    """
    Dynamically loads cargo categories from vessel_cargo and equipment from equipment table,
    providing dynamic equipment subheaders for ALL cargo categories.
    """
    # 1. Fetch cargo categories from vessel_cargo
    cur.execute("""
        SELECT DISTINCT 
            COALESCE(TRIM(cargo_type), 'Other') as cargo_type,
            COALESCE(TRIM(cargo_category), 'Other') as cargo_category,
            TRIM(cargo_name) as cargo_name
        FROM vessel_cargo
        ORDER BY cargo_category, cargo_name
    """)
    vc_rows = cur.fetchall()

    # 2. Fetch equipment dynamically from equipment table
    cur.execute("""
        SELECT id, TRIM(name) as name
        FROM equipment
        WHERE name IS NOT NULL AND TRIM(name) != ''
        ORDER BY id
    """)
    eq_db_rows = cur.fetchall()

    PREF_ORDER = [
        ('BUs', lambda n: 'BARGE UNLOADER' in n.upper() or 'BU' in n.upper() or 'HLE' in n.upper()),
        ('Sen @ J-1', lambda n: 'SENNEBOGEN J1' in n.upper() or 'SENNEBOGEN 01' in n.upper() or 'SEN @ J-1' in n.upper() or 'TRX-J-1' in n.upper() or 'J1' in n.upper()),
        ('Sen @ J-5', lambda n: 'SENNEBOGEN J5' in n.upper() or 'SENNEBOGEN 05' in n.upper() or 'SEN @ J-5' in n.upper() or 'TRX-J-2' in n.upper() or 'J5' in n.upper()),
        ('Excavator 650', lambda n: '285' in n.upper() or '650' in n.upper() or '385' in n.upper() or 'EXCAVATOR' in n.upper() or 'EXAVATOR' in n.upper()),
        ('BUL-1', lambda n: 'BUL-01' in n.upper() or 'BUL 01' in n.upper() or n.upper() == 'BUL-1'),
        ('BUL-2', lambda n: 'BUL-02' in n.upper() or 'BUL 02' in n.upper() or n.upper() == 'BUL-2'),
        ('BUL-3', lambda n: 'BUL-03' in n.upper() or 'BUL 03' in n.upper() or n.upper() == 'BUL-3'),
        ('BUL-4', lambda n: 'BUL-04' in n.upper() or 'BUL 04' in n.upper() or n.upper() == 'BUL-4'),
        ('BUL-5', lambda n: 'BUL-05' in n.upper() or 'BUL 05' in n.upper() or n.upper() == 'BUL-5'),
    ]

    equip_col_list = []
    seen_headers = set()
    for sh, matcher in PREF_ORDER:
        if any(matcher(r['name']) for r in eq_db_rows):
            equip_col_list.append(sh)
            seen_headers.add(sh)

    for r in eq_db_rows:
        raw_n = r['name']
        matched = any(matcher(raw_n) for _, matcher in PREF_ORDER)
        if not matched and raw_n not in seen_headers:
            seen_headers.add(raw_n)
            equip_col_list.append(raw_n)

    # All cargo categories receive the equipment list fetched from equipment table + TOTAL
    ALL_CAT_EQUIP = equip_col_list + ['TOTAL']

    CANONICAL_CATEGORIES = [
        {
            'key': 'ORE_FINES',
            'name': 'ORE FINES',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat == 'Ore Fines' or 'FINES' in cn.upper()
        },
        {
            'key': 'LUMPS',
            'name': 'LUMPS',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat in ('CLO', 'Lumps') or 'LUMP' in cn.upper() or 'CLO' in cn.upper()
        },
        {
            'key': 'COKING_COAL',
            'name': 'COKING COAL',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat in ('Coking Coal', 'Other Coal') or 'COAL' in cn.upper()
        },
        {
            'key': 'QUARTZITE',
            'name': 'Quartzite/Noncoking',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat in ('Bentonite_Quartzite', 'Quartzite', 'Bentonite') or 'QUARTZITE' in cn.upper() or 'BENTONITE' in cn.upper()
        },
        {
            'key': 'DOLOMITE',
            'name': 'DOLOMITE',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat == 'Dolomite' or 'DOLOMITE' in cn.upper()
        },
        {
            'key': 'LIMESTONE',
            'name': 'LIMESTONE',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat == 'Limestone' or 'LIMESTONE' in cn.upper()
        },
        {
            'key': 'OLIVINE',
            'name': 'Olivine',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat == 'Olivine' or 'OLIVINE' in cn.upper() or 'OLIFLUX' in cn.upper()
        },
        {
            'key': 'HBI',
            'name': 'HBI',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat == 'HBI' or 'HBI' in cn.upper()
        },
        {
            'key': 'PELLETS',
            'name': 'Pellets',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: (cat == 'Pellets' and 'LOADING' not in cn.upper() and ct != 'Finish Goods') or (cn.upper() == 'PELLETS')
        },
        {
            'key': 'PELLETS_LOADING',
            'name': 'Pellets loading',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': True,
            'match': lambda cn, cat, ct: 'PELLETS LOADING' in cn.upper() or (cat == 'Pellets' and 'LOADING' in cn.upper())
        },
        {
            'key': 'MGP_LOADING',
            'name': 'MGP (Pig Iron) loading',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': True,
            'match': lambda cn, cat, ct: 'PIG IRON' in cn.upper() or 'MGP' in cn.upper() or cat == 'HMGP'
        },
        {
            'key': 'SLAG_LOADING',
            'name': 'Slag Loading',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': True,
            'match': lambda cn, cat, ct: 'SLAG' in cn.upper() or cat in ('Harsco Slag', 'SLAG')
        },
        {
            'key': 'CLINKER',
            'name': 'Clinker',
            'subheaders': ALL_CAT_EQUIP,
            'is_loading': False,
            'match': lambda cn, cat, ct: cat == 'Clinker' or 'CLINKER' in cn.upper()
        },
    ]

    cargo_to_cat = {}
    for r in vc_rows:
        cn = r['cargo_name']
        cat = r['cargo_category']
        ct = r['cargo_type']
        cn_clean = cn.strip().upper()

        matched_cat_key = None
        for ccat in CANONICAL_CATEGORIES:
            if ccat['match'](cn, cat, ct):
                matched_cat_key = ccat['key']
                break
        if matched_cat_key:
            cargo_to_cat[cn_clean] = matched_cat_key

    # Check unmapped categories with actual activity in the reporting window
    active_extra_cargos = set()
    if month_start_date and data_cutoff_date:
        cur.execute("""
            SELECT DISTINCT UPPER(TRIM(cargo_name)) as cargo_name
            FROM lueu_lines
            WHERE entry_date >= %s AND entry_date <= %s
              AND is_deleted IS NOT TRUE
              AND quantity > 0
        """, [month_start_date.strftime('%Y-%m-%d'), data_cutoff_date.strftime('%Y-%m-%d')])
        active_extra_cargos = {r['cargo_name'] for r in cur.fetchall()}

    seen_cats = set()
    extra_categories = []
    for r in vc_rows:
        cat = r['cargo_category']
        cn = r['cargo_name']
        cn_clean = cn.strip().upper()
        if cn_clean not in cargo_to_cat and cat not in seen_cats:
            if cn_clean in active_extra_cargos:
                seen_cats.add(cat)
                extra_key = f"EXTRA_{cat.upper().replace(' ', '_')}"
                extra_categories.append({
                    'key': extra_key,
                    'name': cat.upper(),
                    'subheaders': ALL_CAT_EQUIP,
                    'is_loading': False,
                    'match': lambda cn_x, cat_x, ct_x, target_cat=cat: cat_x == target_cat
                })
                cargo_to_cat[cn_clean] = extra_key

    final_categories = CANONICAL_CATEGORIES + extra_categories

    TOTAL_GROUP = {
        'key': 'TOTAL_GROUP',
        'name': 'TOTAL',
        'subheaders': [sh if sh != 'Excavator 650' else 'Excavator 285' for sh in equip_col_list] + ['Total'],
        'is_loading': False,
        'is_grand_total': True
    }

    return final_categories, TOTAL_GROUP, cargo_to_cat


def _build_jetty_discharge_by_cargo_category_sheet(wb, cur, report_date):
    """
    Build Sheet 4: Jetty Discharge Report by Cargo Category and Equipment
    matching the exact reference layout, headers, subheaders, formulas, and styles.
    """
    report_dt = datetime.strptime(report_date, "%Y-%m-%d")

    if report_dt.day == 1:
        prev_month_last_day = report_dt.replace(day=1) - timedelta(days=1)
        target_year = prev_month_last_day.year
        target_month = prev_month_last_day.month
        month_start_date = date(target_year, target_month, 1)
        _, last_day_num = calendar.monthrange(target_year, target_month)
        month_end_date = date(target_year, target_month, last_day_num)
        data_cutoff_date = month_end_date
    else:
        target_year = report_dt.year
        target_month = report_dt.month
        month_start_date = date(target_year, target_month, 1)
        _, last_day_num = calendar.monthrange(target_year, target_month)
        month_end_date = date(target_year, target_month, last_day_num)
        data_cutoff_date = report_dt.date() - timedelta(days=1)

    month_name = calendar.month_name[target_month]
    month_title = f"Jetty Discharge For {month_name} {target_year}"

    categories, total_group, cargo_to_cat = _get_category_and_equipment_meta(cur, month_start_date, data_cutoff_date)

    # 1. Assign columns to each category & equipment
    all_col_defs = []
    col_idx = 2  # Start at B (idx=2)
    cat_ranges = []
    for cat in categories:
        s_c = col_idx
        for sh in cat['subheaders']:
            col_letter = get_column_letter(col_idx)
            is_sub_total = (sh.upper() == 'TOTAL')
            all_col_defs.append({
                'col_idx': col_idx,
                'col_letter': col_letter,
                'category_key': cat['key'],
                'category_name': cat['name'],
                'equipment_header': sh,
                'is_sub_total': is_sub_total,
                'is_loading': cat['is_loading'],
                'is_grand_total': False
            })
            col_idx += 1
        e_c = col_idx - 1
        cat_ranges.append({
            'category_key': cat['key'],
            'name': cat['name'],
            'start_col': s_c,
            'end_col': e_c,
            'total_col': e_c
        })

    # Total group columns
    s_c_tot = col_idx
    for sh in total_group['subheaders']:
        col_letter = get_column_letter(col_idx)
        is_final_total = (sh.lower() == 'total')
        all_col_defs.append({
            'col_idx': col_idx,
            'col_letter': col_letter,
            'category_key': total_group['key'],
            'category_name': total_group['name'],
            'equipment_header': sh,
            'is_sub_total': False,
            'is_loading': False,
            'is_grand_total': True,
            'is_final_total': is_final_total
        })
        col_idx += 1
    e_c_tot = col_idx - 1
    total_group_range = {
        'category_key': total_group['key'],
        'name': total_group['name'],
        'start_col': s_c_tot,
        'end_col': e_c_tot
    }
    total_sheet_cols = e_c_tot

    def map_equipment_col(eq_name, cat_subheaders):
        eq = str(eq_name or '').strip().upper()
        if 'BUL-01' in eq or 'BUL 01' in eq or eq == 'BUL-1':
            return 'BUL-1' if 'BUL-1' in cat_subheaders else None
        if 'BUL-02' in eq or 'BUL 02' in eq or eq == 'BUL-2':
            return 'BUL-2' if 'BUL-2' in cat_subheaders else None
        if 'BUL-03' in eq or 'BUL 03' in eq or eq == 'BUL-3':
            return 'BUL-3' if 'BUL-3' in cat_subheaders else None
        if 'BUL-04' in eq or 'BUL 04' in eq or eq == 'BUL-4':
            return 'BUL-4' if 'BUL-4' in cat_subheaders else None
        if 'BUL-05' in eq or 'BUL 05' in eq or eq == 'BUL-5':
            return 'BUL-5' if 'BUL-5' in cat_subheaders else None
        
        if '285' in eq or '650' in eq or '385' in eq or 'EXCAVATOR' in eq or 'EXAVATOR' in eq:
            if 'Excavator 650' in cat_subheaders:
                return 'Excavator 650'
            if 'Excavator 285' in cat_subheaders:
                return 'Excavator 285'
            for sh in cat_subheaders:
                if 'EXCAVATOR' in sh.upper():
                    return sh

        if 'SENNEBOGEN J1' in eq or 'SENNEBOGEN 01' in eq or 'SEN @ J-1' in eq or 'TRX-J-1' in eq or 'TRX-D-1' in eq or 'J1' in eq or 'J-1' in eq:
            if 'Sen @ J-1' in cat_subheaders:
                return 'Sen @ J-1'
        if 'SENNEBOGEN J5' in eq or 'SENNEBOGEN 05' in eq or 'SEN @ J-5' in eq or 'TRX-J-2' in eq or 'TRX-D-2' in eq or 'J5' in eq or 'J-2' in eq or 'J2' in eq:
            if 'Sen @ J-5' in cat_subheaders:
                return 'Sen @ J-5'

        if 'BARGE UNLOADER' in eq or 'BU' in eq or 'HLE' in eq:
            if 'BUs' in cat_subheaders: return 'BUs'
            if 'BUL-1' in cat_subheaders and '1' in eq: return 'BUL-1'
            if 'BUL-2' in cat_subheaders and '2' in eq: return 'BUL-2'

        for sh in cat_subheaders:
            if sh.upper() in eq or eq in sh.upper():
                return sh

        if 'BUs' in cat_subheaders:
            return 'BUs'
        return None

    def map_to_total_group_col(sh):
        if sh in ('Sen @ J-1', 'Trx-D-1', 'Trx-J-1'): return 'Sen @ J-1'
        if sh in ('Sen @ J-5', 'Trx-D-2', 'Trx-J-2'): return 'Sen @ J-5'
        if sh in ('Excavator 650', 'Excavator 285', 'Excavator or 385', 'Excavator (for GSD)'):
            for tg in tot_group_cols:
                if 'EXCAVATOR' in tg['equipment_header'].upper():
                    return tg['equipment_header']
            return 'Excavator 285'
        if sh in ('BUL-1', 'BUL-2', 'BUL-3', 'BUL-4', 'BUL-5', 'BUs', 'HLE'):
            return 'BUs' if sh == 'HLE' else sh
        return sh

    # 2. Query lueu_lines for this month
    cur.execute("""
        SELECT 
            entry_date,
            TRIM(cargo_name) as cargo_name,
            TRIM(equipment_name) as equipment_name,
            SUM(COALESCE(quantity, 0)) as qty
        FROM lueu_lines
        WHERE entry_date >= %s AND entry_date <= %s
          AND is_deleted IS NOT TRUE
          AND quantity > 0
        GROUP BY entry_date, TRIM(cargo_name), TRIM(equipment_name)
    """, [month_start_date.strftime('%Y-%m-%d'), data_cutoff_date.strftime('%Y-%m-%d')])
    raw_lines = cur.fetchall()

    matrix = {}
    for r in raw_lines:
        d_str = str(r['entry_date'])[:10]
        cname = r['cargo_name']
        eq = r['equipment_name']
        qty = float(r['qty'] or 0)
        cname_clean = (cname or '').strip().upper()

        cat_key = cargo_to_cat.get(cname_clean)
        if not cat_key:
            for ccat in categories:
                if ccat['match'](cname, '', ''):
                    cat_key = ccat['key']
                    break
        if not cat_key:
            cat_key = 'ORE_FINES'

        cat_meta = next((c for c in categories if c['key'] == cat_key), None)
        if not cat_meta:
            continue

        sh_col = map_equipment_col(eq, cat_meta['subheaders'])
        if not sh_col:
            sh_col = 'HLE' if 'HLE' in cat_meta['subheaders'] else cat_meta['subheaders'][0]

        matrix.setdefault(d_str, {}).setdefault(cat_key, {})
        matrix[d_str][cat_key][sh_col] = matrix[d_str][cat_key].get(sh_col, 0.0) + qty

    # 3. Create Sheet 4
    ws = wb.create_sheet(title="Jetty Disch by Cargo")
    ws.views.sheetView[0].showGridLines = True

    # Styles
    font_title = Font(name='Calibri', size=14, bold=True)
    font_cat_header = Font(name='Calibri', size=10, bold=True)
    font_sub_header = Font(name='Calibri', size=9, bold=True)
    font_total_header = Font(name='Calibri', size=10, bold=True)
    font_regular = Font(name='Calibri', size=9, bold=False)
    font_cat_total = Font(name='Calibri', size=9, bold=True, color='006100')
    font_bottom_total = Font(name='Calibri', size=9, bold=True)

    cyan_fill = PatternFill('solid', fgColor='D0F0F8')
    total_fill = PatternFill('solid', fgColor='E9EEF5')
    thin_border = Border(
        left=Side(style='thin', color='B0B0B0'),
        right=Side(style='thin', color='B0B0B0'),
        top=Side(style='thin', color='B0B0B0'),
        bottom=Side(style='thin', color='B0B0B0')
    )

    align_center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    align_right = Alignment(horizontal='right', vertical='center')

    # Row 1: Title
    ws.row_dimensions[1].height = 25
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_sheet_cols)
    cell_title = ws.cell(1, 1, month_title)
    cell_title.font = font_title
    cell_title.alignment = align_center

    # Row 2 & 3: Column A (Date)
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 20
    ws.merge_cells('A2:A3')
    cell_date = ws['A2']
    cell_date.value = "Date"
    cell_date.font = font_cat_header
    cell_date.alignment = align_center
    cell_date.fill = cyan_fill
    ws['A2'].border = thin_border
    ws['A3'].border = thin_border
    ws['A3'].fill = cyan_fill

    # Category Headers in Row 2, Subheaders in Row 3
    for cat_r in cat_ranges:
        s_c = cat_r['start_col']
        e_c = cat_r['end_col']
        if s_c < e_c:
            ws.merge_cells(start_row=2, start_column=s_c, end_row=2, end_column=e_c)
        c2 = ws.cell(2, s_c, cat_r['name'])
        c2.font = font_cat_header
        c2.alignment = align_center
        c2.fill = cyan_fill
        for ci in range(s_c, e_c + 1):
            ws.cell(2, ci).fill = cyan_fill
            ws.cell(2, ci).border = thin_border

    # TOTAL Group Header in Row 2
    s_c_tot = total_group_range['start_col']
    e_c_tot = total_group_range['end_col']
    ws.merge_cells(start_row=2, start_column=s_c_tot, end_row=2, end_column=e_c_tot)
    c2_tot = ws.cell(2, s_c_tot, total_group_range['name'])
    c2_tot.font = font_total_header
    c2_tot.alignment = align_center
    c2_tot.fill = cyan_fill
    for ci in range(s_c_tot, e_c_tot + 1):
        ws.cell(2, ci).fill = cyan_fill
        ws.cell(2, ci).border = thin_border

    # Subheaders in Row 3
    for col_info in all_col_defs:
        ci = col_info['col_idx']
        sh = col_info['equipment_header']
        c3 = ws.cell(3, ci, sh)
        c3.font = font_total_header if col_info['is_sub_total'] or col_info.get('is_final_total') else font_sub_header
        c3.alignment = align_center
        c3.fill = cyan_fill
        c3.border = thin_border

    # Data Rows (Row 4 to 4 + last_day_num - 1)
    start_row = 4
    tot_group_cols = [c for c in all_col_defs if c['is_grand_total'] and not c.get('is_final_total')]
    final_tot_col = next(c for c in all_col_defs if c.get('is_final_total'))

    for day_num in range(1, last_day_num + 1):
        r = start_row + day_num - 1
        ws.row_dimensions[r].height = 18
        current_dt = date(target_year, target_month, day_num)
        d_str = current_dt.strftime('%Y-%m-%d')
        d_label = current_dt.strftime('%d-%b-%y')
        is_active = (current_dt <= data_cutoff_date)

        c_d = ws.cell(r, 1, d_label)
        c_d.font = font_regular
        c_d.alignment = align_center
        c_d.border = thin_border

        if not is_active:
            for col_info in all_col_defs:
                ci = col_info['col_idx']
                cell = ws.cell(r, ci, '-')
                cell.font = font_regular
                cell.alignment = align_center
                cell.border = thin_border
            continue

        day_data = matrix.get(d_str, {})
        equip_daily_sums = {}

        for cat_r in cat_ranges:
            cat_k = cat_r['category_key']
            cat_day_vals = day_data.get(cat_k, {})
            s_c = cat_r['start_col']
            e_c = cat_r['end_col']

            for ci in range(s_c, e_c):
                col_info = next(c for c in all_col_defs if c['col_idx'] == ci)
                sh = col_info['equipment_header']
                val = cat_day_vals.get(sh, 0.0)
                cell = ws.cell(r, ci)
                cell.border = thin_border
                cell.font = font_regular
                cell.alignment = align_right
                if val > 0:
                    cell.value = round(val, 2)
                    cell.number_format = '#,##0'
                else:
                    cell.value = '-'
                    cell.alignment = align_center

                tot_sh = map_to_total_group_col(sh)
                if tot_sh and val > 0:
                    equip_daily_sums[tot_sh] = equip_daily_sums.get(tot_sh, 0.0) + val

            # Category TOTAL column
            first_equip_let = get_column_letter(s_c)
            last_equip_let = get_column_letter(e_c - 1)
            cell_tot = ws.cell(r, e_c)
            cell_tot.border = thin_border
            cell_tot.font = font_cat_total
            cell_tot.alignment = align_right
            cell_tot.value = f"=SUM({first_equip_let}{r}:{last_equip_let}{r})"
            cell_tot.number_format = '#,##0; -#,##0; "-"'

        # TOTAL Group Equipment columns
        for tg_col in tot_group_cols:
            ci = tg_col['col_idx']
            sh = tg_col['equipment_header']
            val = equip_daily_sums.get(sh, 0.0)
            cell = ws.cell(r, ci)
            cell.border = thin_border
            cell.font = font_bottom_total
            cell.alignment = align_right
            if val > 0:
                cell.value = round(val, 2)
                cell.number_format = '#,##0'
            else:
                cell.value = '-'
                cell.alignment = align_center

        # Final Total column
        first_tg_let = tot_group_cols[0]['col_letter']
        last_tg_let = tot_group_cols[-1]['col_letter']
        cell_final = ws.cell(r, final_tot_col['col_idx'])
        cell_final.border = thin_border
        cell_final.font = font_bottom_total
        cell_final.alignment = align_right
        cell_final.value = f"=SUM({first_tg_let}{r}:{last_tg_let}{r})"
        cell_final.number_format = '#,##0.00; -#,##0.00; "-"'

    # Bottom Row: TOTAL
    bot_row = start_row + last_day_num
    ws.row_dimensions[bot_row].height = 20
    cell_bot_label = ws.cell(bot_row, 1, "TOTAL")
    cell_bot_label.font = font_cat_header
    cell_bot_label.alignment = align_center
    cell_bot_label.border = thin_border
    cell_bot_label.fill = total_fill

    for col_info in all_col_defs:
        ci = col_info['col_idx']
        c_let = col_info['col_letter']
        c_bot = ws.cell(bot_row, ci)
        c_bot.border = thin_border
        c_bot.font = font_bottom_total
        c_bot.alignment = align_right
        c_bot.fill = total_fill
        c_bot.value = f"=SUM({c_let}{start_row}:{c_let}{bot_row - 1})"
        if col_info.get('is_final_total'):
            c_bot.number_format = '#,##0.00'
        else:
            c_bot.number_format = '#,##0'

    # Column dimensions
    ws.column_dimensions['A'].width = 12
    for col_info in all_col_defs:
        c_let = col_info['col_letter']
        if col_info.get('is_final_total'):
            ws.column_dimensions[c_let].width = 15
        elif col_info['is_sub_total']:
            ws.column_dimensions[c_let].width = 13
        else:
            ws.column_dimensions[c_let].width = 11

    return ws


# ============================================================================
# 5TH SHEET: MBC DISCHARGE REPORT (DAILY PROGRESS REPORT)
# ============================================================================

def _build_mbc_discharge_sheet(wb, cur, report_date):
    """
    Build Sheet 5: MBC Discharge Report matching the exact column sequence (A to AK),
    colors, cell styling, and generic row-level calculation formulas.
    Fetches data from mbc_header, mbc_master, mbc_discharge_port_lines, and mbc_load_port_lines.
    """
    import calendar
    from datetime import datetime, date, timedelta
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    report_dt = datetime.strptime(report_date, "%Y-%m-%d")

    # MBC Discharge sheet starts from 1 May 2026
    start_str = "2026-05-01"

    if report_dt.day == 1 and report_dt.date() > date(2026, 5, 1):
        end_date = report_dt.replace(day=1).date() - timedelta(days=1)
    else:
        end_date = report_dt.date()

    if end_date < date(2026, 5, 1):
        end_date = date(2026, 5, 1)

    end_str = end_date.strftime("%Y-%m-%d")

    # Create Sheet 5
    ws = wb.create_sheet(title="MBC Discharge")
    ws.views.sheetView[0].showGridLines = True

    # Column definition list: (Col_Letter, Title, Width, Horizontal_Align, Type)
    columns_def = [
        ('A', 'Sr No', 8, 'center', 'int'),
        ('B', 'MBC Name', 18, 'left', 'str'),
        ('C', 'Company', 16, 'left', 'str'),
        ('D', 'Date', 12, 'center', 'date'),
        ('E', 'Cargo Types', 14, 'center', 'str'),
        ('F', 'Cargo', 16, 'left', 'str'),
        ('G', 'BL Qty\n(MT)', 14, 'right', 'qty'),
        ('H', 'Arrived', 17, 'center', 'dt'),
        ('I', 'Departure', 17, 'center', 'dt'),
        ('J', 'Waiting at Gull\n(Hrs)', 15, 'right', 'hrs'),
        ('K', 'Arrived at Dharamtar', 17, 'center', 'dt'),
        ('L', 'AMF', 17, 'center', 'dt'),
        ('M', 'Discharge Commenced', 17, 'center', 'dt'),
        ('N', 'Gull to jetty', 14, 'right', 'hrs'),
        ('O', 'Waiting For Discharge\nat Unloading Berth\n(Hrs)', 18, 'right', 'hrs'),
        ('P', 'Discharge Stop\nfor Shifting\n(Partly)', 17, 'center', 'dt'),
        ('Q', 'Discharge Start\nafter Shifting\n(Partly)', 17, 'center', 'dt'),
        ('R', 'Waiting of Partly\nDischarge', 16, 'right', 'hrs'),
        ('S', 'Cleaning Start', 17, 'center', 'dt'),
        ('T', 'Discharge Completed', 17, 'center', 'dt'),
        ('U', 'Gross Unloading Time\n(Hrs)', 16, 'right', 'hrs_green'),
        ('V', 'Sailed out from Unloading\nBerth', 17, 'center', 'dt'),
        ('W', 'Sailed out from Dharamtar\nJetty', 17, 'center', 'dt'),
        ('X', 'Waiting to sail from Dharamtar\n(Hrs)', 16, 'right', 'hrs'),
        ('Y', 'RMHS Delays', 13, 'right', 'hrs'),
        ('Z', 'MBC Shifting', 13, 'right', 'hrs'),
        ('AA', 'Jetty Delays', 13, 'right', 'hrs'),
        ('AB', 'Bad Weather', 13, 'right', 'hrs'),
        ('AC', 'Total Delay', 13, 'right', 'hrs'),
        ('AD', 'Cleaning Time', 13, 'right', 'hrs'),
        ('AE', 'Net Unloading Time\n(Gross - Bad Wx)\n(Hrs)', 18, 'right', 'hrs'),
        ('AF', 'Net Unloading Time\n(Gross - Bad Wx - Shifting -\nRMHS Delay)\n(Hrs)', 20, 'right', 'hrs_green'),
        ('AG', 'Gross TPH', 13, 'right', 'tph'),
        ('AH', 'Net Unloading TPH\n(Gross - Bad Wx)', 16, 'right', 'tph'),
        ('AI', 'Net Unloading TPH\n(Gross - Bad Wx - Shifting -\nRMHS Delay)\n(Hrs)', 20, 'right', 'tph'),
        ('AJ', 'Route', 18, 'center', 'str'),
        ('AK', 'Remarks', 22, 'left', 'str'),
    ]

    # Styles
    fill_normal_hdr = PatternFill('solid', fgColor='C6E0B4')
    fill_vibrant_hdr = PatternFill('solid', fgColor='00B050')
    font_header = Font(name='Calibri', size=10, bold=True, color='000000')
    align_header = Alignment(horizontal='center', vertical='center', wrap_text=True)

    thin_side = Side(style='thin', color='A6A6A6')
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    data_font = Font(name='Calibri', size=10, bold=False, color='000000')

    # Set row 1 height and headers
    ws.row_dimensions[1].height = 55
    for col_idx, (col_let, col_title, col_width, _, col_type) in enumerate(columns_def, 1):
        ws.column_dimensions[col_let].width = col_width
        cell = ws.cell(1, col_idx, col_title)
        cell.font = font_header
        cell.alignment = align_header
        cell.border = cell_border
        if col_type == 'hrs_green':
            cell.fill = fill_vibrant_hdr
        else:
            cell.fill = fill_normal_hdr

    # Query MBC delays from lueu_lines matching by MBC No. (source_id = mh.id or source_display = mh.doc_num)
    cur.execute("""
        SELECT
            l.source_id AS mbc_id,
            l.source_display,
            l.delay_name,
            pdt.type AS pdt_type,
            l.from_time,
            l.to_time
        FROM lueu_lines l
        LEFT JOIN port_delay_types pdt
            ON LOWER(TRIM(pdt.name)) = LOWER(TRIM(l.delay_name))
        WHERE l.source_type = 'MBC'
          AND NULLIF(BTRIM(l.delay_name), '') IS NOT NULL
          AND LOWER(TRIM(l.delay_name)) <> 'unloading'
          AND l.from_time IS NOT NULL
          AND l.to_time IS NOT NULL
    """)
    delays_map = {}
    delays_by_doc_num = {}
    for r_d in cur.fetchall():
        mbc_id = r_d['mbc_id']
        s_disp = (r_d['source_display'] or '').strip()
        dn = (r_d['delay_name'] or '').strip()
        dn_u = dn.upper()
        pdt_u = (r_d['pdt_type'] or '').strip().upper()

        dur = 0.0
        try:
            f_parts = r_d['from_time'].strip().split(':')
            t_parts = r_d['to_time'].strip().split(':')
            f_min = int(f_parts[0]) * 60 + int(f_parts[1])
            t_min = int(t_parts[0]) * 60 + int(t_parts[1])
            if t_min < f_min:
                t_min += 24 * 60
            dur = (t_min - f_min) / 60.0
        except Exception:
            dur = 0.0

        if dur <= 0:
            continue

        if mbc_id not in delays_map:
            delays_map[mbc_id] = {'rmhs': 0.0, 'shift': 0.0, 'bad_wx': 0.0, 'jetty': 0.0}

        # Classify into 4 buckets:
        # 1. RMHS Delays
        if 'RMHS' in pdt_u or 'RMHS' in dn_u or 'STACKER' in dn_u or dn_u.startswith('C-131') or dn_u.startswith('LS-') or 'PLANT POWER' in dn_u:
            delays_map[mbc_id]['rmhs'] += dur
        # 2. MBC Shifting
        elif 'SHIFT' in dn_u or 'BERTH' in dn_u or 'CAST OFF' in dn_u:
            delays_map[mbc_id]['shift'] += dur
        # 3. Bad Weather
        elif 'WEATHER' in dn_u or 'RAIN' in dn_u or 'WEATHER' in pdt_u:
            delays_map[mbc_id]['bad_wx'] += dur
        # 4. Jetty Delays (all other equipment/jetty maintenance and operational delays)
        else:
            delays_map[mbc_id]['jetty'] += dur

        # Also index by doc_num if present in source_display (e.g. MBC26270003)
        if s_disp:
            first_token = s_disp.split('/')[0].strip()
            if first_token:
                if first_token not in delays_by_doc_num:
                    delays_by_doc_num[first_token] = {'rmhs': 0.0, 'shift': 0.0, 'bad_wx': 0.0, 'jetty': 0.0}
                if 'RMHS' in pdt_u or 'RMHS' in dn_u or 'STACKER' in dn_u or dn_u.startswith('C-131') or dn_u.startswith('LS-') or 'PLANT POWER' in dn_u:
                    delays_by_doc_num[first_token]['rmhs'] += dur
                elif 'SHIFT' in dn_u or 'BERTH' in dn_u or 'CAST OFF' in dn_u:
                    delays_by_doc_num[first_token]['shift'] += dur
                elif 'WEATHER' in dn_u or 'RAIN' in dn_u or 'WEATHER' in pdt_u:
                    delays_by_doc_num[first_token]['bad_wx'] += dur
                else:
                    delays_by_doc_num[first_token]['jetty'] += dur

    # Query MBC records
    query = """
        SELECT
            mh.id,
            mh.doc_num,
            mh.doc_date,
            mh.mbc_name,
            COALESCE(mm.mbc_owner_name, '') AS company,
            COALESCE(vc.cargo_type, mh.cargo_type, '') AS cargo_type,
            COALESCE(vc.cargo_category, '') AS cargo_category,
            mh.cargo_name,
            COALESCE(mh.bl_quantity, 0) AS bl_quantity,
            mh.load_port,
            dpl.arrival_gull_island,
            dpl.departure_gull_island,
            dpl.vessel_arrival_port,
            dpl.vessel_all_made_fast,
            dpl.unloading_commenced,
            dpl.discharge_stop_shifting,
            dpl.discharge_start_shifting,
            dpl.cleaning_commenced,
            dpl.unloading_completed,
            dpl.vessel_cast_off,
            dpl.sailed_out_load_port,
            (SELECT route_name FROM lueu_lines ll WHERE ll.source_type='MBC' AND ll.source_id=mh.id AND ll.route_name IS NOT NULL LIMIT 1) AS route_name
        FROM mbc_header mh
        LEFT JOIN mbc_master mm
            ON UPPER(TRIM(mh.mbc_name)) = UPPER(TRIM(mm.mbc_name))
        LEFT JOIN vessel_cargo vc
            ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(mh.cargo_name))
        LEFT JOIN (
            SELECT DISTINCT ON (mbc_id) *
            FROM mbc_discharge_port_lines
            ORDER BY mbc_id, id DESC
        ) dpl ON dpl.mbc_id = mh.id
        LEFT JOIN (
            SELECT DISTINCT ON (mbc_id) *
            FROM mbc_load_port_lines
            ORDER BY mbc_id, id DESC
        ) lpl ON lpl.mbc_id = mh.id
        WHERE (
            (mh.doc_date >= %(start_str)s AND mh.doc_date <= %(end_str)s)
            OR (SUBSTRING(dpl.vessel_arrival_port FROM 1 FOR 10) >= %(start_str)s AND SUBSTRING(dpl.vessel_arrival_port FROM 1 FOR 10) <= %(end_str)s)
            OR (SUBSTRING(dpl.unloading_commenced FROM 1 FOR 10) >= %(start_str)s AND SUBSTRING(dpl.unloading_commenced FROM 1 FOR 10) <= %(end_str)s)
        )
        ORDER BY
            COALESCE(NULLIF(TRIM(dpl.unloading_commenced), ''), NULLIF(TRIM(dpl.vessel_arrival_port), ''), mh.doc_date) ASC,
            mh.id ASC
    """
    cur.execute(query, {'start_str': start_str, 'end_str': end_str})
    records = cur.fetchall()

    def _to_dt(val):
        if not val:
            return None
        if isinstance(val, datetime):
            return val
        if isinstance(val, date):
            return datetime(val.year, val.month, val.day)
        s = str(val).replace('T', ' ').strip()
        for f in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%d-%m-%Y %H:%M', '%Y-%m-%d'):
            try:
                return datetime.strptime(s, f)
            except ValueError:
                pass
        try:
            return datetime.strptime(s[:16], '%Y-%m-%d %H:%M')
        except Exception:
            return None

    # Write data rows
    curr_row = 2
    for idx, row in enumerate(records, 1):
        ws.row_dimensions[curr_row].height = 20
        r = curr_row

        # Parse timestamps
        h_dt = _to_dt(row['arrival_gull_island'])
        i_dt = _to_dt(row['departure_gull_island'])
        k_dt = _to_dt(row['vessel_arrival_port'])
        l_dt = _to_dt(row['vessel_all_made_fast'])
        m_dt = _to_dt(row['unloading_commenced'])
        p_dt = _to_dt(row['discharge_stop_shifting'])
        q_dt = _to_dt(row['discharge_start_shifting'])
        s_dt = _to_dt(row['cleaning_commenced'])
        t_dt = _to_dt(row['unloading_completed'])
        v_dt = _to_dt(row['vessel_cast_off'])
        w_dt = _to_dt(row['sailed_out_load_port'])

        # Delays from lueu_lines matching by MBC No. (id or doc_num)
        d_info = delays_map.get(row['id']) or delays_by_doc_num.get(row.get('doc_num')) or {'rmhs': 0.0, 'shift': 0.0, 'bad_wx': 0.0, 'jetty': 0.0}

        # Cell A: Sr No
        cA = ws.cell(r, 1, idx)
        cA.alignment = Alignment(horizontal='center', vertical='center')

        # Cell B: MBC Name
        cB = ws.cell(r, 2, row['mbc_name'] or '')
        cB.alignment = Alignment(horizontal='left', vertical='center')

        # Cell C: Company
        cC = ws.cell(r, 3, row['company'] or '')
        cC.alignment = Alignment(horizontal='left', vertical='center')

        # Cell D: Date (If AMF time is before 6 AM, operational date is previous day)
        if l_dt:
            cD = ws.cell(r, 4, f'=IF(HOUR(L{r})<6, TEXT(L{r}-1, "DD-MM-YYYY"), TEXT(L{r}, "DD-MM-YYYY"))')
        else:
            d_val_str = ''
            if row.get('doc_date'):
                try:
                    d_val_str = datetime.strptime(str(row['doc_date'])[:10], '%Y-%m-%d').strftime('%d-%m-%Y')
                except Exception:
                    d_val_str = str(row['doc_date'])
            if d_val_str:
                cD = ws.cell(r, 4, f'=IF(L{r}="","{d_val_str}",IF(HOUR(L{r})<6, TEXT(L{r}-1, "DD-MM-YYYY"), TEXT(L{r}, "DD-MM-YYYY")))')
            else:
                cD = ws.cell(r, 4, f'=IF(L{r}="","",IF(HOUR(L{r})<6, TEXT(L{r}-1, "DD-MM-YYYY"), TEXT(L{r}, "DD-MM-YYYY")))')
        cD.alignment = Alignment(horizontal='center', vertical='center')

        # Cell E: Cargo Types
        cE = ws.cell(r, 5, row['cargo_type'] or '')
        cE.alignment = Alignment(horizontal='center', vertical='center')

        # Cell F: Cargo
        cF = ws.cell(r, 6, row['cargo_name'] or '')
        cF.alignment = Alignment(horizontal='left', vertical='center')

        # Cell G: BL Qty (MT)
        cG = ws.cell(r, 7, float(row['bl_quantity'] or 0))
        cG.number_format = '#,##0.00'
        cG.alignment = Alignment(horizontal='right', vertical='center')

        # Cell H: Arrived (Gull)
        cH = ws.cell(r, 8, h_dt if h_dt else '')
        if h_dt:
            cH.number_format = 'yyyy-mm-dd hh:mm'
        cH.alignment = Alignment(horizontal='center', vertical='center')

        # Cell I: Departure (Gull)
        cI = ws.cell(r, 9, i_dt if i_dt else '')
        if i_dt:
            cI.number_format = 'yyyy-mm-dd hh:mm'
        cI.alignment = Alignment(horizontal='center', vertical='center')

        # Cell J: Waiting at Gull (Hrs)
        if i_dt and h_dt:
            cJ = ws.cell(r, 10, f"=(I{r}-H{r})*24")
        else:
            cJ = ws.cell(r, 10, f'=IF(AND(I{r}<>"",H{r}<>""),(I{r}-H{r})*24,"")')
        cJ.number_format = '0.00'
        cJ.alignment = Alignment(horizontal='right', vertical='center')

        # Cell K: Arrived at Dharamtar
        cK = ws.cell(r, 11, k_dt if k_dt else '')
        if k_dt:
            cK.number_format = 'yyyy-mm-dd hh:mm'
        cK.alignment = Alignment(horizontal='center', vertical='center')

        # Cell L: AMF
        cL = ws.cell(r, 12, l_dt if l_dt else '')
        if l_dt:
            cL.number_format = 'yyyy-mm-dd hh:mm'
        cL.alignment = Alignment(horizontal='center', vertical='center')

        # Cell M: Discharge Commenced
        cM = ws.cell(r, 13, m_dt if m_dt else '')
        if m_dt:
            cM.number_format = 'yyyy-mm-dd hh:mm'
        cM.alignment = Alignment(horizontal='center', vertical='center')

        # Cell N: Gull to jetty: =(K2-I2)*24
        if k_dt and i_dt:
            cN = ws.cell(r, 14, f"=(K{r}-I{r})*24")
        else:
            cN = ws.cell(r, 14, f'=IF(AND(K{r}<>"",I{r}<>""),(K{r}-I{r})*24,"")')
        cN.number_format = '0.00'
        cN.alignment = Alignment(horizontal='right', vertical='center')

        # Cell O: Berth (Hrs) / Waiting For Discharge at Unloading Berth (Hrs): =(M2-K2)*24
        if m_dt and k_dt:
            cO = ws.cell(r, 15, f"=(M{r}-K{r})*24")
        else:
            cO = ws.cell(r, 15, f'=IF(AND(M{r}<>"",K{r}<>""),(M{r}-K{r})*24,"")')
        cO.number_format = '0.00'
        cO.alignment = Alignment(horizontal='right', vertical='center')

        # Cell P: Discharge Stop for Shifting (Partly)
        cP = ws.cell(r, 16, p_dt if p_dt else '')
        if p_dt:
            cP.number_format = 'yyyy-mm-dd hh:mm'
        cP.alignment = Alignment(horizontal='center', vertical='center')

        # Cell Q: Discharge Start after Shifting (Partly)
        cQ = ws.cell(r, 17, q_dt if q_dt else '')
        if q_dt:
            cQ.number_format = 'yyyy-mm-dd hh:mm'
        cQ.alignment = Alignment(horizontal='center', vertical='center')

        # Cell R: Waiting of Partly Discharge: =(Q2-P2)*24
        if q_dt and p_dt:
            cR = ws.cell(r, 18, f"=(Q{r}-P{r})*24")
        else:
            cR = ws.cell(r, 18, f'=IF(AND(Q{r}<>"",P{r}<>""),(Q{r}-P{r})*24,"")')
        cR.number_format = '0.00'
        cR.alignment = Alignment(horizontal='right', vertical='center')

        # Cell S: Cleaning Start
        cS = ws.cell(r, 19, s_dt if s_dt else '')
        if s_dt:
            cS.number_format = 'yyyy-mm-dd hh:mm'
        cS.alignment = Alignment(horizontal='center', vertical='center')

        # Cell T: Discharge Completed
        cT = ws.cell(r, 20, t_dt if t_dt else '')
        if t_dt:
            cT.number_format = 'yyyy-mm-dd hh:mm'
        cT.alignment = Alignment(horizontal='center', vertical='center')

        # Cell U: Gross Unloading Time: =((T2-M2)*24)
        if t_dt and m_dt:
            cU = ws.cell(r, 21, f"=((T{r}-M{r})*24)")
        else:
            cU = ws.cell(r, 21, f'=IF(AND(T{r}<>"",M{r}<>""),((T{r}-M{r})*24),"")')
        cU.number_format = '0.00'
        cU.alignment = Alignment(horizontal='right', vertical='center')

        # Cell V: Sailed out from Unloading Berth
        cV = ws.cell(r, 22, v_dt if v_dt else '')
        if v_dt:
            cV.number_format = 'yyyy-mm-dd hh:mm'
        cV.alignment = Alignment(horizontal='center', vertical='center')

        # Cell W: Sailed out from Dharamtar Jetty
        cW = ws.cell(r, 23, w_dt if w_dt else '')
        if w_dt:
            cW.number_format = 'yyyy-mm-dd hh:mm'
        cW.alignment = Alignment(horizontal='center', vertical='center')

        # Cell X: Waiting to sail from Dharamtar: =((V2-T2)*24)
        if v_dt and t_dt:
            cX = ws.cell(r, 24, f"=((V{r}-T{r})*24)")
        else:
            cX = ws.cell(r, 24, f'=IF(AND(V{r}<>"",T{r}<>""),((V{r}-T{r})*24),"")')
        cX.number_format = '0.00'
        cX.alignment = Alignment(horizontal='right', vertical='center')

        # Cell Y: RMHS Delays
        cY = ws.cell(r, 25, d_info['rmhs'])
        cY.number_format = '0.00'
        cY.alignment = Alignment(horizontal='right', vertical='center')

        # Cell Z: MBC Shifting
        cZ = ws.cell(r, 26, d_info['shift'])
        cZ.number_format = '0.00'
        cZ.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AA: Jetty Delays
        cAA = ws.cell(r, 27, d_info['jetty'])
        cAA.number_format = '0.00'
        cAA.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AB: Bad Weather
        cAB = ws.cell(r, 28, d_info['bad_wx'])
        cAB.number_format = '0.00'
        cAB.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AC: Total Delay: =SUM(Y2:AB2)
        cAC = ws.cell(r, 29, f"=SUM(Y{r}:AB{r})")
        cAC.number_format = '0.00'
        cAC.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AD: Cleaning Time: =(T2-S2)*24
        if t_dt and s_dt:
            cAD = ws.cell(r, 30, f"=(T{r}-S{r})*24")
        else:
            cAD = ws.cell(r, 30, f'=IF(AND(T{r}<>"",S{r}<>""),(T{r}-S{r})*24,"")')
        cAD.number_format = '0.00'
        cAD.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AE: Net Unloading Time (Gross - Bad Wx) (Hrs): =U2-AB2
        cAE = ws.cell(r, 31, f'=IF(U{r}<>"",U{r}-AB{r},"")')
        cAE.number_format = '0.00'
        cAE.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AF: Net Unloading Time: =(U - Y - Z - AA - AB)
        if t_dt and m_dt:
            cAF = ws.cell(r, 32, f"=(U{r}-Y{r}-Z{r}-AA{r}-AB{r})")
        else:
            cAF = ws.cell(r, 32, f'=IF(U{r}<>"",(U{r}-Y{r}-Z{r}-AA{r}-AB{r}),"")')
        cAF.number_format = '0.00'
        cAF.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AG: Gross TPH: =G/U
        if t_dt and m_dt:
            cAG = ws.cell(r, 33, f"=G{r}/U{r}")
        else:
            cAG = ws.cell(r, 33, f'=IF(AND(U{r}<>"",U{r}>0),G{r}/U{r},0)')
        cAG.number_format = '0.00'
        cAG.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AH: Net Unloading TPH: =G/AF
        if t_dt and m_dt:
            cAH = ws.cell(r, 34, f"=G{r}/AF{r}")
        else:
            cAH = ws.cell(r, 34, f'=IF(AND(AF{r}<>"",AF{r}>0),G{r}/AF{r},0)')
        cAH.number_format = '0.00'
        cAH.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AI: Net Unloading TPH: =G/AF
        if t_dt and m_dt:
            cAI = ws.cell(r, 35, f"=G{r}/AF{r}")
        else:
            cAI = ws.cell(r, 35, f'=IF(AND(AF{r}<>"",AF{r}>0),G{r}/AF{r},0)')
        cAI.number_format = '0.00'
        cAI.alignment = Alignment(horizontal='right', vertical='center')

        # Cell AJ: Route
        route_val = row['route_name'] or row['load_port'] or ''
        cAJ = ws.cell(r, 36, route_val)
        cAJ.alignment = Alignment(horizontal='center', vertical='center')

        # Cell AK: Remarks
        cAK = ws.cell(r, 37, '')
        cAK.alignment = Alignment(horizontal='left', vertical='center')

        # Apply borders and font to all cells in data row
        for col_idx in range(1, 38):
            cell = ws.cell(r, col_idx)
            cell.font = data_font
            cell.border = cell_border

        curr_row += 1

    # Total row at bottom
    bot_row = curr_row
    ws.row_dimensions[bot_row].height = 22
    total_font = Font(name='Calibri', size=10, bold=True, color='000000')
    total_fill = PatternFill('solid', fgColor='E2EFDA')
    double_bottom_border = Border(
        left=thin_side, right=thin_side, top=thin_side,
        bottom=Side(style='double', color='000000')
    )

    for col_idx in range(1, 38):
        cell = ws.cell(bot_row, col_idx)
        cell.font = total_font
        cell.fill = total_fill
        cell.border = double_bottom_border
        cell.alignment = Alignment(horizontal='right', vertical='center')

    ws.cell(bot_row, 1, "TOTAL").alignment = Alignment(horizontal='center', vertical='center')

    if len(records) > 0:
        max_r = bot_row - 1
        # G: BL Qty
        ws.cell(bot_row, 7, f"=SUM(G2:G{max_r})").number_format = '#,##0.00'
        # U: Gross Unloading Time
        ws.cell(bot_row, 21, f"=SUM(U2:U{max_r})").number_format = '#,##0.00'
        # Y to AC: Delays
        for ci in range(25, 30):
            cl = get_column_letter(ci)
            ws.cell(bot_row, ci, f"=SUM({cl}2:{cl}{max_r})").number_format = '#,##0.00'
        # AD: Cleaning Time
        ws.cell(bot_row, 30, f"=SUM(AD2:AD{max_r})").number_format = '#,##0.00'
        # AE: Net Time (Gross - Bad Wx)
        ws.cell(bot_row, 31, f"=SUM(AE2:AE{max_r})").number_format = '#,##0.00'
        # AF: Net Time (Gross - Bad Wx - Shifting - RMHS)
        ws.cell(bot_row, 32, f"=SUM(AF2:AF{max_r})").number_format = '#,##0.00'
        # AG: Overall Gross TPH
        ws.cell(bot_row, 33, f"=IF(U{bot_row}>0,G{bot_row}/U{bot_row},0)").number_format = '0.00'
        # AH: Overall Net TPH (using AF)
        ws.cell(bot_row, 34, f"=IF(AF{bot_row}>0,G{bot_row}/AF{bot_row},0)").number_format = '0.00'
        # AI: Overall Net TPH (using AF)
        ws.cell(bot_row, 35, f"=IF(AF{bot_row}>0,G{bot_row}/AF{bot_row},0)").number_format = '0.00'

        # AutoFilter across columns A:AK
        ws.auto_filter.ref = f"A1:AK{max_r}"
    else:
        ws.auto_filter.ref = "A1:AK1"

    return ws


@bp.route(
    '/api/module/RP01/daily_progress_report_excel',
    methods=['GET', 'POST']
)
@login_required
def daily_progress_report_excel():

    if request.method == 'POST':
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = {}
        report_date = payload.get('report_date')
        barge_status_edits = payload.get('barge_status_edits')
        if not isinstance(barge_status_edits, dict):
            barge_status_edits = {}
    else:
        report_date = request.args.get('report_date')
        barge_status_edits = {}

    if not report_date:
        return jsonify({
            "success": False,
            "message": "Report date required"
        }), 400

    conn = get_db()
    cur = get_cursor(conn)

    try:
        report_dt = datetime.strptime(report_date, "%Y-%m-%d")

        window_end = datetime(
            report_dt.year, report_dt.month, report_dt.day, 8, 0, 0
        )
        window_start = window_end - timedelta(hours=24)
        month_start = report_dt.replace(day=1).date()

        # Excel should show data only up to the day BEFORE
        # the selected report date, same as the UI.
        data_end_date = report_dt.date() - timedelta(days=1)

        # =====================================================
        # STYLES — matched cell-by-cell against the reference
        # workbook (see header comment above for the mapping).
        # =====================================================

        thin = Side(style='thin', color='000000')
        border = Border(left=thin, right=thin, top=thin, bottom=thin)

        yellow_fill = PatternFill('solid', fgColor='FFFF00')
        white_fill = PatternFill('solid', fgColor='FFFFFF')

        center = Alignment(horizontal='center', vertical='center', wrap_text=True)
        left = Alignment(horizontal='left', vertical='center', wrap_text=True)

        title_font = Font(name='Calibri', bold=True, size=16)
        caption_font = Font(name='Calibri', bold=False, size=16)
        value_font = Font(name='Calibri', bold=False, size=12)
        section_font = Font(name='Calibri', bold=True, size=16, color='FF0000')
        delay_font = Font(name='Calibri', bold=True, size=10, color='000000')
        TALL_ROW_HEIGHT = 60
        header_font = Font(name='Calibri', bold=True, size=13)
        data_font = Font(name='Calibri', bold=False, size=11)

        # ---------------------------------------------------
        # W/W Hrs formatting helper (decimal hours -> H:MM:SS)
        # ---------------------------------------------------
        def format_hrs_to_hms(hours):
            if hours is None:
                return ''
            total_seconds = int(round(hours * 3600))
            h = total_seconds // 3600
            m = (total_seconds % 3600) // 60
            s = total_seconds % 60
            return f"{h}:{m:02d}:{s:02d}"

        def _clean_excel_val(v):
            if isinstance(v, str):
                return ILLEGAL_CHARACTERS_RE.sub('', v)
            return v

        def caption(row, col, text, span=1, font=caption_font, fill=white_fill, align=left):
            """Plain (non-highlighted) row/column caption."""
            if span > 1:
                ws.merge_cells(start_row=row, start_column=col,
                                end_row=row, end_column=col + span - 1)
            if isinstance(text, str) and text.strip():
                clean_text = text.strip().replace(',', '')
                try:
                    num_val = float(clean_text)
                    text = int(round(num_val))
                except (ValueError, TypeError):
                    pass
            elif isinstance(text, (float, Decimal)) and not isinstance(text, bool):
                text = int(round(float(text)))
            c = ws.cell(row, col, _clean_excel_val(text) if text not in (None, '') else '')
            c.font = font
            c.alignment = align
            c.fill = fill
            c.border = border
            if isinstance(text, (int, float, Decimal)) and not isinstance(text, bool):
                c.number_format = '#,##0'
            if span > 1:
                for extra in range(col + 1, col + span):
                    ec = ws.cell(row, extra)
                    ec.fill = fill
                    ec.border = border
            return c

        def section(row, col, text, span=1, align=left):
            """Bold red-on-yellow section header."""
            return caption(row, col, text, span=span, font=section_font,
                            fill=yellow_fill, align=align)

        def value(row, col, val, span=1, font=value_font, align=center):
            return caption(row, col, val, span=span, font=font,
                            fill=white_fill, align=align)

        def header(row, col, text, span=1, align=center):
            return caption(row, col, text, span=span, font=header_font,
                            fill=yellow_fill, align=align)

        def data(row, col, val, align=center, span=1, keep_decimal=False, num_format=None):
            if span > 1:
                ws.merge_cells(start_row=row, start_column=col,
                                end_row=row, end_column=col + span - 1)
            if keep_decimal:
                if isinstance(val, str) and val.strip():
                    clean_val = val.strip().replace(',', '')
                    try:
                        val = round(float(clean_val), 2)
                    except (ValueError, TypeError):
                        pass
                elif isinstance(val, (float, Decimal)) and not isinstance(val, bool):
                    val = round(float(val), 2)
            else:
                if isinstance(val, str) and val.strip():
                    clean_val = val.strip().replace(',', '')
                    try:
                        num_val = float(clean_val)
                        val = int(round(num_val))
                    except (ValueError, TypeError):
                        pass
                elif isinstance(val, (float, Decimal)) and not isinstance(val, bool):
                    val = int(round(float(val)))
            c = ws.cell(row, col, _clean_excel_val(val) if val not in (None, '') else '')
            c.font = data_font
            c.alignment = align
            c.fill = white_fill
            c.border = border
            if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
                if num_format:
                    c.number_format = num_format
                elif keep_decimal or isinstance(val, float):
                    c.number_format = '0.00'
                else:
                    c.number_format = '#,##0'
            if span > 1:
                for extra in range(col + 1, col + span):
                    ec = ws.cell(row, extra)
                    ec.fill = white_fill
                    ec.border = border
            return c

        def fmt_dt(dt_value):
            if not dt_value:
                return ''
            if hasattr(dt_value, 'strftime'):
                return dt_value.strftime('%d-%m-%Y %H:%M')
            return _parse_flexible(str(dt_value), '%d-%m-%Y %H:%M')

        def _parse_flexible(raw, out_fmt):
            if not raw:
                return ''
            s = str(raw).replace('T', ' ').strip()
            for f in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
                try:
                    return datetime.strptime(s, f).strftime(out_fmt)
                except ValueError:
                    continue
            try:
                return datetime.strptime(s[:16], '%Y-%m-%d %H:%M').strftime(out_fmt)
            except ValueError:
                return s

        wb = Workbook()
        ws = wb.active
        ws.title = "MIS"

        # =====================================================
        # TITLE BAR
        # =====================================================

        # ws.merge_cells('A1:W1')
        # t = ws.cell(1, 1, 'DAILY REPORT OF JSW DHARAMTAR PORT OPERATIONS')
        # t.font = title_font
        # t.alignment = center
        # t.fill = yellow_fill
        # t.border = border
        # for c in range(2, 24):
        #     cc = ws.cell(1, c)
        #     cc.fill = yellow_fill
        #     cc.border = border
        # caption(1, 24, 'Document No.OPE/0100/F/10', span=6, font=title_font, align=center)
        caption(1, 1, '', span=2)
        caption(1, 3, 'DAILY REPORT OF JSW DHARAMTAR PORT OPERATIONS',
                span=6, font=title_font, fill=yellow_fill, align=center)
        caption(1, 9, 'Document No.OPE/0100/F/10',
                span=3, font=header_font, align=center)

        # =====================================================
        # REPORT DATE + DOCUMENT CONTROL ROW
        # =====================================================

        row_no = 2
        # caption(row_no, 1, 'Report Date :', font=title_font)
        # value(row_no, 16,
        caption(row_no, 1, 'Report Date :', font=header_font, align=center)
        value(row_no, 2,
              report_dt.strftime('%d/%m/%Y') + ' @ 06:00 Hrs',
        #       span=6, align=center)
        # caption(row_no, 22, 'Rev. No: 00', span=2, font=title_font, align=center)
        # caption(row_no, 24, 'Issue No: 01', span=4, font=title_font, align=center)
        # caption(row_no, 28, 'Issue Date:10.12.2022', span=6, font=title_font, align=left)
                span=2, font=header_font, align=center)
        caption(row_no, 4, 'Rev. No: 00', span=2, font=header_font, align=center)
        caption(row_no, 6, 'Issue No: 01', span=3, font=header_font, align=center)
        caption(row_no, 9, 'Issue Date:10.12.2022', span=3, font=header_font, align=center)

        row_no = 3

        # =====================================================
        # STEP 1: VESSEL LIST FOR THIS REPORT WINDOW
        # =====================================================

        vessel_query = """
        SELECT
            lh.id,
            lh.vessel_name,
            vcd.cargo_name,
            vcd.bl_quantity,
            first_anchor.arrived_mfl,
            first_anchor.arrived_mbpt,
            first_anchor.discharge_started,
            last_anchor.discharge_completed AS discharge_commenced
        FROM ldud_header lh
        LEFT JOIN LATERAL (
            SELECT
                STRING_AGG(cargo_name, ' + ' ORDER BY cargo_name) AS cargo_name,
                SUM(bl_qty) AS bl_quantity
            FROM (
                SELECT TRIM(cargo_name) AS cargo_name,
                       SUM(COALESCE(bl_quantity, 0)) AS bl_qty
                FROM vcn_cargo_declaration
                WHERE vcn_id = lh.vcn_id
                GROUP BY TRIM(cargo_name)
            ) cargo
        ) vcd ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                MIN(CASE WHEN anchorage_name ILIKE '%%PLA%%' THEN anchored END) AS arrived_mfl,
                MIN(CASE WHEN anchorage_name NOT ILIKE '%%PLA%%' THEN anchored END) AS arrived_mbpt,
                MIN(discharge_started) AS discharge_started
            FROM ldud_anchorage
            WHERE ldud_id = lh.id
        ) first_anchor ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM ldud_anchorage x
                        WHERE x.ldud_id = lh.id
                        AND x.discharge_started IS NOT NULL
                        AND x.discharge_commenced IS NULL
                    ) THEN NULL
                    ELSE MAX(discharge_commenced)
                END AS discharge_completed
            FROM ldud_anchorage
            WHERE ldud_id = lh.id
        ) last_anchor ON TRUE
        WHERE
            first_anchor.discharge_started IS NOT NULL
            AND first_anchor.discharge_started < %s
            AND (
                last_anchor.discharge_completed IS NULL
                OR last_anchor.discharge_completed >= %s
                OR EXISTS (
                    SELECT 1 FROM ldud_barge_lines b
                    WHERE b.ldud_id = lh.id
                    AND (b.completed_discharge_berth IS NULL OR b.cast_off_berth IS NULL)
                )
            )
        ORDER BY first_anchor.discharge_started, lh.id
        """

        cur.execute(vessel_query, (window_end, window_start))
        vessels = cur.fetchall()
        vessel_ids = [v['id'] for v in vessels]

        # ---------------- TOTAL DISCHARGE PER DAY (matches monthly_cargo_report) ----------------
        cur.execute("""
            SELECT
                TRIM(start_time)::date AS report_day,
                COALESCE(SUM(quantity), 0) AS total_mv
            FROM ldud_vessel_operations
            WHERE NULLIF(TRIM(start_time), '') IS NOT NULL
            AND quantity IS NOT NULL
            GROUP BY TRIM(start_time)::date
            ORDER BY TRIM(start_time)::date
        """)

        day_total_map = {
            r["report_day"].strftime("%d-%m-%Y"): float(r["total_mv"] or 0)
            for r in cur.fetchall()
        }

        def total_mv_for(dt_value):
            """Look up Total MV from ldud_vessel_operations for the date."""
            if not dt_value:
                return ''

            if hasattr(dt_value, 'strftime'):
                day_key = dt_value.strftime('%d-%m-%Y')
            else:
                day_key = _parse_flexible(
                    str(dt_value),
                    '%d-%m-%Y'
                )

            val = day_total_map.get(day_key)

            return val if val is not None else ''
        # =====================================================
        # W/W HRS DEDUCTIONS: Mother Vessel Agent / Force Majeure / MBP
        # Same logic as monthly_cargo_report — ldud_delays has no FK
        # to vessel_delay_types, so join on name (TRIMmed/LOWERed).
        #   MOTHER VESSEL ACCOUNT -> "Mother Vessel Agent"
        #   FORCE MAJEURE         -> "Force Majeure"
        #   MbPT                  -> "MBP"
        # =====================================================

        delay_map = {}  # { ldud_id: [ (start_dt, end_dt, crane_count), ... ] }

        if vessel_ids:
            cur.execute("""
                SELECT
                    d.ldud_id,
                    d.start_datetime,
                    d.end_datetime,
                    d.crane_number,
                    vdt.type AS delay_type
                FROM ldud_delays d
                JOIN vessel_delay_types vdt
                    ON TRIM(LOWER(vdt.name)) = TRIM(LOWER(d.delay_name))
                WHERE d.ldud_id = ANY(%s)
                AND vdt.type IN ('MOTHER VESSEL ACCOUNT', 'FORCE MAJEURE', 'MbPT')
                AND d.start_datetime IS NOT NULL
                AND d.end_datetime IS NOT NULL
            """, (vessel_ids,))

            for r in cur.fetchall():

                try:
                    d_start = datetime.fromisoformat(r["start_datetime"])
                    d_end = datetime.fromisoformat(r["end_datetime"])
                except (ValueError, TypeError):
                    continue

                crane_text = (r["crane_number"] or "").strip()

                if crane_text:
                    crane_count = len(
                        [x for x in crane_text.split(",") if x.strip()]
                    )
                else:
                    crane_count = 0

                delay_map.setdefault(
                    r["ldud_id"],
                    []
                ).append(
                    (
                        d_start,
                        d_end,
                        crane_count
                    )
                )

        def compute_ww_hours(ldud_id, discharge_started, discharge_completed, day_label):
            """Gross hours for the 8am(day_label)->8am(day_label+1) window,
            clipped to [discharge_started, discharge_completed or ongoing],
            minus overlapping Mother Vessel Agent / Force Majeure / MBP delay time,
            with crane-count weighting (matches monthly_cargo_report)."""
            if discharge_started is None:
                return None

            day_win_start = datetime.strptime(day_label, "%d-%m-%Y").replace(
                hour=8, minute=0, second=0, microsecond=0
            )
            day_win_end = day_win_start + timedelta(hours=24)

            gross_start = max(discharge_started, day_win_start)
            gross_end = min(discharge_completed, day_win_end) if discharge_completed else day_win_end

            gross_hours = max((gross_end - gross_start).total_seconds() / 3600, 0)
            gross_hours = min(gross_hours, 24)

            deduction_hours = 0
            for delay_start, delay_end, crane_count in delay_map.get(ldud_id, []):
                clip_start = max(delay_start, day_win_start)
                clip_end = min(delay_end, day_win_end)
                overlap_hours = (clip_end - clip_start).total_seconds() / 3600

                if overlap_hours <= 0:
                    continue

                if crane_count == 1:
                    adjusted_hours = overlap_hours / 4
                elif crane_count == 2:
                    adjusted_hours = overlap_hours / 2
                elif crane_count == 3:
                    adjusted_hours = overlap_hours * 3 / 4
                else:  # 4 cranes (or crane_count == 0 / unspecified)
                    adjusted_hours = overlap_hours

                deduction_hours += adjusted_hours

            # Do not allow deduction greater than gross working hours
            deduction_hours = min(deduction_hours, gross_hours)

            return max(gross_hours - deduction_hours, 0)

        # =====================================================
        # VESSEL DAILY GRID
        # =====================================================

        row_labels = [
            'Vessel Name', 'Cargo / Source', 'B/L QTY.(MT) ',
            'Arrived at MFL', 'Arrived at MbPT', 'Discharge Commenced ',
            'Pre-Berthing Delay', 'Discharge Completed '
        ]

        VESSEL_BLOCK_WIDTH = 3

        grid_start = row_no
        for i, label in enumerate(row_labels):
            caption(grid_start + i, 1, label, span=2)

        col = 3
        vessel_col_map = {}
        for v in vessels:
            vessel_col_map[v['id']] = col

            arrival_for_delay = v['arrived_mfl'] or v['arrived_mbpt']
            pre_delay = ''
            if v['discharge_started'] and arrival_for_delay:
                hrs = round((v['discharge_started'] - arrival_for_delay).total_seconds() / 3600, 2)
                hrs = max(hrs, 0)
                pre_delay = f"{hrs} Hrs"

            discharge_completed_disp = ''
            if v['discharge_commenced'] and window_start <= v['discharge_commenced'] < window_end:
                discharge_completed_disp = fmt_dt(v['discharge_commenced'])

            bl_qty_val = ''
            if v['bl_quantity'] is not None and v['bl_quantity'] != '':
                try:
                    bl_qty_val = float(v['bl_quantity'])
                    if bl_qty_val.is_integer():
                        bl_qty_val = int(bl_qty_val)
                except (ValueError, TypeError):
                    bl_qty_val = v['bl_quantity']

            values = [
                v['vessel_name'] or '',
                v['cargo_name'] or '',
                bl_qty_val,
                fmt_dt(v['arrived_mfl']),
                fmt_dt(v['arrived_mbpt']),
                fmt_dt(v['discharge_started']),
                pre_delay,
                discharge_completed_disp,
            ]

            for r_off, v2 in enumerate(values):
                value(grid_start + r_off, col, v2, span=VESSEL_BLOCK_WIDTH)

            col += VESSEL_BLOCK_WIDTH

        # Blank 3-cell column after last vessel
        empty_col = col
        for r_off in range(len(row_labels)):
            value(grid_start + r_off, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        row_no = grid_start + len(row_labels) + 1

        # =====================================================
        # STEP 2: DAILY CARGO QUANTITY PER VESSEL
        # =====================================================

        daily_query = """
        SELECT
            lh.id AS ldud_id,
            TRIM(vcd.cargo_name) AS cargo_name,
            TO_CHAR(DATE(lco.start_time), 'DD-MM-YYYY') AS day_label,
            DATE(lco.start_time) AS cargo_date,
            COALESCE(SUM(lco.quantity), 0) AS total_qty
        FROM ldud_header lh
        JOIN vcn_cargo_declaration vcd ON vcd.vcn_id = lh.vcn_id
        LEFT JOIN LATERAL (
            SELECT
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM ldud_anchorage x
                        WHERE x.ldud_id = lh.id
                        AND x.discharge_started IS NOT NULL
                        AND x.discharge_commenced IS NULL
                    ) THEN NULL
                    ELSE MAX(discharge_commenced)
                END AS discharge_completed
            FROM ldud_anchorage
            WHERE ldud_id = lh.id
        ) last_anchor ON TRUE
        LEFT JOIN ldud_vessel_operations lco
            ON lco.ldud_id = lh.id
            AND LOWER(TRIM(lco.cargo_name)) = LOWER(TRIM(vcd.cargo_name))
            AND DATE(lco.start_time) <= %s::date
            AND (
                last_anchor.discharge_completed IS NULL
                OR DATE(lco.start_time) <= DATE(last_anchor.discharge_completed)
            )
        WHERE lh.id = ANY(%s)
        GROUP BY lh.id, TRIM(vcd.cargo_name), DATE(lco.start_time)
        ORDER BY DATE(lco.start_time)
        """

        daily_by_vessel = {v['id']: {} for v in vessels}

        if vessel_ids:
            cur.execute(
                daily_query,
                (
                    data_end_date.strftime('%Y-%m-%d'),
                    vessel_ids
                )
            )
            for r in cur.fetchall():
                if not r['day_label']:
                    continue
                day = r['day_label']
                qty = float(r['total_qty'] or 0)
                if not qty:
                    continue
                bucket = daily_by_vessel.setdefault(r['ldud_id'], {})
                entry = bucket.setdefault(day, {'qty': 0.0, 'cargoes': []})
                entry['qty'] += qty
                cname = r['cargo_name'] or ''
                if cname and cname not in entry['cargoes']:
                    entry['cargoes'].append(cname)

        raw_days_set = {d for bucket in daily_by_vessel.values() for d in bucket}

        raw_days = sorted(
            raw_days_set,
            key=lambda s: datetime.strptime(s, '%d-%m-%Y')
        )
        if raw_days:
            start_dt = datetime.strptime(raw_days[0], '%d-%m-%Y').date()
            end_dt = datetime.strptime(raw_days[-1], '%d-%m-%Y').date()
            all_days = []
            curr_dt = start_dt
            while curr_dt <= end_dt:
                all_days.append(curr_dt.strftime('%d-%m-%Y'))
                curr_dt += timedelta(days=1)
        else:
            all_days = []

        # =====================================================
        # DATE / DAY MATRIX
        # =====================================================

        matrix_header_row = row_no
        section(matrix_header_row, 1, 'Date / Day')
        header(matrix_header_row, 2, 'Total MV Disch')

        for v in vessels:
            c = vessel_col_map[v['id']]
            header(matrix_header_row, c, 'Cargo / Source')
            header(matrix_header_row, c + 1, 'Qty in MT')
            header(matrix_header_row, c + 2, 'W/W Hrs.')

        header(matrix_header_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        matrix_row = matrix_header_row + 1
        vessel_totals = {v['id']: 0.0 for v in vessels}
        vessel_ww_totals = {v['id']: 0.0 for v in vessels}  # decimal hours, for TOTAL + Avg rows

        for i, day in enumerate(all_days, start=1):
            caption(matrix_row, 1, f"{day}/{i:02d}", align=left)

            for v in vessels:
                c = vessel_col_map[v['id']]
                entry = daily_by_vessel.get(v['id'], {}).get(day)
                qty = entry['qty'] if entry else 0
                cargo_text = ' + '.join(entry['cargoes']) if entry and entry.get('cargoes') else (v.get('cargo_name') or '')
                if qty:
                    data(matrix_row, c, cargo_text, align=left)
                    data(matrix_row, c + 1, qty)
                    vessel_totals[v['id']] += qty
                else:
                    data(matrix_row, c, cargo_text if cargo_text else '', align=left)
                    data(matrix_row, c + 1, 0)

                # W/W Hrs — clipped to this day's 8am->8am window,
                # minus Mother Vessel Agent / Force Majeure / MBP delay time.
                ww_hours = compute_ww_hours(
                    v['id'], v['discharge_started'], v['discharge_commenced'], day
                )
                if ww_hours and ww_hours > 0:
                    data(matrix_row, c + 2, format_hrs_to_hms(ww_hours))
                    vessel_ww_totals[v['id']] += ww_hours
                else:
                    data(matrix_row, c + 2, '')

            data(matrix_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

            # Total MV Disch — port-wide total from lueu_lines for this
            # date, same source as monthly_cargo_report's day_total_map
            # (NOT a sum of the vessel columns shown in this sheet).
            data(matrix_row, 2, day_total_map.get(day, 0))
            matrix_row += 1

        # =====================================================
        # TOTAL ROW
        # =====================================================

        # # IMPORTANT:
        # # Column B (Total MV Disch) must remain BLANK.
        # # TOTAL is shown only under each vessel.

        # caption(
        #     matrix_row,
        #     2,
        #     '',
        #     font=header_font
        # )

        for v in vessels:

            c = vessel_col_map[v['id']]

            # TOTAL under vessel
            header(
                matrix_row,
                c,
                'TOTAL'
            )

            # Total quantity for vessel
            data(
                matrix_row,
                c + 1,
                vessel_totals[v['id']]
            )

            # Total W/W hours
            total_ww = vessel_ww_totals[v['id']]

            data(
                matrix_row,
                c + 2,
                format_hrs_to_hms(total_ww)
                if total_ww > 0
                else ''
            )

        data(matrix_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        matrix_row += 1


        # =====================================================
        # BALANCE ON BOARD
        # =====================================================

        # # Keep column B BLANK
        # caption(
        #     matrix_row,
        #     2,
        #     '',
        #     font=header_font
        # )

        for v in vessels:

            c = vessel_col_map[v['id']]

            bl_qty = float(
                v['bl_quantity'] or 0
            )

            balance = max(
                bl_qty - vessel_totals[v['id']],
                0
            )

            # Label under vessel
            header(
                matrix_row,
                c,
                'Balance on Board'
            )

            # Balance value
            data(
                matrix_row,
                c + 1,
            #     balance
            # )

            # data(
            #     matrix_row,
            #     c + 2,
            #     ''
                            balance,
                span=2
            )
            

        data(matrix_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        matrix_row += 1


        # =====================================================
        # AVG DISCHARGE RATE PWWD
        # =====================================================

        # Keep column B BLANK
        # caption(
        #     matrix_row,
        #     2,
        #     '',
        #     font=header_font
        # )

        for v in vessels:

            c = vessel_col_map[v['id']]

            # Label under vessel
            header(
                matrix_row,
                c,
                'Avg Discharge Rate PWWD'
            )

            total_ww = vessel_ww_totals[v['id']]

            if total_ww > 0:

                avg_rate = round(
                    (vessel_totals[v['id']] / total_ww),
                    2
                ) * 24

            else:

                avg_rate = ''

            # Value
            data(
                matrix_row,
                c + 1,
            #     avg_rate
            # )

            # data(
            #     matrix_row,
            #     c + 2,
            #     ''
            avg_rate,
                span=2
            )

        data(matrix_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        matrix_row += 1


        # =====================================================
        # HOOKS AVAILABLE
        # =====================================================

        # # Keep column B BLANK
        # caption(
        #     matrix_row,
        #     2,
        #     '',
        #     font=header_font
        # )

        for v in vessels:

            c = vessel_col_map[v['id']]

            # Label under vessel
            header(
                matrix_row,
                c,
                'Hooks Available'
            )

            data(
                matrix_row,
                c + 1,
            #     v.get('hooks_available') or 4
            # )

            # data(
            #     matrix_row,
            #     c + 2,
            #     ''
            v.get('hooks_available') or 4,
                span=2
            )

        data(matrix_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        matrix_row += 1
        # =====================================================
        # DELAYS (per vessel) — display block, unrelated to the
        # W/W deduction math above (this shows ALL delay types,
        # not just the three deducted ones).
        # =====================================================

        delay_query = """
        SELECT
            ld.ldud_id,
            COALESCE(ld.delay_name, '') AS delay_name,
            COALESCE(ld.crane_number, 'All') AS crane_number,
            SUM(COALESCE(ld.total_time_mins, 0)) AS total_mins
        FROM ldud_delays ld
        WHERE ld.ldud_id = ANY(%s)
        AND TO_TIMESTAMP(ld.start_datetime, 'YYYY-MM-DD"T"HH24:MI') < %s
        AND (
            ld.end_datetime IS NULL
            OR TO_TIMESTAMP(ld.end_datetime, 'YYYY-MM-DD"T"HH24:MI') >= %s
        )
        GROUP BY ld.ldud_id, ld.delay_name, ld.crane_number
        ORDER BY ld.ldud_id, ld.delay_name, ld.crane_number
        """

        delay_text_by_vessel = {v['id']: [] for v in vessels}

        if vessel_ids:
            cur.execute(delay_query, (vessel_ids, window_end, window_start))
            grouped = {}
            for r in cur.fetchall():
                key = (r['ldud_id'], r['delay_name'])
                grouped.setdefault(key, []).append(
                    f"Crane {r['crane_number']} : "
                    f"{int(r['total_mins']) // 60} Hrs {int(r['total_mins']) % 60} Mins"
                )
            for (ldud_id, delay_name), parts in grouped.items():
                if delay_name:
                    delay_text_by_vessel[ldud_id].append(
                        f"{delay_name} :  " + "  ".join(parts) + "."
                    )

        for v in vessels:
            c = vessel_col_map[v['id']]
            ws.merge_cells(start_row=matrix_row, start_column=c,
                            end_row=matrix_row, end_column=c + VESSEL_BLOCK_WIDTH - 1)
            text = "\n".join(delay_text_by_vessel[v['id']]) or ''
            cell = ws.cell(matrix_row, c, text)
            cell.font = delay_font
            cell.alignment = left
            cell.fill = yellow_fill
            cell.border = border
            for extra in range(c + 1, c + VESSEL_BLOCK_WIDTH):
                ec = ws.cell(matrix_row, extra)
                ec.fill = yellow_fill
                ec.border = border

        header(matrix_row, empty_col, '', span=VESSEL_BLOCK_WIDTH)

        ws.row_dimensions[matrix_row].height = TALL_ROW_HEIGHT

        matrix_row += 1

        row_no = matrix_row

        # =====================================================
        # MOTHER VESSEL NAME ROW — section header (red/yellow)
        # =====================================================

        tall_block_start = row_no

        section(row_no, 1, 'Mother Vessel Name', span=2)
        for i, v in enumerate(vessels, start=1):
            c = vessel_col_map[v['id']]
            data(row_no, c, f'Vessel # {i} :', align=left)
            ws.merge_cells(start_row=row_no, start_column=c + 1,
                            end_row=row_no, end_column=c + VESSEL_BLOCK_WIDTH - 1)
            value(row_no, c + 1, v['vessel_name'] or '', span=VESSEL_BLOCK_WIDTH - 1, align=left)
        data(row_no, empty_col, '', span=VESSEL_BLOCK_WIDTH)
        row_no += 1

        # =====================================================
        # BARGE STATUS
        # =====================================================

        barge_status_rows = [
            ('At Jetty -Under Discharge / Loading', 'at_jetty'),
            ('At Jetty - Waiting for Discharge', 'waiting_discharge'),
            ('At R-19 - Waiting (Loaded)', 'r19_waiting_loaded'),
            ('In transit - From MV/Gull to Jetty (Loaded )', None),
            ('At Gull - Waiting (Loaded)', 'at_gull_loaded'),
            ('Under Loading at MV', 'under_loading'),
            ('Waiting for loading', 'waiting_loading'),
            ('Waiting at Jetty- Empty', 'waiting_empty_jetty'),
            ('Empty at Gull / R-19', 'empty_at_gull_r19'),
            ('In transit - from Jetty to  MV', 'in_transit_jetty_to_mv'),
            ('Breakdown / Off Hired/ Coastal', 'breakdown'),
            ('Remarks', 'remarks'),
        ]

        barge_stats = {
            lid: {
                'at_jetty': [], 'waiting_discharge': [], 'waiting_empty_jetty': [],
                'at_gull_loaded': [], 'under_loading': [], 'waiting_loading': [],
                'in_transit_jetty_to_mv': [], 'breakdown': [], 'remarks': [],
            }
            for lid in vessel_ids
        }

        if vessel_ids:
            ws_str = window_start.strftime('%Y-%m-%dT%H:%M')
            cur.execute("""
                SELECT
                    b.ldud_id, b.barge_name,
                    b.along_side_vessel, b.commenced_loading, b.completed_loading,
                    b.cast_off_mv, b.along_side_berth, b.commence_discharge_berth,
                    b.completed_discharge_berth, b.cast_off_berth, b.cast_off_port
                FROM ldud_barge_lines b
                WHERE b.ldud_id = ANY(%s)
                AND (b.cast_off_port IS NULL OR b.cast_off_port > %s)
            """, (vessel_ids, ws_str))

            for r in cur.fetchall():
                bn = (r['barge_name'] or '').strip()
                if not bn:
                    continue
                if r['cast_off_port']:
                    status = None
                elif r['completed_discharge_berth'] and not r['cast_off_berth']:
                    status = 'waiting_empty_jetty'
                elif r['commence_discharge_berth'] and not r['cast_off_berth']:
                    status = 'at_jetty'
                elif r['along_side_berth'] and not r['commence_discharge_berth']:
                    status = 'waiting_discharge'
                elif r['cast_off_mv'] and not r['along_side_berth']:
                    status = 'at_gull_loaded'
                elif r['commenced_loading'] and not r['completed_loading']:
                    status = 'under_loading'
                elif r['along_side_vessel'] and not r['commenced_loading']:
                    status = 'waiting_loading'
                else:
                    status = None
                if status:
                    barge_stats[r['ldud_id']][status].append(bn)

        EDITABLE_BARGE_KEYS = {
            'waiting_loading',
            'waiting_empty_jetty',
            'waiting_discharge',
            'r19_waiting_loaded',
            'empty_at_gull_r19',
            'in_transit_jetty_to_mv',
            'breakdown',
            'remarks',
        }

        def _format_mbc_entry(r):
            name = (r.get('mbc_name') or '').strip()
            cargo = (r.get('cargo_name') or '').strip()
            bal = max(0.0, float(r.get('balance_qty') or 0))
            bal_str = str(int(round(bal))) if abs(bal - round(bal)) < 0.001 else f"{bal:.2f}"
            if cargo:
                return f"{name} [{cargo} - {bal_str}]"
            return f"{name} [{bal_str}]"

        # Fetch active MBCs for the blank column in Barge Status
        cur.execute("""
            WITH actual AS (
                SELECT source_id, SUM(COALESCE(quantity,0)) AS actual_qty
                FROM lueu_lines
                WHERE source_type = 'MBC'
                  AND is_deleted IS NOT TRUE
                GROUP BY source_id
            )
            SELECT DISTINCT ON (UPPER(TRIM(h.mbc_name)))
                h.id,
                TRIM(h.mbc_name) AS mbc_name,
                COALESCE(TRIM(h.cargo_name), '') AS cargo_name,
                COALESCE(h.bl_quantity, 0) AS bl_quantity,
                COALESCE(a.actual_qty, 0) AS actual_qty,
                (COALESCE(h.bl_quantity, 0) - COALESCE(a.actual_qty, 0)) AS balance_qty,
                d.vessel_arrival_port,
                d.unloading_commenced,
                d.unloading_completed,
                d.vessel_cast_off
            FROM mbc_discharge_port_lines d
            JOIN mbc_header h ON h.id = d.mbc_id
            LEFT JOIN actual a ON a.source_id = h.id
            WHERE COALESCE(TRIM(h.mbc_name), '') <> ''
              AND h.id <> 374
            ORDER BY UPPER(TRIM(h.mbc_name)), d.id DESC
        """)
        mbc_trips = cur.fetchall()

        # Under Discharge: Unloading commenced is PRESENT, unloading completed is ABSENT
        mbc_under_discharge = [
            _format_mbc_entry(r) for r in mbc_trips
            if (r.get('unloading_commenced') or '').strip()
            and not (r.get('unloading_completed') or '').strip()
            and not (r.get('vessel_cast_off') or '').strip()
        ]

        # Waiting for Discharge: Arrived at jetty is PRESENT, unloading commenced is ABSENT
        mbc_waiting_discharge = [
            _format_mbc_entry(r) for r in mbc_trips
            if (r.get('vessel_arrival_port') or '').strip()
            and not (r.get('unloading_commenced') or '').strip()
            and not (r.get('unloading_completed') or '').strip()
            and not (r.get('vessel_cast_off') or '').strip()
            and float(r.get('balance_qty') or 0) > 0
        ]

        # Also check export load port lines for loading commenced
        cur.execute("""
            WITH actual AS (
                SELECT source_id, SUM(COALESCE(quantity,0)) AS actual_qty
                FROM lueu_lines
                WHERE source_type = 'MBC'
                  AND is_deleted IS NOT TRUE
                GROUP BY source_id
            )
            SELECT DISTINCT ON (UPPER(TRIM(h.mbc_name)))
                h.id,
                TRIM(h.mbc_name) AS mbc_name,
                COALESCE(TRIM(h.cargo_name), '') AS cargo_name,
                COALESCE(h.bl_quantity, 0) AS bl_quantity,
                COALESCE(a.actual_qty, 0) AS actual_qty,
                (COALESCE(h.bl_quantity, 0) - COALESCE(a.actual_qty, 0)) AS balance_qty,
                e.arrived_at_port,
                e.loading_commenced,
                e.loading_completed,
                e.cast_off_from_berth
            FROM mbc_export_load_port_lines e
            JOIN mbc_header h ON h.id = e.mbc_id
            LEFT JOIN actual a ON a.source_id = h.id
            WHERE COALESCE(TRIM(h.mbc_name), '') <> ''
              AND h.id <> 374
            ORDER BY UPPER(TRIM(h.mbc_name)), e.id DESC
        """)
        for r in cur.fetchall():
            entry = _format_mbc_entry(r)
            if (r.get('loading_commenced') or '').strip() and not (r.get('loading_completed') or '').strip() and not (r.get('cast_off_from_berth') or '').strip():
                if entry not in mbc_under_discharge:
                    mbc_under_discharge.append(entry)

        remarks_row_no = None

        mbc_edits = barge_status_edits.get('mbc')
        if not isinstance(mbc_edits, dict):
            mbc_edits = {}

        for label, key in barge_status_rows:
            caption(row_no, 1, label, span=2)
            for v in vessels:
                c = vessel_col_map[v['id']]
                ws.merge_cells(start_row=row_no, start_column=c,
                                end_row=row_no, end_column=c + VESSEL_BLOCK_WIDTH - 1)

                text = None

                if key in EDITABLE_BARGE_KEYS:
                    v_edits = (
                        barge_status_edits.get(str(v['id']))
                        or barge_status_edits.get(v['id'])
                    )
                    if not isinstance(v_edits, dict):
                        v_edits = {}
                    if key in v_edits:
                        text = v_edits[key]
                    elif key is not None:
                        computed = barge_stats.get(v['id'], {}).get(key, [])
                        text = ' + '.join(computed) if computed else None
                elif key is not None:
                    computed = barge_stats.get(v['id'], {}).get(key, [])
                    text = ' + '.join(computed) if computed else None

                data(row_no, c, text if text else '', align=left, span=VESSEL_BLOCK_WIDTH)

            mbc_val = ''
            if key == 'at_jetty':
                mbc_val = (
                    mbc_edits.get(key)
                    or ('\n'.join(mbc_under_discharge) if mbc_under_discharge else '')
                )
            elif key == 'waiting_discharge':
                mbc_val = (
                    mbc_edits.get(key)
                    or ('\n'.join(mbc_waiting_discharge) if mbc_waiting_discharge else '')
                )
            elif key in EDITABLE_BARGE_KEYS and mbc_edits.get(key):
                mbc_val = mbc_edits.get(key)

            data(row_no, empty_col, mbc_val, align=left, span=VESSEL_BLOCK_WIDTH)

            if key == 'remarks':
                remarks_row_no = row_no

            row_no += 1

        tall_block_end = row_no - 1
        for r in range(tall_block_start, tall_block_end + 1):
            ws.row_dimensions[r].height = TALL_ROW_HEIGHT

        if remarks_row_no:
            last_col = empty_col + VESSEL_BLOCK_WIDTH - 1
            for c2 in range(1, last_col + 1):
                ws.cell(row=remarks_row_no, column=c2).fill = yellow_fill
            ws.row_dimensions[remarks_row_no].height = 20

        row_no += 1

        # =====================================================
        # CARGO TYPE WISE DISCHARGE
        # =====================================================

        data_date_obj = report_dt - timedelta(days=1)
        data_date = data_date_obj.strftime("%Y-%m-%d")
        cargo_month_start = data_date_obj.replace(day=1).strftime("%Y-%m-%d")

        fy_start_year = data_date_obj.year if data_date_obj.month >= 4 else data_date_obj.year - 1
        fy_start = f"{fy_start_year}-04-01"
        historic_cutoff = f"{fy_start_year}-04-30"
        live_start = f"{fy_start_year}-05-01"

        EQUIP_EXPR = """
            CASE TRIM(equipment_name)
                WHEN 'Barge Unloader 1' THEN 'BUL-01'
                WHEN 'Barge Unloader 2' THEN 'BUL-02'
                ELSE COALESCE(TRIM(equipment_name), 'Others')
            END
        """

        def cat_key(ctype, ccat):
            return f"{ctype}||{ccat}"

        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category
            FROM vessel_cargo vc
            GROUP BY vc.cargo_type, vc.cargo_category
            ORDER BY vc.cargo_type, vc.cargo_category
        """)
        master_cargo_rows = cur.fetchall()

        cur.execute(f"""
            SELECT DISTINCT {EQUIP_EXPR} AS equipment
            FROM lueu_lines
            WHERE is_deleted IS NOT TRUE
            ORDER BY 1
        """)
        master_equipment_rows = cur.fetchall()

        cur.execute(f"""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                {EQUIP_EXPR.replace('equipment_name', 'lbl.equipment_name')} AS equipment,
                SUM(lbl.quantity) AS day_qty
            FROM lueu_lines lbl
            LEFT JOIN vessel_cargo vc
                ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(lbl.cargo_name))
            WHERE lbl.is_deleted IS NOT TRUE
              AND lbl.quantity IS NOT NULL
              AND lbl.entry_date::date = %(data_date)s::date
            GROUP BY vc.cargo_type, vc.cargo_category, {EQUIP_EXPR.replace('equipment_name', 'lbl.equipment_name')}
        """, {"data_date": data_date})
        cargo_day_rows = cur.fetchall()

        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                SUM(COALESCE(h.quantity, 0)) AS historic_total
            FROM rp01_historical_lueu h
            LEFT JOIN vessel_cargo vc
                ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(h.cargo_name))
            WHERE h.quantity IS NOT NULL
              AND h.entry_date BETWEEN %(fy_start)s::date AND %(historic_cutoff)s::date
            GROUP BY vc.cargo_type, vc.cargo_category
        """, {"fy_start": fy_start, "historic_cutoff": historic_cutoff})
        cargo_historic_rows = cur.fetchall()

        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                SUM(COALESCE(lbl.quantity, 0)) AS live_fy_total,
                SUM(CASE WHEN lbl.entry_date::date BETWEEN %(month_start)s::date AND %(data_date)s::date
                    THEN COALESCE(lbl.quantity, 0) ELSE 0 END) AS month_total
            FROM lueu_lines lbl
            LEFT JOIN vessel_cargo vc
                ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(lbl.cargo_name))
            WHERE lbl.is_deleted IS NOT TRUE
              AND lbl.quantity IS NOT NULL
              AND lbl.entry_date::date BETWEEN %(live_start)s::date AND %(data_date)s::date
            GROUP BY vc.cargo_type, vc.cargo_category
        """, {"live_start": live_start, "data_date": data_date, "month_start": cargo_month_start})
        cargo_live_rows = cur.fetchall()

        # ---------------------------------------------------------------
        # Per-equipment totals (day / month), summed across ALL cargo
        # types. Same query as barge_discharge_report() uses to feed
        # the UI's "Total" / "Total - This Month" columns.
        # ---------------------------------------------------------------
        cur.execute(f"""
            SELECT
                {EQUIP_EXPR} AS equipment,
                SUM(CASE WHEN entry_date::date = %(data_date)s::date
                    THEN quantity ELSE 0 END) AS day_total,
                SUM(CASE WHEN entry_date::date BETWEEN %(month_start)s::date AND %(data_date)s::date
                    THEN quantity ELSE 0 END) AS month_total
            FROM lueu_lines
            WHERE is_deleted IS NOT TRUE AND quantity IS NOT NULL
            GROUP BY {EQUIP_EXPR}
        """, {"data_date": data_date, "month_start": cargo_month_start})
        cargo_equipment_totals_rows = cur.fetchall()

        # ---------------------------------------------------------------
        # PRIOR-FY category weights only (entry_date < live_start) — used
        # ONLY as a distribution shape to split the hardcoded baseline
        # (FY2012-13 through FY2025-2026) proportionally across each
        # cargo_type's individual categories. Same query as
        # barge_discharge_report().
        # ---------------------------------------------------------------
        cur.execute("""
            SELECT
                COALESCE(vc.cargo_type, 'Others') AS cargo_type,
                COALESCE(vc.cargo_category, 'Others') AS cargo_category,
                SUM(COALESCE(l.quantity, 0)) AS weight_total
            FROM lueu_lines l
            LEFT JOIN vessel_cargo vc
                ON UPPER(TRIM(vc.cargo_name)) = UPPER(TRIM(l.cargo_name))
            WHERE l.is_deleted IS NOT TRUE
              AND l.quantity IS NOT NULL
              AND NULLIF(BTRIM(l.entry_date), '') IS NOT NULL
              AND TO_DATE(BTRIM(l.entry_date), 'YYYY-MM-DD') < %(live_start)s::date
            GROUP BY vc.cargo_type, vc.cargo_category
        """, {"live_start": live_start})
        cargo_cumulative_rows = cur.fetchall()

        cargo_hierarchy = {}
        for r in master_cargo_rows:
            ctype = r['cargo_type']
            ccat = r['cargo_category']
            cargo_hierarchy.setdefault(ctype, [])
            if ccat not in cargo_hierarchy[ctype]:
                cargo_hierarchy[ctype].append(ccat)

        PRIORITY_ORDER = ['IBRM', 'CBRM', 'FLUXES', 'CLINKER', 'SLAG']

        def priority_sort_key(name):
            normalized = (name or '').strip().upper()
            if normalized in PRIORITY_ORDER:
                return (0, PRIORITY_ORDER.index(normalized))
            return (1, normalized)

        cargo_hierarchy = dict(
            sorted(cargo_hierarchy.items(), key=lambda item: priority_sort_key(item[0]))
        )

        for ctype in cargo_hierarchy:
            cargo_hierarchy[ctype].sort(key=priority_sort_key)

        all_keys = [cat_key(r['cargo_type'], r['cargo_category']) for r in master_cargo_rows]

        equipment_rows = {}
        for r in master_equipment_rows:
            equipment_rows[r['equipment']] = {k: 0 for k in all_keys}

        for r in cargo_day_rows:
            equip = r['equipment']
            key = cat_key(r['cargo_type'], r['cargo_category'])
            equipment_rows.setdefault(equip, {k: 0 for k in all_keys})
            equipment_rows[equip][key] = int(r['day_qty'] or 0)

        # ---------------------------------------------------------------
        # Per-equipment Total / Total-This-Month, seeded with the full
        # equipment list (zeros) same as barge_discharge_report().
        # ---------------------------------------------------------------
        equipment_totals = {r['equipment']: {"total_day": 0, "total_month": 0} for r in master_equipment_rows}
        for r in cargo_equipment_totals_rows:
            equipment_totals[r['equipment']] = {
                "total_day": int(r['day_total'] or 0),
                "total_month": int(r['month_total'] or 0),
            }

        historic_totals = {}
        for r in cargo_historic_rows:
            key = cat_key(r['cargo_type'], r['cargo_category'])
            historic_totals[key] = int(r['historic_total'] or 0)

        month_totals = {}
        year_totals = {}
        for r in cargo_live_rows:
            key = cat_key(r['cargo_type'], r['cargo_category'])
            month_totals[key] = int(r['month_total'] or 0)
            live_fy = int(r['live_fy_total'] or 0)
            hist = historic_totals.get(key, 0)
            year_totals[key] = hist + live_fy

        for key, hist_val in historic_totals.items():
            if key not in year_totals:
                year_totals[key] = hist_val
                month_totals.setdefault(key, 0)

        # ---------------------------------------------------------------
        # Total Cumulative till date = hardcoded baseline (through Mar
        # 2026, one number per cargo_type) split proportionally across
        # that type's categories using prior-FY weights, PLUS the current
        # FY total (year_totals) for that category. Same logic and same
        # baseline numbers as barge_discharge_report().
        # ---------------------------------------------------------------
        weight_by_category = {}
        weight_by_type = {}
        for r in cargo_cumulative_rows:
            ctype = r['cargo_type']
            key = cat_key(ctype, r['cargo_category'])
            qty = float(r['weight_total'] or 0)
            weight_by_category[key] = qty
            weight_by_type[ctype] = weight_by_type.get(ctype, 0) + qty

        BASELINE_TILL_MAR_2026 = {
            "IBRM": 116229319,
            "FLUXES": 24038328,
            "CBRM": 52438887,
            "CLINKER": 3453541,
            "SLAG": 1439086,
            "FINISH GOODS": 157549,
            "OTHER": 354512,
            "OTHERS": 354512,
        }

        cumulative_totals = {}
        for ctype, ccats in cargo_hierarchy.items():
            baseline_type_total = BASELINE_TILL_MAR_2026.get(ctype.strip().upper())
            type_weight = weight_by_type.get(ctype, 0)

            for ccat in ccats:
                key = cat_key(ctype, ccat)
                current_fy_amt = year_totals.get(key, 0)

                if baseline_type_total and type_weight > 0:
                    cat_weight = weight_by_category.get(key, 0)
                    share = baseline_type_total * (cat_weight / type_weight)
                elif baseline_type_total:
                    share = baseline_type_total / len(ccats) if ccats else 0
                else:
                    share = 0

                cumulative_totals[key] = int(round(share)) + int(current_fy_amt)

        cargo_columns = [
            cat_key(ctype, ccat)
            for ctype, ccats in cargo_hierarchy.items()
            for ccat in ccats
        ]
        cargo_column_labels = {
            cat_key(ctype, ccat): ccat
            for ctype, ccats in cargo_hierarchy.items()
            for ccat in ccats
        }

        if cargo_columns:
            total_col = 3 + len(cargo_columns)
            month_total_col = total_col + 1

            type_row = row_no
            cname_row = row_no + 1
            cur_col = 3
            for ctype, ccats in cargo_hierarchy.items():
                span = len(ccats)
                if span:
                    caption(type_row, cur_col, ctype, span=span,
                            font=header_font, fill=yellow_fill)
                for ccat in ccats:
                    header(cname_row, cur_col, ccat)
                    cur_col += 1

            # "Total" / "Total - This Month" header columns (vertically merged across type_row & cname_row)
            ws.merge_cells(start_row=type_row, start_column=total_col,
                            end_row=cname_row, end_column=total_col)
            for r in (type_row, cname_row):
                c = ws.cell(r, total_col)
                c.fill = yellow_fill
                c.border = border
            cell = ws.cell(type_row, total_col, 'Total')
            cell.font = header_font
            cell.alignment = center

            # ws.merge_cells(start_row=type_row, start_column=month_total_col,
            #                 end_row=cname_row, end_column=month_total_col)
            # for r in (type_row, cname_row):
            #     c = ws.cell(r, month_total_col)
            #     c.fill = yellow_fill
            #     c.border = border
            # cell = ws.cell(type_row, month_total_col, 'Total - This Month')
            # cell.font = header_font
            # cell.alignment = center
            
            ws.merge_cells(start_row=type_row, start_column=month_total_col,
                            end_row=cname_row, end_column=month_total_col)
            for r in (type_row, cname_row):
                c = ws.cell(r, month_total_col)
                c.fill = yellow_fill
                c.border = border
            cell = ws.cell(type_row, month_total_col, 'Total - This Month')
            cell.font = header_font
            cell.alignment = center

            row_no = cname_row + 1
            for equipment, qty_map in equipment_rows.items():
                caption(row_no, 1, equipment, span=2)
                cur_col = 3
                for key in cargo_columns:
                    data(row_no, cur_col, qty_map.get(key, 0))
                    cur_col += 1

                eq_totals = equipment_totals.get(equipment, {"total_day": 0, "total_month": 0})
                data(row_no, total_col, eq_totals["total_day"])
                data(row_no, month_total_col, eq_totals["total_month"])
                row_no += 1

            caption(row_no, 1, 'Total For The Day', span=2, font=header_font)
            cur_col = 3
            for key in cargo_columns:
                header(row_no, cur_col, sum(qm.get(key, 0) for qm in equipment_rows.values()))
                cur_col += 1
            header(row_no, total_col, sum(v["total_day"] for v in equipment_totals.values()))
            header(row_no, month_total_col, sum(v["total_month"] for v in equipment_totals.values()))
            row_no += 1

            caption(row_no, 1, 'Total Receipts for the Month', span=2, font=header_font)
            cur_col = 3
            for key in cargo_columns:
                header(row_no, cur_col, month_totals.get(key, 0))
                cur_col += 1
            header(row_no, total_col, '')
            header(row_no, month_total_col, sum(v["total_month"] for v in equipment_totals.values()))
            row_no += 1

            fy_label = f"FY {str(fy_start_year)[-2:]}-{str(fy_start_year + 1)[-2:]}"
            caption(row_no, 1, f'Total Receipts {fy_label}', span=2, font=header_font)
            cur_col = 3
            for key in cargo_columns:
                header(row_no, cur_col, year_totals.get(key, 0))
                cur_col += 1
            header(row_no, total_col, sum(year_totals.values()))
            header(row_no, month_total_col, '')
            row_no += 1

            # ---- Total Cumulative till date ----
            caption(row_no, 1, 'Total Cumulative till date', span=2, font=header_font)
            cur_col = 3
            for key in cargo_columns:
                header(row_no, cur_col, cumulative_totals.get(key, 0))
                cur_col += 1
            header(row_no, total_col, sum(cumulative_totals.values()))
            header(row_no, month_total_col, '')
            row_no += 2
        else:
            caption(row_no, 1, 'No barge discharge recorded for this window', span=2)
            row_no += 2

        # =====================================================
        # TOTAL MV PER DAY (from lueu_lines) — same source as
        # monthly_cargo_report's day_total_map, used to show
        # "Total MV" for the date each MBC row falls on.
        # =====================================================

        cur.execute("""
            SELECT
                entry_date::date AS report_date,
                SUM(quantity) AS total_mv
            FROM lueu_lines
            WHERE is_deleted IS NOT TRUE
            AND quantity IS NOT NULL
            GROUP BY entry_date::date
        """)

        day_total_map = {
            r["report_date"].strftime("%d-%m-%Y"): float(r["total_mv"] or 0)
            for r in cur.fetchall()
        }

        def total_mv_for(dt_value):
            """Look up Total MV for the date a timestamp/text value falls on."""
            if not dt_value:
                return ''
            if hasattr(dt_value, 'strftime'):
                day_key = dt_value.strftime('%d-%m-%Y')
            else:
                day_key = _parse_flexible(str(dt_value), '%d-%m-%Y')
            val = day_total_map.get(day_key)
            return val if val is not None else ''

        # =====================================================
        # MBC'S DISCHARGE COMPLETED / COMMENCED
        # Filter now matches mbc_report(): include a vessel if
        # EITHER unloading_commenced OR unloading_completed falls
        # inside this report's window (previously completed-only).
        # =====================================================

        cur.execute("""
            SELECT
                mh.mbc_name, mh.cargo_name, mh.bl_quantity, mh.load_port,
                dpl.vessel_arrival_port, dpl.unloading_commenced,
                dpl.cleaning_commenced, dpl.unloading_completed,
                dpl.sailed_out_load_port
            FROM mbc_header mh
            LEFT JOIN mbc_discharge_port_lines dpl ON dpl.mbc_id = mh.id
            WHERE
                mh.id <> 374
                AND
                (
                    (
                        NULLIF(TRIM(dpl.unloading_completed), '') IS NOT NULL
                        AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp >= %s
                        AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp < %s
                    )
                    OR
                    (
                        NULLIF(TRIM(dpl.unloading_commenced), '') IS NOT NULL
                        AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp >= %s
                        AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp < %s
                    )
                )
            ORDER BY NULLIF(TRIM(dpl.unloading_completed), '')::timestamp
        """, (window_start, window_end, window_start, window_end))

        mbc_completed = cur.fetchall()

        def str_to_disp(v):
            return _parse_flexible(v, '%d-%m-%Y : %H:%M')

        # -----------------------------------------------------
        # TIDE TABLE DATA
        # -----------------------------------------------------
        cur.execute("""
            SELECT tide_datetime, tide_meters
            FROM tide_master
            WHERE
                NULLIF(TRIM(tide_datetime), '') IS NOT NULL
                AND DATE(NULLIF(TRIM(tide_datetime), '')::timestamp) = %s
            ORDER BY NULLIF(TRIM(tide_datetime), '')::timestamp
        """, (report_date,))

        tide_rows = cur.fetchall()

        mbc_start_row = row_no

        headers = ['MBC Name', 'Cargo', 'Source', 'Qty', 'Arrived at Jetty',
                   'Unloading / Loading   Commence', 'Cleaning Start',
                   'Unloading / Loading   Completed', 'C/off from Jetty']
        tide_headers = ['Type', 'Time', 'Mtrs']

        # Titles side by side (MBC at Col 1 / A, Tide Table at Col 11 / K)
        caption(mbc_start_row, 1, "MBC'S DISCHARGE COMPLETED", span=len(headers), font=header_font, align=center)
        caption(mbc_start_row, 11, "Tide Table", span=len(tide_headers), font=header_font, align=center)

        for i, h in enumerate(headers):
            header(mbc_start_row + 1, 1 + i, h)
        for i, th in enumerate(tide_headers):
            header(mbc_start_row + 1, 11 + i, th)

        # MBC Data rows (columns 1 - 9)
        if not mbc_completed:
            ws.merge_cells(start_row=mbc_start_row + 2, start_column=1, end_row=mbc_start_row + 2, end_column=len(headers))
            caption(mbc_start_row + 2, 1, '', span=len(headers))
        else:
            for r_idx, r in enumerate(mbc_completed):
                curr_row = mbc_start_row + 2 + r_idx
                vals_row = [
                    r['mbc_name'] or '', r['cargo_name'] or '', r['load_port'] or '',
                    int(r['bl_quantity'] or 0), str_to_disp(r['vessel_arrival_port']),
                    str_to_disp(r['unloading_commenced']), str_to_disp(r['cleaning_commenced']),
                    str_to_disp(r['unloading_completed']),
                    r['sailed_out_load_port'].strftime('%d-%m-%Y : %H:%M')
                    if hasattr(r['sailed_out_load_port'], 'strftime')
                    else str_to_disp(r['sailed_out_load_port']),
                ]
                for i, v2 in enumerate(vals_row):
                    data(curr_row, 1 + i, v2)

        # Tide Data rows (columns 11 - 13: K, L, M)
        if not tide_rows:
            ws.merge_cells(start_row=mbc_start_row + 2, start_column=11, end_row=mbc_start_row + 2, end_column=13)
            caption(mbc_start_row + 2, 11, '', span=3)
        else:
            heights = [float(r['tide_meters'] or 0) for r in tide_rows]
            if len(heights) >= 2:
                current = 'HW' if heights[0] > heights[1] else 'LW'
            else:
                current = 'HW'
            for t_idx, r in enumerate(tide_rows):
                curr_row = mbc_start_row + 2 + t_idx
                time_disp = _parse_flexible(r['tide_datetime'], '%H:%M')
                data(curr_row, 11, current, align=left)
                data(curr_row, 12, time_disp)
                data(curr_row, 13, float(r['tide_meters'] or 0), keep_decimal=True, num_format='0.00')
                current = 'LW' if current == 'HW' else 'HW'

        mbc_count = len(mbc_completed) if mbc_completed else 1
        tide_count = len(tide_rows) if tide_rows else 1
        row_no = mbc_start_row + 2 + max(mbc_count, tide_count) + 1


        # =====================================================
        # VESSELS / MBC — ARRIVED, EXPECTED
        # =====================================================

        def simple_table(title, rows, headers, keys):
            nonlocal row_no
            caption(row_no, 1, title, span=len(headers), font=header_font, align=center)
            row_no += 1
            for i, h in enumerate(headers):
                header(row_no, 1 + i, h)
            row_no += 1
            if not rows:
                ws.merge_cells(start_row=row_no, start_column=1,
                                end_row=row_no, end_column=len(headers))
                caption(row_no, 1, '', span=len(headers))
                row_no += 1
            for idx, r in enumerate(rows, start=1):
                data(row_no, 1, idx)
                for i, k in enumerate(keys):
                    data(row_no, 2 + i, r.get(k, ''), align=left)
                row_no += 1
            row_no += 1

        cur.execute("""
            SELECT
                lh.vessel_name,
                STRING_AGG(DISTINCT TRIM(vcd.cargo_name), ', ' ORDER BY TRIM(vcd.cargo_name)) AS cargo,
                SUM(COALESCE(vcd.bl_quantity, 0)) AS bl_quantity,
                vh.load_port, lh.nor_accepted
            FROM ldud_header lh
            LEFT JOIN vcn_header vh ON vh.id = lh.vcn_id
            LEFT JOIN vcn_cargo_declaration vcd ON vcd.vcn_id = lh.vcn_id
            WHERE
                NULLIF(TRIM(lh.nor_accepted), '') IS NOT NULL
                AND DATE(NULLIF(TRIM(lh.nor_accepted), '')::timestamp)
                    BETWEEN (%s::date - INTERVAL '1 day') AND %s::date
            GROUP BY lh.id, lh.vessel_name, vh.load_port, lh.nor_accepted
            ORDER BY NULLIF(TRIM(lh.nor_accepted), '')::timestamp
        """, (report_date, report_date))

        arrived_rows = [{
            "vessel_name": r["vessel_name"] or "",
            "cargo": r["cargo"] or "",
            "bl_qty": int(r["bl_quantity"] or 0),
            "load_port": r["load_port"] or "",
            "arrived_mumbai": _parse_flexible(r["nor_accepted"], "%d-%m-%Y %H:%M"),
        } for r in cur.fetchall()]

        simple_table(
            "VESSELS ARRIVED AT MUMBAI",
            arrived_rows,
            ["SR.NO.", "M.Vessel Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "Arrived @ Mumbai"],
            ["vessel_name", "cargo", "bl_qty", "load_port", "arrived_mumbai"],
        )
        

        cur.execute("""
            SELECT mh.mbc_name, mh.cargo_name, mh.bl_quantity, mh.load_port,
                   dpl.vessel_arrival_port
            FROM mbc_header mh
            LEFT JOIN mbc_discharge_port_lines dpl ON dpl.mbc_id = mh.id
            WHERE
                mh.id <> 374
                AND
                NULLIF(TRIM(dpl.vessel_arrival_port), '') IS NOT NULL

                -- Discharge must NOT have started yet — once
                -- unloading_commenced is set, this MBC belongs in the
                -- "MBC'S DISCHARGE COMPLETED" section, not "arrived".
                AND NULLIF(TRIM(dpl.unloading_commenced), '') IS NULL

                AND DATE(NULLIF(TRIM(dpl.vessel_arrival_port), '')::timestamp)
                    BETWEEN (%s::date - INTERVAL '1 day') AND %s::date

                -- Belt-and-braces: explicitly exclude any MBC that the
                -- "MBC'S DISCHARGE COMPLETED" block above would already
                -- show for this same report_date window (unloading
                -- commenced OR completed falling inside window_start ->
                -- window_end).
                AND NOT (
                    (
                        NULLIF(TRIM(dpl.unloading_completed), '') IS NOT NULL
                        AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp >= %s
                        AND NULLIF(TRIM(dpl.unloading_completed), '')::timestamp < %s
                    )
                    OR
                    (
                        NULLIF(TRIM(dpl.unloading_commenced), '') IS NOT NULL
                        AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp >= %s
                        AND NULLIF(TRIM(dpl.unloading_commenced), '')::timestamp < %s
                    )
                )
            ORDER BY NULLIF(TRIM(dpl.vessel_arrival_port), '')::timestamp
        """, (report_date, report_date, window_start, window_end, window_start, window_end))

        mbc_arrived_rows = [{
            "mbc_name": r["mbc_name"] or "",
            "cargo": r["cargo_name"] or "",
            "bl_qty": int(r["bl_quantity"] or 0),
            "load_port": r["load_port"] or "",
            "arrived_dharamtar": _parse_flexible(r["vessel_arrival_port"], "%d-%m-%Y %H:%M"),
        } for r in cur.fetchall()]

        # >>> ADD THIS: render the MBC arrived table (was being built but never shown)
        simple_table(
            "MBC ARRIVED AT DHARAMTAR",
            mbc_arrived_rows,
            ["SR.NO.", "MBC Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "Arrived  @ Dharamtar"],
            ["mbc_name", "cargo", "bl_qty", "load_port", "arrived_dharamtar"],
        )

        # MBC ARRIVED AT MUMBAI
        cur.execute("""
            SELECT mh.mbc_name, mh.cargo_name, mh.bl_quantity, mh.load_port,
                   dpl.arrival_gull_island
            FROM mbc_header mh
            JOIN mbc_discharge_port_lines dpl ON dpl.mbc_id = mh.id
            WHERE
                mh.id <> 374
                AND NULLIF(TRIM(dpl.arrival_gull_island), '') IS NOT NULL
                AND NULLIF(TRIM(dpl.departure_gull_island), '') IS NULL
                AND NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp <= %s
            ORDER BY NULLIF(TRIM(dpl.arrival_gull_island), '')::timestamp
        """, (window_end,))

        mbc_arrived_mumbai_rows = [{
            "mbc_name": r["mbc_name"] or "",
            "cargo": r["cargo_name"] or "",
            "bl_qty": int(r["bl_quantity"] or 0),
            "load_port": r["load_port"] or "",
            "arrived_mumbai": _parse_flexible(r["arrival_gull_island"], "%d-%m-%Y %H:%M"),
        } for r in cur.fetchall()]

        simple_table(
            "MBC ARRIVED AT MUMBAI",
            mbc_arrived_mumbai_rows,
            ["SR.NO.", "MBC Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "Arrived @ Mumbai"],
            ["mbc_name", "cargo", "bl_qty", "load_port", "arrived_mumbai"],
        )

        # >>> ADD THIS: the query that builds upcoming_rows was missing entirely
        cur.execute("""
            SELECT vn.id, vh.vessel_name,
                   STRING_AGG(DISTINCT TRIM(vcd.cargo_name), ', ' ORDER BY TRIM(vcd.cargo_name)) AS cargo,
                   SUM(COALESCE(vcd.bl_quantity, 0)) AS bl_quantity,
                   vh.load_port, vn.eta
            FROM vcn_nominations vn
            LEFT JOIN vcn_header vh ON vh.id = vn.vcn_id
            LEFT JOIN vcn_cargo_declaration vcd ON vcd.vcn_id = vh.id
            WHERE DATE(vn.eta) >= %s
            GROUP BY vn.id, vh.vessel_name, vh.load_port, vn.eta
            ORDER BY vn.eta
        """, (report_date,))

        upcoming_rows = [{
            "vessel_name": r["vessel_name"] or "",
            "cargo": r["cargo"] or "",
            "bl_qty": int(r["bl_quantity"] or 0),
            "load_port": r["load_port"] or "",
            "eta_mumbai": _parse_flexible(r["eta"], "%d-%m-%Y %H:%M"),
        } for r in cur.fetchall()]

        simple_table(
            "VESSELS EXPECTED AT MUMBAI",
            upcoming_rows,
            ["SR.NO.","M.Vessel Name", "Cargo", "B/L Qty. (MT)", "Load  Port", "ETA @ Mumbai"],
            ["vessel_name", "cargo", "bl_qty", "load_port", "eta_mumbai"],
        )
        # =====================================================
        # MBC EXPECTED AT MUMBAI
        # =====================================================

        cur.execute("""
            SELECT
                mh.mbc_name,
                mh.cargo_name,
                mh.bl_quantity,
                mh.load_port,
                lpl.eta
            FROM mbc_header mh
            LEFT JOIN mbc_discharge_port_lines dpl
                ON dpl.mbc_id = mh.id
            LEFT JOIN mbc_load_port_lines lpl
                ON lpl.mbc_id = mh.id
            WHERE
                mh.id <> 374
                AND
                NULLIF(TRIM(lpl.cast_off_load_port), '') IS NOT NULL
                AND NULLIF(TRIM(dpl.arrival_gull_island), '') IS NULL
                AND DATE(NULLIF(TRIM(lpl.cast_off_load_port), '')::timestamp)
                    BETWEEN (%s::date - INTERVAL '1 day') AND %s::date
            ORDER BY
                NULLIF(TRIM(lpl.cast_off_load_port), '')::timestamp
        """, (report_date, report_date))

        mbc_expected_rows = [{
            "mbc_name": r["mbc_name"] or "",
            "cargo": r["cargo_name"] or "",
            "bl_qty": int(r["bl_quantity"] or 0),
            "load_port": r["load_port"] or "",
            "eta_mumbai": _parse_flexible(r["eta"], "%d-%m-%Y %H:%M"),
        } for r in cur.fetchall()]

        simple_table(
            "MBC EXPECTED AT MUMBAI",
            mbc_expected_rows,
            ["SR.NO.", "MBC Name", "Cargo", "B/L Qty. (MT)", "Load Port", "ETA @ Mumbai"],
            ["mbc_name", "cargo", "bl_qty", "load_port", "eta_mumbai"],
        )

        # =====================================================
        # TIDE TABLE
        # =====================================================

        # cur.execute("""
        #     SELECT tide_datetime, tide_meters
        #     FROM tide_master
        #     WHERE
        #         NULLIF(TRIM(tide_datetime), '') IS NOT NULL
        #         AND DATE(NULLIF(TRIM(tide_datetime), '')::timestamp) = %s
        #     ORDER BY NULLIF(TRIM(tide_datetime), '')::timestamp
        # """, (report_date,))

        # tide_rows = cur.fetchall()

        # caption(row_no, 1, 'Tide Table', span=3, font=header_font)
        # row_no += 1
        # header(row_no, 1, 'Type'); header(row_no, 2, 'Time'); header(row_no, 3, 'Mtrs')
        # row_no += 1

        # if tide_rows:
        #     heights = [float(r['tide_meters'] or 0) for r in tide_rows]
        #     current = 'HW' if len(heights) >= 2 and heights[0] > heights[1] else 'HW'
        #     for r in tide_rows:
        #         time_disp = _parse_flexible(r['tide_datetime'], '%H:%M')
        #         data(row_no, 1, current, align=left)
        #         data(row_no, 2, time_disp)
        #         data(row_no, 3, float(r['tide_meters'] or 0))
        #         current = 'LW' if current == 'HW' else 'HW'
        #         row_no += 1
        # else:
        #     ws.merge_cells(start_row=row_no, start_column=1, end_row=row_no, end_column=3)
        #     caption(row_no, 1, '', span=3)
        #     row_no += 1
        # row_no += 1

        # =====================================================
        # VESSELS COMPLETED FOR THE MONTH
        #
        # FIX: The previous version joined vcn_cargo_declaration
        # (one row per cargo line) AND ldud_anchorage (one row per
        # anchorage/discharge leg) directly to ldud_header in the
        # SAME query, then did SUM(vcd.bl_quantity) and MIN/MAX over
        # la.*. Both joined tables are one-to-many against lh, so the
        # join produced a cross-product per vessel: 1 cargo row x N
        # anchorage rows = the cargo row (and its bl_quantity) counted
        # N times before the outer SUM ran. That's exactly the same
        # bug that doubled BL quantities in vessel_discharge_summary,
        # and it hit this section too — any vessel with more than one
        # ldud_anchorage row got its B/L Qty. multiplied here.
        #
        # Fix: aggregate cargo (bl_quantity/cargo_name) and anchorage
        # (discharge_commenced/discharge_completed) independently in
        # their own LATERAL subqueries — each returns exactly one row
        # per vessel — then join those single rows together. No more
        # fanout, so no more GROUP BY/SUM needed at the outer level.
        # =====================================================

        if report_dt.day == 1:
            prev_month_last_day = report_dt.replace(day=1) - timedelta(days=1)
            vessel_month_start_date = prev_month_last_day.replace(day=1)
        else:
            vessel_month_start_date = report_dt.replace(day=1)

        vessel_window_start = vessel_month_start_date.replace(
            hour=8, minute=0, second=0, microsecond=0
        )
        vessel_window_end = report_dt.replace(
            hour=8, minute=0, second=0, microsecond=0
        )

        cur.execute("""
            SELECT
                lh.id,
                lh.vessel_name,
                vcd.cargo_name,
                vcd.bl_quantity,
                vh.load_port,
                vh.vcn_doc_num,
                anch.discharge_commenced,
                anch.discharge_completed,
                ROUND(
                    EXTRACT(EPOCH FROM (
                        anch.discharge_completed - anch.discharge_commenced
                    )) / 3600,
                    2
                ) AS time_taken_hrs
            FROM ldud_header lh
            LEFT JOIN vcn_header vh
                ON vh.id = lh.vcn_id
            LEFT JOIN LATERAL (
                SELECT
                    STRING_AGG(DISTINCT TRIM(cargo_name), ', ' ORDER BY TRIM(cargo_name)) AS cargo_name,
                    SUM(COALESCE(bl_quantity, 0)) AS bl_quantity
                FROM vcn_cargo_declaration
                WHERE vcn_id = lh.vcn_id
            ) vcd ON TRUE
            LEFT JOIN LATERAL (
                SELECT
                    MIN(discharge_started)   AS discharge_commenced,
                    MAX(discharge_commenced) AS discharge_completed
                FROM ldud_anchorage
                WHERE ldud_id = lh.id
            ) anch ON TRUE
            WHERE
                anch.discharge_completed IS NOT NULL
                AND anch.discharge_completed >= %s
                AND anch.discharge_completed <  %s
            ORDER BY anch.discharge_completed
        """, (vessel_window_start, vessel_window_end))

        completed_rows = [{
            "vessel_name": r["vessel_name"] or "",
            "cargo": r["cargo_name"] or "",
            "bl_qty": int(r["bl_quantity"] or 0),
            "load_port": r["load_port"] or "",
            "vcn_call_no": r["vcn_doc_num"] or "",
            "discharge_commenced": fmt_dt(r["discharge_commenced"]),
            "discharge_completed": fmt_dt(r["discharge_completed"]),
            "time_taken_hrs": float(r["time_taken_hrs"] or 0),
        } for r in cur.fetchall() if r["discharge_completed"]]

        month_label = vessel_month_start_date.strftime('%B')

        # section(row_no, 1, f'Vessel Completed for The Month {month_label}', span=9)
        # row_no += 1
        headers = ['SR.NO.', 'M.Vessel Name', 'Cargo ', 'B/L Qty. (MT)', 'Load  Port',
                   'Discharge Commence', 'Discharge Completed', 'Time Taken (Hrs)']
        caption(row_no, 1, f'Vessel Completed for The Month {month_label}', span=len(headers), font=header_font, align=center)
        row_no += 1
        for i, h in enumerate(headers):
            header(row_no, 1 + i, h)
        row_no += 1
        if not completed_rows:
            ws.merge_cells(start_row=row_no, start_column=1, end_row=row_no, end_column=len(headers))
            caption(row_no, 1, '', span=len(headers))
            row_no += 1
        for idx, r in enumerate(completed_rows, start=1):
            data(row_no, 1, idx)
            data(row_no, 2, r['vessel_name'], align=left)
            data(row_no, 3, r['cargo'], align=left)
            data(row_no, 4, r['bl_qty'])
            data(row_no, 5, r['load_port'], align=left)
            data(row_no, 6, r['discharge_commenced'])
            data(row_no, 7, r['discharge_completed'])
            data(row_no, 8, r['time_taken_hrs'], keep_decimal=True, num_format='0.00')
            row_no += 1

        # =====================================================
        # COLUMN WIDTHS
        # =====================================================

        fixed_widths = {
            'A': 28.33, 'B': 17.44, 'C': 34.66, 'D': 17.55, 'E': 21.0,
            'F': 22.89, 'G': 19.55, 'H': 26.66, 'I': 22.33,
        }
        for letter, w in fixed_widths.items():
            ws.column_dimensions[letter].width = w
        for c in range(10, 60):
            ws.column_dimensions[get_column_letter(c)].width = 20

        # =====================================================
        # SHEET 2: VESSEL DISCHARGE PROGRESS REPORT
        # =====================================================

        _build_vessel_discharge_progress_sheet(wb, cur, report_date)

        # =====================================================
        # SHEET 3: JETTY DISCHARGE REPORT (DAILY PROGRESS REPORT)
        # =====================================================

        _build_jetty_discharge_report_sheet(wb, cur, report_date)

        # =====================================================
        # SHEET 4: JETTY DISCHARGE REPORT BY CARGO CATEGORY & EQUIPMENT
        # =====================================================

        _build_jetty_discharge_by_cargo_category_sheet(wb, cur, report_date)

        # =====================================================
        # SHEET 5: MBC DISCHARGE REPORT
        # =====================================================

        _build_mbc_discharge_sheet(wb, cur, report_date)

        # =====================================================
        # SHEET 6: CARGO QUANTITY STATEMENT
        # =====================================================

        from .cargo_statement import build_cargo_quantity_statement_sheet, build_cargo_quantity_graph_sheet
        build_cargo_quantity_statement_sheet(wb, cur)

        # =====================================================
        # SHEET 7: CARGO QUANTITY GRAPH
        # =====================================================

        build_cargo_quantity_graph_sheet(wb)

        # =====================================================
        # SHEET 8: BUDGET VS ACTUAL
        # =====================================================

        from .budget_actual import build_budget_vs_actual_sheet
        build_budget_vs_actual_sheet(wb, cur, report_date)

        # =====================================================
        # GENERATE FILE
        # =====================================================

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)

        filename = f"Daily_MIS_Report_{report_date}.xlsx"

        return Response(
            output.getvalue(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'}
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        current_app.logger.exception('DPR Excel export failed for report_date=%s', report_date)
        return jsonify({"success": False, "message": str(e)}), 500

    finally:
        cur.close()
        conn.close()