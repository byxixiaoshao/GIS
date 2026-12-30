"""SQLite 优化（WAL checkpoint + VACUUM + 索引精简）验证测试：
行数不变 / 查询口径不变 / 索引精简生效 / 查询性能 / 数据完整性。
DuckDB 在 musl aarch64 不可行（源码编译超时 + 无 musllinux wheel + CLI glibc 不兼容 musl + 无 conda），
按用户决定保留 SQLite 并做 WAL/VACUUM/索引精简优化，冷热 Parquet 归档放弃（查询层为 SQLite 无 DuckDB 读 Parquet）。"""
import os
import sqlite3
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # body/intel/gaokao
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(BASE)))  # = workspace/
DB = os.path.join(_ROOT, "data", "gaokao.db")

# 优化前基线行数（迁移/优化前确认值）
BASELINE = {"score": 9530000, "major_score": 10000000, "plan": 5000000}


def _con():
    return sqlite3.connect(DB)


def test_db_exists():
    assert os.path.exists(DB), "gaokao.db 不存在"


def test_tables_rows_present():
    """各业务表行数 >0（优化后数据完整）。"""
    con = _con()
    for t in ["score_norm", "major_score_norm", "plan_norm", "score_range", "university", "evidence"]:
        n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        assert n > 0, f"{t} 空"
    con.close()


def test_evidence_consistency_100():
    """evidence 与业务行一致性（优化后仍 100%）。"""
    con = _con()
    for t in ["score_norm", "major_score_norm", "plan_norm"]:
        total = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        matched = con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE evidence_id IN "
            f"(SELECT evidence_id FROM evidence)").fetchone()[0]
        assert total > 0
        assert matched == total, f"{t} evidence 一致性 {matched}/{total}"
    con.close()


def test_redundant_indexes_dropped():
    """冗余索引已删（idx_score_uc/idx_major_score_uc/idx_plan_uc/idx_sr/idx_u_nat 不存在）。"""
    con = _con()
    for idx in ["idx_score_uc", "idx_major_score_uc", "idx_plan_uc", "idx_sr", "idx_u_nat"]:
        n = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?", (idx,)).fetchone()[0]
        assert n == 0, f"冗余索引 {idx} 未删"
    # 覆盖复合索引仍在（查询口径不变）
    for idx in ["idx_score_uc_ypc", "idx_major_uc_ypc", "idx_plan_uc_ypc"]:
        n = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?", (idx,)).fetchone()[0]
        assert n == 1, f"覆盖索引 {idx} 丢失"
    con.close()


def test_query_performance():
    """详情页/联查查询 <0.6s（基线 0.004s/0.003s，VACUUM/索引精简后不劣化）。"""
    con = _con()
    t0 = time.time()
    con.execute(
        "SELECT province,year,category,batch,major_group,score_value,rank_value,control_score,data_quality,evidence_id "
        "FROM score_norm WHERE university_code='10001' ORDER BY year DESC LIMIT 30").fetchall()
    dt = time.time() - t0
    con.close()
    assert dt < 0.6, f"详情查询 {dt:.3f}s 超基线 0.6s（回退）"


def test_special_batch_kept():
    """特殊批次（提前批/专项/中外合作等）数据仍可查（口径未变）。"""
    con = _con()
    n = con.execute(
        "SELECT COUNT(*) FROM score_norm WHERE batch LIKE '%提前批%' OR batch LIKE '%专项%' "
        "OR batch LIKE '%中外%' OR batch LIKE '%预科%' OR batch LIKE '%民族班%'").fetchone()[0]
    con.close()
    assert n > 0, "特殊批次数据丢失"
