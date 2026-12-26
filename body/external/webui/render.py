"""WebUI 共享渲染层：templates + _render + _page_window + 模板/路由辅助函数。

接口整合（S7+）：main.py 与各域 register_routes(app) 共用本模块渲染模板与辅助
函数，避免把 _render/templates 及各辅助函数重复定义、也避免 main 与各域循环依赖。
模板热更新：每次渲染清空模板缓存强制重编译（PRoot 下 Jinja auto_reload 的
mtime 判断不可靠，模板改动靠本机制即时生效）。
"""
import html as _html
import json as _json
import os

from fastapi.templating import Jinja2Templates

_HERE = os.path.dirname(os.path.abspath(__file__))  # webapp/

templates = Jinja2Templates(directory=os.path.join(_HERE, "templates"))


def _render(request, name, **ctx):
    """渲染模板；若 ctx 含 page/pages 则自动注入分页窗口供 pager 使用。"""
    # 每次渲染清空模板缓存强制重编译：PRoot 下 Jinja auto_reload 的 mtime 判断不可靠，
    # 模板改动靠本机制即时生效（不改代码/不重启进程）。
    templates.env.cache.clear()
    ctx.setdefault("request", request)
    if "page" in ctx and "pages" in ctx:
        ctx.setdefault("page_window", _page_window(ctx["page"], ctx["pages"]))
    return templates.TemplateResponse(request, name, ctx)


def _page_window(page, pages, radius=2):
    """返回带省略占位(None)的页码窗口，如 [1,'...',4,5,6,'...',20]。"""
    if pages <= 7 + 2 * radius:
        return list(range(1, pages + 1))
    keep = {1, pages, page}
    keep.update(range(page - radius, page + radius + 1))
    keep = {p for p in keep if 1 <= p <= pages}
    ordered = sorted(keep)
    out = []
    prev = 0
    for p in ordered:
        if prev and p - prev > 1:
            out.append(None)
        out.append(p)
        prev = p
    return out


# ---- 模板/路由辅助函数（原 main.py 内联，各域 register_routes 共用） ----

def _is_htmx(request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _chg_cls(v):
    if v is None:
        return "flat"
    return "up" if v > 0 else ("down" if v < 0 else "flat")


def _arrow(v):
    if v is None:
        return ""
    return "▲" if v > 0 else ("▼" if v < 0 else "—")


def chg_html(v, digits=2):
    if v is None:
        return '<span class="flat">—</span>'
    return f'<span class="{_chg_cls(v)}">{_arrow(v)} {v:+.{digits}f}%</span>'


def chg_pill(v, digits=2):
    """卡片里的涨跌胶囊（表格仍用 chg_html 的纯色文字）。"""
    if v is None:
        return '<span class="pill pill--num">—</span>'
    cls = "up" if v > 0 else ("down" if v < 0 else "")
    return f'<span class="pill pill--num pill--{cls}">{_arrow(v)} {v:+.{digits}f}%</span>'


def state_pill(s):
    """技术形态标签：多头/空头着色，其余中性。s 来自库，插入 HTML 前转义。"""
    if not s:
        return '<span class="flat">—</span>'
    s = str(s)
    cls = "up" if "多" in s else ("down" if "空" in s else "")
    return f'<span class="pill pill--{cls}">{_html.escape(s)}</span>'


def _mkt_dot_cls(sess):
    """市场状态圆点：开市绿 / 盘前盘后（可交易）黄 / 闭市灰。"""
    if sess.get("is_open"):
        return "is-open"
    return "is-ext" if sess.get("allow") else "is-closed"


def mkt_pill(symbol):
    """列表逐行的市场交易状态简述：圆点 + 短标签。未知市场返回空串（不显示）。
    悬停 title 给出市场 / 交易所本地时间 / 下次开盘（阶段详情）。"""
    try:
        from body.core.crawler import market_clock as mkt
        s = mkt.get_session(symbol)
    except Exception:
        return ""
    if not s.get("market"):
        return ""
    tip = s["market_label"]
    ln = (s.get("detail") or {}).get("local_now", "")
    if ln:
        tip += " · " + ln
    if s.get("next_open_label"):
        tip += " · 下次开盘 " + s["next_open_label"]
    return ('<span class="mst" title="%s"><i class="mst-dot %s"></i>%s</span>'
            % (_html.escape(tip, quote=True), _mkt_dot_cls(s), _html.escape(str(s["label"]))))


def mkt_status(symbol):
    """标的详情的阶段详情块：圆点 + 市场 + 状态 + 交易所本地时间 + 下次开盘/延长时段。"""
    try:
        from body.core.crawler import market_clock as mkt
        s = mkt.get_session(symbol)
    except Exception:
        return ""
    if not s.get("market"):
        return ""
    ln = (s.get("detail") or {}).get("local_now", "")
    # local_now 形如 "2026-12-11 12:35:45 Fri" → 只取 "12:35 Fri"
    p = ln.split()
    local_short = (p[1][:5] + " " + p[2]) if len(p) >= 3 else ln
    extra = ""
    if s.get("next_open_label"):
        extra = "下次开盘 " + s["next_open_label"]
    elif s.get("extended_hours"):
        extra = "延长交易时段"
    return ('<span class="mst mst--full">'
            '<i class="mst-dot %s"></i><b>%s</b>'
            '<span class="mst-label">%s</span>'
            '<span class="mst-meta">交易所时间 %s%s</span></span>'
            % (_mkt_dot_cls(s), _html.escape(str(s["market_label"])),
               _html.escape(str(s["label"])), _html.escape(local_short),
               (' · ' + _html.escape(extra)) if extra else ""))


def safe_url(u):
    """URL 白名单：只放行 http/https（外部抓取的 url 可能被注入 javascript: 等），
    其余一律退化为 '#'；放行的也做 HTML 属性转义。"""
    u = str(u or "").strip()
    low = u.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return _html.escape(u, quote=True)
    return "#"


def _risk_level(score):
    """地缘风险指数 → 量测条配色档位。"""
    if score is None:
        return "calm"
    return "hot" if score >= 70 else ("warm" if score >= 40 else "calm")


def _last_update(rows):
    """快照里最新的时间戳。updated_at 为主；兼容修复前的旧行（时间在 bars、updated_at 填 0）。"""
    vals = [str(v) for r in rows for v in (r.get("updated_at"), r.get("bars"))
            if v and len(str(v)) >= 10]
    return max(vals) if vals else ""


def assets_text(raw):
    """LLM 落库的影响资产是 JSON 数组字符串，展示时去掉括号和引号。"""
    s = (raw or "").strip()
    if s.startswith("["):
        try:
            items = _json.loads(s)
        except ValueError:
            return s
        if isinstance(items, list):
            return " · ".join(str(x).strip() for x in items if str(x).strip())
    return s


def macro_num(v):
    """宏观卡片数值：千分位 + 去掉浮点长尾（45893.123456 → 45,893.12，2.88 → 2.88）。"""
    if v is None:
        return "—"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v)
    s = format(x, ",.4f") if abs(x) < 1000 else format(x, ",.2f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _risk_tier(score):
    """地缘风险指数分级：(标签, CSS 类)。与 finance_macro 的分级口径一致。"""
    if score is None:
        return ("—", "flat")
    if score >= 70:
        return ("避险情绪极强", "down")
    if score >= 40:
        return ("避险情绪偏强", "down")
    if score >= 15:
        return ("避险情绪温和", "flat")
    return ("地缘环境平稳", "flat")
