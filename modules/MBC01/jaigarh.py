"""MBC loadings pushed from the Jaigarh port system (see tools/jaigarh_mbc_feed/).

receive()   - the Jaigarh-side client POSTs its query rows; staged in mbc_jaigarh_feed
pending()   - voyages not yet imported/dismissed, grouped by VCN, with suggested PORTMAN names
import_vcn()- one click: MBC01 header + load-port line + one customer line per cargo, in one transaction
dismiss()   - hide a voyage that is not ours (or was already entered by hand)

Jaigarh names differ from our masters ("MV VASAVADATTA" vs "MBC VASAVDATTA", "MOATIZE LOW VOL HARD
COKING COAL" vs "Moatize Coal"), so every name the user confirms on import is remembered in
mbc_jaigarh_name_map and suggested next time.
"""
import difflib
import json
import re
from datetime import datetime, timedelta

from database import get_db, get_cursor
from . import model

LOAD_PORT = 'JSW JAIGAD'
MAX_ROWS = 5000


def _norm(name):
    """'MV JSW DEVGAD' / 'MBC KUMAR' / 'M.V. Kumar' -> comparable key."""
    s = re.sub(r'[^A-Z0-9 ]', ' ', (name or '').upper())
    s = ' '.join(s.split())
    return re.sub(r'^(M V|MV|MBC)\s+', '', s)


def _suggest(kind, source, choices, name_map, cutoff):
    """Remembered mapping first, then same name after normalising, then the closest spelling."""
    if not source:
        return ''
    if (kind, source) in name_map and name_map[(kind, source)] in choices:
        return name_map[(kind, source)]
    by_key = {_norm(c): c for c in choices}
    key = _norm(source)
    if key in by_key:
        return by_key[key]
    # ponytail: difflib spelling match; the user confirms it on import and it is remembered
    hit = difflib.get_close_matches(key, list(by_key), n=1, cutoff=cutoff)
    return by_key[hit[0]] if hit else ''


def _ts(v):
    """'2026-12-11 06:35:00.000' -> '2026-12-11T06:35' (the format MBC01 stores), else None."""
    m = re.match(r'^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})', str(v or ''))
    return f'{m.group(1)}T{m.group(2)}' if m else None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _masters(cur):
    cur.execute('SELECT mbc_name FROM mbc_master')
    mbcs = [r['mbc_name'] for r in cur.fetchall() if r['mbc_name']]
    cur.execute('SELECT name FROM vessel_customers')
    customers = [r['name'] for r in cur.fetchall() if r['name']]
    cur.execute('SELECT cargo_name, MAX(cargo_type) AS cargo_type FROM vessel_cargo GROUP BY cargo_name')
    cargo_types = {r['cargo_name']: r['cargo_type'] for r in cur.fetchall() if r['cargo_name']}
    cur.execute('SELECT kind, source, target FROM mbc_jaigarh_name_map')
    name_map = {(r['kind'], r['source']): r['target'] for r in cur.fetchall()}
    return mbcs, customers, cargo_types, name_map


# ----------------------------------------------------------------------------
def receive(rows):
    """Upsert pushed rows. Rows of an already imported voyage are left as imported.
    Returns (count, error)."""
    if not isinstance(rows, list) or not rows:
        return 0, 'Body must be a non-empty JSON list of rows'
    if len(rows) > MAX_ROWS:
        return 0, f'Too many rows ({len(rows)} > {MAX_ROWS})'
    clean = []
    for r in rows:
        if not isinstance(r, dict):
            return 0, 'Every row must be a JSON object'
        vcn, cargo = str(r.get('VCN_NUM') or '').strip(), str(r.get('CRGO_NAME') or '').strip()
        if not vcn or not cargo:
            return 0, 'Every row needs VCN_NUM and CRGO_NAME'
        clean.append((vcn[:100], cargo[:300], json.dumps(r, default=str)))
    conn = get_db()
    cur = get_cursor(conn)
    try:
        for vcn, cargo, data in clean:
            cur.execute('''INSERT INTO mbc_jaigarh_feed (vcn_num, cargo, row_data, received_at)
                           VALUES (%s, %s, %s::jsonb, NOW())
                           ON CONFLICT (vcn_num, cargo) DO UPDATE
                           SET row_data = EXCLUDED.row_data, received_at = NOW()
                           WHERE mbc_jaigarh_feed.mbc_id IS NULL''', [vcn, cargo, data])
        conn.commit()
    finally:
        conn.close()
    return len(clean), None


