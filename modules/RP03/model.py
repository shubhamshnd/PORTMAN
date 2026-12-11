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
import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median, quantiles

from database import get_db, get_cursor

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


def save_plan(form, user, fields):
    """Upsert only `fields` of one trip's plan ('berth_id' for staff; 'route_id',
    'priority' for the customer), leaving the other side's choices alone. A plan
    with nothing left in it is deleted."""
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
        SELECT b.id, b.barge_name, b.trip_number, b.cargo_name, b.discharge_quantity,
               b.contractor_name, h.doc_num AS doc_num, h.vessel_name, h.operation_type,
               b.trip_start, b.along_side_vessel, b.commenced_loading,
               b.completed_loading, b.cast_off_mv, b.anchored_gull_island,
               b.aweigh_gull_island, b.amf_at_port,
               b.along_side_berth, b.commence_discharge_berth, b.completed_discharge_berth
        FROM ldud_barge_lines b
        JOIN ldud_header h ON h.id = b.ldud_id
        WHERE COALESCE(b.barge_name, '') <> ''
    ''')
    barges = cur.fetchall()
    cur.execute('''
        SELECT m.id, m.mbc_name, m.doc_num, m.cargo_name, m.bl_quantity,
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
        done = _dt(r[done_col])
        if arrival and done:
            continue                        # discharged and gone
        stamped = [(col, _dt(r.get(col))) for col, _l in stages if _dt(r.get(col))]
        last = stamped[-1] if stamped else None
        seen_at = arrival or (last[1] if last else None)
        if not seen_at or seen_at < now - timedelta(days=STALE_DAYS):
            continue                        # abandoned document, not a voyage
        trip = {
            'id':         r['id'],
            'kind':       spec['kind'],
            'name':       (r[spec['name']] or '').strip(),
            'doc':        r.get('doc_num') or '',
            'cargo':      (r.get('cargo_name') or '').strip(),
            'qty':        r.get(spec['qty']),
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


def board(now=None):
    """The Gantt cascade: every live barge / MBC, ordered by when it reaches (or
    reached) Dharamtar, over BEFORE_H hours back to AFTER_H ahead."""
    cached = now is None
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
