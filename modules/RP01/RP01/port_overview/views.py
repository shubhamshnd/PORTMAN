import logging
import json
import calendar
import re
from datetime import date, datetime, timedelta
from functools import wraps

from flask import render_template, session, redirect, url_for, jsonify, request

from .. import bp
from database import get_db, get_cursor
from ..daily_ops.model import fy_label
from ..shift_report.views import _fetch_delays, _fetch_shift_pivot
from ..Barge_Position_Report.views import _fetch_tide_data, _fetch_all_barges
from weather_service import get_weather

log = logging.getLogger(__name__)

_SAFE_LUEU_DATE = (
    "CASE WHEN BTRIM(l.entry_date) ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}' "
    "THEN LEFT(BTRIM(l.entry_date), 10)::date END"
)


def _safe_num(val, default=0.0):
    """Parse numeric or comma-formatted text safely without raising ValueError."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(',', '')
    if not s:
        return default
    try:
        return float(s)
    except ValueError:
        return default

IMAGE_SIZE = (941, 1672)  # static/img/Clean_berths.png natural pixel size


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


@bp.route('/module/RP01/port-overview/')
@login_required
def port_overview_index():
    return render_template('port_overview/port_overview.html', username=session.get('username'))


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def _load_berth_layout():
    """Berth positions live on port_berth_master.image_position (PBM01)."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        SELECT berth_name, image_position
        FROM port_berth_master
        WHERE image_position IS NOT NULL
        ORDER BY berth_sequence NULLS LAST, berth_name
    """)
    rows = cur.fetchall()
    conn.close()

    berths = []
    for r in rows:
        pos = r['image_position']
        if isinstance(pos, str):
            try:
                pos = json.loads(pos)
            except Exception:
                pos = None
        if not pos:
            continue
        berths.append({
            'label': r['berth_name'],
            'cx':    pos.get('cx'),
            'cy':    pos.get('cy'),
            'w':     pos.get('w'),
            'h':     pos.get('h'),
            'angle': pos.get('angle', 0),
        })
    return {'image': 'Clean_berths.png', 'image_size': list(IMAGE_SIZE), 'berths': berths}


# Bank position -> tier outboard of the jetty face (A/S hugs the berth,
# D/B is double-banked outboard of it, and so on).
_TIER = {'A/S': 0, 'D/B': 1, 'T/B': 2, 'F/B': 3, 'S/B': 4}

def _fetch_last_lueu_completion():
    """Most recent LUEU discharge-completion time per barge/MBC.

    lueu_lines has no dedicated "completed" flag — to_time (paired with
    entry_date, since to_time alone is just a clock reading) is the
    closest thing to a completion timestamp for a logged interval.
    Takes the latest row per barge_name (by entry_date, then id as a
    tiebreaker within the same date).
    """
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        SELECT DISTINCT ON (UPPER(TRIM(barge_name)))
               UPPER(TRIM(barge_name)) AS barge_key,
               entry_date,
               from_time,
               to_time
        FROM lueu_lines
        WHERE is_deleted IS NOT TRUE
          AND COALESCE(TRIM(barge_name), '') <> ''
          AND COALESCE(TRIM(to_time), '') <> ''
          AND COALESCE(TRIM(entry_date), '') <> ''
        ORDER BY UPPER(TRIM(barge_name)), entry_date DESC, id DESC
    """)
    rows = cur.fetchall()
    conn.close()
    return {
        r['barge_key']: f"{r['entry_date']} {r['to_time']}".strip()
        for r in rows
    }


def _fetch_berth_occupancy():
    """Latest saved Barge Position berth layout, refreshed with live balances."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        SELECT berth_layout FROM barge_position_report
            WHERE berth_layout IS NOT NULL
              AND jsonb_array_length(berth_layout) > 0
            ORDER BY
                report_date DESC,
                CASE shift
                    WHEN 'C' THEN 3
                    WHEN 'B' THEN 2
                    WHEN 'A' THEN 1
                    ELSE 0
                END DESC,
                updated_at DESC
        LIMIT 1
    """)
    row = cur.fetchone()
    conn.close()
    layout = (row['berth_layout'] if row else []) or []
    if isinstance(layout, str):
        try:
            layout = json.loads(layout)
        except Exception:
            layout = []

    live_rows, _ = _fetch_all_barges()
    live = {(b.get('name') or '').strip().upper(): b for b in live_rows}
    last_completed = _fetch_last_lueu_completion()   # <-- NEW

    occupancy = {}
    for item in layout:
        berth = (item.get('berth') or '').strip().upper()
        name = (item.get('name') or '').strip()
        if not berth or berth == 'WAITING' or not name:
            continue
        lv = live.get(name.upper())
        # The saved Barge Position layout is authoritative for placement.
        # Keep the item visible even when the live row cannot be matched;
        # live quantities and status still replace the saved values when found.
        commenced = (item.get('unloading_commenced') or item.get('commence_discharge_berth') or '').strip()
        if not commenced and lv:
            commenced = (lv.get('unloading_commenced') or lv.get('commence_discharge_berth') or '').strip()
        position = (item.get('position') or 'A/S').upper()
        lv_bal = lv.get('balance_qty') if lv else None
        lv_tot = lv.get('total_qty') if lv else None
        balance = _safe_num(lv_bal if lv_bal is not None else (item.get('balance') if item.get('balance') is not None else 0))
        total_qty = _safe_num(lv_tot if lv_tot is not None else (item.get('total') if item.get('total') is not None else item.get('qty')))
        occupancy.setdefault(berth, []).append({
            'name':        name,
            'type':        (item.get('type') or 'BARGE').upper(),
            'cargo':       (lv.get('cargo') if lv else None) or item.get('cargo') or '',
            'position':    position,
            'tier':        _TIER.get(position, 0),
            'total_qty':   total_qty,
            'balance_qty': balance,
            'status':      ('Discharge Completed' if balance <= 0 else 'Under Discharge') if commenced else 'Waiting',
            'commenced':   commenced,
            'last_completed': last_completed.get(name.upper(), ''),
        })
    return occupancy


