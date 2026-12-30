"""Jaigarh -> PORTMAN voyage watcher for RP04 (Jaigarh Sail Planner). Runs on the Jaigarh server.

Every POLL_SECONDS it reads every Dharamtar-bound MBC voyage that is open (registered or arrived,
not yet sailed) or sailed in the last 3 days, and POSTs them to PORTMAN's /api/rp04/jaigarh-voyages.
On start and once a day it also sends the last 180 days of sailed voyages, from which PORTMAN works
out the stay medians. The full set is re-sent each cycle, not "changed since": iPortman does not
touch MODIFIED_DATE when ATA is entered, so a change marker would miss arrivals.

Same folder, .env and feed key as feed.py (PORTMAN_API_KEY, scope "Jaigarh MBC Feed"). Optional:
POLL_SECONDS=60 in .env. feed.py keeps running on its own schedule; this file does not replace it.

Test:     python watch.py --dry-run     (one read, prints what would be sent, sends nothing)
          python watch.py --once        (one live push, then exit)
Service:  nssm install PortmanJaigarhWatch "C:\\Python312\\python.exe" "C:\\path\\to\\watch.py"
          nssm set PortmanJaigarhWatch AppDirectory "C:\\path\\to"
          nssm set PortmanJaigarhWatch AppStdout "C:\\path\\to\\logs\\watch.log"
          nssm set PortmanJaigarhWatch AppStderr "C:\\path\\to\\logs\\watch.log"
          nssm set PortmanJaigarhWatch AppRotateFiles 1
          nssm set PortmanJaigarhWatch AppRotateBytes 5000000
          nssm set PortmanJaigarhWatch AppExit Default Restart
          nssm start PortmanJaigarhWatch
It never exits on an error: it logs one line, waits (doubling up to 5 min) and tries again.
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from feed import connect, jsonable, load_env, push

PATH = "/api/rp04/jaigarh-voyages"
LIVE = ("((v.ATD IS NULL AND COALESCE(v.ATA, v.ETA, v.CREATED_DATE) >= DATEADD(DAY, -7, GETDATE()))"
        " OR v.ATD >= DATEADD(DAY, -3, GETDATE()))", 10)
HISTORY = ("v.ATD >= DATEADD(DAY, -180, GETDATE())", 190)

# Grade comes from the stockyard log, which Jaigarh enters after the MBC sails: blank while it is
# still there. Registration cargo (Coal / Iron Ore, planned tonnes) exists from registration on.
QUERY = """
WITH G AS (
    SELECT l.VCN_NUM, l.CRGO_NAME,
           ROW_NUMBER() OVER (PARTITION BY l.VCN_NUM ORDER BY SUM(ISNULL(l.OUT_WGHT, 0)) DESC) AS rn
    FROM {s}.POS_TCM_T_STCKYRD_LOG l WITH (NOLOCK)
    WHERE l.OPR_TYP_NAME = 'Load' AND ISNULL(l.STATUSNAME, '') NOT LIKE '%Cancel%'
      AND COALESCE(l.OUT_DT, l.IN_DT) >= DATEADD(DAY, -{days}, GETDATE())
    GROUP BY l.VCN_NUM, l.CRGO_NAME
)
SELECT v.DOC_NO, v.VSL_NAME, v.STATUSNAME, v.CREATED_DATE, v.ETA, v.ATA, v.ATD, v.TENTIVE_BRTH_NAME,
       v.ARVL_DRAFT_FWD, v.ARVL_DRAFT_AFT, v.DEPRTR_DRAFT_FORE, v.DEPRTR_DRAFT_AFT,
       c.CARGO, c.PLANNED_QTY, g.CRGO_NAME AS GRADE,
       t.BRTHNG_DT, t.VSL_OPR_CMMNCMNT_DT, t.VCD, t.CUMMLTVE_LDD_QTY
FROM {s}.POS_MAR_T_VOYG_REGSTON_VSL v WITH (NOLOCK)
OUTER APPLY (SELECT STRING_AGG(x.CRGO_NAME, ', ') AS CARGO, SUM(x.TOT_QTY) AS PLANNED_QTY
             FROM {s}.POS_MAR_T_VOYG_REGSTON_VSL_CRGO x WITH (NOLOCK)
             WHERE x.VOYG_REGSTON_UID = v.VOYG_REGSTON_UID) c
LEFT JOIN G g ON g.VCN_NUM = v.DOC_NO AND g.rn = 1
LEFT JOIN {s}.POS_TCM_T_VSL_TALLY t WITH (NOLOCK) ON t.VCN_NUM = v.DOC_NO
WHERE v.PRT_OF_DEPRTR_NAME = 'DHARAMTAR' AND ISNULL(v.STATUSNAME, '') NOT LIKE '%Cancel%' AND {where}
"""


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def fetch(env, scope):
    where, days = scope
    cn = connect(env)
    try:
        cur = cn.cursor()
        cur.execute(QUERY.format(s=env.get("DB_SCHEMA", "IPORTMAN"), where=where, days=days))
        cols = [c[0] for c in cur.description]
        return [{c: jsonable(v) for c, v in zip(cols, r)} for r in cur.fetchall()]
    finally:
        cn.close()


def send(env, rows):
    got = 0
    for i in range(0, len(rows), 500):
        got += push(env, rows[i:i + 500], PATH).get("received", 0)
    return got


def main():
    env = load_env(Path(__file__).with_name(".env"))
    if "--dry-run" in sys.argv:
        rows = fetch(env, LIVE)
        log(f"{len(rows)} live voyages, {sum(1 for r in rows if r['ATA'] and not r['ATD'])} at Jaigarh "
            "(dry run, nothing sent)")
        for r in rows[:5]:
            print(json.dumps(r))
        return
    if "--once" in sys.argv:
        return log(f"sent {send(env, fetch(env, LIVE))} live voyages")
    poll = int(env.get("POLL_SECONDS", "60"))
    history_at, wait, last = 0.0, poll, None
    log(f"watching every {poll}s")
    while True:
        if time.time() - history_at > 86400:
            try:
                log(f"history: sent {send(env, fetch(env, HISTORY))} sailed voyages (180 days)")
                history_at = time.time()
            except Exception as e:  # noqa: BLE001 - never let history block the live feed
                log(f"history FAILED (retry in 1 h): {e}")
                history_at = time.time() - 86400 + 3600
        try:
            n = send(env, fetch(env, LIVE))
            if n != last:  # one line per change in count, not 1440 identical lines a day
                log(f"live: sent {n} voyages")
                last = n
            wait = poll
        except Exception as e:  # noqa: BLE001 - a service must outlive DB / network hiccups
            wait = min(wait * 2, 300)
            log(f"FAILED (retry in {wait}s): {e}")
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:  # nssm stop sends Ctrl+C
        log("stopped")
