"""RP03 — Arrival Planner: when does each barge / MBC reach Dharamtar.

Nothing in the schema stores an ETA. mbc_load_port_lines.eta exists but the
MBC01 form never writes it (0 of 253 rows filled), so an arrival time has to be
derived: take the latest milestone a trip has stamped and add the median
observed time from that milestone to arrival, measured over this port's own
completed trips.

Two sources, in this order:
  1. The v6 model (eta_predict.py): one regressor per milestone fed the tide
     (fitted from TM01 tide_master) and the queue of other open trips. Replayed
     over 19 Sep - 22 Nov 2026 it beat the median on every barge milestone.
  2. The median table below, whenever the model has no answer or cannot load.
p10/p90 ride along so the board can show a band rather than a false point
estimate. eta_service.py logs every ETA and retrains weekly; see eta_learn.py.

MBCs still loading at / sailing from Jaigarh come from the Jaigarh feed
(modules/MBC01/jaigarh.py) before anyone has made their MBC01 document; they are
added at board time only, never to _fetch(), so the ETA learning loop keeps
training on real MBC01 voyages alone.

The board is a Gantt cascade: one row per vessel, time across. Staff set the
berth; the customer (shared page, share.py) sets route and priority.
"""
import json
import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median, quantiles

from database import get_db, get_cursor
from modules.VSM01.model import get_shifting_map

log = logging.getLogger(__name__)

# Milestone chains, earliest first. A trip is placed at the LAST one it stamped.
BARGE_STAGES = [
    ('trip_start',           'Trip start'),
    ('along_side_vessel',    'Alongside mother vessel'),
    ('commenced_loading',    'Loading commenced'),
    ('completed_loading',    'Loading completed'),
    ('cast_off_mv',          'Cast off mother vessel'),
    ('anchored_gull_island', 'Anchored Gull Island'),
    ('aweigh_gull_island',   'Aweigh Gull Island'),
    ('amf_at_port',          'All made fast at port'),
]
# sailed_out_load_port is excluded on purpose: it is stamped AFTER arrival in
# 914 of 915 rows — the field is populated wrong upstream, so it would drag
# every MBC's ETA into the past.
MBC_STAGES = [
    ('arrived_load_port',      'Arrived load port'),
    ('lp_alongside_berth',     'Alongside load berth'),
    ('lp_loading_commenced',   'Loading commenced'),
    ('lp_loading_completed',   'Loading completed'),
    ('cast_off_load_port',     'Cast off load port'),
    ('arrival_gull_island',    'Arrived Gull Island'),
    ('departure_gull_island',  'Departed Gull Island'),
]
# The milestone that ends "at the load point" and starts the voyage to Dharamtar.
DEPART = {'BARGE': 'cast_off_mv', 'MBC': 'cast_off_load_port'}

BARGE_ARRIVAL, BARGE_DONE = 'along_side_berth', 'completed_discharge_berth'
MBC_ARRIVAL,   MBC_DONE   = 'vessel_arrival_port', 'unloading_completed'
COMMENCE = {'BARGE': 'commence_discharge_berth', 'MBC': 'unloading_commenced'}

MIN_N = 30          # below this a stage has no trustworthy median
MAX_H = 240.0       # a leg longer than 10 days is a data error, not a voyage
STALE_DAYS = 7      # a trip untouched this long is an abandoned document
OPS_HOUR = 7        # the operational day runs 07:00 → 07:00
BEFORE_H, AFTER_H = 24, 48   # Gantt window around now
TICK_H = 6
PRIORITIES = range(1, 11)    # customer priority choices
CACHE_S = 60        # ETAs are recomputed at most once a minute; plans are always fresh
# ponytail: a berth double-book is called on ETAs closer together than this.
# There is no discharge-duration model — tune the constant, or measure per-berth
# occupancy from completed trips if the false alarms start costing attention.
BERTH_GAP_H = 6


def _dt(val):
    """Parse the mixed TEXT/TIMESTAMP datetimes these tables hold."""
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val).strip())
    except Exception:
        return None


def _int(val):
    """Form fields arrive as strings; blank means 'not set', not zero."""
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------
# Plans: berth (staff), route + priority (customer)
# ----------------------------------------------------------------------------
def _plans():
    """{(kind, trip_id): plan row} — the only table this module owns."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute('''
        SELECT p.trip_kind, p.trip_id, p.berth_id, p.route_id, p.priority,
               COALESCE(p.manual_unassigned, FALSE) AS manual_unassigned,
               p.updated_by, p.updated_at, b.berth_name, r.route_name
        FROM rp03_arrival_plan p
        LEFT JOIN port_berth_master b ON b.id = p.berth_id
        LEFT JOIN conveyor_routes   r ON r.id = p.route_id
    ''')
    out = {(r['trip_kind'], r['trip_id']): dict(r) for r in cur.fetchall()}
    cur.close()
    conn.close()
    return out


def options():
    """Berth and route choices, straight from the masters."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute('SELECT id, berth_name FROM port_berth_master '
                'ORDER BY berth_sequence NULLS LAST, berth_name')
    berths = [dict(r) for r in cur.fetchall()]
    cur.execute('SELECT id, route_name FROM conveyor_routes '
                'WHERE is_active = 1 ORDER BY route_name')
    routes = [dict(r) for r in cur.fetchall()]
    cur.close()
    conn.close()
    return berths, routes


_ALLOC_TABLE_READY = False
_DELAY_TABLE_READY = False
_FREEZE_TABLE_READY = False


def ensure_plan_state_table(conn):
    """Ensure rp03_plan_state singleton table exists once per process."""
    global _FREEZE_TABLE_READY
    if _FREEZE_TABLE_READY:
        return
    cur = get_cursor(conn)
    cur.execute('''
        CREATE TABLE IF NOT EXISTS rp03_plan_state (
            id              INTEGER PRIMARY KEY CHECK (id = 1),
            is_frozen       BOOLEAN NOT NULL DEFAULT FALSE,
            frozen_by       TEXT,
            frozen_at       TIMESTAMP,
            frozen_snapshot JSONB
        )
    ''')
    cur.execute('ALTER TABLE rp03_plan_state ADD COLUMN IF NOT EXISTS frozen_snapshot JSONB')
    cur.execute('INSERT INTO rp03_plan_state (id, is_frozen) VALUES (1, FALSE) ON CONFLICT (id) DO NOTHING')
    conn.commit()
    cur.close()
    _FREEZE_TABLE_READY = True


def _format_freeze_row(row):
    if not row:
        return {'is_frozen': False, 'frozen_by': '', 'frozen_at': ''}
    return {
        'is_frozen': bool(row['is_frozen']),
        'frozen_by': (row['frozen_by'] or '').strip(),
        'frozen_at': row['frozen_at'].strftime('%d-%m-%Y %H:%M') if row['frozen_at'] else '',
    }


def get_plan_freeze_state(conn=None):
    """Return {'is_frozen': bool, 'frozen_by': str, 'frozen_at': str}."""
    owns = conn is None
    if owns:
        conn = get_db()
    try:
        ensure_plan_state_table(conn)
        cur = get_cursor(conn)
        cur.execute('SELECT is_frozen, frozen_by, frozen_at FROM rp03_plan_state WHERE id = 1')
        row = cur.fetchone()
        cur.close()
        return _format_freeze_row(row)
    finally:
        if owns:
            conn.close()


def get_frozen_snapshot(conn=None):
    """Return (is_frozen, freeze_state_dict, snapshot_dict_or_None)."""
    owns = conn is None
    if owns:
        conn = get_db()
    try:
        ensure_plan_state_table(conn)
        cur = get_cursor(conn)
        cur.execute('SELECT is_frozen, frozen_by, frozen_at, frozen_snapshot FROM rp03_plan_state WHERE id = 1')
        row = cur.fetchone()
        cur.close()
        state = _format_freeze_row(row)
        snap = row.get('frozen_snapshot') if row and row.get('is_frozen') else None
        if isinstance(snap, str):
            snap = json.loads(snap)
        return state['is_frozen'], state, snap
    finally:
        if owns:
            conn.close()


def set_plan_freeze(is_frozen, user, now=None):
    """Freeze or unfreeze the RP03 planning board.
    When freezing, captures the complete current board snapshot so no live
    updates (balance qty or 6-10 AM auto-discharge) alter the frozen plan.
    """
    conn = get_db()
    try:
        ensure_plan_state_table(conn)
        cur = get_cursor(conn)
        if is_frozen:
            already_frozen, _st, existing_snap = get_frozen_snapshot(conn)
            snap = existing_snap if (already_frozen and isinstance(existing_snap, dict) and existing_snap.get('routes')) else share_board(now=now, fresh=True)
            cur.execute('''
                UPDATE rp03_plan_state
                SET is_frozen = TRUE,
                    frozen_by = %s,
                    frozen_at = NOW(),
                    frozen_snapshot = %s::jsonb
                WHERE id = 1
            ''', [user, json.dumps(snap)])
        else:
            cur.execute('''
                UPDATE rp03_plan_state
                SET is_frozen = FALSE,
                    frozen_by = %s,
                    frozen_at = NOW(),
                    frozen_snapshot = NULL
                WHERE id = 1
            ''', [user])
        conn.commit()
        cur.close()
        return get_plan_freeze_state(conn)
    finally:
        conn.close()


def _assert_not_frozen():
    st = get_plan_freeze_state()
    if st.get('is_frozen'):
        raise ValueError('Plan is frozen — click Unfreeze Plan to make changes.')


def _ongoing_trip_keys(conn):
    """Return list of (kind, trip_id) pairs whose discharge is currently ongoing
    (discharge commenced at berth and discharge not yet completed).
    """
    cur = get_cursor(conn)
    cur.execute('''
        SELECT 'BARGE' AS kind, b.id AS trip_id
        FROM ldud_barge_lines b
        WHERE NULLIF(TRIM(b.commence_discharge_berth::text), '') IS NOT NULL
          AND NULLIF(TRIM(b.completed_discharge_berth::text), '') IS NULL
        UNION ALL
        SELECT 'MBC' AS kind, dp.mbc_id AS trip_id
        FROM mbc_discharge_port_lines dp
        WHERE NULLIF(TRIM(dp.unloading_commenced::text), '') IS NOT NULL
          AND NULLIF(TRIM(dp.unloading_completed::text), '') IS NULL
    ''')
    rows = cur.fetchall()
    cur.close()
    return [(r['kind'], r['trip_id']) for r in rows]


