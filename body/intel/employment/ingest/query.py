"""就业情报检索接口：检索 + 结构化 JSON（供信息栈后续接入）。

全部确定性读取（fail-closed：无匹配 → 空列表，不编造）；口径/缺失字段原样返回。
"""
from . import db as dbm

TABLES = ["policy_events", "industry_trends", "occupation_skills",
          "major_employment", "major_catalog", "major_outcome",
          "occupation_major_map", "recruitment_demand", "regional_industry"]


def _q(conn, table, conds, params, limit):
    """通用查询：表 + where 条件 + 排序 + limit；返回 dict 列表。"""
    where = " AND ".join(conds) if conds else "1=1"
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)]
        order = "COALESCE(publish_date,'') DESC, id DESC" if "publish_date" in cols else "id DESC"
    except Exception:
        order = "id DESC"
    sql = "SELECT * FROM %s WHERE %s ORDER BY %s LIMIT ?" % (table, where, order)
    return [dict(r) for r in conn.execute(sql, params + [limit])]


def _like_cond(cols, kw):
    """关键词模糊匹配（任一列 LIKE）。"""
    if not kw:
        return "1=1", []
    cond = "(" + " OR ".join("%s LIKE ?" % c for c in cols) + ")"
    return cond, ["%%%s%%" % kw] * len(cols)


def search_policy(conn, keyword="", region="", industry="", source="", limit=20000):
    """按 keyword/region/industry/source 检索 policy_events。"""
    conds, params = [], []
    c, p = _like_cond(["title", "summary", "doc_no"], keyword)
    if c != "1=1":
        conds.append(c); params += p
    for col, val in (("region", region), ("industry", industry), ("source", source)):
        if val:
            conds.append("%s LIKE ?" % col); params.append("%%%s%%" % val)
    return _q(conn, "policy_events", conds, params, limit)


def search_industry(conn, industry="", metric="", keyword="", limit=20000):
    """按 industry/metric/keyword 检索 industry_trends。"""
    conds, params = [], []
    for col, val in (("industry", industry), ("metric", metric)):
        if val:
            conds.append("%s LIKE ?" % col); params.append("%%%s%%" % val)
    if keyword:
        conds.append("(summary LIKE ? OR industry LIKE ? OR metric LIKE ?)")
        params += ["%%%s%%" % keyword] * 3
    return _q(conn, "industry_trends", conds, params, limit)


def search_occupation(conn, keyword="", region="", limit=20000):
    conds, params = [], []
    c, p = _like_cond(["occupation", "skill_demand", "category"], keyword)
    if c != "1=1":
        conds.append(c); params += p
    if region:
        conds.append("region LIKE ?"); params.append("%%%s%%" % region)
    return _q(conn, "occupation_skills", conds, params, limit)


def search_major(conn, keyword="", major_type="", limit=20000):
    conds, params = [], []
    c, p = _like_cond(["major", "summary", "industry", "university"], keyword)
    if c != "1=1":
        conds.append(c); params += p
    if major_type:
        conds.append("major_type = ?"); params.append(major_type)
    return _q(conn, "major_employment", conds, params, limit)


def search_recruitment(conn, keyword="", recruit_type="", region="", limit=20000):
    """按 keyword/recruit_type/region 检索 recruitment_demand。"""
    conds, params = [], []
    c, p = _like_cond(["category", "summary", "occupation", "industry"], keyword)
    if c != "1=1":
        conds.append(c); params += p
    for col, val in (("recruit_type", recruit_type), ("region", region)):
        if val:
            conds.append("%s LIKE ?" % col); params.append("%%%s%%" % val)
    return _q(conn, "recruitment_demand", conds, params, limit)


def search_regional(conn, keyword="", region="", industry="", limit=20000):
    """按 keyword/region/industry 检索 regional_industry。"""
    conds, params = [], []
    c, p = _like_cond(["industry", "summary", "policy_ref", "metric"], keyword)
    if c != "1=1":
        conds.append(c); params += p
    for col, val in (("region", region), ("industry", industry)):
        if val:
            conds.append("%s LIKE ?" % col); params.append("%%%s%%" % val)
    return _q(conn, "regional_industry", conds, params, limit)


