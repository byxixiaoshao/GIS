"""政策官方源（POLICY_SOURCES 重构）的离线 pytest 用例。

验证「政策只来自官方平台、不含新闻聚合源」的约束：
- POLICY_SOURCES 不含新闻源（新浪7x24/金十/CNBC/MarketWatch/FXStreet）；
- POLICY_SOURCES 含官方源（美联储/欧央行/日央行/欧委会 RSS + 央行/财政部官网）；
- _parse_govcn_list 能解析官方部委列表 HTML（href 带 YYYYMMDD 提日期）；
- _govcn_items 解析为空（限流/结构变化）抛 ValueError；
- fetch_policy_events 对官方源默认全收（不按新闻关键词过滤），显式 keywords 才过滤。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_policy_sources.py -v
"""
import datetime
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "finance_macro"))
# finance_macro 是包（from body._shared import ... 需要工作区根在 path）
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

import body.core.data_engine.core_engine as ce

# 官方源（本容器实测可达/已接入）
_OFFICIAL = {"美联储-货币政策新闻", "美联储-全部新闻", "欧洲央行-新闻发布",
             "日本央行-动态", "欧委会-Presscorner", "美国财政部-公告",
             "央行-新闻发布", "央行-公开市场操作", "财政部-政策发布"}
# 新闻聚合源（不得出现在政策源里）
_NEWS = {"新浪财经7x24", "金十快讯", "CNBC-World", "CNBC-Economy", "MarketWatch", "FXStreet"}


def test_policy_sources_no_news():
    """政策源必须不含新闻聚合源。"""
    names = {s["name"] for s in ce.POLICY_SOURCES}
    assert not (names & _NEWS), f"政策源混入新闻源: {names & _NEWS}"


def test_policy_sources_has_official():
    """政策源必须覆盖核心官方平台（央行/海外央行/欧委会）。"""
    names = {s["name"] for s in ce.POLICY_SOURCES}
    assert _OFFICIAL <= names, f"缺官方源: {_OFFICIAL - names}"


def test_source_kinds_valid():
    """每种 kind 的必需字段：govcn 要 url+referer，rss 要 url，us_treasury 走 manifest。"""
    for s in ce.POLICY_SOURCES:
        assert s["kind"] in ("rss", "govcn", "us_treasury"), \
            f"{s['name']} kind 异常: {s['kind']}"
        if s["kind"] == "govcn":
            assert s.get("url") and s.get("referer"), f"{s['name']} 缺 url/referer"
        elif s["kind"] == "rss":
            assert s.get("url"), f"{s['name']} 缺 url"


def test_region_keywords_subregions():
    """region 细分：必须能区分到国家/地区（含英国/韩国），且英国已从欧盟关键词拆出。"""
    for code in ("CN", "US", "EU", "UK", "JP", "KR", "HK", "ME"):
        assert code in ce.REGION_KEYWORDS, f"缺 region 码 {code}"
    eu_kw = set(ce.REGION_KEYWORDS["EU"])
    uk_kw = set(ce.REGION_KEYWORDS["UK"])
    # 英国相关词不应再留在欧盟关键词里（否则英国内容会被误标 EU）
    assert not ({"英国", "britain", "london"} & eu_kw), "英国词仍混在 EU 关键词"
    # 英国/韩国内容能命中对应码
    assert ce.detect_region("英国央行公布利率决议") == "UK"
    assert ce.detect_region("韩国央行宣布下调基准利率") == "KR"
    assert ce.detect_region("Bank of Japan releases BOJ statement") == "JP"


def test_policies_template_region_names():
    """政策表 pill 显示中文地区名（非国内/海外二分），筛选下拉按地区码。"""
    tdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "external", "webui", "templates")
    tbl = open(os.path.join(tdir, "partials", "policies_table.html"), encoding="utf-8").read()
    for name in ("中国", "美国", "欧盟", "英国", "日本", "韩国", "香港", "中东"):
        assert name in tbl, f"政策表缺地区名: {name}"
    page = open(os.path.join(tdir, "pages", "policies.html"), encoding="utf-8").read()
    # 下拉按 region 码细分，不再是国内/海外二分
    assert 'value="US"' in page and 'value="KR"' in page and 'value="UK"' in page
    assert 'value="国内"' not in page and 'value="海外"' not in page