def refresh_plan(user):
    """Reset the editable plan while keeping ongoing (currently discharging)
    vessels intact; clears non-ongoing route allocations and shutdown delays.
    """
    _assert_not_frozen()
    conn = get_db()
    try:
        ensure_route_allocations_table(conn)
        ensure_route_delays_table(conn)
        ongoing = _ongoing_trip_keys(conn)
        barge_ids = [tid for k, tid in ongoing if k == 'BARGE']
        mbc_ids = [tid for k, tid in ongoing if k == 'MBC']

        cur = get_cursor(conn)
        cur.execute('''
            DELETE FROM rp03_route_allocations
            WHERE NOT (
                (trip_kind = 'BARGE' AND trip_id = ANY(%s))
                OR (trip_kind = 'MBC' AND trip_id = ANY(%s))
            )
        ''', [barge_ids or [-1], mbc_ids or [-1]])
        cur.execute('''
            DELETE FROM rp03_arrival_plan
            WHERE NOT (
                (trip_kind = 'BARGE' AND trip_id = ANY(%s))
                OR (trip_kind = 'MBC' AND trip_id = ANY(%s))
            )
        ''', [barge_ids or [-1], mbc_ids or [-1]])
        cur.execute('DELETE FROM rp03_route_delays')
        conn.commit()
        cur.close()
        return {'kept_ongoing': len(ongoing), 'refreshed_by': user}
    finally:
        conn.close()


def ensure_route_allocations_table(conn):
    """Ensure rp03_route_allocations exists once per process (avoids runtime ALTER TABLE locks)."""
    global _ALLOC_TABLE_READY
    if _ALLOC_TABLE_READY:
        return
    cur = get_cursor(conn)
    cur.execute('''
        CREATE TABLE IF NOT EXISTS rp03_route_allocations (
            id         SERIAL PRIMARY KEY,
            trip_kind  TEXT NOT NULL CHECK (trip_kind IN ('BARGE', 'MBC')),
            trip_id    INTEGER NOT NULL,
            route_id   INTEGER NOT NULL REFERENCES conveyor_routes(id) ON DELETE CASCADE,
            qty        DOUBLE PRECISION NOT NULL CHECK (qty > 0),
            priority   INTEGER,
            berth_id   INTEGER REFERENCES port_berth_master(id) ON DELETE SET NULL,
            updated_by TEXT,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (trip_kind, trip_id, route_id)
        )
    ''')
    cur.execute('''
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'rp03_route_allocations' AND column_name = 'berth_id'
    ''')
    if not cur.fetchone():
        cur.execute('''
            ALTER TABLE rp03_route_allocations
            ADD COLUMN IF NOT EXISTS berth_id INTEGER REFERENCES port_berth_master(id) ON DELETE SET NULL
        ''')
    cur.execute('''
        CREATE INDEX IF NOT EXISTS ix_rp03_route_allocations_trip
        ON rp03_route_allocations (trip_kind, trip_id)
    ''')
    conn.commit()
    cur.close()
    _ALLOC_TABLE_READY = True


def _port_tides(now=None):
    """Fetch port high/low tide schedule from tide_master (TM01) for today's date,
    falling back to the latest date in tide_master when today has no rows yet."""
    now = now or datetime.now()
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute('SELECT tide_datetime, tide_meters FROM tide_master ORDER BY tide_datetime ASC, id ASC')
        raw = cur.fetchall()
    except Exception:
        conn.rollback()
        raw = []
    cur.close()
    conn.close()

    parsed = []
    for r in raw:
        dt = _dt(r.get('tide_datetime'))
        if not dt:
            continue
        try:
            m = float(r.get('tide_meters'))
        except (TypeError, ValueError):
            continue
        parsed.append({'dt': dt, 'meters': round(m, 2)})

    if not parsed:
        return {'date_label': now.strftime('%d-%m-%Y'), 'is_today': True, 'entries': [], 'high_dts': []}

    for idx, p in enumerate(parsed):
        prev_m = parsed[idx - 1]['meters'] if idx > 0 else None
        next_m = parsed[idx + 1]['meters'] if idx + 1 < len(parsed) else None
        if (prev_m is None or p['meters'] >= prev_m) and (next_m is None or p['meters'] >= next_m):
            p['kind'] = 'High'
        elif (prev_m is None or p['meters'] <= prev_m) and (next_m is None or p['meters'] <= next_m):
            p['kind'] = 'Low'
        else:
            p['kind'] = 'High' if p['meters'] >= 3.0 else 'Low'

    today_d = now.date()
    day_rows = [p for p in parsed if p['dt'].date() == today_d]
    is_today = bool(day_rows)
    if not day_rows:
        latest_d = parsed[-1]['dt'].date()
        day_rows = [p for p in parsed if p['dt'].date() == latest_d]

    entries = []
    for p in day_rows:
        hh, mm = p['dt'].hour, p['dt'].minute
        in_win = (hh >= 10) or (hh < 6) or (hh == 6 and mm == 0)
        entries.append({
            'time': p['dt'].strftime('%I:%M %p').lstrip('0'),
            'time_24': p['dt'].strftime('%H:%M'),
            'meters': p['meters'],
            'kind': p['kind'],
            'in_window': in_win,
        })

    # Collect High Tide timestamps covering [today .. today + 2d]; if tide_master has
    # historical sample rows only, project latest day's High Tide clock times onto those days.
    high_dts = [p['dt'] for p in parsed if p['kind'] == 'High' and (today_d - timedelta(days=1)) <= p['dt'].date() <= (today_d + timedelta(days=3))]
    if not high_dts:
        latest_highs = [p for p in day_rows if p['kind'] == 'High'] or [p for p in day_rows if p['meters'] >= 3.0]
        for d_off in (0, 1, 2):
            base_d = today_d + timedelta(days=d_off)
            for hp in latest_highs:
                high_dts.append(datetime.combine(base_d, hp['dt'].time()))
        high_dts.sort()

    return {
        'date_label': day_rows[0]['dt'].strftime('%d-%m-%Y'),
        'is_today': is_today,
        'entries': entries,
        'high_dts': high_dts,
    }


def _effective_tide_arrival(raw_eta, now, high_dts):
    """Gate an inbound ETA against TM01 High Tide and 10 AM - 6 AM (+1d) plan window."""
    plan_start = now.replace(hour=10, minute=0, second=0, microsecond=0)
    plan_end = plan_start + timedelta(hours=20)  # 06:00 AM next day

    if not raw_eta:
        return {
            'effective_eta': None,
            'min_start_h': None,
            'can_plan_today': False,
            'tide_note': 'ETA pending',
            'tide_wait': False,
        }

    target = max(raw_eta, plan_start)
    eff_dt = target
    tide_note = ''
    tide_wait = False
    half_win = timedelta(hours=2, minutes=30)

    for ht in (high_dts or []):
        win_close = ht + half_win
        if win_close >= target:
            eff_dt = max(target, ht)
            tide_wait = eff_dt > target + timedelta(minutes=1)
            ht_lbl = ht.strftime('%I:%M %p').lstrip('0')
            tide_note = f'High Tide {ht_lbl}'
            break

    min_start_h = max(0.0, round((eff_dt - plan_start).total_seconds() / 3600, 2))
    can_plan_today = (eff_dt < plan_end)
    return {
        'effective_eta': eff_dt,
        'min_start_h': min_start_h,
        'can_plan_today': can_plan_today,
        'tide_note': tide_note,
        'tide_wait': tide_wait,
    }


def ensure_route_delays_table(conn):
    """Ensure rp03_route_delays exists once per process (avoids runtime ALTER TABLE locks)."""
    global _DELAY_TABLE_READY
    if _DELAY_TABLE_READY:
        return
    cur = get_cursor(conn)
    cur.execute('''
        CREATE TABLE IF NOT EXISTS rp03_route_delays (
            id         SERIAL PRIMARY KEY,
            section    TEXT NOT NULL CHECK (section IN ('arrived', 'next_tide')),
            route_id   INTEGER NOT NULL REFERENCES conveyor_routes(id) ON DELETE CASCADE,
            delay_type TEXT NOT NULL CHECK (delay_type IN ('RMHS', 'PORT')),
            duration_h DOUBLE PRECISION NOT NULL CHECK (duration_h > 0),
            after_slot INTEGER,
            note       TEXT,
            updated_by TEXT,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    ''')
    cur.execute('''
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'rp03_route_delays' AND column_name = 'after_slot'
    ''')
    if not cur.fetchone():
        cur.execute('''
            ALTER TABLE rp03_route_delays
            ADD COLUMN IF NOT EXISTS after_slot INTEGER
        ''')
    cur.execute('''
        CREATE INDEX IF NOT EXISTS ix_rp03_route_delays_section_route
        ON rp03_route_delays (section, route_id)
    ''')
    conn.commit()
    cur.close()
    _DELAY_TABLE_READY = True


def _route_delays(conn=None):
    """All scheduled RMHS / Port delays ordered by slot then id."""
    owns = conn is None
    if owns:
        conn = get_db()
    try:
        ensure_route_delays_table(conn)
        cur = get_cursor(conn)
        cur.execute('''
            SELECT id, section, route_id, delay_type, duration_h, after_slot, note
            FROM rp03_route_delays
            ORDER BY COALESCE(after_slot, 999999), id
        ''')
        out = [dict(r) for r in cur.fetchall()]
        cur.close()
        return out
    finally:
        if owns:
            conn.close()


def _route_allocations(conn=None):
    """{(kind, trip_id): [allocation dicts]} sorted by id."""
    owns = conn is None
    if owns:
        conn = get_db()
    try:
        ensure_route_allocations_table(conn)
        cur = get_cursor(conn)
        cur.execute('''
            SELECT a.id, a.trip_kind, a.trip_id, a.route_id, a.qty, a.priority,
                   a.berth_id, b.berth_name, r.route_name
            FROM rp03_route_allocations a
            JOIN conveyor_routes r ON r.id = a.route_id
            LEFT JOIN port_berth_master b ON b.id = a.berth_id
            ORDER BY a.id
        ''')
        out = defaultdict(list)
        for r in cur.fetchall():
            out[(r['trip_kind'], r['trip_id'])].append(dict(r))
        cur.close()
        return out
    finally:
        if owns:
            conn.close()


def _trip_total_qty(conn, kind, trip_id):
    """Return remaining Qty Balance (BL/Discharge Qty - latest LUEU discharge sum)
    matching MV Barge Report."""
    cur = get_cursor(conn)
    if kind == 'BARGE':
        cur.execute('''
            SELECT b.discharge_quantity AS bl_qty,
                   COALESCE((
                       SELECT SUM(COALESCE(ll.quantity, 0))
                       FROM lueu_lines ll
                       WHERE ll.is_deleted IS NOT TRUE
                         AND ll.source_type = 'VCN'
                         AND ll.source_id = h.vcn_id
                         AND ll.barge_name = CONCAT(b.barge_name, ' / ', COALESCE(b.trip_number::text, '1'))
                   ), 0) AS discharged_qty
            FROM ldud_barge_lines b
            JOIN ldud_header h ON h.id = b.ldud_id
            WHERE b.id = %s
        ''', [trip_id])
    else:
        cur.execute('''
            SELECT m.bl_quantity AS bl_qty,
                   COALESCE((
                       SELECT SUM(COALESCE(ll.quantity, 0))
                       FROM lueu_lines ll
                       WHERE ll.is_deleted IS NOT TRUE
                         AND ll.source_type = 'MBC'
                         AND ll.source_id = m.id
                   ), 0) AS discharged_qty
            FROM mbc_header m
            WHERE m.id = %s
        ''', [trip_id])
    row = cur.fetchone()
    cur.close()
    if not row or row['bl_qty'] is None:
        return 0.0
    return max(0.0, float(row['bl_qty']) - float(row['discharged_qty'] or 0.0))