def summary(conn):
    """模块概览：各表计数 + 数据源健康 + blocked 清单。"""
    out = {"tables": {}, "sources": [], "blocked": [], "total": 0}
    for t in TABLES:
        n = dbm.count(conn, t)
        out["tables"][t] = n
        out["total"] += n
    try:
        for r in conn.execute("SELECT source, status, reason FROM source_health ORDER BY source"):
            out["sources"].append({"source": r["source"], "status": r["status"],
                                   "reason": r["reason"] or ""})
            if r["status"] == "blocked":
                out["blocked"].append({"source": r["source"], "reason": r["reason"] or ""})
    except Exception:
        pass
    out["quality_gate"] = quality_gate(conn)
    return out


def search_major_outcome(conn, keyword="", major_type="", limit=20000):
    """专业就业质量（就业率/深造率/行业流向）。"""
    conds, params = [], []
    if keyword:
        c, p = _like_cond(["major", "university", "summary"], keyword)
        conds.append(c); params += p
    if major_type:
        conds.append("major_type = ?"); params.append(major_type)
    return _q(conn, "major_outcome", conds, params, limit)


def search_occupation_map(conn, keyword="", industry="", relation_type="", limit=100):
    """职业↔专业↔行业映射（跨表关联）。"""
    conds, params = [], []
    if keyword:
        c, p = _like_cond(["occupation", "major", "industry"], keyword)
        conds.append(c); params += p
    if industry:
        conds.append("industry = ?"); params.append(industry)
    if relation_type:
        conds.append("relation_type = ?"); params.append(relation_type)
    return _q(conn, "occupation_major_map", conds, params, limit)


def link(conn, major=None, occupation=None, industry=None, region=None):
    """只读联查：专业目录↔职业↔行业↔区域产业↔就业质量。

    返回关联链（map/recruitment/regional/major_outcome/major_catalog）+
    覆盖率（major_coverage）/样本偏差（region_bias）/专业分类（recruit_class）/
    映射 basis（map 内 mapping_basis）/缺映射（unmapped，不推断）。
    推荐层已 blocked：仅返回数据栈，不生成确定性结论。
    """
    out = {"map": [], "recruitment": [], "regional": [], "major_outcome": [], "major_catalog": []}
    m_conds, m_params = [], []
    if major:
        m_conds.append("(major LIKE ? OR occupation LIKE ?)"); m_params += ["%%%s%%" % major] * 2
    if occupation:
        m_conds.append("(occupation LIKE ? OR major LIKE ?)"); m_params += ["%%%s%%" % occupation] * 2
    if industry:
        m_conds.append("industry LIKE ?"); m_params.append("%%%s%%" % industry)
    out["map"] = _q(conn, "occupation_major_map", m_conds, m_params, 50)
    # 招聘需求（按行业/专业/区域）
    r_conds, r_params = [], []
    if industry:
        r_conds.append("industry LIKE ?"); r_params.append("%%%s%%" % industry)
    if occupation:
        r_conds.append("occupation LIKE ?"); r_params.append("%%%s%%" % occupation)
    if region:
        r_conds.append("region LIKE ?"); r_params.append("%%%s%%" % region)
    out["recruitment"] = _q(conn, "recruitment_demand", r_conds, r_params, 30)
    # 专业目录（教育部备案）
    if major or industry:
        mc, mp = [], []
        if major:
            c, p = _like_cond(["major", "university"], major)
            mc.append(c); mp += p
        if industry:
            mc.append("industry LIKE ?"); mp.append("%%%s%%" % industry)
        out["major_catalog"] = _q(conn, "major_catalog", mc, mp, 30)
    # 区域产业
    reg_conds, reg_params = [], []
    if region:
        reg_conds.append("region LIKE ?"); reg_params.append("%%%s%%" % region)
    if industry:
        reg_conds.append("industry LIKE ?"); reg_params.append("%%%s%%" % industry)
    out["regional"] = _q(conn, "regional_industry", reg_conds, reg_params, 30)
    # 专业就业质量
    mo_conds, mo_params = [], []
    if major:
        c, p = _like_cond(["major", "university"], major)
        mo_conds.append(c); mo_params += p
    out["major_outcome"] = _q(conn, "major_outcome", mo_conds, mo_params, 30)
    # 覆盖率 / 样本偏差 / 专业分类 / 缺映射（均标注，不推断）
    out["coverage"] = major_coverage(conn)
    out["region_bias"] = recruit_region_bias(conn)
    out["recruit_class"] = recruit_major_classify(conn)
    out["unmapped"] = _unmapped_occupations(conn)
    return out