def pending():
    conn = get_db()
    cur = get_cursor(conn)
    try:
        mbcs, customers, cargo_types, name_map = _masters(cur)
        cur.execute('''SELECT vcn_num, cargo, row_data, received_at FROM mbc_jaigarh_feed
                       WHERE mbc_id IS NULL AND dismissed_at IS NULL
                       ORDER BY vcn_num, cargo''')
        groups = {}
        for r in cur.fetchall():
            groups.setdefault(r['vcn_num'], []).append(r)

        out = []
        for vcn, rs in groups.items():
            d = rs[0]['row_data']
            mbc = _suggest('mbc', d.get('VSL_NAME'), mbcs, name_map, 0.8)
            when = _ts(d.get('ATD')) or _ts(d.get('LastLoad')) or _ts(d.get('ATA'))
            dupes = []
            if mbc and when:   # an MBC entered by hand for the same voyage
                day = datetime.strptime(when[:10], '%Y-%m-%d')
                cur.execute('''SELECT doc_num FROM mbc_header WHERE mbc_name = %s
                               AND doc_date BETWEEN %s AND %s ORDER BY id DESC''',
                            [mbc, (day - timedelta(days=2)).strftime('%Y-%m-%d'),
                             (day + timedelta(days=3)).strftime('%Y-%m-%d')])
                dupes = [x['doc_num'] for x in cur.fetchall()]
            cargos = [{
                'source': r['cargo'],
                'qty': _num(r['row_data'].get('LoadedMT')),
                'suggest': _suggest('cargo', r['cargo'], list(cargo_types), name_map, 0.75),
            } for r in rs]
            out.append({
                'vcn_num': vcn,
                'vessel': d.get('VSL_NAME'),
                'customer_src': d.get('Customer'),
                'eta': _ts(d.get('ETA')), 'ata': _ts(d.get('ATA')), 'atd': _ts(d.get('ATD')),
                'first_load': _ts(d.get('FirstLoad')), 'last_load': _ts(d.get('LastLoad')),
                'berth': d.get('TENTIVE_BRTH_NAME'), 'agent': d.get('SHPNG_AGT_NAME'),
                'tally_qty': _num(d.get('TallyLoadedQty')),
                'completed': (d.get('VSL_OPR_CMPLTD_FLG') or '').upper() == 'Y',
                'total_qty': sum(c['qty'] for c in cargos),
                'cargos': cargos,
                'suggest_mbc': mbc,
                'suggest_customer': _suggest('customer', d.get('Customer'), customers, name_map, 0.6),
                'possible_duplicates': dupes,
                'received_at': max(r['received_at'] for r in rs).strftime('%d-%m-%Y %H:%M'),
            })
        out.sort(key=lambda v: v['atd'] or v['last_load'] or '', reverse=True)
        return {'voyages': out, 'mbcs': sorted(mbcs), 'customers': sorted(customers),
                'cargos': sorted(cargo_types)}
    finally:
        conn.close()