def _trip_cargo_and_berth(conn, kind, trip_id):
    """Return (cargo_name, berth_name) for a trip."""
    cur = get_cursor(conn)
    if kind == 'BARGE':
        cur.execute('SELECT cargo_name FROM ldud_barge_lines WHERE id = %s', [trip_id])
    else:
        cur.execute('SELECT cargo_name FROM mbc_header WHERE id = %s', [trip_id])
    c_row = cur.fetchone()
    cargo_name = (c_row['cargo_name'] or '').strip() if c_row else ''

    cur.execute('''
        SELECT TRIM(b.berth_name) AS berth_name
        FROM rp03_arrival_plan p
        LEFT JOIN port_berth_master b ON b.id = p.berth_id
        WHERE p.trip_kind = %s AND p.trip_id = %s
    ''', [kind, trip_id])
    b_row = cur.fetchone()
    berth_name = (b_row['berth_name'] or '').strip() if b_row and b_row.get('berth_name') else ''
    cur.close()
    return cargo_name, berth_name


def _route_tph_for_trip(routes, cargo_name, berth_name, vc_map, by_pair, route_median):
    """Return {str(route_id): {'tph': ..., 'exact': bool}} ONLY where TPH > 0.

    When berth_name is assigned, strictly uses that berth's BRN01 route norms
    (0 or blank TPH means the cargo cannot use that route on that berth).
    """
    ctype, ccat = _match_cargo_type_cat(cargo_name, vc_map)
    berth_u = (berth_name or '').strip().upper()
    out = {}
    if not ctype or not ccat:
        return ctype, ccat, out

    cat_key = (ctype.upper(), ccat.upper())
    for r in routes:
        r_u = r['route_name'].strip().upper()
        if berth_u:
            tph = by_pair.get((berth_u, r_u), {}).get(cat_key)
            exact = True
        else:
            tph = route_median.get((r_u, cat_key))
            exact = False
        if tph and tph > 0:
            out[str(r['id'])] = {
                'tph': int(tph) if float(tph).is_integer() else round(tph, 1),
                'exact': exact,
            }
    return ctype, ccat, out


def save_route_delay(payload, user):
    """Create, update/move, or delete an RMHS or Port shutdown on a route timeline."""
    _assert_not_frozen()
    action = (payload.get('delay_action') or '').strip().lower()
    delay_id = _int(payload.get('delay_id'))
    if not action:
        action = 'update' if delay_id is not None else 'add'

    conn = get_db()
    try:
        ensure_route_delays_table(conn)
        cur = get_cursor(conn)

        if action == 'delete':
            if delay_id is None:
                raise ValueError('missing delay_id')
            cur.execute('DELETE FROM rp03_route_delays WHERE id = %s', [delay_id])
            conn.commit()
            cur.close()
            return

        _berths, routes = options()
        valid_routes = {r['id'] for r in routes}

        if action == 'add':
            section = (payload.get('section') or 'arrived').strip().lower()
            if section not in ('arrived', 'next_tide'):
                raise ValueError('invalid section')
            route_id = _int(payload.get('route_id'))
            if route_id is None or route_id not in valid_routes:
                raise ValueError('invalid route_id')
            delay_type = (payload.get('delay_type') or '').strip().upper()
            if delay_type not in ('RMHS', 'PORT'):
                raise ValueError('delay_type must be RMHS or PORT')
            try:
                duration_h = float(str(payload.get('duration_h') if payload.get('duration_h') is not None else '1').strip())
            except ValueError:
                raise ValueError('Delay hours must be a number')
            if duration_h <= 0 or duration_h > 240:
                raise ValueError('Delay hours must be between 0 and 240')
            note = (payload.get('note') or '').strip()[:120] or None
            after_slot = _int(payload.get('after_slot'))
            if after_slot is not None and after_slot < 0:
                after_slot = None
            cur.execute('''
                INSERT INTO rp03_route_delays (section, route_id, delay_type, duration_h, after_slot, note, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ''', [section, route_id, delay_type, round(duration_h, 2), after_slot, note, user])
            conn.commit()
            cur.close()
            return

        if action == 'update':
            if delay_id is None:
                raise ValueError('missing delay_id')
            cur.execute('SELECT id, section, route_id, duration_h, after_slot, note FROM rp03_route_delays WHERE id = %s', [delay_id])
            row = cur.fetchone()
            if not row:
                cur.close()
                return
            if 'duration_h' in payload and payload.get('duration_h') is not None:
                try:
                    duration_h = float(str(payload.get('duration_h')).strip())
                except ValueError:
                    raise ValueError('Delay hours must be a number')
                if duration_h <= 0:
                    cur.execute('DELETE FROM rp03_route_delays WHERE id = %s', [delay_id])
                    conn.commit()
                    cur.close()
                    return
                if duration_h > 240:
                    raise ValueError('Delay hours must be at most 240')
            else:
                duration_h = row['duration_h']

            section = (payload.get('section') or row['section']).strip().lower()
            if section not in ('arrived', 'next_tide'):
                raise ValueError('invalid section')
            route_id = _int(payload.get('route_id')) if 'route_id' in payload else row['route_id']
            if route_id is None or route_id not in valid_routes:
                raise ValueError('invalid route_id')
            if 'after_slot' in payload:
                after_slot = _int(payload.get('after_slot'))
                if after_slot is not None and after_slot < 0:
                    after_slot = None
            else:
                after_slot = row['after_slot']
            note = ((payload.get('note') or '').strip()[:120] or None) if 'note' in payload else row['note']

            cur.execute('''
                UPDATE rp03_route_delays
                SET section = %s, route_id = %s, duration_h = %s, after_slot = %s, note = %s, updated_by = %s, updated_at = NOW()
                WHERE id = %s
            ''', [section, route_id, round(float(duration_h), 2), after_slot, note, user, delay_id])
            conn.commit()
            cur.close()
            return

        raise ValueError('unknown delay action: %r' % action)
    finally:
        conn.close()


def _eligible_berths_for_route(berths, route_name, ctype, ccat, by_pair):
    """Return [{id, berth_name, tph}] for berths with TPH > 0 on (route_name, cargo)."""
    if not route_name or not ctype or not ccat:
        return []
    r_u = route_name.strip().upper()
    cat_key = (ctype.upper(), ccat.upper())
    out = []
    for b in berths:
        b_u = (b['berth_name'] or '').strip().upper()
        tph = by_pair.get((b_u, r_u), {}).get(cat_key)
        if tph and tph > 0:
            out.append({
                'id': b['id'],
                'berth_name': b['berth_name'],
                'tph': int(tph) if float(tph).is_integer() else round(tph, 1),
            })
    return out


