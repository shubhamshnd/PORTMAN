"""MBC loadings pushed from the Jaigarh port system (see tools/jaigarh_mbc_feed/).

receive()    - the Jaigarh-side client POSTs its query rows; staged in mbc_jaigarh_feed
pending()    - voyages not yet imported/dismissed, grouped by VCN, with suggested Portbird names
import_vcn() - MBC01 header + load-port line + one customer line per cargo, in one transaction;
               dry_run=True builds the very same document and rolls it back (the preview)
dismiss()    - hide a voyage that is not ours (or was already entered by hand)

Portbird is the source of truth for masters: MBC name, cargo and customer are always picked from
mbc_master / vessel_cargo / vessel_customers, never created from Jaigarh text. Times and quantities
come from Jaigarh as they are. Jaigarh names differ ("MV VASAVADATTA" vs "MBC VASAVDATTA",
"LAKE VERMONT PULVERIZED COAL INJECTION" vs "LV PCI Coal"), so the closest master entry is suggested
and every name the user confirms is remembered in mbc_jaigarh_name_map for next time.
"""
import difflib
import json
import math
import re
import zlib
from datetime import datetime, timedelta

from database import get_db, get_cursor
from . import model

LOAD_PORT = 'JSW JAIGAD'
MAX_ROWS = 5000


class _Preview(Exception):
    """Raised inside import_vcn on a dry run so the transaction rolls back."""


# ----------------------------------------------------------------------------
# Name matching
# ----------------------------------------------------------------------------
def _norm(name):
    """'MV JSW DEVGAD' / 'MBC KUMAR' / 'M.V. Kumar' -> comparable key."""
    s = re.sub(r'[^A-Z0-9 ]', ' ', (name or '').upper())
    s = ' '.join(s.split())
    return re.sub(r'^(M V|MV|MBC)\s+', '', s)


def _src_tokens(name):
    """Words plus initials of 2-3 word runs, so 'LAKE VERMONT PULVERIZED COAL INJECTION' also
    yields LV and PCI."""
    words = _norm(name).split()
    toks = set(words)
    for n in (2, 3):
        for i in range(len(words) - n + 1):
            toks.add(''.join(w[0] for w in words[i:i + n]))
    return toks


def _score(src_toks, src_key, cand_words, idf, cand_key):
    """0..1: share of the candidate's (rarity-weighted) words found in the source, or the plain
    spelling similarity when that is higher (VASAVADATTA / VASAVDATTA)."""
    total = sum(idf[w] for w in cand_words) or 1
    hit = sum(idf[w] for w in cand_words
              if w in src_toks or difflib.get_close_matches(w, src_toks, n=1, cutoff=0.85))
    return max(hit / total, difflib.SequenceMatcher(None, src_key, cand_key).ratio())


class _Matcher:
    """Closest master entry for a Jaigarh name. how = remembered | exact | close | guess | ''."""

    def __init__(self, kind, choices, name_map):
        self.kind, self.name_map = kind, name_map
        self.choices = sorted(set(choices))
        self.words = {c: set(_norm(c).split()) for c in self.choices}
        df = {}
        for ws in self.words.values():
            for w in ws:
                df[w] = df.get(w, 0) + 1
        n = len(self.choices)
        # common words (COAL, FINES, JSW) count for less than distinctive ones (MOATIZE, PCI)
        self.idf = {w: math.log((n + 1) / (k + 1)) + 1 for w, k in df.items()}

    def __call__(self, source):
        if not source:
            return {'value': '', 'how': ''}
        known = self.name_map.get((self.kind, source))
        if known in self.words:
            return {'value': known, 'how': 'remembered'}
        key, toks = _norm(source), _src_tokens(source)
        scored = sorted(((_score(toks, key, ws, self.idf, _norm(c)), c) for c, ws in self.words.items()),
                        reverse=True)
        if not scored:
            return {'value': '', 'how': ''}
        best, top = scored[0]
        if _norm(top) == key:
            return {'value': top, 'how': 'exact'}
        # ponytail: fixed cut-offs; tune them here if suggestions run too eager or too shy
        if best < 0.45 or (len(scored) > 1 and best - scored[1][0] < 0.05):
            return {'value': '', 'how': ''}          # nothing close, or a tie: let the user pick
        return {'value': top, 'how': 'close' if best >= 0.8 else 'guess'}


