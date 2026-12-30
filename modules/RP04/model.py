"""RP04 — Jaigarh Sail Planner: when should each MBC at Jaigarh sail to make the next Gull Island tide.

Source: rp04_jaigarh_voyage, a snapshot of iPortman voyage registrations bound for Dharamtar, pushed
every minute by tools/jaigarh_mbc_feed/watch.py. While an MBC is at Jaigarh iPortman only knows its
registration (ETA, tentative berth, Coal / Iron Ore, planned tonnes) and its ATA: the tally and the
stockyard log are entered hours after it sails. So the ready time is

    arrival (or ETA) + median stay at Jaigarh for this MBC + cargo,

held back behind the MBC ahead of it at the same berth by one berth cycle. The medians come from the
same table's sailed voyages, falling back MBC + cargo -> cargo -> MBC -> all MBCs below MIN_TRIPS.

Gull Island entry needs a tide of TIDE_MIN_M or more (the operations rule). The tide is RP03's
harmonic fit of TM01 tide_master. Passage Jaigarh cast-off -> Gull Island arrival is MBC01's own
history. Sail window for a tide = [opens, closes] - median passage. The slow (p90) passage is shown,
not planned on: at 21.6 h against a 14.3 h median it is longer than a 3 m window (about 5.5 h), so
planning on it leaves no window at all.
"""
import json
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import mean, median, quantiles

from database import get_db, get_cursor

TIDE_MIN_M = 3.0      # Gull Island entry: high tide of 3 m or more
MIN_TRIPS = 5         # fewer sailed trips than this -> use the next, wider group
HORIZON_H = 96        # tide windows computed this far ahead
FRESH_MIN = 10        # an open voyage absent from the last 10 min of snapshots was dropped at Jaigarh
NEAR_MISS_H = 3       # flag the previous tide when the MBC misses it by less than this
STALE_MIN = 5         # warn when the watcher has been silent longer than this
MAX_ROWS = 5000
# ponytail: p50 / p90 hours from 229 MBC01 Jaigarh trips (local copy, to May 2026). Only used until
# production MBC01 has MIN_TRIPS usable trips of its own.
PASSAGE_FALLBACK = (14.4, 16.5)


def _dt(val):
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val).strip()[:19])
    except ValueError:
        return None


