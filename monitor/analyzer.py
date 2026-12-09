#!/usr/bin/env python3
"""新闻影响分析器：读取 SQLite 中 tone_score 为空的新闻，调用 OpenAI 兼容的 LLM API，
判断其对黄金（XAU）与股票市场（A 股 / 美股）的影响，写入 SQLite analysis 表。

- LLM 配置集中在 api.yml [llm]（base_url / api_key / model）；base_url 或 api_key 任一留空
  = 不可用，analyzer 自动禁用（不读环境变量回退）。
- 每次调用失败（网络/HTTP/JSON 解析/结果非法）：记录错误并跳过该条，不阻塞主循环。
- 未配置环境变量时：记录提示并跳过本轮，不阻塞主循环。
"""
import datetime
import json
import logging
import os
import sqlite3
import sys
import time

from curl_cffi import requests as creq

import alerts
import server_config
import timeutil
import apiconfig

# 代码位于工作区根下一级子目录，data/logs/api.yml/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "news.db")

# core_engine 在工作区根 finance_macro/（本文件路径默认不含），先注入 sys.path 再导入；
# 复用 sanitize_news 在送 LLM 前脱敏新闻标题，规避内容安全 400。
_FM = os.path.join(ROOT, "finance_macro")
if _FM not in sys.path:
    sys.path.insert(0, _FM)
import core_engine as ce  # noqa: E402

INTERVAL = 120          # 轮询间隔（秒）
CALL_TIMEOUT = 30       # 单次 LLM 调用超时（秒）
MAX_ITEMS_PER_CYCLE = 10
CALL_GAP = 1.5          # 相邻调用间隔，避免触发上游限流
# 单条新闻 LLM 分析的最大重试次数：超过则标记已分析并跳过，
# 避免坏新闻（标题触发上游拒绝等）永久占用每轮 LLM 预算。
LLM_MAX_RETRY = 3

# E 数据保留：已处理新闻/关联保留期；分析结果（analysis/event_assets）永久保留供回测。
# 保留期可在 config.yml [analyzer] retention_days 配置（缺省 7 天），改后热生效。
RETENTION_DAYS = 7


def _retention_days():
    """当前新闻保留天数（改 config.yml 即生效）。"""
    return server_config.get("analyzer.retention_days", RETENTION_DAYS)


def _interval():
    """当前轮询间隔（秒）。"""
    return server_config.get("analyzer.interval_sec", INTERVAL)
PURGE_INTERVAL_SECONDS = 24 * 3600   # 清理调度节奏（非保留期）

# LLM 配置集中在 api.yml [llm]；base_url 或 api_key 任一留空 = 不可用，analyzer 自动禁用
# （新闻仍抓取，仅无多空标注）。不读环境变量回退，避免“留空但 env 有值”造成误解。
_yml_sec = (apiconfig._load().get("llm") or {})
_yml_base = (_yml_sec.get("base_url") or "").strip()
_yml_key = (_yml_sec.get("api_key") or "").strip()
_yml_model = (_yml_sec.get("model") or "").strip()
BASE_URL = _yml_base
API_KEY = _yml_key
# model 必须与 base_url/key 同源，避免 sensenova 端点 + gpt-4o-mini 占位值的错配(→404)。
# 留空则用默认 gpt-4o-mini。
MODEL = _yml_model or "gpt-4o-mini"

DIRECTIONS = ("bullish", "bearish", "neutral",
              "bearish_then_bullish", "bullish_then_bearish")
EVENT_CATEGORIES = ("monetary_policy", "geopolitical", "macro_data", "earnings",
                    "company_news", "market_structure", "commodity", "other")
IMPACT_HORIZONS = ("minute", "intraday", "day_1_3", "week_1",
                   "month_1", "quarter_1", "structural")
# 影响区间缺省持续交易日数（horizon_days 未给出时的兜底）
HORIZON_DEFAULT_DAYS = {"minute": 0, "intraday": 1, "day_1_3": 2, "week_1": 5,
                        "month_1": 21, "quarter_1": 63, "structural": 126}
