#!/usr/bin/env python3
"""employment 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

EmploymentModule 收拢 employment 域的就业采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接现有抓取：11 国/地区就业指标快照 + jobs.db 就业情报）
  ② clean_data      清洗（指标名/国家归一、近期走势计算，逐条 _adapt + 去重）
  ③ store_data      存库（委托现有落库 ingest_employment / fetch_*.fetch，返回入库数）
  ④ output_data     输出（O端 给：employment 快照 / employment_data 查询）
  ⑤ request         请求（就业域无 _http_get，统一委托 core_engine.creq.get，不新建）
  _adapt            特殊适配（employment 特有：指标名/国家归一、近期走势计算）

数据流（kind 分流，全部委托现有实现，不复制逻辑）：
  snapshot（默认）：11 国/地区就业指标快照
      → 委托 macro.collect.fetch_employment（读库 get_employment_snapshot +
        get_employment_divergence，与 WebUI 就业面板 / PolicyAgent 同一来源）
      → 委托 macro 域 _adapt（就业条目字段归一：sid/name/unit/latest/prev/delta/spark）
      → 委托 macro_data.ingest_employment（akshare 抓取+落库一体，返回入库数）
  jobs：jobs.db 就业情报（政策/行业/职业/专业/岗位/区域产业/就业质量）
      → 委托 employment.ingest 的 fetch_*.fetch（官方源采集+落库一体）
      → 委托 employment.ingest.query（读库确定性检索，fail-closed）
      → 落库委托 ingest_common.ingest（返回 {inserted, skipped_dup, degraded}）

向后兼容：不改变现有 fetch_employment/get_employment_snapshot/get_employment_divergence/
ingest_employment/employment_data/query.*/fetch_*.fetch 的语义与签名
（EmploymentModule 只收拢引用，不复制实现）；fail-closed：数据不足/请求失败 →
由调用方按 blocked 处理（本骨架不伪造任何数值/标题/日期）。

对外：EmploymentModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
import body.core.data_engine.core_engine as _ce

# 就业域数据流常量（避免散落魔数）
_KIND_SNAPSHOT = "snapshot"   # 11 国/地区就业指标快照（主数据流）
_KIND_JOBS = "jobs"           # jobs.db 就业情报（政策/行业/职业/专业/岗位等）
_DEFAULT_COUNTRY = "us"
_DEFAULT_SPARK_POINTS = 40


def _load_macro_collect():
    """延迟加载 macro 域 collect（11 国快照委托）。

    macro.collect 顶层 import core_engine（heavy：pandas/curl_cffi），延迟到首次
    访问 snapshot 数据流时才加载，避免 import domains.employment.module 连带加载
    core_engine（惰性导出 __init__ 已避免连带 module，此处再避免连带 collect）。
    """
    from body.intel.macro.collect import fetch_employment as _fe
    return _fe


def _load_macro_module():
    """延迟加载 macro 域 MacroModule（就业条目归一委托）。"""
    from body.intel.macro.module import MacroModule as _MM
    return _MM()


def _load_employment_ingest():
    """延迟加载 employment.ingest（jobs.db 就业情报）。

    本模块位于 monitor/domains/employment/，顶层 `import employment.ingest` 需
    monitor/ 在 sys.path（MCP 宿主已保证；本骨架延迟加载并容错降级）。
    """
    import sys
    import os
    _mon = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    if _mon not in sys.path:
        sys.path.insert(0, _mon)
    from . import ingest as _ei
    return _ei


def _load_jobs_conn():
    """jobs.db 连接（委托 employment.ingest.db.connect，现有实现）。"""
    _ei = _load_employment_ingest()
    return _ei.db.connect()


class EmploymentModule:
    """就业情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, kind=_KIND_SNAPSHOT, **kwargs):
        """从数据源抓取就业数据。

        kind:
          snapshot（默认）→ 11 国/地区就业指标快照（委托 macro.collect.fetch_employment：
                             读库 get_employment_snapshot + get_employment_divergence，
                             与 WebUI 就业面板 / PolicyAgent 同一来源，不新建抓取）
          jobs           → jobs.db 就业情报（委托 employment.ingest 的 fetch_*.fetch：
                             官方源采集+落库一体，现有实现不变；返回 {status, results}）
        country/spark_points（snapshot）与 limit/region 等（jobs）透传。
        数据源全部不可用 → status=blocked（调用方 fail-closed，不伪造）。
        收拢不重复：直接委托现有实现（macro.collect.fetch_employment / fetch_*.fetch）。
        """
        if kind == _KIND_JOBS:
            return self._fetch_jobs(**kwargs)
        return self._fetch_snapshot(**kwargs)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw, kind=_KIND_SNAPSHOT):
        """脏数据/格式/去重/归一。

        raw 为 fetch_data 返回的 dict（{status, entries/...}）。
        snapshot：对 entries 逐条 _adapt（委托 macro 域就业条目归一）+ 去重 sid，
                  重算 count；保留 status/as_of 不变；空条目丢弃（与 ingest 层一致）。
        jobs：对 rows/items 逐条 _adapt（jobs 特有字段归一）+ 去重 evidence_id，
              保留 data_quality（degraded 标注不覆盖，fail-closed）。
        非预期结构返回原样（fail-closed 不改降级标记）。
        """
        if not isinstance(raw, dict):
            return raw
        out = dict(raw)
        if kind == _KIND_SNAPSHOT:
            entries = out.get("entries") or []
            cleaned, seen = [], set()
            for it in entries:
                it = self._adapt(it, kind=kind)
                sid = str(it.get("sid") or "")
                if not sid:
                    continue  # 缺 sid 不入列（与 ingest 层一致）
                if sid in seen:
                    continue
                seen.add(sid)
                cleaned.append(it)
            out["entries"] = cleaned
            if "count" in out:
                out["count"] = len(cleaned)
        elif kind == _KIND_JOBS:
            items = out.get("items") or out.get("rows") or []
            cleaned, seen = [], set()
            for it in items:
                it = self._adapt(it, kind=kind)
                eid = str(it.get("evidence_id") or "")
                if eid and eid in seen:
                    continue
                if eid:
                    seen.add(eid)
                cleaned.append(it)
            if "items" in out:
                out["items"] = cleaned
                if "count" in out:
                    out["count"] = len(cleaned)
            elif "rows" in out:
                out["rows"] = cleaned
        return out

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned=None, kind=_KIND_SNAPSHOT):
        """落库，返回入库数。

        snapshot：委托 macro_data.ingest_employment（akshare 抓取+落库一体，
                  返回新增条数）；cleaned 参数为接口对齐保留（现有 ingest 自身
                  fetch+store，实际入库以其为准）。
        jobs：委托 employment.ingest 的 fetch_*.fetch（官方源采集+落库一体，
              ingest_common.ingest 返回 {inserted, skipped_dup, degraded}，
              取 inserted 作为入库数）。
        抓取/入库失败 → 返回 0（fail-closed，不伪造入库数）。
        收拢不重复：委托现有落库入口（ingest_employment / fetch_*.fetch）。
        """
        if kind == _KIND_JOBS:
            return self._store_jobs(cleaned)
        try:
            _mm = _load_macro_module()
            return _mm.store_data(cleaned, kind="employment")
        except Exception:
            return 0  # macro_data 加载失败 → 0（fail-closed，不伪造）

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        与 mcp.py 同源：
          kind='snapshot'（默认）→ 委托 macro 域 fetch_employment（11 国就业指标快照，
                                    与 macro 域 mcp employment 同源）；
          kind='jobs'           → 委托本域 mcp.employment_data（jobs.db 就业情报，
                                    与 mcp employment_data 同源）。
        country/spark_points/kind/keyword/major/occupation/industry/region 等透传。
        收拢不重复：委托现有 fetch/query（现有逻辑不变）。
        """
        kind = query.pop("kind", _KIND_SNAPSHOT) or _KIND_SNAPSHOT
        if kind == _KIND_JOBS:
            return self._output_jobs(**query)
        country = query.get("country", _DEFAULT_COUNTRY)
        spark_points = query.get("spark_points", _DEFAULT_SPARK_POINTS)
        return self._fetch_snapshot(country=country, spark_points=spark_points)

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        就业域无 _http_get（已查实：11 国快照走 macro_data._http_get，jobs 抓取走
        employment.ingest.http_client.get），统一委托 core_engine.creq.get（与现有
        macro 域抓取同一 curl_cffi 请求层，保持 UA 伪装/超时/重试行为不变；用户确认
        不新建 _http_get，沿用既有请求层）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（employment 特有） ----------
    def _adapt(self, item, kind=_KIND_SNAPSHOT):
        """单条就业条目特殊适配：指标名/国家归一、近期走势计算。

        snapshot：委托 macro 域 MacroModule._adapt（就业条目字段归一：sid/name/unit
                  去空白、latest/prev/delta round、spark 数值列表 round；现有实现，
                  不复制逻辑）。spark 为升序近期走势（get_employment_snapshot 已算）。
        jobs：委托 query 现有结构（读库已归一），做字段级去空白 + evidence_id/
              publish_date/data_quality 保留（degraded 标注不覆盖，fail-closed）。
        返回新 dict（不改调用方原条目）；空值保持原样（不估算）。
        """
        if kind == _KIND_JOBS:
            return self._adapt_jobs_item(item)
        try:
            return _load_macro_module()._adapt(item)
        except Exception:
            return dict(item or {})  # macro 不可用 → 原样（fail-closed，不伪造）

    # ---------- snapshot 数据流（11 国/地区就业指标快照） ----------
    def _fetch_snapshot(self, country=_DEFAULT_COUNTRY, spark_points=_DEFAULT_SPARK_POINTS):
        """11 国/地区就业指标快照（委托 macro.collect.fetch_employment，现有实现）。"""
        try:
            _fe = _load_macro_collect()
            return _fe(country=country, spark_points=spark_points)
        except Exception as e:
            return {"status": "blocked",
                    "reason": "11 国就业指标快照不可得: %s" % e}

    # ---------- jobs 数据流（jobs.db 就业情报） ----------
    def _fetch_jobs(self, **kwargs):
        """jobs.db 就业情报抓取（委托 employment.ingest 的 fetch_*.fetch，现有实现）。

        官方源采集+落库一体（ingest_common.ingest），返回 {status, results}；
        全部源失败 → status=blocked（fail-closed，不伪造）。
        """
        _ei = _load_employment_ingest()
        fetchers = []
        # employment.ingest/__init__.py 不暴露子模块 → importlib 逐模块导入（现有实现）
        for _name in ("stats", "ndrc", "moe", "mohrss", "miit", "industry"):
            try:
                _mod = __import__("employment.ingest.fetch_%s" % _name,
                                  fromlist=["fetch"])
                fetchers.append((_name, _mod.fetch))
            except Exception as _e:
                fetchers.append((_name, None))  # 模块缺失 → 该源降级（fail-closed）
        fetchers = [(n, f) for n, f in fetchers if f is not None]
        results, ok = {}, 0
        try:
            conn = _load_jobs_conn()
        except Exception as e:
            return {"status": "blocked",
                    "reason": "jobs.db 连接失败: %s" % e}
        try:
            for name, fn in fetchers:
                try:
                    results[name] = fn(conn)
                    ok += 1
                except Exception as e:
                    results[name] = "ERR:%s" % str(e)[:120]
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if ok == 0:
            return {"status": "blocked", "results": results,
                    "reason": "jobs.db 官方源全部失败（fail-closed，不伪造）"}
        return {"status": "ok", "results": results, "ok_sources": ok,
                "total_sources": len(fetchers)}

    def _store_jobs(self, cleaned):
        """jobs.db 落库（委托 fetch_*.fetch 采集+落库一体，返回入库数）。

        现有 fetch_*.fetch 为抓取+落库一体（无独立 store 函数），本骨架委托其
        采集入口，返回各表新增行数之和（ingest_common.ingest 的 inserted）。
        cleaned 参数为接口对齐保留。全部失败 → 0（fail-closed，不伪造）。
        """
        try:
            d = self._fetch_jobs()
            if d.get("status") != "ok":
                return 0
            total = 0
            for v in (d.get("results") or {}).values():
                if isinstance(v, int):
                    total += v
            return total
        except Exception:
            return 0

    def _output_jobs(self, **query):
        """jobs.db 就业情报查询（委托本域 mcp.employment_data，现有实现）。

        与 mcp employment_data 同源（确定性检索，fail-closed）。
        """
        try:
            from .mcp import employment_data as _ed
            return _ed(
                kind=query.get("kind", "summary"),
                keyword=query.get("keyword", ""),
                major=query.get("major", ""),
                occupation=query.get("occupation", ""),
                industry=query.get("industry", ""),
                region=query.get("region", ""),
                recruit_type=query.get("recruit_type", ""),
                major_type=query.get("major_type", ""))
        except Exception as e:
            return {"status": "blocked",
                    "reason": "employment_data 不可得: %s" % e}

    def _adapt_jobs_item(self, item):
        """jobs 条目字段归一（jobs 特有：evidence_id/publish_date/data_quality 保留）。

        query 读库已归一（确定性检索），此处仅字段级去空白，evidence_id/
        data_quality（degraded 标注）保留，不覆盖（fail-closed，不伪造）。
        """
        it = dict(item) if hasattr(item, "keys") else dict(item or {})
        for k, v in list(it.items()):
            if isinstance(v, str):
                it[k] = v.strip()
        return it
