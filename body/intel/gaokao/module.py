#!/usr/bin/env python3
"""gaokao 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

GaokaoModule 收拢 monitor/domains/gaokao 的高考高校采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接 gaokao.ingest.fetch_base / fetch_school_index /
                     fetch_incr / fetch_notice：学校列表/专业目录/院校线/招生计划源数据）
  ② clean_data      清洗（学校/专业/分数归一 + 校验，逐条 _adapt + 委托 ingest.validate）
  ③ store_data      存库（落库 data/gaokao.db，委托 ingest_base.ingest_file / ingest_all）
  ④ output_data     输出（O端 给：query_chain 详情 / school_list 学校列表，与 MCP/WebUI 同源）
  ⑤ request         请求（统一委托 core_engine.creq.get；gaokao 无 _http_get，沿用既有请求层）
  _adapt            特殊适配（gaokao 特有：学校/专业/分数归一，委托 ingest_base._int/_txt）
  get_school_detail 学校 → 专业目录 → 选科 → 分数线/位次/计划/录取数（fail-closed）
  get_school_list   学校列表（fail-closed）

向后兼容：不改变现有 query_chain / ingest_* / fetch_* 的语义与签名
（GaokaoModule 只收拢引用，不复制实现）；fail-closed：模块缺失/数据不足 → status=blocked
（不伪造任何数值/标题/日期）。

对接说明（gaokao 域现有实现，均委托不复制）：
  - gaokao 实现位于独立包 monitor/gaokao（顶层包名 gaokao，依赖 monitor/ 入 sys.path），
    与 domains/gaokao/mcp.py 同一延迟导入模式（fail-closed：模块缺失 → blocked）。
  - ① 输入：gaokao.ingest.fetch_base.fetch_all（打底下载 GaokaoCompass CSV：学校/专业/
    分数/计划四表）/ fetch_school_index.fetch_index（学校索引，掌上高考）/
    fetch_incr.fetch_for_universities（增量学校信息）/ fetch_notice.fetch_targets（公告抓取）。
  - ② 清洗：ingest_base._int/_txt 字段归一（现有归一逻辑，抽成 _adapt 独立方法，不复制）
    + ingest.validate.validate_row/validate_notice 校验（现有校验逻辑不变）。
  - ③ 存库：ingest_base.ingest_file/ingest_all 落库 data/gaokao.db（幂等 INSERT OR IGNORE）；
    ingest_notice.ingest_all / ingest_incr.ingest_all 落库公告/增量。
  - ④ 输出：scripts.query_chain.query_chain（详情，与 MCP gaokao / WebUI /gaokao/api 同源）
    + ingest.db.connect 学校列表。
  - ⑤ 请求：gaokao 无 _http_get（已查实，fetch_base 用 urllib.request / fetch_incr 用 _get），
    委托 core_engine.creq.get（与现有抓取同层，保持限流/重试行为不变；不新建 _http_get）。

对外：GaokaoModule（fetch_data/clean_data/store_data/output_data/request/_adapt/
      get_school_detail/get_school_list）
"""
import body.core.data_engine.core_engine as _ce

# gaokao 特有数值字段（可转 int，字段归一用；非数值/None 保持原样，fail-closed 不估算）
_INT_FIELDS = ("year", "min_score", "max_score", "avg_score", "min_rank", "score_value",
               "rank_value", "control_score", "score_diff", "admit_count", "plan_count",
               "segment_count", "cumulative_count")

# 学校列表列（与 MCP gaokao / WebUI /gaokao/api 完全一致，避免口径漂移）
_SCHOOL_COLS = ("university_name", "province", "is_985", "is_211",
                "is_double_first_class", "school_type", "affiliation")

_GK = None


def _get_gk():
    """惰性导入 gaokao 独立包（monitor/gaokao，顶层包名 gaokao）。

    依赖 monitor/ 在 sys.path（MCP/WebUI 已插入；本模块补插一次，与 mcp.py 同模式）。
    导入失败 → None（fail-closed，不伪造）；成功后缓存引用（进程内一次性）。
    返回 dict（{db,fetch_base,ingest_base,validate,fetch_school_index,fetch_incr,
    fetch_notice,ingest_notice,ingest_incr,query_chain}）或 None。
    """
    global _GK
    if _GK is not None:
        return _GK or None
    try:
        import os
        import sys
        _root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))))
        _mon = os.path.join(_root, "body")
        if _mon not in sys.path:
            sys.path.insert(0, _mon)
        from .ingest import db as _db
        from .ingest import fetch_base, ingest_base, validate
        from .ingest import fetch_school_index, fetch_incr, fetch_notice
        from .ingest import ingest_notice, ingest_incr
        from .scripts.query_chain import query_chain
        _GK = {"db": _db, "fetch_base": fetch_base, "ingest_base": ingest_base,
               "validate": validate, "fetch_school_index": fetch_school_index,
               "fetch_incr": fetch_incr, "fetch_notice": fetch_notice,
               "ingest_notice": ingest_notice, "ingest_incr": ingest_incr,
               "query_chain": query_chain}
    except Exception:
        _GK = {}
    return _GK or None


