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


def _flatten_cargo_values(cargo_values):
    """Convert JSONB {cargo_type: {cargo_category: tph}} into sorted entry list."""
    entries = []
    if not isinstance(cargo_values, dict):
        return entries
    for ctype, cats in cargo_values.items():
        if not isinstance(cats, dict):
            continue
        for ccat, val in cats.items():
            norm_val = _normalize_tph(val)
            if norm_val is None:
                continue
            entries.append({
                "cargo_type": str(ctype).strip(),
                "cargo_category": str(ccat).strip(),
                "tph": norm_val,
            })
    entries.sort(key=lambda e: (e["cargo_type"].upper(), e["cargo_category"].upper()))
    return entries


def get_matrix_data(berth_filter=None, route_filter=None):
    """Build Berth (rows) x Route (columns) matrix dynamically from DB masters and JSONB norms."""
    conn = get_db()
    try:
        ensure_brn_table(conn)
        all_berths = get_dynamic_berths(conn=conn)
        all_routes = get_dynamic_routes(conn=conn)
        cargo_groups = get_dynamic_cargo_columns(conn=conn)

        berth_canonical = {b["berth_name"].upper(): b["berth_name"] for b in all_berths}
        route_canonical = {r["route_name"].upper(): r["route_name"] for r in all_routes}

        cur = get_cursor(conn)
        cur.execute("""
            SELECT berth_used, route_used, COALESCE(cargo_values, '{}'::jsonb) AS cargo_values
            FROM operation_berth_route_norms
        """)
        norm_rows = cur.fetchall()
        cur.close()

        cells = {}
        for nr in norm_rows:
            b_key = (nr["berth_used"] or "").strip().upper()
            r_key = (nr["route_used"] or "").strip().upper()
            b_name = berth_canonical.get(b_key)
            r_name = route_canonical.get(r_key)
            if not b_name or not r_name:
                continue
            entries = _flatten_cargo_values(nr["cargo_values"])
            if not entries:
                continue
            cells.setdefault(b_name, {})[r_name] = entries

        b_filter = (berth_filter or "").strip().upper()
        r_filter = (route_filter or "").strip().upper()

        visible_berths = [
            b for b in all_berths
            if not b_filter or b["berth_name"].upper() == b_filter
        ]
        visible_routes = [
            r for r in all_routes
            if not r_filter or r_filter in r["route_name"].upper() or r_filter in r["description"].upper()
        ]

        return {
            "berths": visible_berths,
            "all_berths": [b["berth_name"] for b in all_berths],
            "routes": visible_routes,
            "cargo_groups": cargo_groups,
            "cells": cells,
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


def upsert_cell_cargo_norm(berth_used, route_used, cargo_type, cargo_category, tph, username=None):
    """Add or update a single (cargo_type, cargo_category, tph) norm inside (berth, route) JSONB."""
    ctype = (cargo_type or "").strip()
    ccat = (cargo_category or "").strip()
    norm_tph = _normalize_tph(tph)
    if not ctype or not ccat:
        raise ValueError("Cargo Type and Cargo Category are required.")
    if norm_tph is None or (isinstance(norm_tph, (int, float)) and norm_tph <= 0):
        raise ValueError("TPH must be a positive number.")

    conn = get_db()
    try:
        ensure_brn_table(conn)
        b_canon, r_canon = _resolve_master_names(conn, berth_used, route_used)
        cur = get_cursor(conn)

        cur.execute("""
            SELECT id, COALESCE(cargo_values, '{}'::jsonb) AS cargo_values
            FROM operation_berth_route_norms
            WHERE UPPER(TRIM(berth_used)) = UPPER(TRIM(%s))
              AND UPPER(TRIM(route_used)) = UPPER(TRIM(%s))
            ORDER BY id
            LIMIT 1
        """, (b_canon, r_canon))
        existing = cur.fetchone()

        cvals = dict(existing["cargo_values"]) if existing and isinstance(existing["cargo_values"], dict) else {}
        cat_dict = dict(cvals.get(ctype) or {}) if isinstance(cvals.get(ctype), dict) else {}
        cat_dict[ccat] = norm_tph
        cvals[ctype] = cat_dict

        if existing:
            cur.execute("""
                UPDATE operation_berth_route_norms
                SET berth_used   = %s,
                    route_used   = %s,
                    cargo_values = %s::jsonb,
                    updated_by   = %s,
                    updated_at   = NOW()
                WHERE id = %s
            """, (b_canon, r_canon, json.dumps(cvals), username, existing["id"]))
        else:
            cur.execute("""
                INSERT INTO operation_berth_route_norms (
                    row_order, berth_used, route_used, cargo_values, is_default, created_by, updated_by
                )
                VALUES (0, %s, %s, %s::jsonb, FALSE, %s, %s)
            """, (b_canon, r_canon, json.dumps(cvals), username, username))

        conn.commit()
        cur.close()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_cell_cargo_norm(berth_used, route_used, cargo_type, cargo_category, username=None):
    """Remove a single (cargo_type, cargo_category) entry from a (berth, route) JSONB cell."""
    ctype = (cargo_type or "").strip()
    ccat = (cargo_category or "").strip()
    if not ctype or not ccat:
        raise ValueError("Cargo Type and Cargo Category are required.")

    conn = get_db()
    try:
        ensure_brn_table(conn)
        cur = get_cursor(conn)
        cur.execute("""
            SELECT id, COALESCE(cargo_values, '{}'::jsonb) AS cargo_values
            FROM operation_berth_route_norms
            WHERE UPPER(TRIM(berth_used)) = UPPER(TRIM(%s))
              AND UPPER(TRIM(route_used)) = UPPER(TRIM(%s))
            ORDER BY id
            LIMIT 1
        """, (berth_used, route_used))
        existing = cur.fetchone()
        if not existing:
            cur.close()
            return 0

        cvals = dict(existing["cargo_values"]) if isinstance(existing["cargo_values"], dict) else {}
        removed = 0
        if isinstance(cvals.get(ctype), dict) and ccat in cvals[ctype]:
            cat_dict = dict(cvals[ctype])
            del cat_dict[ccat]
            if cat_dict:
                cvals[ctype] = cat_dict
            else:
                del cvals[ctype]
            removed = 1

        if removed:
            if cvals:
                cur.execute("""
                    UPDATE operation_berth_route_norms
                    SET cargo_values = %s::jsonb,
                        updated_by   = %s,
                        updated_at   = NOW()
                    WHERE id = %s
                """, (json.dumps(cvals), username, existing["id"]))
            else:
                cur.execute("DELETE FROM operation_berth_route_norms WHERE id = %s", (existing["id"],))
            conn.commit()

        cur.close()
        return removed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