def _val(row, *fields):
    """First non-blank value among fields ('' if none). Dates here are text."""
    for f in fields:
        v = str(row.get(f) or '').strip()
        if v:
            return v
    return ''


# Anything logged at the port. Once one of these exists the vessel has arrived,
# so it is no longer upcoming — this is the "nothing after Gull Island" test.
_BARGE_AT_PORT = ('amf_at_port', 'along_side_berth', 'commence_discharge_berth',
                  'completed_discharge_berth', 'cast_off_berth', 'cast_off_port')
_MBC_AT_PORT = ('arrived_yellow_crane', 'vessel_arrival_port', 'vessel_all_made_fast',
                'unloading_commenced', 'cleaning_commenced', 'cleaning_completed',
                'unloading_completed', 'vessel_cast_off', 'sailed_out_load_port')


def _upcoming_arrivals():
    """Departed Gull Island, nothing logged at the port since — inbound now.

    Barge rule: loaded (loading done / cast off the MV) + an aweigh-from-Gull-
    Island time + nothing at the port yet. LDUD01 has two aweigh columns and
    the grids disagree on which carries the loaded leg — Import labels
    aweigh_gull_island_empty "Aweigh Gull Island (Loaded)", Export uses
    aweigh_gull_island — so accept either. Requiring "loaded" is what keeps the
    outbound empty leg (which also sets an aweigh) out of the list.
    Export LDUDs sail away from the port, never toward a berth, so they're out.
    """
    conn = get_db()
    cur = get_cursor(conn)

    # Latest line per barge by id: trips are entered as they happen, and the
    # newest trip is not necessarily on the newest LDUD document.
    cur.execute("""
        SELECT DISTINCT ON (UPPER(TRIM(l.barge_name)))
               TRIM(l.barge_name)                AS name,
               l.cargo_name,
               COALESCE(l.discharge_quantity, 0) AS qty,
               l.aweigh_gull_island_empty, l.aweigh_gull_island,
               l.completed_loading, l.cast_off_mv,
               l.amf_at_port, l.along_side_berth, l.commence_discharge_berth,
               l.completed_discharge_berth, l.cast_off_berth, l.cast_off_port
        FROM ldud_barge_lines l
        JOIN ldud_header h ON h.id = l.ldud_id
        WHERE COALESCE(TRIM(l.barge_name), '') <> ''
          AND COALESCE(h.operation_type, '') <> 'Export'
        ORDER BY UPPER(TRIM(l.barge_name)), l.id DESC
    """)
    upcoming = []
    for r in cur.fetchall():
        since = _val(r, 'aweigh_gull_island_empty', 'aweigh_gull_island')
        loaded = _val(r, 'completed_loading', 'cast_off_mv')
        if since and loaded and not _val(r, *_BARGE_AT_PORT):
            upcoming.append({'type': 'BARGE', 'name': r['name'], 'cargo': r['cargo_name'] or '',
                             'qty': float(r['qty'] or 0), 'since': _fmt_since(since)})

    cur.execute("""
        SELECT DISTINCT ON (UPPER(TRIM(h.mbc_name)))
               TRIM(h.mbc_name)           AS name,
               h.cargo_name,
               COALESCE(h.bl_quantity, 0) AS qty,
               d.departure_gull_island,
               d.arrived_yellow_crane, d.vessel_arrival_port, d.vessel_all_made_fast,
               d.unloading_commenced, d.cleaning_commenced, d.cleaning_completed,
               d.unloading_completed, d.vessel_cast_off, d.sailed_out_load_port
        FROM mbc_discharge_port_lines d
        JOIN mbc_header h ON h.id = d.mbc_id
        WHERE COALESCE(TRIM(h.mbc_name), '') <> ''
        ORDER BY UPPER(TRIM(h.mbc_name)), d.id DESC
    """)
    for r in cur.fetchall():
        since = _val(r, 'departure_gull_island')
        if since and not _val(r, *_MBC_AT_PORT):
            upcoming.append({'type': 'MBC', 'name': r['name'], 'cargo': r['cargo_name'] or '',
                             'qty': float(r['qty'] or 0), 'since': _fmt_since(since)})

    conn.close()
    upcoming.sort(key=lambda u: u['since'])
    return upcoming


