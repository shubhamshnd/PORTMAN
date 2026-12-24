from datetime import date, datetime
import re

from database import get_db, get_cursor

STANDARD_MBC_STATUSES = [
    "EMPTY : WAITING AT JAIGAD",
    "EMPTY : WAITING AT LOAD PORT",
    "UNDER LOADING",
    "LOADED : WAITING AT LOAD PORT",
    "LOADED : ON THE WAY TO GULL",
    "LOADED : WAITING AT GULL",
    "LOADED : ON THE WAY TO DHARAMTAR",
    "LOADED : WAITING AT DHARAMTAR",
    "UNDER DISCHARGE AT DHARAMTAR",
    "EMPTY : ON THE WAY TO JAIGAD",
    "EMPTY : WAITING AT DHARAMTAR",
    "NA",
]

PRIORITY_MBCS = [
    "JSW RAIGAD",
    "JSW PRATAPGAD",
    "JSW LOHGAD",
    "JSW SINHGAD",
]


def normalize_report_date(val):
    """Parse YYYY-MM-DD / date / datetime into a datetime.date object."""
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if not val:
        return None
    s = str(val).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def extract_base_mbc_name(mbc_name):
    """Strip optional trailing cargo suffix like ' (Dhamra Fines)' from an MBC label."""
    if not mbc_name:
        return ""
    return re.sub(r"\s*\([^)]*\)\s*$", "", str(mbc_name)).strip()


def sort_mbc_status_rows(rows):
    """Sort MBC status rows using the daily_ops priority order, then alphabetically."""
    priority_index = {name: idx for idx, name in enumerate(PRIORITY_MBCS)}

    def _sort_key(row):
        base = (row.get("base_mbc_name") or extract_base_mbc_name(row.get("mbc_name"))).strip().upper()
        if base in priority_index:
            return (0, priority_index[base], base)
        return (1, 999, base)

    return sorted(rows or [], key=_sort_key)


def ensure_mbc_status_table(conn):
    """Ensure the rp01_mbc_status_overrides table exists."""
    cur = get_cursor(conn)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS rp01_mbc_status_overrides (
            id              SERIAL PRIMARY KEY,
            report_date     DATE NOT NULL,
            base_mbc_name   TEXT NOT NULL,
            mbc_name        TEXT NOT NULL,
            mbc_status      TEXT NOT NULL,
            original_status TEXT,
            updated_by      TEXT,
            updated_at      TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (report_date, base_mbc_name)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS ix_rp01_mbc_status_overrides_date
        ON rp01_mbc_status_overrides (report_date)
    """)
    conn.commit()
    cur.close()


def get_mbc_status_overrides(report_date, conn=None):
    """Return {BASE_MBC_NAME_UPPER: override_row} for the given report_date."""
    norm_date = normalize_report_date(report_date)
    if not norm_date:
        return {}

    owns_conn = conn is None
    if owns_conn:
        conn = get_db()

    try:
        ensure_mbc_status_table(conn)
        cur = get_cursor(conn)
        cur.execute("""
            SELECT
                id,
                report_date,
                base_mbc_name,
                mbc_name,
                mbc_status,
                original_status,
                updated_by,
                updated_at
            FROM rp01_mbc_status_overrides
            WHERE report_date = %s
        """, (norm_date,))
        rows = cur.fetchall()
        cur.close()
        return {
            (r["base_mbc_name"] or "").strip().upper(): dict(r)
            for r in rows
            if (r.get("base_mbc_name") or "").strip()
        }
    finally:
        if owns_conn:
            conn.close()


def reconcile_mbc_status_overrides(report_date, live_rows, conn=None):
    """Return active overrides for report_date and expire any whose live Daily Ops status changed."""
    norm_date = normalize_report_date(report_date)
    if not norm_date:
        return {}

    owns_conn = conn is None
    if owns_conn:
        conn = get_db()

    try:
        overrides = get_mbc_status_overrides(norm_date, conn=conn)
        if not overrides or not live_rows:
            return overrides

        stale_keys = []
        for row in live_rows:
            base_name = (row.get("base_mbc_name") or extract_base_mbc_name(row.get("mbc_name"))).strip()
            base_key = base_name.upper()
            ov = overrides.get(base_key)
            if not ov:
                continue

            orig_status = (ov.get("original_status") or "").strip().upper()
            live_status = (row.get("mbc_status") or "").strip().upper()
            if orig_status and live_status and orig_status != live_status:
                stale_keys.append(base_key)

        if stale_keys:
            cur = get_cursor(conn)
            cur.execute("""
                DELETE FROM rp01_mbc_status_overrides
                WHERE report_date = %s
                  AND UPPER(TRIM(base_mbc_name)) = ANY(%s)
            """, (norm_date, stale_keys))
            conn.commit()
            cur.close()
            for key in stale_keys:
                overrides.pop(key, None)

        return overrides
    except Exception:
        if owns_conn:
            conn.rollback()
        raise
    finally:
        if owns_conn:
            conn.close()


def upsert_mbc_status_overrides(report_date, items, username=None):
    """Insert or update edited MBC status overrides for report_date."""
    norm_date = normalize_report_date(report_date)
    if not norm_date:
        raise ValueError("Invalid report_date")

    conn = get_db()
    saved = 0
    deleted = 0
    try:
        ensure_mbc_status_table(conn)
        cur = get_cursor(conn)
        for item in items or []:
            base_name = (
                item.get("base_mbc_name")
                or extract_base_mbc_name(item.get("mbc_name"))
            ).strip()
            if not base_name:
                continue

            mbc_name = (item.get("mbc_name") or base_name).strip()
            new_status = (item.get("mbc_status") or "").strip()
            orig_status = (item.get("original_status") or item.get("auto_status") or "").strip() or None
            is_reset = bool(item.get("reset"))

            if is_reset or not new_status:
                cur.execute("""
                    DELETE FROM rp01_mbc_status_overrides
                    WHERE report_date = %s AND UPPER(TRIM(base_mbc_name)) = UPPER(TRIM(%s))
                """, (norm_date, base_name))
                deleted += cur.rowcount
                continue

            cur.execute("""
                INSERT INTO rp01_mbc_status_overrides (
                    report_date,
                    base_mbc_name,
                    mbc_name,
                    mbc_status,
                    original_status,
                    updated_by,
                    updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (report_date, base_mbc_name)
                DO UPDATE SET
                    mbc_name        = EXCLUDED.mbc_name,
                    mbc_status      = EXCLUDED.mbc_status,
                    original_status = COALESCE(EXCLUDED.original_status, rp01_mbc_status_overrides.original_status),
                    updated_by      = EXCLUDED.updated_by,
                    updated_at      = NOW()
            """, (norm_date, base_name, mbc_name, new_status, orig_status, username))
            saved += 1

        conn.commit()
        cur.close()
        return {"saved": saved, "deleted": deleted}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_mbc_status_override(report_date, base_mbc_name=None):
    """Delete stored override for a single MBC or an entire report_date."""
    norm_date = normalize_report_date(report_date)
    if not norm_date:
        raise ValueError("Invalid report_date")

    conn = get_db()
    try:
        ensure_mbc_status_table(conn)
        cur = get_cursor(conn)
        if base_mbc_name:
            cur.execute("""
                DELETE FROM rp01_mbc_status_overrides
                WHERE report_date = %s AND UPPER(TRIM(base_mbc_name)) = UPPER(TRIM(%s))
            """, (norm_date, base_mbc_name.strip()))
        else:
            cur.execute("""
                DELETE FROM rp01_mbc_status_overrides
                WHERE report_date = %s
            """, (norm_date,))
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
