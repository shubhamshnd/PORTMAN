import json
import re

from database import get_db, get_cursor


def _berth_sort_key(berth_name):
    upper = (berth_name or "").strip().upper()
    m = re.search(r"(\d+)", upper)
    if m:
        return (0, int(m.group(1)), upper)
    return (1, 9999, upper)


def ensure_brn_table(conn):
    """Ensure the JSONB table operation_berth_route_norms exists."""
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
    conn.commit()
    cur.close()


def get_dynamic_berths(conn=None):
    """Fetch berths dynamically from port_berth_master (no hardcoding)."""
    owns_conn = conn is None
    if owns_conn:
        conn = get_db()

    try:
        cur = get_cursor(conn)
        cur.execute("""
            SELECT id, TRIM(berth_name) AS berth_name
            FROM port_berth_master
            WHERE NULLIF(TRIM(berth_name), '') IS NOT NULL
            ORDER BY NULLIF(berth_sequence, 0) NULLS LAST, id
        """)
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        rows.sort(key=lambda r: _berth_sort_key(r["berth_name"]))
        return rows
    finally:
        if owns_conn:
            conn.close()


def get_dynamic_routes(conn=None):
    """Fetch active conveyor routes dynamically from conveyor_routes (no hardcoding)."""
    owns_conn = conn is None
    if owns_conn:
        conn = get_db()

    try:
        cur = get_cursor(conn)
        cur.execute("""
            SELECT
                id,
                TRIM(route_name) AS route_name,
                TRIM(COALESCE(description, '')) AS description
            FROM conveyor_routes
            WHERE COALESCE(is_active, 1) = 1
              AND NULLIF(TRIM(route_name), '') IS NOT NULL
            ORDER BY id
        """)
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        return rows
    finally:
        if owns_conn:
            conn.close()


def get_dynamic_cargo_columns(conn=None):
    """Fetch cargo_type and cargo_category dynamically from vessel_cargo (+ DPR HMGP slot)."""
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


def _normalize_tph(val):
    if val is None or isinstance(val, bool):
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
    """Normalize nested {cargo_type: {cargo_category: tph}} JSONB dict."""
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
            norm_val = _normalize_tph(val)
            if norm_val is not None:
                cat_dict[ccat_str] = norm_val
        if cat_dict:
            cleaned[ctype_str] = cat_dict
    return cleaned


def get_matrix_data(berth_filter=None, route_filter=None):
    """Fetch dynamic berths, routes, cargo groups, saved JSONB rows, and (berth, route) lookup."""
    conn = get_db()
    try:
        ensure_brn_table(conn)
        berths = get_dynamic_berths(conn=conn)
        routes = get_dynamic_routes(conn=conn)
        cargo_groups = get_dynamic_cargo_columns(conn=conn)

        berth_canon = {b["berth_name"].upper(): b["berth_name"] for b in berths}
        route_order = {r["route_name"].upper(): idx for idx, r in enumerate(routes)}
        route_canon = {r["route_name"].upper(): r["route_name"] for r in routes}

        cur = get_cursor(conn)
        cur.execute("""
            SELECT
                id,
                row_order,
                berth_used,
                route_used,
                COALESCE(cargo_values, '{}'::jsonb) AS cargo_values,
                updated_by,
                updated_at
            FROM operation_berth_route_norms
            ORDER BY id
        """)
        raw_rows = [dict(r) for r in cur.fetchall()]
        cur.close()

        lookup = {}
        all_rows = []
        for r in raw_rows:
            b_name = berth_canon.get((r["berth_used"] or "").strip().upper(), (r["berth_used"] or "").strip())
            r_name = route_canon.get((r["route_used"] or "").strip().upper(), (r["route_used"] or "").strip())
            cvals = r["cargo_values"] if isinstance(r["cargo_values"], dict) else {}
            r["berth_used"] = b_name
            r["route_used"] = r_name
            r["cargo_values"] = cvals
            if r.get("updated_at"):
                r["updated_at"] = r["updated_at"].strftime("%d-%m-%Y %H:%M")

            lookup.setdefault(b_name, {})[r_name] = cvals
            all_rows.append(r)

        all_rows.sort(key=lambda r: (
            _berth_sort_key(r["berth_used"]),
            route_order.get(r["route_used"].upper(), 9999),
            r["route_used"].upper(),
        ))

        b_filter = (berth_filter or "").strip().upper()
        r_filter = (route_filter or "").strip().upper()
        filtered_rows = [
            r for r in all_rows
            if (not b_filter or r["berth_used"].upper() == b_filter)
            and (not r_filter or r["route_used"].upper() == r_filter)
        ]

        return {
            "berths": berths,
            "routes": routes,
            "cargo_groups": cargo_groups,
            "rows": filtered_rows,
            "lookup": lookup,
        }
    finally:
        conn.close()