def _fmt_since(v):
    """'2026-08-04 09:15:00' -> '04/08 09:15'; leave anything odd as-is."""
    if not v:
        return ''
    s = str(v).strip().replace('T', ' ')
    for n, fmt in ((19, '%Y-%m-%d %H:%M:%S'), (16, '%Y-%m-%d %H:%M')):
        try:
            return datetime.strptime(s[:n], fmt).strftime('%d/%m %H:%M')
        except Exception:
            pass
    return s


def _current_shift_code(now=None):
    hour = (now or datetime.now()).hour
    if 6 <= hour < 14:
        return 'A'
    if 14 <= hour < 22:
        return 'B'
    return 'C'

def _operational_date(now=None):
    """RP01's business day runs 6:00 AM -> 6:00 AM, not midnight -> midnight
    (shift A starts at 6). Before 6 AM, cards/delays should still reflect
    the previous calendar day, not an empty new one."""
    now = now or datetime.now()
    d = now.date()
    if now.hour < 6:
        d -= timedelta(days=1)
    return d


def _todays_notes():
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        SELECT notes FROM barge_position_report
        WHERE report_date = %s AND shift = %s
    """, (_operational_date().strftime('%Y-%m-%d'), _current_shift_code()))
    row = cur.fetchone()
    conn.close()
    if not row:
        return []
    notes = row['notes']
    if isinstance(notes, str):
        try:
            notes = json.loads(notes)
        except Exception:
            notes = []
    return notes or []

def _current_shift_incharge():
    """Shift in-charge for the current shift, from barge_position_report."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        SELECT shift_incharge FROM barge_position_report
        WHERE report_date = %s AND shift = %s
    """, (_operational_date().strftime('%Y-%m-%d'), _current_shift_code()))
    row = cur.fetchone()
    conn.close()
    if not row:
        return ''
    return (row['shift_incharge'] or '').strip()


def _cargo_by_type(start_date_s, end_date_s):
    """Live cargo-type breakdown from LUEU for a date range (inclusive)."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute(f"""
        SELECT COALESCE(vc.cargo_type, 'OTHERS') AS cargo_type,
               COALESCE(SUM(l.quantity), 0) AS qty
        FROM lueu_lines l
        LEFT JOIN vessel_cargo vc
            ON UPPER(TRIM(vc.cargo_name)) = UPPER(TRIM(l.cargo_name))
        WHERE l.is_deleted IS NOT TRUE
          AND l.cargo_name IS NOT NULL
          AND ({_SAFE_LUEU_DATE}) BETWEEN %s::date AND %s::date
        GROUP BY COALESCE(vc.cargo_type, 'OTHERS')
        HAVING COALESCE(SUM(l.quantity), 0) > 0
        ORDER BY qty DESC
    """, (start_date_s, end_date_s))
    rows = cur.fetchall()
    conn.close()
    return {r['cargo_type']: float(r['qty']) for r in rows}


# ---------------------------------------------------------------------------
# MBC Status — live voyage-stage status per MBC (JSW Infra / JSW Shipping
# owned only), independent of the berth-occupancy layout above. Sourced
# from mbc_master joined to its latest mbc_header + load/discharge lines.
# ---------------------------------------------------------------------------

def _fetch_mbc_status(report_date=None):
    """Fetch MBC status from the RP01 MBC Status report (Daily Ops + stored edits)."""
    from ..mbc_status.model import normalize_report_date
    from ..mbc_status.views import _build_mbc_status_payload

    target_date = normalize_report_date(report_date) or date.today()
    payload = _build_mbc_status_payload(target_date)
    results = []
    for row in payload.get('rows', []):
        base_name = (row.get('base_mbc_name') or row.get('mbc_name') or '').strip()
        full_label = (row.get('mbc_name') or '').strip()
        status = (row.get('mbc_status') or 'NA').strip()

        cargo_name = None
        if status.upper() != 'NA' and not status.upper().startswith('EMPTY'):
            if full_label.startswith(base_name):
                suffix = full_label[len(base_name):].strip()
                if suffix.startswith('(') and suffix.endswith(')'):
                    cargo_name = suffix[1:-1].strip() or None
            if not cargo_name:
                m = re.search(r'\(([^)]+)\)\s*$', full_label)
                if m:
                    cargo_name = m.group(1).strip() or None

        results.append({
            'mbc_name': base_name,
            'cargo_name': cargo_name,
            'mbc_status': status,
        })
    return results


# ---------------------------------------------------------------------------
# FY / All-Time cumulative logic — mirrors barge_discharge_report exactly.
# Fixed baseline + current-FY (historic April + live May-onward) totals.
# No _compute_fy_throughput call, no daily_ops_cutoff dependency, so prior
# years can never silently drift or get zeroed by a stale override.
# ---------------------------------------------------------------------------

# Cumulative throughput per cargo_type, FY2012-2013 (Half Year) through
# FY2025-2026 (i.e. everything up to and including March 31, 2026).
# Sourced from the FY summary table (Total row). Keyed case-insensitively
# (matched via .strip().upper()) to survive whatever casing cargo_type
# actually has in vessel_cargo.
BASELINE_TILL_MAR_2026 = {
    "IBRM": 116229319,
    "FLUXES": 24038328,
    "CBRM": 52438887,
    "CLINKER": 3453541,
    "SLAG": 1439086,
    "FINISH GOODS": 157549,
    "OTHER": 354512,
    "OTHERS": 354512,   # in case master data defaults to 'Others'
}


def _fy_window(today):
    """Same FY/historic/live windowing rules as barge_discharge_report."""
    fy_start_year = today.year if today.month >= 4 else today.year - 1
    fy_start = f"{fy_start_year}-04-01"
    historic_cutoff = f"{fy_start_year}-04-30"
    live_start = f"{fy_start_year}-05-01"
    return fy_start, historic_cutoff, live_start


def _current_fy_by_type(today_s):
    """
    Current FY total per cargo_type = rp01_historical_lueu (Apr 1 -> Apr 30)
    + lueu_lines (May 1 -> today). No _compute_fy_throughput call, so no risk
    of it silently re-including rp01_historical_lueu data for PRIOR years.
    """
    today = datetime.strptime(today_s, "%Y-%m-%d").date()
    fy_start, historic_cutoff, live_start = _fy_window(today)

    conn = get_db()
    cur = get_cursor(conn)

    cur.execute("""
        SELECT COALESCE(vc.cargo_type, 'Others') AS cargo_type,
               SUM(COALESCE(h.quantity, 0)) AS historic_total
        FROM rp01_historical_lueu h
        LEFT JOIN vessel_cargo vc
            ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(h.cargo_name))
        WHERE h.quantity IS NOT NULL
          AND h.entry_date BETWEEN %(fy_start)s::date AND %(historic_cutoff)s::date
        GROUP BY vc.cargo_type
    """, {"fy_start": fy_start, "historic_cutoff": historic_cutoff})
    historic_totals = {r['cargo_type']: float(r['historic_total'] or 0) for r in cur.fetchall()}

    cur.execute(f"""
        SELECT COALESCE(vc.cargo_type, 'Others') AS cargo_type,
               SUM(COALESCE(l.quantity, 0)) AS live_total
        FROM lueu_lines l
        LEFT JOIN vessel_cargo vc
            ON LOWER(TRIM(vc.cargo_name)) = LOWER(TRIM(l.cargo_name))
        WHERE l.is_deleted IS NOT TRUE
          AND l.quantity IS NOT NULL
          AND ({_SAFE_LUEU_DATE}) BETWEEN %(live_start)s::date AND %(today)s::date
        GROUP BY vc.cargo_type
    """, {"live_start": live_start, "today": today_s})
    live_totals = {r['cargo_type']: float(r['live_total'] or 0) for r in cur.fetchall()}
    conn.close()

    fy_totals = dict(historic_totals)
    for ctype, qty in live_totals.items():
        fy_totals[ctype] = fy_totals.get(ctype, 0) + qty
    return fy_totals


def _cumulative_by_type(today_s):
    """
    All-time per cargo_type = hardcoded BASELINE_TILL_MAR_2026 (through
    Mar 31, 2026) + current FY total (historic-April + live-May-onward,
    computed above). No proportional splitting needed here (unlike
    barge_discharge_report) since port_overview cards are keyed by
    cargo_type only, not cargo_category.
    """
    current_fy = _current_fy_by_type(today_s)
    cumulative = dict(current_fy)  # start from current-FY totals

    seen_other = False
    for ctype, baseline in BASELINE_TILL_MAR_2026.items():
        # 'OTHER' and 'OTHERS' are the same bucket in the baseline dict —
        # only add it once to avoid double counting.
        if ctype in ("OTHER", "OTHERS"):
            if seen_other:
                continue
            seen_other = True

        match = next((k for k in cumulative if k.strip().upper() == ctype), None)
        if match:
            cumulative[match] += baseline
        else:
            cumulative[ctype.title()] = baseline

    return current_fy, cumulative

def _shift_totals(date_s):
    """Total quantity per shift for a single date — reuses the shift-wise
    discharge pivot logic from the Shift Report (_fetch_shift_pivot), just
    collapsed across cargo since the card only needs a per-shift total."""
    pivot = _fetch_shift_pivot(date_s, 'ALL')
    totals = {}
    for cargo, shifts in pivot['data'].items():
        for shift, qty in shifts.items():
            totals[shift] = totals.get(shift, 0) + qty
    return {s: round(totals.get(s, 0), 2) for s in pivot['shifts'] if totals.get(s, 0)}


def _is_rmhs_or_maintenance(delay_type_raw):
    """Return True only for RMHS and Maintenance delay categories."""
    dt = (delay_type_raw or '').strip().lower().replace(' ', '')
    return 'rmhs' in dt or 'maintenance' in dt


def _top_delays_for_date(op_date):
    """Delays (all shifts) for an operational day (6 AM -> 6 AM), filtered to
    RMHS and Maintenance delays only, summed per (equipment/system, reason) and ranked."""
    date_s = op_date.strftime('%Y-%m-%d') if hasattr(op_date, 'strftime') else str(op_date)
    delays = _fetch_delays(date_s, 'ALL')
    totals = {}
    for d in delays:
        name = (d.get('delay_name') or '(blank)').strip()
        if name.lower() in ('idle', 'unloading'):
            continue
        if not _is_rmhs_or_maintenance(d.get('delay_type')):
            continue
        delay_type = (d.get('delay_type') or '').strip().lower().replace(' ', '')
        if 'maintenance' in delay_type:
            source = (d.get('system_name') or d.get('equipment_name') or '').strip()
        else:
            source = (d.get('equipment_name') or d.get('system_name') or '').strip()
        key = f"{source} — {name}" if source else name
        totals[key] = totals.get(key, 0) + int(d.get('total_minutes') or 0)
    ranked = [{'delay_name': k, 'minutes': v} for k, v in totals.items() if v > 0]
    ranked.sort(key=lambda x: x['minutes'], reverse=True)
    return ranked


def _top_delays_today():
    """Today's RMHS & Maintenance delays for the current operational day."""
    return _top_delays_for_date(_operational_date())