def _unmapped_occupations(conn):
    """occupation_skills 中无 职业→专业 映射的职业（标 unmapped，不推断）。"""
    mapped = set(r[0] for r in conn.execute(
        "SELECT DISTINCT occupation FROM occupation_major_map WHERE relation_type='职业→专业'").fetchall())
    occs = [r[0] for r in conn.execute("SELECT DISTINCT occupation FROM occupation_skills").fetchall() if r[0]]
    return [o for o in occs if o not in mapped]


def major_coverage(conn):
    """major_outcome 覆盖口径（去重专业 = 专业名去重；(校,专业)去重为另一口径）。

    低样本校（<5 行）与学院级校（校名含“学院”）单列，不当专业级有效覆盖；
    有效校 = 专业级（≥5 行，含分专业表）。
    返回：行数 / 专业名去重 / (校,专业)去重 / 学校数 / 深造率专业数 / 样本偏向 /
    低样本校 / 学院级校 / 有效校数 / 有效专业数。
    """
    n = dbm.count(conn, "major_outcome")
    n_maj = conn.execute("SELECT COUNT(DISTINCT major) FROM major_outcome").fetchone()[0]
    n_sm = conn.execute("SELECT COUNT(DISTINCT major || '|' || university) FROM major_outcome").fetchone()[0]
    n_sch = conn.execute("SELECT COUNT(DISTINCT university) FROM major_outcome").fetchone()[0]
    n_shen_maj = conn.execute("SELECT COUNT(DISTINCT major) FROM major_outcome WHERE \"深造率\" IS NOT NULL").fetchone()[0]
    schools = dict(conn.execute("SELECT university,COUNT(*) FROM major_outcome GROUP BY university ORDER BY COUNT(*) DESC").fetchall())
    top = [k for k in list(schools)[:3]]
    # 低样本校（<5 行）与学院级校（校名含“学院”）不得当专业级有效覆盖；单列
    low = sorted([k for k, v in schools.items() if v < 5])
    college = sorted([k for k in schools if "学院" in k])
    eff = [k for k in schools if k not in low and "学院" not in k]  # 专业级（大学/本科）有效校
    if low or college:
        ph = ",".join("?" * (len(low) + len(college)))
        eff_maj = conn.execute(f"SELECT COUNT(DISTINCT major) FROM major_outcome WHERE university NOT IN ({ph})", low + college).fetchone()[0]
    else:
        eff_maj = n_maj
    return {"行数": n, "去重专业": n_maj, "去重(校,专业)": n_sm, "学校": n_sch,
            "深造率专业数": n_shen_maj, "样本偏向": top,
            "低样本校": low, "学院级校": college, "有效校数": len(eff), "有效专业数": eff_maj,
            "note": ("去重专业 %d 为专业名去重；覆盖 %d 校（%s 占大头），不代表全国；"
                     "低样本校 %d 所 / 学院级校 %d 所（单列，不并入有效覆盖）"
                     % (n_maj, n_sch, "、".join(top), len(low), len(college)))}