def save_allocation_berth(payload, user):
    """Assign an eligible berth for one route allocation card (validated against BRN01)."""
    _assert_not_frozen()
    kind = (payload.get('kind') or '').strip().upper()
    if kind not in ('BARGE', 'MBC'):
        raise ValueError('unknown trip kind: %r' % kind)
    trip_id = _int(payload.get('trip_id'))
    route_id = _int(payload.get('route_id'))
    berth_id = _int(payload.get('berth_id'))
    if trip_id is None or route_id is None:
        raise ValueError('missing trip_id or route_id')

    berths, routes = options()
    route_obj = next((r for r in routes if r['id'] == route_id), None)
    if not route_obj:
        raise ValueError('invalid route_id')

    berth_obj = None
    if berth_id is not None:
        berth_obj = next((b for b in berths if b['id'] == berth_id), None)
        if not berth_obj:
            raise ValueError('invalid berth_id')

    conn = get_db()
    try:
        ensure_route_allocations_table(conn)
        cur = get_cursor(conn)
        if berth_obj is not None:
            cargo_name, _legacy_berth = _trip_cargo_and_berth(conn, kind, trip_id)
            vc_map = _cargo_type_cat_map()
            by_pair, _median = _norms_lookup()
            ctype, ccat = _match_cargo_type_cat(cargo_name, vc_map)
            elig = _eligible_berths_for_route(berths, route_obj['route_name'], ctype, ccat, by_pair)
            if not any(b['id'] == berth_id for b in elig):
                raise ValueError('%s is not eligible on %s for %s.' % (
                    berth_obj['berth_name'], route_obj['route_name'], cargo_name or 'this cargo'
                ))

        cur.execute('''
            UPDATE rp03_route_allocations
            SET berth_id = %s, updated_by = %s, updated_at = NOW()
            WHERE trip_kind = %s AND trip_id = %s AND route_id = %s
        ''', [berth_id, user, kind, trip_id, route_id])

        if cur.rowcount == 0:
            # Fallback if trip was using legacy rp03_arrival_plan single-route row
            cur.execute('SELECT priority FROM rp03_arrival_plan WHERE trip_kind = %s AND trip_id = %s', [kind, trip_id])
            plan_row = cur.fetchone()
            total_qty = max(_trip_total_qty(conn, kind, trip_id), 1.0)
            cur.execute('''
                INSERT INTO rp03_route_allocations (trip_kind, trip_id, route_id, qty, priority, berth_id, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ''', [kind, trip_id, route_id, total_qty, plan_row['priority'] if plan_row else None, berth_id, user])

        # Sync legacy rp03_arrival_plan.berth_id when there is a single allocation
        cur.execute('SELECT id FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s', [kind, trip_id])
        allocs = cur.fetchall()
        if len(allocs) <= 1:
            cur.execute('''
                INSERT INTO rp03_arrival_plan (trip_kind, trip_id, berth_id, route_id, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (trip_kind, trip_id) DO UPDATE SET
                    berth_id   = EXCLUDED.berth_id,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
            ''', [kind, trip_id, berth_id, route_id, user])

        conn.commit()
        cur.close()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_route_allocation(payload, user):
    """Assign, split, move, or unassign a vessel's quantity on a route."""
    _assert_not_frozen()
    kind = (payload.get('kind') or '').strip().upper()
    if kind not in ('BARGE', 'MBC'):
        raise ValueError('unknown trip kind: %r' % kind)
    trip_id = _int(payload.get('trip_id'))
    if trip_id is None:
        raise ValueError('missing trip id')

    route_id = _int(payload.get('route_id'))
    from_route_id = _int(payload.get('from_route_id'))
    raw_qty = payload.get('qty')

    _berths, routes = options()
    valid_routes = {r['id'] for r in routes}
    if route_id is not None and route_id not in valid_routes:
        raise ValueError('invalid route_id %r' % route_id)
    if from_route_id is not None and from_route_id not in valid_routes:
        from_route_id = None

    conn = get_db()
    try:
        ensure_route_allocations_table(conn)
        cur = get_cursor(conn)
        total_qty = _trip_total_qty(conn, kind, trip_id)

        # Materialize legacy single-route assignment from rp03_arrival_plan if no splits exist yet
        cur.execute('SELECT id, route_id, priority FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s',
                    [kind, trip_id])
        existing = [dict(r) for r in cur.fetchall()]
        if not existing:
            cur.execute('SELECT route_id, priority FROM rp03_arrival_plan WHERE trip_kind = %s AND trip_id = %s',
                        [kind, trip_id])
            plan_row = cur.fetchone()
            if plan_row and plan_row['route_id'] in valid_routes and total_qty > 0:
                cur.execute('''
                    INSERT INTO rp03_route_allocations (trip_kind, trip_id, route_id, qty, priority, updated_by, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (trip_kind, trip_id, route_id) DO NOTHING
                ''', [kind, trip_id, plan_row['route_id'], total_qty, plan_row['priority'], user])
                cur.execute('SELECT id, route_id, priority, qty FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s',
                            [kind, trip_id])
                existing = [dict(r) for r in cur.fetchall()]

        by_route = {r['route_id']: r for r in existing}
        if not existing:
            # Re-fetch including qty when already populated
            pass
        cur.execute('SELECT id, route_id, qty, priority FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s',
                    [kind, trip_id])
        by_route = {r['route_id']: dict(r) for r in cur.fetchall()}

        if route_id is None:
            # Unassign: return from_route_id (or all routes) back to Unassigned
            if from_route_id is not None:
                cur.execute('DELETE FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s AND route_id = %s',
                            [kind, trip_id, from_route_id])
            else:
                cur.execute('DELETE FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s',
                            [kind, trip_id])
        else:
            # Enforce BRN01 norm: route must have TPH > 0 for this cargo (or existing allocation berth)
            cargo_name, _legacy_berth = _trip_cargo_and_berth(conn, kind, trip_id)
            existing_alloc_berth = ''
            cur.execute('''
                SELECT TRIM(b.berth_name) AS berth_name
                FROM rp03_route_allocations a
                JOIN port_berth_master b ON b.id = a.berth_id
                WHERE a.trip_kind = %s AND a.trip_id = %s AND a.route_id = %s
            ''', [kind, trip_id, route_id])
            ab_row = cur.fetchone()
            if ab_row and ab_row.get('berth_name'):
                existing_alloc_berth = ab_row['berth_name']

            vc_map = _cargo_type_cat_map()
            by_pair, route_median = _norms_lookup()
            ctype, ccat, allowed_map = _route_tph_for_trip(routes, cargo_name, existing_alloc_berth, vc_map, by_pair, route_median)
            if str(route_id) not in allowed_map:
                target_route_name = next((r['route_name'] for r in routes if r['id'] == route_id), str(route_id))
                cargo_label = cargo_name or 'Cargo'
                if existing_alloc_berth:
                    raise ValueError('Cannot add %s to %s: %s has 0 or blank TPH on %s.'
                                     % (cargo_label, target_route_name, existing_alloc_berth, target_route_name))
                raise ValueError('Cannot add %s to %s: no active TPH (> 0) configured on %s.'
                                 % (cargo_label, target_route_name, target_route_name))

            parsed_qty = None
            if raw_qty is not None and str(raw_qty).strip() != '':
                try:
                    parsed_qty = float(str(raw_qty).strip())
                except ValueError:
                    raise ValueError('Quantity must be a valid number.')

            if parsed_qty is not None and parsed_qty <= 0:
                target_to_clear = from_route_id if from_route_id is not None else route_id
                cur.execute('DELETE FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s AND route_id = %s',
                            [kind, trip_id, target_to_clear])
            elif from_route_id is not None and from_route_id != route_id:
                # Dragged an allocated card from from_route_id onto route_id
                src = by_route.get(from_route_id)
                if src:
                    move_qty = src['qty'] if parsed_qty is None else min(parsed_qty, src['qty'])
                    rem_src = round(src['qty'] - move_qty, 4)
                    if rem_src <= 0.01:
                        cur.execute('DELETE FROM rp03_route_allocations WHERE id = %s', [src['id']])
                    else:
                        cur.execute('UPDATE rp03_route_allocations SET qty = %s, updated_by = %s, updated_at = NOW() WHERE id = %s',
                                    [rem_src, user, src['id']])
                else:
                    move_qty = parsed_qty if parsed_qty is not None else max(total_qty, 1.0)
                cur.execute('''
                    INSERT INTO rp03_route_allocations (trip_kind, trip_id, route_id, qty, updated_by, updated_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (trip_kind, trip_id, route_id) DO UPDATE SET
                        qty = rp03_route_allocations.qty + EXCLUDED.qty,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = NOW()
                ''', [kind, trip_id, route_id, move_qty, user])
            elif from_route_id == route_id:
                # Inline qty edit on an existing route allocation card
                other_sum = sum(r['qty'] for rid, r in by_route.items() if rid != route_id)
                max_allowed = max(0.0, total_qty - other_sum)
                new_qty = max_allowed if parsed_qty is None else parsed_qty
                if total_qty > 0 and new_qty > max_allowed + 0.1:
                    raise ValueError('Only %.1f MT available (total %.1f MT).' % (max_allowed, total_qty))
                cur.execute('''
                    INSERT INTO rp03_route_allocations (trip_kind, trip_id, route_id, qty, updated_by, updated_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (trip_kind, trip_id, route_id) DO UPDATE SET
                        qty = EXCLUDED.qty,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = NOW()
                ''', [kind, trip_id, route_id, new_qty, user])
            else:
                # Dropped from Unassigned onto route_id (either full remaining or partial split qty)
                used_sum = sum(r['qty'] for r in by_route.values())
                remaining = max(0.0, total_qty - used_sum)
                add_qty = remaining if parsed_qty is None else parsed_qty
                if total_qty > 0:
                    if remaining <= 0.1:
                        raise ValueError('All %.1f MT is already allocated to routes.' % total_qty)
                    if add_qty > remaining + 0.1:
                        raise ValueError('Only %.1f MT remaining in Unassigned (total %.1f MT).' % (remaining, total_qty))
                elif add_qty <= 0:
                    add_qty = 1.0
                cur.execute('''
                    INSERT INTO rp03_route_allocations (trip_kind, trip_id, route_id, qty, updated_by, updated_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (trip_kind, trip_id, route_id) DO UPDATE SET
                        qty = rp03_route_allocations.qty + EXCLUDED.qty,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = NOW()
                ''', [kind, trip_id, route_id, add_qty, user])

        # Sync primary route_id & berth_id in rp03_arrival_plan (reverts berth when unassigned)
        cur.execute('''
            SELECT route_id, berth_id FROM rp03_route_allocations
            WHERE trip_kind = %s AND trip_id = %s
            ORDER BY id LIMIT 1
        ''', [kind, trip_id])
        first_alloc = cur.fetchone()
        primary_route = first_alloc['route_id'] if first_alloc else None
        primary_berth = first_alloc['berth_id'] if first_alloc else None
        cur.execute('''
            ALTER TABLE rp03_arrival_plan
            ADD COLUMN IF NOT EXISTS manual_unassigned BOOLEAN NOT NULL DEFAULT FALSE
        ''')
        cur.execute('''
            INSERT INTO rp03_arrival_plan (trip_kind, trip_id, route_id, berth_id, manual_unassigned, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (trip_kind, trip_id) DO UPDATE SET
                route_id          = EXCLUDED.route_id,
                berth_id          = EXCLUDED.berth_id,
                manual_unassigned = EXCLUDED.manual_unassigned,
                updated_by        = EXCLUDED.updated_by,
                updated_at        = NOW()
        ''', [kind, trip_id, primary_route, primary_berth, bool(route_id is None and from_route_id is not None and not first_alloc), user])
        cur.execute('''DELETE FROM rp03_arrival_plan WHERE trip_kind = %s AND trip_id = %s
                       AND berth_id IS NULL AND route_id IS NULL AND priority IS NULL
                       AND COALESCE(manual_unassigned, FALSE) = FALSE''', [kind, trip_id])

        conn.commit()
        cur.close()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_plan(form, user, fields):
    """Upsert only `fields` of one trip's plan ('berth_id' for staff; 'route_id',
    'priority' for the customer), leaving the other side's choices alone. A plan
    with nothing left in it is deleted."""
    _assert_not_frozen()
    kind = (form.get('kind') or '').strip().upper()
    if kind not in ('BARGE', 'MBC'):
        raise ValueError('unknown trip kind: %r' % kind)
    trip_id = _int(form.get('trip_id'))
    if trip_id is None:
        raise ValueError('missing trip id')
    berths, routes = options()
    values = {}
    for f in fields:
        v = _int(form.get(f))
        if v is not None:
            ok = {'berth_id': {b['id'] for b in berths},
                  'route_id': {r['id'] for r in routes},
                  'priority': set(PRIORITIES)}[f]
            if v not in ok:
                raise ValueError('%s %r is not an allowed choice' % (f, v))
        values[f] = v

    cols = list(values)
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute(f'''
        INSERT INTO rp03_arrival_plan (trip_kind, trip_id, {', '.join(cols)}, updated_by, updated_at)
        VALUES (%s, %s, {', '.join(['%s'] * len(cols))}, %s, %s)
        ON CONFLICT (trip_kind, trip_id) DO UPDATE SET
            {', '.join(f'{c} = EXCLUDED.{c}' for c in cols)},
            updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at
    ''', [kind, trip_id] + [values[c] for c in cols] + [user, datetime.now()])

    if 'berth_id' in values:
        ensure_route_allocations_table(conn)
        cargo_name, new_berth_name = _trip_cargo_and_berth(conn, kind, trip_id)
        vc_map = _cargo_type_cat_map()
        by_pair, route_median = _norms_lookup()
        _ctype, _ccat, allowed_map = _route_tph_for_trip(routes, cargo_name, new_berth_name, vc_map, by_pair, route_median)
        allowed_ids = [int(rid) for rid in allowed_map.keys()]
        if allowed_ids:
            cur.execute('DELETE FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s AND route_id <> ALL(%s)',
                        [kind, trip_id, allowed_ids])
        else:
            cur.execute('DELETE FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s', [kind, trip_id])

        cur.execute('SELECT route_id FROM rp03_route_allocations WHERE trip_kind = %s AND trip_id = %s ORDER BY id LIMIT 1',
                    [kind, trip_id])
        first_alloc = cur.fetchone()
        if first_alloc:
            cur.execute('UPDATE rp03_arrival_plan SET route_id = %s WHERE trip_kind = %s AND trip_id = %s',
                        [first_alloc['route_id'], kind, trip_id])
        else:
            cur.execute('''UPDATE rp03_arrival_plan SET route_id = NULL
                           WHERE trip_kind = %s AND trip_id = %s AND route_id IS NOT NULL
                             AND NOT (route_id = ANY(%s))''',
                        [kind, trip_id, allowed_ids or [-1]])

    cur.execute('''DELETE FROM rp03_arrival_plan WHERE trip_kind = %s AND trip_id = %s
                   AND berth_id IS NULL AND route_id IS NULL AND priority IS NULL''', [kind, trip_id])
    conn.commit()
    cur.close()
    conn.close()