DECAY_PROFILES = ("impulse", "step", "ramp", "mean_revert")
VOL_LEVELS = ("low", "medium", "high")
CONF_BASES = ("market_evidence", "news_only", "mixed")
RELEVANCE_SCOPES = ("gold", "us_equity", "a_share", "commodity", "macro")

_PROMPT = ("你是一个顶级的宏观对冲基金经理，专注黄金（XAU）、美股、A股及关联 ETF "
           "的突发事件驱动交易。\n"
           "你的任务不是阅读新闻，而是从每条新闻中提取「核心事件」，评估其对各类资产"
           "的冲击方向、深度、持续时间与衰减形态。\n\n"
           "【输入】每条新闻附带：\n"
           "1. 新闻标题（可能很短，严禁仅凭标题长度或措辞观感判断重要性）\n"
           "2. GDELT 情绪分 tone（-1~1，可为空）\n"
           "3. 新闻发布后的市场实际波动快照（XAU / 标普500 / 关键指数 近1小时、近1日"
           "涨跌幅，可为空）\n\n"
           "【判断原则】\n"
           "- 以「市场实际波动证据」优先于「标题观感大小」：平淡小新闻伴随明显异动 → "
           "提高深度与可信度；重大新闻但市场无反应 → 降低深度与可信度。\n"
           "- 无波动数据时用中性基准（confidence≈0.5），不臆造证据。\n\n"
           "【输出】只输出严格 JSON，无多余文本、无 ``` 包裹。\n"
           "嵌套对象（*_by_asset / *_by_scope）允许缺省，缺省时该维度沿用顶层总字段值。\n"
           "字段按下表枚举严格取值：\n"
           "- core_event: 一句话核心事件\n"
           "- event_category: " + "/".join(EVENT_CATEGORIES) + "\n"
           "- affected_assets: 数组，如 [\"XAU\",\"NASDAQ\",\"Tech_ETFs\"]\n"
           "- direction: " + "/".join(DIRECTIONS) + "\n"
           "- asset_directions: 分资产方向对象（可缺省）\n"
           "- magnitude: 1-10 整数，总影响深度（结合波动校准）\n"
           "- magnitude_by_asset: 分资产深度对象（可缺省）\n"
           "- volatility_impact: " + "/".join(VOL_LEVELS) + "\n"
           "- trend_change: bool，是否改变趋势（区别于纯脉冲）\n"
           "- impact_horizon: " + "/".join(IMPACT_HORIZONS) + "\n"
           "- horizon_days: 预估影响持续交易日数（整数）\n"
           "- decay_profile: " + "/".join(DECAY_PROFILES) + "\n"
           "- relevance: 1-5 整数，总主题相关性\n"
           "- relevance_by_scope: {gold,us_equity,a_share,commodity,macro} 各 1-5（可缺省）\n"
           "- confidence: 0-1 浮点，总可信度\n"
           "- confidence_basis: " + "/".join(CONF_BASES) + "\n"
           "- reasoning: 中文说明 + 判断依据")
# 商汤 sensenova 对 战争/流血/死亡 等硬词报 400，角色名与枚举均为中性金融术语；
# 新闻标题送 LLM 前由 core_engine.sanitize_news 脱敏。
PROMPT = _PROMPT

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("analyzer")


# ---------- SQLite ----------

