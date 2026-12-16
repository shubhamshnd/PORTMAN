from flask import (
    render_template, request, session,
    redirect, url_for, Response,
    jsonify, send_file
)
from functools import wraps
from collections import defaultdict
from difflib import SequenceMatcher
from io import BytesIO
from datetime import datetime, date, timedelta
import io
import json
import re 
from .. import bp
from database import get_db, get_cursor

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

_thin = Side(style='thin', color='C7CDD4')
_bdr = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)
_ctr = Alignment(horizontal='center', vertical='center', wrap_text=True)
_left = Alignment(horizontal='left', vertical='center', wrap_text=True)

_TITLE_FILL = 'F6F8FB'
_HEADER_FILL = 'EEF4FB'
_BODY_FILL = 'FFFFFF'
_GROUP_FILL = 'F8FAFC'
_SUBTOTAL_FILL = 'F6F7F9'
_TOTAL_FILL = 'E9EEF5'
_TYPE_TOTAL_FILL = 'F1F6FB'
_TEXT = '2C3E50'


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
# INDEX PAGE (RP01)
# =========================================================

@bp.route('/module/RP01/cargo-report/')
@login_required
def cargo_report_index():
    return render_template(
        'cargo_report/cargo_report.html',
        username=session.get('username'),
        module_code='RP01',
        module_href='/module/RP01/'
    )


# =========================================================
# CARGO HANDLING DATA-SOURCE CUTOVER
# =========================================================
# 01-Apr-2026 to 30-Apr-2026 -> rp02_cargo_handling_backdated + rp01_historical_lueu
# 01-May-2026 onward          -> ORIGINAL LIVE QUERY (lueu_lines)
# Before 01-Apr-2026         -> unavailable
# =========================================================
CARGO_BACKDATED_FROM = date(2026, 4, 1)
CARGO_LIVE_FROM = date(2026, 5, 1)