def test_fetch_policy_events_official_full_collect(monkeypatch):
    """官方源（含 us_treasury）默认全收：不按新闻关键词过滤，显式 keywords 才过滤。"""
    published = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2))
    stamp = published.strftime("%Y-%m-%d %H:%M:%S GMT")
    fed = [{"title": "Federal Reserve Board finalizes rule", "url": "http://x/1",
            "source": "美联储-全部新闻", "published": stamp}]
    monkeypatch.setattr(ce, "_rss_items", lambda url, limit: fed)
    us = [{"title": "Treasury Announces Sanctions Actions", "url": "http://x/2",
           "source": "美国财政部-公告", "published": published.strftime("%Y-%m-%dT%H:%M:%SZ")}]
    monkeypatch.setattr(ce, "_us_treasury_items", lambda limit: us)
    items = ce.fetch_policy_events(hours=168, max_per_source=25)
    titles = [i["title"] for i in items]
    assert any("finalizes rule" in t for t in titles), "美联储官方公告被关键词过滤掉了"
    assert any("Sanctions" in t for t in titles), "美国财政部官方公告被关键词过滤掉了"


def test_parse_govcn_list():
    """官方部委列表 HTML 解析：href 带 YYYYMMDD，title 提取，日期从 URL 取。"""
    html = (
        '<ul><li><a href="/goutongjiaoliu/113456/113469/2026120819273095979/index.html" '
        'title="“十五五”票据市场基础设施建设与高质量发展座谈会在沪召开">锚文本</a></li>'
        '<li><a href="/zhengcehuobisi/125207/125213/125431/125475/2026120708542411321/index.html" '
        'title="公开市场业务交易公告 [2026]第237号">公告</a></li></ul>'
    )
    items = ce._parse_govcn_list(html, "央行-新闻发布")
    assert len(items) == 2
    # title 属性优先于锚文本
    assert items[0]["title"].startswith("“十五五”")
    assert items[1]["published"] == "2026-12-07"
    assert "公开市场业务交易公告" in items[1]["title"]
    # 相对路径补全为绝对
    assert items[0]["url"].startswith("https://www.gov.cn/")


def test_parse_govcn_list_mof():
    """财政部列表模式：href 为 .../YYYYMM/tYYYYMMDD_XXXXXX.htm（非 index.html），
    日期从 tYYYYMMDD 提取；纯日期锚文本（导航/分页）应跳过。"""
    html = (
        '<a href="http://nys.mof.gov.cn/czpjZhengCeFaBu_2_2/202611/t20261124_4005326.htm" '
        'title="财政部等五部门制定印发 《常态化帮扶资金绩效评价办法》"></a>'
        '<a href="https://tfs.mof.gov.cn/zhengcefabu/202611/t20261111_4004415.htm" '
        'title="《财政部门行使行政处罚裁量权指导规范》修订印发"></a>'
        '<a href="/some/20261209/pure-date">20261209</a>'
    )
    items = ce._parse_govcn_list(html, "财政部-政策发布")
    assert len(items) == 2
    assert items[0]["published"] == "2026-11-24"
    assert items[1]["published"] == "2026-11-11"
    assert items[0]["title"].startswith("财政部等五部门")


def test_parse_govcn_list_empty_raises():
    """解析为空（限流空列表/结构变化）返回空列表（由 _govcn_items 抛 ValueError）。"""
    html = "<html><body>限流空页面</body></html>"
    assert ce._parse_govcn_list(html, "财政部-政策发布") == []


def test_govcn_items_limited(monkeypatch):
    """_govcn_items 连续空响应（限流）抛 ValueError，供 fetch_policy_events 记 health。"""
    class _Resp:
        text = "<html><body></body></html>"
    monkeypatch.setattr(ce.creq, "get", lambda *a, **k: _Resp())
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(ValueError):
        ce._govcn_items("http://x/index.html", "央行-新闻发布", referer="http://x/")


def test_official_not_filtered_by_default(monkeypatch):
    """官方源默认全收：不按新闻关键词过滤（防漏「会见/金融稳定报告」）。"""
    # 打桩 _rss_items 返回一个不含任何政策关键词的标题
    monkeypatch.setattr(ce, "_rss_items", lambda url, limit: [{
        "title": "Meeting with international organization heads",
        "url": "http://x", "source": "央行-新闻发布", "published": "2026-12-08"}])
    # 用仅含 govcn/rss 的源跑
    items = ce.fetch_policy_events(keywords=None, hours=100000, max_per_source=10)
    # 时间过滤放宽（hours 很大），确认全收（标题无关键词也保留）
    titles = [i["title"] for i in items]
    assert any("Meeting with international organization" in t for t in titles), "官方源被关键词过滤漏掉"


def test_explicit_keywords_filter_official():
    """显式传 keywords 时官方源也按词过滤（查询「关税」应命中含关税的）。"""
    assert ce._hit("国务院关税税则委员会公告", {"关税"})
    assert not ce._hit("公开市场业务交易公告 [2026]第238号", {"关税"})
