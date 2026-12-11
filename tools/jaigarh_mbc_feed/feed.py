"""Jaigarh -> PORTMAN MBC feed. Runs on the Jaigarh server (which can reach the Jaigarh Azure SQL MI).

Reads the last 30 days of loadings from the Jaigarh port system and POSTs them to PORTMAN's
/api/mbc/jaigarh-feed. PORTMAN stages them; MBC01 "From Jaigarh" imports them with one click.
Re-sending the same voyages is safe: PORTMAN updates its staged copy until the voyage is imported.

Setup (once):  pip install pyodbc ; copy .env.example to .env next to this file and fill it in.
Run:           python feed.py            (push)
               python feed.py --dry-run  (query only, print what would be sent)
Schedule:      Windows Task Scheduler, every 15 minutes:  python C:\\path\\to\\feed.py
Exit code is 0 on success, 1 on any failure, so the scheduler's history shows failed runs.
"""
import json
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
        CASE WHEN LD.VSL_NAME LIKE '%JSW%GAD%' THEN 'MBC' ELSE 'Other' END AS VesselKind
FROM LD
LEFT JOIN {s}.POS_MAR_T_VOYG_REGSTON_VSL v WITH (NOLOCK) ON v.DOC_NO = LD.VCN_NUM
LEFT JOIN {s}.POS_TCM_T_VSL_TALLY t WITH (NOLOCK) ON t.VCN_NUM = LD.VCN_NUM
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


def fetch_rows(env):
    import pyodbc
    cs = (f"DRIVER={{{env.get('DB_DRIVER', 'ODBC Driver 18 for SQL Server')}}};"
          f"SERVER={env['DB_SERVER']},{env.get('DB_PORT', '1433')};DATABASE={env['DB_NAME']};"
          f"UID={env['DB_USER']};PWD={env['DB_PASSWORD']};Encrypt=yes;TrustServerCertificate=no;"
          "ApplicationIntent=ReadOnly;")
    with pyodbc.connect(cs, timeout=30, readonly=True) as cn:   # timeout: login; cn.timeout: query
        cn.timeout = 180
        cur = cn.cursor()
        cur.execute(QUERY.format(s=env.get("DB_SCHEMA", "IPORTMAN")))
        cols = [c[0] for c in cur.description]
        return [{c: jsonable(v) for c, v in zip(cols, r)} for r in cur.fetchall()]


def push(env, rows):
    req = urllib.request.Request(
        env["PORTMAN_URL"].rstrip("/") + "/api/mbc/jaigarh-feed",
        data=json.dumps(rows).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + env["PORTMAN_API_KEY"]})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:   # never hang the scheduled task
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"PORTMAN said HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None


def main():
    env = load_env(Path(__file__).with_name(".env"))
    rows = fetch_rows(env)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if "--dry-run" in sys.argv:
        print(f"{stamp} {len(rows)} rows (dry run, nothing sent)")
        for r in rows[:5]:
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