# ----------------------------------------------------------------------------
# Trips and ETAs
# ----------------------------------------------------------------------------
def _fetch():
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute('''
        WITH vcn_lueu_sums AS (
            SELECT ll.source_id,
                   ll.barge_name,
                   COALESCE(SUM(COALESCE(ll.quantity, 0)), 0) AS discharged_qty
            FROM lueu_lines ll
            WHERE ll.is_deleted IS NOT TRUE
              AND ll.source_type = 'VCN'
            GROUP BY ll.source_id, ll.barge_name
        ),
        vcn_lueu_last AS (
            SELECT DISTINCT ON (ll.source_id, ll.barge_name)
                   ll.source_id,
                   ll.barge_name,
                   ll.quantity    AS last_discharge_qty,
                   ll.entry_date  AS last_discharge_date,
                   ll.to_time     AS last_to_time,
                   ll.route_name  AS last_route_name,
                   ll.berth_name  AS last_berth_name
            FROM lueu_lines ll
            WHERE ll.is_deleted IS NOT TRUE
              AND ll.source_type = 'VCN'
            ORDER BY ll.source_id, ll.barge_name,
                     ll.entry_date DESC NULLS LAST,
                     CASE WHEN COALESCE(ll.quantity, 0) > 0 THEN 0 ELSE 1 END,
                     ll.to_time DESC NULLS LAST,
                     ll.id DESC
        ),
        vcn_lueu_route AS (
            SELECT DISTINCT ON (ll.source_id, ll.barge_name)
                   ll.source_id,
                   ll.barge_name,
                   ll.route_name  AS last_route_name,
                   ll.berth_name  AS last_berth_name
            FROM lueu_lines ll
            WHERE ll.is_deleted IS NOT TRUE
              AND ll.source_type = 'VCN'
              AND COALESCE(TRIM(ll.route_name), '') <> ''
            ORDER BY ll.source_id, ll.barge_name,
                     ll.entry_date DESC NULLS LAST,
                     ll.to_time DESC NULLS LAST,
                     ll.id DESC
        )
        SELECT b.id, b.barge_name, b.trip_number, b.cargo_name, b.discharge_quantity,
               b.discharge_quantity AS bl_qty,
               COALESCE(ds.discharged_qty, 0) AS discharged_qty,
               CASE WHEN b.discharge_quantity IS NULL THEN NULL
                    ELSE GREATEST(0, COALESCE(b.discharge_quantity, 0) - COALESCE(ds.discharged_qty, 0))
               END AS qty_balance,
               dl.last_discharge_qty,
               dl.last_discharge_date,
               dl.last_to_time,
               COALESCE(NULLIF(TRIM(dl.last_route_name), ''), dr.last_route_name) AS last_route_name,
               COALESCE(NULLIF(TRIM(dl.last_berth_name), ''), dr.last_berth_name) AS last_berth_name,
               b.contractor_name, h.doc_num AS doc_num, h.vessel_name, h.operation_type,
               b.trip_start, b.along_side_vessel, b.commenced_loading,
               b.completed_loading, b.cast_off_mv, b.anchored_gull_island,
               b.aweigh_gull_island, b.amf_at_port,
               b.along_side_berth, b.commence_discharge_berth, b.completed_discharge_berth
        FROM ldud_barge_lines b
        JOIN ldud_header h ON h.id = b.ldud_id
        LEFT JOIN vcn_lueu_sums ds
               ON ds.source_id = h.vcn_id
              AND ds.barge_name = CONCAT(b.barge_name, ' / ', COALESCE(b.trip_number::text, '1'))
        LEFT JOIN vcn_lueu_last dl
               ON dl.source_id = h.vcn_id
              AND dl.barge_name = CONCAT(b.barge_name, ' / ', COALESCE(b.trip_number::text, '1'))
        LEFT JOIN vcn_lueu_route dr
               ON dr.source_id = h.vcn_id
              AND dr.barge_name = CONCAT(b.barge_name, ' / ', COALESCE(b.trip_number::text, '1'))
        WHERE COALESCE(b.barge_name, '') <> ''
    ''')
    barges = cur.fetchall()
    cur.execute('''
        WITH mbc_lueu_sums AS (
            SELECT ll.source_id,
                   COALESCE(SUM(COALESCE(ll.quantity, 0)), 0) AS discharged_qty
            FROM lueu_lines ll
            WHERE ll.is_deleted IS NOT TRUE
              AND ll.source_type = 'MBC'
            GROUP BY ll.source_id
        ),
        mbc_lueu_last AS (
            SELECT DISTINCT ON (ll.source_id)
                   ll.source_id,
                   ll.quantity    AS last_discharge_qty,
                   ll.entry_date  AS last_discharge_date,
                   ll.to_time     AS last_to_time,
                   ll.route_name  AS last_route_name,
                   ll.berth_name  AS last_berth_name
            FROM lueu_lines ll
            WHERE ll.is_deleted IS NOT TRUE
              AND ll.source_type = 'MBC'
            ORDER BY ll.source_id,
                     ll.entry_date DESC NULLS LAST,
                     CASE WHEN COALESCE(ll.quantity, 0) > 0 THEN 0 ELSE 1 END,
                     ll.to_time DESC NULLS LAST,
                     ll.id DESC
        ),
        mbc_lueu_route AS (
            SELECT DISTINCT ON (ll.source_id)
                   ll.source_id,
                   ll.route_name  AS last_route_name,
                   ll.berth_name  AS last_berth_name
            FROM lueu_lines ll
            WHERE ll.is_deleted IS NOT TRUE
              AND ll.source_type = 'MBC'
              AND COALESCE(TRIM(ll.route_name), '') <> ''
            ORDER BY ll.source_id,
                     ll.entry_date DESC NULLS LAST,
                     ll.to_time DESC NULLS LAST,
                     ll.id DESC
        )
        SELECT m.id, m.mbc_name, m.doc_num, m.cargo_name, m.bl_quantity,
               m.bl_quantity AS bl_qty,
               COALESCE(ds.discharged_qty, 0) AS discharged_qty,
               CASE WHEN m.bl_quantity IS NULL THEN NULL
                    ELSE GREATEST(0, COALESCE(m.bl_quantity, 0) - COALESCE(ds.discharged_qty, 0))
               END AS qty_balance,
               dl.last_discharge_qty,
               dl.last_discharge_date,
               dl.last_to_time,
               COALESCE(NULLIF(TRIM(dl.last_route_name), ''), dr.last_route_name) AS last_route_name,
               COALESCE(NULLIF(TRIM(dl.last_berth_name), ''), dr.last_berth_name) AS last_berth_name,
               m.quantity_uom, m.load_port, m.operation_type,
               lp.arrived_load_port,
               lp.alongside_berth      AS lp_alongside_berth,
               lp.loading_commenced    AS lp_loading_commenced,
               lp.loading_completed    AS lp_loading_completed,
               lp.cast_off_load_port,
               dp.arrival_gull_island, dp.departure_gull_island,
               dp.vessel_arrival_port, dp.unloading_commenced, dp.unloading_completed,
               dp.vessel_unloading_berth
        FROM mbc_header m
        LEFT JOIN LATERAL (SELECT * FROM mbc_load_port_lines      x WHERE x.mbc_id = m.id ORDER BY x.id LIMIT 1) lp ON TRUE
        LEFT JOIN LATERAL (SELECT * FROM mbc_discharge_port_lines x WHERE x.mbc_id = m.id ORDER BY x.id LIMIT 1) dp ON TRUE
        LEFT JOIN mbc_lueu_sums ds ON ds.source_id = m.id
        LEFT JOIN mbc_lueu_last dl ON dl.source_id = m.id
        LEFT JOIN mbc_lueu_route dr ON dr.source_id = m.id
        WHERE COALESCE(m.mbc_name, '') <> ''
    ''')
    mbcs = cur.fetchall()
    cur.close()
    conn.close()
    return barges, mbcs


def _with_jaigarh(mbcs):
    """MBC01 rows with Jaigarh's times filling blank load-port milestones, plus the
    voyages Jaigarh has and MBC01 does not yet. The board must open without them."""
    try:
        from modules.MBC01.jaigarh import rp03_rows
        extra, times = rp03_rows()
    except Exception:
        log.exception('RP03: Jaigarh feed unavailable, board shows MBC01 only')
        return list(mbcs)
    for r in mbcs:
        for col, val in (times.get(r['id']) or {}).items():
            if val and not r.get(col):
                r[col] = val
    return list(mbcs) + extra


def _leg_table(rows, stages, arrival_col):
    """{stage: (p10, p50, p90, n)} hours from that milestone to arrival."""
    samples = defaultdict(list)
    for r in rows:
        arrival = _dt(r[arrival_col])
        if not arrival:
            continue
        for col, _label in stages:
            t = _dt(r.get(col))
            if not t:
                continue
            hrs = (arrival - t).total_seconds() / 3600
            if 0 <= hrs <= MAX_H:
                samples[col].append(hrs)
    table = {}
    for col, vals in samples.items():
        if len(vals) < MIN_N:
            continue
        deciles = quantiles(vals, n=10)
        table[col] = (round(deciles[0], 1), round(median(vals), 1),
                      round(deciles[8], 1), len(vals))
    return table


def _model_etas(barges, mbcs, now):
    """{(kind, trip_id): v6 prediction}, or {} — the board must still open on
    plain medians if scikit-learn or the model file is missing on this server."""
    try:
        from .eta_predict import predict_board
        return predict_board(barges, mbcs, now=now)
    except Exception:
        log.exception('RP03: v6 ETA model unavailable, using median legs')
        return {}


_cache = {'at': 0.0, 'data': None}
_cache_lock = threading.Lock()


def _inputs(now, cached):
    """Rows, model ETAs and leg tables: the slow part of a board, shared by the staff
    and customer pages for CACHE_S seconds."""
    with _cache_lock:
        if cached and _cache['data'] and time.monotonic() - _cache['at'] < CACHE_S:
            return _cache['data']
        barges, mbcs = _fetch()
        mbc_table = _leg_table(mbcs, MBC_STAGES, MBC_ARRIVAL)   # completed MBC01 voyages only
        mbcs = _with_jaigarh(mbcs)
        data = (barges, mbcs, _model_etas(barges, mbcs, now),
                _leg_table(barges, BARGE_STAGES, BARGE_ARRIVAL), mbc_table)
        if cached:
            _cache.update(at=time.monotonic(), data=data)
        return data