def _top_delays_yesterday():
    """Yesterday's RMHS & Maintenance delays for the previous operational day."""
    return _top_delays_for_date(_operational_date() - timedelta(days=1))


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _weather_card(now):
    """Cached WeatherAPI payload trimmed to the fields the weather card shows.

    None when the cache is empty or stale (see weather_service.TTL_HOURS) — the
    card then renders a 'no data' state instead of showing old weather.
    """
    w = get_weather()
    if not w:
        return None
    cur = w.get('current') or {}
    days = (w.get('forecast') or {}).get('forecastday') or []
    day0 = days[0] if days else {}
    now_s = now.strftime('%Y-%m-%d %H:%M')
    hours = [h for d in days for h in (d.get('hour') or []) if (h.get('time') or '') >= now_s][:6]
    return {
        'temp':     cur.get('temp_c'),
        'feels':    cur.get('feelslike_c'),
        'text':     (cur.get('condition') or {}).get('text'),
        'icon':     (cur.get('condition') or {}).get('icon'),
        'wind':     cur.get('wind_kph'),
        'wind_dir': cur.get('wind_dir'),
        'gust':     cur.get('gust_kph'),
        'humidity': cur.get('humidity'),
        'pressure': cur.get('pressure_mb'),
        'vis':      cur.get('vis_km'),
        'rain':     (day0.get('day') or {}).get('totalprecip_mm'),
        'sunrise':  (day0.get('astro') or {}).get('sunrise'),
        'sunset':   (day0.get('astro') or {}).get('sunset'),
        'updated':  cur.get('last_updated'),
        'hours':    [{'t': (h.get('time') or '')[11:16], 'temp': h.get('temp_c'),
                      'icon': (h.get('condition') or {}).get('icon'),
                      'rain': h.get('chance_of_rain')} for h in hours],
        'days':     [{'d': d.get('date'),
                      'icon': ((d.get('day') or {}).get('condition') or {}).get('icon'),
                      'max':  (d.get('day') or {}).get('maxtemp_c'),
                      'min':  (d.get('day') or {}).get('mintemp_c'),
                      'wind': (d.get('day') or {}).get('maxwind_kph'),
                      'rain': (d.get('day') or {}).get('daily_chance_of_rain')} for d in days[:3]],
    }


