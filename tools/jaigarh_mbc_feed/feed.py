"""Jaigarh -> PORTMAN MBC feed. Runs on the Jaigarh server (which can reach the Jaigarh Azure SQL MI).

Reads the last 30 days of loadings from the Jaigarh port system and POSTs them to PORTMAN's
/api/mbc/jaigarh-feed. PORTMAN stages them; MBC01 "From Jaigarh" imports them with one click.
Re-sending the same voyages is safe: PORTMAN updates its staged copy until the voyage is imported.

Setup (once):  pip install pyodbc ; copy .env.example to .env next to this file and fill it in.
Run:           python feed.py            (push)
               python feed.py --dry-run  (query only, print what would be sent)
               python feed.py --inspect INJGD1/26-27/1793  (list every table holding that voyage)
Schedule:      Windows Task Scheduler, every 15 minutes:  python C:\\path\\to\\feed.py
Exit code is 0 on success, 1 on any failure, so the scheduler's history shows failed runs.
"""
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

QUERY = """
WITH LD AS (
    SELECT l.VCN_NUM, l.VSL_NAME, l.CRGO_CODE, l.CRGO_NAME,
           MAX(l.IM_EX_NAME)                 AS Customer,
           MAX(l.MODE_OF_DLVRY_RECPT_LVALUE) AS Mode,
           COUNT(*)                          AS Rows_,
           SUM(ISNULL(l.IN_WGHT, 0))         AS InQ,
           SUM(ISNULL(l.OUT_WGHT, 0))        AS OutQ,
           MIN(COALESCE(l.OUT_DT, l.IN_DT))  AS FirstLoad,
           MAX(COALESCE(l.OUT_DT, l.IN_DT))  AS LastLoad
    FROM {s}.POS_TCM_T_STCKYRD_LOG l WITH (NOLOCK)
    WHERE l.OPR_TYP_NAME = 'Load'
      AND ISNULL(l.STATUSNAME, '') NOT LIKE '%Cancel%'
      AND COALESCE(l.OUT_DT, l.IN_DT) >= DATEADD(DAY, -30, GETDATE())
    GROUP BY l.VCN_NUM, l.VSL_NAME, l.CRGO_CODE, l.CRGO_NAME
)
SELECT  LD.VCN_NUM, LD.VSL_NAME, LD.CRGO_NAME, LD.Customer, LD.Mode, LD.Rows_,
        LD.InQ, LD.OutQ,
        CASE WHEN LD.InQ > LD.OutQ THEN LD.InQ ELSE LD.OutQ END AS LoadedMT,
        LD.FirstLoad, LD.LastLoad,
        v.ETA, v.ATA, v.ATD, v.STATUSNAME AS VoyStatus, v.VSL_CLSD,
        v.TENTIVE_BRTH_NAME, v.VOYG_TYP_LVALUE, v.APP_TYP, v.SHPNG_AGT_NAME, v.VSL_TYP_NAME, v.LOA,
        t.OPR_TYP_NAME AS TallyOprType, t.CUMMLTVE_LDD_QTY AS TallyLoadedQty, t.VSL_OPR_CMPLTD_FLG,
        t.BRTHNG_DT AS AlongsideBerth, t.VSL_OPR_CMMNCMNT_DT AS LoadingCommenced, t.VCD AS LoadingCompleted,
        v.DEPRTR_DRAFT_FORE AS DraftFwd, v.DEPRTR_DRAFT_AFT AS DraftAft,
        b.BOCG_NUM,
        CASE WHEN LD.VSL_NAME LIKE '%JSW%GAD%' THEN 'MBC' ELSE 'Other' END AS VesselKind
FROM LD
LEFT JOIN {s}.POS_MAR_T_VOYG_REGSTON_VSL v WITH (NOLOCK) ON v.DOC_NO = LD.VCN_NUM
LEFT JOIN {s}.POS_TCM_T_VSL_TALLY t WITH (NOLOCK) ON t.VCN_NUM = LD.VCN_NUM
-- BOCG no. is the tally operation's INVCE_NUM (the BOCG_NUM columns are never filled; checked on
-- INJGD1/26-27/1880 = "3434/26-27"). TALLY_OPR.VCN_NUM is blank: link on VSL_TALLY_UID. The tally is
-- entered a few hours after the MBC sails, so the BOCG reaches PORTMAN on a later run.
-- ponytail: one per voyage, put on every cargo line; match per cargo if a two-cargo voyage
-- ever carries two BOCGs (they then arrive comma-joined).
OUTER APPLY (
    SELECT STRING_AGG(x.n, ', ') AS BOCG_NUM
    FROM (SELECT DISTINCT LTRIM(RTRIM(CAST(o.INVCE_NUM AS varchar(60)))) AS n
          FROM {s}.POS_TCM_T_VSL_TALLY_OPR o WITH (NOLOCK)
          WHERE o.VSL_TALLY_UID = t.VSL_TALLY_UID AND ISNULL(CAST(o.INVCE_NUM AS varchar(60)), '') <> '') x
) b
ORDER BY LD.LastLoad DESC
"""