def _open_trips(rows, stages, table, arrival_col, done_col, spec, now, plans, etas):
    """Live trips, each tagged 'inbound' / 'arrived' / 'unknown'.

    One flat list rather than three, so the caller can pick the latest trip per
    vessel ACROSS buckets — otherwise a barge on a fresh run shows up again as
    an older, never-discharged trip sitting in 'at port'."""
    labels = dict(stages)
    trips = []
    for r in rows:
        arrival = _dt(r[arrival_col])
        commenced_dt = _dt(r.get(COMMENCE[spec['kind']]))
        done = _dt(r[done_col])
        if not arrival and commenced_dt and not done:
            arrival = commenced_dt
        if arrival and done:
            continue                        # discharged and gone
        stamped = [(col, _dt(r.get(col))) for col, _l in stages if _dt(r.get(col))]
        last = stamped[-1] if stamped else None
        seen_at = arrival or (last[1] if last else None)
        if not seen_at or seen_at < now - timedelta(days=STALE_DAYS):
            continue                        # abandoned document, not a voyage
        raw_bl = r.get('bl_qty') if r.get('bl_qty') is not None else r.get(spec['qty'])
        discharged_qty = float(r.get('discharged_qty') or 0.0)
        qty_bal = r.get('qty_balance') if r.get('qty_balance') is not None else raw_bl
        last_d_date = (r.get('last_discharge_date') or '').strip()
        last_d_time = (r.get('last_to_time') or '').strip()
        last_d_at = ('%s %s' % (last_d_date, last_d_time)).strip() if last_d_date else ''
        ops_route_name = (r.get('last_route_name') or '').strip()
        ops_berth_name = (
            r.get('last_berth_name')
            or (r.get('vessel_unloading_berth') if spec['kind'] == 'MBC' else '')
            or ''
        ).strip()
        trip = {
            'id':         r['id'],
            'kind':       spec['kind'],
            'name':       (r[spec['name']] or '').strip(),
            'doc':        r.get('doc_num') or '',
            'cargo':      (r.get('cargo_name') or '').strip(),
            'qty':        float(qty_bal) if qty_bal is not None else None,
            'bl_qty':     float(raw_bl) if raw_bl is not None else None,
            'discharged_qty': round(discharged_qty, 1),
            'last_discharge_qty': round(float(r['last_discharge_qty']), 1) if r.get('last_discharge_qty') is not None else None,
            'last_discharge_at': last_d_at,
            'ops_route_name': ops_route_name,
            'ops_berth_name': ops_berth_name,
            'commenced_dt': commenced_dt,
            'commenced_at': commenced_dt.strftime('%d-%m %H:%M') if commenced_dt else None,
            'commenced_clock': commenced_dt.strftime('%I:%M %p').lstrip('0') if commenced_dt else None,
            'uom':        (r.get('quantity_uom') or 'MT'),
            'via':        (r.get(spec['via']) or '').strip(),
            'trip_label': spec['trip_label'](r),
            'jaigarh':    bool(r.get('jaigarh')),    # not in MBC01 yet, from the Jaigarh feed
            'last_stage': labels.get(last[0], '') if last else '',
            'last_at':    last[1] if last else None,
            'first_at':   stamped[0][1] if stamped else None,
            'depart_at':  _dt(r.get(DEPART[spec['kind']])),
            'sort_at':    seen_at,
        }
        plan = plans.get((spec['kind'], r['id'])) or {}
        trip.update({
            'berth_id': plan.get('berth_id'), 'berth': plan.get('berth_name'),
            'route_id': plan.get('route_id'), 'route': plan.get('route_name'),
            'priority': plan.get('priority'), 'planned_by': plan.get('updated_by'),
            'manual_unassigned': bool(plan.get('manual_unassigned')),
        })
        if arrival:
            trip.update({'bucket': 'arrived', 'arrived_at': arrival})
            trips.append(trip)
            continue
        band = table.get(last[0]) if last else None
        if band:
            p10, p50, p90, n = band
            trip.update({
                'eta':     last[1] + timedelta(hours=p50),
                'eta_p10': last[1] + timedelta(hours=p10),
                'eta_p90': last[1] + timedelta(hours=p90),
                'leg_p50': p50,
                'leg_n':   n,
            })
        pred = etas.get((spec['kind'], r['id']))
        if pred:
            # A median-only stage returns no band of its own; keep the table's.
            trip.update({'eta': pred['eta'], 'eta_source': 'model',
                         'missed_tide': pred['missed_tide']})
            if pred['eta_p10'] and pred['eta_p90']:
                trip.update({'eta_p10': pred['eta_p10'], 'eta_p90': pred['eta_p90']})
        # No band means either no milestone at all, or one with too few past
        # samples to average — show it, don't guess. Hiding it loses the cargo.
        trip['bucket'] = 'inbound' if trip.get('eta') else 'unknown'
        trips.append(trip)
    return trips


def _flag_berth_clashes(trips):
    """Mark trips sharing a berth within BERTH_GAP_H of each other."""
    by_berth = defaultdict(list)
    for t in trips:
        when = t.get('eta') or t.get('arrived_at')
        if t.get('berth_id') and when:
            by_berth[t['berth_id']].append((when, t))
    for group in by_berth.values():
        group.sort(key=lambda p: p[0])
        for (t1, a), (t2, b) in zip(group, group[1:]):
            if (t2 - t1).total_seconds() / 3600 < BERTH_GAP_H:
                a['berth_clash'] = b['berth_clash'] = True


def _latest_per_vessel(trips):
    """One row per barge / MBC — the trip with the most recent milestone."""
    best = {}
    for t in trips:
        key = (t['kind'], t['name'].upper())
        if key not in best or t['sort_at'] > best[key]['sort_at']:
            best[key] = t
    return list(best.values())


# ----------------------------------------------------------------------------
# Gantt
# ----------------------------------------------------------------------------
def _bars(t, now, start, end):
    """Segments (CSS class, left %, width %) and the ETA marker for one trip row."""
    span = (end - start).total_seconds()

    def pct(x):
        return min(max((x - start).total_seconds() / span * 100, 0.0), 100.0)

    segs = []

    def seg(cls, a, b, title):
        if a and b and b > a and b > start and a < end:
            left, right = round(pct(a), 2), round(pct(b), 2)
            if right > left:
                segs.append({'cls': cls, 'left': left, 'width': round(right - left, 2), 'title': title})

    fmt = '%d-%m %H:%M'
    arrived, eta, dep = t.get('arrived_at'), t.get('eta'), t.get('depart_at')
    at_lp = 'At %s' % (t['via'] or 'load point')
    if arrived:
        seg('load', t['first_at'], dep or arrived, at_lp)
        seg('sail', dep, arrived, 'Sailing to Dharamtar')
        seg('port', arrived, max(now, arrived), 'At Dharamtar since %s' % arrived.strftime(fmt))
    else:
        seg('load', t['first_at'], dep or min(now, eta), at_lp)
        if eta < now:
            seg('late', dep or t['first_at'], now, 'Overdue: ETA was %s' % eta.strftime(fmt))
        else:
            seg('sail', dep or now, eta, 'Sailing to Dharamtar' if dep else 'Still at load point')
        seg('band', t.get('eta_p10'), t.get('eta_p90'), 'Likely arrival window %s to %s' % (
            t['eta_p10'].strftime(fmt), t['eta_p90'].strftime(fmt)) if t.get('eta_p10') else '')
    marker = round(pct(eta), 2) if eta and start <= eta <= end else None
    return segs, marker


def board(now=None, fresh=False):
    """The Gantt cascade: every live barge / MBC, ordered by when it reaches (or
    reached) Dharamtar, over BEFORE_H hours back to AFTER_H ahead."""
    if fresh:
        with _cache_lock:
            _cache['data'] = None
    cached = (now is None and not fresh)
    now = now or datetime.now()
    barges, mbcs, etas, barge_table, mbc_table = _inputs(now, cached)
    plans = _plans()

    trips = _latest_per_vessel(
        _open_trips(barges, BARGE_STAGES, barge_table, BARGE_ARRIVAL, BARGE_DONE,
                    {'kind': 'BARGE', 'name': 'barge_name', 'qty': 'discharge_quantity',
                     'via': 'vessel_name',
                     'trip_label': lambda r: 'Trip %s' % r['trip_number'] if r.get('trip_number') else ''},
                    now, plans, etas)
        + _open_trips(mbcs, MBC_STAGES, mbc_table, MBC_ARRIVAL, MBC_DONE,
                      {'kind': 'MBC', 'name': 'mbc_name', 'qty': 'bl_quantity',
                       'via': 'load_port', 'trip_label': lambda r: r.get('doc_num') or ''},
                      now, plans, etas))
    at_port = [t for t in trips if t['bucket'] == 'arrived']
    inbound = [t for t in trips if t['bucket'] == 'inbound']
    unknown = [t for t in trips if t['bucket'] == 'unknown']
    _flag_berth_clashes(inbound + at_port)

    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=BEFORE_H)
    end = start + timedelta(hours=BEFORE_H + AFTER_H + 1)
    rows = sorted(at_port, key=lambda x: x['arrived_at']) + sorted(inbound, key=lambda x: x['eta'])
    for t in rows:
        t['bars'], t['marker'] = _bars(t, now, start, end)
        t['overdue'] = t['bucket'] == 'inbound' and t['eta'] < now
        t['beyond'] = t['bucket'] == 'inbound' and t['eta'] > end

    span = (end - start).total_seconds()
    ticks = []
    tick = start + timedelta(hours=(OPS_HOUR - start.hour) % TICK_H)
    while tick < end:
        ticks.append({'pct': round((tick - start).total_seconds() / span * 100, 2),
                      'label': tick.strftime('%a %d %H:%M' if tick.hour == OPS_HOUR else '%H:%M'),
                      'day': tick.hour == OPS_HOUR})
        tick += timedelta(hours=TICK_H)

    berths, routes = options()
    return {
        'now': now, 'start': start, 'end': end, 'ticks': ticks,
        'now_pct': round((now - start).total_seconds() / span * 100, 2),
        'rows': rows,
        'unknown': sorted(unknown, key=lambda x: x['sort_at'], reverse=True),
        'counts': {'at_port': len(at_port), 'inbound': len(inbound),
                   'next24': sum(1 for t in inbound if now <= t['eta'] < now + timedelta(hours=24)),
                   'overdue': sum(1 for t in inbound if t['eta'] < now),
                   'jaigarh': sum(1 for t in rows if t['jaigarh']),
                   'clashes': sum(1 for t in rows if t.get('berth_clash')),
                   'missed': sum(1 for t in inbound if t.get('missed_tide'))},
        'berths': berths, 'routes': routes, 'priorities': list(PRIORITIES),
    }


def _cargo_type_cat_map():
    """Build dynamic cargo_name & cargo_category -> (cargo_type, cargo_category) lookup from vessel_cargo."""
    conn = get_db()
    cur = get_cursor(conn)
    cur.execute('''
        SELECT TRIM(cargo_name) AS cargo_name,
               TRIM(COALESCE(cargo_type, '')) AS cargo_type,
               TRIM(COALESCE(cargo_category, '')) AS cargo_category
        FROM vessel_cargo
        WHERE NULLIF(TRIM(cargo_type), '') IS NOT NULL
          AND NULLIF(TRIM(cargo_category), '') IS NOT NULL
        ORDER BY id
    ''')
    by_name = {}
    by_cat = {}
    for r in cur.fetchall():
        pair = (r['cargo_type'], r['cargo_category'])
        if r['cargo_name']:
            by_name.setdefault(r['cargo_name'].upper(), pair)
        if r['cargo_category']:
            by_cat.setdefault(r['cargo_category'].upper(), pair)
    cur.close()
    conn.close()
    return {'by_name': by_name, 'by_cat': by_cat}