# ----------------------------------------------------------------------------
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
# mbc_load_port_lines column -> RP03 column, where they differ
RP03_COL = {'alongside_berth': 'lp_alongside_berth', 'loading_commenced': 'lp_loading_commenced',
            'loading_completed': 'lp_loading_completed'}


def load_port_times(d):
    """MBC01 load-port line from one Jaigarh row. Sources (checked on INJGD1/26-27/1793):
    ATA = anchored at Jaigarh; vessel tally BRTHNG_DT = all fast at berth, VSL_OPR_CMMNCMNT_DT /
    VCD = loading commenced / completed; ATD = last line cast off; departure drafts = loaded drafts.
    Jaigarh's ETA is the arrival AT Jaigarh, not MBC01's 'ETA at Gull Island', so eta stays blank.
    Jaigarh has no mid draft."""
    def draft(v):
        n = _num(v)
        return n if n > 0 else None
    return {'arrived_load_port': _ts(d.get('ATA')), 'alongside_berth': _ts(d.get('AlongsideBerth')),
            'loading_commenced': _ts(d.get('LoadingCommenced')),
            'loading_completed': _ts(d.get('LoadingCompleted')),
            'cast_off_load_port': _ts(d.get('ATD')),
            'fwd_draft': draft(d.get('DraftFwd')), 'aft_draft': draft(d.get('DraftAft'))}


def voyage_id(vcn):
    """Stable negative int for a not-yet-imported Jaigarh voyage, so RP03 can hold a plan
    (route / priority) for it in rp03_arrival_plan as ('MBC', voyage_id) until it becomes a
    real MBC01 document. Negative so it never collides with mbc_header ids."""
    return -(zlib.crc32(vcn.encode()) & 0x7fffffff) or -1


def rp03_rows():
    """(extra MBC rows, {mbc_id: jaigarh times}) for the RP03 board.

    Extra rows: voyages loading at / sailed from Jaigarh that are not in MBC01 yet, shaped like
    RP03's own MBC rows, so its ETA machinery predicts their Dharamtar arrival. Only vessels that
    match the MBC master: a ship that is not ours is not coming to DPPL.
    Times: for imported MBCs, Jaigarh's latest ATA / ATD fill load-port times MBC01 left blank."""
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute("SELECT to_regclass('public.mbc_jaigarh_feed') AS t")
        if not cur.fetchone()['t']:
            return [], {}
        mbcs, _, cargo_types, name_map = _masters(cur)
        cur.execute('''SELECT vcn_num, cargo, row_data, mbc_id FROM mbc_jaigarh_feed
                       WHERE dismissed_at IS NULL ORDER BY vcn_num, cargo''')
        feed = cur.fetchall()
    finally:
        conn.close()
    match_mbc = _Matcher('mbc', mbcs, name_map)
    groups, times = {}, {}
    for r in feed:
        d = r['row_data']
        if r['mbc_id']:
            times[r['mbc_id']] = {RP03_COL.get(k, k): v for k, v in load_port_times(d).items()
                                  if not k.endswith('_draft')}
        else:
            groups.setdefault(r['vcn_num'], []).append(r)
    rows = []
    for vcn, rs in groups.items():
        d = rs[0]['row_data']
        mbc = match_mbc(d.get('VSL_NAME'))
        if not mbc['value']:
            continue
        cargo = [name_map.get(('cargo', r['cargo'])) or r['cargo'] for r in rs]
        lp = load_port_times(d)
        rows.append({
            'id': voyage_id(vcn), 'mbc_name': mbc['value'], 'doc_num': vcn,
            'cargo_name': ', '.join(dict.fromkeys(cargo)),
            'bl_quantity': sum(_num(r['row_data'].get('LoadedMT')) for r in rs),
            'quantity_uom': 'MT', 'load_port': LOAD_PORT, 'operation_type': 'Import',
            'arrived_load_port': lp['arrived_load_port'], 'lp_alongside_berth': lp['alongside_berth'],
            'lp_loading_commenced': lp['loading_commenced'], 'lp_loading_completed': lp['loading_completed'],
            'cast_off_load_port': lp['cast_off_load_port'],
            'arrival_gull_island': None, 'departure_gull_island': None, 'vessel_arrival_port': None,
            'unloading_commenced': None, 'unloading_completed': None, 'vessel_unloading_berth': None,
            'jaigarh': True,
        })
    return rows, times