@bp.route('/api/module/RP01/port-overview/data')
@login_required
def port_overview_data():
    now = datetime.now()
    today = _operational_date(now)          # was: date.today()
    today_s = today.strftime('%Y-%m-%d')
    yesterday_date = today - timedelta(days=1)
    yesterday_s = yesterday_date.strftime('%Y-%m-%d')
    month_start_s = today.replace(day=1).strftime('%Y-%m-%d')

    layout = _load_berth_layout()
    occupancy = _fetch_berth_occupancy()
    for b in layout.get('berths', []):
        b['assets'] = occupancy.get(str(b.get('label', '')).strip().upper(), [])

    current_fy_start = today.year if today.month >= 4 else today.year - 1
    current_fy_label = fy_label(current_fy_start)

    # Baseline + current-FY cumulative logic, matching barge_discharge_report
    # exactly — no _compute_fy_throughput, no daily_ops_cutoff dependency.
    current_fy_by_type, all_time = _cumulative_by_type(today_s)

    target_base, target_effective = _fy_target_totals(current_fy_label)
    month_target = _month_target(current_fy_label, today.month)

    today_target_month     = _daily_target_by_days_left(today, 'month')
    today_target_fy        = _daily_target_by_days_left(today, 'fy')
    yesterday_target_month = _daily_target_by_days_left(yesterday_date, 'month')
    yesterday_target_fy    = _daily_target_by_days_left(yesterday_date, 'fy')

    cards = {
        'all_time':      {'label': 'All Time',              'by_type': all_time},
        'current_fy':    {
            'label': f'FY {current_fy_label}',
            'by_type': current_fy_by_type,
            'target': target_base,
            'target_effective': target_effective,
            'required_daily': today_target_fy,
        },
        'current_month': {
            'label': today.strftime('%b %Y'),
            'by_type': _cargo_by_type(month_start_s, today_s),
            'target': month_target,
            'required_daily': today_target_month,
        },
        'yesterday':     {
            'label': 'Yesterday',
            'by_type': _cargo_by_type(yesterday_s, yesterday_s),
            'by_shift': _shift_totals(yesterday_s),
            'target': yesterday_target_month,
            'target_fy': yesterday_target_fy,
        },
        'today':         {
            'label': 'Today',
            'by_type': _cargo_by_type(today_s, today_s),
            'by_shift': _shift_totals(today_s),
            'target': today_target_month,
            'target_fy': today_target_fy,
        },
    }
    for c in cards.values():
        c['total'] = round(sum(c['by_type'].values()), 2)
        c['by_type'] = {k: round(v, 2) for k, v in c['by_type'].items() if v > 0}
        if 'by_shift' in c:
            c['by_shift'] = {k: round(v, 2) for k, v in c['by_shift'].items() if v > 0}

    def _safe_section(label, fn, default):
        try:
            return fn()
        except Exception:
            log.exception('Port Overview section failed: %s', label)
            return default

    mbc_status_rows = _safe_section('mbc_status', lambda: _fetch_mbc_status(today_s), [])
    mbc_status = [
        {
            'mbc_name':    r['mbc_name'],
            'cargo_name':  r['cargo_name'],
            'mbc_status':  r['mbc_status'],
        }
        for r in mbc_status_rows
    ]

    return jsonify({
        'layout':           layout,
        'tide':             _safe_section('tide', lambda: _fetch_tide_data(now, now), []),
        'notes':            _safe_section('notes', _todays_notes, []),
        'shift_incharge':   _safe_section('shift_incharge', _current_shift_incharge, ''),
        'cargo_cards':      cards,
        'upcoming':         _safe_section('upcoming', _upcoming_arrivals, []),
        'delays':           _safe_section('delays', _top_delays_today, []),
        'yesterday_delays': _safe_section('yesterday_delays', _top_delays_yesterday, []),
        'mbc_status':       mbc_status,
        'weather':          _safe_section('weather', lambda: _weather_card(now), None),
        'as_of':            now.strftime('%Y-%m-%d %H:%M:%S'),
    })