def _norms_lookup():
    """Read (berth_upper, route_upper) -> cargo_values and route_upper -> {(ctype_u, ccat_u): [tph]}."""
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute('''
            SELECT UPPER(TRIM(berth_used)) AS berth_u,
                   UPPER(TRIM(route_used)) AS route_u,
                   COALESCE(cargo_values, '{}'::jsonb) AS cargo_values
            FROM operation_berth_route_norms
        ''')
        rows = cur.fetchall()
    except Exception:
        conn.rollback()
        rows = []
    cur.close()
    conn.close()

    by_pair = {}
    by_route_cat = defaultdict(list)
    for r in rows:
        cvals = r['cargo_values'] if isinstance(r['cargo_values'], dict) else {}
        pair_map = {}
        for ctype, cats in cvals.items():
            if not isinstance(cats, dict):
                continue
            for ccat, val in cats.items():
                try:
                    tph = float(val)
                except (TypeError, ValueError):
                    continue
                if tph <= 0:
                    continue
                key = (str(ctype).strip().upper(), str(ccat).strip().upper())
                pair_map[key] = tph
                by_route_cat[(r['route_u'], key)].append(tph)
        by_pair[(r['berth_u'], r['route_u'])] = pair_map

    route_median = {k: round(median(vals), 1) for k, vals in by_route_cat.items() if vals}
    return by_pair, route_median


def _match_cargo_type_cat(cargo_name, vc_map):
    """Resolve (cargo_type, cargo_category) dynamically from vessel_cargo names and categories."""
    cn = (cargo_name or '').strip()
    if not cn:
        return None, None
    upper = cn.upper()
    by_name = vc_map.get('by_name', {})
    by_cat = vc_map.get('by_cat', {})

    if upper in by_name:
        return by_name[upper]
    if upper in by_cat:
        return by_cat[upper]

    for key_u, pair in by_name.items():
        if key_u in upper or upper in key_u:
            return pair
    for key_u, pair in by_cat.items():
        if key_u in upper or upper in key_u:
            return pair

    # Fallback only for DPR-canonical HMGP slot when absent from vessel_cargo
    if 'HMGP' in upper or 'MGP' in upper:
        return ('IBRM', 'HMGP')
    return None, None


def _route_lueu_totals(ops_date):
    """Return {ROUTE_NAME_UPPER: qty_mt} discharged in LUEU for the 6 AM - 6 AM ops_date."""
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute('''
            SELECT UPPER(TRIM(route_name)) AS route_u,
                   COALESCE(SUM(COALESCE(quantity, 0)), 0) AS qty_mt
            FROM lueu_lines
            WHERE is_deleted IS NOT TRUE
              AND NULLIF(TRIM(route_name), '') IS NOT NULL
              AND NULLIF(TRIM(entry_date), '') IS NOT NULL
              AND TO_DATE(TRIM(entry_date), 'YYYY-MM-DD') = %s::date
            GROUP BY UPPER(TRIM(route_name))
        ''', [ops_date])
        return {r['route_u']: float(r['qty_mt'] or 0.0) for r in cur.fetchall()}
    finally:
        cur.close()
        conn.close()


def share_board(now=None, fresh=False):
    """Share board view: Routes on Y-axis, Time Required on X-axis,
    with Arrived at Port and Next Tide / Inbound separated in FIFO order,
    supporting partial-quantity splits across routes.

    From 6:00 AM until frozen: uses live MV Barge Qty Balance (BL - LUEU discharge)
    and auto-displays vessels whose discharge commenced in 6:00-10:00 AM.
    Once frozen, returns the saved frozen_snapshot with no live updates.
    """
    is_frozen, freeze_state, frozen_snap = get_frozen_snapshot()
    if is_frozen and isinstance(frozen_snap, dict) and frozen_snap.get('routes'):
        snap_copy = dict(frozen_snap)
        snap_copy['freeze_state'] = freeze_state
        return snap_copy

    base = board(now=now, fresh=fresh)
    now_dt = base['now']
    morning_active = (now_dt.hour >= 6)
    morning_start = now_dt.replace(hour=6, minute=0, second=0, microsecond=0)
    morning_end = now_dt.replace(hour=10, minute=0, second=0, microsecond=0)

    port_tides = _port_tides(now_dt)
    high_dts = port_tides.get('high_dts') or []
    vc_map = _cargo_type_cat_map()
    by_pair, route_median = _norms_lookup()
    alloc_map = _route_allocations()
    routes = base['routes']
    berths = base['berths']
    route_by_upper = {
        r['route_name'].strip().upper(): r
        for r in routes if (r.get('route_name') or '').strip()
    }
    berth_by_upper = {
        b['berth_name'].strip().upper(): b
        for b in berths if (b.get('berth_name') or '').strip()
    }
    morning_running = []

    def _calc_tph_map(t, qty_val, override_route_id=None, override_berth_name=None):
        ctype, ccat, base_map = _route_tph_for_trip(
            routes, t.get('cargo'), override_berth_name, vc_map, by_pair, route_median
        )
        tph_by_route = {}
        for rid, info in base_map.items():
            tph = info['tph']
            req_h = round(qty_val / tph, 1) if qty_val > 0 else None
            tph_by_route[rid] = {
                'tph': tph,
                'hours': req_h,
                'exact': info['exact'],
            }
        active_norm = tph_by_route.get(str(override_route_id)) if override_route_id else None
        return ctype, ccat, tph_by_route, active_norm

    def _build_cards(t, fifo_rank):
        total_qty = float(t['qty']) if t.get('qty') is not None else 0.0
        eta_or_arr = t.get('arrived_at') or t.get('eta')
        # Unassigned cards validate route eligibility across median/all berths for the cargo
        _ctype, _ccat, valid_route_map, _ = _calc_tph_map(t, total_qty, None, None)
        raw_allocs = alloc_map.get((t['kind'], t['id'])) or []

        # Backward compat: single route in rp03_arrival_plan before first split
        if not raw_allocs and t.get('route_id'):
            raw_allocs = [{
                'route_id': t['route_id'],
                'route_name': t.get('route') or '',
                'qty': total_qty,
                'priority': t.get('priority'),
                'berth_id': t.get('berth_id'),
                'berth_name': t.get('berth') or '',
            }]

        # Trim manual allocations if live MV Barge balance decreased via LUEU discharge
        if raw_allocs:
            trimmed = []
            rem_cap = max(0.0, total_qty)
            for a in raw_allocs:
                aq = float(a.get('qty') or 0)
                if total_qty > 0 and aq > 0:
                    take = min(aq, rem_cap)
                    rem_cap = max(0.0, rem_cap - take)
                    if take > 0.01:
                        ac = dict(a)
                        ac['qty'] = take
                        trimmed.append(ac)
                elif total_qty <= 0:
                    continue
                else:
                    trimmed.append(a)
            raw_allocs = trimmed

        cdt = t.get('commenced_dt')
        # Active in 6 AM - 10 AM slot: either commenced in [06:00, 10:00) OR already ongoing before 06:00 with balance > 0
        is_morning_commenced = bool(
            morning_active
            and cdt is not None
            and cdt < morning_end
            and (cdt >= morning_start or total_qty > 0)
        )
        morning_start_h = (
            round(max(0.0, min(4.0, (cdt - morning_start).total_seconds() / 3600.0)), 2)
            if is_morning_commenced and cdt is not None else None
        )

        # From 6 AM until plan is manually set/frozen: auto-show morning/ongoing vessel without plan
        # unless the planner explicitly dragged it back to Unassigned
        if is_morning_commenced and not raw_allocs and not t.get('manual_unassigned'):
            auto_route = None
            ops_r = (t.get('ops_route_name') or '').strip().upper()
            if ops_r and ops_r in route_by_upper:
                auto_route = route_by_upper[ops_r]
            ops_b_raw = (t.get('ops_berth_name') or '').strip()
            ops_b_parts = [p.strip().upper() for p in ops_b_raw.split(',') if p.strip()]
            auto_berth = next((berth_by_upper[p] for p in ops_b_parts if p in berth_by_upper), None)
            if auto_route is None and auto_berth is not None:
                ctype_m, ccat_m = _match_cargo_type_cat(t.get('cargo'), vc_map)
                matched_routes = []
                for r_cand in routes:
                    if str(r_cand['id']) not in valid_route_map:
                        continue
                    elig = _eligible_berths_for_route(berths, r_cand['route_name'], ctype_m, ccat_m, by_pair)
                    if any(eb['id'] == auto_berth['id'] for eb in elig):
                        matched_routes.append(r_cand)
                if len(matched_routes) == 1:
                    auto_route = matched_routes[0]
            if auto_route is not None:
                raw_allocs = [{
                    'id': 0,
                    'route_id': auto_route['id'],
                    'route_name': auto_route['route_name'],
                    'qty': total_qty,
                    'priority': t.get('priority'),
                    'berth_id': auto_berth['id'] if auto_berth else None,
                    'berth_name': auto_berth['berth_name'] if auto_berth else '',
                    'is_auto_morning': True,
                }]

        if is_morning_commenced:
            first_a = raw_allocs[0] if raw_allocs and (raw_allocs[0].get('is_auto_morning') or str(raw_allocs[0]['route_id']) in valid_route_map) else None
            morning_running.append({
                'kind': t['kind'],
                'id': t['id'],
                'name': t['name'],
                'trip_label': t.get('trip_label') or '',
                'cargo': t.get('cargo') or '',
                'via': t.get('via') or '',
                'commenced_clock': ('6:00 AM (Cont.)' if (is_morning_commenced and cdt < morning_start) else (t.get('commenced_clock') or '')),
                'commenced_at': t.get('commenced_at') or '',
                'morning_start_h': morning_start_h,
                'bl_qty': round(float(t['bl_qty']), 1) if t.get('bl_qty') is not None else 0,
                'discharged_qty': round(float(t.get('discharged_qty') or 0), 1),
                'qty': round(total_qty, 1),
                'uom': t.get('uom') or 'MT',
                'last_discharge_qty': t.get('last_discharge_qty'),
                'last_discharge_at': t.get('last_discharge_at') or '',
                'route_id': first_a['route_id'] if first_a else None,
                'route': (first_a.get('route_name') or '') if first_a else (t.get('ops_route_name') or ''),
                'berth': (first_a.get('berth_name') or '') if first_a and first_a.get('berth_name') else (t.get('ops_berth_name') or ''),
                'has_manual_plan': bool(alloc_map.get((t['kind'], t['id']))),
                'auto_placed': bool(first_a and first_a.get('is_auto_morning')),
                '_sort_cdt': cdt.timestamp() if cdt else 0,
            })

        # Never show cargo on a route whose BRN01 TPH is 0 or blank for this cargo
        # (unless auto-placed on its active ongoing LUEU operational route)
        allocs = [a for a in raw_allocs if a.get('is_auto_morning') or str(a['route_id']) in valid_route_map]

        cards = []
        allocated_sum = sum(float(a['qty']) for a in allocs)
        remaining_qty = max(0.0, total_qty - allocated_sum) if total_qty > 0 else (0.0 if allocs else 0.0)
        is_split = bool(len(allocs) > 1 or (allocs and remaining_qty > 0.01))

        def _make_card(qty_val, route_id, route_name, prio, card_berth_id=None, card_berth_name=None, alloc_id=None, is_auto_m=False):
            ctype, ccat, un_map, _ = _calc_tph_map(t, qty_val, route_id, None)
            elig_berths = _eligible_berths_for_route(berths, route_name, ctype, ccat, by_pair) if route_id else []
            elig_ids = {b['id'] for b in elig_berths}

            # Resolve berth only if eligible for this route
            resolved_bid = card_berth_id if card_berth_id in elig_ids else None
            if resolved_bid is None and t.get('berth_id') in elig_ids and card_berth_id is None and len(allocs) == 1:
                resolved_bid = t.get('berth_id')
            resolved_bname = next((b['berth_name'] for b in elig_berths if b['id'] == resolved_bid), '')

            if route_id and resolved_bname:
                _ct, _cc, tph_by_route, active_norm = _calc_tph_map(t, qty_val, route_id, resolved_bname)
            else:
                tph_by_route = un_map
                active_norm = tph_by_route.get(str(route_id)) if route_id else None

            is_next_tide = (t.get('bucket') != 'arrived')
            if is_next_tide:
                gate = _effective_tide_arrival(t.get('eta'), now_dt, high_dts)
                eff_dt = gate['effective_eta']
                min_start_h = gate['min_start_h']
                can_plan_today = gate['can_plan_today']
                tide_note = gate['tide_note']
                eff_str = (eff_dt.strftime('%d-%m %I:%M %p').lstrip('0').replace(' 0', ' ')
                           if eff_dt and eff_dt.date() != now_dt.date()
                           else (eff_dt.strftime('%I:%M %p').lstrip('0') if eff_dt else None))
            else:
                min_start_h = 0.0
                can_plan_today = True
                tide_note = 'At port (Ready 10:00 AM)'
                eff_str = None

            return {
                'id': t['id'],
                'kind': t['kind'],
                'name': t['name'],
                'trip_label': t.get('trip_label') or '',
                'cargo': t.get('cargo') or '',
                'qty': round(qty_val, 1) if qty_val else 0,
                'total_qty': round(total_qty, 1) if total_qty else 0,
                'bl_qty': round(float(t['bl_qty']), 1) if t.get('bl_qty') is not None else 0,
                'discharged_qty': round(float(t.get('discharged_qty') or 0), 1),
                'last_discharge_qty': t.get('last_discharge_qty'),
                'last_discharge_at': t.get('last_discharge_at') or '',
                'morning_commenced': is_morning_commenced,
                'is_ongoing': bool(cdt is not None),
                'commenced_clock': ('6:00 AM (Cont.)' if (is_morning_commenced and cdt < morning_start) else (t.get('commenced_clock') or '')),
                'commenced_at': t.get('commenced_at') or '',
                'morning_start_h': morning_start_h,
                'is_auto_morning': bool(is_auto_m),
                'remaining_qty': round(remaining_qty, 1),
                'is_split': is_split,
                'uom': t.get('uom') or 'MT',
                'via': t.get('via') or '',
                'jaigarh': bool(t.get('jaigarh')),
                'bucket': t.get('bucket') or 'unknown',
                'is_next_tide': is_next_tide,
                'min_start_h': min_start_h,
                'can_plan_today': can_plan_today,
                'effective_eta_str': eff_str,
                'tide_note': tide_note,
                'berth_id': resolved_bid,
                'berth': resolved_bname,
                'eligible_berths': elig_berths,
                'route_id': route_id,
                'route': route_name or '',
                'alloc_id': alloc_id,
                'priority': prio if prio is not None else t.get('priority'),
                'arrived_at': t['arrived_at'].strftime('%d-%m %H:%M') if t.get('arrived_at') else None,
                'eta': t['eta'].strftime('%d-%m %H:%M') if t.get('eta') else None,
                'last_stage': t.get('last_stage') or '',
                'last_at': t['last_at'].strftime('%d-%m %H:%M') if t.get('last_at') else None,
                'overdue': bool(t.get('overdue')),
                'missed_tide': bool(t.get('missed_tide')),
                'fifo_rank': fifo_rank,
                'sort_epoch': eta_or_arr.timestamp() if eta_or_arr else t['sort_at'].timestamp(),
                'tph': active_norm['tph'] if active_norm else None,
                'time_required_h': active_norm['hours'] if active_norm else None,
                'tph_exact': active_norm['exact'] if active_norm else False,
                'tph_by_route': tph_by_route,
            }

        for idx_a, a in enumerate(allocs, start=1):
            cards.append(_make_card(
                float(a['qty']), a['route_id'], a['route_name'], a.get('priority'),
                a.get('berth_id'), a.get('berth_name'), a.get('id') or idx_a,
                bool(a.get('is_auto_morning')),
            ))

        if not allocs or (total_qty > 0 and remaining_qty > 0.01):
            unassigned_qty = remaining_qty if allocs else total_qty
            cards.append(_make_card(unassigned_qty, None, '', None))

        return cards

    arrived_src = sorted(
        [t for t in base['rows'] if t['bucket'] == 'arrived'],
        key=lambda x: (x.get('arrived_at') or x['sort_at'], x['name'].upper()),
    )
    arrived = []
    for idx, t in enumerate(arrived_src, start=1):
        arrived.extend(_build_cards(t, idx))

    inbound_src = sorted(
        [t for t in base['rows'] if t['bucket'] == 'inbound'],
        key=lambda x: (x.get('eta') or datetime.max, x['sort_at'], x['name'].upper()),
    ) + sorted(
        list(base['unknown']),
        key=lambda x: (x['sort_at'], x['name'].upper()),
    )
    next_tide = []
    for idx, t in enumerate(inbound_src, start=1):
        next_tide.extend(_build_cards(t, idx))

    morning_running.sort(key=lambda x: (x.pop('_sort_cdt', 0), x['name'].upper()))

    ops_date = now_dt.date() if now_dt.hour >= 6 else (now_dt - timedelta(days=1)).date()
    lueu_by_route = _route_lueu_totals(ops_date)
    route_lueu_qty = {
        str(r['id']): round(float(lueu_by_route.get((r['route_name'] or '').strip().upper(), 0.0)), 1)
        for r in routes
    }

    return {
        'now': base['now'].strftime('%d-%m-%Y %H:%M'),
        'counts': base['counts'],
        'berths': base['berths'],
        'routes': routes,
        'route_lueu_qty': route_lueu_qty,
        'priorities': base['priorities'],
        'arrived': arrived,
        'next_tide': next_tide,
        'morning_running': morning_running,
        'delays': _route_delays(),
        'shifting_gaps': get_shifting_map(),
        'port_tides': {
            'date_label': port_tides['date_label'],
            'is_today': port_tides['is_today'],
            'entries': port_tides['entries'],
        },
        'plan_window': {'morning_start_hour': 6, 'start_hour': 10, 'end_hour': 30, 'label': '6:00 AM \u2013 6:00 AM'},
        'freeze_state': freeze_state,
    }


