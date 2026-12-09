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
      surface2: g("--surface-2", "#17171a")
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
    var palette = [T.text, T.dim, T.faint, T.strong];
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
        if (e.target.closest && e.target.closest("a")) return;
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

  document.addEventListener("click", function (e) {
    if (e.target.closest('[data-action="nav-open"]')) { setNav(true); return; }
    if (e.target.closest('[data-action="nav-close"]') || (scrim && e.target === scrim)) setNav(false);
    if (e.target.closest('[data-action="refresh"]')) {
      var polls = document.querySelectorAll("[data-poll]");
      if (!polls.length) { window.location.reload(); return; }
      polls.forEach(function (p) { if (p._reload) p._reload(); });
    }
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") setNav(false); });
  window.addEventListener("resize", function () { if (window.innerWidth > 900) setNav(false); });
  if (side) {
    side.addEventListener("click", function (e) {
      if (e.target.closest("a")) setNav(false);
    });
  }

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

  function enhance(root) {
    renderCharts(root);
    bindRows(root);
    bindSegs(root);
    bindControls(root);
    initPolls(root);
    initSearchSelects(root);
  }

  document.addEventListener("DOMContentLoaded", function () { enhance(document); });
})();
