import json
import re

from database import get_db, get_cursor

DEFAULT_BERTH_ROUTES = [
    ("Berth 1", "C-131"),
    ("Berth 1", "C-131 A"),
    ("Berth 1", "By Road"),
    ("Berth 4", "C-131"),
    ("Berth 4", "C-131 A"),
    ("Berth 4", "By Road"),
    ("Berth 6", "Stacker/Shed Route"),
    ("Berth 6", "C-131"),
    ("Berth 6", "C-131 A"),
    ("Berth 6", "C-131 E/ C-131 F"),
    ("Berth 6", "C-131 C / C-131 D"),
    ("Berth 7", "Stacker/Shed Route"),
    ("Berth 7", "C-131"),
    ("Berth 7", "C-131 A"),
    ("Berth 7", "C-131 E/ C-131 F"),
    ("Berth 7", "C-131 C / C-131 D"),
    ("Berth 8", "Stacker/Shed Route"),
    ("Berth 8", "C-131"),
    ("Berth 8", "C-131 A"),
    ("Berth 8", "C-131 C / C-131 D"),
    ("Berth 9", "Stacker/Shed Route"),
    ("Berth 9", "C-131"),
    ("Berth 9", "C-131 A"),
    ("Berth 9", "C-131 C / C-131 D"),
    ("Berth 9", "LS -5"),
]

_BERTH_ORDER = {
    "BERTH 1": 1,
    "BERTH 4": 4,
    "BERTH 6": 6,
    "BERTH 7": 7,
    "BERTH 8": 8,
    "BERTH 9": 9,
}


def _berth_sort_key(berth_name):
    upper = (berth_name or "").strip().upper()
    if upper in _BERTH_ORDER:
        return (0, _BERTH_ORDER[upper], upper)
    m = re.search(r"(\d+)", upper)
    if m:
        return (1, int(m.group(1)), upper)
    return (2, 9999, upper)


