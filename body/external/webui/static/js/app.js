/* 前端交互：ECharts 渲染 + htmx 局部刷新增强 + 移动端导航 + 自动轮询。
   配色/字号全部读取 theme.css 的 CSS 变量，改主题只需改 CSS。 */
(function () {
  "use strict";

  /* ---------- 主题 token ---------- */
  function tokens() {
    var cs = getComputedStyle(document.documentElement);
    function g(name, fallback) {
      var v = (cs.getPropertyValue(name) || "").trim();
      return v || fallback;
    }
    return {
      text: g("--text", "#ececed"),
      dim: g("--text-dim", "#a2a2a9"),
      faint: g("--text-faint", "#6d6d75"),
      border: g("--border", "#222226"),
      strong: g("--border-strong", "#34343b"),
      surface: g("--surface", "#111113"),
      surface2: g("--surface-2", "#17171a"),
      accent: g("--accent", "#e0b341"),
      up: g("--up", "#30c176"),
      down: g("--down", "#f05a5f")
    };
  }
  var T = tokens();
  var REDUCED = window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function alpha(color, a) {
    var c = (color || "").trim();
    if (c.charAt(0) !== "#") return c;
    if (c.length === 4) c = "#" + c[1] + c[1] + c[2] + c[2] + c[3] + c[3];
    var n = parseInt(c.slice(1), 16);
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }

  function fmtNum(v) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    return Number(v).toLocaleString("en-US",
      { minimumFractionDigits: 2, maximumFractionDigits: 4 });
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function fmtDate(v) {
    var d = new Date(v);
    if (isNaN(d.getTime())) return String(v);
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
  }

  /* ---------- 图表 ---------- */
  var RANGES = {
    "1m": 31, "3m": 92, "6m": 183, "1y": 365,
    "3y": 1095, "5y": 1825, "10y": 3650, "all": 0,
  };
  var instances = new Map();

  function rangeWindow(spec, key) {
    var days = RANGES[key];
    var pairs = spec.series[0] && spec.series[0].data;
    if (!days || !pairs || !pairs.length) return null;
    var last = new Date(pairs[pairs.length - 1][0]).getTime();
    if (isNaN(last)) return null;
    return { startValue: last - days * 86400000, endValue: last };
  }

  function buildOption(spec, rangeKey) {
    var isTime = spec.xType === "time";
    var multi = spec.series.length > 1;
    var palette = [T.accent, T.up, T.down, T.dim];
    var win = spec.zoom && rangeKey ? rangeWindow(spec, rangeKey) : null;

    var series = spec.series.map(function (s, i) {
      var color = palette[i % palette.length];
      var o = {
        name: s.name,
        type: "line",
        yAxisIndex: s.axis || 0,
        data: s.data,
        showSymbol: !!s.sparse,
        symbolSize: 5,
        smooth: false,
        color: color,
        lineStyle: { width: 1.6, color: color },
        itemStyle: { color: color },
        emphasis: { focus: "series", lineStyle: { width: 2.2 } }
      };
      if (!multi) {
        o.areaStyle = {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: alpha(T.text, 0.16) },
            { offset: 1, color: alpha(T.text, 0) }
          ])
        };
      }
      return o;
    });

    var yBase = {
      type: "value",
      scale: true,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: T.faint, fontSize: 11, formatter: function (v) { return fmtNum(v); } },
      splitLine: { show: true, lineStyle: { color: T.border } }
    };
    var yAxis = [yBase];
    if (spec.dualAxis) {
      yAxis.push({
        type: "value", scale: true,
        axisLine: { show: false }, axisTick: { show: false },
        axisLabel: { color: T.faint, fontSize: 11, formatter: function (v) { return fmtNum(v); } },
        splitLine: { show: false }
      });
    }

    var xAxis = {
      type: isTime ? "time" : "category",
      boundaryGap: false,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: T.faint, fontSize: 11, hideOverlap: true },
      splitLine: { show: false }
    };
    if (!isTime) xAxis.data = spec.x;

    var dataZoom = [];
    if (spec.zoom) {
      var base = { xAxisIndex: 0 };
      if (win) { base.startValue = win.startValue; base.endValue = win.endValue; }
      dataZoom.push(Object.assign({ type: "inside" }, base));
      dataZoom.push(Object.assign({
        type: "slider",
        height: 20,
        bottom: 4,
        borderColor: "transparent",
        backgroundColor: "transparent",
        fillerColor: alpha(T.text, 0.08),
        handleStyle: { color: T.surface2, borderColor: T.strong },
        moveHandleStyle: { color: T.strong },
        dataBackground: {
          lineStyle: { color: T.faint, width: 1 },
          areaStyle: { color: alpha(T.text, 0.04) }
        },
        selectedDataBackground: {
          lineStyle: { color: T.dim, width: 1 },
          areaStyle: { color: alpha(T.text, 0.08) }
        },
        textStyle: { color: T.faint, fontSize: 10 },
        brushSelect: false
      }, base));
    }

    return {
      textStyle: { fontFamily: "BicySans" },
      animation: !REDUCED,
      animationDuration: 320,
      grid: {
        left: 6, right: spec.dualAxis ? 6 : 12,
        top: multi ? 30 : 14,
        bottom: spec.zoom ? 32 : 6,
        containLabel: true
      },
      legend: multi ? {
        show: true, top: 2, left: 0, itemWidth: 12, itemHeight: 2, icon: "roundRect",
        textStyle: { color: T.dim, fontSize: 11 }, inactiveColor: T.faint
      } : { show: false },
      tooltip: {
        trigger: "axis",
        backgroundColor: T.surface,
        borderColor: T.strong,
        borderWidth: 1,
        padding: [8, 10],
        textStyle: { color: T.text, fontSize: 12 },
        axisPointer: {
          type: "cross",
          lineStyle: { color: T.faint, width: 1, type: "dashed" },
          crossStyle: { color: T.faint, width: 1 },
          label: {
            backgroundColor: T.surface2, color: T.text,
            borderColor: T.strong, borderWidth: 1, fontSize: 11,
            formatter: function (p) {
              return p.axisDimension === "x" && isTime ? fmtDate(p.value) : fmtNum(p.value);
            }
          }
        },
        formatter: function (params) {
          if (!params || !params.length) return "";
          var head = isTime ? fmtDate(params[0].value[0])
                            : "第 " + params[0].axisValue + " 个交易日";
          var rows = params.map(function (p) {
            var v = isTime ? p.value[1] : p.value;
            return '<div style="display:flex;gap:14px;justify-content:space-between;align-items:baseline">' +
              "<span>" + p.marker + esc(p.seriesName) + "</span>" +
              '<b style="font-family:var(--font-num);font-weight:650">' + fmtNum(v) + "</b></div>";
          }).join("");
          return '<div style="font-size:11px;color:' + T.faint + ';margin-bottom:4px">' + head + "</div>" + rows;
        }
      },
      xAxis: xAxis,
      yAxis: yAxis,
      dataZoom: dataZoom,
      series: series
    };
  }

  function applyRange(chart, spec, key) {
    var win = rangeWindow(spec, key);
    if (win) chart.dispatchAction({ type: "dataZoom", startValue: win.startValue, endValue: win.endValue });
    else chart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
  }

  function setActive(seg, key) {
    seg.querySelectorAll("button[data-range]").forEach(function (b) {
      b.classList.toggle("is-active", b.dataset.range === key);
    });
  }

  function renderCharts(root) {
    (root || document).querySelectorAll("[data-chart]").forEach(function (box) {
      if (box.dataset.rendered === "1") return;
      var spec = null;
      try { spec = JSON.parse(box.getAttribute("data-chart")); } catch (e) { spec = null; }
      if (!spec) return;
      var canvas = box.querySelector(".chart-canvas") || box;
      if (!window.echarts) {
        canvas.innerHTML = '<div class="chart-fail">图表组件未加载，请刷新页面重试</div>';
        return;
      }
      var seg = box.querySelector("[data-chart-range]");
      var rangeKey = seg ? (box.dataset.rangeDefault || "all") : null;
      canvas.style.height = (spec.height || 320) + "px";
      var chart = echarts.init(canvas);
      chart.setOption(buildOption(spec, rangeKey));
      instances.set(canvas, chart);
      box.dataset.rendered = "1";

      if (seg) {
        setActive(seg, rangeKey);
        seg.addEventListener("click", function (e) {
          var b = e.target.closest("button[data-range]");
          if (!b) return;
          setActive(seg, b.dataset.range);
          applyRange(chart, spec, b.dataset.range);
        });
      }
      if (window.ResizeObserver) {
        canvas._ro = new ResizeObserver(function () { chart.resize(); });
        canvas._ro.observe(canvas);
      }
    });
  }

  function renderGraphs(root) {
    // 经验微图（ECharts Graph / force 力导向）：spec 形如 {height, nodes:[{name,category,symbolSize}], links:[{source,target,value}]}。
    (root || document).querySelectorAll("[data-graph]").forEach(function (box) {
      if (box.dataset.rendered === "1") return;
      var spec = null;
      try { spec = JSON.parse(box.getAttribute("data-graph")); } catch (e) { return; }
      var canvas = box.querySelector(".chart-canvas") || box;
      if (!spec || !spec.nodes || !spec.nodes.length) {
        canvas.innerHTML = '<div class="chart-note">（暂无经验图谱，ReflectionAgent 复盘后自动生成）</div>';
        box.dataset.rendered = "1";
        return;
      }
      if (!window.echarts) {
        canvas.innerHTML = '<div class="chart-fail">图表组件未加载，请刷新页面重试</div>';
        return;
      }
      if (spec.height) canvas.style.height = spec.height + "px"; else canvas.style.height = "";
      var chart = echarts.init(canvas);
      chart.setOption({
        textStyle: { fontFamily: "BicySans" },
        backgroundColor: "transparent",
        tooltip: { show: true, textStyle: { color: T.text, fontSize: 12 } },
        series: [{
          type: "graph", layout: "force", roam: true, draggable: true,
          color: [T.accent, T.up, T.down],
          force: { repulsion: 380, gravity: 0.1, edgeLength: [90, 190], friction: 0.45 },
          center: ["50%", "52%"], zoom: 0.65,
          scaleLimit: { min: 0.3, max: 5 },
          categories: [{ name: "触发" }, { name: "因" }, { name: "果" }],
          data: spec.nodes.map(function (n) { return { name: n.name, category: n.category || 1, symbolSize: n.symbolSize || 16 }; }),
          links: spec.links.map(function (l) { return { source: l.source, target: l.target, value: l.value }; }),
          label: {
            show: true, position: "right", distance: 8, color: T.text, fontSize: 12,
            // 长标签截断（tooltip 仍显示全文），避免右侧标签出界裁切
            formatter: function (p) {
              var s = String(p.name == null ? "" : p.name);
              return s.length > 12 ? s.slice(0, 11) + "…" : s;
            }
          },
          labelLayout: { hideOverlap: true },
          edgeLabel: { show: true, color: T.dim, fontSize: 10, formatter: "{c}" },
          lineStyle: { color: T.faint, width: 1.6, curveness: 0.12, opacity: 0.9 },
          emphasis: { focus: "adjacency", lineStyle: { width: 2.4 } }
        }]
      });
      instances.set(canvas, chart);
      box.dataset.rendered = "1";
      if (window.ResizeObserver) {
        canvas._ro = new ResizeObserver(function () { chart.resize(); });
        canvas._ro.observe(canvas);
      }
    });
  }

  function disposeCharts(root) {
    if (!root || !root.contains) return;
    instances.forEach(function (chart, el) {
      if (!root.contains(el)) return;
      if (el._ro) { el._ro.disconnect(); el._ro = null; }
      chart.dispose();
      instances.delete(el);
    });
  }

  /* ---------- 自动轮询（用户正在操作时不打断） ---------- */
  var lastInteract = 0;
  ["pointerdown", "keydown", "wheel", "touchstart"].forEach(function (type) {
    document.addEventListener(type, function () { lastInteract = Date.now(); },
      { capture: true, passive: true });
  });

  function isBusy(el) {
    if (el.matches(":hover")) return true;
    var a = document.activeElement;
    var tag = a && a.tagName;
    // 任一表单控件聚焦（输入代码/数量、打开原生日期选择器）时暂停轮询，避免innerHTML 替换打断输入/关掉日期弹窗
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return true;
    if (a && a !== document.body && el.contains(a)) return true;
    return Date.now() - lastInteract < 2500;
  }

  function initPolls(root) {
    (root || document).querySelectorAll("[data-poll]").forEach(function (el) {
      if (el.dataset.pollBound === "1") return;
      el.dataset.pollBound = "1";
      if (!window.htmx) {
        el.innerHTML = '<div class="chart-fail">交互组件未加载，请刷新页面重试</div>';
        return;
      }
      var every = parseInt(el.dataset.poll || "0", 10) * 1000;
      function load(force) {
        if (!force && el.dataset.loaded === "1" &&
            (document.visibilityState === "hidden" || isBusy(el))) return;
        htmx.ajax("GET", el.dataset.pollUrl, { source: el, target: el, swap: "innerHTML" });
      }
      el._reload = function () { load(true); };
      load(true);
      if (every > 0) setInterval(function () { load(false); }, every);
    });
  }

  /* ---------- 通用页面自动轮询（非热重启：htmx 局部刷新 main，不整页 reload） ---------- */
  function initAutoPoll() {
    var main = document.querySelector("main[data-auto-poll]");
    if (!main || !window.htmx) return;
    var secs = parseInt(main.dataset.autoPoll || "0", 10);
    if (!secs) return;
    // 已有局部轮询容器（home/sim_trade/fx/factors/macro_geo/perf/sources/trade_journal）→ 跳过整页，避免双重刷新
    if (main.querySelector("[data-poll]")) return;
    // 含依赖 DOMContentLoaded/change 的内联脚本（图表/查询初始化）→ 豁免，避免脚本失效（gaokao/employment/macro_cycle 等）
    var scripts = main.querySelectorAll("script");
    for (var i = 0; i < scripts.length; i++) {
      if (/DOMContentLoaded|addEventListener\(["']change/.test(scripts[i].textContent || "")) return;
    }
    // 含输入控件（搜索/筛选/分页）→ 不整页轮询（太强制，会重置交互）；这些页面改由数据容器局部轮询（只更新数据，保留控件）
    if (main.querySelector("input, select, textarea")) return;
    var url = location.pathname + location.search;
    function load() {
      if (document.visibilityState === "hidden") return;
      var ae = document.activeElement;
      if (ae && (ae.closest("form") || ae.closest("[contenteditable]") ||
          ae.tagName === "INPUT" || ae.tagName === "SELECT" || ae.tagName === "TEXTAREA")) return;
      htmx.ajax("GET", url, { target: main, swap: "innerHTML", select: "main" });
    }
    load();
    setInterval(load, secs * 1000);
  }

  /* ---------- 单元格级增量更新（更新非刷新：只改变化数值，不动表格结构/分页/滚动） ---------- */
  function initIncrementalPoll(root) {
    (root || document).querySelectorAll("[data-incremental-url]").forEach(function (el) {
      if (el.dataset.incBound === "1") return;
      el.dataset.incBound = "1";
      var url = el.dataset.incrementalUrl;
      var secs = (parseInt(el.dataset.incremental || "30", 10) || 30) * 1000;
      function fmt(v) { return v === null || v === undefined ? "—" : Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
      function chgHtml(v) {
        if (v === null || v === undefined) return '<span class="flat">—</span>';
        var cls = v > 0 ? "up" : (v < 0 ? "down" : "flat");
        var arrow = v > 0 ? "▲" : (v < 0 ? "▼" : "—");
        return '<span class="' + cls + '">' + arrow + " " + (v > 0 ? "+" : "") + Number(v).toFixed(2) + "%</span>";
      }
      function flash(td) { td.classList.remove("cell-flash"); void td.offsetWidth; td.classList.add("cell-flash"); }
      function apply() {
        fetch(url).then(function (r) { return r.json(); }).then(function (d) {
          if (!d || d.status !== "ok" || !Array.isArray(d.quotes)) return;
          var bySym = {};
          d.quotes.forEach(function (q) { if (q.symbol) bySym[q.symbol] = q; });
          el.querySelectorAll("tr[data-code]").forEach(function (tr) {
            var q = bySym[tr.dataset.code]; if (!q) return;
            var pTd = tr.querySelector('[data-field="price"]');
            if (pTd) { var np = fmt(q.price); if (pTd.textContent !== np) { pTd.textContent = np; flash(pTd); } }
            var cTd = tr.querySelector('[data-field="chg_pct"]');
            if (cTd) { var nh = chgHtml(q.chg_pct); if (cTd.innerHTML !== nh) { cTd.innerHTML = nh; flash(cTd); } }
          });
        }).catch(function () {});
      }
      el._incApply = apply;  // 手动刷新复用（增量 fetch，非硬刷新）
      apply();
      setInterval(apply, secs);
    });
  }

  /* ---------- 表格行跳转（鼠标 + 键盘） ---------- */
  function bindRows(root) {
    (root || document).querySelectorAll("tr.clickable[data-kind][data-code]").forEach(function (tr) {
      if (tr.dataset.bound === "1") return;
      tr.dataset.bound = "1";
      tr.tabIndex = 0;
      // 不给 <tr> 加 role="link"/"button"（会覆盖表格行隐式 role，违反 ARIA）；
      // 改用 aria-label 告知可回车进入详情。
      tr.setAttribute("aria-label",
        "查看 " + tr.dataset.code + " 详情（按回车打开）");
      function go(e) {
        if (e.target.closest && (e.target.closest("a") || e.target.closest("[data-action=\"watch-add-symbol\"]"))) return;
        window.location.href = "/detail?kind=" + encodeURIComponent(tr.dataset.kind) +
          "&code=" + encodeURIComponent(tr.dataset.code);
      }
      tr.addEventListener("click", go);
      tr.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(e); }
      });
    });
  }

  /* ---------- 分段控件 / 联动下拉 ---------- */
  function bindSegs(root) {
    (root || document).querySelectorAll("[data-seg]").forEach(function (seg) {
      if (seg.dataset.bound === "1") return;
      seg.dataset.bound = "1";
      seg.addEventListener("click", function (e) {
        var b = e.target.closest("button[data-url]");
        if (!b) return;
        seg.querySelectorAll("button").forEach(function (x) {
          var on = x === b;
          x.classList.toggle("is-active", on);
          x.setAttribute("aria-selected", on ? "true" : "false");
        });
        var target = document.querySelector(seg.dataset.seg);
        if (!target) return;
        target.dataset.pollUrl = b.dataset.url;
        if (target._reload) target._reload();
      });
    });
  }

  function bindControls(root) {
    (root || document).querySelectorAll("select[data-controls]").forEach(function (sel) {
      if (sel.dataset.bound === "1") return;
      sel.dataset.bound = "1";
      sel.addEventListener("change", function () {
        var target = document.querySelector(sel.dataset.controls);
        if (!target) return;
        target.dataset.pollUrl = sel.dataset.base + "?" +
          (sel.dataset.param || "hours") + "=" + encodeURIComponent(sel.value);
        if (target._reload) target._reload();
      });
    });
  }

  /* ---------- 移动端抽屉导航 ---------- */
  var side = document.getElementById("side");
  var scrim = document.getElementById("scrim");

  function setNav(open) {
    if (!side) return;
    side.classList.toggle("is-open", open);
    if (scrim) scrim.classList.toggle("is-open", open);
    document.body.style.overflow = open ? "hidden" : "";
    document.querySelectorAll('[data-action="nav-open"]').forEach(function (b) {
      b.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  var reloadPoll = function () {
    // 只刷新数据区，不整页 reload（状态 URL/筛选/分时保持）：增量 fetch + htmx 局部 + data-poll
    var incs = document.querySelectorAll("[data-incremental-url]");
    var targets = document.querySelectorAll("[data-refresh-target]");
    var polls = document.querySelectorAll("[data-poll]");
    if (incs.length || targets.length || polls.length) {
      incs.forEach(function (el) { if (el._incApply) el._incApply(); });
      targets.forEach(function (el) {
        var url = el.getAttribute("hx-get");
        if (!url) return;
        var inc = el.getAttribute("hx-include");
        var qs = "";
        if (inc) {
          var form = document.querySelector(inc);
          if (form) qs = new URLSearchParams(new FormData(form)).toString();
        }
        htmx.ajax("GET", url + (qs ? "?" + qs : ""), {
          target: el,
          swap: el.getAttribute("hx-swap") || "innerHTML"
        });
      });
      polls.forEach(function (p) { if (p._reload) p._reload(); });
      return;
    }
    window.location.reload();
  };

  function setTheme(theme, persist) {
    document.documentElement.dataset.theme = theme;
    if (persist) { try { localStorage.setItem("gis-theme", theme); } catch (e) {} }
    var themeMeta = document.querySelector('meta[name="theme-color"]');
    if (themeMeta) themeMeta.setAttribute("content", theme === "dark" ? "#0a0a0b" : "#f4f1e9");
    T = tokens();
    document.querySelectorAll("[data-chart], [data-graph]").forEach(function (box) {
      delete box.dataset.rendered;
    });
    disposeCharts(document);
    renderCharts(document);
    renderGraphs(document);
    var button = document.querySelector('[data-action="theme-toggle"]');
    if (button) {
      var next = theme === "dark" ? "浅色" : "深色";
      button.setAttribute("aria-label", "切换到" + next + "主题");
      button.setAttribute("title", "切换到" + next + "主题");
    }
  }

  function setNavCollapsed(collapsed, persist) {
    document.documentElement.dataset.navCollapsed = collapsed ? "true" : "false";
    if (persist) { try { localStorage.setItem("gis-nav-collapsed", collapsed ? "1" : "0"); } catch (e) {} }
    var button = document.querySelector('[data-action="nav-collapse"]');
    if (button) {
      button.setAttribute("aria-pressed", collapsed ? "true" : "false");
      button.setAttribute("aria-label", collapsed ? "展开侧栏" : "收起侧栏");
      button.setAttribute("title", collapsed ? "展开侧栏" : "收起侧栏");
    }
  }

  document.addEventListener("click", function (e) {
    if (e.target.closest('[data-action="theme-toggle"]')) {
      setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark", true);
      return;
    }
    if (e.target.closest('[data-action="nav-collapse"]')) {
      setNavCollapsed(document.documentElement.dataset.navCollapsed !== "true", true);
      return;
    }
    if (e.target.closest('[data-action="nav-open"]')) { setNav(true); return; }
    if (e.target.closest('[data-action="nav-close"]') || (scrim && e.target === scrim)) setNav(false);
    if (e.target.closest('[data-action="refresh"]')) { reloadPoll(); return; }
    var wrm = e.target.closest('[data-action="watch-remove"]');
    if (wrm) {
      var sym = wrm.getAttribute("data-symbol");
      fetch("/api/watchlist", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "remove", symbol: sym }) })
        .then(function () { reloadPoll(); });
      return;
    }
    var wadd = e.target.closest('[data-action="watch-add"]');
    if (wadd) {
      var inp = document.getElementById("watch-symbol");
      var sym2 = inp && inp.value.trim();
      if (!sym2) return;
      fetch("/api/watchlist", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "add", symbol: sym2 }) })
        .then(function () { if (inp) inp.value = ""; reloadPoll(); });
      return;
    }
    var wasym = e.target.closest('[data-action="watch-add-symbol"]');
    if (wasym) {
      e.stopPropagation();
      var sym3 = wasym.getAttribute("data-symbol");
      if (!sym3) return;
      fetch("/api/watchlist", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "add", symbol: sym3 }) })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d && d.ok) { wasym.textContent = "已监控"; wasym.disabled = true; }
        });
      return;
    }
    var sbc = e.target.closest('[data-action="sim-buy-confirm"]');
    if (sbc) { e.stopPropagation(); doSimBuy(sbc.closest(".modal-card").querySelector(".sim-buy-sym").textContent); return; }
  });

  // 捕获阶段处理「买入」：阻止冒泡到 .clickable 行（行跳转详情），并打开模态框
  document.addEventListener("click", function (e) {
    var b = e.target.closest('[data-action="sim-buy"]');
    if (b) { e.preventDefault(); e.stopPropagation(); openSimBuy(b.getAttribute("data-symbol")); }
  }, true);

  function simBuyModal() {
    var m = document.getElementById("sim-buy-modal");
    if (m) return m;
    m = document.createElement("div");
    m.className = "modal"; m.id = "sim-buy-modal";
    m.innerHTML = '<div class="modal-card">'
      + '<div class="modal-title">买入 <b class="sim-buy-sym"></b></div>'
      + '<div class="modal-sub">模拟盘（模拟资金，非真实交易）</div>'
      + '<div class="modal-field"><label>数量</label><input type="number" class="input" id="sim-buy-qty" value="1" min="0.01" step="any"></div>'
      + '<div class="modal-field"><label>轨道</label><select class="select" id="sim-buy-tab"><option value="unlimited">无限轨（现货）</option><option value="high_pressure">高压生存轨</option></select></div>'
      + '<div class="modal-field"><label>止损价（可选，留空=ATR 自动）</label><input type="number" class="input" id="sim-buy-sl" step="any"></div>'
      + '<div class="modal-field"><label>止盈价（可选）</label><input type="number" class="input" id="sim-buy-tp" step="any"></div>'
      + '<div class="modal-msg" id="sim-buy-msg"></div>'
      + '<div class="modal-actions"><button type="button" class="btn btn--ghost" data-action="sim-buy-cancel">取消</button>'
      + '<button type="button" class="btn btn--primary" data-action="sim-buy-confirm">买入</button></div>'
      + '</div>';
    document.body.appendChild(m);
    return m;
  }
  function openSimBuy(symbol) {
    var m = simBuyModal();
    m.querySelector(".sim-buy-sym").textContent = symbol || "";
    m.querySelector("#sim-buy-qty").value = "1";
    m.querySelector("#sim-buy-sl").value = "";
    m.querySelector("#sim-buy-tp").value = "";
    var msg = m.querySelector("#sim-buy-msg");
    msg.className = "modal-msg"; msg.textContent = "";
    m.style.display = "flex";
    m.querySelector("#sim-buy-qty").focus();
  }
  function closeSimBuy() { var m = document.getElementById("sim-buy-modal"); if (m) m.style.display = "none"; }
  function doSimBuy(symbol) {
    var m = simBuyModal();
    var qty = parseFloat(m.querySelector("#sim-buy-qty").value);
    var tab = m.querySelector("#sim-buy-tab").value;
    var sl = m.querySelector("#sim-buy-sl").value;
    var tp = m.querySelector("#sim-buy-tp").value;
    var msg = m.querySelector("#sim-buy-msg");
    if (!(qty > 0)) { msg.className = "modal-msg err"; msg.textContent = "请输入正数量"; return; }
    var btn = m.querySelector('[data-action="sim-buy-confirm"]');
    btn.disabled = true; msg.className = "modal-msg"; msg.textContent = "提交中…";
    fetch("/api/sim-trade/buy-json", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: symbol, qty: qty, tab: tab, sl_price: sl || null, tp_price: tp || null }) })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.status === "ok") {
          msg.className = "modal-msg ok"; msg.textContent = d.message || "已买入";
          setTimeout(closeSimBuy, 900);
        } else {
          msg.className = "modal-msg err"; msg.textContent = (d && d.error) || "买入失败";
        }
      })
      .catch(function () { msg.className = "modal-msg err"; msg.textContent = "网络错误"; })
      .finally(function () { btn.disabled = false; });
  }
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") setNav(false); });
  window.addEventListener("resize", function () { if (window.innerWidth > 900) setNav(false); });
  if (side) {
    side.addEventListener("click", function (e) {
      if (e.target.closest("a")) setNav(false);
    });
  }

  /* ---------- 侧栏收纳条：互斥展开（展开一个自动收起其它分类）---------- */
  var navGroups = Array.prototype.slice.call(document.querySelectorAll(".nav-scroll .nav-group"));
  function setGroupOpen(group, open) {
    group.classList.toggle("is-open", open);
    var btn = group.querySelector(".nav-toggle");
    if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
  }
  // 初始：仅展开当前页所在分类（无 active 则全开），保持侧栏整洁
  var anyActive = navGroups.some(function (g) { return g.querySelector(".nav a.active"); });
  navGroups.forEach(function (g) {
    setGroupOpen(g, anyActive ? !!g.querySelector(".nav a.active") : true);
  });
  document.addEventListener("click", function (e) {
    var t = e.target.closest('[data-action="nav-toggle"]');
    if (!t) return;
    var group = t.closest(".nav-group");
    if (!group) return;
    var willOpen = !group.classList.contains("is-open");
    if (willOpen) navGroups.forEach(function (g) { if (g !== group) setGroupOpen(g, false); });
    setGroupOpen(group, willOpen);
  });

  /* ---------- topbar：服务端正在抓取状态 ---------- */
  var actEl = document.getElementById("activity-status");
  if (actEl) {
    var pollActivity = function () {
      fetch("/api/activity")
        .then(function (r) { return r.json(); })
        .then(function (d) {
          var items = (d && d.active) || [];
          if (!items.length) {
            actEl.textContent = "空闲";
            actEl.classList.remove("is-busy");
          } else {
            actEl.textContent = "正在抓取：" + items.map(function (i) { return i.name; }).join("、");
            actEl.classList.add("is-busy");
          }
        })
        .catch(function () { /* 网络异常保持上次状态 */ });
      setTimeout(pollActivity, 2000);
    };
    pollActivity();
  }

  /* ---------- topbar：服务端通知（静默；状态按钮 + 点击弹窗查看）---------- */
  var alertEl = document.getElementById("alerts-status");
  var alertModal = document.getElementById("alert-modal");
  var alertListEl = document.getElementById("alert-modal-list");
  var alertCountEl = document.getElementById("alert-modal-count");
  var lastAlerts = [];
  function fmtAlertTime(ts) {
    var d = new Date(ts * 1000);
    var pad = function (n) { return (n < 10 ? "0" : "") + n; };
    return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
  function ackAlerts(ids) {
    return fetch("/api/alerts/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(ids ? { ids: ids } : {})
    }).then(function (r) { return r.json(); }).catch(function () { return {}; });
  }
  // 前端轮询节奏由服务端 config.yml 注入（base.html 定义 window.__SERVER_CONFIG__）
  var ALERT_POLL_MS = (window.__SERVER_CONFIG__ && window.__SERVER_CONFIG__.alert_poll_ms) || 4000;
  function renderAlerts(list) {
    lastAlerts = list || [];
    // 状态按钮（静默：只更新按钮文案与计数，不主动弹窗）
    if (alertEl) {
      if (!lastAlerts.length) {
        alertEl.textContent = "";
        alertEl.setAttribute("aria-label", "服务端通知：暂无未读通知");
        alertEl.removeAttribute("title");
        alertEl.classList.remove("is-alert", "is-ok");
      } else {
        // ok 级为「已恢复」通知：用绿色文案与故障告警区分。
        var hasErr = lastAlerts.some(function (a) { return a.level !== "ok"; });
        var message = hasErr ? "服务端告警 " + lastAlerts.length + " 条" : "部分数据源已恢复";
        alertEl.innerHTML = (hasErr
          ? '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><use href="#i-warn"/></svg>'
          : '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><use href="#i-check"/></svg>') +
          '<span class="status-label">' + message + '</span>';
        alertEl.setAttribute("aria-label", "服务端通知：" + message);
        alertEl.setAttribute("title", message);
        alertEl.classList.toggle("is-alert", hasErr);
        alertEl.classList.toggle("is-ok", !hasErr);
      }
    }
    // 弹窗打开时同步列表内容（关闭时不渲染，下次打开用缓存）
    if (alertModal && alertModal.classList.contains("is-open")) renderAlertList(lastAlerts);
  }
  function renderAlertList(list) {
    if (!alertListEl) return;
    alertListEl.innerHTML = "";
    if (alertCountEl) alertCountEl.textContent = list.length ? "共 " + list.length + " 条" : "";
    if (!list.length) {
      var empty = document.createElement("div");
      empty.className = "alert-modal__empty";
      empty.textContent = "暂无通知";
      alertListEl.appendChild(empty);
      return;
    }
    list.slice(0, 50).forEach(function (a) {
      var t = document.createElement("div");
      t.className = "alert-item" + (a.level === "error" ? " alert-item--error"
                       : a.level === "ok" ? " alert-item--ok" : "");
      t.innerHTML =
        '<span class="alert-item__tag"></span>' +
        '<div class="alert-item__body">' +
          '<div class="alert-item__msg"></div>' +
          '<div class="alert-item__time"></div>' +
        '</div>' +
        '<button class="alert-item__close" type="button" data-action="alert-close" data-id="' +
        a.id + '" aria-label="确认该条"><svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><use href="#i-close"/></svg></button>';
      t.querySelector(".alert-item__tag").textContent = a.source;
      t.querySelector(".alert-item__msg").textContent = a.message;
      t.querySelector(".alert-item__time").textContent = fmtAlertTime(a.ts);
      alertListEl.appendChild(t);
    });
  }
  function openAlertModal() {
    if (!alertModal) return;
    renderAlertList(lastAlerts);
    alertModal.classList.add("is-open");
  }
  function closeAlertModal() { if (alertModal) alertModal.classList.remove("is-open"); }
  function ackAlertsAndRefresh(ids) {
    ackAlerts(ids).then(function () {
      // 确认后立即重拉，不等下一轮轮询
      pollAlerts(true);
    });
  }
  var pollAlerts = function (immediate) {
    if (immediate) clearTimeout(pollTimer);
    fetch("/api/alerts")
      .then(function (r) { return r.json(); })
      .then(function (d) { renderAlerts((d && d.alerts) || []); })
      .catch(function () { /* 网络异常保持上次状态 */ });
    pollTimer = setTimeout(function () { pollAlerts(false); }, ALERT_POLL_MS);
  };
  var pollTimer = setTimeout(function () { pollAlerts(false); }, ALERT_POLL_MS);
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action^='alert-']") : null;
    if (!el) return;
    var act = el.dataset.action;
    if (act === "alert-open") openAlertModal();
    else if (act === "alert-modal-close") closeAlertModal();
    else if (act === "alert-ack-all") ackAlertsAndRefresh(null);
    else if (act === "alert-close") ackAlertsAndRefresh([Number(el.dataset.id)]);
  });
  // 点击遮罩（非面板）关闭弹窗
  if (alertModal) {
    alertModal.addEventListener("click", function (e) {
      if (e.target === alertModal) closeAlertModal();
    });
  }

  /* ---------- 交易日记：总结弹窗开关 ---------- */
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action^='journal-summary-']") : null;
    if (!el) return;
    var m = document.getElementById("journal-summary");
    if (!m) return;
    if (el.dataset.action === "journal-summary-open") m.classList.add("is-open");
    else if (el.dataset.action === "journal-summary-close") m.classList.remove("is-open");
  });
  document.addEventListener("click", function (e) {
    var m = document.getElementById("journal-summary");
    if (m && e.target === m) m.classList.remove("is-open");
  });

  /* ---------- AGPL v3 授权声明弹窗（同一浏览器首次打开弹一次，localStorage 记住已确认）---------- */
  var LICENSE_ACK_KEY = "license_ack_v1";
  function maybeOpenLicenseModal() {
    var m = document.getElementById("license-modal");
    if (!m) return;
    try {
      if (localStorage.getItem(LICENSE_ACK_KEY) === "1") return; // 本浏览器已确认过，不再弹
    } catch (e) { /* localStorage 不可用则每次加载都弹（保守，确保声明可见） */ }
    m.classList.add("is-open");
    m.setAttribute("aria-hidden", "false");
  }
  function closeLicenseModal() {
    var m = document.getElementById("license-modal");
    if (!m) return;
    m.classList.remove("is-open");
    m.setAttribute("aria-hidden", "true");
    try { localStorage.setItem(LICENSE_ACK_KEY, "1"); } catch (e) {}
  }
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action^='license-']") : null;
    if (el) closeLicenseModal();
  });
  document.addEventListener("click", function (e) {
    var m = document.getElementById("license-modal");
    if (m && e.target === m) closeLicenseModal();
  });

  /* ---------- 服务端设置：保存全部（写 config.yml，热生效）---------- */
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action='settings-save']") : null;
    if (!el) return;
    var settings = {};
    var inputs = document.querySelectorAll("#settings-form .settings-input");
    for (var i = 0; i < inputs.length; i++) {
      var inp = inputs[i];
      if (inp.value === "") { inp.classList.add("is-invalid"); return; }
      settings[inp.dataset.path] = Number(inp.value);
    }
    fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: settings })
    }).then(function (r) { return r.json(); }).then(function (d) {
      var st = document.getElementById("settings-status");
      if (st) {
        if (d.ok) {
          st.textContent = "已保存 " + d.changed.length + " 项，无需重启即生效。";
          st.style.color = "var(--up)";
          el.textContent = "已保存";
          setTimeout(function () { el.textContent = "保存全部"; }, 1600);
        } else {
          st.textContent = "保存失败：" + JSON.stringify(d.errors);
          st.style.color = "var(--down)";
        }
      }
    }).catch(function () {
      var st = document.getElementById("settings-status");
      if (st) { st.textContent = "网络错误，未保存。"; st.style.color = "var(--down)"; }
    });
  });

  /* ---------- api.yml 配置弹窗（设置页；保存热生效）---------- */
  var apiconfigModal = document.getElementById("apiconfig-modal");
  var apiconfigText = document.getElementById("apiconfig-text");
  var apiconfigMsg = document.getElementById("apiconfig-msg");
  function apiconfigSetMsg(text, ok) {
    if (apiconfigMsg) {
      apiconfigMsg.textContent = text;
      apiconfigMsg.style.color = ok ? "var(--up)" : "var(--down)";
    }
  }
  function apiconfigOpen() {
    if (!apiconfigModal) return;
    fetch("/api/apiconfig").then(function (r) { return r.json(); }).then(function (d) {
      if (d.ok && apiconfigText) {
        apiconfigText.value = d.content;
        apiconfigSetMsg("", true);
        var st = document.getElementById("apiconfig-status");
        if (st) st.textContent = d.content ? "" : "(空)";
        apiconfigModal.classList.add("is-open");
      } else {
        apiconfigSetMsg("读取失败：" + (d.error || ""), false);
      }
    }).catch(function () { apiconfigSetMsg("网络错误", false); });
  }
  function apiconfigClose() { if (apiconfigModal) apiconfigModal.classList.remove("is-open"); }
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action^='apiconfig-']") : null;
    if (!el) return;
    var act = el.dataset.action;
    if (act === "apiconfig-open") apiconfigOpen();
    else if (act === "apiconfig-close") apiconfigClose();
    else if (act === "apiconfig-save") {
      fetch("/api/apiconfig", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: apiconfigText ? apiconfigText.value : "" })
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (d.ok) {
          apiconfigSetMsg("已保存，各进程已热加载生效。", true);
          apiconfigClose();
        } else {
          apiconfigSetMsg("保存失败：" + (d.error || ""), false);
        }
      }).catch(function () { apiconfigSetMsg("网络错误", false); });
    }
  });
  if (apiconfigModal) {
    apiconfigModal.addEventListener("click", function (e) {
      if (e.target === apiconfigModal) apiconfigClose();
    });
  }

  /* ---------- 模拟盘 持仓详情/卖出 弹窗（htmx 局部刷新触发）---------- */
  var simPosModal = document.getElementById("sim-pos-modal");
  function openSimPosModal() { if (simPosModal) simPosModal.classList.add("is-open"); }
  function closeSimPosModal() { if (simPosModal) simPosModal.classList.remove("is-open"); }
  // 表格「详情 / 卖出」按钮：详情加载进 #sim-pos-modal-body 后打开弹窗
  document.body.addEventListener("htmx:afterSwap", function (e) {
    var t = e.detail && e.detail.target;
    if (t && t.id === "sim-pos-modal-body") openSimPosModal();
  });
  // 弹窗内加仓/卖出提交：成功（响应无 trade-error）关闭弹窗；失败保留弹窗供改量重试
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var el = e.detail && e.detail.elt;
    if (!el || !el.classList || !el.classList.contains("sim-pos-form")) return;
    var txt = (e.detail.xhr && e.detail.xhr.responseText) || "";
    // 精确匹配错误 div（style 里的 .trade-error 选择器不应误判）
    if (txt.indexOf('class="trade-error"') === -1) closeSimPosModal();
  });
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action='sim-pos-close']") : null;
    if (el) closeSimPosModal();
  });
  if (simPosModal) {
    simPosModal.addEventListener("click", function (e) {
      if (e.target === simPosModal) closeSimPosModal();
    });
  }

  /* ---------- 关机：确认弹窗 + 优雅关闭服务（只停服务，不动数据）---------- */
  var shutdownModal = document.getElementById("shutdown-modal");
  var shutdownStatus = document.getElementById("shutdown-status");
  function shutdownOpen() { if (shutdownModal) shutdownModal.classList.add("is-open"); }
  function shutdownClose() { if (shutdownModal) shutdownModal.classList.remove("is-open"); }
  function shutdownStatusMsg(text) {
    if (shutdownStatus) { shutdownStatus.hidden = false; shutdownStatus.textContent = text; }
  }
  function confirmShutdown() {
    shutdownStatusMsg("正在关闭服务…");
    fetch("/api/shutdown", { method: "POST",
      headers: { "Content-Type": "application/json" } })
      .then(function () {
        // 服务收到请求后延迟发 SIGTERM 优雅退出；轮询直到连接失败即确认已停
        var tries = 0;
        var timer = setInterval(function () {
          tries += 1;
          fetch("/api/activity", { cache: "no-store" })
            .then(function () {
              if (tries > 40) {
                clearInterval(timer);
                shutdownStatusMsg("仍在等待服务退出…可稍后刷新确认。数据未受影响。");
              }
            })
            .catch(function () {
              clearInterval(timer);
              shutdownStatusMsg("服务已关闭，本页面不再刷新。重新运行 start_all.sh 可再次打开；数据与数据库未受影响。");
              var live = document.querySelector(".side-foot .live");
              if (live) { live.textContent = "服务已关闭"; live.style.color = "var(--text-faint)"; }
            });
        }, 700);
      })
      .catch(function () { shutdownStatusMsg("关闭请求失败，服务可能仍在运行。"); });
  }
  document.addEventListener("click", function (e) {
    var el = e.target.closest ? e.target.closest("[data-action^='shutdown-']") : null;
    if (!el) return;
    var act = el.dataset.action;
    if (act === "shutdown-open") shutdownOpen();
    else if (act === "shutdown-cancel") shutdownClose();
    else if (act === "shutdown-confirm") confirmShutdown();
  });
  if (shutdownModal) {
    shutdownModal.addEventListener("click", function (e) {
      if (e.target === shutdownModal) shutdownClose();
    });
  }
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && shutdownModal && shutdownModal.classList.contains("is-open")) shutdownClose();
  });

  /* ---------- 顶部进度条 ---------- */
  var bar = document.getElementById("progress");
  var pending = 0;
  function progress(on) {
    if (!bar) return;
    pending = Math.max(0, pending + (on ? 1 : -1));
    if (pending > 0) {
      bar.classList.remove("is-done");
      bar.classList.add("is-active");
    } else {
      bar.classList.add("is-done");
      setTimeout(function () {
        if (pending === 0) bar.classList.remove("is-active", "is-done");
      }, 280);
    }
  }

  /* ---------- htmx 生命周期 ---------- */
  var scrollTarget = null;

  document.addEventListener("htmx:beforeRequest", function (e) {
    progress(true);
    var el = e.detail.elt;
    var pg = el && el.closest ? el.closest("form.pg") : null;
    scrollTarget = pg ? (e.detail.target || null) : null;
  });
  document.addEventListener("htmx:afterRequest", function (e) {
    progress(false);
    var el = e.detail.elt;
    if (el && el.dataset && el.dataset.poll !== undefined) el.dataset.loaded = "1";
  });
  document.addEventListener("htmx:beforeSwap", function (e) { disposeCharts(e.detail.target); });
  document.addEventListener("htmx:afterSwap", function (e) { enhance(e.detail.target); });
  // 请求失败时不留旧的静默空白：目标容器内联提示（htmx 默认失败不换内容）
  document.addEventListener("htmx:responseError", function (e) {
    var t = e.detail.target;
    if (!t) return;
    var status = e.detail.xhr ? e.detail.xhr.status : "?";
    t.innerHTML = '<div class="chart-fail">加载失败（HTTP ' + status +
      '），可点击右上角刷新按钮重试</div>';
  });
  document.addEventListener("htmx:sendError", function (e) {
    var t = e.detail.target;
    if (!t) return;
    t.innerHTML = '<div class="chart-fail">网络异常，未能加载该区域，可点击右上角刷新按钮重试</div>';
  });
  document.addEventListener("htmx:afterSettle", function () {
    if (!scrollTarget) return;
    var t = scrollTarget;
    scrollTarget = null;
    var top = t.getBoundingClientRect().top + window.scrollY - 72;
    window.scrollTo({ top: Math.max(0, top), behavior: REDUCED ? "auto" : "smooth" });
  });

  // 可搜索下拉组件：增强 <select>，点击展开面板 + 输入实时过滤，选中后派发 change（htmx 兼容）。
  function initSearchSelects(root) {
    root.querySelectorAll("select").forEach(function (sel) {
      if (sel.dataset.ssReady) return;
      sel.dataset.ssReady = "1";
      // 视觉隐藏原 select（保留在 DOM 与表单序列化，value 是真相源）
      sel.style.cssText = "position:absolute;opacity:0;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);";
      var wrap = document.createElement("div");
      wrap.className = "ss";
      sel.parentNode.insertBefore(wrap, sel);
      wrap.appendChild(sel);
      var toggle = document.createElement("button");
      toggle.type = "button"; toggle.className = "ss-toggle";
      toggle.setAttribute("aria-haspopup", "listbox");
      toggle.innerHTML = '<span class="ss-label"></span>' +
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';
      wrap.appendChild(toggle);
      var panel = document.createElement("div");
      panel.className = "ss-panel";
      panel.innerHTML = '<input class="ss-search" type="text" placeholder="搜索…" aria-label="搜索选项">' +
        '<div class="ss-list"></div>';
      wrap.appendChild(panel);
      var list = panel.querySelector(".ss-list");
      var search = panel.querySelector(".ss-search");
      var opts = Array.prototype.slice.call(sel.options).map(function (opt) {
        var b = document.createElement("button");
        b.type = "button"; b.className = "ss-opt"; b.dataset.val = opt.value;
        b.textContent = opt.textContent; b.setAttribute("data-txt", opt.textContent);
        list.appendChild(b); return b;
      });
      function setLabel() {
        var i = sel.selectedIndex;
        var t = i >= 0 ? sel.options[i] : null;
        toggle.querySelector(".ss-label").textContent = t ? t.textContent : "";
      }
      function close() {
        wrap.classList.remove("ss-open");
        if (search.value) { search.value = ""; filter(""); }
      }
      function filter(q) {
        q = (q || "").toLowerCase();
        var any = false;
        opts.forEach(function (b) {
          var show = !q || (b.getAttribute("data-txt") || "").toLowerCase().indexOf(q) >= 0;
          b.style.display = show ? "" : "none";
          if (show) any = true;
        });
        var empty = list.querySelector(".ss-empty");
        if (empty) empty.remove();
        if (!any) {
          empty = document.createElement("div");
          empty.className = "ss-empty"; empty.textContent = "无匹配";
          list.appendChild(empty);
        }
      }
      setLabel();
      sel.addEventListener("change", setLabel);
      toggle.addEventListener("click", function (e) {
        e.stopPropagation();
        var willOpen = !wrap.classList.contains("ss-open");
        // 单开：展开当前时关闭其他已展开的下拉，避免多个面板同时打开
        document.querySelectorAll(".ss.ss-open").forEach(function (w) {
          if (w !== wrap) w.classList.remove("ss-open");
        });
        wrap.classList.toggle("ss-open", willOpen);
        if (willOpen) { search.value = ""; filter(""); search.focus(); }
      });
      search.addEventListener("input", function () { filter(search.value); });
      search.addEventListener("click", function (e) { e.stopPropagation(); });
      list.addEventListener("click", function (e) {
        var b = e.target.closest(".ss-opt");
        if (!b) return;
        sel.value = b.dataset.val;
        setLabel();
        close();
        sel.dispatchEvent(new Event("change", { bubbles: true }));
      });
      panel.addEventListener("click", function (e) { e.stopPropagation(); });
    });
    // 点击组件外关闭（只绑一次）
    if (!document._ssDocBound) {
      document._ssDocBound = true;
      document.addEventListener("click", function (e) {
        if (!e.target.closest(".ss")) {
          document.querySelectorAll(".ss.ss-open").forEach(function (w) { w.classList.remove("ss-open"); });
        }
      });
    }
  }

  function fitJournal(root) {
    // 精确撑满 .main 内容区剩余高度，避免纵向滚动条（图谱占满整页）
    var page = (root || document).querySelector(".journal-page");
    if (!page) return;
    var main = page.closest(".main");
    if (!main) return;
    var mcs = getComputedStyle(main);
    var top = page.getBoundingClientRect().top - main.getBoundingClientRect().top;
    var h = main.clientHeight - top - parseFloat(mcs.paddingBottom || "0");
    // 留 2px 安全边，避免浮点误差生出 1px 纵向滚动条
    page.style.height = Math.max(360, Math.floor(h) - 2) + "px";
  }

  function enhance(root) {
    fitJournal(root);
    renderCharts(root);
    renderGraphs(root);
    bindRows(root);
    bindSegs(root);
    bindControls(root);
    initPolls(root);
    initIncrementalPoll(root);
    initSearchSelects(root);
  }

  window.addEventListener("resize", function () { fitJournal(document); });

  document.addEventListener("DOMContentLoaded", function () {
    var savedTheme = null;
    try { savedTheme = localStorage.getItem("gis-theme"); } catch (e) {}
    setNavCollapsed(document.documentElement.dataset.navCollapsed === "true", false);
    setTheme(document.documentElement.dataset.theme || "light", false);
    if (!savedTheme && window.matchMedia) {
      var systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
      var applySystemTheme = function (event) { setTheme(event.matches ? "dark" : "light", false); };
      if (systemTheme.addEventListener) systemTheme.addEventListener("change", applySystemTheme);
      else if (systemTheme.addListener) systemTheme.addListener(applySystemTheme);
    }
    enhance(document);
    initAutoPoll();
    maybeOpenLicenseModal();
  });
})();