def import_vcn(vcn, mbc_name, customer, cargo_map, username, user_id=None):
    """Create one Draft MBC from a staged voyage. Returns (result, error)."""
    conn = get_db()
    cur = get_cursor(conn)
    try:
        # Lock the voyage so a double click cannot create two MBCs.
        cur.execute('''SELECT cargo, row_data FROM mbc_jaigarh_feed
                       WHERE vcn_num = %s AND mbc_id IS NULL AND dismissed_at IS NULL
                       ORDER BY cargo FOR UPDATE''', [vcn])
        rows = cur.fetchall()
        if not rows:
            return None, f'Voyage {vcn} is not waiting for import (already imported or dismissed).'
        mbcs, customers, cargo_types, _ = _masters(cur)
        if mbc_name not in mbcs:
            return None, f'MBC name "{mbc_name}" is not in the MBC master.'
        if customer not in customers:
            return None, f'Customer "{customer}" is not in the customer master.'
        lines = []
        for r in rows:
            target = (cargo_map or {}).get(r['cargo'])
            if target not in cargo_types:
                return None, f'Pick a PORTMAN cargo for "{r["cargo"]}".'
            lines.append((r['cargo'], target, _num(r['row_data'].get('LoadedMT'))))
        d = rows[0]['row_data']

        cur.execute('SELECT name FROM mbc_doc_series WHERE is_default = TRUE LIMIT 1')
        ds = cur.fetchone()
        cur.execute('SELECT name FROM quantity_uom WHERE is_default = TRUE LIMIT 1')
        uom = cur.fetchone()
        main = max(lines, key=lambda x: x[2])          # header shows the biggest cargo
        today = datetime.now().strftime('%Y-%m-%d')
        doc_series = ds['name'] if ds else ''
        doc_num = model.get_next_doc_num(doc_series)
        cur.execute('''INSERT INTO mbc_header
                       (doc_num, doc_series, doc_date, mbc_name, operation_type, cargo_type, cargo_name,
                        bl_quantity, quantity_uom, doc_status, created_by, created_date, load_port)
                       VALUES (%s, %s, %s, %s, 'Import', %s, %s, %s, %s, 'Draft', %s, %s, %s) RETURNING id''',
                    [doc_num, doc_series, today, mbc_name, cargo_types[main[1]], main[1],
                     sum(x[2] for x in lines), uom['name'] if uom else None, username, today, LOAD_PORT])
        mbc_id = cur.fetchone()['id']
        model.ensure_mbct(cur, mbc_id, {'user_id': user_id, 'username': username})
        # ponytail: Jaigarh's stockyard log times are not berth loading times (they fall after ATD),
        # so loading commenced/completed and alongside stay for the user to fill.
        cur.execute('''INSERT INTO mbc_load_port_lines (mbc_id, eta, arrived_load_port, cast_off_load_port)
                       VALUES (%s, %s, %s, %s)''',
                    [mbc_id, _ts(d.get('ETA')), _ts(d.get('ATA')), _ts(d.get('ATD'))])
        for src, target, qty in lines:
            cur.execute('''INSERT INTO mbc_customer_details (mbc_id, customer_name, cargo_name, quantity)
                           VALUES (%s, %s, %s, %s)''', [mbc_id, customer, target, qty])
        remember = [('mbc', d.get('VSL_NAME'), mbc_name), ('customer', d.get('Customer'), customer)] + \
                   [('cargo', src, target) for src, target, _ in lines]
        for kind, source, target in remember:
            if source:
                cur.execute('''INSERT INTO mbc_jaigarh_name_map (kind, source, target) VALUES (%s, %s, %s)
                               ON CONFLICT (kind, source) DO UPDATE SET target = EXCLUDED.target''',
                            [kind, source, target])
        cur.execute('UPDATE mbc_jaigarh_feed SET mbc_id = %s WHERE vcn_num = %s AND mbc_id IS NULL',
                    [mbc_id, vcn])
        cur.execute("""INSERT INTO approval_log (module_code, record_id, action, comment, actioned_by)
                       VALUES ('MBC01', %s, 'Imported', %s, %s)""",
                    [mbc_id, f'Imported from Jaigarh voyage {vcn} ({d.get("VSL_NAME")})', username])
        conn.commit()
        return {'id': mbc_id, 'doc_num': doc_num}, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def dismiss(vcn, username):
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute('''UPDATE mbc_jaigarh_feed SET dismissed_by = %s, dismissed_at = NOW()
                       WHERE vcn_num = %s AND mbc_id IS NULL''', [username, vcn])
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()
