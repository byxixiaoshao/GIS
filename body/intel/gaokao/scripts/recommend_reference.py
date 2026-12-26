#!/usr/bin/env python3
"""推荐参考层 v2（专业级接入 + 选科/专业组硬过滤 + 细分冲稳保 + 特殊类型单列）。

用户 2026-12-22（暂不批准解锁，仅"院校最低投档线参考样例"）：
1. 选科/专业组硬过滤：河北新高考院校专业组（需 major_group，空→blocked）；山东专业(类)+学校（需 subject_req，缺→degraded）。缺字段不得进冲稳保。
2. 推荐粒度：山东输出专业(类)+学校；河北输出院校专业组（major_score 专业级接入；专业组缺→blocked 原因）。
3. 特殊类型隔离：中外合作/较高收费/预科/民族班/定向/独立学院/分校 单列标记，不混普通批冲稳保。
4. 细分冲稳保：大冲<0.6 / 小冲0.6-0.9 / 稳0.9-1.1 / 保1.1-1.5 / 垫>1.5（位次差+风险等级）；保底防假保底（高收费/民办/计划少）。
5. 缺少年份：取最近 3 个可用年（不跨年硬补），输出实际参与年份；不足 3 个可用年 degraded。
6. 证据：data_year（数据年份）与 fetched_at/as_of（抓取时间）分开；每行 source_url/evidence_id/data_quality/批次/选科/专业组/省代码状态。
7. 山东/湖北/青海/广东维持"待考试院核实"（不显示正式省代码）；无码/独立候选/未确认只查询不作正式推荐。
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest import db as dbm

DISCLAIMER = ("数据源 GaokaoCompass-11M（MIT，仅供参考，未经逐条核验）；官方字段为第三方聚合官方名单（掌上高考），"
              "非教育部直连；省报考代码以省考试院官方为准，unmapped/待考试院核实 不作为正式代码；"
              "选科/专业组以省考试院最新发布为准（数据源 major_group 缺失，河北专业组候选 blocked）；"
              "本输出为院校最低投档线参考样例，不构成报考建议，禁止据此直接填报。")
PRIORITY = ("山东", "湖北", "青海", "广东")
# 数据集溯源：evidence.source_url 入库未持久化（全空）→ 标 dataset 级溯源，禁止伪行级 URL
DATASET_NAME = "GaokaoCompass-11M"
# 新高考院校专业组省份（需 major_group）；专业(类)+学校省份（需 subject_req，专业组不适用）
NEW_GROUP_PROV = ("河北", "北京", "天津", "江苏", "广东", "湖北", "湖南", "重庆", "福建", "辽宁")
PROF_SCHOOL_PROV = ("山东", "浙江")
# 特殊类型标记（major_note / 名称）
SPECIAL_NOTE_KW = ("中外合作", "高收费", "较高收费", "预科", "民族", "定向", "合作办学", "较高学费", "威海校区", "苏州校区", "珠海校区", "深圳校区")
# 普通批次名（含这些 → 普通批）
NORMAL_KW = ("本科批", "本科一批", "普通类一段", "普通类", "普通批", "本科二批")


def _is_special_batch(batch: str) -> bool:
    """判断批次是否特殊类型：提前/专项/特殊类型/艺体，或非普通批名。"""
    b = batch or ""
    if any(k in b for k in ("提前", "专项", "特殊类型", "艺体")):
        return True
    return not any(k in b for k in NORMAL_KW)


def _is_special_note(note: str, name: str) -> bool:
    """判断专业备注/名称是否含特殊类型标记（中外合作/高收费/预科等）。"""
    txt = f"{note or ''}|{name or ''}"
    return any(k in txt for k in SPECIAL_NOTE_KW)


def _parse_subjects(req: str):
    """解析选科要求（中文格式）：'物理、化学(2科必选)' → {物理,化学}；'物化生(3科必选)' → {物理,化学,生物}；
    '物理必选' → {物理}；'物理,化学' → {物理,化学}。"""
    txt = re.sub(r"[（(].*?[)）]", "", req or "")  # 去 (2科必选)
    txt = txt.replace("必选", "").replace("不限", "").replace("任选", "")
    parts = re.split(r"[、,，/]", txt)
    out = set()
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if p == "物化生":
            out.update(["物理", "化学", "生物"])
        elif p in ("政史地", "史地政"):
            out.update(["政治", "历史", "地理"])
        elif p in ("物化地", "地物化"):
            out.update(["物理", "化学", "地理"])
        elif p in ("化生政", "生化政"):
            out.update(["化学", "生物", "政治"])
        else:
            out.add(p)
    return out


def _subject_match(req, user):
    """选科匹配：候选必选科目 ⊆ 用户选科；'不限' → 任意；缺 req → None（degraded）。"""
    if not req:
        return None
    req = req.strip()
    if req in ("不限", "不限选科", "无"):
        return True
    reqs = _parse_subjects(req)
    if not reqs:
        return None  # 无法解析（缺/异常）
    user_set = set(s.strip() for s in user if s.strip())
    return all(s in user_set for s in reqs)


def _band_detail(cand_rank, univ_rank):
    """位次比 → (档位, 风险)：<0.6 大冲/高，<0.9 小冲/中，<=1.1 稳/低，<=1.5 保/低，>1.5 垫/低。"""
    if not cand_rank or not univ_rank:
        return ("unknown", "未知")
    ratio = univ_rank / cand_rank
    if ratio < 0.6:
        return ("大冲", "高")
    if ratio < 0.9:
        return ("小冲", "中")
    if ratio <= 1.1:
        return ("稳", "低")
    if ratio <= 1.5:
        return ("保", "低")
    return ("垫", "低")


def _aggregate(items):
    """三口径聚合：院校数 / 专业组数 / 专业条目数（去重，避免用上千条列表冒充推荐）。"""
    univs = {it["university"] for it in items}
    groups = {(it["university"], it.get("major_group") or it["major"]) for it in items}
    entries = {(it["university"], it["major"]) for it in items}
    return {"院校数": len(univs), "专业组数": len(groups), "专业条目数": len(entries)}


def _query_major_rows(con, province, year, category, score, span):
    """专业级查询（major_score，专业/专业组粒度 + 证据 join）。返回原始行列表。"""
    return con.execute(
        """SELECT u.university_name, mm.major_name, ms.min_score, ms.min_rank, ms.subject_req,
                  ms.major_note, ms.batch, ms.evidence_id, ms.source, ms.as_of, ms.data_quality,
                  ms.year AS data_year, ms.major_group, u.national_code, u.tier, u.level_official,
                  COALESCE(cm.status, 'unmapped') AS code_status, e.source_url, e.fetched_at,
                  ms.major_code, e.row_digest, e.dataset
           FROM major_score_norm ms
           JOIN university u ON u.id=ms.university_id
           JOIN major mm ON mm.major_id=ms.major_id
           LEFT JOIN code_map cm ON cm.province=ms.province AND cm.year=ms.year
                 AND cm.university_name=u.university_name
           LEFT JOIN evidence e ON e.evidence_id=ms.evidence_id
           WHERE ms.province=? AND ms.year=? AND ms.category=? AND ms.min_score BETWEEN ? AND ?
             AND u.whitelist=1 AND u.tier IN ('本科主校', '专科主校')
           ORDER BY ms.min_score DESC""",
        (province, year, category, score - span, score + span)).fetchall()


def _preload_maps(con, province, year, category):
    """预加载 score_range + plan（避免 N+1 慢查询）。返回 (sr_dict, plan_dict)。"""
    sr_dict = {r[0]: r[1] for r in con.execute(
        "SELECT score, cumulative_count FROM score_range WHERE province=? AND year=? AND category=?",
        (province, year, category))}
    plan_dict = {r[0]: r[1] for r in con.execute(
        "SELECT major_code, COALESCE(SUM(plan_count), 0) FROM plan_norm WHERE province=? AND year=? GROUP BY major_code",
        (province, year))}
    return sr_dict, plan_dict


def _process_rows(rows, province, year, category, subjects, cand_rank,
                  sr_dict, plan_dict, need_group, need_subject):
    """逐行处理：证据强制 / 代码门禁 / 特殊类型隔离 / 选科专业组硬过滤 / 位次分档 / 假保底防。

    返回 {specials, blocked_rows, bands, degraded, rank_stat}（逐字搬移原主循环）。
    """
    specials, blocked_rows = [], []
    bands = {"大冲": [], "小冲": [], "稳": [], "保": [], "垫": [], "unknown": []}
    degraded = []
    rank_stat = {"rank_corrected": 0, "ok": 0, "rank_unavailable": 0}

    for (name, major, ms, mr, req, note, batch, eid, src, asof, dq, data_year, mgrp,
         nat, tier, lvl, cs, surl, fetched, major_code, row_digest, dataset) in rows:
        # 6. source_url：evidence.source_url 空（行级文件 URL 入库未持久化）→ dataset 级溯源（禁止伪行级 URL）
        if not surl:
            surl = None
        # 7. 证据强制（dataset/row_digest/evidence_id/data_year/fetched_at；source_url 缺失→dataset 级溯源）
        missing = [k for k, v in (("evidence_id", eid), ("source", src), ("as_of", asof),
                                  ("batch", batch), ("code_status", cs), ("data_quality", dq),
                                  ("row_digest", row_digest), ("dataset", dataset), ("data_year", data_year)) if not v]
        if missing:
            blocked_rows.append({"university": name, "major": major, "score": ms, "missing": missing})
            continue
        # 5. 代码门禁（PRIORITY unmapped → 待考试院核实，方向参考）
        code_ok = cs == "mapped"
        if province in PRIORITY and cs == "unmapped":
            cs = "待考试院核实"
            code_ok = False
        item = {"university": name, "major": major, "score": ms, "batch": batch,
                "evidence_id": eid, "source": src, "as_of": asof, "fetched_at": fetched,
                "source_url": surl, "data_quality": dq, "data_year": data_year,
                "subject_req": req, "major_group": mgrp, "national_code": nat,
                "tier": tier, "level": lvl, "code_status": cs, "code_ok": code_ok,
                "major_note": note, "university_name": name,
                "row_digest": row_digest, "dataset": dataset or DATASET_NAME,
                "source_trace": ("行级 URL 未持久化，dataset 级溯源" if not surl else "行级 URL")}
        # 3. 特殊类型隔离（中外合作/高收费/预科/民族/定向/独立学院/分校）
        if _is_special_note(note, name) or _is_special_batch(batch) or tier == "独立学院":
            specials.append(item)
            continue
        # 1. 选科/专业组硬过滤
        #   - 新高考专业组省份：需 major_group（空 → blocked，缺专业组字段）
        #   - 专业(类)+学校省份：需 subject_req（缺 → degraded）
        if need_group and not mgrp:
            degraded.append({**item, "reason": "缺专业组字段（数据源未提供），院校专业组候选 blocked，仅院校线参考"})
            continue
        sm = _subject_match(req, subjects)
        if need_subject and sm is None:
            degraded.append({**item, "reason": "缺选科要求（subject_req），专业(类)+学校候选 degraded"})
            continue
        if sm is False:
            continue  # 选科不符，过滤
        # 2. 位次（score_range，预加载）
        usr = sr_dict.get(ms)
        if not usr or dq == "rank_unavailable":
            rank_stat["rank_unavailable"] += 1
            item["rank"] = None
            item["degraded_reason"] = "缺一分一段匹配，位次不可信（仅分数段参考）"
            bands["unknown"].append(item)
            continue
        univ_rank = usr
        item["rank"] = univ_rank
        item["rank_source"] = f"score_range {province}/{year}/{category} 分数={ms} → 位次={univ_rank}"
        if dq == "rank_corrected":
            rank_stat["rank_corrected"] += 1
        else:
            rank_stat["ok"] += 1
        b, risk = _band_detail(cand_rank, univ_rank)
        item["band"] = b
        item["risk"] = risk
        item["rank_diff"] = univ_rank - cand_rank
        item["ratio"] = round(univ_rank / cand_rank, 3) if cand_rank else None
        # 4. 假保底防（保/垫档：高收费/民办/计划少）
        if b in ("保", "垫"):
            if "民办" in (name or "") or "高收费" in (note or ""):
                item["fake_safety_warn"] = "高收费/民办，非真保底"
            else:
                plan_n = plan_dict.get(major_code)
                if plan_n is not None and plan_n <= 2:
                    item["fake_safety_warn"] = f"招生计划极少({plan_n})，防假保底"
        bands[b].append(item)

    return {"specials": specials, "blocked_rows": blocked_rows, "bands": bands,
            "degraded": degraded, "rank_stat": rank_stat}


def _college_lines(con, province, year, category, score, span):
    """院校最低投档线参考（score 表，粒度粗/缺专业组，仅参考不作推荐）。返回列表。"""
    cl = con.execute(
        """SELECT u.university_name, s.score_value, s.rank_value, s.batch, s.subject_req,
                  s.evidence_id, s.source, s.as_of, s.data_quality, u.tier,
                  COALESCE(cm.status, 'unmapped') AS code_status
           FROM score_norm s JOIN university u ON u.id=s.university_id
           LEFT JOIN code_map cm ON cm.province=s.province AND cm.year=s.year
                 AND cm.university_name=u.university_name
           WHERE s.province=? AND s.year=? AND s.category=? AND s.score_value BETWEEN ? AND ?
             AND u.whitelist=1 AND u.tier IN ('本科主校', '专科主校')
           ORDER BY s.score_value DESC LIMIT 10""",
        (province, year, category, score - span, score + span)).fetchall()
    return [
        {"university": r[0], "score": r[1], "rank": r[2], "batch": r[3], "subject_req": r[4],
         "evidence_id": r[5], "source": r[6], "as_of": r[7], "data_quality": r[8], "tier": r[9],
         "code_status": ("待考试院核实" if (province in PRIORITY and r[10] == "unmapped") else r[10])}
        for r in cl]


def _recent_years(con, province):
    """缺少年份：最近 3 个可用年（不跨年硬补）。返回可用/缺失/近3/降级/规则。"""
    avail = [r[0] for r in con.execute(
        "SELECT DISTINCT year FROM score_norm WHERE province=? ORDER BY year", (province,))]
    recent = [y for y in avail if y >= 2023][-3:]
    return {"available_years": avail,
            "missing_years": [y for y in range(2017, 2026) if y not in avail],
            "used_recent_years": recent,
            "degraded_recent": len(recent) < 3,
            "recent_rule": "最近 3 个可用年（不跨年硬补）；不足 3 个可用年 degraded"}


def recommend(con, province, year, category, score, subjects=("物理", "化学"), span=20):
    """推荐参考层 v2：位次映射 + 选科/专业组硬过滤 + 冲稳保细分 + 特殊类型隔离 + 缺证据/缺位次 fail-closed。

    返回结构化 out：位次(score_range)映射、选科匹配、专业组硬门禁(河北 blocked)、
    冲稳保分档、特殊类型单列、缺证据 blocked_rows、位次降级 unknown、院校线参考(不作推荐)。
    """
    out = {"province": province, "year": year, "category": category, "score": score,
           "subjects": list(subjects), "disclaimer": DISCLAIMER, "hard_gates": [],
           "unlocked": False,
           "level": "参考层（未解锁，禁止正式推荐；仅院校最低投档线参考样例）"}

    # 考生位次（score_range）
    sr = con.execute(
        "SELECT cumulative_count FROM score_range WHERE province=? AND year=? AND category=? AND score=?",
        (province, year, category, score)).fetchone()
    if not sr:
        out["hard_gates"].append({"gate": "cand_rank", "status": "blocked",
                                  "reason": f"考生位次缺一分一段 {province}/{year}/{category} 分数={score}"})
        return out
    cand_rank = sr[0]
    out["cand_rank"] = cand_rank
    out["rank_source"] = f"score_range {province}/{year}/{category} 分数={score} → 位次={cand_rank}"

    # 专业级查询（major_score，专业/专业组粒度 + 证据 join）
    rows = _query_major_rows(con, province, year, category, score, span)

    # 预加载 score_range + plan（避免 N+1 慢查询）
    sr_dict, plan_dict = _preload_maps(con, province, year, category)

    need_group = province in NEW_GROUP_PROV
    need_subject = province in PROF_SCHOOL_PROV

    proc = _process_rows(rows, province, year, category, subjects, cand_rank,
                         sr_dict, plan_dict, need_group, need_subject)
    out["specials"] = proc["specials"]
    out["bands"] = proc["bands"]
    out["degraded"] = proc["degraded"]
    out["blocked_rows"] = proc["blocked_rows"]
    out["rank_stat"] = proc["rank_stat"]
    # 2. 河北永久阻断：缺 major_group → 置顶警告 + 仅院校线参考（专业级/专业组级全部 blocked）
    if need_group:
        out["blocked_warning"] = {"status": "blocked",
            "reason": (f"{province} 缺专业组字段（major_group，数据源未入库），专业级/专业组级全部 blocked；"
                        "仅院校线参考（非推荐）；补省考试院/阳光高考专业组数据前不得解锁")}
    # 三口径聚合（各档去重）
    out["band_aggregate"] = {b: _aggregate(proc["bands"][b]) for b in proc["bands"]}

    # 院校最低投档线参考（score 表，粒度粗/缺专业组，仅参考不作推荐）
    out["college_lines"] = _college_lines(con, province, year, category, score, span)

    # 5. 缺少年份：最近 3 个可用年（不跨年硬补）
    out.update(_recent_years(con, province))
    if not rows:
        out["low_coverage"] = {"status": "提示",
                               "reason": (f"{province}/{year}/{category} 分数段[{score - span},{score + span}] "
                                          "无白名单本科主校/专科主校专业级数据，建议扩大范围或参考专科职院")}
    return out

def run():
    """CLI 样例：河北物理类/山东综合各跑一档推荐并打印（仅供开发者自查）。"""
    con = dbm.connect()
    dbm.init_db(con)
    for prov, cat, sc, subs in [("河北", "物理类", 600, ("物理", "化学")),
                                ("山东", "综合", 580, ("物理", "化学"))]:
        r = recommend(con, prov, 2025, cat, sc, subs)
        print(f"\n=== {prov} {r['year']} {cat} {sc} 分（选科 {r['subjects']}）{r['level']} ===")
        if r.get("blocked_warning"):
            print(f"  ⚠️ [永久阻断] {r['blocked_warning']['reason']}")
        print(f"  考生位次: {r.get('cand_rank')}（{r.get('rank_source', '')}）")
        print(f"  rank 统计: corrected={r['rank_stat']['rank_corrected']} ok={r['rank_stat']['ok']} "
              f"rank_unavailable={r['rank_stat']['rank_unavailable']}")
        print(f"  可用年份: {r['available_years']} | 缺失: {r['missing_years']}（不补造） | "
              f"近3可用年: {r['used_recent_years']}（{r['recent_rule']}）degraded={r['degraded_recent']}")
        for band in ("大冲", "小冲", "稳", "保", "垫"):
            items = r["bands"].get(band, [])
            agg = r["band_aggregate"].get(band, {})
            print(f"  [{band}] 三口径: 院校数={agg.get('院校数', 0)} 专业组数={agg.get('专业组数', 0)} "
                  f"专业条目数={agg.get('专业条目数', 0)}（去重；仅展示前 5，全量 {len(items)} 条）")
            for it in items[:5]:
                print(f"    {it['university']} | {it['major']} | {it['score']}分/位次{it['rank']} | "
                      f"差{it.get('rank_diff', '')} | {it['risk']} | {it['batch']} | "
                      f"选科={it['subject_req']} | 专业组={it['major_group']} | {it['code_status']}")
                print(f"      data_year={it['data_year']} fetched_at={it['fetched_at']} dq={it['data_quality']} "
                      f"evidence_id={it['evidence_id']} dataset={it['dataset']} row_digest={str(it.get('row_digest', ''))[:20]} "
                      f"溯源={it['source_trace']}")
                if it.get("fake_safety_warn"):
                    print(f"      [假保底警示] {it['fake_safety_warn']}")
        if r["bands"].get("unknown"):
            print(f"  [rank_unavailable 降级] {len(r['bands']['unknown'])} 条（仅分数段参考）")
        if r["degraded"]:
            print(f"  [degraded/blocked 选科专业组] {len(r['degraded'])} 条:")
            seen = set()
            for it in r["degraded"][:10]:
                k = it["reason"]
                if k in seen:
                    continue
                seen.add(k)
                print(f"    {it['university']} | {it['major']} | {it['score']}分 | {it['reason']}")
        if r["specials"]:
            print(f"  [特殊类型单列] {len(r['specials'])} 条（不混普通批冲稳保）:")
            for it in r["specials"][:10]:
                print(f"    {it['university']} | {it['major']} | {it['score']}分 | {it['batch']} | "
                      f"备注={it.get('major_note', '')[:30]}")
        if r["blocked_rows"]:
            print(f"  [blocked 缺证据] {len(r['blocked_rows'])} 条: {r['blocked_rows'][:5]}")
        if r["college_lines"]:
            print(f"  [院校线参考·不作推荐] {len(r['college_lines'])} 条（score 表，缺专业组/粒度粗，仅参考）:")
            for it in r["college_lines"][:10]:
                print(f"    {it['university']} | {it['score']}分/位次{it['rank']} | {it['batch']} | "
                      f"选科={it['subject_req']} | {it['code_status']} | dq={it['data_quality']}")
        if r.get("low_coverage"):
            print(f"  [提示] {r['low_coverage']['reason']}")
        print(f"  [参考层未解锁] 标识: {r['unlocked']}（False=未解锁，禁止正式推荐）")
        print(f"  免责: {r['disclaimer']}")


if __name__ == "__main__":
    run()