def receive(rows):
    """Upsert pushed rows. An imported voyage keeps its mbc_id; its times still refresh, so a
    sailing recorded after import reaches RP03. Returns (count, error)."""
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
                           SET row_data = EXCLUDED.row_data, received_at = NOW()''', [vcn, cargo, data])
        # Jaigarh may issue the BOCG after the voyage was imported: fill the BCG No. of
        # imported MBCs where it is still blank. A number someone typed in is never overwritten.
        cur.execute('''UPDATE mbc_customer_details cd SET bill_of_coastal_goods_no = f.row_data->>'BOCG_NUM'
                       FROM mbc_jaigarh_feed f
                       WHERE f.mbc_id = cd.mbc_id AND f.vcn_num = ANY(%s)
                         AND COALESCE(TRIM(f.row_data->>'BOCG_NUM'), '') <> ''
                         AND COALESCE(TRIM(cd.bill_of_coastal_goods_no), '') = ''
                         AND NOT COALESCE(cd.is_billed, FALSE)''',
                    [list({vcn for vcn, _, _ in clean})])
        conn.commit()
    finally:
        conn.close()
    return len(clean), None


def pending():
    conn = get_db()
    cur = get_cursor(conn)
    try:
        mbcs, customers, cargo_types, name_map = _masters(cur)
        match_mbc = _Matcher('mbc', mbcs, name_map)
        match_cust = _Matcher('customer', customers, name_map)
        match_cargo = _Matcher('cargo', list(cargo_types), name_map)
        cur.execute('''SELECT vcn_num, cargo, row_data, received_at FROM mbc_jaigarh_feed
                       WHERE mbc_id IS NULL AND dismissed_at IS NULL
                       ORDER BY vcn_num, cargo''')
        groups = {}
        for r in cur.fetchall():
            groups.setdefault(r['vcn_num'], []).append(r)

        out = []
        for vcn, rs in groups.items():
            d = rs[0]['row_data']
            mbc = match_mbc(d.get('VSL_NAME'))
            when = _ts(d.get('ATD')) or _ts(d.get('LastLoad')) or _ts(d.get('ATA'))
            dupes = []
            if mbc['value'] and when:   # an MBC entered by hand for the same voyage
                day = datetime.strptime(when[:10], '%Y-%m-%d')
                cur.execute('''SELECT doc_num FROM mbc_header WHERE mbc_name = %s
                               AND doc_date BETWEEN %s AND %s ORDER BY id DESC''',
                            [mbc['value'], (day - timedelta(days=2)).strftime('%Y-%m-%d'),
                             (day + timedelta(days=3)).strftime('%Y-%m-%d')])
                dupes = [x['doc_num'] for x in cur.fetchall()]
            lines = [{
                'source': r['cargo'],
                'qty': _num(r['row_data'].get('LoadedMT')),
                'customer_src': r['row_data'].get('Customer'),
                'cargo': match_cargo(r['cargo']),
                'customer': match_cust(r['row_data'].get('Customer')),
            } for r in rs]
            out.append({
                'vcn_num': vcn,
                'vessel': d.get('VSL_NAME'),
                'eta': _ts(d.get('ETA')), 'ata': _ts(d.get('ATA')), 'atd': _ts(d.get('ATD')),
                'berth': d.get('TENTIVE_BRTH_NAME'), 'agent': d.get('SHPNG_AGT_NAME'),
                'voy_status': d.get('VoyStatus'),
                'completed': (d.get('VSL_OPR_CMPLTD_FLG') or '').upper() == 'Y',
                'total_qty': sum(x['qty'] for x in lines),
                'lines': lines,
                'mbc': mbc,
                'possible_duplicates': dupes,
                'received_at': max(r['received_at'] for r in rs).strftime('%d-%m-%Y %H:%M'),
            })
        out.sort(key=lambda v: v['atd'] or v['ata'] or '', reverse=True)
        return {'voyages': out, 'mbcs': sorted(mbcs), 'customers': sorted(customers),
                'cargos': sorted(cargo_types)}
    finally:
        conn.close()


def import_vcn(vcn, mbc_name, picks, username, user_id=None, dry_run=False):
    """Create one Draft MBC from a staged voyage; with dry_run, build it and roll it back.

    picks: {jaigarh cargo name: {'cargo': portbird cargo, 'customer': portbird customer}}.
    Returns (document, error). document is what MBC01 now holds (or would hold)."""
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
            return None, f'Pick an MBC from the MBC master ("{mbc_name or ""}" is not in it).'
        lines = []
        for r in rows:
            p = (picks or {}).get(r['cargo']) or {}
            if p.get('cargo') not in cargo_types:
                return None, f'Pick a cargo from the cargo master for "{r["cargo"]}".'
            if p.get('customer') not in customers:
                return None, f'Pick a customer from the customer master for "{r["cargo"]}".'
            lines.append({'source': r['cargo'], 'customer_src': r['row_data'].get('Customer'),
                          'cargo': p['cargo'], 'customer': p['customer'],
                          'qty': _num(r['row_data'].get('LoadedMT')),
                          'bocg': (r['row_data'].get('BOCG_NUM') or '').strip() or None})
        d = rows[0]['row_data']

        cur.execute('SELECT name FROM mbc_doc_series WHERE is_default = TRUE LIMIT 1')
        ds = cur.fetchone()
        cur.execute('SELECT name FROM quantity_uom WHERE is_default = TRUE LIMIT 1')
        uom = cur.fetchone()
        main = max(lines, key=lambda x: x['qty'])       # header shows the biggest cargo
        doc_series = ds['name'] if ds else ''
        header = {
            'doc_num': model.get_next_doc_num(doc_series), 'doc_series': doc_series,
            'doc_date': datetime.now().strftime('%Y-%m-%d'), 'mbc_name': mbc_name,
            'operation_type': 'Import', 'cargo_type': cargo_types[main['cargo']], 'cargo_name': main['cargo'],
            'bl_quantity': sum(x['qty'] for x in lines), 'quantity_uom': uom['name'] if uom else None,
            'doc_status': 'Draft', 'created_by': username, 'load_port': LOAD_PORT,
        }
        cur.execute(f'''INSERT INTO mbc_header ({', '.join(header)}, created_date)
                        VALUES ({', '.join(['%s'] * len(header))}, %s) RETURNING id''',
                    list(header.values()) + [header['doc_date']])
        mbc_id = cur.fetchone()['id']
        model.ensure_mbct(cur, mbc_id, {'user_id': user_id, 'username': username})
        load_port = load_port_times(d)
        cur.execute(f'''INSERT INTO mbc_load_port_lines (mbc_id, {', '.join(load_port)})
                        VALUES (%s, {', '.join(['%s'] * len(load_port))})''', [mbc_id] + list(load_port.values()))
        for x in lines:
            cur.execute('''INSERT INTO mbc_customer_details
                           (mbc_id, customer_name, cargo_name, quantity, bill_of_coastal_goods_no)
                           VALUES (%s, %s, %s, %s, %s)''',
                        [mbc_id, x['customer'], x['cargo'], x['qty'], x['bocg']])
        doc = {'id': mbc_id, 'vcn_num': vcn, 'vessel': d.get('VSL_NAME'),
               'header': header, 'load_port': load_port, 'lines': lines}
        if dry_run:
            raise _Preview()

        remember = [('mbc', d.get('VSL_NAME'), mbc_name)]
        for x in lines:
            remember += [('cargo', x['source'], x['cargo']), ('customer', x['customer_src'], x['customer'])]
        for kind, source, target in remember:
            if source:
                cur.execute('''INSERT INTO mbc_jaigarh_name_map (kind, source, target) VALUES (%s, %s, %s)
                               ON CONFLICT (kind, source) DO UPDATE SET target = EXCLUDED.target''',
                            [kind, source, target])
        cur.execute('UPDATE mbc_jaigarh_feed SET mbc_id = %s WHERE vcn_num = %s AND mbc_id IS NULL',
                    [mbc_id, vcn])
        # Route / priority set in RP03 while the voyage was still Jaigarh-only follows it.
        cur.execute('''UPDATE rp03_arrival_plan SET trip_id = %s
                       WHERE trip_kind = 'MBC' AND trip_id = %s''', [mbc_id, voyage_id(vcn)])
        cur.execute("""INSERT INTO approval_log (module_code, record_id, action, comment, actioned_by)
                       VALUES ('MBC01', %s, 'Imported', %s, %s)""",
                    [mbc_id, f'Imported from Jaigarh voyage {vcn} ({d.get("VSL_NAME")})', username])
        conn.commit()
        return doc, None
    except _Preview:
        conn.rollback()
        doc.pop('id')
        return doc, None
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