# =========================================================
# LIVE CARGO QUERY (Import + Export, MBC + MV)
# =========================================================
LIVE_CARGO_QUERY = """
        SELECT
            h.id,
            cd.id AS customer_detail_id,

            COALESCE(h.doc_num, '-') || ' / ' ||
            COALESCE(h.mbc_name, '-') AS vessel_name,

            'MBC' AS vessel_type,

            COALESCE(h.operation_type, '-') AS operation_type,

            h.cargo_type,

            h.cargo_name,

            COALESCE(cd.quantity, h.bl_quantity, 0) AS bl_qty_mt,

            COALESCE(mbc.actual_discharge, 0) AS actual_discharge,

            h.load_port,

            cd.material_po AS material_po,

            cd.customer_name AS consignee,

            COALESCE(
                dp.unloading_commenced,
                elp.loading_commenced,
                CASE
                    WHEN h.doc_date IS NOT NULL
                     AND TRIM(h.doc_date::text) ~ '^\\d{4}-\\d{2}-\\d{2}'
                    THEN h.doc_date::timestamp + INTERVAL '6 hours'
                END
            )::text AS discharge_commenced,

            CASE
                WHEN COALESCE(dp.unloading_completed, elp.loading_completed) IS NOT NULL
                 AND COALESCE(dp.unloading_completed, elp.loading_completed) <= (%(live_to)s::date + INTERVAL '6 hours')
                THEN COALESCE(dp.unloading_completed, elp.loading_completed)::text
                ELSE 'InProgress'
            END AS discharge_completed,

            'INDIA' AS flag,

            COALESCE(inv.invoice_numbers, '') AS invoice_number,

            COALESCE(h.doc_status, '-') AS status

        FROM mbc_header h

        LEFT JOIN vessels v
            ON LOWER(TRIM(v.vessel_name)) =
               LOWER(TRIM(h.mbc_name))

        LEFT JOIN (
            SELECT
                mbc_id,

                MIN(
                    NULLIF(TRIM(unloading_commenced), '')::timestamp
                ) AS unloading_commenced,

                CASE
                    WHEN SUM(
                        CASE
                            WHEN NULLIF(TRIM(unloading_commenced), '') IS NOT NULL
                             AND (
                                 NULLIF(TRIM(unloading_completed), '') IS NULL
                                 OR NULLIF(TRIM(unloading_completed), '')::timestamp > (%(live_to)s::date + INTERVAL '6 hours')
                             )
                            THEN 1
                            ELSE 0
                        END
                    ) > 0
                    THEN NULL
                    ELSE MAX(
                        CASE
                            WHEN NULLIF(TRIM(unloading_completed), '') IS NOT NULL
                             AND NULLIF(TRIM(unloading_completed), '')::timestamp <= (%(live_to)s::date + INTERVAL '6 hours')
                            THEN NULLIF(TRIM(unloading_completed), '')::timestamp
                            ELSE NULL
                        END
                    )
                END AS unloading_completed

            FROM mbc_discharge_port_lines
            GROUP BY mbc_id
        ) dp
            ON dp.mbc_id = h.id

        LEFT JOIN (
            SELECT
                mbc_id,

                MIN(
                    NULLIF(TRIM(loading_commenced), '')::timestamp
                ) AS loading_commenced,

                CASE
                    WHEN SUM(
                        CASE
                            WHEN NULLIF(TRIM(loading_commenced), '') IS NOT NULL
                             AND (
                                 NULLIF(TRIM(loading_completed), '') IS NULL
                                 OR NULLIF(TRIM(loading_completed), '')::timestamp > (%(live_to)s::date + INTERVAL '6 hours')
                             )
                            THEN 1
                            ELSE 0
                        END
                    ) > 0
                    THEN NULL
                    ELSE MAX(
                        CASE
                            WHEN NULLIF(TRIM(loading_completed), '') IS NOT NULL
                             AND NULLIF(TRIM(loading_completed), '')::timestamp <= (%(live_to)s::date + INTERVAL '6 hours')
                            THEN NULLIF(TRIM(loading_completed), '')::timestamp
                            ELSE NULL
                        END
                    )
                END AS loading_completed

            FROM mbc_export_load_port_lines
            GROUP BY mbc_id
        ) elp
            ON elp.mbc_id = h.id

        LEFT JOIN mbc_customer_details cd
            ON cd.mbc_id = h.id

        LEFT JOIN (
            SELECT
                source_id,
                ROUND(SUM(COALESCE(quantity, 0)::numeric), 2) AS actual_discharge
            FROM lueu_lines
            WHERE source_type = 'MBC'
              AND is_deleted IS NOT TRUE
              AND quantity IS NOT NULL
              AND NULLIF(TRIM(entry_date), '') IS NOT NULL
              AND LEFT(TRIM(entry_date), 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'
              AND TO_DATE(LEFT(TRIM(entry_date), 10), 'YYYY-MM-DD') >= %(live_from)s::date
              AND TO_DATE(LEFT(TRIM(entry_date), 10), 'YYYY-MM-DD') < %(live_to)s::date
            GROUP BY source_id
        ) mbc
            ON mbc.source_id = h.id

        LEFT JOIN LATERAL (
            SELECT
                STRING_AGG(
                    DISTINCT ih.invoice_number,
                    ', ' ORDER BY ih.invoice_number
                ) AS invoice_numbers,

                STRING_AGG(
                    DISTINCT ih.invoice_status,
                    ', ' ORDER BY ih.invoice_status
                ) AS invoice_statuses

            FROM invoice_lines il
            JOIN invoice_header ih
                ON ih.id = il.invoice_id

            WHERE cd.bill_id IS NOT NULL
              AND il.bill_id = cd.bill_id
              AND (
                  NULLIF(TRIM(ih.invoice_date), '') IS NULL
                  OR (
                      LEFT(TRIM(ih.invoice_date), 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'
                      AND TO_DATE(LEFT(TRIM(ih.invoice_date), 10), 'YYYY-MM-DD') <= %(live_to)s::date
                  )
              )
        ) inv ON TRUE

        WHERE (
            (
                COALESCE(dp.unloading_commenced, elp.loading_commenced) IS NOT NULL
                AND (
                    (
                        COALESCE(dp.unloading_commenced, elp.loading_commenced) BETWEEN
                            (%(live_from)s::date + INTERVAL '6 hours')
                        AND
                            (%(live_to)s::date + INTERVAL '6 hours')
                    )
                    OR
                    (
                        COALESCE(dp.unloading_completed, elp.loading_completed) IS NOT NULL
                        AND COALESCE(dp.unloading_completed, elp.loading_completed) BETWEEN
                            (%(live_from)s::date + INTERVAL '6 hours')
                        AND
                            (%(live_to)s::date + INTERVAL '6 hours')
                    )
                )
            )
            OR COALESCE(mbc.actual_discharge, 0) > 0
        )

        GROUP BY
            h.id,
            cd.id,
            h.doc_num,
            h.mbc_name,
            h.doc_date,
            h.operation_type,
            h.cargo_type,
            h.cargo_name,
            h.bl_quantity,
            cd.quantity,
            h.load_port,
            cd.material_po,
            cd.customer_name,
            dp.unloading_commenced,
            dp.unloading_completed,
            elp.loading_commenced,
            elp.loading_completed,
            v.nationality,
            mbc.actual_discharge,
            inv.invoice_numbers,
            inv.invoice_statuses

        UNION ALL

        SELECT
            COALESCE(lh.id, vh.id) AS id,

            0 AS customer_detail_id,

            COALESCE(vh.vcn_doc_num, '-') || ' / ' ||
            COALESCE(lh.vessel_name, vh.vessel_name, '-') AS vessel_name,

            'MV' AS vessel_type,

            COALESCE(vh.operation_type, lh.operation_type, '-') AS operation_type,

            vh.cargo_type AS cargo_type,

            COALESCE(vc.cargo_name, '-') AS cargo_name,

            COALESCE(vc.bl_quantity, 0) AS bl_qty_mt,

            COALESCE(mv.actual_discharge, 0) AS actual_discharge,

            vh.load_port AS load_port,

            lh.material_po_number AS material_po,

            COALESCE(vc.customer_name, vh.importer_exporter_name, '-') AS consignee,

            COALESCE(
                la.first_discharge_started,
                lvo.min_start,
                NULLIF(TRIM(lh.discharge_commenced::text), '')::timestamp,
                va.first_anchorage_arrival,
                CASE WHEN vh.doc_date IS NOT NULL THEN vh.doc_date::timestamp + INTERVAL '6 hours' END
            )::text AS discharge_commenced,

            CASE
                WHEN (
                    CASE
                        WHEN COALESCE(la.anch_count, 0) > 0
                        THEN la.last_discharge_completed
                        ELSE COALESCE(lvo.max_end, NULLIF(TRIM(lh.discharge_completed::text), '')::timestamp, va.last_anchorage_departure)
                    END
                ) IS NOT NULL
                 AND (
                    CASE
                        WHEN COALESCE(la.anch_count, 0) > 0
                        THEN la.last_discharge_completed
                        ELSE COALESCE(lvo.max_end, NULLIF(TRIM(lh.discharge_completed::text), '')::timestamp, va.last_anchorage_departure)
                    END
                 ) <= (%(live_to)s::date + INTERVAL '6 hours')
                THEN (
                    CASE
                        WHEN COALESCE(la.anch_count, 0) > 0
                        THEN la.last_discharge_completed
                        ELSE COALESCE(lvo.max_end, NULLIF(TRIM(lh.discharge_completed::text), '')::timestamp, va.last_anchorage_departure)
                    END
                )::text
                ELSE 'InProgress'
            END AS discharge_completed,

            COALESCE(v.nationality, '-') AS flag,

            COALESCE(inv_mv.invoice_numbers, '') AS invoice_number,

            COALESCE(vh.doc_status, '-') AS status

        FROM vcn_header vh

        LEFT JOIN ldud_header lh
            ON lh.vcn_id = vh.id

        LEFT JOIN (
            SELECT
                ldud_id,
                COUNT(*) AS anch_count,

                MIN(discharge_started)
                    AS first_discharge_started,

                CASE
                    WHEN SUM(
                        CASE
                            WHEN discharge_started IS NOT NULL
                             AND (
                                 discharge_commenced IS NULL
                                 OR discharge_commenced > (%(live_to)s::date + INTERVAL '6 hours')
                             )
                            THEN 1
                            ELSE 0
                        END
                    ) > 0
                    THEN NULL

                    ELSE MAX(
                        CASE
                            WHEN discharge_commenced IS NOT NULL
                             AND discharge_commenced <= (%(live_to)s::date + INTERVAL '6 hours')
                            THEN discharge_commenced
                            ELSE NULL
                        END
                    )

                END AS last_discharge_completed

            FROM ldud_anchorage

            GROUP BY ldud_id

        ) la
            ON la.ldud_id = lh.id

        LEFT JOIN (
            SELECT
                ldud_id,
                MIN(NULLIF(TRIM(start_time), '')::timestamp) AS min_start,
                MAX(NULLIF(TRIM(end_time), '')::timestamp) AS max_end
            FROM ldud_vessel_operations
            GROUP BY ldud_id
        ) lvo
            ON lvo.ldud_id = lh.id

        LEFT JOIN (
            SELECT
                vcn_id,
                MIN(NULLIF(TRIM(anchorage_arrival), '')::timestamp) AS first_anchorage_arrival,
                MAX(NULLIF(TRIM(anchorage_departure), '')::timestamp) AS last_anchorage_departure
            FROM vcn_anchorage
            GROUP BY vcn_id
        ) va
            ON va.vcn_id = vh.id

        LEFT JOIN vessels v
            ON LOWER(TRIM(v.vessel_name)) =
               LOWER(TRIM(COALESCE(lh.vessel_name, vh.vessel_name)))

        LEFT JOIN (
            SELECT vcn_id, cargo_name, bl_quantity, customer_name FROM vcn_cargo_declaration
            UNION ALL
            SELECT vcn_id, cargo_name, bl_quantity, customer_name FROM vcn_export_cargo_declaration
        ) vc
            ON vc.vcn_id = vh.id

        LEFT JOIN (
            SELECT
                source_id,

                LOWER(TRIM(cargo_name))
                    AS match_cargo,

                ROUND(SUM(
                    COALESCE(
                        quantity,
                        split_quantity,
                        0
                    )::numeric
                ), 2) AS actual_discharge

            FROM lueu_lines

            WHERE source_type = 'VCN'
              AND is_deleted IS NOT TRUE
              AND NULLIF(TRIM(entry_date), '') IS NOT NULL
              AND LEFT(TRIM(entry_date), 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'
              AND TO_DATE(LEFT(TRIM(entry_date), 10), 'YYYY-MM-DD') >= %(live_from)s::date
              AND TO_DATE(LEFT(TRIM(entry_date), 10), 'YYYY-MM-DD') < %(live_to)s::date

            GROUP BY
                source_id,
                LOWER(TRIM(cargo_name))

        ) mv
            ON mv.source_id = vh.id
           AND mv.match_cargo =
               LOWER(TRIM(COALESCE(vc.cargo_name, '')))

        LEFT JOIN LATERAL (
            SELECT
                STRING_AGG(
                    DISTINCT ih.invoice_number,
                    ', ' ORDER BY ih.invoice_number
                ) AS invoice_numbers,
                STRING_AGG(
                    DISTINCT ih.invoice_status,
                    ', ' ORDER BY ih.invoice_status
                ) AS invoice_statuses
            FROM invoice_header ih
            WHERE NULLIF(TRIM(ih.vessel_call_no), '') IS NOT NULL
              AND LOWER(TRIM(ih.vessel_call_no)) =
                  LOWER(TRIM(vh.vcn_doc_num))
              AND COALESCE(ih.is_cancelled, 0) = 0
              AND (
                  NULLIF(TRIM(ih.invoice_date), '') IS NULL
                  OR (
                      LEFT(TRIM(ih.invoice_date), 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'
                      AND TO_DATE(LEFT(TRIM(ih.invoice_date), 10), 'YYYY-MM-DD') <= %(live_to)s::date
                  )
              )
        ) inv_mv ON TRUE

        WHERE (
            COALESCE(
                la.first_discharge_started,
                lvo.min_start,
                NULLIF(TRIM(lh.discharge_commenced::text), '')::timestamp,
                va.first_anchorage_arrival,
                CASE WHEN vh.doc_date IS NOT NULL THEN vh.doc_date::timestamp + INTERVAL '6 hours' END
            ) IS NOT NULL
        )
          AND (
            (
                COALESCE(
                    la.first_discharge_started,
                    lvo.min_start,
                    NULLIF(TRIM(lh.discharge_commenced::text), '')::timestamp,
                    va.first_anchorage_arrival,
                    CASE WHEN vh.doc_date IS NOT NULL THEN vh.doc_date::timestamp + INTERVAL '6 hours' END
                ) BETWEEN
                    (%(live_from)s::date + INTERVAL '6 hours')
                AND
                    (%(live_to)s::date + INTERVAL '6 hours')
            )
            OR
            (
                COALESCE(la.last_discharge_completed, lvo.max_end, NULLIF(TRIM(lh.discharge_completed::text), '')::timestamp, va.last_anchorage_departure) IS NOT NULL
                AND COALESCE(la.last_discharge_completed, lvo.max_end, NULLIF(TRIM(lh.discharge_completed::text), '')::timestamp, va.last_anchorage_departure) BETWEEN
                    (%(live_from)s::date + INTERVAL '6 hours')
                AND
                    (%(live_to)s::date + INTERVAL '6 hours')
            )
            OR COALESCE(mv.actual_discharge, 0) > 0
          )

        GROUP BY
            lh.id,
            vh.id,
            vh.vcn_doc_num,
            lh.vessel_name,
            vh.vessel_name,
            vh.operation_type,
            lh.operation_type,
            vh.cargo_type,
            vc.cargo_name,
            vc.bl_quantity,
            vh.load_port,
            lh.material_po_number,
            vc.customer_name,
            vh.importer_exporter_name,
            la.anch_count,
            la.first_discharge_started,
            la.last_discharge_completed,
            lvo.min_start,
            lvo.max_end,
            lh.discharge_commenced,
            lh.discharge_completed,
            va.first_anchorage_arrival,
            va.last_anchorage_departure,
            vh.doc_date,
            v.nationality,
            mv.actual_discharge,
            inv_mv.invoice_numbers,
            inv_mv.invoice_statuses,
            vh.doc_status

        UNION ALL

        SELECT
            -COALESCE(l.source_id, 0) AS id,
            0 AS customer_detail_id,
            COALESCE(NULLIF(MAX(TRIM(l.source_display)), ''), 'MBC-' || COALESCE(l.source_id::text, '0')) AS vessel_name,
            'MBC' AS vessel_type,
            'Import' AS operation_type,
            NULL::text AS cargo_type,
            COALESCE(NULLIF(MAX(TRIM(l.cargo_name)), ''), '-') AS cargo_name,
            0 AS bl_qty_mt,
            ROUND(SUM(COALESCE(l.quantity, 0)::numeric), 2) AS actual_discharge,
            '-' AS load_port,
            '-' AS material_po,
            '-' AS consignee,
            (MIN(TO_DATE(LEFT(TRIM(l.entry_date), 10), 'YYYY-MM-DD'))::timestamp + INTERVAL '6 hours')::text AS discharge_commenced,
            (MAX(TO_DATE(LEFT(TRIM(l.entry_date), 10), 'YYYY-MM-DD'))::timestamp + INTERVAL '6 hours')::text AS discharge_completed,
            'INDIA' AS flag,
            '' AS invoice_number,
            'Deleted' AS status
        FROM lueu_lines l
        WHERE l.source_type = 'MBC'
          AND l.is_deleted IS NOT TRUE
          AND l.quantity IS NOT NULL
          AND NULLIF(TRIM(l.entry_date), '') IS NOT NULL
          AND LEFT(TRIM(l.entry_date), 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'
          AND TO_DATE(LEFT(TRIM(l.entry_date), 10), 'YYYY-MM-DD') >= %(live_from)s::date
          AND TO_DATE(LEFT(TRIM(l.entry_date), 10), 'YYYY-MM-DD') < %(live_to)s::date
          AND NOT EXISTS (
              SELECT 1 FROM mbc_header h WHERE h.id = l.source_id
          )
        GROUP BY l.source_id
        HAVING ROUND(SUM(COALESCE(l.quantity, 0)::numeric), 2) > 0

        ORDER BY discharge_commenced DESC;
"""