# ----------------------------------------------------------------------------
def _busy_stamp():
    """Where the data actually ends — so the selfcheck has live rows to assert
    on even against a restored dump whose data stopped months ago. The 95th
    percentile, not the max: a handful of mistyped future dates would otherwise
    park 'now' in a gap where every real trip is already stale."""
    barges, mbcs = _fetch()
    stamps = [_dt(r.get(c)) for r in barges for c, _l in BARGE_STAGES]
    stamps += [_dt(r.get(c)) for r in mbcs for c, _l in MBC_STAGES]
    epochs = sorted(s.timestamp() for s in stamps if s)
    if not epochs:
        return datetime.now()
    return datetime.fromtimestamp(epochs[int(len(epochs) * 0.95)])


def _check_pure():
    """No-DB checks: clash flagging and bar geometry."""
    start = datetime(2026, 1, 1, OPS_HOUR)
    a = {'berth_id': 1, 'eta': start, 'name': 'A'}
    b = {'berth_id': 1, 'eta': start + timedelta(hours=BERTH_GAP_H - 1), 'name': 'B'}
    c = {'berth_id': 1, 'eta': start + timedelta(hours=BERTH_GAP_H * 3), 'name': 'C'}
    _flag_berth_clashes([a, b, c])
    assert a.get('berth_clash') and b.get('berth_clash') and not c.get('berth_clash')

    now, end = start + timedelta(hours=24), start + timedelta(hours=72)
    t = {'via': 'JSW JAIGAD', 'first_at': start + timedelta(hours=20), 'depart_at': start + timedelta(hours=22),
         'eta': start + timedelta(hours=30), 'eta_p10': start + timedelta(hours=28),
         'eta_p90': start + timedelta(hours=33)}
    segs, marker = _bars(t, now, start, end)
    assert [s['cls'] for s in segs] == ['load', 'sail', 'band']
    assert all(0 <= s['left'] and s['left'] + s['width'] <= 100.01 for s in segs)
    assert abs(segs[0]['left'] + segs[0]['width'] - segs[1]['left']) < 0.01, 'sailing must start where loading ends'
    assert marker == round(30 / 72 * 100, 2)
    late = dict(t, eta=start + timedelta(hours=23))
    assert 'late' in [s['cls'] for s in _bars(late, now, start, end)[0]]


def _demo(now=None):
    """Self-check: run against the live DB and assert the board holds together."""
    _check_pure()
    b = board(now=now)
    if not b['rows'] and now is None:
        # Every trip is older than STALE_DAYS: rewind to where the data ends.
        return _demo(now=_busy_stamp())
    names = [(t['kind'], t['name'].upper()) for t in b['rows'] + b['unknown']]
    assert len(names) == len(set(names)), 'a vessel appears on the board twice'
    keys = [t.get('arrived_at') or t['eta'] for t in b['rows']]
    arrived = [t for t in b['rows'] if t['bucket'] == 'arrived']
    assert keys[:len(arrived)] == sorted(keys[:len(arrived)]) and keys[len(arrived):] == sorted(keys[len(arrived):]), 'cascade out of order'
    for t in b['rows']:
        for s in t['bars']:
            assert 0 <= s['left'] <= 100 and s['width'] > 0 and s['left'] + s['width'] <= 100.01
        if t['bucket'] == 'inbound' and t.get('eta_p10'):
            assert t['eta_p10'] <= t['eta'] <= t['eta_p90'], 'band inverted for %s' % t['name']
    assert 0 <= b['now_pct'] <= 100 and b['ticks']
    print('RP03 selfcheck OK @ %s — %s, %d no-ETA, %d berths, %d routes'
          % (b['now'].strftime('%Y-%m-%d %H:%M'), b['counts'], len(b['unknown']),
             len(b['berths']), len(b['routes'])))


if __name__ == '__main__':
    _demo()