def _resolve_master_names(conn, berth_used, route_used):
    """Resolve canonical berth_name and route_name from port_berth_master and conveyor_routes."""
    berths = get_dynamic_berths(conn=conn)
    routes = get_dynamic_routes(conn=conn)
    b_map = {b["berth_name"].upper(): b["berth_name"] for b in berths}
    r_map = {r["route_name"].upper(): r["route_name"] for r in routes}

    b_canon = b_map.get((berth_used or "").strip().upper())
    r_canon = r_map.get((route_used or "").strip().upper())
    if not b_canon:
        raise ValueError(f"Unknown berth '{berth_used}' (not in port_berth_master).")
    if not r_canon:
        raise ValueError(f"Unknown route '{route_used}' (not in conveyor_routes).")
    return b_canon, r_canon


def save_matrix_rows(items, username=None):
    """Bulk-save edited cargo_values JSONB for table rows."""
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
    """Add a new (berth, route) row validated against port_berth_master and conveyor_routes."""
    cleaned = _sanitize_cargo_values(cargo_values or {})
    conn = get_db()
    try:
        ensure_brn_table(conn)
        b_canon, r_canon = _resolve_master_names(conn, berth_used, route_used)
        cur = get_cursor(conn)
        cur.execute("""
            SELECT id FROM operation_berth_route_norms
            WHERE UPPER(TRIM(berth_used)) = UPPER(TRIM(%s))
              AND UPPER(TRIM(route_used)) = UPPER(TRIM(%s))
        """, (b_canon, r_canon))
        if cur.fetchone():
            cur.close()
            raise ValueError(f"'{b_canon}' with route '{r_canon}' already exists in the table.")

        cur.execute("""
            INSERT INTO operation_berth_route_norms (
                row_order, berth_used, route_used, cargo_values, is_default, created_by, updated_by
            )
            VALUES (0, %s, %s, %s::jsonb, FALSE, %s, %s)
            RETURNING id
        """, (b_canon, r_canon, json.dumps(cleaned), username, username))
        new_id = cur.fetchone()["id"]
        conn.commit()
        cur.close()
        return new_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_berth_route_cargo_values(berth_used, route_used, cargo_values, username=None):
    """Upsert JSONB cargo_values for a selected (berth_used, route_used)."""
    cleaned = _sanitize_cargo_values(cargo_values)
    conn = get_db()
    try:
        ensure_brn_table(conn)
        b_canon, r_canon = _resolve_master_names(conn, berth_used, route_used)
        cur = get_cursor(conn)

        cur.execute("""
            SELECT id FROM operation_berth_route_norms
            WHERE UPPER(TRIM(berth_used)) = UPPER(TRIM(%s))
              AND UPPER(TRIM(route_used)) = UPPER(TRIM(%s))
            ORDER BY id
            LIMIT 1
        """, (b_canon, r_canon))
        existing = cur.fetchone()

        if existing:
            cur.execute("""
                UPDATE operation_berth_route_norms
                SET berth_used   = %s,
                    route_used   = %s,
                    cargo_values = %s::jsonb,
                    updated_by   = %s,
                    updated_at   = NOW()
                WHERE id = %s
            """, (b_canon, r_canon, json.dumps(cleaned), username, existing["id"]))
            row_id = existing["id"]
        else:
            cur.execute("""
                INSERT INTO operation_berth_route_norms (
                    row_order, berth_used, route_used, cargo_values, is_default, created_by, updated_by
                )
                VALUES (0, %s, %s, %s::jsonb, FALSE, %s, %s)
                RETURNING id
            """, (b_canon, r_canon, json.dumps(cleaned), username, username))
            row_id = cur.fetchone()["id"]

        conn.commit()
        cur.close()
        return row_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_berth_route_row(row_id):
    """Delete a saved berth-route row by id."""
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