def recruit_major_classify(conn):
    """岗位明细专业要求分类：明确专业 / 不限专业 / 专业大类 / 无专业要求。

    排除'不限专业/专业大类'虚高后，真正'明确专业要求'占比单独输出。
    """
    from collections import Counter
    import re
    def classify(occ):
        """专业→职业分类（按名称关键词）。"""
        if not occ or not str(occ).strip():
            return "无专业要求"
        o = str(occ)
        if "不限" in o:
            return "不限专业"
        if "类" in o or re.search(r"（0[1-9][0-9]）", o):
            return "专业大类"
        return "明确专业"
    rows = conn.execute("SELECT occupation FROM recruitment_demand WHERE category='岗位明细'").fetchall()
    c = Counter(classify(r[0]) for r in rows)
    tot = sum(c.values())
    return {"岗位明细": tot,
            "明确专业": c.get("明确专业", 0),
            "不限专业": c.get("不限专业", 0),
            "专业大类": c.get("专业大类", 0),
            "无专业要求": c.get("无专业要求", 0),
            "明确专业占比": round(c.get("明确专业", 0) / tot * 100, 1) if tot else 0.0,
            "note": ("96.8%% 专业字段覆盖含 55.9%% 专业大类/不限虚高，真正明确专业要求仅 %.1f%%"
                     % (c.get("明确专业", 0) / tot * 100)) if tot else ""}


def recruit_region_bias(conn):
    """岗位明细区域偏差标注（河南/江苏占大头 → 不得输出全国结论）。"""
    d = dict(conn.execute("SELECT region,COUNT(*) FROM recruitment_demand WHERE category='岗位明细' GROUP BY region ORDER BY COUNT(*) DESC").fetchall())
    tot = sum(d.values())
    top = list(d)[:2]
    top_pct = (d.get(top[0], 0) + d.get(top[1], 0)) / tot * 100 if tot and len(top) == 2 else 0.0
    return {"省份": d, "省份数": len(d), "top2": top,
            "top2占比": round(top_pct, 1),
            "note": ("岗位明细仅 %d 省，%s/%s 占 %.1f%%，不得输出全国结论"
                     % (len(d), top[0] if top else "", top[1] if len(top) > 1 else "", top_pct)) if top else ""}


def _gate_major_outcome(conn):
    """major_outcome 质量子项：去重专业 + 覆盖学校（学院级单列，不当专业级有效覆盖）。返回 (子项, ok)。"""
    n_outcome = dbm.count(conn, "major_outcome")
    n_maj = conn.execute("SELECT COUNT(DISTINCT major) FROM major_outcome").fetchone()[0]
    n_sch = conn.execute("SELECT COUNT(DISTINCT university) FROM major_outcome").fetchone()[0]
    n_sch_uni = conn.execute("SELECT COUNT(DISTINCT university) FROM major_outcome WHERE university NOT LIKE '%学院%'").fetchone()[0]
    n_sch_col = n_sch - n_sch_uni
    n_shen = 0
    try:
        n_shen = conn.execute("SELECT COUNT(*) FROM major_outcome WHERE \"深造率\" IS NOT NULL").fetchone()[0]
    except Exception:
        pass
    major_ok = n_maj >= 50 and n_sch_uni >= 10
    return {"count": n_outcome, "去重专业": n_maj, "覆盖学校": n_sch,
            "有效学校(大学级)": n_sch_uni, "学院级学校(单列)": n_sch_col,
            "深造率条数": n_shen, "need_major": 50, "need_school": 10,
            "ok": major_ok,
            "note": ("学院级校 %d 所单列（高职/独立学院，含分专业表），不当专业级有效覆盖；"
                     "大学级有效 %d 校（达标线 %d）" % (n_sch_col, n_sch_uni, 10))}, major_ok


