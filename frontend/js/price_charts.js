/* 价格比对图表：纯原生 SVG（无第三方库、无 CDN、无内联事件处理器）。
   当前仅包含报价尾数分布图：按末 3 位 / 末 2 位切换，柱体按频次降序排列，
   特殊尾数红色、集中尾数橙色、常见取整尾数灰色、其余蓝色，悬浮与图例
   均展示对应企业名称。 */
(function () {
  "use strict";

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  function tailKind(entry) {
    if (entry.is_special) return "special";
    if (entry.is_concentrated) return "concentrated";
    if (entry.is_common) return "common";
    return "normal";
  }

  function tailColor(entry) {
    const kind = tailKind(entry);
    if (kind === "special") return "#dc2626";
    if (kind === "concentrated") return "#d97706";
    if (kind === "common") return "#94a3b8";
    return "#2563eb";
  }

  function tailChartSvg(entries) {
    if (!entries || !entries.length) {
      return `<div class="empty">暂无有效报价尾数数据</div>`;
    }
    const width = Math.max(620, entries.length * 46 + 92);
    const height = 260;
    const pad = { top: 30, right: 18, bottom: 48, left: 46 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;
    const maxCount = Math.max(...entries.map((entry) => Number(entry.count) || 0), 1);
    const step = plotW / Math.max(entries.length, 1);
    const barW = Math.max(14, Math.min(32, step * 0.62));
    const ticks = 4;
    let grid = "";
    for (let index = 0; index <= ticks; index += 1) {
      const value = Math.round((maxCount * index) / ticks);
      const y = pad.top + plotH - (plotH * index) / ticks;
      grid += `<line x1="${pad.left}" y1="${y.toFixed(1)}" x2="${width - pad.right}" y2="${y.toFixed(1)}" stroke="#e2e8f0" stroke-width="1" />`;
      grid += `<text x="${pad.left - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" class="tail-axis-label">${value}</text>`;
    }
    const bars = entries.map((entry, index) => {
      const count = Number(entry.count) || 0;
      const barH = Math.max(2, (count / maxCount) * plotH);
      const x = pad.left + step * index + (step - barW) / 2;
      const y = pad.top + plotH - barH;
      const ratio = entry.ratio != null
        ? `${(Number(entry.ratio) * 100).toFixed(1)}%`
        : "";
      const companies = (entry.companies || []).join("、");
      const title = `末位 ${entry.tail} · ${count} 家${ratio ? `（${ratio}）` : ""}${companies ? `\n企业：${companies}` : ""}`;
      const color = tailColor(entry);
      return `<g class="tail-bar-group">
        <title>${esc(title)}</title>
        <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="4" fill="${color}" />
        <text x="${(x + barW / 2).toFixed(1)}" y="${(y - 7).toFixed(1)}" text-anchor="middle" class="tail-bar-count">${count}</text>
        <text x="${(x + barW / 2).toFixed(1)}" y="${(height - pad.bottom + 18).toFixed(1)}" text-anchor="middle" class="tail-bar-tail">${esc(entry.tail)}</text>
      </g>`;
    }).join("");
    return `<svg class="tail-svg" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img" aria-label="报价尾数分布柱状图">${grid}${bars}</svg>`;
  }

  const LEGEND = [
    ["special", "特殊尾数", "#dc2626"],
    ["concentrated", "集中尾数", "#d97706"],
    ["common", "常见尾数", "#94a3b8"],
    ["normal", "普通尾数", "#2563eb"],
  ];

  function tailDetails(entries) {
    if (!entries || !entries.length) return "";
    const rows = entries.map((entry) => {
      const kind = tailKind(entry);
      const kindLabel = { special: "特殊尾数", concentrated: "集中尾数", common: "常见尾数", normal: "普通尾数" }[kind];
      const companies = (entry.companies || []).join("、");
      const ratio = entry.ratio != null ? `${(Number(entry.ratio) * 100).toFixed(1)}%` : "—";
      return `<div class="tail-detail-row">
        <span class="tail-chip tail-chip--${kind}">${esc(entry.tail)}</span>
        <span class="tail-detail-main">
          <strong>${numText(entry.count)} 家</strong>
          <span class="small muted"> · 占比 ${ratio} · ${kindLabel}</span>
          <span class="tail-detail-companies">${esc(companies || "—")}</span>
        </span>
      </div>`;
    }).join("");
    return `<div class="tail-details">${rows}</div>`;
  }

  function numText(value) {
    const number = Number(value);
    return Number.isFinite(number) ? String(number) : "0";
  }

  function renderTailDistribution(container, distribution) {
    if (!container) return;
    const data = distribution || {};
    let active = "tail3";
    const draw = () => {
      const entries = data[active] || [];
      const legend = LEGEND.map(([kind, label, color]) =>
        `<span class="tail-legend-item"><i class="tail-legend-dot" style="background:${color}"></i>${label}</span>`
      ).join("");
      container.innerHTML = `
        <div class="tail-toolbar">
          <div class="tail-toggle" role="group" aria-label="尾数位数切换">
            <button type="button" class="btn small${active === "tail3" ? " primary" : ""}" data-tail-key="tail3" aria-pressed="${active === "tail3"}">末 3 位</button>
            <button type="button" class="btn small${active === "tail2" ? " primary" : ""}" data-tail-key="tail2" aria-pressed="${active === "tail2"}">末 2 位</button>
          </div>
          <div class="tail-legend">${legend}</div>
        </div>
        <div class="tail-chart-scroll">${tailChartSvg(entries)}</div>
        ${tailDetails(entries)}`;
      container.querySelectorAll("[data-tail-key]").forEach((button) => {
        button.addEventListener("click", () => {
          active = button.dataset.tailKey === "tail2" ? "tail2" : "tail3";
          draw();
        });
      });
    };
    draw();
  }

  window.BidUI = Object.assign(window.BidUI || {}, {
    priceCharts: {
      renderTailDistribution,
      tailChartSvg,
    },
  });
})();