def _parse_report_date(value):
    try:
        return datetime.strptime(str(value).strip(), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _safe_number(value):
    if value is None:
        return 0.0
    try:
        return float(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return 0.0


def _backdated_ts(column):
    # Backdated migration stores these fields as VARCHAR.
    return f"""
        CASE
            WHEN NULLIF(TRIM({column}), '') IS NULL THEN NULL
            WHEN LOWER(TRIM({column})) IN
                 ('inprogress', 'in progress', '-', 'na', 'n/a', 'null')
                THEN NULL
            WHEN TRIM({column}) ~ '^\\d{{2}}/\\d{{2}}/\\d{{4}}\\s+\\d{{2}}:\\d{{2}}:\\d{{2}}$'
                THEN to_timestamp(TRIM({column}), 'DD/MM/YYYY HH24:MI:SS')
            WHEN TRIM({column}) ~ '^\\d{{2}}/\\d{{2}}/\\d{{4}}\\s+\\d{{2}}:\\d{{2}}$'
                THEN to_timestamp(TRIM({column}), 'DD/MM/YYYY HH24:MI')
            WHEN TRIM({column}) ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}([ T]\\d{{2}}:\\d{{2}}(:\\d{{2}}(\\.\\d+)?)?)?$'
                THEN TRIM({column})::timestamp
            ELSE NULL
        END
    """


def _cargo_header_key(row):
    """Deduplication/merge key so split-PO or partial-billing rows count actual_discharge once."""
    if row.get('merge_key'):
        return (row['merge_key'], row['vessel_type'])
    if row['vessel_type'] == 'MV':
        return (row['id'], row['vessel_type'], row['cargo_name'])
    return (row['id'], row['vessel_type'])


def _norm_vessel_key(name):
    """Normalize vessel/barge names across rp02_cargo_handling_backdated and rp01_historical_lueu."""
    s = (name or '').upper().strip()
    s = re.sub(r'^(M\.?\s*V\.?|M\.?\s*B\.?\s*C\.?)\s+', '', s)
    s = re.sub(r'\bI$', '1', s)
    s = re.sub(r'(\D)0+(\d+)', r'\1\2', s)
    return re.sub(r'[^A-Z0-9]+', '', s)


def _attach_april_historical_discharge(cur, bd_rows, hist_from, hist_to_excl):
    """Populate April actual_discharge on backdated rows from rp01_historical_lueu.

    Uses vessel + operational-day matching so multi-trip MBCs map cleanly to each
    trip and split-PO / partial-billing rows never double-count tonnage.
    """
    if not bd_rows or hist_from >= hist_to_excl:
        return

    cur.execute("""
        SELECT
            entry_date,
            COALESCE(NULLIF(TRIM(source_display), ''), NULLIF(TRIM(barge_name), ''), '') AS vessel_ref,
            COALESCE(quantity, 0)::numeric AS qty
        FROM rp01_historical_lueu
        WHERE entry_date >= %s::date
          AND entry_date <  %s::date
          AND quantity IS NOT NULL
    """, (hist_from.isoformat(), hist_to_excl.isoformat()))
    hist_rows = cur.fetchall()
    if not hist_rows:
        return

    bd_keys = sorted({_norm_vessel_key(r.get('vessel_name')) for r in bd_rows if r.get('vessel_name')})
    if not bd_keys:
        return

    mapped_cache = {}

    def _map_to_bd_key(raw_name):
        k = _norm_vessel_key(raw_name)
        if k in mapped_cache:
            return mapped_cache[k]
        if k in bd_keys or not k:
            mapped_cache[k] = k
            return k
        best, score = None, 0.0
        for bk in bd_keys:
            sc = SequenceMatcher(None, k, bk).ratio()
            if sc > score:
                best, score = bk, sc
        res = best if score >= 0.85 else k
        mapped_cache[k] = res
        return res

    hist_buckets = defaultdict(float)
    for hr in hist_rows:
        hk = _map_to_bd_key(hr['vessel_ref'])
        if hk:
            hist_buckets[(hk, hr['entry_date'])] += float(hr['qty'] or 0)

    def _parse_iso_dt(val):
        s = str(val or '').strip()
        if not s or s == 'InProgress':
            return None
        try:
            return datetime.fromisoformat(s.replace('\r', '').replace('\n', ''))
        except ValueError:
            return None

    def _op_day(dt_obj):
        return (dt_obj - timedelta(hours=6)).date()

    trips = {}
    trips_by_vk = defaultdict(list)
    for row in bd_rows:
        vk = _norm_vessel_key(row.get('vessel_name'))
        vtype = (row.get('vessel_type') or '').strip().upper()
        tkey = (vk, 'MV') if vtype == 'MV' else (vk, str(row.get('discharge_commenced') or ''))
        if tkey not in trips:
            comm_dt = _parse_iso_dt(row.get('discharge_commenced'))
            comp_dt = _parse_iso_dt(row.get('discharge_completed'))
            trip = {
                'tkey': tkey,
                'vk': vk,
                'comm_dt': comm_dt,
                'comp_dt': comp_dt,
                'rows': [],
                'bl_sum': 0.0,
                'actual': 0.0,
            }
            trips[tkey] = trip
            trips_by_vk[vk].append(trip)
        trips[tkey]['rows'].append(row)
        bl_val = _safe_number(row.get('bl_qty_mt'))
        if bl_val > 0:
            trips[tkey]['bl_sum'] += bl_val

    default_end_day = hist_to_excl - timedelta(days=1)

    for (vk, edate), qty in sorted(hist_buckets.items()):
        if qty == 0:
            continue
        cand = trips_by_vk.get(vk, [])
        if not cand:
            continue
        if len(cand) == 1:
            cand[0]['actual'] += qty
            continue

        strict = []
        for t in cand:
            if not t['comm_dt']:
                continue
            c0 = _op_day(t['comm_dt'])
            c1 = _op_day(t['comp_dt']) if t['comp_dt'] else default_end_day
            if c0 <= edate <= c1:
                strict.append((0 if t['actual'] == 0 else 1, abs((edate - c0).days), abs(t['bl_sum'] - (t['actual'] + qty)), t))
        if strict:
            strict.sort(key=lambda x: (x[0], x[1], x[2]))
            strict[0][3]['actual'] += qty
            continue

        padded = []
        for t in cand:
            if not t['comm_dt']:
                continue
            c0 = _op_day(t['comm_dt']) - timedelta(days=1)
            c1 = (_op_day(t['comp_dt']) if t['comp_dt'] else default_end_day) + timedelta(days=1)
            if c0 <= edate <= c1:
                padded.append((0 if t['actual'] == 0 else 1, abs((edate - _op_day(t['comm_dt'])).days), abs(t['bl_sum'] - (t['actual'] + qty)), t))
        if padded:
            padded.sort(key=lambda x: (x[0], x[1], x[2]))
            padded[0][3]['actual'] += qty
        else:
            with_comm = [t for t in cand if t['comm_dt']]
            target = min(with_comm, key=lambda t: abs((edate - _op_day(t['comm_dt'])).days)) if with_comm else cand[0]
            target['actual'] += qty

    for trip in trips.values():
        alloc = round(trip['actual'], 2)
        if alloc <= 0:
            continue
        merge_key = f"bd_{trip['tkey'][0]}_{trip['tkey'][1]}"
        primary = next((r for r in trip['rows'] if _safe_number(r.get('bl_qty_mt')) > 0), trip['rows'][0])
        for row in trip['rows']:
            row['merge_key'] = merge_key
            row['actual_discharge'] = str(alloc) if row is primary else '0'


def _fetch_backdated_rows(cur, from_date, to_date):
    start = _parse_report_date(from_date)
    end = _parse_report_date(to_date)
    if not start or not end:
        return []

    start = max(start, CARGO_BACKDATED_FROM)
    exclusive_end = end >= CARGO_LIVE_FROM
    end = min(end, CARGO_LIVE_FROM)
    if start > end:
        return []

    commenced = _backdated_ts('discharge_commenced')
    completed = _backdated_ts('discharge_completed')
    upper_op = '<' if exclusive_end else '<='

    sql = f"""
        SELECT
            id,
            0 AS customer_detail_id,
            COALESCE(NULLIF(TRIM(vessel_name), ''), '-') AS vessel_name,
            COALESCE(NULLIF(TRIM(vessel_type), ''), '-') AS vessel_type,
            COALESCE(NULLIF(TRIM(cargo_type), ''), '-') AS cargo_type,
            COALESCE(NULLIF(TRIM(cargo_name), ''), '-') AS cargo_name,
            COALESCE(NULLIF(TRIM(bl_qty_mt), ''), '0') AS bl_qty_mt,
            COALESCE(NULLIF(TRIM(actual_discharge), ''), '0') AS actual_discharge,
            COALESCE(NULLIF(TRIM(load_port), ''), '-') AS load_port,
            COALESCE(NULLIF(TRIM(material_po), ''), '-') AS material_po,
            COALESCE(NULLIF(TRIM(consignee), ''), '-') AS consignee,
            ({commenced})::text AS discharge_commenced,
            CASE
                WHEN ({completed}) IS NOT NULL
                 AND ({completed}) {upper_op} (%s::date + INTERVAL '6 hours')
                    THEN ({completed})::text
                WHEN ({commenced}) IS NOT NULL
                    THEN 'InProgress'
                ELSE ({completed})::text
            END AS discharge_completed,
            COALESCE(NULLIF(TRIM(flag), ''), '-') AS flag,
            COALESCE(NULLIF(TRIM(invoice_number), ''), '') AS invoice_number,
            COALESCE(NULLIF(TRIM(status), ''), '-') AS status
        FROM rp02_cargo_handling_backdated
        WHERE
            (({commenced}) >= (%s::date + INTERVAL '6 hours')
             AND ({commenced}) {upper_op} (%s::date + INTERVAL '6 hours'))
            OR
            (({completed}) IS NOT NULL
             AND ({completed}) >= (%s::date + INTERVAL '6 hours')
             AND ({completed}) {upper_op} (%s::date + INTERVAL '6 hours'))
        ORDER BY ({commenced}) DESC NULLS LAST, id ASC
    """
    cur.execute(sql, (end.isoformat(),
                      start.isoformat(), end.isoformat(),
                      start.isoformat(), end.isoformat()))
    rows = [dict(r) for r in cur.fetchall()]
    for row in rows:
        row['merge_key'] = f"bd_{row['id']}"
    hist_to_excl = end if exclusive_end else (end + timedelta(days=1) if start == end else end)
    _attach_april_historical_discharge(cur, rows, start, min(hist_to_excl, CARGO_LIVE_FROM))
    return rows



def _debug_count(cur, sql, params=None):
    """Return COUNT(*) safely for both dict and tuple cursor types."""
    cur.execute(sql, params or ())
    row = cur.fetchone()

    if row is None:
        return 0

    # get_cursor() may use RealDictCursor / DictCursor.
    if isinstance(row, dict):
        if 'count' in row:
            return int(row['count'] or 0)
        if row:
            return int(next(iter(row.values())) or 0)

    # Normal tuple/list cursor.
    try:
        return int(row[0] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _debug_live_cargo_data(cur, from_date, to_date):
    """Print diagnostic counts for the live MBC/MV source tables."""

    print("\\n" + "=" * 90)
    print("CARGO REPORT LIVE DATA DIAGNOSTIC")
    print("FROM:", from_date)
    print("TO  :", to_date)
    print("=" * 90)

    # --------------------------------------------------------
    # MBC
    # --------------------------------------------------------

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM mbc_discharge_port_lines
        WHERE NULLIF(TRIM(unloading_commenced), '') IS NOT NULL
    """)
    print("MBC WITH UNLOADING COMMENCED:", count)

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM mbc_export_load_port_lines
        WHERE NULLIF(TRIM(loading_commenced), '') IS NOT NULL
    """)
    print("MBC EXPORT WITH LOADING COMMENCED:", count)

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM mbc_discharge_port_lines
        WHERE NULLIF(TRIM(unloading_commenced), '') IS NOT NULL
          AND NULLIF(TRIM(unloading_commenced), '')::timestamp >= %s::date
          AND NULLIF(TRIM(unloading_commenced), '')::timestamp <
              (%s::date + INTERVAL '1 day')
    """, (from_date, to_date))
    print("MBC COMMENCED IN SELECTED PERIOD:", count)

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM mbc_discharge_port_lines
        WHERE NULLIF(TRIM(unloading_completed), '') IS NOT NULL
          AND NULLIF(TRIM(unloading_completed), '')::timestamp >= %s::date
          AND NULLIF(TRIM(unloading_completed), '')::timestamp <
              (%s::date + INTERVAL '1 day')
    """, (from_date, to_date))
    print("MBC COMPLETED IN SELECTED PERIOD:", count)

    # --------------------------------------------------------
    # MV
    # --------------------------------------------------------

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM ldud_anchorage
        WHERE discharge_started IS NOT NULL
    """)
    print("MV WITH DISCHARGE STARTED:", count)

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM ldud_anchorage
        WHERE discharge_started IS NOT NULL
          AND discharge_started >= %s::date
          AND discharge_started < (%s::date + INTERVAL '1 day')
    """, (from_date, to_date))
    print("MV STARTED IN SELECTED PERIOD:", count)

    count = _debug_count(cur, """
        SELECT COUNT(*) AS count
        FROM ldud_anchorage
        WHERE discharge_commenced IS NOT NULL
          AND discharge_commenced >= %s::date
          AND discharge_commenced < (%s::date + INTERVAL '1 day')
    """, (from_date, to_date))
    print("MV COMPLETED IN SELECTED PERIOD:", count)

    # --------------------------------------------------------
    # Show latest actual dates. This is useful if the counts
    # above are zero because the live data uses another date.
    # --------------------------------------------------------

    cur.execute("""
        SELECT
            mbc_id,
            unloading_commenced,
            unloading_completed
        FROM mbc_discharge_port_lines
        WHERE NULLIF(TRIM(unloading_commenced), '') IS NOT NULL
        ORDER BY NULLIF(TRIM(unloading_commenced), '')::timestamp DESC
        LIMIT 10
    """)

    mbc_samples = cur.fetchall()
    print("\\nLATEST MBC DATE SAMPLES:")
    for row in mbc_samples:
        print(row)

    cur.execute("""
        SELECT
            ldud_id,
            discharge_started,
            discharge_commenced
        FROM ldud_anchorage
        WHERE discharge_started IS NOT NULL
        ORDER BY discharge_started DESC
        LIMIT 10
    """)

    mv_samples = cur.fetchall()
    print("\\nLATEST MV DATE SAMPLES:")
    for row in mv_samples:
        print(row)

    print("=" * 90)
    print("END CARGO REPORT LIVE DATA DIAGNOSTIC")
    print("=" * 90)


