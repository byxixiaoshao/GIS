#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宏观政策抓取脚本（fetch_policies.py）

数据来源（全部为官方政策源，非新闻快讯）：
- 国内：中国政府网政策文件库 API（国务院公文 + 部门文件，真政策原件）
- 海外：美联储官方 RSS（新闻发布 / 官员讲话）

注：早期版本曾用新浪7x24/东方财富快讯按关键词过滤充作政策，导致与新闻页内容
高度重叠（快讯本质是新闻）。现已改为直接抓官方政策原件，与新闻源彻底区分。

安全约束（贯穿）：
- 每个源独立 try-except + timeout；任一源失败/超时直接跳过，绝不卡死主线程。
- 抓取后统一入库 data/tools.db 的 policies 表。
- 支持海外源不可达时清晰打印诊断日志，便于说明部分抓取不到的原因。

CLI：
    python fetch_policies.py            # 抓全部（国内+海外）
    python fetch_policies.py --domestic # 仅国内
    python fetch_policies.py --overseas # 仅海外
"""
import argparse
import datetime
import json
import logging
import os
import socket
import sys
import warnings
import xml.etree.ElementTree as ET

warnings.filterwarnings("ignore")

import feedparser  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, _ROOT)
_MON = os.path.join(_ROOT, "body")
if _MON not in sys.path:
    sys.path.insert(0, _MON)
from body.utils import apiconfig
from body.utils import timeutil  # noqa: E402
from body.core.data_engine import tools_api as ta  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S")
log = logging.getLogger("fetch_policies")

# 海外源 socket 级超时，避免 feedparser 内部请求悬挂
socket.setdefaulttimeout(8)
OVERSEAS_TIMEOUT = 8  # 秒
DIAGNOSTICS = []  # 收集各源抓取诊断信息


def _diag(source, ok, count=0, detail=""):
    """记录单个源的抓取结果，供最终诊断日志输出。"""
    status = "OK" if ok else "SKIP"
    msg = "[{}] {}：抓到 {} 条{}".format(
        status, source, count, ("｜" + detail) if detail else "")
    DIAGNOSTICS.append({"source": source, "ok": ok, "count": count,
                        "detail": detail})
    log.info(msg)


# ================= 国内源 =================

GOV_CN_API = (str(apiconfig.get("policy", "gov_search_url",
    "https://sousuo.www.gov.cn/search-gov/data"
    "?t=zhengcelibrary&q=&timetype=timeqb&mintime=&maxtime="
    "&sort=pubtime&sortType=1&searchfield=title"
    "&pcodeJiguan=&childtype=&subchildtype=&tsbq=&filetype="
    "&p={page}&n={n}")))


def fetch_govcn_policies(pages=3, per_page=20):
    """中国政府网政策文件库（真政策原件）。

    拉取国务院公文(gongwen) + 部门文件(bumenfile)，返回
    [(title, summary, url, source, 'domestic', publish_time)]。
    pubtime 为毫秒时间戳。
    """
    try:
        from curl_cffi import requests as creq
    except Exception as e:
        _diag("国内-中国政府网政策库", False, 0,
              "curl_cffi 不可用 {}".format(type(e).__name__))
        return []
    rows = []
    seen = set()
    try:
        for page in range(1, pages + 1):
            url = GOV_CN_API.format(page=page, n=per_page)
            r = creq.get(url, impersonate="chrome",
                         timeout=OVERSEAS_TIMEOUT)
            cm = r.json()["searchVO"]["catMap"]
            for cat, label in (("gongwen", "国务院文件"),
                               ("bumenfile", "部委文件")):
                for it in (cm.get(cat, {}).get("listVO") or []):
                    title = _strip_html(str(it.get("title") or "")).strip()
                    if not title or title in seen:
                        continue
                    seen.add(title)
                    summary = _strip_html(
                        str(it.get("summary") or "")).strip()[:400]
                    # pubtime 毫秒时间戳 -> 标准化
                    pt = it.get("pubtime")
                    pub = ""
                    if pt:
                        try:
                            pub = datetime.datetime.fromtimestamp(
                                int(pt) / 1000).strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            pub = str(pt)
                    link = str(it.get("url") or "").strip()
                    puborg = _strip_html(
                        str(it.get("puborg") or "")).strip()
                    source = "中国政府网-{}".format(label)
                    if puborg:
                        source += "（{}）".format(puborg[:12])
                    rows.append((title, summary or title, link, source,
                                 "CN", pub))
    except Exception as e:
        _diag("国内-中国政府网政策库", False, len(rows),
              "请求/解析失败 {}".format(type(e).__name__))
        return rows
    _diag("国内-中国政府网政策库", True, len(rows))
    return rows


# ================= 海外源 =================

def fetch_feedparser(url, source_name, region, content_tag=None, max_items=15):
    """通用 RSS 抓取（feedparser）。失败/超时返回 []，绝不抛出。"""
    try:
        d = feedparser.parse(url)
        entries = d.entries or []
    except Exception as e:
        _diag("海外-" + source_name, False, 0,
              "feedparser 失败 {}".format(type(e).__name__))
        return []
    if not entries:
        # feedparser 解析成功但 0 条，多为网络不可达或被墙
        bozo = getattr(d, "bozo", False)
        _diag("海外-" + source_name, False, 0,
              "0 条（网络不可达/被墙）bozo={}".format(bozo))
        return []
    rows = []
    for e in entries[:max_items]:
        title = (getattr(e, "title", "") or "").strip()
        if not title:
            continue
        summary = ""
        if content_tag:
            summary = (getattr(e, content_tag, "") or "")
        if not summary:
            # 依次回退 summary / description / content:encoded（部分源用命名空间）
            summary = (getattr(e, "summary", "")
                       or getattr(e, "description", "")
                       or getattr(e, "content", "")
                       or getattr(e, "content_encoded", "") or "")
        if isinstance(summary, list):
            summary = " ".join(str(x.get("value", ""))
                               for x in summary if isinstance(x, dict))
        summary = _strip_html(str(summary)).strip()[:400]
        pub = (getattr(e, "published", "") or getattr(e, "updated", "") or "").strip()
        link = (getattr(e, "link", "") or "").strip()
        rows.append((title, summary or title, link, source_name, region, pub))
    _diag("海外-" + source_name, True, len(rows))
    return rows


def fetch_overseas_policies():
    """海外官方 RSS：美联储 + 白宫 + 欧洲央行 + 日本央行。逐源 try-except + timeout。"""
    rows = []
    # 美联储新闻发布
    rows += fetch_feedparser(
        str(apiconfig.get("policy", "fed_news_url", "https://www.federalreserve.gov/feeds/press_all.xml")),
        "美联储-新闻发布", "US", max_items=12)
    # 美联储官员讲话
    rows += fetch_feedparser(
        str(apiconfig.get("policy", "fed_speeches_url", "https://www.federalreserve.gov/feeds/speeches.xml")),
        "美联储-官员讲话", "US", max_items=12)
    # 欧洲央行（ECB）新闻发布 RSS
    rows += fetch_feedparser(
        str(apiconfig.get("policy", "ecb_news_url", "https://www.ecb.europa.eu/rss/press.html")),
        "欧洲央行-新闻发布", "EU", max_items=12)
    # 日本央行（BOJ）英文新闻发布 RSS
    rows += fetch_feedparser(
        str(apiconfig.get("policy", "boj_news_url", "https://www.boj.or.jp/en/news/press/data/rss.xml")),
        "日本央行-新闻发布", "JP", max_items=12)
    # 英格兰银行（BoE）英文新闻 RSS
    rows += fetch_feedparser(
        str(apiconfig.get("policy", "boe_news_url", "https://www.bankofengland.co.uk/rss/news")),
        "英格兰银行-新闻", "UK", max_items=12)
    # 白宫官方 RSS（可能被墙，失败自动跳过）
    rows += fetch_feedparser(
        str(apiconfig.get("policy", "whitehouse_url", "https://www.whitehouse.gov/feed/")),
        "白宫", "US", max_items=12)
    return rows


def _strip_html(text):
    """粗略去除 RSS summary 中的 HTML 标签。"""
    import re
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# ================= 入库 =================

def _normalize_pub(pub):
    """标准化 publish_time 为本地 'YYYY-MM-DD HH:MM:SS'，便于时间倒序；
    无法解析则原样返回（复用 timeutil.norm_local：RFC2822/ISO/时间戳，
    带时区的一律转本地，避免与本地入库行相差 8 小时）。"""
    return timeutil.norm_local(pub, default=str(pub or "").strip())


def save_policies(rows):
    """统一入库 policies 表。返回新增条数。"""
    if not rows:
        return 0
    now = timeutil.now_local()
    # 会议打标（政治局/中央经济工作/两会/国常会/人大/政协）——复用 policy 域规则
    try:
        from body.intel.policy.collect import _is_meeting
    except Exception:
        _is_meeting = lambda t: False
    prepared = []
    seen = set()
    for (title, content, url, source, region, pub) in rows:
        title = (title or "").strip()
        if not title:
            continue
        pub_n = _normalize_pub(pub)
        # 按 (title, publish_time) 去重，避免重复抓取产生重复行
        key = (title, pub_n)
        if key in seen:
            continue
        seen.add(key)
        meeting = 1 if _is_meeting(title) else 0
        prepared.append((title, source, pub_n, region, content or "", url or "", now, meeting))
    conn = ta.get_conn("policy")
    try:
        # 兼容旧表（无 meeting 列）：新增列
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(policies)").fetchall()]
        if "meeting" not in cols:
            conn.execute("ALTER TABLE policies ADD COLUMN meeting INTEGER DEFAULT 0")
            conn.commit()
        before = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        conn.executemany(
            "INSERT OR IGNORE INTO policies "
            "(title,source,publish_time,region,content,url,created_at,meeting) "
            "VALUES (?,?,?,?,?,?,?,?)", prepared)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        log.info("政策入库：%d 条提交，新增 %d 条", len(prepared), after - before)
        return after - before
    finally:
        conn.close()


def fetch_all(domestic=True, overseas=True):
    """抓取全部政策源并入库。返回入库条数。"""
    rows = []
    if domestic:
        log.info("===== 抓取国内官方政策（中国政府网政策文件库）=====")
        rows += fetch_govcn_policies()
    if overseas:
        log.info("===== 抓取海外官方 RSS（美联储）=====")
        rows += fetch_overseas_policies()
    log.info("===== 合计候选 %d 条，开始入库 =====", len(rows))
    return save_policies(rows)


def print_diagnostics():
    """输出各源诊断结果，说明哪些抓到了、哪些因网络原因跳过。"""
    print("\n" + "=" * 60)
    print("抓取诊断日志（DIAGNOSTICS）")
    print("=" * 60)
    ok_n = sum(1 for d in DIAGNOSTICS if d["ok"])
    for d in DIAGNOSTICS:
        flag = "[OK]  " if d["ok"] else "[SKIP]"
        reason = "｜原因：{}".format(d["detail"]) if d["detail"] else ""
        print("  {} {:<22} 抓到 {:>3} 条{}".format(
            flag, d["source"], d["count"], reason))
    print("-" * 60)
    print("  成功 {} 个源，跳过 {} 个源".format(
        ok_n, len(DIAGNOSTICS) - ok_n))
    skipped = [d for d in DIAGNOSTICS if not d["ok"]]
    if skipped:
        print("  说明：被跳过的源多为海外官方站点，因当前网络环境"
              "（境外访问受限/被墙）请求超时或返回 0 条，已按设计安全跳过，"
              "不影响其余源正常入库。")
    print("=" * 60 + "\n")


POLICY_DOCS_INTERVAL_H = 12  # 官方原件低频（按日/周发布），节流间隔


def ingest_policy_docs(force=False):
    """官方政策原件自动入库（政府网公文 + 海外央行 RSS），带 source_health 节流。

    与 tools_api.ingest_policies（官方快讯，webapp 每轮）互补，写同一 policies 表。
    低频默认 12h 一次：官方原件按日/周发布，频繁抓无益且易被限流。
    由 webapp 后台轮调用（启动即抓，首轮无记录立即执行），不再依赖手动 CLI。
    返回 (ok, added, msg)。
    """
    conn = ta.get_conn("shared")
    try:
        row = conn.execute(
            "SELECT updated_at FROM source_health WHERE source='policy_docs' "
            "AND status='ok'").fetchone()
        if row and not force:
            import time as _t
            if _t.time() - float(row["updated_at"]) < POLICY_DOCS_INTERVAL_H * 3600:
                return (True, 0, "节流中")
    except Exception:
        pass
    finally:
        conn.close()
    try:
        added = fetch_all()
        try:
            from body.external.webui import source_health
            source_health.record("policy_docs", True)
        except Exception:
            pass
        return (True, added, "官方政策原件入库")
    except Exception as e:
        try:
            from body.external.webui import source_health
            source_health.record("policy_docs", False, str(e)[:80])
        except Exception:
            pass
        return (False, 0, "官方政策抓取失败: %s" % e)


def main():
    """宏观政策抓取脚本入口：--domestic/--overseas 过滤，抓取后打印诊断与新增数。"""
    ap = argparse.ArgumentParser(description="宏观政策抓取脚本")
    ap.add_argument("--domestic", action="store_true", help="仅抓国内源")
    ap.add_argument("--overseas", action="store_true", help="仅抓海外源")
    a = ap.parse_args()
    domestic = True
    overseas = True
    if a.domestic and not a.overseas:
        overseas = False
    elif a.overseas and not a.domestic:
        domestic = False
    added = fetch_all(domestic=domestic, overseas=overseas)
    print_diagnostics()
    print("本次新增政策条数：{}".format(added))
    return 0


if __name__ == "__main__":
    sys.exit(main())