@bp.route('/api/module/RP01/port-overview/forecast')
@login_required
def port_overview_forecast():
    """Throughput forecast + P(hit target) for the FY or the current month.

    The target is resolved here (Outlook-aware, same as the cargo cards) and
    passed down, so forecast.py stays independent of the targets table.
    """
    # Imported lazily, and guarded: forecast.py is the only thing in this
    # codebase that needs numpy, and there is no requirements.txt pinning it.
    # A host without it should show a clear message in the modal, not 500 —
    # and the rest of the dashboard must stay up regardless.
    try:
        from . import forecast as fc
    except ImportError as e:
        return jsonify({'available': False,
                        'reason': f'Forecast needs numpy on this server ({e}).'})

    scope = (request.args.get('scope') or 'fy').lower()
    if scope not in ('fy', 'month'):
        scope = 'fy'

    today = _operational_date()
    fy = fy_label(today.year if today.month >= 4 else today.year - 1)
    target = (_fy_target_totals(fy)[1] if scope == 'fy'
              else _month_target(fy, today.month))

    # Fixed seed: at 5,000 sims the Monte Carlo error on a probability is ~0.7pp,
    # so an unseeded run makes the headline wobble a point between refreshes on
    # identical data. Same inputs must give the same number.
    out = fc.forecast(scope, target, today, seed=0)
    out['accuracy'] = fc.accuracy()
    out['fy_label'] = fy
    return jsonify(out)