def _num(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _name(val):
    return ' '.join(str(val or '').split())  # "MV  JSW MANDANGAD" -> "MV JSW MANDANGAD"


def _hours(a, b):
    return (b - a).total_seconds() / 3600


# ---------------------------------------------------------------- feed in
def receive(rows):
    """Upsert the watcher's rows by DOC_NO. Returns (count, error)."""
    if not isinstance(rows, list):
        return 0, 'Body must be a JSON list of voyages'
    if len(rows) > MAX_ROWS:
        return 0, f'Too many rows ({len(rows)} > {MAX_ROWS})'
    clean = {}
    for r in rows:
        if not isinstance(r, dict) or not str(r.get('DOC_NO') or '').strip():
            return 0, 'Every row must be a JSON object with DOC_NO'
        clean[str(r['DOC_NO']).strip()[:100]] = json.dumps(r, default=str)
    if not clean:
        return 0, None
    conn = get_db()
    try:
        cur = conn.cursor()
        for doc, data in clean.items():
            cur.execute('''INSERT INTO rp04_jaigarh_voyage (doc_no, row_data, received_at)
                           VALUES (%s, %s::jsonb, NOW())
                           ON CONFLICT (doc_no) DO UPDATE
                           SET row_data = EXCLUDED.row_data, received_at = NOW()''', [doc, data])
        conn.commit()
    finally:
        conn.close()
    return len(clean), None


# ---------------------------------------------------------------- pure logic (selfcheck below)
def stay_table(trips):
    """[(vessel, cargo, stay_h)] -> {(vessel, cargo) | ('', cargo) | (vessel, '') | ('', ''): [h]}"""
    table = defaultdict(list)
    for vessel, cargo, h in trips:
        for key in ((vessel, cargo), ('', cargo), (vessel, ''), ('', '')):
            table[key].append(h)
    return table


def stay_for(table, vessel, cargo):
    """(median hours, trips, basis) from the narrowest group with MIN_TRIPS sailed trips."""
    for key, basis in (((vessel, cargo), 'MBC + cargo'), (('', cargo), 'cargo'),
                       ((vessel, ''), 'MBC'), (('', ''), 'all MBCs')):
        xs = table.get(key, [])
        if len(xs) >= MIN_TRIPS or (key == ('', '') and xs):
            return median(xs), len(xs), basis
    return None, 0, 'no history'


def berth_cycle(sailed):
    """Median hours between two departures from one berth when the second MBC was already waiting
    (arrived before the first sailed): how long a queued MBC waits per MBC ahead of it."""
    by_berth = defaultdict(list)
    for v in sailed:
        if v['berth'] != '—':
            by_berth[v['berth']].append(v)
    gaps = []
    for vs in by_berth.values():
        vs.sort(key=lambda v: v['atd'])
        for prev, nxt in zip(vs, vs[1:]):
            if nxt['ata'] < prev['atd']:
                h = _hours(prev['atd'], nxt['atd'])
                if 0.5 <= h <= 48:
                    gaps.append(h)
    return (median(gaps), len(gaps)) if len(gaps) >= MIN_TRIPS else (None, len(gaps))


def ready_times(open_voyages, table, cycle, now):
    """Sets v['ready'], v['overdue'], v['basis'] in place. Per berth, in arrival order: own stay, but
    never earlier than the MBC ahead's ready time + one berth cycle, and never in the past."""
    by_berth = defaultdict(list)
    for v in open_voyages:
        by_berth[v['berth']].append(v)
    for berth, vs in by_berth.items():
        prev = None
        for v in sorted(vs, key=lambda v: v['ata'] or v['eta']):
            h, n, basis = stay_for(table, v['vessel'], v['cargo'])
            v['ready'], v['overdue'], v['basis'] = None, False, basis
            if h is None:
                continue
            ready = (v['ata'] or v['eta']) + timedelta(hours=h)
            v['basis'] = f'median stay {h:.1f} h ({basis}, {n} trips)'
            if prev and cycle and berth != '—' and prev + timedelta(hours=cycle) > ready:
                ready = prev + timedelta(hours=cycle)
                v['basis'] += f'; queued behind the MBC ahead at this berth (+{cycle:.1f} h cycle)'
            v['overdue'] = ready < now
            v['ready'] = max(ready, now)
            prev = v['ready']


def windows(times, heights, min_m=TIDE_MIN_M):
    """Runs of consecutive grid points at or above min_m -> [{start, end, hw, hw_m}]."""
    out, cur = [], None
    for t, h in zip(times, heights):
        if h >= min_m:
            if cur is None:
                cur = {'start': t, 'end': t, 'hw': t, 'hw_m': h}
            cur['end'] = t
            if h > cur['hw_m']:
                cur['hw'], cur['hw_m'] = t, h
        elif cur:
            out.append(cur)
            cur = None
    if cur:
        out.append(cur)
    return out


def sail_plan(ready, wins, p50, now):
    """First tide the MBC can still make from its ready time, or None. Both ends are timed with the
    typical (median) passage: sailing before sail_from means anchoring at Gull Island to wait for the
    tide, sailing after sail_by means arriving after it drops below TIDE_MIN_M. 'missed' is the tide
    just before, when the MBC misses it by under NEAR_MISS_H: the case worth chasing at Jaigarh."""
    prev = None
    for w in wins:
        sail_by = w['end'] - timedelta(hours=p50)
        if sail_by < now:
            continue            # already gone for everyone
        if sail_by < ready:
            prev = (w, sail_by)  # open to others, but this MBC will not be ready
            continue
        sail_from = max(ready, w['start'] - timedelta(hours=p50))
        by = _hours(prev[1], ready) if prev else None
        return {'tide': w, 'sail_from': sail_from, 'sail_by': sail_by,
                'missed': {'tide': prev[0], 'by_h': by} if prev and by < NEAR_MISS_H else None,
                'tight': sail_by - ready < timedelta(hours=1), 'now': sail_from <= now}
    return None


# ---------------------------------------------------------------- board
def _voyage(r):
    d = r['row_data']
    drafts = [x for x in (_num(d.get('DEPRTR_DRAFT_FORE')), _num(d.get('DEPRTR_DRAFT_AFT'))) if x]
    return {'doc': r['doc_no'], 'vessel': _name(d.get('VSL_NAME')),
            'cargo': _name(d.get('CARGO')) or '—', 'grade': _name(d.get('GRADE')),
            'qty': _num(d.get('PLANNED_QTY')), 'berth': _name(d.get('TENTIVE_BRTH_NAME')) or '—',
            'eta': _dt(d.get('ETA')), 'ata': _dt(d.get('ATA')), 'atd': _dt(d.get('ATD')),
            'arr_draft': _num(d.get('ARVL_DRAFT_AFT')), 'dep_draft': max(drafts) if drafts else None,
            'received': r['received_at']}


def _passage(rows):
    hs = []
    for a, b in rows:
        a, b = _dt(a), _dt(b)
        if a and b and 2 <= _hours(a, b) <= 72:
            hs.append(_hours(a, b))
    if len(hs) < MIN_TRIPS:
        return PASSAGE_FALLBACK[0], PASSAGE_FALLBACK[1], 0
    return median(hs), quantiles(hs, n=10)[-1], len(hs)


def _tide_windows(tide_rows, now):
    """(windows, last tide_master time, error). RP03's fit gives a height for any minute."""
    import numpy as np
    import pandas as pd
    from modules.RP03.eta_features import EPOCH, _height_basis, fit_tide  # ponytail: RP03's private basis
    try:
        coef, _ = fit_tide(tide_rows)
    except ValueError as e:
        return [], None, f'Tide master unusable: {e}'
    start = (pd.Timestamp(now) - EPOCH) / pd.Timedelta(hours=1)
    grid = start + np.arange(HORIZON_H * 60) / 60
    heights = _height_basis(grid) @ coef
    times = [now + timedelta(minutes=i) for i in range(len(grid))]
    last = max(filter(None, (_dt(r['tide_datetime']) for r in tide_rows)), default=None)
    return windows(times, heights), last, None


def _load():
    conn = get_db()
    try:
        cur = get_cursor(conn)
        cur.execute('SELECT doc_no, row_data, received_at FROM rp04_jaigarh_voyage')
        voyages = cur.fetchall()
        cur.execute('SELECT tide_datetime, tide_meters FROM tide_master')
        tides = cur.fetchall()
        cur.execute('''
            SELECT lp.cast_off_load_port, dp.arrival_gull_island
            FROM mbc_header m
            JOIN LATERAL (SELECT * FROM mbc_load_port_lines x WHERE x.mbc_id = m.id ORDER BY x.id LIMIT 1) lp ON TRUE
            JOIN LATERAL (SELECT * FROM mbc_discharge_port_lines x WHERE x.mbc_id = m.id ORDER BY x.id LIMIT 1) dp ON TRUE
            WHERE m.load_port ILIKE '%JAIG%'
        ''')
        passage = [(r['cast_off_load_port'], r['arrival_gull_island']) for r in cur.fetchall()]
    finally:
        conn.close()
    return voyages, tides, passage


def board(now=None):
    now = now or datetime.now()
    rows, tides, passage_rows = _load()
    vs = [_voyage(r) for r in rows]
    last = max((v['received'] for v in vs), default=None)

    sailed = [v for v in vs if v['ata'] and v['atd'] and 0.5 <= _hours(v['ata'], v['atd']) <= 120
              and v['atd'] >= now - timedelta(days=180)]
    table = stay_table([(v['vessel'], v['cargo'], _hours(v['ata'], v['atd'])) for v in sailed])
    cycle, cycle_n = berth_cycle(sailed)
    drafts = defaultdict(list)
    for v in sailed:
        if v['dep_draft']:
            drafts[v['vessel']].append(v['dep_draft'])

    open_ = [v for v in vs if not v['atd'] and (v['ata'] or v['eta'])
             and v['received'] >= last - timedelta(minutes=FRESH_MIN)]
    ready_times(open_, table, cycle, now)
    p50, p90, passage_n = _passage(passage_rows)
    wins, tide_end, tide_error = _tide_windows(tides, now)
    for w in wins:
        w['sail_from'], w['sail_by'] = w['start'] - timedelta(hours=p50), w['end'] - timedelta(hours=p50)
    for v in open_:
        v['usual_draft'] = median(drafts[v['vessel']]) if drafts[v['vessel']] else None
        v['plan'] = sail_plan(v['ready'], wins, p50, now) if v['ready'] else None

    by_grade = defaultdict(list)
    for v in sailed:
        by_grade[(v['vessel'], v['grade'] or v['cargo'])].append(_hours(v['ata'], v['atd']))
    averages = sorted(({'vessel': k[0], 'grade': k[1], 'n': len(h), 'avg': mean(h), 'median': median(h),
                        'min': min(h), 'max': max(h)} for k, h in by_grade.items()),
                      key=lambda a: (a['vessel'], -a['n']))

    at = sorted((v for v in open_ if v['ata']), key=lambda v: v['ready'] or datetime.max)
    expected = sorted((v for v in open_ if not v['ata']), key=lambda v: v['eta'])
    silent = (now - last).total_seconds() / 60 if last else None
    return {'now': now, 'at': at, 'expected': expected, 'averages': averages, 'sailed_n': len(sailed),
            'tides': [w for w in wins if w['end'] >= now][:8], 'tide_end': tide_end, 'tide_error': tide_error,
            'tide_min_m': TIDE_MIN_M, 'horizon_h': HORIZON_H, 'passage': (p50, p90, passage_n), 'cycle': (cycle, cycle_n),
            'last': last, 'silent_min': silent, 'stale': silent is None or silent > STALE_MIN,
            'missing': sum(1 for v in at + expected if v['plan'] and v['plan']['missed'])}


if __name__ == '__main__':
    t = datetime(2026, 12, 30, 12, 0)
    h = timedelta(hours=1)
    # windows: two runs >= 3 m, peak picked
    w = windows([t + i * h for i in range(8)], [2, 3, 3.5, 3, 2, 3.2, 3.1, 1])
    assert [(x['start'], x['end'], x['hw_m']) for x in w] == [(t + h, t + 3 * h, 3.5), (t + 5 * h, t + 6 * h, 3.2)]
    # sail plan: window 30-34 h out, passage 14 h -> sail between +16 and +20
    tide = [{'start': t + 30 * h, 'end': t + 34 * h, 'hw': t + 32 * h, 'hw_m': 4.2}]
    p = sail_plan(t + 2 * h, tide, 14, t)
    assert (p['sail_from'], p['sail_by'], p['missed'], p['tight']) == (t + 16 * h, t + 20 * h, None, False)
    assert sail_plan(t + 19.5 * h, tide, 14, t)['tight']                  # under 1 h of slack
    assert sail_plan(t + 21 * h, tide, 14, t) is None                     # ready after the last sail time
    two = tide + [{'start': t + 42 * h, 'end': t + 46 * h, 'hw': t + 44 * h, 'hw_m': 4.0}]
    m = sail_plan(t + 21 * h, two, 14, t)                                 # misses the first by 1 h, makes the next
    assert m['tide'] is two[1] and m['missed']['tide'] is two[0] and m['missed']['by_h'] == 1
    assert m['sail_from'] < m['sail_by']
    assert sail_plan(t + 24 * h, two, 14, t)['missed'] is None            # missed by 4 h: not a near miss
    # stay fallback: 2 trips for the pair -> cargo group (6 trips)
    table = stay_table([('A', 'Coal', 10)] * 2 + [('B', 'Coal', 12)] * 4)
    assert stay_for(table, 'A', 'Coal') == (12, 6, 'cargo')
    # berth queue: B arrives with A still there -> held to A's ready + cycle
    a = {'vessel': 'A', 'cargo': 'Coal', 'berth': 'BL1', 'ata': t, 'eta': None}
    b = {'vessel': 'A', 'cargo': 'Coal', 'berth': 'BL1', 'ata': t + h, 'eta': None}
    ready_times([b, a], table, 8, t)
    assert a['ready'] == t + 12 * h and b['ready'] == t + 20 * h, (a['ready'], b['ready'])
    print('RP04 selfcheck OK')
