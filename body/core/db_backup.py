"""SQLite 快照备份（VACUUM INTO，一致性快照 + 保留 N 份 + 过期清理）。

替代全量 tar.gz 备份：`VACUUM INTO` 生成一致性快照（不锁库、去碎片压缩），
按日期落 `data/snapshots/<dbname>_YYYYMMDD.db`，保留最近 KEEP 份（默认 7），
超期自动删除，空间有上限。失败不影响主库（fail-open，记录日志）。

后台每日 1 次（`_run_daily_backup` daemon 循环）；也可手动调用 `_backup_snapshot()`。
"""
from __future__ import annotations

import glob
import logging
import os
import re
import sqlite3
import time

log = logging.getLogger("db_backup")

# body/core/db_backup.py -> workspace 根（上三级）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(ROOT, "data")
SNAP_DIR = os.path.join(DATA_DIR, "snapshots")

# 保留最近 N 份快照（超期自动删除，空间有上限）
KEEP = 7

# 主库快照集：data/*.db 中参与快照的主库。
# 排除：gaokao.db（3.5GB 参考库，快照会翻倍）、gaokao_webapp.db（空）、
#       scheduler_state.db（瞬态状态，无快照价值）。其余运营主库全量。
MAIN_DBS = [
    "stock.db", "tools.db", "news.db", "jobs.db", "macro.db", "trade.db",
    "fx.db", "fund.db", "gold_minute.db", "cache.db", "shared.db",
    "policy.db", "matrix.db", "commodities.db",
]


def _snapshot_path(dbname: str, stamp: str | None = None) -> str:
    """快照目标路径：data/snapshots/<dbname>_<YYYYMMDD>.db。"""
    stamp = stamp or time.strftime("%Y%m%d")
    return os.path.join(SNAP_DIR, "%s_%s.db" % (dbname, stamp))


def _prune_snapshots() -> int:
    """每库保留最近 KEEP 个日期快照（`<dbname>_YYYYMMDD.db`），删除更旧；返回删除数。

    按库+日期裁剪：同库同日期一份（VACUUM INTO 覆盖写），故每库最多 KEEP 份，
    总上限 = KEEP × 库数（有界，不无限堆叠）。第 KEEP+1 个日期生成时删最旧 1 份。
    """
    by_db: dict = {}
    for f in glob.glob(os.path.join(SNAP_DIR, "*.db")):
        m = re.search(r"(.+)_(\d{8})\.db$", os.path.basename(f))
        if not m:
            continue
        dbname, datestr = m.group(1), m.group(2)
        by_db.setdefault(dbname, []).append((datestr, f))
    removed = 0
    for dbname, items in by_db.items():
        items.sort(key=lambda x: x[0], reverse=True)  # 日期倒序（新→旧）
        for datestr, f in items[KEEP:]:
            try:
                os.remove(f)
                removed += 1
                log.info("删除过期快照: %s", os.path.basename(f))
            except Exception as e:
                log.warning("删除快照 %s 失败（fail-open）: %s", f, e)
    return removed


def _backup_snapshot(db_paths: list[str] | None = None) -> dict:
    """对主库执行 VACUUM INTO 一致性快照；保留 KEEP 份；失败不影响主库（fail-open）。

    db_paths 缺省用 MAIN_DBS（data/ 下主库）。返回 {dbname: {ok, path|error}}。
    单库失败仅记录并继续（fail-open），不中断其余库。
    """
    os.makedirs(SNAP_DIR, exist_ok=True)
    paths = db_paths or [os.path.join(DATA_DIR, n) for n in MAIN_DBS]
    results: dict = {}
    for db in paths:
        if not os.path.exists(db):
            continue
        dbname = os.path.splitext(os.path.basename(db))[0]
        dest = _snapshot_path(dbname)
        # VACUUM INTO 要求目标不存在：同日期已存在（当日重跑/多实例）→ 先删，每日覆盖语义。
        if os.path.exists(dest):
            try:
                os.remove(dest)
            except Exception as e:
                log.warning("移除旧快照 %s 失败（fail-open）: %s", dest, e)
        try:
            src = sqlite3.connect(db)
            try:
                # 一致性快照：VACUUM INTO（不锁主库、去碎片压缩），绑定参数防注入
                src.execute("VACUUM INTO ?", (dest,))
            finally:
                src.close()
            results[dbname] = {"ok": True, "path": dest,
                               "size": os.path.getsize(dest)}
        except Exception as e:
            log.warning("快照 %s 失败（fail-open，主库不受影响）: %s", db, e)
            results[dbname] = {"ok": False, "error": str(e)}
    removed = _prune_snapshots()
    results["_pruned"] = removed
    return results


def _run_daily_backup(interval: int = 86400) -> None:
    """后台守护：每日 1 次快照（fail-open，不阻塞调用方）。"""
    while True:
        try:
            _backup_snapshot()
        except Exception as e:
            log.warning("每日快照失败（fail-open）: %s", e)
        time.sleep(interval)


def _start_daily_backup_thread() -> None:
    """启动后台每日快照 daemon 线程（幂等：已运行则不再重复启动）。"""
    import threading
    if any(t.name == "db-snapshot" and t.is_alive() for t in threading.enumerate()):
        return
    t = threading.Thread(target=_run_daily_backup, name="db-snapshot", daemon=True)
    t.start()
    log.info("后台每日快照线程已启动（保留 %d 份）", KEEP)
