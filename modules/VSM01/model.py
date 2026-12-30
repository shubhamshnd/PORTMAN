"""VSM01 — Vessel Shifting Master: stores shifting time gaps between consecutive MBC / Barge."""
from database import get_db, get_cursor

DEFAULT_PAIRS = (
    ('MBC', 'MBC', 90),
    ('MBC', 'BARGE', 60),
    ('BARGE', 'BARGE', 45),
)


def _canonical_pair(a, b):
    """Normalize a vessel-type pair so reverse direction maps to the exact same rule."""
    x = (a or '').strip().upper()
    y = (b or '').strip().upper()
    if x not in ('MBC', 'BARGE') or y not in ('MBC', 'BARGE'):
        raise ValueError('Vessel types must be MBC or BARGE')
    if x == y:
        return (x, y)
    return ('MBC', 'BARGE')


def ensure_table(conn=None):
    owns = conn is None
    if owns:
        conn = get_db()
    try:
        cur = get_cursor(conn)
        cur.execute('''
            CREATE TABLE IF NOT EXISTS vessel_shifting_master (
                id               SERIAL PRIMARY KEY,
                from_type        TEXT NOT NULL CHECK (from_type IN ('MBC', 'BARGE')),
                to_type          TEXT NOT NULL CHECK (to_type IN ('MBC', 'BARGE')),
                shifting_minutes INTEGER NOT NULL CHECK (shifting_minutes >= 0),
                updated_by       TEXT,
                updated_at       TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE (from_type, to_type)
            )
        ''')
        for f_t, t_t, mins in DEFAULT_PAIRS:
            cur.execute('''
                INSERT INTO vessel_shifting_master (from_type, to_type, shifting_minutes, updated_by)
                VALUES (%s, %s, %s, 'system')
                ON CONFLICT (from_type, to_type) DO NOTHING
            ''', [f_t, t_t, mins])
        conn.commit()
        cur.close()
    finally:
        if owns:
            conn.close()


def get_rows():
    conn = get_db()
    try:
        ensure_table(conn)
        cur = get_cursor(conn)
        cur.execute('''
            SELECT id, from_type, to_type, shifting_minutes, updated_by, updated_at
            FROM vessel_shifting_master
            ORDER BY CASE
                WHEN from_type = 'MBC' AND to_type = 'MBC' THEN 1
                WHEN (from_type = 'MBC' AND to_type = 'BARGE') OR (from_type = 'BARGE' AND to_type = 'MBC') THEN 2
                ELSE 3
            END, id
        ''')
        rows = []
        seen = set()
        for r in cur.fetchall():
            canon = _canonical_pair(r['from_type'], r['to_type'])
            if canon in seen:
                continue
            seen.add(canon)
            mins = int(r['shifting_minutes'])
            rows.append({
                'id': r['id'],
                'from_type': canon[0],
                'to_type': canon[1],
                'pair_label': 'MBC \u2194 MBC' if canon == ('MBC', 'MBC')
                              else ('BARGE \u2194 BARGE' if canon == ('BARGE', 'BARGE')
                                    else 'MBC \u2194 BARGE (and reverse)'),
                'hours': mins // 60,
                'minutes': mins % 60,
                'shifting_minutes': mins,
                'updated_by': r['updated_by'] or '',
                'updated_at': r['updated_at'].strftime('%d-%m-%Y %H:%M') if r['updated_at'] else '',
            })
        cur.close()
        return rows
    finally:
        conn.close()


def save_rows(rows, username='system'):
    if not isinstance(rows, list) or not rows:
        raise ValueError('No shifting rows provided')
    conn = get_db()
    try:
        ensure_table(conn)
        cur = get_cursor(conn)
        for item in rows:
            canon = _canonical_pair(item.get('from_type'), item.get('to_type'))
            if item.get('shifting_minutes') is not None and item.get('hours') is None and item.get('minutes') is None:
                total_mins = int(item['shifting_minutes'])
            else:
                hrs = int(item.get('hours') or 0)
                mins = int(item.get('minutes') or 0)
                if hrs < 0 or mins < 0 or mins >= 60:
                    raise ValueError('Hours must be >= 0 and Minutes must be 0..59')
                total_mins = hrs * 60 + mins
            if total_mins < 0 or total_mins > 24 * 60:
                raise ValueError('Shifting time must be between 0 and 1440 minutes')

            # Remove any mirror row so one canonical pair governs both directions
            if canon[0] != canon[1]:
                cur.execute('''
                    DELETE FROM vessel_shifting_master
                    WHERE from_type = %s AND to_type = %s
                ''', [canon[1], canon[0]])

            cur.execute('''
                INSERT INTO vessel_shifting_master (from_type, to_type, shifting_minutes, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (from_type, to_type) DO UPDATE SET
                    shifting_minutes = EXCLUDED.shifting_minutes,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
            ''', [canon[0], canon[1], total_mins, username])
        conn.commit()
        cur.close()
        return get_rows()
    finally:
        conn.close()


def get_shifting_map(conn=None):
    """Return symmetric { 'A|B': minutes } lookup covering all 4 directed combinations."""
    owns = conn is None
    if owns:
        conn = get_db()
    try:
        ensure_table(conn)
        cur = get_cursor(conn)
        cur.execute('SELECT from_type, to_type, shifting_minutes FROM vessel_shifting_master ORDER BY id')
        raw = cur.fetchall()
        cur.close()
        out = {
            'MBC|MBC': 90,
            'MBC|BARGE': 60,
            'BARGE|MBC': 60,
            'BARGE|BARGE': 45,
        }
        for r in raw:
            a, b = _canonical_pair(r['from_type'], r['to_type'])
            mins = int(r['shifting_minutes'])
            out[f'{a}|{b}'] = mins
            out[f'{b}|{a}'] = mins
        return out
    finally:
        if owns:
            conn.close()