def ensure_brn_table(conn):
    """Ensure table exists and seed initial hardcoded Berth & Route rows once."""
    cur = get_cursor(conn)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS operation_berth_route_norms (
            id           SERIAL PRIMARY KEY,
            row_order    INTEGER NOT NULL DEFAULT 0,
            berth_used   TEXT NOT NULL,
            route_used   TEXT NOT NULL,
            cargo_values JSONB NOT NULL DEFAULT '{}'::jsonb,
            is_default   BOOLEAN NOT NULL DEFAULT FALSE,
            created_by   TEXT,
            created_at   TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_by   TEXT,
            updated_at   TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (berth_used, route_used)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS ix_operation_berth_route_norms_berth
        ON operation_berth_route_norms (berth_used, row_order, id)
    """)

    cur.execute("SELECT COUNT(*) AS cnt FROM operation_berth_route_norms")
    cnt = cur.fetchone()["cnt"]
    if cnt == 0:
        for idx, (berth, route) in enumerate(DEFAULT_BERTH_ROUTES, start=1):
            cur.execute("""
                INSERT INTO operation_berth_route_norms (
                    row_order, berth_used, route_used, cargo_values, is_default, created_by
                )
                VALUES (%s, %s, %s, '{}'::jsonb, TRUE, 'system')
                ON CONFLICT (berth_used, route_used) DO NOTHING
            """, (idx, berth, route))

    conn.commit()
    cur.close()


def get_dynamic_cargo_columns(conn=None):
    """Fetch cargo_type and cargo_category dynamically from vessel_cargo (never hardcoded)."""
    owns_conn = conn is None
    if owns_conn:
        conn = get_db()

    try:
        cur = get_cursor(conn)
        cur.execute("""
            SELECT
                TRIM(cargo_type) AS cargo_type,
                TRIM(cargo_category) AS cargo_category,
                MIN(id) AS min_id
            FROM vessel_cargo
            WHERE NULLIF(TRIM(cargo_type), '') IS NOT NULL
              AND NULLIF(TRIM(cargo_category), '') IS NOT NULL
            GROUP BY TRIM(cargo_type), TRIM(cargo_category)
            ORDER BY MIN(id), TRIM(cargo_type), TRIM(cargo_category)
        """)
        raw_rows = cur.fetchall()
        cur.close()

        groups_map = {}
        group_order = []
        for r in raw_rows:
            ctype = (r["cargo_type"] or "").strip()
            ccat = (r["cargo_category"] or "").strip()
            if not ctype or not ccat:
                continue
            if ctype not in groups_map:
                groups_map[ctype] = []
                group_order.append(ctype)
            if not any(existing.upper() == ccat.upper() for existing in groups_map[ctype]):
                groups_map[ctype].append(ccat)

        # Match DPR canonical category handling: ensure HMGP under IBRM is present
        # even when no HMGP row exists yet in vessel_cargo.
        for ctype, ccat in (("IBRM", "HMGP"),):
            if ctype not in groups_map:
                groups_map[ctype] = []
                group_order.append(ctype)
            if not any(existing.upper() == ccat.upper() for existing in groups_map[ctype]):
                groups_map[ctype].append(ccat)

        return [
            {
                "cargo_type": ctype,
                "categories": sorted(groups_map[ctype], key=lambda s: s.upper()),
            }
            for ctype in group_order
        ]
    finally:
        if owns_conn:
            conn.close()


def _normalize_cell_value(val):
    """Convert blank/'-' to None (omitted), numeric text to int/float, otherwise stripped text."""
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val) if isinstance(val, float) and val.is_integer() else val

    s = str(val).strip()
    if not s or s == "-":
        return None
    try:
        num = float(s)
        return int(num) if num.is_integer() else num
    except ValueError:
        return s


def _sanitize_cargo_values(raw_values):
    """Normalize nested {cargo_type: {cargo_category: value}} JSONB dict."""
    cleaned = {}
    if not isinstance(raw_values, dict):
        return cleaned

    for ctype, cats in raw_values.items():
        ctype_str = str(ctype or "").strip()
        if not ctype_str or not isinstance(cats, dict):
            continue
        cat_dict = {}
        for ccat, val in cats.items():
            ccat_str = str(ccat or "").strip()
            if not ccat_str:
                continue
            norm_val = _normalize_cell_value(val)
            if norm_val is not None:
                cat_dict[ccat_str] = norm_val
        if cat_dict:
            cleaned[ctype_str] = cat_dict
    return cleaned


def get_matrix_data(berth_filter=None, route_filter=None):
    """Load dynamic cargo columns, berth/route rows with JSONB data, and suggestions."""
    conn = get_db()
    try:
        ensure_brn_table(conn)
        cargo_groups = get_dynamic_cargo_columns(conn=conn)

        cur = get_cursor(conn)
        cur.execute("""
            SELECT
                id,
                row_order,
                berth_used,
                route_used,
                COALESCE(cargo_values, '{}'::jsonb) AS cargo_values,
                is_default,
                updated_by,
                updated_at
            FROM operation_berth_route_norms
            ORDER BY row_order ASC, id ASC
        """)
        db_rows = [dict(r) for r in cur.fetchall()]

        # Optional berth suggestions from port_berth_master + existing rows
        master_berths = []
        try:
            cur.execute("""
                SELECT TRIM(berth_name) AS berth_name
                FROM port_berth_master
                WHERE NULLIF(TRIM(berth_name), '') IS NOT NULL
                ORDER BY berth_sequence NULLS LAST, berth_name
            """)
            master_berths = [r["berth_name"] for r in cur.fetchall()]
        except Exception:
            conn.rollback()

        cur.close()

        all_berths = []
        seen_b = set()
        for r in db_rows:
            b = (r.get("berth_used") or "").strip()
            if b and b.upper() not in seen_b:
                seen_b.add(b.upper())
                all_berths.append(b)
        for b in master_berths:
            if b and b.upper() not in seen_b:
                seen_b.add(b.upper())
                all_berths.append(b)

        all_routes = []
        seen_r = set()
        for r in db_rows:
            rt = (r.get("route_used") or "").strip()
            if rt and rt.upper() not in seen_r:
                seen_r.add(rt.upper())
                all_routes.append(rt)

        # Group contiguously by berth_used in berth order, preserving route order inside each berth
        db_rows.sort(key=lambda r: (_berth_sort_key(r["berth_used"]), r.get("row_order") or 0, r["id"]))

        b_filter = (berth_filter or "").strip().upper()
        r_filter = (route_filter or "").strip().upper()

        filtered = []
        for r in db_rows:
            if b_filter and (r.get("berth_used") or "").strip().upper() != b_filter:
                continue
            if r_filter and r_filter not in (r.get("route_used") or "").strip().upper():
                continue
            r["cargo_values"] = r.get("cargo_values") if isinstance(r.get("cargo_values"), dict) else {}
            if r.get("updated_at"):
                r["updated_at"] = r["updated_at"].strftime("%d-%m-%Y %H:%M")
            filtered.append(r)

        return {
            "cargo_groups": cargo_groups,
            "rows": filtered,
            "berths": sorted(all_berths, key=_berth_sort_key),
            "routes": all_routes,
        }
    finally:
        conn.close()


def save_matrix_rows(items, username=None):
    """Persist edited JSONB cargo_values for existing berth/route rows."""
    conn = get_db()
    updated = 0
    try:
        ensure_brn_table(conn)
        cur = get_cursor(conn)
        for item in items or []:
            row_id = item.get("id")
            if not row_id:
                continue
            cleaned = _sanitize_cargo_values(item.get("cargo_values") or {})
            cur.execute("""
                UPDATE operation_berth_route_norms
                SET cargo_values = %s::jsonb,
                    updated_by   = %s,
                    updated_at   = NOW()
                WHERE id = %s
            """, (json.dumps(cleaned), username, int(row_id)))
            updated += cur.rowcount

        conn.commit()
        cur.close()
        return updated
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_berth_route(berth_used, route_used, cargo_values=None, username=None):
    """Insert a new (berth_used, route_used) option with JSONB cargo_values."""
    berth = (berth_used or "").strip()
    route = (route_used or "").strip()
    if not berth or not route:
        raise ValueError("Berth Used and Route Used are required.")

    cleaned = _sanitize_cargo_values(cargo_values or {})
    conn = get_db()
    try:
        ensure_brn_table(conn)
        cur = get_cursor(conn)
        cur.execute("""
            SELECT id FROM operation_berth_route_norms
            WHERE UPPER(TRIM(berth_used)) = UPPER(TRIM(%s))
              AND UPPER(TRIM(route_used)) = UPPER(TRIM(%s))
        """, (berth, route))
        if cur.fetchone():
            cur.close()
            raise ValueError(f"'{berth}' with route '{route}' already exists.")

        cur.execute("SELECT COALESCE(MAX(row_order), 0) + 1 AS next_ord FROM operation_berth_route_norms")
        next_ord = cur.fetchone()["next_ord"]

        cur.execute("""
            INSERT INTO operation_berth_route_norms (
                row_order, berth_used, route_used, cargo_values, is_default, created_by, updated_by
            )
            VALUES (%s, %s, %s, %s::jsonb, FALSE, %s, %s)
            RETURNING id
        """, (next_ord, berth, route, json.dumps(cleaned), username, username))
        new_id = cur.fetchone()["id"]
        conn.commit()
        cur.close()
        return new_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_berth_route(row_id):
    """Delete a berth-route row by id."""
    conn = get_db()
    try:
        ensure_brn_table(conn)
        cur = get_cursor(conn)
        cur.execute("DELETE FROM operation_berth_route_norms WHERE id = %s", (int(row_id),))
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