# ---------------------------------------------------------------------------
# Targets (FY monthly ABP + Outlook, with category-wise breakdown)
# ---------------------------------------------------------------------------

TARGET_MONTHS = [
    ('April', 4), ('May', 5), ('June', 6), ('July', 7),
    ('August', 8), ('September', 9), ('October', 10), ('November', 11),
    ('December', 12), ('January', 1), ('February', 2), ('March', 3),
]

# Same categories the Port Overview cargo cards are keyed by (cargo_type),
# minus Finish Goods / Others which don't get monthly targets set.
TARGET_CATEGORIES = ['IBRM', 'CBRM', 'FLUXES', 'CLINKER', 'SLAG']


def _default_fy_targets():
    return [
        {
            'month': name,
            'month_num': num,
            'base_target': 0,
            'outlook': None,
            'categories': {cat: {'base': 0, 'outlook': None} for cat in TARGET_CATEGORIES},
        }
        for name, num in TARGET_MONTHS
    ]


def _fy_options(today=None):
    """Dropdown options: current FY, next FY, and 5 prior FYs."""
    today = today or date.today()
    current_fy_start = today.year if today.month >= 4 else today.year - 1
    options = []
    for start_year in range(current_fy_start + 1, current_fy_start - 5, -1):
        options.append(fy_label(start_year))
    return options