def load_env(path):
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def connect(env):
    import pyodbc
    cs = (f"DRIVER={{{env.get('DB_DRIVER', 'ODBC Driver 18 for SQL Server')}}};"
          f"SERVER={env['DB_SERVER']},{env.get('DB_PORT', '1433')};DATABASE={env['DB_NAME']};"
          f"UID={env['DB_USER']};PWD={env['DB_PASSWORD']};Encrypt=yes;TrustServerCertificate=no;"
          "ApplicationIntent=ReadOnly;")
    cn = pyodbc.connect(cs, timeout=30, readonly=True)   # timeout: login; cn.timeout: per query
    cn.timeout = 180
    return cn


def inspect(env, vcn):
    """Find where one voyage's berth times (alongside, loading commenced/completed), drafts and
    documents live: every table with a VCN-like column, with its non-empty values for this voyage.
    Read-only. Writes inspect_<vcn>.txt next to this script."""
    import pyodbc
    s = env.get("DB_SCHEMA", "IPORTMAN")
    out = [f"Voyage {vcn}, schema {s}, {datetime.now():%Y-%m-%d %H:%M}"]
    with connect(env) as cn:
        cn.timeout = 60
        cur = cn.cursor()
        cur.execute("""SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
                       WHERE TABLE_SCHEMA = ? AND (COLUMN_NAME LIKE '%VCN%' OR COLUMN_NAME = 'DOC_NO')
                         AND DATA_TYPE IN ('varchar', 'nvarchar', 'char', 'nchar')
                       ORDER BY TABLE_NAME""", s)
        for table, col in cur.fetchall():
            try:
                cur.execute(f"SELECT TOP 3 * FROM [{s}].[{table}] WITH (NOLOCK) WHERE [{col}] = ?", vcn)
                cols, rows = [c[0] for c in cur.description], cur.fetchall()
            except pyodbc.Error as e:
                out.append(f"\n## {table}: skipped ({str(e)[:100]})")
                continue
            if not rows:
                continue
            out.append(f"\n## {table}  (matched on {col}, first {len(rows)} row(s))")
            for i, r in enumerate(rows):
                for c, v in zip(cols, r):
                    if v not in (None, "") and not isinstance(v, (bytes, bytearray)):
                        out.append(f"  [{i}] {c} = {str(jsonable(v))[:120]}")
    path = Path(__file__).with_name("inspect_" + re.sub(r"[^A-Za-z0-9]+", "_", vcn) + ".txt")
    path.write_text("\n".join(out), encoding="utf-8")
    print(f"{len([l for l in out if l.startswith(chr(10))])} tables mention {vcn}; written to {path}")


def fetch_rows(env):
    with connect(env) as cn:
        cur = cn.cursor()
        cur.execute(QUERY.format(s=env.get("DB_SCHEMA", "IPORTMAN")))
        cols = [c[0] for c in cur.description]
        return [{c: jsonable(v) for c, v in zip(cols, r)} for r in cur.fetchall()]


def push(env, rows, path="/api/mbc/jaigarh-feed"):
    req = urllib.request.Request(
        env["PORTMAN_URL"].rstrip("/") + path,
        data=json.dumps(rows).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + env["PORTMAN_API_KEY"]})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:   # never hang the scheduled task
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"PORTMAN said HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None


def main():
    env = load_env(Path(__file__).with_name(".env"))
    if "--inspect" in sys.argv:
        return inspect(env, sys.argv[sys.argv.index("--inspect") + 1])
    rows = fetch_rows(env)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if "--dry-run" in sys.argv:
        with_bocg = [r for r in rows if r.get("BOCG_NUM")]
        print(f"{stamp} {len(rows)} rows, {len(with_bocg)} with a BOCG no. (dry run, nothing sent)")
        for r in rows[:5] + with_bocg[:3]:
            print(json.dumps(r))
        return
    if not rows:
        print(f"{stamp} no loadings in the last 30 days, nothing sent")
        return
    print(f"{stamp} sent {len(rows)} rows: {push(env, rows)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001  - one line in the scheduler log, non-zero exit
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} FAILED: {e}", file=sys.stderr)
        sys.exit(1)