def _split_dates(from_date, to_date):
    start = _parse_report_date(from_date)
    end = _parse_report_date(to_date)
    if not start or not end:
        return None, None, None, None, 'Valid From Date and To Date are required.'
    if start < CARGO_BACKDATED_FROM:
        return None, None, None, None, 'Reports before 01-Apr-2026 are not available.'
    if start > end:
        return None, None, None, None, 'From Date should not be greater than To Date.'

    bd_from = start if start < CARGO_LIVE_FROM else None
    bd_to = min(end, CARGO_LIVE_FROM) if bd_from else None
    live_from = max(start, CARGO_LIVE_FROM) if (end > CARGO_LIVE_FROM or (start >= CARGO_LIVE_FROM and end >= CARGO_LIVE_FROM)) else None
    live_to = end if live_from else None
    return bd_from, bd_to, live_from, live_to, None


# =========================================================
# FETCH REPORT DATA
# =========================================================

@bp.route('/api/cargo-report')
@login_required
def get_cargo_report():

    from_date = request.args.get('from_date')
    to_date   = request.args.get('to_date')

    conn = get_db()
    cur  = get_cursor(conn)

    try:

        query = LIVE_CARGO_QUERY


        bd_from, bd_to, live_from, live_to, range_error = _split_dates(
            from_date, to_date
        )
        if range_error:
            return jsonify({'success': False, 'message': range_error}), 400

        rows = []

        # ---------------------------------------------------------
        # APRIL-JUNE 2026
        # Read ONLY from rp02_cargo_handling_backdated.
        # ---------------------------------------------------------
        backdated_rows = []
        if bd_from and bd_to:
            backdated_rows = _fetch_backdated_rows(
                cur, bd_from.isoformat(), bd_to.isoformat()
            )
            print(
                "CARGO REPORT BACKDATED RANGE:",
                bd_from, "->", bd_to,
                "ROWS:", len(backdated_rows)
            )
            rows.extend(backdated_rows)

        # ---------------------------------------------------------
        # JULY 2026 ONWARD
        # Use the ORIGINAL LIVE QUERY and ORIGINAL LIVE LOGIC.
        # No new July-specific SQL filter is added here.
        # ---------------------------------------------------------
        live_rows = []
        if live_from and live_to:
            print("=" * 80)
            print("CARGO REPORT LIVE RANGE")
            print("LIVE FROM:", live_from)
            print("LIVE TO  :", live_to)
            print("=" * 80)

            _debug_live_cargo_data(
                cur,
                live_from.isoformat(),
                live_to.isoformat()
            )

            cur.execute(
                query,
                {
                    'live_from': live_from.isoformat(),
                    'live_to': live_to.isoformat(),
                }
            )
            live_rows = cur.fetchall()

            print("LIVE QUERY ROW COUNT:", len(live_rows))
            if live_rows:
                print("FIRST LIVE ROW:", live_rows[0])
                print("LAST LIVE ROW :", live_rows[-1])
            else:
                print("!!! LIVE QUERY RETURNED ZERO ROWS !!!")

            rows.extend(live_rows)

        print("FINAL CARGO REPORT ROW COUNT:", len(rows))
        print("=" * 80)

        rows.sort(
            key=lambda r: str(r.get('discharge_commenced') or ''),
            reverse=True
        )

        data = []

        seen_actual_keys = set()


        for row in rows:

            header_key = _cargo_header_key(row)


            raw_actual = (
                _safe_number(row['actual_discharge'])
            )


            if header_key in seen_actual_keys:

                actual_val = 0

            else:

                actual_val = raw_actual
                seen_actual_keys.add(header_key)


            data.append({

                'id':
                    row['id'],

                'vessel_name':
                    row['vessel_name'] or '-',

                'vessel_type':
                    row['vessel_type'] or '-',

                'operation_type':
                    row.get('operation_type') or '-',

                'material_po':
                    row['material_po'] or '-',

                'cargo_type':
                    row['cargo_type'] or '-',

                'cargo_name':
                    row['cargo_name'] or '-',

                'bl_qty_mt':
                    _safe_number(row['bl_qty_mt']),

                'actual_discharge':
                    actual_val,

                'load_port':
                    row['load_port'] or '-',

                'consignee':
                    row['consignee'] or '-',

                'customer_detail_id':
                    row['customer_detail_id'] or '-',

                'discharge_commenced':
                    datetime.fromisoformat(
                        str(
                            row['discharge_commenced']
                        )
                        .replace('\r', '')
                        .replace('\n', '')
                        .strip()
                    ).strftime(
                        '%d/%m/%Y %H:%M'
                    )
                    if row['discharge_commenced']
                    else '-',

                'discharge_completed':
                    'InProgress'
                    if str(
                        row['discharge_completed']
                    ).strip() == 'InProgress'

                    else datetime.fromisoformat(
                        str(
                            row['discharge_completed']
                        )
                        .replace('\r', '')
                        .replace('\n', '')
                        .strip()
                    ).strftime(
                        '%d/%m/%Y %H:%M'
                    )
                    if row['discharge_completed']
                    else 'InProgress',

                'flag':
                    row['flag'] or '-',

                # Invoice number is now resolved from the exact
                # Material PO -> bill_id -> invoice_lines -> invoice_header
                # relationship for MBC records.
                'invoice_number':
                    row['invoice_number'] or 'NA',

                'status':
                    row['status'] or '-',
            })


        return jsonify({
            'success': True,
            'data': data
        })


    except Exception as e:

        print(
            'CARGO REPORT ERROR:',
            e
        )

        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


    finally:

        cur.close()
        conn.close()

