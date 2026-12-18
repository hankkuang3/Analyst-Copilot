/* Analyst Copilot cockpit front-end (vanilla JS, no build step). */
(() => {
  "use strict";

  const state = {
    meta: null,
    overview: null,
    pricing: null,
    tab: "overview",
    metricCode: null,
    reportId: null,
    reportsLoaded: false,
    reportQuery: "",
    reportPage: 1,
    reportPageSize: 10,
    drilldownAlert: null,
    analysis: null,
    auditLoaded: false,
    chatSession: null,
  };

  const COLORS = ["#1d4ed8", "#0ea5e9", "#f59e0b", "#10b981", "#a855f7", "#ef4444", "#64748b"];
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const text = await response.text();
    let payload = null;
    try { payload = text ? JSON.parse(text) : null; } catch { payload = text; }
    if (!response.ok) {
      const detail = payload && payload.detail ? payload.detail : response.statusText;
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return payload;
  }

  let toastTimer = null;
  function toast(message) {
    const node = $("#toast");
    node.textContent = message;
    node.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.remove("show"), 5000);
  }

  function fmtNumber(value, digits = 0) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    return Number(value).toLocaleString("zh-CN", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtRate(value, digits = 2) {
    if (value === null || value === undefined) return "—";
    return `${(Number(value) * 100).toFixed(digits)}%`;
  }

  function fmtRatio(value, digits = 2) {
    if (value === null || value === undefined) return "—";
    return Number(value).toFixed(digits);
  }

  function fmtMoney(value) {
    if (value === null || value === undefined) return "—";
    const amount = Number(value);
    if (Math.abs(amount) >= 1e8) return `${(amount / 1e8).toFixed(2)} 亿`;
    if (Math.abs(amount) >= 1e4) return `${(amount / 1e4).toFixed(2)} 万`;
    return `${fmtNumber(amount)} 元`;
  }

  function metricFormatter(metric) {
    if (!metric) return (value) => fmtNumber(value, 2);
    if (metric.domain === "variables") return (value) => fmtRatio(value, 4);
    if (metric.unit === "%") return (value) => fmtRate(value);
    if (metric.unit === "元") return (value) => fmtMoney(value);
    return (value) => fmtNumber(value, 0);
  }

  function fmtDelta(delta, isRate) {
    if (delta === null || delta === undefined || Number.isNaN(delta)) return "—";
    const sign = delta > 0 ? "+" : "";
    return isRate ? `${sign}${(delta * 100).toFixed(2)} pp` : `${sign}${(delta * 100).toFixed(1)}%`;
  }

  function pill(label, severity) {
    const cls = severity === "high" ? "high" : severity === "warn" ? "warn" : "ok";
    return `<span class="pill ${cls}">${escapeHtml(label)}</span>`;
  }

  function monthIndex(period) {
    const [year, month] = String(period).split("-").map(Number);
    return year * 12 + month;
  }

  function monthShift(period, offset) {
    const [year, month] = String(period).split("-").map(Number);
    if (!Number.isFinite(year) || !Number.isFinite(month)) return null;
    const index = year * 12 + (month - 1) + offset;
    const shiftedYear = Math.floor(index / 12);
    const shiftedMonth = (((index % 12) + 12) % 12) + 1;
    return `${shiftedYear}-${String(shiftedMonth).padStart(2, "0")}`;
  }

  function trendArrow(delta, higherIsWorse) {
    if (delta === null || delta === undefined || Math.abs(delta) < 1e-9) {
      return { symbol: "■", cls: "neutral", text: "持平" };
    }
    const up = delta > 0;
    const good = higherIsWorse ? !up : up;
    return { symbol: up ? "▲" : "▼", cls: good ? "down" : "up", text: up ? "上升" : "下降" };
  }

  /* ---------- charts ---------- */

  function svg(tag, attrs = {}) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  }

  function renderLineChart(host, series, options = {}) {
    host.innerHTML = "";
    const format = options.format || ((value) => fmtNumber(value, 2));
    const usable = series
      .map((item) => ({
        ...item,
        points: item.points.filter((point) => point.value !== null && point.value !== undefined && !Number.isNaN(Number(point.value))),
      }))
      .filter((item) => item.points.length);
    if (!usable.length) {
      host.innerHTML = '<div class="empty">当前筛选条件下暂无可绘制数据</div>';
      return;
    }
    const periods = Array.from(new Set(usable.flatMap((item) => item.points.map((point) => point.period)))).sort();
    const values = usable.flatMap((item) => item.points.map((point) => Number(point.value)));
    let min = Math.min(...values);
    let max = Math.max(...values);
    if (min === max) { min -= Math.abs(min || 1) * 0.1; max += Math.abs(max || 1) * 0.1; }
    const pad = (max - min) * 0.12;
    min -= pad; max += pad;
    if (options.zeroFloor && min > 0) min = 0;

    const width = 720;
    const height = 260;
    const box = { l: 62, r: 14, t: 14, b: 28 };
    const innerW = width - box.l - box.r;
    const innerH = height - box.t - box.b;
    const x = (period) => box.l + (periods.length === 1 ? innerW / 2 : (periods.indexOf(period) / (periods.length - 1)) * innerW);
    const y = (value) => box.t + innerH - ((value - min) / (max - min)) * innerH;

    const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none" });
    const ticks = 4;
    for (let i = 0; i <= ticks; i += 1) {
      const value = min + ((max - min) * i) / ticks;
      const yy = y(value);
      root.appendChild(svg("line", { x1: box.l, x2: width - box.r, y1: yy, y2: yy, stroke: "#eef2f7", "stroke-width": 1 }));
      const label = svg("text", { x: box.l - 8, y: yy + 4, "text-anchor": "end" });
      label.textContent = format(value);
      root.appendChild(label);
    }
    const step = Math.ceil(periods.length / 8);
    periods.forEach((period, index) => {
      if (index % step !== 0 && index !== periods.length - 1) return;
      const label = svg("text", { x: x(period), y: height - 8, "text-anchor": "middle" });
      label.textContent = period;
      root.appendChild(label);
    });
    usable.forEach((item, index) => {
      const color = item.color || COLORS[index % COLORS.length];
      const path = item.points
        .slice()
        .sort((a, b) => monthIndex(a.period) - monthIndex(b.period))
        .map((point, pointIndex) => `${pointIndex === 0 ? "M" : "L"}${x(point.period).toFixed(2)},${y(Number(point.value)).toFixed(2)}`)
        .join(" ");
      root.appendChild(svg("path", { d: path, fill: "none", stroke: color, "stroke-width": 2.2, "stroke-linejoin": "round" }));
      item.points.forEach((point) => {
        const circle = svg("circle", { cx: x(point.period), cy: y(Number(point.value)), r: 3, fill: "#fff", stroke: color, "stroke-width": 2 });
        const title = svg("title");
        title.textContent = `${item.name} ${point.period}：${format(point.value)}`;
        circle.appendChild(title);
        root.appendChild(circle);
      });
    });
    host.appendChild(root);

    if (usable.length > 1) {
      const legend = document.createElement("div");
      legend.className = "legend";
      legend.innerHTML = usable.map((item, index) =>
        `<span><i style="background:${item.color || COLORS[index % COLORS.length]}"></i>${escapeHtml(item.name)}</span>`
      ).join("");
      host.appendChild(legend);
    }
  }

  function toNumber(value) {
    if (value === null || value === undefined || value === "") return null;
    const parsed = Number(value);
    return Number.isNaN(parsed) ? null : parsed;
  }

  function renderFunnelDelta(stage) {
    const countDelta = stage.cur !== null && stage.prev !== null ? stage.cur - stage.prev : null;
    if (countDelta === null) {
      return '<span class="funnel-delta neutral">无上期对比</span>';
    }
    const countSymbol = Math.abs(countDelta) < 1e-9 ? "■" : countDelta > 0 ? "▲" : "▼";
    const countSign = countDelta > 0 ? "+" : countDelta < 0 ? "-" : "";
    const countBadge = `<span class="funnel-delta neutral">${countSymbol} ${countSign}${fmtNumber(Math.abs(countDelta))} 笔</span>`;
    if (stage.higherIsWorse === null || stage.curRate === null || stage.prevRate === null) {
      return countBadge;
    }
    const rateDelta = stage.curRate - stage.prevRate;
    const arrow = trendArrow(rateDelta, stage.higherIsWorse);
    return `${countBadge}<span class="funnel-delta-sep">·</span><span class="funnel-delta ${arrow.cls}">${arrow.symbol} ${fmtDelta(rateDelta, true)}</span>`;
  }

  function renderFunnel(host, data) {
    const op = (data && data.operational) || {};
    const metrics = op.metrics || {};
    const current = {
      period: op.period || (data && data.as_of) || "",
      apply: toNumber(metrics.order_apply_cnt),
      pass: toNumber(metrics.order_pass_cnt),
      disburse: toNumber(metrics.order_disburse_cnt),
      amount: toNumber(metrics.disburse_amount),
      avgTicket: toNumber(metrics.avg_ticket_order),
      passRate: toNumber(metrics.order_pass_rate),
      disburseRate: toNumber(metrics.order_disburse_rate),
    };
    current.reject = current.apply !== null && current.pass !== null ? current.apply - current.pass : null;
    current.rejectRate = current.reject !== null && current.apply ? current.reject / current.apply : null;

    const previousPeriod = monthShift(current.period, -1);
    const previousRow = ((data && data.series && data.series.operational) || [])
      .find((row) => row.period === previousPeriod) || null;
    let previous = null;
    if (previousRow) {
      previous = {
        apply: toNumber(previousRow.order_apply_cnt),
        pass: toNumber(previousRow.order_pass_cnt),
        disburse: toNumber(previousRow.order_disburse_cnt),
        amount: toNumber(previousRow.disburse_amount),
        passRate: toNumber(previousRow.order_pass_rate),
        disburseRate: toNumber(previousRow.order_disburse_rate),
      };
      previous.reject = previous.apply !== null && previous.pass !== null ? previous.apply - previous.pass : null;
      previous.rejectRate = previous.reject !== null && previous.apply ? previous.reject / previous.apply : null;
    }

    const denom = Math.max(current.apply || 0, (previous && previous.apply) || 0, 1);
    const scale = (value) => {
      if (value === null || value === undefined) return 0;
      return Math.max(0, Math.min(100, (value / denom) * 100));
    };
    const pick = (source, key) => (source ? source[key] : null);

    const stages = [
      { label: "申请笔数", tone: "apply", cur: current.apply, prev: pick(previous, "apply"), ratioLabel: "占申请", curRate: current.apply === null ? null : 1, prevRate: previous && previous.apply !== null ? 1 : null, higherIsWorse: null },
      { label: "通过笔数", tone: "pass", cur: current.pass, prev: pick(previous, "pass"), ratioLabel: "通过率", curRate: current.passRate, prevRate: pick(previous, "passRate"), higherIsWorse: false },
      { label: "拒绝笔数", tone: "reject", cur: current.reject, prev: pick(previous, "reject"), ratioLabel: "拒绝率", curRate: current.rejectRate, prevRate: pick(previous, "rejectRate"), higherIsWorse: true },
      { label: "放款笔数", tone: "disburse", cur: current.disburse, prev: pick(previous, "disburse"), ratioLabel: "放款成功率", curRate: current.disburseRate, prevRate: pick(previous, "disburseRate"), higherIsWorse: false },
    ];

    const rows = stages.map((stage) => {
      const currentWidth = scale(stage.cur);
      const previousWidth = scale(stage.prev);
      return `
        <div class="funnel-row" data-stage="${stage.tone}">
          <div class="funnel-head">
            <span class="funnel-label">${escapeHtml(stage.label)}</span>
            <span class="funnel-ratio">${escapeHtml(stage.ratioLabel)} ${fmtRate(stage.curRate)}</span>
            <span class="funnel-badges">${renderFunnelDelta(stage)}</span>
          </div>
          <div class="funnel-line">
            <span class="funnel-tag">本期</span>
            <div class="funnel-track">
              <div class="funnel-fill current tone-${stage.tone}" style="width:${currentWidth.toFixed(1)}%">
                <span class="funnel-num">${stage.cur === null ? "—" : fmtNumber(stage.cur)}</span>
              </div>
            </div>
          </div>
          <div class="funnel-line">
            <span class="funnel-tag">上期</span>
            <div class="funnel-track">
              <div class="funnel-fill previous" style="width:${previousWidth.toFixed(1)}%">
                <span class="funnel-num">${stage.prev === null ? "无" : fmtNumber(stage.prev)}</span>
              </div>
            </div>
          </div>
        </div>`;
    }).join("");

    const note = `<p class="funnel-note">条长 = 绝对笔数（本期与上期共用同一比例尺），条内为笔数；比率口径：通过率=通过/申请，拒绝率=拒绝/申请，放款成功率=放款/通过。本期 ${escapeHtml(current.period)}${previous ? ` · 上期 ${escapeHtml(previousPeriod)}` : " · 无上期数据"}</p>`;
    const foot = `
      <div class="funnel-foot">
        <span>放款金额 <strong>${fmtMoney(current.amount)}</strong></span>
        <span>笔均 <strong>${fmtMoney(current.avgTicket)}</strong></span>
        ${previous && previous.amount !== null ? `<span>上期放款金额 ${fmtMoney(previous.amount)}</span>` : ""}
      </div>`;
    host.innerHTML = current.apply === null && !previous
      ? '<div class="empty">暂无运营数据</div>'
      : rows + note + foot;
  }


  /* ---------- overview ---------- */

  const TREND_OPTIONS = [
    { code: "order_pass_rate", label: "笔数通过率", domain: "operational", format: fmtRate },
    { code: "person_pass_rate", label: "人数通过率", domain: "operational", format: fmtRate },
    { code: "order_disburse_rate", label: "放款成功率", domain: "operational", format: fmtRate },
    { code: "order_apply_cnt", label: "申请笔数", domain: "operational", format: (v) => fmtNumber(v) },
    { code: "disburse_amount", label: "放款金额", domain: "operational", format: fmtMoney },
    { code: "order_disburse_cnt", label: "放款笔数", domain: "operational", format: (v) => fmtNumber(v) },
    { code: "avg_ticket_order", label: "笔均金额", domain: "operational", format: fmtMoney },
    { code: "risk_fpd30_order_rate", label: "FPD30 笔数率", domain: "risk", format: fmtRate },
    { code: "risk_fpd30_amount_rate", label: "FPD30 金额率", domain: "risk", format: fmtRate },
    { code: "risk_mob3_30_order_rate", label: "MOB3-30+ 笔数率", domain: "risk", format: fmtRate },
    { code: "risk_mob3_30_amount_rate", label: "MOB3-30+ 金额率", domain: "risk", format: fmtRate },
    { code: "risk_mob12_90_order_rate", label: "MOB12-90+ 笔数率", domain: "risk", format: fmtRate },
    { code: "psi_score", label: "评分 PSI", domain: "variables", format: (v) => fmtRatio(v, 4) },
    { code: "csi_income", label: "收入 CSI", domain: "variables", format: (v) => fmtRatio(v, 4) },
  ];

  function kpiCard(label, valueText, delta, isRate, higherIsWorse, note, badge) {
    let deltaHtml = '<span class="neutral">— 无对比</span>';
    if (delta !== null && delta !== undefined) {
      const arrow = trendArrow(delta, higherIsWorse);
      deltaHtml = `<span class="${arrow.cls}">${arrow.symbol} ${fmtDelta(delta, isRate)}</span>`;
    }
    const badgeHtml = badge ? ` <span class="pill info">${escapeHtml(badge)}</span>` : "";
    return `
      <div class="kpi">
        <div class="label">${escapeHtml(label)}${badgeHtml}</div>
        <div class="value">${escapeHtml(valueText)}</div>
        <div class="meta">${deltaHtml}${note ? ` · ${escapeHtml(note)}` : ""}</div>
      </div>`;
  }

  function seriesLastTwo(points, key) {
    const rows = points
      .filter((point) => point[key] !== null && point[key] !== undefined)
      .slice()
      .sort((a, b) => monthIndex(a.period) - monthIndex(b.period));
    if (!rows.length) return { latest: null, previous: null, change: null, period: null };
    const latest = rows[rows.length - 1];
    const previous = rows.length > 1 ? rows[rows.length - 2] : null;
    const change = previous ? Number(latest[key]) - Number(previous[key]) : null;
    return { latest: Number(latest[key]), previous: previous ? Number(previous[key]) : null, change, period: latest.period };
  }

  // Relative (ratio) change for level metrics such as amounts / counts.
  function seriesRelChange(points, key) {
    const { latest, previous, period } = seriesLastTwo(points, key);
    if (latest === null || previous === null || !previous) return { change: null, period };
    return { change: (latest - previous) / Math.abs(previous), period };
  }

  function renderOverview() {
    const data = state.overview;
    const meta = state.meta;
    if (!data || !meta) return;
    const op = data.operational;

    const passSeries = seriesLastTwo(data.series.operational, "order_pass_rate");
    const disburseSeries = seriesLastTwo(data.series.operational, "order_disburse_rate");
    const fpd = data.risk.fpd30 || {};
    const fpdSeries = seriesLastTwo(data.series.risk.fpd30 || [], "risk_fpd30_order_rate");
    const mob3 = data.risk.mob3_30 || {};
    const mob3Series = seriesLastTwo(data.series.risk.mob3_30 || [], "risk_mob3_30_order_rate");
    const psiSeries = seriesLastTwo(
      (data.series.variables || []).filter((point) => point.metric === "psi_score"), "value"
    );
    const recoverySeries = seriesLastTwo(data.series.recovery || [], "rate");

    const amountSeries = seriesRelChange(data.series.operational, "disburse_amount");
    const cntSeries = seriesRelChange(data.series.operational, "order_disburse_cnt");
    const ticketSeries = seriesRelChange(data.series.operational, "avg_ticket_order");
    const personPassSeries = seriesLastTwo(data.series.operational, "person_pass_rate");
    const fpdAmtSeries = seriesLastTwo(data.series.risk.fpd30 || [], "risk_fpd30_amount_rate");
    const mob3AmtSeries = seriesLastTwo(data.series.risk.mob3_30 || [], "risk_mob3_30_amount_rate");
    const mob12 = data.risk.mob12_90 || {};
    const mob12Series = seriesLastTwo(data.series.risk.mob12_90 || [], "risk_mob12_90_order_rate");
    const csiIncomeSeries = seriesLastTwo(
      (data.series.variables || []).filter((point) => point.metric === "csi_income"), "value"
    );

    // 顺序：运营（转化链）→ 规模（放款/件均）→ 风险（首逾/账龄）→ 监控（稳定性）
    $("#kpi-grid").innerHTML = [
      kpiCard("笔数通过率", fmtRate(op.metrics.order_pass_rate), passSeries.change, true, false, `环比 ${passSeries.period || ""}`),
      kpiCard("放款成功率", fmtRate(op.metrics.order_disburse_rate), disburseSeries.change, true, false, `环比 ${disburseSeries.period || ""}`),
      kpiCard("人数通过率", fmtRate(op.metrics.person_pass_rate), personPassSeries.change, true, false, `环比 ${personPassSeries.period || ""}`),
      kpiCard("本月放款额", fmtMoney(op.metrics.disburse_amount), amountSeries.change, false, false, `环比 ${amountSeries.period || ""}`),
      kpiCard("本月放款笔数", fmtNumber(op.metrics.order_disburse_cnt), cntSeries.change, false, false, `环比 ${cntSeries.period || ""}`),
      kpiCard("笔均承做金额", fmtMoney(op.metrics.avg_ticket_order), ticketSeries.change, false, false, `环比 ${ticketSeries.period || ""}`),
      kpiCard(
        "FPD30 笔数率",
        fmtRate(fpd.metrics ? fpd.metrics.risk_fpd30_order_rate : null),
        fpdSeries.change,
        true,
        true,
        fpd.latest_cohort ? `cohort ${fpd.latest_cohort}` : "",
      ),
      kpiCard(
        "FPD30 金额率",
        fmtRate(fpd.metrics ? fpd.metrics.risk_fpd30_amount_rate : null),
        fpdAmtSeries.change,
        true,
        true,
        "余额 / 放款本金",
      ),
      kpiCard(
        "MOB3-30+ 笔数率",
        fmtRate(mob3.metrics ? mob3.metrics.risk_mob3_30_order_rate : null),
        mob3Series.change,
        true,
        true,
        mob3.latest_cohort ? `cohort ${mob3.latest_cohort}` : "",
      ),
      kpiCard(
        "MOB3-30+ 金额率",
        fmtRate(mob3.metrics ? mob3.metrics.risk_mob3_30_amount_rate : null),
        mob3AmtSeries.change,
        true,
        true,
        "余额 / 放款本金",
      ),
      kpiCard(
        "MOB12-90+ 笔数率",
        fmtRate(mob12.metrics ? mob12.metrics.risk_mob12_90_order_rate : null),
        mob12Series.change,
        true,
        true,
        mob12.latest_cohort ? `cohort ${mob12.latest_cohort}` : "",
      ),
      kpiCard(
        "催收回收率",
        fmtRate(data.recovery.rate),
        recoverySeries.change,
        true,
        false,
        data.recovery.sufficient_sample === false ? "样本不足" : `${data.recovery.period_start}~${data.recovery.period_end}`,
      ),
      kpiCard("评分 PSI", fmtRatio(psiSeries.latest, 4), psiSeries.change, false, true, `基线 ${data.variables.baseline_month || ""}`),
      kpiCard("收入 CSI", fmtRatio(csiIncomeSeries.latest, 4), csiIncomeSeries.change, false, true, `基线 ${data.variables.baseline_month || ""}`),
    ].join("");

    $("#funnel-period").textContent = `本期 ${op.period} · 对比上期 ${monthShift(op.period, -1) || "—"}`;
    renderFunnel($("#funnel"), data);

    const trendSelect = $("#trend-metric");
    if (!trendSelect.options.length) {
      TREND_OPTIONS.forEach((option) => {
        const node = document.createElement("option");
        node.value = option.code;
        node.textContent = option.label;
        trendSelect.appendChild(node);
      });
    }
    renderTrendChart();
  }

  function renderTrendChart() {
    if (!state.overview) return;
    const code = $("#trend-metric").value || "order_pass_rate";
    const option = TREND_OPTIONS.find((item) => item.code === code) || TREND_OPTIONS[0];
    const data = state.overview;
    let points = [];
    if (option.domain === "operational") {
      points = data.series.operational.map((row) => ({ period: row.period, value: row[code] }));
    } else if (option.domain === "risk") {
      const bucket = code.startsWith("risk_mob3_30") ? "mob3_30" : "fpd30";
      points = (data.series.risk[bucket] || []).map((row) => ({ period: row.period, value: row[code] }));
    } else {
      points = (data.series.variables || [])
        .filter((row) => row.metric === code)
        .map((row) => ({ period: row.period, value: row.value }));
    }
    renderLineChart($("#trend-chart"), [{ name: option.label, points }], { format: option.format });
  }


  function renderOverviewDetails() {
    const data = state.overview;
    const meta = state.meta;
    if (!data || !meta) return;
    const variableMetrics = meta.metrics.filter((metric) => metric.domain === "variables");

    $("#risk-hint").textContent = `滚动 ${meta.risk_cohort_window} 个月 cohort 合并 · 各 cohort 观测至各自 MOB · 已满该账龄`;
    const bucketNames = Object.fromEntries(meta.risk_buckets.map((bucket) => [bucket.code, bucket.name]));
    const asOf = data.as_of;
    const maturityCell = (snapshot) => {
      if (!snapshot || !snapshot.latest_cohort) return "—";
      const through = monthShift(snapshot.latest_cohort, snapshot.mob || 1);
      if (!through) return "—";
      return through <= asOf ? pill("已成熟", "ok") : pill("未成熟", "warn");
    };
    const riskRows = meta.risk_buckets.map((bucket) => {
      const snapshot = data.risk[bucket.code] || {};
      const metrics = snapshot.metrics || {};
      return `
        <tr>
          <td>${escapeHtml(bucketNames[bucket.code] || bucket.code)}</td>
          <td>M${escapeHtml(snapshot.mob ?? bucket.mob)}</td>
          <td>${escapeHtml(
            snapshot.cohort_start && snapshot.cohort_end
              ? `${snapshot.cohort_start} ~ ${snapshot.cohort_end}`
              : snapshot.latest_cohort || "—"
          )}</td>
          <td>${fmtNumber(metrics[`risk_${bucket.code}_order_cnt`])}</td>
          <td>${fmtNumber(snapshot.base ? snapshot.base.order_base : null)}</td>
          <td>${fmtRate(metrics[`risk_${bucket.code}_order_rate`])}</td>
          <td>${fmtRate(metrics[`risk_${bucket.code}_person_rate`])}</td>
          <td>${fmtRate(metrics[`risk_${bucket.code}_amount_rate`])}</td>
          <td>${maturityCell(snapshot)}</td>
        </tr>`;
    }).join("");
    $("#risk-table").innerHTML = `
      <table>
        <thead><tr><th>分桶</th><th>MOB</th><th>cohort 窗口</th><th>逾期笔数</th><th>样本</th><th>笔数率</th><th>人数率</th><th>金额率</th><th>成熟度</th></tr></thead>
        <tbody>${riskRows}</tbody>
      </table>`;

    $("#variable-hint").textContent = `当前月 ${data.variables.current_month} / 基线 ${data.variables.baseline_month}`;
    const variableConfig = ((meta.alerts || {}).variable) || {};
    const psiThreshold = Number(variableConfig.psi_threshold ?? 0.1);
    const csiThreshold = Number(variableConfig.csi_threshold ?? 0.1);
    const variableRows = variableMetrics.map((metric) => {
      const value = data.variables.metrics[metric.code];
      const threshold = metric.code.startsWith("psi") ? psiThreshold : csiThreshold;
      let status = pill("正常", "ok");
      if (value !== null && value !== undefined) {
        if (value >= threshold) status = pill("超阈值", "high");
        else if (value >= threshold * 0.8) status = pill("接近阈值", "warn");
      }
      return `
        <tr>
          <td>${escapeHtml(metric.name)}</td>
          <td>${fmtRatio(value, 4)}</td>
          <td>${fmtRatio(threshold, 2)}</td>
          <td>${status}</td>
        </tr>`;
    }).join("");
    $("#variable-table").innerHTML = `
      <table>
        <thead><tr><th>指标</th><th>当前值</th><th>阈值</th><th>状态</th></tr></thead>
        <tbody>${variableRows}</tbody>
      </table>`;

    $("#recovery-hint").textContent = `${data.recovery.period_start}~${data.recovery.period_end} · 坏账 ${fmtMoney(data.recovery.bad_debt_amount)}`;
    renderLineChart(
      $("#recovery-chart"),
      [{
        name: "回收率",
        points: (data.series.recovery || []).map((row) => ({ period: row.period, value: row.rate })),
      }],
      { format: fmtRate, zeroFloor: true }
    );

    renderVintage();

    const migration = data.migration;
    if (!migration.n) {
      $("#migration").innerHTML = '<div class="empty">该筛选条件下没有可用的迁移样本</div>';
      $("#migration-hint").textContent = "";
      return;
    }
    $("#migration-hint").textContent =
      `${migration.period_from} → ${migration.period_to} · 样本 ${fmtNumber(migration.n)} · 留存率 ${fmtRate(migration.stayed_rate)}`;
    const header = `<tr><th>${escapeHtml(migration.period_from)} ↓ / ${escapeHtml(migration.period_to)} →</th>${
      migration.labels.map((label) => `<th>${escapeHtml(label)}</th>`).join("")
    }</tr>`;
    const body = migration.labels.map((label, rowIndex) => {
      const cells = migration.percent[rowIndex].map((value, colIndex) => {
        const alpha = Math.min(0.92, (value / 100) * 1.05);
        const color = value > 0
          ? `background:rgba(29,78,216,${alpha.toFixed(3)});color:${alpha > 0.55 ? "#fff" : "#0f172a"}`
          : "";
        const strong = rowIndex === colIndex ? "font-weight:600;" : "";
        return `<td class="cell" style="${color};${strong}">${value ? value.toFixed(1) : "·"}</td>`;
      }).join("");
      return `<tr><td>${escapeHtml(label)}</td>${cells}</tr>`;
    }).join("");
    $("#migration").innerHTML = `<table><thead>${header}</thead><tbody>${body}</tbody></table>`;
  }


  function renderVintage() {
    const data = state.overview;
    if (!data || !data.vintage) return;
    const vintage = data.vintage;
    const summary = vintage.summary || {};
    const targetMob = Math.min(3, vintage.max_mob || 3);
    const selected = $("#vintage-metric");
    const isAmount = !selected || selected.value !== "order";
    const field = isAmount ? "amount_rate" : "rate";
    const modeLabel = isAmount ? "金额口径（逾期余额/放款本金）" : "笔数口径（逾期笔数/样本笔数）";

    // 金额口径的趋势线由 rows 现算（后端 summary.trend 只提供笔数率），两者都取最近 3 个 cohort。
    let trend;
    let trendChange;
    if (isAmount) {
      const amountTrend = (vintage.rows || [])
        .filter((row) => row.mob === targetMob && row.amount_rate !== null && row.amount_rate !== undefined)
        .sort((a, b) => (a.cohort < b.cohort ? -1 : a.cohort > b.cohort ? 1 : 0))
        .slice(-3);
      trend = amountTrend.map((row) => ({ period: row.cohort, value: row.amount_rate }));
      trendChange = trend.length >= 2 ? trend[trend.length - 1].value - trend[trend.length - 2].value : null;
    } else {
      trend = (summary.trend || []).map((point) => ({ period: point.cohort, value: point.rate }));
      trendChange = summary.trend_change;
    }

    if (trend.length >= 2 && trendChange !== null && trendChange !== undefined) {
      const sign = trendChange > 0 ? "+" : "";
      $("#vintage-hint").textContent =
        `${modeLabel} · DPD≥${vintage.dpd_min} · MOB${targetMob} 最近 3 个 cohort · 变化 ${sign}${(trendChange * 100).toFixed(2)} pp`;
    } else {
      $("#vintage-hint").textContent = `${modeLabel} · DPD≥${vintage.dpd_min} · 观察至 ${vintage.as_of}`;
    }
    renderLineChart(
      $("#vintage-trend"),
      [{
        name: `MOB${targetMob} 逾期率（${isAmount ? "金额" : "笔数"}）`,
        points: trend,
      }],
      { format: fmtRate }
    );

    const rows = vintage.rows || [];
    const cohorts = vintage.cohorts || [];
    const mobs = vintage.mobs || [];
    if (!rows.length) {
      $("#vintage-matrix").innerHTML = '<div class="empty">该筛选条件下暂无可用的账龄数据</div>';
      $("#vintage-matrix-hint").textContent = "";
      return;
    }
    const index = new Map(rows.map((row) => [`${row.cohort}|${row.mob}`, row]));
    const maxRate = rows.reduce((max, row) => Math.max(max, row[field] || 0), 0) || 1;
    const latestByCohort = Object.fromEntries(
      (summary.latest || []).map((item) => [item.cohort, item.mob])
    );
    const header = `<tr><th>cohort ↓ / MOB →</th>${mobs.map((mob) => `<th>M${mob}</th>`).join("")}<th>最新</th></tr>`;
    const body = cohorts.map((cohort) => {
      const cells = mobs.map((mob) => {
        const row = index.get(`${cohort}|${mob}`);
        if (!row) return '<td class="cell">·</td>';
        const value = row[field];
        const alpha = value === null || value === undefined ? 0 : Math.min(0.9, (value / maxRate) * 0.95);
        const color = alpha > 0.01
          ? `background:rgba(29,78,216,${alpha.toFixed(3)});color:${alpha > 0.5 ? "#fff" : "#0f172a"}`
          : "background:#f8fafc;";
        const dim = row.reliable ? "" : "font-style:italic;opacity:0.65;";
        const tip = `样本 ${fmtNumber(row.base)} · 逾期 ${fmtNumber(row.count)} · 笔数率 ${fmtRate(row.rate)} · 金额率 ${fmtRate(row.amount_rate)}`;
        return `<td class="cell" style="${color}${dim}" title="${escapeHtml(tip)}">${fmtRate(value, 1)}</td>`;
      }).join("");
      const latest = latestByCohort[cohort];
      const latestCell = latest ? `<td class="cell">M${latest}</td>` : '<td class="cell">—</td>';
      return `<tr><td>${escapeHtml(cohort)}</td>${cells}${latestCell}</tr>`;
    }).join("");
    $("#vintage-matrix").innerHTML = `<table><thead>${header}</thead><tbody>${body}</tbody></table>`;
    $("#vintage-matrix-hint").textContent =
      `${isAmount ? "金额" : "笔数"}口径 · ${cohorts.length} 个 cohort × ${mobs.length} 个 MOB · 斜体=样本<${fmtNumber(vintage.min_base)} · 空白格=账龄未走完（右删失）`;
  }


  /* ---------- alerts ---------- */

  function alertValue(alert, value) {
    if (value === null || value === undefined) return "—";
    if (alert.unit === "%") return fmtRate(value);
    if (alert.unit === "元") return fmtMoney(value);
    if (alert.domain === "variables") return fmtRatio(value, 4);
    return fmtNumber(value, 0);
  }

  function alertKindLabel(alert) {
    if (alert.kind === "variable") return "变量稳定性";
    if (alert.kind === "rank_inversion") return "排序倒挂";
    if (alert.kind === "model_drift") return "模型漂移";
    if (alert.kind === "adjustment") return "定额定价事件";
    if (alert.domain === "pricing") return "定额定价";
    if (alert.detector === "stat") return "统计信号";
    if (alert.detector === "rule+stat") return "规则+统计";
    return "业务指标";
  }

  function alertEvidenceLine(alert) {
    const evidence = alert.evidence;
    if (!evidence) return "";
    const parts = [`稳健 z=${Number(evidence.zscore).toFixed(2)}`];
    if (evidence.percentile !== undefined && evidence.percentile !== null) {
      parts.push(`历史分位 ${(Number(evidence.percentile) * 100).toFixed(0)}%`);
    }
    if (alert.sample !== undefined && alert.sample !== null) {
      parts.push(`样本 n=${fmtNumber(alert.sample, 0)}`);
    }
    return `<div class="evidence small">统计证据：${parts.join(" · ")}</div>`;
  }

  /* ---------- structure (客群结构) ---------- */

  function renderStructure(block) {
    if (!block) return;
    const hintEl = $("#structure-hint");
    if (hintEl) {
      hintEl.textContent = `${block.window.start}~${block.window.end} · ${block.dimension_label} · 申请 ${fmtNumber(block.totals.apply_cnt)}`;
    }
    const stages = (block.funnel && block.funnel.stages) || [];
    const max = Math.max(...stages.map((stage) => Number(stage.value) || 0), 1);
    $("#structure-funnel").innerHTML = stages.map((stage) => {
      const width = (((Number(stage.value) || 0) / max) * 100).toFixed(1);
      const rate = stage.rate === null || stage.rate === undefined ? "—" : fmtRate(stage.rate);
      return `
        <div class="funnel-row">
          <div class="funnel-head">
            <span class="funnel-label">${escapeHtml(stage.label)}</span>
            <span class="funnel-ratio">${rate}</span>
          </div>
          <div class="funnel-line">
            <div class="funnel-track">
              <div class="funnel-fill current tone-blue" style="width:${width}%">
                <span class="funnel-num">${fmtNumber(stage.value)}</span>
              </div>
            </div>
          </div>
        </div>`;
    }).join("");
    const rows = (block.rows || []).map((row) => `
      <tr>
        <td>${escapeHtml(row.label)}</td>
        <td>${fmtNumber(row.apply_cnt)}</td>
        <td>${fmtRate(row.pass_rate)}</td>
        <td>${fmtRate(row.disburse_rate)}</td>
        <td>${fmtMoney(row.disburse_amount)}</td>
        <td>${fmtMoney(row.avg_ticket)}</td>
        <td>${fmtNumber(row.avg_term, 1)}</td>
        <td>${fmtRate(row.avg_pricing)}</td>
        <td>${fmtRate(row.disburse_share)}</td>
      </tr>`).join("");
    $("#structure-table").innerHTML = `
      <table>
        <thead><tr><th>${escapeHtml(block.dimension_label)}</th><th>申请</th><th>通过率</th><th>放款率</th><th>放款额</th><th>件均</th><th>期限</th><th>定价</th><th>结构占比</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="9">该筛选条件下无申请</td></tr>'}</tbody>
      </table>`;
    renderStructureMatrix(block.matrix);
  }

  function renderStructureMatrix(matrix) {
    const host = $("#structure-matrix");
    if (!host) return;
    if (!matrix) {
      host.innerHTML = '<div class="empty">选择交叉行列后展示矩阵</div>';
      return;
    }
    const header = `<tr><th>${escapeHtml(matrix.row_label)} ↓ / ${escapeHtml(matrix.col_label)} →</th>${
      matrix.col_labels.map((label) => `<th>${escapeHtml(label)}</th>`).join("")
    }</tr>`;
    const body = matrix.row_labels.map((rowLabel, rowIndex) => {
      const cells = (matrix.percent[rowIndex] || []).map((value, colIndex) => {
        const alpha = Math.min(0.92, (value / 100) * 1.05);
        const color = value > 0
          ? `background:rgba(16,185,129,${alpha.toFixed(3)});color:${alpha > 0.55 ? "#fff" : "#0f172a"}`
          : "";
        return `<td class="cell" style="${color}" title="申请 ${fmtNumber(matrix.counts[rowIndex][colIndex])}">${value ? value.toFixed(1) : "·"}</td>`;
      }).join("");
      return `<tr><td>${escapeHtml(rowLabel)}</td>${cells}</tr>`;
    }).join("");
    host.innerHTML = `<table><thead>${header}</thead><tbody>${body}</tbody></table>`;
  }

  async function loadStructure() {
    if (!state.meta) return;
    const dimension = $("#structure-dimension").value || "customer_type";
    const row = $("#structure-row").value || "new_vs_existing";
    const col = $("#structure-col").value || "tenor";
    const params = new URLSearchParams({
      as_of: state.asOf(),
      dimension,
      lookback: 1,
      row,
      col,
    });
    const filter = state.filter();
    if (filter) {
      params.set("filter_dimension", filter.dimension);
      params.set("filter_value", filter.value);
    }
    try {
      state.structure = await api(`/api/structure?${params.toString()}`);
      renderStructure(state.structure);
    } catch (error) {
      $("#structure-funnel").innerHTML = `<div class="empty">结构数据加载失败：${escapeHtml(error.message)}</div>`;
    }
  }

  /* ---------- variable / model monitoring ---------- */

  function variableThreshold(metric, meta) {
    const config = ((meta && meta.alerts) || {}).variable || {};
    return metric.code.startsWith("psi")
      ? Number(config.psi_threshold ?? 0.1)
      : Number(config.csi_threshold ?? 0.1);
  }

  function renderVariableHeatmap() {
    const data = state.overview;
    const meta = state.meta;
    if (!data || !meta) return;
    const series = data.series.variables || [];
    const metrics = (meta.metrics || []).filter((metric) => metric.domain === "variables");
    const periods = Array.from(new Set(series.map((row) => row.period))).sort();
    const lookup = {};
    series.forEach((row) => { lookup[`${row.metric}|${row.period}`] = row.value; });
    const header = `<tr><th>变量</th>${periods.map((period) => `<th>${period.slice(2)}</th>`).join("")}</tr>`;
    const body = metrics.map((metric) => {
      const threshold = variableThreshold(metric, meta);
      const cells = periods.map((period) => {
        const value = lookup[`${metric.code}|${period}`];
        if (value === null || value === undefined) return '<td class="cell">·</td>';
        const ratio = Math.min(1, Math.max(0, value / (threshold * 2)));
        const over = value >= threshold;
        const color = over
          ? `background:rgba(185,28,28,${(0.18 + ratio * 0.74).toFixed(3)});color:${ratio > 0.5 ? "#fff" : "#0f172a"}`
          : `background:rgba(29,78,216,${(0.08 + ratio * 0.6).toFixed(3)});color:${ratio > 0.55 ? "#fff" : "#0f172a"}`;
        return `<td class="cell" style="${color}" title="${escapeHtml(metric.name)} ${period}：${fmtRatio(value, 4)}">${fmtRatio(value, 3)}</td>`;
      }).join("");
      return `<tr><td>${escapeHtml(metric.name)}</td>${cells}</tr>`;
    }).join("");
    $("#variable-heatmap").innerHTML = `<table><thead>${header}</thead><tbody>${body}</tbody></table>`;
    $("#variable-heatmap-hint").textContent = `红色=达到/超过阈值 · 共 ${metrics.length} 个变量`;
  }

  function renderModelMonitor() {
    const data = state.overview;
    const host = $("#model-monitor");
    if (!data || !host) return;
    const ordering = (data.models && data.models.ordering) || {};
    const series = (ordering.series || []).filter(
      (row) => row.auc !== null && row.auc !== undefined
    );
    $("#model-hint").textContent =
      `${ordering.model_label || "模型"} · MOB${ordering.mob || "—"} · AUC / KS 按月`;
    if (!series.length) {
      host.innerHTML = '<div class="empty">暂无排序样本</div>';
      return;
    }
    renderLineChart(
      host,
      [
        { name: "AUC", points: series.map((row) => ({ period: row.period, value: row.auc })), color: COLORS[0] },
        { name: "KS", points: series.map((row) => ({ period: row.period, value: row.ks })), color: COLORS[2] },
      ],
      { format: (value) => fmtRatio(value, 2), zeroFloor: true }
    );
  }

  function renderInversion() {
    const data = state.overview;
    const block = data && data.models && data.models.rank_inversion;
    if (!block) return;
    $("#inversion-hint").textContent =
      `${block.model_label} · MOB${block.mob} · 样本 ${fmtNumber(block.n)} · 倒挂率 ${fmtRate(block.inversion_rate)}`;
    const inverted = new Set((block.inversions || []).map((item) => item.higher_bin));
    const rows = (block.bins || []).map((bin) => `
      <tr>
        <td>${escapeHtml(bin.label)}</td>
        <td>${fmtNumber(bin.n)}</td>
        <td>${fmtNumber(bin.bad_cnt)}</td>
        <td>${fmtRate(bin.bad_rate)}</td>
        <td>${inverted.has(bin.label) ? pill("倒挂", "high") : pill("正常", "ok")}</td>
      </tr>`).join("");
    $("#inversion-table").innerHTML = `
      <table>
        <thead><tr><th>分数箱</th><th>样本</th><th>30+</th><th>坏率</th><th>状态</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="5">暂无样本</td></tr>'}</tbody>
      </table>`;
  }

  function renderAlerts() {
    if (!state.overview) return;
    const severity = $("#alert-severity").value;
    const kind = $("#alert-kind").value;
    const payload = state.overview.alerts;
    const statistics = payload.statistics || {};
    const issues = (payload.quality && payload.quality.issues) || [];
    const alerts = (payload.alerts || []).filter((alert) =>
      (!severity || alert.severity === severity) && (!kind || alert.kind === kind)
    );
    const summaryEl = $("#alert-summary");
    const suppressed = Number(payload.summary.suppressed || 0);
    summaryEl.textContent =
      `预警 ${payload.summary.total} 条 · 高 ${payload.summary.high} / 中 ${payload.summary.warn}` +
      ` · 统计确认 ${payload.summary.stat || 0}` +
      (suppressed ? ` · 数据闸门抑制 ${suppressed}` : "");
    summaryEl.title = issues.slice(0, 12).map((issue) => issue.detail).join("\n");
    if (!alerts.length) {
      $("#alert-list").innerHTML = '<div class="empty">当前筛选条件下没有预警。</div>';
      return;
    }
    const zThreshold = statistics.zscore_threshold;
    $("#alert-list").innerHTML = alerts.map((alert) => `
      <div class="alert ${escapeHtml(alert.severity)}">
        <div class="row1">
          ${pill(alert.severity_label, alert.severity)}
          <span class="pill info">${alertKindLabel(alert)}</span>
          <span class="title">${escapeHtml(alert.metric_name)}</span>
          <span class="muted small">${escapeHtml(alert.period)}</span>
          ${alert.kind === "business" && alert.metric_code
            ? `<button type="button" class="ghost small drill-btn" data-drill="${escapeHtml(alert.code)}">下钻分析 →</button>`
            : ""}
        </div>
        <div class="msg">${escapeHtml(alert.message)}</div>
        ${alertEvidenceLine(alert)}
        <div class="facts">
          <span>对比区间：${escapeHtml(alert.previous_period)} → ${escapeHtml(alert.current_period)}</span>
          <span>基线：${alertValue(alert, alert.previous)}</span>
          <span>当期：${alertValue(alert, alert.current)}</span>
          ${alert.detector === "stat"
            ? `<span>稳健 z 阈值：${zThreshold}</span>`
            : `<span>阈值：${alertValue(alert, alert.threshold)}</span>`}
        </div>
      </div>`).join("");
  }



  /* ---------- metric explorer ---------- */

  function renderMetricList() {
    const meta = state.meta;
    const groups = [
      { domain: "operational", label: meta.domain_labels.operational },
      { domain: "risk", label: meta.domain_labels.risk },
      { domain: "variables", label: meta.domain_labels.variables },
      { domain: "pricing", label: meta.domain_labels.pricing },
    ];
    $("#metric-list").innerHTML = groups.map((group) => {
      const metrics = meta.metrics.filter(
        (metric) => metric.domain === group.domain && metric.code !== "migration_matrix"
      );
      const buttons = metrics.map((metric) => `
        <button type="button" data-code="${escapeHtml(metric.code)}" class="${
          state.metricCode === metric.code ? "active" : ""
        }">${escapeHtml(metric.name)}</button>`).join("");
      return `<div class="group">${escapeHtml(group.label)}</div>${buttons}`;
    }).join("");
    $("#metric-count").textContent = `${meta.metrics.length} 个指标`;
    $$("#metric-list button").forEach((button) => {
      button.addEventListener("click", () => {
        state.metricCode = button.dataset.code;
        $$("#metric-list button").forEach((node) => node.classList.toggle("active", node === button));
        loadMetricDetail(button.dataset.code);
      });
    });
  }

  function seriesTable(points, format) {
    const rows = points.slice().sort((a, b) => monthIndex(b.period) - monthIndex(a.period)).slice(0, 24);
    const body = rows.map((point) => `
      <tr>
        <td>${escapeHtml(point.period)}</td>
        <td>${escapeHtml(point.group ?? "—")}</td>
        <td>${format(point.value)}</td>
      </tr>`).join("");
    return `<table><thead><tr><th>期间</th><th>分组</th><th>数值</th></tr></thead><tbody>${body}</tbody></table>`;
  }

  function renderBreakdownPanel(payload, format) {
    if (!payload) return "";
    const heading = '<h3 style="margin:16px 0 8px">总-分拆解</h3>';
    const window = payload.window || {};
    const windowNote = `<p class="small muted">窗口 ${escapeHtml(window.start || "—")} → ${escapeHtml(window.end || "—")}；各分组取窗口内最新观测，总量取同一窗口的末期值。</p>`;
    const stability = payload.stability;
    if (stability) {
      const total = stability.total === null || stability.total === undefined
        ? "—"
        : fmtRatio(stability.total, 4);
      const top = stability.top;
      const rows = (stability.rows || []).map((row) => `
        <tr>
          <td>${escapeHtml(row.label || row.bucket)}</td>
          <td>${fmtRate(row.expected_share)}</td>
          <td>${fmtRate(row.actual_share)}</td>
          <td>${fmtDelta(row.share_delta, true)}</td>
          <td>${fmtRatio(row.contribution, 4)}</td>
        </tr>`).join("");
      return `${heading}
        <div class="summary-strip">
          <div><div class="k">PSI / CSI 合计</div><div class="v">${total}</div></div>
          <div><div class="k">基线月</div><div class="v">${escapeHtml(stability.baseline_month || "—")}</div></div>
          <div><div class="k">当期</div><div class="v">${escapeHtml(stability.current_month || "—")}</div></div>
          <div><div class="k">最大贡献分箱</div><div class="v">${
            top ? escapeHtml(top.label || top.bucket) : "—"
          }</div></div>
        </div>
        ${rows
          ? `<table><thead><tr><th>分箱</th><th>基线占比</th><th>当期占比</th><th>占比变化</th><th>贡献</th></tr></thead><tbody>${rows}</tbody></table>`
          : '<div class="empty">该变量在当前窗口没有足够样本做分箱拆解。</div>'}
        <p class="small muted">${escapeHtml(stability.note || "")}</p>`;
    }

    const total = payload.total || {};
    const blocks = (payload.breakdowns || []).map((block) => {
      const rows = (block.rows || []).map((row) => `
        <tr>
          <td>${escapeHtml(row.label || row.group)}</td>
          <td>${format(row.value)}</td>
          <td>${row.base === null || row.base === undefined ? "—" : fmtNumber(row.base)}</td>
          <td>${escapeHtml(row.period || "—")}</td>
        </tr>`).join("");
      return `<div class="breakdown-block">
        <div class="small muted">${escapeHtml(block.label)}（当期）</div>
        <table><thead><tr><th>分组</th><th>当期值</th><th>样本基数</th><th>期间</th></tr></thead><tbody>${rows}</tbody></table>
      </div>`;
    }).join("");
    const drift = (payload.variables || []).filter(
      (item) => item.value !== null && item.value !== undefined
    );
    const driftLine = drift.length
      ? `<div class="small muted" style="margin-top:8px">关联变量漂移（基线 ${
          escapeHtml((payload.variables_window || {}).baseline_month || "—")
        }）：${drift.map((item) =>
          `<span class="pill info">${escapeHtml(item.name)} ${fmtRatio(item.value, 4)}</span>`
        ).join(" ")}</div>`
      : "";
    return `${heading}
      <div class="summary-strip">
        <div><div class="k">总量</div><div class="v">${format(total.value)}</div></div>
        <div><div class="k">总量期间</div><div class="v">${escapeHtml(total.period || "—")}</div></div>
        <div><div class="k">拆解维度</div><div class="v">${(payload.breakdowns || []).length}</div></div>
      </div>
      ${blocks || '<div class="empty">该指标暂无可拆解维度。</div>'}
      ${driftLine}
      ${windowNote}`;
  }

  async function loadMetricDetail(code) {
    const host = $("#metric-detail");
    const meta = state.meta;
    const metric = meta.metrics.find((item) => item.code === code);
    if (!metric) return;
    host.innerHTML = '<div class="empty">加载中…</div>';
    const params = new URLSearchParams({ as_of: state.asOf(), lookback: state.lookback() });
    const filter = state.filter();
    if (filter) {
      params.set("dimension", filter.dimension);
      params.set("value", filter.value);
    }
    try {
      const breakdownParams = new URLSearchParams({
        as_of: state.asOf(),
        lookback: state.lookback(),
      });
      const [payload, breakdown] = await Promise.all([
        api(`/api/metrics/${encodeURIComponent(code)}?${params.toString()}`),
        api(
          `/api/metrics/${encodeURIComponent(code)}/breakdowns?${breakdownParams.toString()}`
        ).catch(() => null),
      ]);
      const format = metricFormatter(metric);
      const summary = payload.summary || {};
      const groups = new Map();
      payload.series.forEach((point) => {
        const key = point.group ?? "整体";
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(point);
      });
      const series = Array.from(groups.entries()).map(([name, points], index) => ({
        name,
        color: COLORS[index % COLORS.length],
        points: points.map((point) => ({ period: point.period, value: point.value })),
      }));
      host.innerHTML = `
        <div class="card-head">
          <div>
            <h2>${escapeHtml(metric.name)}</h2>
            <div class="muted small">${escapeHtml(metric.code)} · 单位：${escapeHtml(metric.unit || "无")} · 口径：${
              escapeHtml(metric.description || "见指标字典")
            }</div>
          </div>
        </div>
        <div class="summary-strip">
          <div><div class="k">最新值</div><div class="v">${format(summary.latest)}</div></div>
          <div><div class="k">最新期间</div><div class="v">${escapeHtml(summary.latest_period || "—")}</div></div>
          <div><div class="k">基线值</div><div class="v">${format(summary.baseline)}</div></div>
          <div><div class="k">变化</div><div class="v">${
            summary.change === null || summary.change === undefined
              ? "—"
              : fmtDelta(summary.change, Boolean(summary.is_rate))
          }</div></div>
        </div>
        ${breakdown ? renderBreakdownPanel(breakdown, format) : ""}
        <div class="chart" id="metric-chart"></div>
        <h3 style="margin:16px 0 8px">口径 SQL</h3>
        <pre class="sql">${escapeHtml(payload.sql)}</pre>
        <h3 style="margin:16px 0 8px">最近 24 个观测</h3>
        ${seriesTable(payload.series, format)}`;
      renderLineChart($("#metric-chart"), series, { format });
    } catch (error) {
      host.innerHTML = `<div class="empty">加载失败：${escapeHtml(error.message)}</div>`;
    }
  }

  /* ---------- markdown ---------- */

  function inlineMarkdown(text) {
    return escapeHtml(text)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  }

  function renderMarkdown(markdown) {
    const lines = String(markdown || "").replace(/\r\n/g, "\n").split("\n");
    const html = [];
    let index = 0;
    while (index < lines.length) {
      const line = lines[index];
      if (/^```/.test(line.trim())) {
        const buffer = [];
        index += 1;
        while (index < lines.length && !/^```/.test(lines[index].trim())) {
          buffer.push(lines[index]);
          index += 1;
        }
        index += 1;
        html.push(`<pre class="code">${escapeHtml(buffer.join("\n"))}</pre>`);
        continue;
      }
      if (/^\|/.test(line.trim()) && index + 1 < lines.length && /^\|[\s:|-]+\|?$/.test(lines[index + 1].trim())) {
        const header = line.trim().replace(/^\||\|$/g, "").split("|").map((cell) => cell.trim());
        index += 2;
        const rows = [];
        while (index < lines.length && /^\|/.test(lines[index].trim())) {
          rows.push(lines[index].trim().replace(/^\||\|$/g, "").split("|").map((cell) => cell.trim()));
          index += 1;
        }
        html.push(
          `<table><thead><tr>${header.map((cell) => `<th>${inlineMarkdown(cell)}</th>`).join("")}</tr></thead>`
          + `<tbody>${rows.map((row) => `<tr>${row.map((cell) => `<td>${inlineMarkdown(cell)}</td>`).join("")}</tr>`).join("")}</tbody></table>`
        );
        continue;
      }
      const heading = /^(#{1,6})\s+(.*)$/.exec(line);
      if (heading) {
        const level = heading[1].length;
        html.push(`<h${level}>${inlineMarkdown(heading[2])}</h${level}>`);
        index += 1;
        continue;
      }
      if (/^>\s?/.test(line)) {
        html.push(`<blockquote>${inlineMarkdown(line.replace(/^>\s?/, ""))}</blockquote>`);
        index += 1;
        continue;
      }
      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (index < lines.length && /^\s*[-*]\s+/.test(lines[index])) {
          items.push(`<li>${inlineMarkdown(lines[index].replace(/^\s*[-*]\s+/, ""))}</li>`);
          index += 1;
        }
        html.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (/^\s*\d+[.)]\s+/.test(line)) {
        const items = [];
        while (index < lines.length && /^\s*\d+[.)]\s+/.test(lines[index])) {
          items.push(`<li>${inlineMarkdown(lines[index].replace(/^\s*\d+[.)]\s+/, ""))}</li>`);
          index += 1;
        }
        html.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
        html.push("<hr />");
        index += 1;
        continue;
      }
      if (!line.trim()) {
        index += 1;
        continue;
      }
      const paragraph = [line];
      index += 1;
      while (
        index < lines.length &&
        lines[index].trim() &&
        !/^(#{1,6}\s|\||>\s?|\s*[-*]\s+|\s*\d+[.)]\s+|```)/.test(lines[index])
      ) {
        paragraph.push(lines[index]);
        index += 1;
      }
      html.push(`<p>${inlineMarkdown(paragraph.join(" "))}</p>`);
    }
    return html.join("\n");
  }


  /* ---------- analysis ---------- */

  const ANALYSIS_METRICS = [
    "order_pass_rate",
    "person_pass_rate",
    "order_disburse_rate",
    "order_apply_cnt",
    "disburse_amount",
    "risk_fpd0_order_rate",
    "risk_fpd7_order_rate",
    "risk_fpd30_order_rate",
    "risk_fpd30_amount_rate",
    "risk_mob3_30_order_rate",
    "risk_mob3_30_amount_rate",
    "risk_mob6_60_order_rate",
    "risk_mob12_90_order_rate",
    "risk_mob12_90_amount_rate",
    "psi_score",
    "csi_score",
    "csi_income",
  ];

  /* ---------- drilldown attribution strip ---------- */

  const DRIVER_LABELS = { mix: "结构", rate: "表现", volume: "量级", mixed: "结构+表现" };

  function fmtEffect(value, mode, unit) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    const num = Number(value);
    const sign = num > 0 ? "+" : "";
    if (mode === "rate") return `${sign}${(num * 100).toFixed(2)} pp`;
    if (unit === "元") return `${sign}${fmtMoney(num)}`;
    return `${sign}${fmtNumber(num)}`;
  }

  function renderAttributionStrip(payload) {
    const blocks = Object.values(payload.attribution || {});
    if (!blocks.length) return "";
    const format = metricFormatter(payload.metric);
    const cards = blocks.map((block) => {
      const mode = block.mode;
      const top = block.top;
      const coverage = block.coverage === null || block.coverage === undefined
        ? "未匹配"
        : fmtRate(block.coverage, 1);
      const split = mode === "rate"
        ? `<div class="attr-split">
             <span>结构 ${fmtEffect(block.mix_effect, mode, block.unit)}</span>
             <span>表现 ${fmtEffect(block.rate_effect, mode, block.unit)}</span>
             <span class="muted">残差 ${fmtEffect(block.residual, mode, block.unit)}</span>
           </div>`
        : `<div class="attr-split">
             <span>分组增量合计 ${fmtEffect(block.explained, mode, block.unit)}</span>
             <span class="muted">残差 ${fmtEffect(block.residual, mode, block.unit)}</span>
           </div>`;
      const topLine = top
        ? `<div class="attr-top">最大贡献 <b>${escapeHtml(top.group)}</b>
             ${fmtEffect(top.contribution, mode, block.unit)}（${fmtRate(top.share, 1)}）
             <span class="pill info">${escapeHtml(DRIVER_LABELS[top.driver] || top.driver)}</span></div>`
        : '<div class="attr-top muted">无可匹配分组</div>';
      return `
        <article class="attr-card">
          <header>
            <span>按${escapeHtml(block.label)}</span>
            <span class="pill ${mode === "rate" ? "warn" : "ok"}">${mode === "rate" ? "结构×表现" : "量级分解"}</span>
          </header>
          <div class="attr-total">${fmtEffect(block.total_change, mode, block.unit)}</div>
          ${split}
          ${topLine}
          <div class="attr-meta">基线覆盖 ${coverage} · 基线 ${format(block.target_baseline)} → 当期 ${format(block.target_current)}</div>
        </article>`;
    });
    const extras = [];
    const vintage = payload.vintage;
    const trend = vintage && vintage.summary ? vintage.summary.trend : null;
    if (trend && trend.length) {
      const change = vintage.summary.trend_change;
      const suffix = change === null || change === undefined ? "" : `（${fmtDelta(change, true)}）`;
      extras.push(
        `<span>Vintage DPD≥${vintage.dpd_min} MOB3 笔数率：${trend.map((point) => `${point.cohort} ${fmtRate(point.rate)}`).join(" → ")}${suffix}</span>`
      );
    }
    const roll = payload.roll_rate;
    if (roll && roll.n) {
      const endMob = roll.mob_to ?? roll.mob_from;
      const span = endMob === roll.mob_from
        ? `MOB${roll.mob_from}→${roll.mob_from + 1}`
        : `MOB${roll.mob_from}-${endMob}→下一期`;
      extras.push(
        `<span>Roll-rate ${span}：90+ 治愈 ${fmtRate(roll.cure_rate_90plus)}，1-30 上迁 ${fmtRate(roll.roll_rate_1_30)}（n=${fmtNumber(roll.n)}）</span>`
      );
    }
    return `<section class="attr-strip">
      <div class="attr-head">
        <h3>归因速览</h3>
        <span class="hint">总变化 = 分组效应合计 + 未解释残差（未匹配分组不插补）</span>
      </div>
      <div class="attr-grid">${cards.join("")}</div>
      ${extras.length ? `<div class="attr-extra">${extras.join("")}</div>` : ""}
    </section>`;
  }


  /* ---------- knowledge citations ---------- */

  function snippet(text, limit = 180) {
    const flat = String(text || "").replace(/\s+/g, " ").trim();
    return flat.length > limit ? `${flat.slice(0, limit - 3).trim()}...` : flat;
  }

  function fmtTimestamp(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value || "");
    return date.toLocaleString("zh-CN", { hour12: false });
  }

  function documentUrl(source) {
    return String(source || "")
      .split("/")
      .map((segment) => encodeURIComponent(segment))
      .join("/");
  }

  function renderCitations(citations, note, options = {}) {
    const full = Boolean(options.full);
    if (!citations.length) {
      return `<div class="knowledge-miss">${escapeHtml(note || "知识库未命中相关口径。")}</div>`;
    }
    const items = citations.map((item) => {
      const meta = [
        item.effective_date ? `生效日期 ${escapeHtml(item.effective_date)}` : "生效日期未标注",
        item.score === null || item.score === undefined ? "" : `相关度 ${fmtRatio(item.score)}`,
      ].filter(Boolean).join(" · ");
      const body = full
        ? `<div class="citation-text md small">${renderMarkdown(item.text)}</div>`
        : `<p class="citation-text small">${escapeHtml(snippet(item.text))}</p>`;
      const source = String(item.source || "");
      const isReport = source.startsWith("report:");
      const open = source
        ? isReport
          ? `<a class="small citation-open" href="/api/reports/${encodeURIComponent(source.slice(7))}/download" target="_blank" rel="noopener">打开报告</a>`
          : `<a class="small citation-open" href="/api/knowledge/documents/${documentUrl(source)}" target="_blank" rel="noopener">打开文档</a>`
        : "";
      return `
      <li class="citation">
        <div class="citation-head">
          <b>${escapeHtml(item.title)}</b>
          <span class="pill info">${escapeHtml(item.citation)}</span>
          ${open}
        </div>
        <div class="citation-meta small muted">${meta}</div>
        ${body}
      </li>`;
    }).join("");
    return `<ul class="citation-list">${items}</ul>
      <p class="small muted">${escapeHtml(note || "")}</p>`;
  }

  function renderGlossaryCard(card) {
    if (!card) return "";
    if (card.kind === "field") {
      const usedByAll = card.used_by || [];
      const usedBy = usedByAll.slice(0, 8).map((item) =>
        `<span class="pill info">${escapeHtml(item.name)}</span>`
      ).join(" ") || '<span class="small muted">暂未被指标直接引用</span>';
      const usedByMore = usedByAll.length > 8
        ? `<span class="small muted">等 ${usedByAll.length} 个指标</span>`
        : "";
      return `<div class="glossary-card">
        <div class="glossary-head">
          <span class="pill ok">字段口径</span>
          <strong>${escapeHtml(card.title)}</strong>
          <span class="mono small">${escapeHtml(card.table)}.${escapeHtml(card.column)}</span>
        </div>
        <div class="summary-strip">
          <div><div class="k">所属表</div><div class="v">${escapeHtml(card.table_label || card.table)}</div></div>
          <div><div class="k">字段名</div><div class="v mono">${escapeHtml(card.column)}</div></div>
          <div><div class="k">类型</div><div class="v">${escapeHtml(card.type)}</div></div>
        </div>
        <div class="small"><b>业务含义：</b>${escapeHtml(card.meaning)}</div>
        <div class="small"><b>生成方式：</b>${escapeHtml(card.generation)}</div>
        <div class="small" style="margin-top:6px"><b>被引用指标：</b>${usedBy} ${usedByMore}</div>
      </div>`;
    }
    const formula = card.formula
      ? `<div class="small"><b>口径：</b>${escapeHtml(card.formula)}</div>`
      : "";
    const tables = (card.tables || []).map((name) => `<code>${escapeHtml(name)}</code>`).join(" ");
    const sources = (card.sources || []).map((item) => `
      <tr>
        <td><code>${escapeHtml(item.column)}</code></td>
        <td>${escapeHtml(item.label)}</td>
        <td class="small muted">${escapeHtml(item.meaning)}</td>
      </tr>`).join("");
    const distribution = card.distribution
      ? `<div class="small"><b>分布口径：</b>特征 ${escapeHtml(card.distribution.feature_label || card.distribution.feature || "—")}（${escapeHtml(card.distribution.kind)}）</div>`
      : "";
    return `<div class="glossary-card">
      <div class="glossary-head">
        <span class="pill ok">指标口径</span>
        <strong>${escapeHtml(card.title)}</strong>
        <span class="mono small">${escapeHtml(card.code)}</span>
      </div>
      <div class="summary-strip">
        <div><div class="k">指标域</div><div class="v">${escapeHtml(card.domain_label || card.domain)}</div></div>
        <div><div class="k">单位</div><div class="v">${escapeHtml(card.unit || "无")}</div></div>
        <div><div class="k">方向</div><div class="v">${card.higher_is_worse ? "越高越差" : "越高越好 / 中性"}</div></div>
        <div><div class="k">可拆维度</div><div class="v">${fmtNumber((card.dimensions || []).length)}</div></div>
      </div>
      <div class="small"><b>定义：</b>${escapeHtml(card.description || "—")}</div>
      ${formula}
      ${distribution}
      <div class="small"><b>取数表：</b>${tables || "—"}</div>
      ${sources
        ? `<table><thead><tr><th>字段</th><th>含义</th><th>生成方式</th></tr></thead><tbody>${sources}</tbody></table>`
        : ""}
      ${card.note ? `<p class="small muted">${escapeHtml(card.note)}</p>` : ""}
      <details class="glossary-sql"><summary class="small">查看口径 SQL</summary><pre class="sql">${escapeHtml(card.sql)}</pre></details>
    </div>`;
  }

  function renderKnowledgeBlock(knowledge, options = {}) {
    if (!knowledge) return "";
    const citations = knowledge.citations || [];
    const structured = knowledge.structured || null;
    const answer = knowledge.answer || "";
    const hit = citations.length > 0 || Boolean(structured);
    const query = knowledge.query
      ? `<span class="hint">检索：${escapeHtml(snippet(knowledge.query, 60))}</span>`
      : "";
    const badge = answer
      ? "AI 作答"
      : structured
        ? "结构化口径"
        : hit
          ? `命中 ${citations.length} 条`
          : "未命中";
    const answerHtml = answer
      ? `<div class="knowledge-answer">
          <div class="small muted">本地大模型基于检索片段作答（[n] 为引用编号），请人工复核：</div>
          <div class="md">${renderMarkdown(answer)}</div>
        </div>`
      : "";
    const citationsHtml =
      structured && !citations.length
        ? ""
        : renderCitations(citations, knowledge.note, options);
    return `<section class="knowledge ${hit ? "" : "restricted"}">
      <div class="card-head">
        <h3>知识库引用</h3>
        <span class="pill ${hit ? "ok" : "high"}">${escapeHtml(badge)}</span>
        ${query}
      </div>
      ${answerHtml}
      ${structured ? renderGlossaryCard(structured) : ""}
      ${citationsHtml}
    </section>`;
  }

  /* ---------- HITL ---------- */

  const HITL_LABELS = {
    continue: "已通过",
    restricted: "受限展示",
    needs_clarification: "待人工澄清",
    blocked_conflict: "口径冲突待裁决",
  };
  const HITL_PILLS = {
    continue: "ok",
    restricted: "warn",
    needs_clarification: "high",
    blocked_conflict: "high",
  };

  function hitlOptions(pending) {
    const detail = pending.detail || {};
    let options = [];
    if (pending.kind === "conflict" && Array.isArray(detail.conflicts)) {
      options = detail.conflicts
        .map((item) => item.citation || item.source || item.title)
        .filter(Boolean);
    } else if (pending.kind === "low_sample") {
      options = ["按现有分组受限展示"];
    } else if (pending.kind === "missing_definition") {
      options = ["按现有报告口径受限展示"];
    }
    if (!options.length) return "";
    return `<div class="hitl-options">${options
      .map((text) => `<button type="button" class="chip" data-hitl-option="${escapeHtml(text)}">${escapeHtml(text)}</button>`)
      .join("")}</div>`;
  }

  function renderHitl(payload) {
    const host = $("#analysis-hitl");
    const hitl = payload && payload.hitl;
    if (!hitl) {
      host.hidden = true;
      host.innerHTML = "";
      return;
    }
    const status = hitl.status || "continue";
    const checks = (hitl.checks || []).map((check) => {
      const hasDetail = check.detail && Object.keys(check.detail).length;
      const title = hasDetail ? ` title="${escapeHtml(JSON.stringify(check.detail))}"` : "";
      return `<span class="pill ${check.status === "ok" ? "ok" : "warn"}"${title}>${escapeHtml(check.label || check.code)}</span>`;
    }).join("");
    const runId = payload.run_id
      ? `<span class="hint">run ${escapeHtml(payload.run_id)}</span>`
      : "";
    const pending = hitl.pending;
    const prompt = pending ? `
      <div class="hitl-prompt">
        <div class="hitl-question">${escapeHtml(pending.question || hitl.message || "")}</div>
        ${hitlOptions(pending)}
        <textarea data-hitl-input rows="2" placeholder="输入人工确认内容，或点击上方建议"></textarea>
        <div class="hitl-actions">
          <button type="button" class="primary small" data-hitl-submit>提交人工确认</button>
          <span class="small muted">提交后写入审计，仅追加不覆盖。</span>
        </div>
      </div>` : "";
    host.hidden = false;
    host.innerHTML = `
      <div class="hitl-head">
        <h3>人工介入（HITL）</h3>
        <span class="pill ${HITL_PILLS[status] || "info"}">${escapeHtml(HITL_LABELS[status] || status)}</span>
        ${runId}
      </div>
      <div class="hitl-checks">${checks}</div>
      <p class="small">${escapeHtml(hitl.message || "")}</p>
      ${hitl.human_note ? `<p class="hitl-note small">人工备注：${escapeHtml(hitl.human_note)}</p>` : ""}
      ${prompt}`;
  }

  async function submitHitl(button) {
    const payload = state.analysis;
    const pending = payload && payload.hitl && payload.hitl.pending;
    if (!pending) {
      toast("当前没有待处理的人工确认项");
      return;
    }
    const input = $("#analysis-hitl textarea[data-hitl-input]");
    const response = (input ? input.value : "").trim();
    if (!response) {
      toast("请填写人工确认内容");
      return;
    }
    button.disabled = true;
    try {
      const decision = await api("/api/hitl/resolve", {
        method: "POST",
        body: JSON.stringify({ ...pending, response, run_id: payload.run_id || null }),
      });
      const checks = decision.checks && decision.checks.length
        ? decision.checks
        : payload.hitl.checks;
      state.analysis = { ...payload, hitl: { ...payload.hitl, ...decision, checks } };
      renderHitl(state.analysis);
      state.auditLoaded = false;
      toast(decision.status === "continue" ? "人工确认已记录，可继续出具结论" : "仍需补充信息才能继续");
    } catch (error) {
      button.disabled = false;
      toast(`提交失败：${error.message}`);
    }
  }

  /* ---------- audit trail & knowledge search ---------- */

  async function loadAudit(force = false) {
    if (state.auditLoaded && !force) return;
    const host = $("#audit-list");
    host.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const payload = await api("/api/audit?limit=50");
      state.auditLoaded = true;
      const runs = payload.runs || [];
      if (!runs.length) {
        host.innerHTML = '<div class="empty">暂无运行记录。</div>';
        return;
      }
      const rows = runs.map((run) => {
        const status = run.status || "";
        const tone = status === "success" || status === "continue"
          ? "ok"
          : status === "error"
            ? "high"
            : "warn";
        return `
          <tr>
            <td class="small">${escapeHtml(fmtTimestamp(run.timestamp))}</td>
            <td class="small">${escapeHtml(run.event || "")}</td>
            <td class="small">${escapeHtml(run.scenario || run.kind || "—")}</td>
            <td><span class="pill ${tone}">${escapeHtml(status)}</span></td>
            <td class="small">${run.knowledge_count === undefined ? "—" : fmtNumber(run.knowledge_count)}</td>
            <td class="small muted">${escapeHtml(run.run_id || "")}</td>
          </tr>`;
      }).join("");
      host.innerHTML = `<table class="audit-table">
        <thead><tr><th>时间</th><th>事件</th><th>场景</th><th>状态</th><th>引用</th><th>run_id</th></tr></thead>
        <tbody>${rows}</tbody></table>`;
    } catch (error) {
      host.innerHTML = `<div class="empty">加载失败：${escapeHtml(error.message)}</div>`;
    }
  }

  async function searchKnowledge(event) {
    event.preventDefault();
    const query = $("#knowledge-query").value.trim();
    if (!query) {
      toast("请输入检索关键词");
      return;
    }
    const host = $("#knowledge-hits");
    host.innerHTML = '<div class="empty">检索中…</div>';
    try {
      const payload = await api(`/api/knowledge/search?q=${encodeURIComponent(query)}&top_k=4`);
      host.innerHTML = renderKnowledgeBlock(payload, { full: true });
    } catch (error) {
      host.innerHTML = `<div class="empty">检索失败：${escapeHtml(error.message)}</div>`;
    }
  }

  function renderAnalysisMetrics() {
    const meta = state.meta;
    const defaults = new Set(["order_pass_rate", "risk_fpd30_order_rate"]);
    const metrics = ANALYSIS_METRICS
      .map((code) => meta.metrics.find((metric) => metric.code === code))
      .filter(Boolean);
    $("#analysis-metrics").innerHTML = metrics.map((metric) => `
      <label>
        <input type="checkbox" value="${escapeHtml(metric.code)}" ${defaults.has(metric.code) ? "checked" : ""} />
        ${escapeHtml(metric.name)}
      </label>`).join("");
  }

  function syncScenarioFields() {
    const scenario = $("#analysis-scenario").value;
    $("#backtest-fields").hidden = scenario !== "backtest";
    $("#drilldown-fields").hidden = scenario !== "drilldown";
    $("#analysis-metrics-fieldset").hidden = scenario === "drilldown";
    const groupLabel = $("#analysis-group").closest("label");
    if (groupLabel) groupLabel.hidden = scenario === "drilldown";
  }

  function startDrilldown(alert) {
    state.drilldownAlert = alert;
    setTab("analysis");
    $("#analysis-scenario").value = "drilldown";
    syncScenarioFields();
    const isOperational = alert.domain === "operational";
    $("#drilldown-banner").innerHTML = `
      <div class="drill-head">
        ${pill(alert.severity_label, alert.severity)}
        <strong>${escapeHtml(alert.metric_name)}</strong>
        <span class="muted small">当期 ${escapeHtml(alert.current_period)} · 基线 ${escapeHtml(alert.previous_period)}</span>
      </div>
      <div class="small">预警口径：${escapeHtml(alert.message)}</div>
      <div class="small muted">报告复用预警的当期与前 3 月均值基线，按「结论 → 总体 → 纵向 → 横向 → 口径」展开。</div>`;
    $$("#analysis-metrics input").forEach((node) => {
      node.checked = node.value === alert.metric_code;
    });
    Array.from($("#analysis-breakdown").options).forEach((option) => {
      option.selected =
        option.value === "score_band"
          ? isOperational
          : option.value === "channel" || option.value === "segment";
    });
    $("#analysis-title").value = `${alert.metric_name} 预警下钻分析（${alert.current_period}）`;
    $("#analysis-output").innerHTML =
      '<div class="empty">已载入预警口径，点击“生成分析报告”开始下钻。</div>';
    $("#analysis-download").hidden = true;
    state.analysis = null;
    renderHitl(null);
    toast(`已载入「${alert.metric_name}」预警口径，可直接生成下钻分析`);
  }

  async function runAnalysis(event) {
    event.preventDefault();
    const scenario = $("#analysis-scenario").value;
    const group = $("#analysis-group").value;
    const filter = state.filter();
    const body = {
      scenario,
      as_of: state.asOf(),
      lookback_months: state.lookback(),
      filters: filter ? { [filter.dimension]: filter.value } : {},
    };
    const title = $("#analysis-title").value.trim();
    if (title) body.title = title;
    if (scenario === "drilldown") {
      if (!state.drilldownAlert) {
        toast("请先在预警中心点击一条预警的“下钻分析”");
        return;
      }
      body.alert = state.drilldownAlert;
      body.metrics = [state.drilldownAlert.metric_code];
      body.dimensions = Array.from($("#analysis-breakdown").selectedOptions).map(
        (option) => option.value
      );
    } else {
      const codes = $$("#analysis-metrics input:checked").map((node) => node.value);
      if (!codes.length) {
        toast("请至少选择一个指标");
        return;
      }
      if (codes.length > 4) {
        toast("趋势分析最多支持 4 个指标");
        return;
      }
      body.metrics = codes;
      body.dimensions = group ? [group] : [];
    }
    if (scenario === "backtest") {
      const thresholds = $("#analysis-thresholds").value
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean)
        .map(Number);
      if (!thresholds.length || thresholds.some((value) => Number.isNaN(value))) {
        toast("评分阈值需为逗号分隔的数字");
        return;
      }
      body.thresholds = thresholds;
    }
    const output = $("#analysis-output");
    output.innerHTML = '<div class="empty">正在生成报告，请稍候…</div>';
    $("#analysis-download").hidden = true;
    state.analysis = null;
    renderHitl(null);
    try {
      const payload = await api("/api/analysis", { method: "POST", body: JSON.stringify(body) });
      state.analysis = payload;
      const strip = payload.scenario === "drilldown" ? renderAttributionStrip(payload) : "";
      output.innerHTML = `${strip}<div class="md">${renderMarkdown(payload.markdown)}</div>${renderKnowledgeBlock(payload.knowledge)}`;
      renderHitl(payload);
      if (payload.report) {
        const link = $("#analysis-download");
        link.href = `/api/reports/${encodeURIComponent(payload.report.id)}/download`;
        link.hidden = false;
      }
      state.reportsLoaded = false;
      toast(`分析完成，已归档报告 ${payload.report ? payload.report.id : ""}`);
    } catch (error) {
      output.innerHTML = `<div class="empty">生成失败：${escapeHtml(error.message)}</div>`;
      toast(error.message);
    }
  }

  /* ---------- reports ---------- */

  function renderReportPager(payload) {
    const pager = $("#report-pager");
    if (!pager) return;
    if (!payload || !payload.pages || payload.pages <= 1) {
      pager.hidden = true;
      pager.innerHTML = "";
      return;
    }
    pager.hidden = false;
    pager.innerHTML = `
      <button type="button" class="ghost small" data-page="${payload.page - 1}" ${
        payload.page <= 1 ? "disabled" : ""
      }>上一页</button>
      <span class="small muted">第 ${payload.page} / ${payload.pages} 页 · 共 ${fmtNumber(payload.total)} 份</span>
      <button type="button" class="ghost small" data-page="${payload.page + 1}" ${
        payload.page >= payload.pages ? "disabled" : ""
      }>下一页</button>`;
    $$("button[data-page]", pager).forEach((button) => {
      button.addEventListener("click", () => {
        const page = Number(button.dataset.page);
        if (!page || page === state.reportPage) return;
        state.reportPage = page;
        loadReports(true);
      });
    });
  }

  async function loadReports(force = false) {
    if (state.reportsLoaded && !force) return;
    const host = $("#report-list");
    host.innerHTML = '<div class="empty">加载中…</div>';
    const params = new URLSearchParams({
      page: String(state.reportPage),
      page_size: String(state.reportPageSize),
    });
    if (state.reportQuery) params.set("q", state.reportQuery);
    try {
      const payload = await api(`/api/reports?${params.toString()}`);
      state.reportsLoaded = true;
      state.reportPage = payload.page || 1;
      renderReportPager(payload);
      if (!payload.reports.length) {
        host.innerHTML = state.reportQuery
          ? `<div class="empty">没有匹配「${escapeHtml(state.reportQuery)}」的报告。</div>`
          : '<div class="empty">暂无历史报告，可在“专题分析”中生成。</div>';
        return;
      }
      host.innerHTML = payload.reports.map((report) => `
        <div class="report-item ${state.reportId === report.id ? "active" : ""}" data-id="${escapeHtml(report.id)}">
          <div class="t">${escapeHtml(report.title)}</div>
          <div class="m">${escapeHtml(report.scenario)} · ${escapeHtml(report.as_of)} · ${escapeHtml(report.created_at)}</div>
          <div class="m mono">${escapeHtml(report.id)}</div>
        </div>`).join("");
      $$(".report-item", host).forEach((node) => {
        node.addEventListener("click", () => openReport(node.dataset.id));
      });
      const active = payload.reports.some((report) => report.id === state.reportId)
        ? state.reportId
        : payload.reports[0].id;
      openReport(active);
    } catch (error) {
      host.innerHTML = `<div class="empty">加载失败：${escapeHtml(error.message)}</div>`;
    }
  }

  function searchReports(event) {
    event.preventDefault();
    state.reportQuery = $("#report-search").value.trim();
    state.reportPage = 1;
    state.reportsLoaded = false;
    loadReports(true);
  }

  async function openReport(reportId) {
    const view = $("#report-view");
    view.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const report = await api(`/api/reports/${encodeURIComponent(reportId)}`);
      state.reportId = report.id;
      $("#report-title").textContent = report.title;
      view.innerHTML = `<div class="md">${renderMarkdown(report.content)}</div>`;
      const link = $("#report-download");
      link.href = `/api/reports/${encodeURIComponent(report.id)}/download`;
      link.hidden = false;
      $$(".report-item").forEach((node) =>
        node.classList.toggle("active", node.dataset.id === report.id)
      );
    } catch (error) {
      view.innerHTML = `<div class="empty">加载失败：${escapeHtml(error.message)}</div>`;
    }
  }


  /* ---------- 定额定价 (pricing) ---------- */

  const RISK_GRADE_LABELS = {
    A: "A档（优）",
    B: "B档（良）",
    C: "C档（关注）",
    D: "D档（高风险）",
  };

  function fmtPercentSigned(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    const number = Number(value) * 100;
    return `${number > 0 ? "+" : ""}${number.toFixed(1)}%`;
  }

  function pricingMetricFormat(metric, value) {
    if (value === null || value === undefined) return "—";
    return metricFormatter(metric)(value);
  }

  function renderPricingTrend() {
    const data = state.pricing;
    const meta = state.meta;
    if (!data || !meta) return;
    const select = $("#pricing-trend-metric");
    const code = select.value || "avg_pricing_disbursed";
    const metric = (meta.metrics || []).find((item) => item.code === code);
    if (!metric) return;
    const points = (data.series || []).map((row) => ({ period: row.period, value: row[code] }));
    renderLineChart($("#pricing-trend"), [{ name: metric.name, points }], {
      format: metricFormatter(metric),
      zeroFloor: true,
    });
  }

  function renderPricingGrades() {
    const data = state.pricing;
    if (!data) return;
    const rows = data.by_grade || [];
    $("#pricing-grade-hint").textContent = `${data.period} · 按 ABCD 风险分档`;
    const body = rows.map((row) => {
      const applyCnt = Number(row.order_apply_cnt) || 0;
      const passRate = applyCnt ? (Number(row.pass_cnt) || 0) / applyCnt : null;
      return `
        <tr>
          <td>${escapeHtml(RISK_GRADE_LABELS[row.group] || row.group)}</td>
          <td>${fmtNumber(applyCnt)}</td>
          <td>${fmtRate(passRate)}</td>
          <td>${fmtMoney(row.avg_limit_granted)}</td>
          <td>${fmtRate(row.avg_pricing_disbursed)}</td>
          <td>${fmtRate(row.cap_hit_rate)}</td>
          <td>${fmtRate(row.preapproval_coverage)}</td>
        </tr>`;
    }).join("");
    $("#pricing-grade-table").innerHTML = `
      <table>
        <thead><tr><th>风险分档</th><th>申请</th><th>通过率</th><th>笔均授信</th><th>放款定价</th><th>盖帽命中率</th><th>预授信覆盖</th></tr></thead>
        <tbody>${body || '<tr><td colspan="7">当前筛选条件下无数据</td></tr>'}</tbody>
      </table>`;
  }

  function renderPricingMatrix() {
    const data = state.pricing;
    const host = $("#pricing-matrix");
    if (!data || !host) return;
    const matrix = data.matrix;
    $("#pricing-matrix-hint").textContent = matrix
      ? `窗口 ${matrix.window.start}~${matrix.window.end} · 单元格 = 申请数 / 放款平均定价`
      : "";
    if (!matrix || matrix.empty) {
      host.innerHTML = '<div class="empty">当前筛选条件下无矩阵数据</div>';
      return;
    }
    const header = `<tr><th>风险分档</th>${matrix.col_labels
      .map((label) => `<th>${escapeHtml(label)}</th>`)
      .join("")}</tr>`;
    const body = matrix.rows
      .map((row, rowIndex) => {
        const cells = matrix.cols
          .map((_col, colIndex) => {
            const count = matrix.counts[rowIndex][colIndex];
            const price = matrix.avg_pricing[rowIndex][colIndex];
            return `<td><div>${fmtNumber(count)}</div><div class="small muted">${count ? fmtRate(price) : "—"}</div></td>`;
          })
          .join("");
        return `<tr><th>${escapeHtml(matrix.row_labels[rowIndex] || row)}</th>${cells}</tr>`;
      })
      .join("");
    host.innerHTML = `<table><thead>${header}</thead><tbody>${body}</tbody></table>`;
  }

  function renderPricingAdjustments() {
    const data = state.pricing;
    if (!data) return;
    const adjustments = data.adjustments || {};
    const byType = adjustments.by_type || [];
    $("#pricing-adjust-hint").textContent =
      `窗口 ${adjustments.window ? `${adjustments.window.start}~${adjustments.window.end}` : ""} · 共 ${fmtNumber(adjustments.total_events)} 条`;
    const typeBody = byType
      .map(
        (row) => `
      <tr>
        <td>${escapeHtml(row.group_label || row.group)}</td>
        <td>${fmtNumber(row.event_cnt)}</td>
        <td>${fmtPercentSigned(row.avg_delta_pct)}</td>
        <td>${fmtRate(row.outcome_bad_rate)}</td>
        <td>${fmtRate(row.outcome_draw_rate)}</td>
      </tr>`,
      )
      .join("");
    $("#pricing-adjust-table").innerHTML = `
      <table>
        <thead><tr><th>事件类型</th><th>事件数</th><th>平均幅度</th><th>风险回溯率</th><th>再借率</th></tr></thead>
        <tbody>${typeBody || '<tr><td colspan="5">窗口内无调整事件</td></tr>'}</tbody>
      </table>`;
    const recent = (adjustments.recent || [])
      .slice(0, 8)
      .map((row) => {
        const isLimit = row.event_type === "limit_up" || row.event_type === "limit_down";
        const fmtValue = (value) => (isLimit ? fmtMoney(value) : fmtRate(value));
        return `
        <tr>
          <td>${escapeHtml(row.event_month)}</td>
          <td>${escapeHtml(row.event_type_label)}</td>
          <td>${escapeHtml(row.reason_label)}</td>
          <td>${escapeHtml(RISK_GRADE_LABELS[row.risk_grade] || row.risk_grade)}</td>
          <td>${fmtValue(row.before_value)} → ${fmtValue(row.after_value)}</td>
          <td>${fmtPercentSigned(row.delta_pct)}</td>
          <td>${row.outcome_bad ? pill("逾期", "warn") : "—"}</td>
        </tr>`;
      })
      .join("");
    $("#pricing-adjust-recent").innerHTML = recent
      ? `<table><thead><tr><th>事件月</th><th>类型</th><th>原因</th><th>分档</th><th>调整</th><th>幅度</th><th>回溯</th></tr></thead><tbody>${recent}</tbody></table>`
      : "";
  }

  function renderPricing() {
    const data = state.pricing;
    const meta = state.meta;
    if (!data || !meta) return;
    const pricingMetrics = (meta.metrics || []).filter((metric) => metric.domain === "pricing");
    $("#pricing-hint").textContent = `观察月 ${data.period} · 窗口 ${data.window.start}~${data.window.end}`;
    const legend = $("#pricing-layer-legend");
    if (legend) {
      legend.innerHTML = (data.layers || [])
        .map(
          (layer) =>
            `<span class="pill info" title="指标层级">${escapeHtml(layer.code)} ${escapeHtml(layer.label)}</span>`,
        )
        .join("");
    }
    $("#pricing-kpis").innerHTML = pricingMetrics
      .map((metric) => {
        const isRate = metric.unit === "%";
        const points = (data.series || []).map((row) => ({ period: row.period, value: row[metric.code] }));
        const summary = isRate ? seriesLastTwo(points, "value") : seriesRelChange(points, "value");
        const value = data.metrics[metric.code];
        const layerBadge = metric.layer
          ? `${metric.layer}${metric.layer_label ? ` ${metric.layer_label}` : ""}`
          : "";
        return kpiCard(
          metric.name,
          pricingMetricFormat(metric, value),
          summary.change,
          isRate,
          metric.higher_is_worse,
          summary.period || "",
          layerBadge,
        );
      })
      .join("");
    const select = $("#pricing-trend-metric");
    if (!select.options.length) {
      pricingMetrics.forEach((metric) => {
        const option = document.createElement("option");
        option.value = metric.code;
        option.textContent = metric.name;
        select.appendChild(option);
      });
      if (pricingMetrics.some((metric) => metric.code === "avg_pricing_disbursed")) {
        select.value = "avg_pricing_disbursed";
      }
    }
    renderPricingTrend();
    renderPricingGrades();
    renderPricingMatrix();
    renderPricingAdjustments();
  }

  async function loadPricing() {
    const params = new URLSearchParams({
      as_of: state.asOf(),
      lookback: state.lookback(),
      adjustment_lookback: 6,
    });
    const filter = state.filter();
    if (filter) {
      params.set("dimension", filter.dimension);
      params.set("value", filter.value);
    }
    try {
      state.pricing = await api(`/api/pricing?${params.toString()}`);
      renderPricing();
    } catch (error) {
      toast(`定额定价加载失败：${error.message}`);
    }
  }

  /* ---------- bootstrap ---------- */

  state.asOf = () => $("#as-of").value || (state.meta ? state.meta.as_of : null);
  state.lookback = () => Number($("#lookback").value || 12);
  state.filter = () => {
    const dimension = $("#dimension").value;
    const value = $("#dimension-value").value;
    return dimension && value ? { dimension, value } : null;
  };

  function applyDimensionOptions() {
    const meta = state.meta;
    const select = $("#dimension-value");
    const dimension = $("#dimension").value;
    const values = (dimension && meta.dimension_values[dimension]) || [];
    select.innerHTML = "";
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = values.length ? "全部取值" : "无可用取值";
    select.appendChild(placeholder);
    values.forEach((value) => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value;
      select.appendChild(option);
    });
    select.disabled = !values.length;
  }

  function showBanner(meta) {
    const banner = $("#banner");
    const disclaimers = meta.disclaimers || {};
    const parts = [];
    if (disclaimers.simulation) parts.push(escapeHtml(disclaimers.simulation));
    if (disclaimers.ai) parts.push(escapeHtml(disclaimers.ai));
    if (!parts.length) {
      banner.hidden = true;
      return;
    }
    banner.innerHTML = parts.join("<br />");
    banner.hidden = false;
  }

  function setupControls(meta) {
    const asOf = $("#as-of");
    asOf.innerHTML = "";
    meta.periods.slice().reverse().forEach((period) => {
      const option = document.createElement("option");
      option.value = period;
      option.textContent = period;
      asOf.appendChild(option);
    });
    asOf.value = meta.as_of;

    const dimension = $("#dimension");
    dimension.innerHTML = '<option value="">全部维度</option>' + Object.entries(meta.dimension_labels)
      .map(([code, label]) => `<option value="${escapeHtml(code)}">${escapeHtml(label)}</option>`)
      .join("");
    applyDimensionOptions();

    $("#analysis-group").innerHTML = '<option value="">不拆分</option>' + Object.entries(meta.dimension_labels)
      .map(([code, label]) => `<option value="${escapeHtml(code)}">${escapeHtml(label)}</option>`)
      .join("");

    const structureDimensions = [
      "customer_type",
      "new_vs_existing",
      "tenor",
      "ticket_bucket",
      "pricing_bucket",
      "risk_grade",
      "channel",
    ];
    const structureOptions = structureDimensions
      .map((code) => `<option value="${escapeHtml(code)}">${escapeHtml(meta.dimension_labels[code] || code)}</option>`)
      .join("");
    ["#structure-dimension", "#structure-row", "#structure-col"].forEach((selector) => {
      $(selector).innerHTML = structureOptions;
    });
    $("#structure-dimension").value = "customer_type";
    $("#structure-row").value = "new_vs_existing";
    $("#structure-col").value = "tenor";


    const preferred = meta.metrics.find((metric) => metric.code === "order_pass_rate");
    state.metricCode = preferred ? preferred.code : (meta.metrics[0] || {}).code || null;
    renderMetricList();
    renderAnalysisMetrics();
    showBanner(meta);
  }

  function setTab(tab) {
    state.tab = tab;
    $$("#tabs button").forEach((button) => button.classList.toggle("active", button.dataset.tab === tab));
    $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === `tab-${tab}`));
  }


  async function refreshAll() {
    if (!state.meta) return;
    const button = $("#refresh");
    button.disabled = true;
    const params = new URLSearchParams({ as_of: state.asOf(), lookback: state.lookback() });
    const filter = state.filter();
    if (filter) {
      params.set("dimension", filter.dimension);
      params.set("value", filter.value);
    }
    try {
      const overview = await api(`/api/overview?${params.toString()}`);
      state.overview = overview;
      renderOverview();
      renderOverviewDetails();
      renderVariableHeatmap();
      renderModelMonitor();
      renderInversion();
      await loadStructure();
      await loadPricing();
      renderAlerts();
      if (state.metricCode) await loadMetricDetail(state.metricCode);
    } catch (error) {
      toast(`刷新失败：${error.message}`);
    } finally {
      button.disabled = false;
    }
  }

  function bindEvents() {
    $$("#tabs button").forEach((button) => {
      button.addEventListener("click", () => {
        setTab(button.dataset.tab);
        if (button.dataset.tab === "reports") loadReports();
        if (button.dataset.tab === "audit") loadAudit();
        if (button.dataset.tab === "pricing") loadPricing();
      });
    });
    $("#refresh").addEventListener("click", () => refreshAll());
    $("#as-of").addEventListener("change", () => refreshAll());
    $("#lookback").addEventListener("change", () => refreshAll());
    $("#dimension").addEventListener("change", () => {
      applyDimensionOptions();
      refreshAll();
    });
    $("#dimension-value").addEventListener("change", () => refreshAll());
    $("#trend-metric").addEventListener("change", renderTrendChart);
    $("#vintage-metric").addEventListener("change", renderVintage);
    $("#pricing-trend-metric").addEventListener("change", renderPricingTrend);
    $("#alert-severity").addEventListener("change", renderAlerts);
    $("#alert-kind").addEventListener("change", renderAlerts);
    $("#structure-dimension").addEventListener("change", loadStructure);
    $("#structure-row").addEventListener("change", loadStructure);
    $("#structure-col").addEventListener("change", loadStructure);
    $("#analysis-scenario").addEventListener("change", () => syncScenarioFields());
    $("#alert-list").addEventListener("click", (event) => {
      const button = event.target.closest("[data-drill]");
      if (!button) return;
      const alerts =
        (state.overview && state.overview.alerts && state.overview.alerts.alerts) || [];
      const alert = alerts.find((item) => item.code === button.dataset.drill);
      if (alert) startDrilldown(alert);
    });
    $("#analysis-form").addEventListener("submit", runAnalysis);
    $("#analysis-hitl").addEventListener("click", (event) => {
      const option = event.target.closest("[data-hitl-option]");
      if (option) {
        const input = $("#analysis-hitl textarea[data-hitl-input]");
        if (input) input.value = option.dataset.hitlOption;
        return;
      }
      const submit = event.target.closest("[data-hitl-submit]");
      if (submit) submitHitl(submit);
    });
    $("#knowledge-form").addEventListener("submit", searchKnowledge);
    $("#report-search-form").addEventListener("submit", searchReports);
    $("#chat-form").addEventListener("submit", (event) => {
      event.preventDefault();
      const input = $("#chat-input");
      const message = input.value.trim();
      if (!message) return;
      input.value = "";
      sendChat(message);
    });
    $("#chat-reset").addEventListener("click", resetChat);
    $("#chat-log").addEventListener("click", (event) => {
      const option = event.target.closest("[data-chat-answer]");
      if (!option) return;
      sendChat(option.dataset.chatAnswer);
    });
    $("#audit-refresh").addEventListener("click", () => loadAudit(true));
    $("#reports-refresh").addEventListener("click", () => loadReports(true));
  }

  /* ---------- conversational topic analysis ---------- */
  function appendChatMessage(role, text, status) {
    const log = $("#chat-log");
    const empty = log.querySelector(".empty");
    if (empty) empty.remove();
    const node = document.createElement("div");
    node.className = `chat-msg ${role}`;
    if (status) {
      const badge = document.createElement("span");
      badge.className = "chat-status";
      badge.textContent = `[${status}]`;
      node.appendChild(badge);
      node.appendChild(document.createElement("br"));
    }
    node.appendChild(document.createTextNode(text));
    log.appendChild(node);
    log.scrollTop = log.scrollHeight;
    return node;
  }

  function appendChatMarkdown(role, markdown, status) {
    const log = $("#chat-log");
    const empty = log.querySelector(".empty");
    if (empty) empty.remove();
    const node = document.createElement("div");
    node.className = `chat-msg ${role}`;
    if (status) {
      const badge = document.createElement("span");
      badge.className = "chat-status";
      badge.textContent = `[${status}]`;
      node.appendChild(badge);
    }
    const body = document.createElement("div");
    body.className = "md";
    body.innerHTML = renderMarkdown(markdown || "");
    node.appendChild(body);
    log.appendChild(node);
    log.scrollTop = log.scrollHeight;
    return node;
  }

  function appendChatOptions(pending) {
    const detail = (pending && pending.detail) || {};
    const candidates = detail.candidates;
    if (!Array.isArray(candidates) || !candidates.length) return;
    const log = $("#chat-log");
    const node = document.createElement("div");
    node.className = "chat-msg assistant chat-options";
    candidates.forEach((candidate) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "chip";
      button.dataset.chatAnswer = candidate.code;
      button.textContent = `${candidate.code}（${candidate.name}）`;
      node.appendChild(button);
    });
    log.appendChild(node);
    log.scrollTop = log.scrollHeight;
  }

  function appendChatGlossary(glossary) {
    if (!glossary) return;
    const log = $("#chat-log");
    const node = document.createElement("div");
    node.className = "chat-msg assistant";
    node.innerHTML = renderGlossaryCard(glossary);
    log.appendChild(node);
    log.scrollTop = log.scrollHeight;
  }

  const LLM_LABELS = {
    "doubao-1.5-pro": "豆包",
    "qwen-plus": "通义千问",
    "ollama": "本地 Ollama",
  };

  function renderLlmBadge(llm) {
    const badge = $("#chat-llm");
    if (!badge) return;
    const enabled = Boolean(llm && llm.enabled);
    badge.hidden = false;
    badge.classList.toggle("on", enabled);
    if (!enabled) {
      badge.textContent = "本地确定性引擎 · 未启用大模型";
      badge.title = "设置 ANALYST_LLM_PROVIDER 后可启用模型填槽与 AI 摘要";
      return;
    }
    const provider = LLM_LABELS[llm.provider] || llm.provider;
    badge.textContent = `AI 已启用 · ${provider}`;
    badge.title = `模型：${llm.model || provider} · 仅用于填槽与摘要，不执行策略`;
  }

  function renderChatReport(data) {
    const output = $("#analysis-output");
    const markdown = data.markdown || data.message || "";
    const historyNote = data.history
      ? `<div class="llm-note history-note">口径标识：${escapeHtml(data.history.label)}（${escapeHtml(data.history.as_of || "")}）${
          data.history.report_id ? ` · 归档报告 ${escapeHtml(data.history.report_id)}` : ""
        }</div>`
      : "";
    const toolNote = data.agent
      ? `<div class="llm-note tool-note">受控 Agent · 只读工具 ${escapeHtml(data.tool || data.agent.tool || "")} · ${Number(data.agent.step_count || 1)} 步</div>`
      : "";
    const aiNote = data.ai_summary
      ? '<div class="llm-note">AI 摘要由模型基于确定性指标生成，需人工复核</div>'
      : "";
    output.innerHTML =
      `${historyNote}${toolNote}${aiNote}<div class="md">${renderMarkdown(markdown)}</div>${renderKnowledgeBlock(data.knowledge)}`;
    const link = $("#analysis-download");
    if (data.report && data.report.id) {
      link.href = `/api/reports/${encodeURIComponent(data.report.id)}/download`;
      link.hidden = false;
    } else {
      link.hidden = true;
    }
    state.analysis = data;
    renderHitl(null);
  }

  function parseSseBlock(block) {
    let event = "message";
    let data = "";
    block.split(/\r?\n/).forEach((line) => {
      if (line.startsWith("event: ")) event = line.slice(7).trim();
      else if (line.startsWith("data: ")) data += line.slice(6);
    });
    let payload = {};
    if (data) {
      try { payload = JSON.parse(data); } catch { payload = { detail: data }; }
    }
    return { event, payload };
  }

  async function chatStream(message, onStep) {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ message, session_id: state.chatSession }),
    });
    if (!response.ok) {
      const text = await response.text();
      let detail = response.statusText;
      try { detail = JSON.parse(text).detail || detail; } catch { /* keep statusText */ }
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    if (!response.body || !response.body.getReader) {
      return api("/api/chat", {
        method: "POST",
        body: JSON.stringify({ message, session_id: state.chatSession }),
      });
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let done = null;
    const consume = (block) => {
      if (!block.trim()) return;
      const { event, payload } = parseSseBlock(block);
      if (event === "step") onStep(payload);
      else if (event === "done") done = payload;
      else if (event === "error") throw new Error(payload.detail || "对话处理失败");
    };
    while (true) {
      const { value, done: finished } = await reader.read();
      if (finished) break;
      buffer += decoder.decode(value, { stream: true });
      let index;
      while ((index = buffer.indexOf("\n\n")) !== -1) {
        consume(buffer.slice(0, index));
        buffer = buffer.slice(index + 2);
      }
    }
    if (buffer.trim()) consume(buffer);
    if (!done) throw new Error("对话流提前结束，未收到最终结果");
    return done;
  }

  async function sendChat(message) {
    appendChatMessage("user", message);
    const pending = appendChatMessage("assistant", "分析中…");
    const steps = [];
    const onStep = (step) => {
      if (!step || !step.label) return;
      steps.push(step.label);
      const visible = steps.slice(-3).join(" → ");
      pending.textContent = `分析中…（${steps.length} 步）${visible}`;
    };
    try {
      const data = await chatStream(message, onStep);
      pending.remove();
      if (data.session_id) state.chatSession = data.session_id;
      if (data.status === "completed") {
        renderChatReport(data);
        const full = data.message || "";
        const report = data.markdown || "";
        const echo = report && full.endsWith(report)
          ? full.slice(0, full.length - report.length).trim()
          : "";
        const historyLine = data.history
          ? `**口径** · ${data.history.label}（${data.history.as_of || ""}）${
              data.history.mode === "archived"
                ? "：直接返回该期间归档报告原文。"
                : "：未找到归档报告，已按当前口径重算，本次重算不归档。"
            }`
          : "";
        const summary = data.agent
          ? `**工具完成** · 只读工具 \`${data.tool || data.agent.tool}\` 由确定性引擎执行（${Number(data.agent.step_count || 1)} 步），结果已渲染到右侧「分析结果」。`
          : data.report && data.report.id
            ? `**分析完成** · 报告已渲染到右侧「分析结果」，并归档为 \`${data.report.id}\`。`
            : "**分析完成** · 报告已渲染到右侧「分析结果」。";
        const aiNote = data.ai_summary
          ? "**AI 摘要** · 模型已基于确定性指标补充解读，内容需人工复核。"
          : "";
        const labels = [data.slot_source === "llm" ? "LLM 填槽" : null];
        if (data.history) labels.push(data.history.label);
        if (data.tool) labels.push(`工具 ${data.tool}`);
        const status = ["completed", ...labels.filter(Boolean)].join(" · ");
        appendChatMarkdown(
          "assistant",
          [echo, historyLine, summary, aiNote].filter(Boolean).join("\n\n"),
          status,
        );
        if (data.agent) {
          toast(`工具 ${data.tool || data.agent.tool} 执行完成`);
        } else if (data.report) {
          toast(`分析完成，已归档报告 ${data.report.id}`);
          if (!data.history || data.history.mode !== "archived") loadReports(true);
        } else {
          toast("分析完成");
        }
      } else {
        const status = data.slot_source === "llm" ? `${data.status} · LLM 填槽` : data.status;
        appendChatMarkdown("assistant", data.message || "（无输出）", status);
        appendChatGlossary(data.glossary);
        appendChatOptions(data.pending);
      }
    } catch (error) {
      pending.remove();
      appendChatMessage("assistant", `请求失败：${error.message}`, "error");
    }
  }

  function resetChat() {
    state.chatSession = `chat-${Date.now()}`;
    $("#chat-log").innerHTML = `<div class="empty">已开启新会话，可重新描述专题分析需求。</div>`;
  }

  async function init() {
    state.chatSession = `chat-${Date.now()}`;
    bindEvents();
    try {
      const meta = await api("/api/meta");
      state.meta = meta;
      renderLlmBadge(meta.llm);
      setupControls(meta);
      await refreshAll();
    } catch (error) {
      toast(`初始化失败：${error.message}`);
      $("#kpi-grid").innerHTML = `<div class="empty">无法连接服务：${escapeHtml(error.message)}</div>`;
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();