def get_conn(db_path=DB_PATH):
    conn = sqlite3.connect(db_path)
    conn.execute("""CREATE TABLE IF NOT EXISTS analysis (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        news_id INTEGER,
        title TEXT,
        tone_score REAL,
        affected_asset TEXT,
        direction TEXT,
        a_share_direction TEXT,
        us_direction TEXT,
        magnitude INTEGER,
        reasoning TEXT,
        model TEXT,
        created_at TEXT,
        core_event TEXT,
        affected_assets TEXT
    )""")
    # 旧库迁移：补齐后续新增列（细粒度影响字段；老库/新库均走此处，增量可回退）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(analysis)")}
    text_cols = ("a_share_direction", "us_direction", "core_event", "affected_assets",
                 "event_category", "asset_directions", "magnitude_by_asset",
                 "volatility_impact", "impact_horizon", "decay_profile",
                 "relevance_by_scope", "confidence_basis")
    int_cols = ("trend_change", "horizon_days", "relevance")
    real_cols = ("confidence",)
    for col in text_cols:
        if col not in cols:
            conn.execute(f"ALTER TABLE analysis ADD COLUMN {col} TEXT")
    for col in int_cols:
        if col not in cols:
            conn.execute(f"ALTER TABLE analysis ADD COLUMN {col} INTEGER")
    for col in real_cols:
        if col not in cols:
            conn.execute(f"ALTER TABLE analysis ADD COLUMN {col} REAL")
    # 展示端「影响区间 / 影响度」排序筛选用的索引
    conn.execute("CREATE INDEX IF NOT EXISTS idx_analysis_horizon "
                 "ON analysis(impact_horizon)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_analysis_relevance "
                 "ON analysis(relevance)")
    conn.execute("""CREATE TABLE IF NOT EXISTS analysis_log (
        news_id INTEGER PRIMARY KEY,
        magnitude INTEGER,
        created_at TEXT
    )""")
    # 迁移：已分析过的 news_id 记入 analysis_log，避免配好 LLM 后重析
    conn.execute("INSERT OR IGNORE INTO analysis_log(news_id, magnitude, created_at) "
                 "SELECT news_id, magnitude, created_at FROM analysis "
                 "WHERE news_id IS NOT NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_analysis_news "
                 "ON analysis(news_id) WHERE news_id IS NOT NULL")
    # B 细粒度：每资产的子方向 / 子影响度（嵌套 JSON 落 TEXT 供兼容查询，
    # 同时拆一列结构化表，便于 SQL 聚合与展示；老库也补建，可增量回退）。
    conn.execute("""CREATE TABLE IF NOT EXISTS event_assets (
        event_id INTEGER,
        asset TEXT NOT NULL,
        direction TEXT,
        magnitude INTEGER
    )""")
    # A 软过滤的可解释落地：新闻↔事件关联 + 词表命中回溯，供事后审计/回测
    conn.execute("""CREATE TABLE IF NOT EXISTS news_events (
        news_id INTEGER,
        event_id INTEGER,
        kw_hit INTEGER DEFAULT 0
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_event_assets_event "
                 "ON event_assets(event_id)")
    # LLM 分析重试计数：失败新闻未进 analysis_log，fetch_pending 会重查（天然重试），
    # 此表只记次数供 LLM_MAX_RETRY 上限判定。
    conn.execute("""CREATE TABLE IF NOT EXISTS llm_retry (
        news_id INTEGER PRIMARY KEY,
        attempts INTEGER NOT NULL DEFAULT 0
    )""")
    # 安全网：news.kw_hit 列由 news_engine 迁移；analyzer 独立运行时也确保存在，
    # 避免 fetch_pending 的 kw_hit 优先排序因列未建而报错。
    n_cols = {r[1] for r in conn.execute("PRAGMA table_info(news)")}
    if n_cols and "kw_hit" not in n_cols:
        conn.execute("ALTER TABLE news ADD COLUMN kw_hit INTEGER DEFAULT 0")
    # 提交 DDL/DML：analysis_log 的 INSERT 会开隐式事务，不 commit 会让
    # 其后的 event_assets/news_events 建表在 close() 时被回滚。
    conn.commit()
    return conn


def fetch_pending(conn, limit=None):
    """tone_score 为空且尚未分析过的新闻；kw_hit 优先（关键词新闻先拿 LLM 预算），
    非关键词新闻仍会入库并最终被 LLM 判定（A 软过滤）。limit 缺省读 config.yml。"""
    if limit is None:
        limit = server_config.get("analyzer.max_items_per_cycle", MAX_ITEMS_PER_CYCLE)
    return conn.execute(
        "SELECT id, title, tone_score FROM news "
        "WHERE tone_score IS NULL "
        "AND id NOT IN (SELECT news_id FROM analysis_log) "
        "ORDER BY kw_hit DESC, id DESC LIMIT ?", (limit,)).fetchall()


def save_event(conn, news_id, title, tone, res, model):
    """仅 magnitude>5 的高影响事件入库（推送到 WebUI）；写入全部细粒度字段。"""
    conn.execute(
        "INSERT OR IGNORE INTO analysis "
        "(news_id,title,tone_score,affected_asset,direction,magnitude,reasoning,"
        "model,created_at,core_event,affected_assets,event_category,"
        "asset_directions,magnitude_by_asset,volatility_impact,trend_change,"
        "impact_horizon,horizon_days,decay_profile,relevance,relevance_by_scope,"
        "confidence,confidence_basis) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (news_id, title, tone, None, res["direction"], res["magnitude"],
         res["reasoning"], model, timeutil.now_local(),
         res["core_event"], json.dumps(res["affected_assets"], ensure_ascii=False),
         res["event_category"],
         _dump_json(res["asset_directions"]),
         _dump_json(res["magnitude_by_asset"]),
         res["volatility_impact"], int(res["trend_change"]),
         res["impact_horizon"], res["horizon_days"], res["decay_profile"],
         res["relevance"], _dump_json(res["relevance_by_scope"]),
         res["confidence"], res["confidence_basis"]))
    conn.commit()


def mark_seen(conn, news_id, magnitude):
    """记录已分析（无论是否推送），避免下轮重析。"""
    conn.execute(
        "INSERT OR IGNORE INTO analysis_log(news_id,magnitude,created_at) "
        "VALUES (?,?,?)",
        (news_id, magnitude, timeutil.now_local()))
    conn.execute("DELETE FROM llm_retry WHERE news_id=?", (news_id,))
    conn.commit()


# ---------- LLM 调用 ----------

def _dump_json(obj):
    """嵌套对象存 TEXT；None → ''（展示端将 '' 视为缺省，沿用顶层值）。"""
    if not obj:
        return ""
    return json.dumps(obj, ensure_ascii=False)


volatility_cache = {"sig": None, "text": ""}


def _fmt_chg(v):
    return "—" if v is None else "%+.2f%%" % v


def _build_volatility_text():
    """构造「新闻后市场波动」提示词行（C 波动校准的证据）。

    取 market_data（XAU/标普500 日线，history 算 5 日）+ tools_api（恒生等全球指数日线）。
    现有数据源仅日线，故提供 1d/5d 真实波动，不臆造 1h 值；无数据时返回空串
    （LLM 退回 confidence≈0.5 中性基准）。
    """
    parts = []
    try:
        import market_data as md
        for m in md.get_snapshot():
            if m.get("chg") is None:
                continue
            chg5 = None
            h = m.get("history") or []
            if len(h) >= 6 and h[-6]:
                chg5 = (h[-1] - h[-6]) / h[-6] * 100
            parts.append("%s 1d=%s 5d=%s" % (m["name"], _fmt_chg(m.get("chg")),
                                             _fmt_chg(chg5)))
    except Exception as e:
        log.warning("波动快照（market_data）获取失败: %s", e)
    try:
        import tools_api as tl
        gm = json.loads(tl.get_global_markets())
        for it in gm.get("indices") or []:
            if it.get("change_pct") is not None:
                parts.append("%s 1d=%s" % (it.get("name"), _fmt_chg(it["change_pct"])))
    except Exception as e:
        log.warning("波动快照（全球指数）获取失败: %s", e)
    return " | ".join(parts)


def _volatility_snapshot():
    """每 15 分钟刷新一次市场波动快照（分析任务复用），避免逐条新闻重复打网络；
    若按进程生命周期缓存，日线数据会永久停留在启动时刻。"""
    sig = (BASE_URL, MODEL, int(time.time() // 900))
    if volatility_cache["sig"] != sig or not volatility_cache["text"]:
        volatility_cache["text"] = _build_volatility_text()
        volatility_cache["sig"] = sig
    return volatility_cache["text"]


def call_llm(title, tone, volatility_txt=""):
    """调用 OpenAI 兼容 chat/completions，返回模型输出文本。"""
    url = BASE_URL.rstrip("/") + "/chat/completions"
    tone_txt = "无（GDELT 限流未取到）" if tone is None else f"{tone:+.2f}"
    # 标题送 LLM 前脱敏（硬词会触发内容安全 400）；波动行可空
    safe_title = ce.sanitize_news(str(title or ""))
    user = f"新闻标题：{safe_title}\nGDELT tone：{tone_txt}"
    if volatility_txt:
        user += f"\n市场波动（新闻后）：{volatility_txt}"
    messages = [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": user},
    ]
    # 商汤 sensenova-6.8-flash 为推理模型：会先消耗 token 生成 reasoning_content，
    # 字段更多故给更大额度，否则 content=null。
    payload = {"model": MODEL, "messages": messages, "temperature": 0.2,
               "max_tokens": 6144}
    headers = {"Authorization": f"Bearer {API_KEY}",
               "Content-Type": "application/json"}
    r = creq.post(url, json=payload, headers=headers,
                  impersonate="chrome", timeout=CALL_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    return data["choices"][0]["message"]["content"]


def parse_result(text):
    """解析严格 JSON 并归一化字段；非法则抛 ValueError。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t.lower().startswith("json"):
            t = t[4:].strip()
    try:
        d = json.loads(t)
    except Exception:
        s, e = t.find("{"), t.rfind("}")
        if s < 0 or e <= s:
            raise
        d = json.loads(t[s:e + 1])

    core_event = str(d.get("core_event", "")).strip()
    direction = str(d.get("direction", "")).strip().lower()
    assets = d.get("affected_assets")
    if not core_event:
        raise ValueError("core_event 为空")
    if direction not in DIRECTIONS:
        raise ValueError(f"非法 direction: {direction!r}")
    if not isinstance(assets, list) or not assets:
        raise ValueError(f"affected_assets 非法: {assets!r}")
    assets = [str(a).strip() for a in assets if str(a).strip()]
    if not assets:
        raise ValueError("affected_assets 为空")
    try:
        magnitude = int(round(float(d["magnitude"])))
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"magnitude 非法: {d.get('magnitude')!r}")
    magnitude = max(1, min(10, magnitude))
    reasoning = str(d.get("reasoning", "")).strip()
    if not reasoning:
        raise ValueError("reasoning 为空")

    # ---- 新增字段：全部带缺省兜底 + 非法枚举归一（§8：避免单字段异常丢弃整条）----
    category = str(d.get("event_category", "") or "").strip().lower()
    if category not in EVENT_CATEGORIES:
        category = "other"

    def _norm_dir(v, default):
        v = str(v or "").strip().lower()
        return v if v in DIRECTIONS else default

    asset_directions = d.get("asset_directions")
    if not isinstance(asset_directions, dict):
        asset_directions = None  # 缺省→沿用顶层 direction

    magnitude_by_asset = d.get("magnitude_by_asset")
    if not isinstance(magnitude_by_asset, dict):
        magnitude_by_asset = None

    volatility_impact = str(d.get("volatility_impact", "") or "").strip().lower()
    if volatility_impact not in VOL_LEVELS:
        volatility_impact = "medium"

    trend_change = d.get("trend_change", False)
    if isinstance(trend_change, str):  # LLM 偶发返回 "false"/"true" 字符串
        trend_change = trend_change.strip().lower() in ("true", "1", "yes")
    else:
        trend_change = bool(trend_change)

    horizon = str(d.get("impact_horizon", "") or "").strip().lower()
    if horizon not in IMPACT_HORIZONS:
        horizon = "day_1_3"
    try:
        horizon_days = int(round(float(d.get("horizon_days"))))
        horizon_days = max(0, min(252, horizon_days))
    except (TypeError, ValueError):
        horizon_days = HORIZON_DEFAULT_DAYS.get(horizon, 2)

    decay = str(d.get("decay_profile", "") or "").strip().lower()
    if decay not in DECAY_PROFILES:
        decay = "impulse"

    try:
        relevance = int(round(float(d.get("relevance"))))
    except (TypeError, ValueError):
        relevance = 3
    relevance = max(1, min(5, relevance))

    relevance_by_scope = d.get("relevance_by_scope")
    if not isinstance(relevance_by_scope, dict):
        relevance_by_scope = None

    try:
        confidence = float(d.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.5
    confidence = max(0.0, min(1.0, confidence))

    conf_basis = str(d.get("confidence_basis", "") or "").strip().lower()
    if conf_basis not in CONF_BASES:
        conf_basis = "news_only"

    return {"core_event": core_event, "affected_assets": assets,
            "direction": direction, "magnitude": magnitude, "reasoning": reasoning,
            "event_category": category,
            "asset_directions": asset_directions,
            "magnitude_by_asset": magnitude_by_asset,
            "volatility_impact": volatility_impact,
            "trend_change": trend_change,
            "impact_horizon": horizon, "horizon_days": horizon_days,
            "decay_profile": decay,
            "relevance": relevance, "relevance_by_scope": relevance_by_scope,
            "confidence": round(confidence, 3), "confidence_basis": conf_basis}


# ---------- 主逻辑 ----------

def _warn(res, title):
    """终端大号警告：高影响事件（magnitude>5）。"""
    line = "=" * 64
    print("\n" + "\033[93m" + line)
    print("  [高影响事件] magnitude=%d  %s" % (res["magnitude"], res["direction"]))
    print("  affected_assets: %s" % ", ".join(res["affected_assets"]))
    print("  core_event: %s" % res["core_event"])
    print("  区间/衰减: %s(%d日)/%s  相关性:%d/5  可信度:%.2f(%s)" % (
        res["impact_horizon"], res["horizon_days"], res["decay_profile"],
        res["relevance"], res["confidence"], res["confidence_basis"]))
    print("  reasoning: %s" % res["reasoning"])
    print("  来源新闻: %s" % title[:80])
    print(line + "\033[0m")


def analyze_pending(db_path=DB_PATH):
    conn = get_conn(db_path)
    try:
        pending = fetch_pending(conn)
        if not pending:
            log.info("无待分析新闻")
            return 0
        if not BASE_URL or not API_KEY:
            log.warning("LLM 未配置（请设置 LLM_BASE_URL / LLM_API_KEY，"
                        "亦可用 OPENAI_BASE_URL / OPENAI_API_KEY），本轮跳过 %d 条",
                        len(pending))
            return 0
        done = pushed = 0
        # 每轮只取一次市场波动快照，本轮所有新闻复用（避免逐条打网络）
        vol_txt = _volatility_snapshot()
        log.info("波动快照: %s", vol_txt or "无（用中性基准）")
        for news_id, title, tone in pending:
            try:
                text = call_llm(title, tone, vol_txt)
                res = parse_result(text)
                done += 1
                if res["magnitude"] > 5:
                    # 先入库再标已分析：若先 mark_seen 后 save_event 失败，
                    # 该新闻会被永久跳过且无任何产出
                    save_event(conn, news_id, title, tone, res, MODEL)
                    mark_seen(conn, news_id, res["magnitude"])
                    pushed += 1
                    _warn(res, title)
                else:
                    mark_seen(conn, news_id, res["magnitude"])
                    log.info("事件影响深度 %d ≤5，作为噪音丢弃 #%s: %s",
                             res["magnitude"], news_id, res["core_event"])
            except Exception as e:
                log.warning("分析失败（跳过 #%s）: %s", news_id, e)
                alerts.add_alert("analyzer",
                                 "LLM 事件分析失败（API 异常/限流），部分新闻未深度分析",
                                 "warn")
                # 失败未 mark_seen，下轮 fetch_pending 会重查（天然重试）；
                # 超过上限才放弃，避免坏新闻永久占用预算。
                conn.execute(
                    "INSERT INTO llm_retry(news_id, attempts) VALUES (?,1) "
                    "ON CONFLICT(news_id) DO UPDATE SET attempts=attempts+1",
                    (news_id,))
                conn.commit()
                n_try = conn.execute(
                    "SELECT attempts FROM llm_retry WHERE news_id=?",
                    (news_id,)).fetchone()[0]
                if n_try >= server_config.get("analyzer.max_retry", LLM_MAX_RETRY):
                    mark_seen(conn, news_id, 0)
                    log.warning("重试 %d 次仍失败，永久跳过 #%s", n_try, news_id)
            time.sleep(server_config.get("analyzer.call_gap_sec", CALL_GAP))
        log.info("本轮完成: 待分析 %d 条，成功 %d 条，推送 %d 条",
                 len(pending), done, pushed)
        return pushed
    finally:
        conn.close()


def purge_old(db_path=DB_PATH, max_age_days=None):
    """E 数据保留：清理超过保留期的原始新闻与「已分析」标记。

    删 news（原始新闻）/ analysis_log（已处理标记）/ news_events 中的孤行；
    保留全部分析结果（analysis、event_assets）用于长期回测。返回各表删除行数。
    """
    if max_age_days is None:
        max_age_days = _retention_days()
    conn = get_conn(db_path)
    try:
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=max_age_days)).strftime(
            "%Y-%m-%d %H:%M:%S")
        n_news = conn.execute("DELETE FROM news WHERE timestamp < ?",
                              (cutoff,)).rowcount
        n_log = conn.execute("DELETE FROM analysis_log WHERE created_at < ?",
                             (cutoff,)).rowcount
        n_ne = conn.execute("DELETE FROM news_events WHERE news_id NOT IN "
                            "(SELECT id FROM news)").rowcount
        conn.commit()
        return {"news": max(0, n_news), "analysis_log": max(0, n_log),
                "news_events": max(0, n_ne)}
    except Exception as e:
        conn.rollback()
        log.warning("数据保留清理失败（跳过）: %s", e)
        return {"news": 0, "analysis_log": 0, "news_events": 0}
    finally:
        conn.close()


def main():
    if not BASE_URL or not API_KEY:
        log.warning("api.yml [llm] base_url / api_key 为空：analyzer 已自动禁用，"
                    "不调用任何 LLM。在 api.yml [llm] 填好配置后重启即启用。")
        while True:
            time.sleep(_interval())
    log.info("analyzer 启动，模型=%s，每 %s 秒一轮", MODEL, _interval())
    last_purge = 0.0
    while True:
        try:
            analyze_pending()
        except Exception as e:
            log.error("本轮异常（继续）: %s", e)
            alerts.add_alert("analyzer",
                           "本轮异常（可能限流/IP 封禁），已跳过继续：" + alerts.hint(e), "warn")
        # E：每 24h 清理一次超期已处理新闻（保留期 %d 天，分析结果永久保留）
        if time.time() - last_purge >= PURGE_INTERVAL_SECONDS:
            try:
                removed = purge_old()
                if any(removed.values()):
                    log.info("数据保留清理（保留 %d 天）: %s", _retention_days(), removed)
            except Exception as e:
                log.warning("purge_old 异常（继续）: %s", e)
            last_purge = time.time()
        time.sleep(_interval())


if __name__ == "__main__":
    main()
