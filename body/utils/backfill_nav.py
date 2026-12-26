"""批量预填充所有基金历史净值到 fund_nav（限速，避免东财限流）。"""
import time
import sys
sys.path.insert(0, "/root/workspace/monitor")
from body.core.data_engine import fund_engine as fe

codes = [f["code"] for f in fe.get_snapshot()]
ok = 0
fail = []
for code in codes:
    rows = fe.fetch_nav_history(code, size=500)
    if rows:
        conn = fe.get_conn()
        try:
            fe.upsert_nav_history(conn, code, rows)
            conn.commit()
        finally:
            conn.close()
        ok += 1
    else:
        fail.append(code)
    time.sleep(0.8)
conn = fe.get_conn()
stats = conn.execute(
    "SELECT COUNT(*), COUNT(DISTINCT code), MIN(date), MAX(date) FROM fund_nav"
).fetchone()
print("ok=%d/%d fail=%s" % (ok, len(codes), fail))
print("fund_nav rows=%d codes=%d range=%s~%s" % stats)