def _gate_occupation(conn):
    """occupation 质量子项：occ→行业 与 occ→专业 分开统计。返回 (子项, ok)。"""
    tot_occ = conn.execute("SELECT COUNT(DISTINCT occupation) FROM occupation_skills").fetchone()[0]
    o2i = conn.execute("SELECT COUNT(DISTINCT occupation) FROM occupation_major_map WHERE relation_type='职业→行业'").fetchone()[0]
    o2m = conn.execute("SELECT COUNT(DISTINCT occupation) FROM occupation_major_map WHERE relation_type='职业→专业'").fetchone()[0]
    rate_i = (o2i / tot_occ * 100) if tot_occ else 0.0
    rate_m = (o2m / tot_occ * 100) if tot_occ else 0.0
    occ_ok = rate_m >= 60
    return {"职业数": tot_occ, "职业→行业": o2i, "映射率(职业→行业)": round(rate_i, 1),
            "职业→专业": o2m, "映射率(职业→专业)": round(rate_m, 1),
            "need": 60, "ok": occ_ok,
            "note": ("职业→专业未达标，不得据职业推专业" if not occ_ok else "")}, occ_ok


def _gate_recruitment(conn):
    """recruitment 质量子项：岗位级明细 ≥5省 且 明确专业要求 ≥50%（硬门槛）。返回 (子项, ok)。"""
    jd = conn.execute("SELECT COUNT(*) FROM recruitment_demand WHERE category='岗位明细'").fetchone()[0]
    jd_prov = conn.execute("SELECT COUNT(DISTINCT region) FROM recruitment_demand WHERE category='岗位明细'").fetchone()[0]
    jd_maj = conn.execute("SELECT COUNT(*) FROM recruitment_demand WHERE category='岗位明细' AND occupation IS NOT NULL AND occupation!=''").fetchone()[0]
    jd_rate = (jd_maj / jd * 100) if jd else 0.0
    cls = recruit_major_classify(conn)
    clear_rate = cls["明确专业占比"] if jd else 0.0
    rcat = dict(conn.execute("SELECT category,COUNT(*) FROM recruitment_demand GROUP BY category").fetchall())
    recruit_ok = jd_prov >= 5 and clear_rate >= 50
    return {"岗位明细": jd, "岗位明细省份": jd_prov,
            "专业字段覆盖率": round(jd_rate, 1),
            "明确专业要求": cls["明确专业"],
            "明确专业要求占比": clear_rate,
            "分类": rcat,
            "need_prov": 5, "need_rate": 50, "ok": recruit_ok,
            "note": ("硬门槛以明确专业要求占比 %.1f%% 为准；%.1f%% 含大类/不限只作辅助，不得作为达标依据"
                     % (clear_rate, jd_rate)) if jd else ""}, recruit_ok


def quality_gate(conn):
    """质量门槛（推荐层解锁判定，fail-closed，严格口径 v3）。

    硬门槛（验收 v3）：
      - major_outcome 去重专业 ≥50 且 覆盖学校 ≥10（行数≠覆盖）
      - occupation→major 映射率 ≥60%（occ→industry 分开统计）
      - recruitment 岗位级明细 ≥5 省 且 专业字段覆盖 ≥50%
      - 高校参考层未解锁（河北缺专业组/4省代码待核实）→ 联合推荐继续 blocked
    未达 → recommendation_allowed=False（推荐层必须 blocked）。
    """
    gate = {}
    # 1) major_outcome：去重专业 + 覆盖学校（学院级校单列，不当专业级有效覆盖；达标用大学级有效校）
    gate["major_outcome"], major_ok = _gate_major_outcome(conn)
    # 2) occupation：occ→industry 与 occ→major 分开统计
    gate["occupation_skills"], occ_ok = _gate_occupation(conn)
    # 3) recruitment：岗位级明细 ≥5省 且 明确专业要求 ≥50%（硬门槛）；96.8% 含大类/不限只作辅助
    gate["recruitment_demand"], recruit_ok = _gate_recruitment(conn)
    # 4) 高校参考层联动（未解锁：河北缺专业组/4省代码待核实）
    college = {"unlocked": False,
               "reason": "高校参考层未解锁（河北缺专业组、4省代码待核实）"}
    gate["college_reference"] = college
    gate["recommendation_allowed"] = major_ok and occ_ok and recruit_ok and college["unlocked"]
    gate["note"] = ("推荐层已解锁" if gate["recommendation_allowed"]
                     else "推荐层必须 blocked：仅允许政策/备案清单查询（高校参考层未解锁，联合推荐继续 blocked）")
    return gate