class GaokaoModule:
    """高考高校情报模块统一骨架（5 类方法 + 特殊适配 + 详情/学校列表）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, kind="base", con=None, **kwargs):
        """从数据源抓取原始高考高校数据（学校列表/专业目录/院校线/招生计划）。

        kind:
          base（默认）→ fetch_base.fetch_all（打底下载 GaokaoCompass CSV 四表，无需 con）
          school_index → fetch_school_index.fetch_index（学校索引，掌上高考，需 con）
          school_info  → fetch_incr.fetch_for_universities（增量学校信息，需 con）
          notice       → fetch_notice.fetch_targets（公告抓取，需 con）
        con 缺省时按需用 gaokao.ingest.db.connect() 创建。
        返回现有 fetch_* 的 dict（行为不变）；模块缺失/异常 → {status:blocked, reason}
        （fail-closed，不伪造）。收拢不重复：直接委托现有 fetch_*（现有逻辑不变）。
        """
        g = _get_gk()
        if not g:
            return {"status": "blocked", "reason": "gaokao_module_missing"}
        try:
            if kind == "school_index":
                con = con or g["db"].connect()
                return g["fetch_school_index"].fetch_index(con, **kwargs)
            if kind == "school_info":
                con = con or g["db"].connect()
                return g["fetch_incr"].fetch_for_universities(con, **kwargs)
            if kind == "notice":
                con = con or g["db"].connect()
                return g["fetch_notice"].fetch_targets(con, **kwargs)
            return g["fetch_base"].fetch_all(**kwargs)
        except Exception as e:  # noqa: BLE001
            return {"status": "blocked",
                    "reason": "fetch_failed:%s" % str(e)[:120]}

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, rows, table="score_norm", provinces=None):
        """脏数据/格式/去重/归一（学校/专业/分数）。

        rows 为原始行列表（dict，如 CSV DictReader 行或查询行）；逐条 _adapt 归一
        （gaokao 特有字段级归一）+ 委托 ingest.validate.validate_row 校验（现有逻辑不变）。
        provinces 为允许的省集合（None → 跳过校验，仅归一）。
        返回 {items:[归一条目], valid, invalid, errors}；空输入 → 空结构
        （fail-closed，不伪造）；模块缺失 → 仍逐条归一（_adapt 容错），errors 空。
        """
        g = _get_gk()
        rows = rows or []
        items = [self._adapt(r, table=table) for r in rows]
        valid = invalid = 0
        errors = {}
        if g and provinces is not None:
            prov_set = set(provinces)
            for it in items:
                errs = g["validate"].validate_row(table, it, prov_set)
                if errs:
                    invalid += 1
                    key = str(errs[0])
                    errors[key] = errors.get(key, 0) + 1
                else:
                    valid += 1
        return {"items": items, "valid": valid, "invalid": invalid, "errors": errors}

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned, kind="file", con=None, **kwargs):
        """落库 data/gaokao.db，返回入库数（{stored, status, detail}）。

        kind:
          file（默认）→ ingest_base.ingest_file(table, path, con)，返回该文件 ok 行数；
          all          → ingest_base.ingest_all(con, province)，返回入库 ok 总行数；
          notice       → ingest_notice.ingest_all(con, fetched)，返回 ok 数；
          incr         → ingest_incr.ingest_all(con)，返回 ok 数。
        con 缺省用 gaokao.ingest.db.connect()（WAL）。cleaned 透传给对应 ingest 入口
        （file 需 kwargs table/path；all 需 kwargs province；notice 需 kwargs fetched）。
        模块缺失/异常 → {stored:0, status:blocked, reason}（fail-closed，不伪造入库数）。
        收拢不重复：委托现有 ingest_*（现有逻辑不变，幂等 INSERT OR IGNORE）。
        """
        g = _get_gk()
        if not g:
            return {"stored": 0, "status": "blocked", "reason": "gaokao_module_missing"}
        try:
            con = con or g["db"].connect()
            if kind == "all":
                res = g["ingest_base"].ingest_all(con, **kwargs)
                total = sum((v.get("ok", 0) for v in res.values()
                             if isinstance(v, dict)), 0)
                return {"stored": total, "status": "ok", "detail": res}
            if kind == "notice":
                res = g["ingest_notice"].ingest_all(con, **kwargs)
                return {"stored": (res.get("ok", 0) if isinstance(res, dict) else 0),
                        "status": "ok", "detail": res}
            if kind == "incr":
                res = g["ingest_incr"].ingest_all(con, **kwargs)
                return {"stored": (res.get("ok", 0) if isinstance(res, dict) else 0),
                        "status": "ok", "detail": res}
            res = g["ingest_base"].ingest_file(kwargs.get("table"),
                                               kwargs.get("path"), con)
            return {"stored": (res.get("ok", 0) if isinstance(res, dict) else 0),
                    "status": "ok", "detail": res}
        except Exception as e:  # noqa: BLE001
            return {"stored": 0, "status": "blocked",
                    "reason": "store_failed:%s" % str(e)[:120]}

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        与 mcp.py / webapp /gaokao/api 同源：
          kind='detail'（或 university 非空）→ get_school_detail（query_chain 详情链路）；
          kind='school_list'                  → get_school_list（学校列表）；
          kind='fetch'                        → fetch_data(kind='base')（打底下载）；
          默认（无 kind）→ university 非空则 detail，否则 school_list（现有行为一致）。
        university/province/year/limit 可透传。
        收拢不重复：委托现有 query_chain / 学校列表查询（现有逻辑不变）。
        """
        university = query.get("university", "")
        kind = query.get("kind")
        if kind == "fetch":
            return self.fetch_data(kind="base")
        if kind == "school_list":
            return self.get_school_list(limit=query.get("limit", 0))
        if kind == "detail" or (not kind and (university or "").strip()):
            return self.get_school_detail(university,
                                          province=query.get("province", ""),
                                          year=query.get("year", ""))
        return self.get_school_list(limit=query.get("limit", 0))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        gaokao 无 _http_get（已查实，fetch_base 用 urllib.request / fetch_incr 用 _get），
        委托 core_engine.creq.get（与现有抓取同一请求层，保持限流/重试行为不变；
        用户确认不新建 _http_get，沿用既有请求层）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（gaokao 特有） ----------
    def _adapt(self, item, table=None):
        """单条学校/专业/分数条目特殊适配（gaokao 特有：字段归一）。

        委托 ingest_base._int/_txt（现有归一逻辑，不复制）：字符串去空白 + 数值字符串转 int
        （_INT_FIELDS）；生成 _key 归一键（university_name/major_name 去空白小写）。
        返回新 dict（不改调用方原条目）；非数值/None 保持原样（fail-closed 不估算）。
        """
        g = _get_gk()
        it = dict(item or {})
        for k, v in list(it.items()):
            if isinstance(v, str):
                it[k] = v.strip()
        if g:
            _int_fn = g["ingest_base"]._int
            for k in _INT_FIELDS:
                if k in it and isinstance(it[k], str) and it[k].strip():
                    it[k] = _int_fn(it[k])  # 委托现有归一（非数值→None，不估算）
        for k in ("university_name", "major_name"):
            v = it.get(k)
            if v is not None and str(v).strip():
                it[k + "_key"] = str(v).strip().lower()
                break
        return it

    # ---------- 学校 → 专业目录 → 选科 → 分数线/位次/计划/录取数（fail-closed） ----------
    def get_school_detail(self, university, province="", year=""):
        """学校详情链路（学校卡 + 专业目录/院校线/招生计划三表）。

        委托 gaokao.scripts.query_chain.query_chain（与 MCP gaokao / WebUI /gaokao/api
        同源，现有逻辑不变）；模块缺失/异常 → {status:blocked, reason}
        （fail-closed，不伪造）。缺项（missing_chain/missing_fields）原样返回 blocked。
        """
        g = _get_gk()
        if not g:
            return {"status": "blocked", "reason": "gaokao_module_missing"}
        try:
            return g["query_chain"]((university or "").strip(),
                                    province=(province or "").strip() or None,
                                    year=(year or "").strip() or None)
        except Exception as e:  # noqa: BLE001
            return {"status": "blocked",
                    "reason": "query_failed:%s" % str(e)[:120]}

    # ---------- 学校列表（fail-closed） ----------
    def get_school_list(self, limit=0):
        """学校列表（与 MCP gaokao / WebUI /gaokao/api 同源）。

        读取 university 表（_SCHOOL_COLS），ORDER BY university_name；
        limit>0 截断；0/负 = 全量。模块缺失/异常 → {status:blocked, reason}
        （fail-closed，不伪造）。
        """
        g = _get_gk()
        if not g:
            return {"status": "blocked", "reason": "gaokao_module_missing"}
        try:
            con = g["db"].connect()
            try:
                rows = con.execute(
                    "SELECT " + ",".join(_SCHOOL_COLS) +
                    " FROM university ORDER BY university_name").fetchall()
            finally:
                con.close()
            schools = [dict(zip(_SCHOOL_COLS, r)) for r in rows]
            total = len(schools)
            lim = int(limit or 0)
            if lim > 0:
                schools = schools[:lim]
            return {"status": "ok", "schools": schools, "total": total,
                    "note": "school_list"}
        except Exception as e:  # noqa: BLE001
            return {"status": "blocked",
                    "reason": "school_list_failed:%s" % str(e)[:120]}