@bp.route('/api/update-material-po', methods=['POST'])
@login_required
def update_material_po():

    conn = get_db()
    cur = get_cursor(conn)

    try:

        data = request.get_json()
        

        print("UPDATE REQUEST:", data)

        record_id = data.get('id')
        customer_detail_id = data.get('customer_detail_id')
        vessel_type = data.get('vessel_type')
        material_po = data.get('material_po')

        if not record_id:
            return jsonify({
                'success': False,
                'message': 'Record ID missing'
            }), 400

        if vessel_type == 'MV':

            cur.execute("""
                UPDATE ldud_header
                SET material_po_number = %s
                WHERE id = %s
            """, (material_po, record_id))

        elif vessel_type == 'MBC':

            cur.execute("""
            UPDATE mbc_customer_details
            SET material_po = %s
            WHERE id = %s
        """, (material_po, customer_detail_id))

        else:

            return jsonify({
                'success': False,
                'message': f'Invalid vessel type: {vessel_type}'
            }), 400

        conn.commit()

        return jsonify({
            'success': True
        })

    except Exception as e:

        conn.rollback()
        print("UPDATE ERROR:", str(e))

        return jsonify({
            'success': False,
            'message': str(e)
        }), 500

    finally:
        cur.close()
        conn.close()


# =========================================================
# DOWNLOAD FULL REPORT
# =========================================================