def _load_fy_targets(financial_year):
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        SELECT targets FROM financial_year_targets WHERE financial_year = %s
    """, (financial_year,))
    row = cur.fetchone()
    conn.close()

    targets = row['targets'] if row else None
    if isinstance(targets, str):
        try:
            targets = json.loads(targets)
        except Exception:
            targets = None
    if not targets:
        return _default_fy_targets()

    # Merge with defaults so a FY saved before a month/category existed
    # never comes back with missing keys.
    by_month = {t.get('month_num'): t for t in targets if isinstance(t, dict)}
    merged = []
    for name, num in TARGET_MONTHS:
        saved = by_month.get(num) or {}
        cats = saved.get('categories') or {}
        merged.append({
            'month': name,
            'month_num': num,
            'base_target': saved.get('base_target') or 0,
            'outlook': saved.get('outlook'),
            'categories': {
                cat: {
                    'base': (cats.get(cat) or {}).get('base') or 0,
                    'outlook': (cats.get(cat) or {}).get('outlook'),
                }
                for cat in TARGET_CATEGORIES
            },
        })
    return merged


def _save_fy_targets(financial_year, targets):
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute("""
        INSERT INTO financial_year_targets (financial_year, targets, updated_at)
        VALUES (%s, %s::jsonb, NOW())
        ON CONFLICT (financial_year)
        DO UPDATE SET targets = EXCLUDED.targets, updated_at = NOW()
    """, (financial_year, json.dumps(targets)))
    conn.commit()
    conn.close()

#Accept

def _fy_target_totals(financial_year):
    """Sum of monthly Base Target and Effective (Outlook-aware) values for a FY."""
    targets = _load_fy_targets(financial_year)
    base_total = sum(t.get('base_target') or 0 for t in targets)
    effective_total = sum(
        (t.get('outlook') if t.get('outlook') not in (None, '') else t.get('base_target')) or 0
        for t in targets
    )
    return round(base_total, 2), round(effective_total, 2)


def _month_target(financial_year, month_num):
    """Effective target (Outlook if set, else Base) for one month of a FY."""
    targets = _load_fy_targets(financial_year)
    row = next((t for t in targets if t.get('month_num') == month_num), None)
    if not row:
        return 0
    outlook = row.get('outlook')
    base = row.get('base_target') or 0
    value = outlook if outlook not in (None, '') else base
    return round(value or 0, 2)


def _achieved_between(start_s, end_s):
    """Total actual quantity across all cargo types, start..end inclusive."""
    by_type = _cargo_by_type(start_s, end_s)
    return round(sum(by_type.values()), 2)


def _days_left_in_month(d):
    """Days from d to month-end, inclusive of d."""
    days_in_month = calendar.monthrange(d.year, d.month)[1]
    return days_in_month - d.day + 1


def _days_left_in_fy(d):
    """Days from d to FY-end (Mar 31), inclusive of d."""
    fy_start_year = d.year if d.month >= 4 else d.year - 1
    fy_end = date(fy_start_year + 1, 3, 31)
    return (fy_end - d).days + 1


def _daily_target_by_days_left(d, scope='month'):
    """
    Required Daily = Shortfall Qty / Number of Days Remaining.

    MONTH:
        Shortfall = Monthly Target - Monthly Achieved
        Required Daily = Shortfall / Remaining Days in Month

    FY:
        Shortfall = FY Target - FY Achieved
        Required Daily = Shortfall / Remaining Days in FY

    FY achieved uses the same logic as the FY cards:
        April  = rp01_historical_lueu
        May onward = lueu_lines
    """

    fy_start_year = d.year if d.month >= 4 else d.year - 1
    fy = fy_label(fy_start_year)

    # =========================================================
    # MONTH
    # =========================================================
    if scope == 'month':

        # Monthly target
        total_target = _month_target(fy, d.month)

        # First day of current month
        period_start = d.replace(day=1)

        # Number of days remaining INCLUDING today
        days_left = _days_left_in_month(d)

        # Monthly achieved quantity
        achieved_qty = _achieved_between(
            period_start.strftime('%Y-%m-%d'),
            d.strftime('%Y-%m-%d')
        )

    # =========================================================
    # FINANCIAL YEAR
    # =========================================================
    else:

        # Effective FY target
        total_target = _fy_target_totals(fy)[1]

        # FY starts on 1st April
        period_start = date(fy_start_year, 4, 1)

        # Number of days remaining INCLUDING today
        days_left = _days_left_in_fy(d)

        # -----------------------------------------------------
        # IMPORTANT:
        # Use the same FY calculation used by the FY card.
        #
        # April      -> rp01_historical_lueu
        # May onward -> lueu_lines
        # -----------------------------------------------------
        fy_by_type = _current_fy_by_type(
            d.strftime('%Y-%m-%d')
        )

        achieved_qty = sum(
            float(qty or 0)
            for qty in fy_by_type.values()
        )

    # =========================================================
    # SHORTFALL
    # =========================================================
    shortfall_qty = max(
        float(total_target or 0) - float(achieved_qty or 0),
        0
    )

    # =========================================================
    # REQUIRED DAILY
    # =========================================================
    if days_left > 0:
        required_daily = shortfall_qty / days_left
    else:
        required_daily = 0

    return round(required_daily, 2)

@bp.route('/module/RP01/port-overview/targets')
@login_required
def port_overview_targets():
    return render_template('port_overview/targets.html', username=session.get('username'))


@bp.route('/api/module/RP01/port-overview/targets', methods=['GET'])
@login_required
def port_overview_targets_get():
    today = date.today()
    default_fy = fy_label(today.year if today.month >= 4 else today.year - 1)
    financial_year = (request.args.get('fy') or default_fy).strip()

    return jsonify({
        'financial_year': financial_year,
        'fy_options': _fy_options(),
        'categories': TARGET_CATEGORIES,
        'targets': _load_fy_targets(financial_year),
        'totals': _fy_target_totals(financial_year),
    })


@bp.route('/api/module/RP01/port-overview/targets/suggest')
@login_required
def port_overview_targets_suggest():
    """Seasonality-aware target proposals for a FY, split by month and category.

    Returns several anchors (repeat last year / trend / on current form /
    committed floor) rather than one number — picking the FY commitment is the
    user's call. Nothing is saved; the client fills the grid and the user
    reviews and saves as usual.
    """
    try:
        from . import forecast as fc
    except ImportError as e:
        return jsonify({'available': False,
                        'reason': f'Suggestions need numpy on this server ({e}).'})

    today = date.today()
    default_fy = fy_label(today.year if today.month >= 4 else today.year - 1)
    financial_year = (request.args.get('fy') or default_fy).strip()
    try:
        fy_start = int(financial_year.split('-')[0])
    except (ValueError, IndexError):
        return jsonify({'available': False, 'reason': f'Bad financial year {financial_year!r}.'})

    out = fc.suggest(fy_start, today=_operational_date())
    out['financial_year'] = financial_year
    return jsonify(out)


@bp.route('/api/module/RP01/port-overview/targets', methods=['POST'])
@login_required
def port_overview_targets_save():
    payload = request.get_json(force=True) or {}
    financial_year = (payload.get('financial_year') or '').strip()
    targets = payload.get('targets')

    if not financial_year or not isinstance(targets, list):
        return jsonify({'error': 'financial_year and targets[] are required'}), 400

    # Basic shape validation so a bad payload can't corrupt the JSONB blob.
    valid_months = {num for _, num in TARGET_MONTHS}
    for row in targets:
        if not isinstance(row, dict) or row.get('month_num') not in valid_months:
            return jsonify({'error': 'invalid targets payload'}), 400

    _save_fy_targets(financial_year, targets)
    return jsonify({'status': 'ok', 'financial_year': financial_year})