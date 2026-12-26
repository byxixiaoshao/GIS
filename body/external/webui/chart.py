"""ECharts 图表数据：webapp 前端专用，零 plotly/streamlit 依赖。

后端只产出纯数据（x 轴 + 序列），网格/坐标轴/提示框/配色/字号全部由
static/js/app.js 读取 theme.css 的 CSS 变量后注入，因此改主题只需改 CSS。
"""

import datetime
import json


def _dual_axis(series, days=None):
    """量级或波动差异过大时给第二条序列单独右轴，否则两条线会压成一条。

    days：只按最近 N 个自然日（前端默认可见区间）判定，避免 20 年长序列的
    历史极值把当前视图压扁；None 表示按全量判定。
    """
    ranges = []
    for s in series:
        vals, xs = s["data"], s.get("x")
        if days and xs and len(xs) == len(vals):
            try:
                cutoff = (datetime.date.fromisoformat(xs[-1][:10])
                          - datetime.timedelta(days=days)).isoformat()
                vals = [v for x, v in zip(xs, vals) if x[:10] >= cutoff]
            except (TypeError, ValueError):
                pass
        vals = [v for v in vals if v is not None]
        if len(vals) >= 2:
            ranges.append((min(vals), max(vals)))
    if len(ranges) < 2:
        return False
    # 取值区间不重叠（黄金 4000 vs 标普 7000）时同轴必然把低的那条压成直线
    for i in range(len(ranges)):
        for j in range(i + 1, len(ranges)):
            a, b = ranges[i], ranges[j]
            if a[1] < b[0] or b[1] < a[0]:
                return True
    spans = [hi / lo for lo, hi in ranges if lo > 0]
    return len(spans) >= 2 and max(spans) / min(spans) > 4


def line_chart(series, x=None, x_type="category", zoom=False, height=320, unit="",
               dual_days=None):
    """series: [{"name": str, "data": [数值...], "x": [日期...](可选)}]；x 为空时用 1..N 序号。

    时间轴下 data 序列化为 [x, y] 对，每条序列用各自的 x，避免多标的日期长度不一致时错位。
    """
    series = [s for s in series if s.get("data")]
    if not series:
        return None
    n = max(len(s["data"]) for s in series)
    dual = _dual_axis(series, dual_days)
    out = []
    for i, s in enumerate(series):
        data = list(s["data"])
        sparse = len(data) <= max(2, n // 3)
        if x_type == "time":
            xs = list(s.get("x") or x or [])
            data = [[xs[j], data[j]] for j in range(min(len(xs), len(data)))]
        elif len(data) < n:
            # 降级数据源只给最近几根 K 线时左对齐会把线段压在最左边，右对齐到最新交易日
            data = [None] * (n - len(data)) + data
        out.append({"name": s["name"], "data": data,
                    "axis": 1 if (dual and i) else 0, "sparse": sparse})
    return {
        "xType": x_type,
        "x": list(x) if x else list(range(1, n + 1)),
        "series": out,
        "dualAxis": dual,
        "zoom": zoom,
        "height": height,
        "unit": unit,
    }


def price_chart(histories, height=340):
    """多标的近 N 交易日收盘价（序号轴）。histories: [(name, [close...]), ...]"""
    return line_chart([{"name": n, "data": h} for n, h in histories],
                      height=height, unit="USD")


def dated_chart(series, height=380, dual_days=None):
    """多标的真实日期轴走势。series: [(name, [date...], [close...]), ...]

    dual_days 需与模板的 data-range-default 对齐（1y=365、1m=31），双轴按该窗口判定。
    """
    series = [s for s in series if s[2]]
    if not series:
        return None
    return line_chart([{"name": n, "data": c, "x": d} for n, d, c in series],
                      x=series[0][1], x_type="time", zoom=True, height=height,
                      dual_days=dual_days)


def trend_chart(dates, closes, name="", height=360):
    """单标的带日期轴走势（标的详情）。"""
    if not closes:
        return None
    return line_chart([{"name": name or "收盘", "data": closes, "x": dates}],
                      x=dates, x_type="time", zoom=True, height=height)


def sparkline(values, width=104, height=30, pad=2):
    """迷你走势（卡片右上角），返回可直接插入的 SVG 字符串。"""
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    step = (width - 2 * pad) / (len(vals) - 1)
    pts = ["%.1f,%.1f" % (pad + i * step,
                          height - pad - (v - lo) / span * (height - 2 * pad))
           for i, v in enumerate(vals)]
    line = "M" + " L".join(pts)
    area = "%s L%.1f,%d L%.1f,%d Z" % (line, width - pad, height, pad, height)
    return ('<svg class="spark" viewBox="0 0 %d %d" preserveAspectRatio="none" '
            'aria-hidden="true" focusable="false">'
            '<path class="spark-area" d="%s"/><path class="spark-line" d="%s"/>'
            '</svg>') % (width, height, area, line)


def to_json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