@bp.route('/api/module/RP01/cargo-report/download/')
@login_required
def download_cargo_handling_report():

    from_date = request.args.get('from_date')
    to_date   = request.args.get('to_date')

    if not from_date or not to_date:
        return jsonify({
            'success': False,
            'message': 'from_date and to_date are required'
        }), 400

    conn = get_db()
    cur  = get_cursor(conn)

    try:

        query = LIVE_CARGO_QUERY




        bd_from, bd_to, live_from, live_to, range_error = _split_dates(
            from_date, to_date
        )
        if range_error:
            return jsonify({'success': False, 'message': range_error}), 400

        rows = []

        # ---------------------------------------------------------
        # APRIL-JUNE 2026 -> BACKDATED TABLE
        # ---------------------------------------------------------
        if bd_from and bd_to:
            backdated_rows = _fetch_backdated_rows(
                cur, bd_from.isoformat(), bd_to.isoformat()
            )
            print(
                "CARGO REPORT DOWNLOAD BACKDATED RANGE:",
                bd_from, "->", bd_to,
                "ROWS:", len(backdated_rows)
            )
            rows.extend(backdated_rows)

        # ---------------------------------------------------------
        # JULY 2026 ONWARD -> ORIGINAL LIVE QUERY
        # ---------------------------------------------------------
        if live_from and live_to:
            print(
                "CARGO REPORT DOWNLOAD LIVE RANGE:",
                live_from, "->", live_to
            )

            cur.execute(
                query,
                {
                    'live_from': live_from.isoformat(),
                    'live_to': live_to.isoformat(),
                }
            )
            live_rows = cur.fetchall()
            print("CARGO REPORT DOWNLOAD LIVE ROW COUNT:", len(live_rows))
            rows.extend(live_rows)

        print("CARGO REPORT DOWNLOAD FINAL ROW COUNT:", len(rows))

        rows.sort(
            key=lambda r: str(r.get('discharge_commenced') or ''),
            reverse=True
        )




        wb = Workbook()

        ws = wb.active

        ws.title = 'Cargo Handling Report'




        thin = Side(
            style='thin',
            color='B8860B'
        )

        thick = Side(
            style='medium',
            color='B8860B'
        )


        bdr_thin = Border(
            left=thin,
            right=thin,
            top=thin,
            bottom=thin
        )


        bdr_thick = Border(
            left=thick,
            right=thick,
            top=thick,
            bottom=thick
        )


        fill_title = PatternFill(
            'solid',
            fgColor='F4B942'
        )


        fill_header = PatternFill(
            'solid',
            fgColor='E8E7B5'
        )


        fill_even = PatternFill(
            'solid',
            fgColor='EBF3FB'
        )


        fill_odd = PatternFill(
            'solid',
            fgColor='FFFFFF'
        )


        fill_total = PatternFill(
            'solid',
            fgColor='FFFF00'
        )


        font_title = Font(
            name='Arial',
            bold=True,
            size=13,
            color='000000'
        )


        font_header = Font(
            name='Arial',
            bold=True,
            size=11,
            color='000000'
        )


        font_data = Font(
            name='Arial',
            size=11,
            color='344054'
        )


        font_total = Font(
            name='Arial',
            bold=True,
            size=11,
            color='000000'
        )


        align_ctr = Alignment(
            horizontal='center',
            vertical='center',
            wrap_text=True
        )


        align_left = Alignment(
            horizontal='left',
            vertical='center',
            wrap_text=True
        )




        headers = [

            'Sr No',

            'M.Vessel Name',

            'MV/MBC',

            'Material PO',

            'Type',

            'Cargo',

            'B/L Qty.\n(MT)',

            'Actual Discharge\n(MT)',

            'Load Port',

            'Discharge\nCommence',

            'Discharge\nCompleted',

            'Consignee /\nCustomer',

            'Flag',

            'Invoice No.',

            'Status'

        ]


        col_widths = [

            7,
            40,
            9,
            16,
            9,
            16,
            12,
            24,
            20,
            22,
            22,
            22,
            18,
            22,
            14

        ]


        num_cols = len(headers)




        ws.merge_cells(
            start_row=1,
            start_column=1,
            end_row=1,
            end_column=num_cols
        )


        title_cell = ws.cell(
            row=1,
            column=1
        )


        title_cell.value = (
            'Cargo Handling details_JSW Dharamtar Port'
        )


        title_cell.font = font_title

        title_cell.fill = fill_title

        title_cell.alignment = align_ctr

        title_cell.border = bdr_thick


        ws.row_dimensions[1].height = 28




        for col, (hdr, width) in enumerate(
            zip(headers, col_widths),
            start=1
        ):

            cell = ws.cell(
                row=2,
                column=col
            )


            cell.value = hdr

            cell.font = font_header

            cell.fill = fill_header

            cell.alignment = align_ctr

            cell.border = bdr_thin


            ws.column_dimensions[
                get_column_letter(col)
            ].width = width


        ws.row_dimensions[2].height = 32




        total_qty = 0

        total_actual = 0

        data_start = 3


        seen_actual_keys = set()

        header_keys = []


        for idx, row in enumerate(
            rows,
            start=1
        ):

            r = data_start + idx - 1


            qty = (
                _safe_number(row['bl_qty_mt'])
            )


            raw_actual = (
                _safe_number(row['actual_discharge'])
            )


            header_key = _cargo_header_key(row)


            header_keys.append(
                header_key
            )


            if header_key in seen_actual_keys:

                actual = 0

            else:

                actual = raw_actual

                seen_actual_keys.add(
                    header_key
                )


            total_qty += qty

            total_actual += actual


            fill = (
                fill_even
                if idx % 2 == 0
                else fill_odd
            )


            values = [

                idx,

                row['vessel_name'] or '',

                row['vessel_type'] or '',

                row['material_po'] or '',

                row['cargo_type'] or '',

                row['cargo_name'] or '',

                qty,

                actual,

                row['load_port'] or '',


                (
                    datetime.fromisoformat(
                        str(
                            row['discharge_commenced']
                        )
                    ).strftime(
                        '%d/%m/%Y %H:%M'
                    )
                    if row['discharge_commenced']
                    else ''
                ),


                (
                    'InProgress'

                    if str(
                        row['discharge_completed']
                    ).strip() == 'InProgress'

                    else datetime.fromisoformat(
                        str(
                            row['discharge_completed']
                        )
                        .replace('\r', '')
                        .replace('\n', '')
                        .strip()
                    ).strftime(
                        '%d/%m/%Y %H:%M'
                    )

                    if row['discharge_completed']

                    else ''
                ),


                row['consignee'] or '',

                row['flag'] or '',

                row['invoice_number'] or '',

                row['status'] or '-'

            ]


            for col, val in enumerate(
                values,
                start=1
            ):

                cell = ws.cell(
                    row=r,
                    column=col
                )


                cell.value = val

                cell.font = font_data

                cell.fill = fill

                cell.border = bdr_thin


                cell.alignment = (
                    align_ctr
                    if col in [
                        1,
                        3,
                        7,
                        8,
                        15
                    ]
                    else align_left
                )


            ws.row_dimensions[r].height = 20




        if rows:

            merge_start = data_start


            for row_no in range(
                data_start + 1,
                data_start + len(rows)
            ):

                prev_key = header_keys[
                    row_no - 1 - data_start
                ]


                curr_key = header_keys[
                    row_no - data_start
                ]


                if prev_key != curr_key:

                    if row_no - merge_start > 1:

                        ws.merge_cells(
                            start_row=merge_start,
                            start_column=8,
                            end_row=row_no - 1,
                            end_column=8
                        )


                        ws.cell(
                            row=merge_start,
                            column=8
                        ).alignment = align_ctr


                    merge_start = row_no


            last_row = (
                data_start +
                len(rows) -
                1
            )


            if last_row - merge_start >= 1:

                ws.merge_cells(
                    start_row=merge_start,
                    start_column=8,
                    end_row=last_row,
                    end_column=8
                )


                ws.cell(
                    row=merge_start,
                    column=8
                ).alignment = align_ctr




        total_row = (
            data_start +
            len(rows)
        )


        ws.merge_cells(
            start_row=total_row,
            start_column=5,
            end_row=total_row,
            end_column=6
        )


        lbl = ws.cell(
            row=total_row,
            column=5
        )


        lbl.value = 'Total'

        lbl.font = font_total

        lbl.fill = fill_header

        lbl.alignment = align_ctr

        lbl.border = bdr_thin


        bl_cell = ws.cell(
            row=total_row,
            column=7
        )


        bl_cell.value = total_qty

        bl_cell.font = font_total

        bl_cell.fill = fill_total

        bl_cell.alignment = align_ctr

        bl_cell.border = bdr_thin

        bl_cell.number_format = '#,##0'


        act_cell = ws.cell(
            row=total_row,
            column=8
        )


        act_cell.value = total_actual

        act_cell.font = font_total

        act_cell.fill = fill_total

        act_cell.alignment = align_ctr

        act_cell.border = bdr_thin

        act_cell.number_format = '#,##0'




        for col in [
            1,
            2,
            3,
            4,
            9,
            10,
            11,
            12,
            13,
            14,
            15
        ]:

            c = ws.cell(
                row=total_row,
                column=col
            )


            c.fill = fill_header

            c.border = bdr_thin


        ws.row_dimensions[
            total_row
        ].height = 20




        ws.freeze_panes = 'A3'




        output = BytesIO()

        wb.save(output)

        output.seek(0)


        return send_file(

            output,

            as_attachment=True,

            download_name=
                'Cargo_Handling_Report.xlsx',

            mimetype=
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

        )


    except Exception as e:

        print(
            'ERROR DOWNLOADING REPORT:',
            str(e)
        )


        return jsonify({

            'success': False,

            'message': str(e)

        }), 500


    finally:

        cur.close()

        conn.close()