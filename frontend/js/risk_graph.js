/* 围标团伙关系图谱：纯 SVG 环形布局与圆角徽章节点渲染，无外部依赖。
   通过 window.BidUI 读取工具函数，并暴露渲染/绑定入口供 app.js 调用。 */
(function () {
  "use strict";

  const { esc, num, RISK, riskPill, fmtPercent } = window.BidUI;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const GRAPH_RISK_RANK = { high: 3, medium: 2, low: 1, none: 0 };

  function graphRiskRank(value) {
    return GRAPH_RISK_RANK[value] ?? 0;
  }

  function graphEdgeDimensions(edge) {
    const counts = edge.evidence_counts || {};
    const parts = [];
    if (num(counts.text)) parts.push("文本");
    if (num(counts.personnel)) parts.push("人员");
    if (num(counts.price)) parts.push("价格");
    if (num(counts.file) || num(counts.metadata)) parts.push("取证");
    return parts;
  }

  function graphEdgeLabel(edge) {
    const dims = graphEdgeDimensions(edge);
    const hasSimilarity = num(edge.weighted_similarity) > 0;
    const similarity = fmtPercent(edge.weighted_similarity);
    if (hasSimilarity) return dims.length ? `${similarity} · ${dims.join("·")}` : similarity;
    return dims.length ? dims.join(" · ") : similarity;
  }

  /* 清洗企业名称用于图谱节点展示：去掉重复的【标签】前缀，保留最有辨识度的核心简称 */
  function shortCompanyName(rawName, maxChars = 9) {
    const text = String(rawName || "").trim();
    const cleaned = text.replace(/^【[^】]{1,10}】\s*/, "") || text;
    if (cleaned.length <= maxChars) return cleaned;
    return `${cleaned.slice(0, maxChars - 1)}…`;
  }

  function graphLayout(graph) {
    const width = 860;
    const height = 470;
    const cx = width / 2;
    const cy = height / 2 + 12;
    const clusterIndex = new Map();
    (graph.clusters || []).forEach((cluster, index) => clusterIndex.set(cluster.cluster_id, index));
    // 同一团伙的企业排在相邻位置，让团伙外圈能圈住连续弧段
    const nodes = [...(graph.nodes || [])].sort((left, right) => {
      const leftIndex = left.cluster_id && clusterIndex.has(left.cluster_id) ? clusterIndex.get(left.cluster_id) : 9999;
      const rightIndex = right.cluster_id && clusterIndex.has(right.cluster_id) ? clusterIndex.get(right.cluster_id) : 9999;
      if (leftIndex !== rightIndex) return leftIndex - rightIndex;
      return graphRiskRank(right.max_risk) - graphRiskRank(left.max_risk);
    });
    const rx = nodes.length <= 1 ? 0 : Math.max(155, Math.min(280, nodes.length * 46));
    const ry = nodes.length <= 1 ? 0 : Math.max(118, Math.min(156, nodes.length * 32));
    const positions = new Map();
    nodes.forEach((node, index) => {
      const angle = -Math.PI / 2 + (index * 2 * Math.PI) / Math.max(nodes.length, 1);
      positions.set(node.company_id, {
        node,
        x: cx + Math.cos(angle) * rx,
        y: cy + Math.sin(angle) * ry,
      });
    });
    return { width, height, cx, cy, nodes, positions };
  }

  function graphSvg(graph) {
    const layout = graphLayout(graph);
    const { width, height, nodes, positions } = layout;
    if (!nodes.length) return `<div class="empty">本次分析暂无参与企业</div>`;

    const nodeW = 148;
    const nodeH = 48;

    const halos = (graph.clusters || []).map((cluster) => {
      const points = (cluster.company_ids || []).map((id) => positions.get(id)).filter(Boolean);
      if (points.length < 2) return "";
      const minX = Math.min(...points.map((p) => p.x)) - nodeW / 2 - 22;
      const maxX = Math.max(...points.map((p) => p.x)) + nodeW / 2 + 22;
      const minY = Math.min(...points.map((p) => p.y)) - nodeH / 2 - 26;
      const maxY = Math.max(...points.map((p) => p.y)) + nodeH / 2 + 22;
      const rx = Math.max(24, Math.min(48, (maxY - minY) * 0.2));
      const labelY = Math.max(18, minY - 8);
      const dims = [...new Set(cluster.dimensions || [])].join("、") || "组合异常";
      return `<g class="rg-cluster" data-cluster-id="${esc(cluster.cluster_id)}">
      <rect x="${minX.toFixed(1)}" y="${minY.toFixed(1)}" width="${(maxX - minX).toFixed(1)}" height="${(maxY - minY).toFixed(1)}" rx="${rx.toFixed(1)}" class="rg-cluster-halo rg-risk-${esc(cluster.risk_level || "none")}"></rect>
      <text x="${((minX + maxX) / 2).toFixed(1)}" y="${labelY.toFixed(1)}" class="rg-cluster-name">${esc(cluster.name)} · ${esc(dims)}</text>
    </g>`;
    }).join("");

    const edges = (graph.edges || []).map((edge) => {
      const source = positions.get(edge.source);
      const target = positions.get(edge.target);
      if (!source || !target) return "";
      const rank = graphRiskRank(edge.overall_risk);
      const mx = (source.x + target.x) / 2;
      const my = (source.y + target.y) / 2;
      const dx = target.x - source.x;
      const dy = target.y - source.y;
      const length = Math.hypot(dx, dy) || 1;
      const labelX = mx + (-dy / length) * 14;
      const labelY = my + (dx / length) * 14;
      const title = [
        `${edge.company_a} ↔ ${edge.company_b}（${RISK[edge.overall_risk] || "无"}风险）`,
        `加权相似度 ${fmtPercent(edge.weighted_similarity)}`,
        edge.summary || "",
      ].filter(Boolean).join("\n");
      return `<g class="rg-edge rg-risk-${esc(edge.overall_risk || "none")}"
        data-pair-id="${esc(edge.pair_id)}" data-risk="${esc(edge.overall_risk || "none")}"
        data-source="${esc(edge.source)}" data-target="${esc(edge.target)}"
        role="button" tabindex="0"
        aria-label="${esc(`${edge.company_a} 与 ${edge.company_b}：${RISK[edge.overall_risk] || "无"}风险，${edge.summary || ""}`)}">
      <title>${esc(title)}</title>
      <line x1="${source.x.toFixed(1)}" y1="${source.y.toFixed(1)}" x2="${target.x.toFixed(1)}" y2="${target.y.toFixed(1)}" class="rg-edge-line"></line>
      <line x1="${source.x.toFixed(1)}" y1="${source.y.toFixed(1)}" x2="${target.x.toFixed(1)}" y2="${target.y.toFixed(1)}" class="rg-edge-hit"></line>
      ${rank >= 2 ? `<text x="${labelX.toFixed(1)}" y="${labelY.toFixed(1)}" class="rg-edge-label">${esc(graphEdgeLabel(edge))}</text>` : ""}
    </g>`;
    }).join("");

    const nodeMarks = nodes.map((node) => {
      const point = positions.get(node.company_id);
      const name = String(node.name || node.company_id);
      const shortName = shortCompanyName(name, 9);
      const left = point.x - nodeW / 2;
      const top = point.y - nodeH / 2;
      const risk = node.max_risk || "none";
      return `<g class="rg-node${node.cluster_id ? " rg-node-clustered" : ""}"
        data-company-id="${esc(node.company_id)}" data-risk="${esc(risk)}" tabindex="0" role="button"
        aria-label="${esc(`${name}，${RISK[risk] || "无"}风险，${num(node.evidence_count)} 条关联证据`)}">
      <title>${esc(`${name}｜${RISK[risk] || "无"}风险｜${node.evidence_count} 条关联证据`)}</title>
      <rect x="${left.toFixed(1)}" y="${top.toFixed(1)}" width="${nodeW}" height="${nodeH}" rx="10" class="rg-node-card rg-risk-${esc(risk)}"></rect>
      <circle cx="${(left + 14).toFixed(1)}" cy="${(top + 17).toFixed(1)}" r="4" class="rg-node-pip rg-risk-${esc(risk)}"></circle>
      <text x="${(left + 24).toFixed(1)}" y="${(top + 21).toFixed(1)}" class="rg-node-label">${esc(shortName)}</text>
      <text x="${(left + 24).toFixed(1)}" y="${(top + 37).toFixed(1)}" class="rg-node-meta">${RISK[risk] || "无"}风险 · ${num(node.evidence_count)} 条证据</text>
    </g>`;
    }).join("");

    return `<svg class="rg-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="围标团伙关系图谱">
    <g class="rg-halos">${halos}</g>
    <g class="rg-edges">${edges}</g>
    <g class="rg-nodes">${nodeMarks}</g>
  </svg>`;
  }

  function graphDetailHtml(edge, project) {
    if (!edge) {
      return `<div class="small muted">点击或悬停图谱中的连线，查看该企业组合的异常摘要并进入三栏复核。</div>`;
    }
    const dims = graphEdgeDimensions(edge);
    const counts = edge.evidence_counts || {};
    const countText = ["text", "personnel", "price", "file", "metadata"]
      .filter((key) => num(counts[key]))
      .map((key) => `${({ text: "文本", personnel: "人员", price: "价格", file: "文件指纹", metadata: "元数据" })[key]} ${num(counts[key])}`)
      .join(" · ");
    return `<div class="rg-detail-head">
      <strong>${esc(edge.company_a)} ↔ ${esc(edge.company_b)}</strong>
      ${riskPill(edge.overall_risk)}
    </div>
    <div class="small muted" style="margin-top:6px">
      加权相似度 ${fmtPercent(edge.weighted_similarity)} · 最高 ${fmtPercent(edge.max_similarity)} · 匹配字符 ${num(edge.matched_chars)}
    </div>
    <div class="rg-detail-summary">${esc(edge.summary || "存在待复核的异常线索")}</div>
    <div class="row small" style="gap:6px;flex-wrap:wrap;margin-top:8px">
      <span class="meta-chip">命中维度：${esc(dims.join("、") || "—")}</span>
      ${countText ? `<span class="meta-chip">证据：${esc(countText)}</span>` : ""}
    </div>
    ${project ? `<a class="btn small primary" style="margin-top:12px" href="#/projects/${project.id}?tab=analysis&pair=${esc(edge.pair_id)}">进入三栏复核 →</a>` : ""}`;
  }

  function graphNodeDetailHtml(node, relatedEdges = [], project = null) {
    const links = relatedEdges.slice(0, 4).map((edge) => {
      const peer = edge.source === node.company_id ? edge.company_b : edge.company_a;
      return `<a class="rg-peer-link" href="#/projects/${project.id}?tab=analysis&pair=${esc(edge.pair_id)}">
        <span>↔ ${esc(peer)}</span>${riskPill(edge.overall_risk)}
      </a>`;
    }).join("");
    return `<div class="rg-detail-head"><strong>${esc(node.name)}</strong>${riskPill(node.max_risk)}</div>
    <div class="small muted" style="margin-top:6px">${num(node.evidence_count)} 条关联证据${node.cluster_id ? " · 已归入疑似围标团伙" : ""}</div>
    ${links ? `<div class="rg-peer-list">${links}</div>` : `<div class="rg-detail-summary">该企业暂无关联异常连线。</div>`}`;
  }

  function riskGraphCard(project, graph) {
    if (!graph || !(graph.nodes || []).length) {
      return `<div class="card" id="risk-graph-card" style="margin-top:16px">
      <h2>围标团伙关系图谱</h2>
      <div class="empty">本次分析暂无可用于关系图谱的企业组合。</div>
    </div>`;
    }
    const nodes = graph.nodes || [];
    const edges = graph.edges || [];
    const clusters = graph.clusters || [];
    const clusterList = clusters.length ? `
    <div class="rg-cluster-list${clusters.length === 1 ? " rg-cluster-list--single" : ""}">
      <h3 style="margin:18px 0 8px">疑似围标团伙</h3>
      ${clusters.map((cluster) => {
        const uniqueReasons = [...new Set((cluster.core_reasons || []).map((r) => String(r || "").trim()).filter(Boolean))];
        const uniqueDims = [...new Set(cluster.dimensions || [])];
        return `
        <div class="rg-cluster-item rg-risk-${esc(cluster.risk_level || "medium")}">
          <div class="row" style="flex-wrap:wrap">
            <strong>${esc(cluster.name)}</strong>
            ${riskPill(cluster.risk_level)}
            <span class="spacer"></span>
            <span class="small muted">${num(cluster.pair_count)} 组组合 · ${num(cluster.evidence_count)} 条证据</span>
          </div>
          <div class="small" style="margin-top:6px">成员企业：${esc((cluster.companies || []).join("、"))}</div>
          <div class="small muted" style="margin-top:3px">涉及维度：${esc(uniqueDims.join("、") || "—")}</div>
          <div class="small muted" style="margin-top:3px">核心原因：${esc(uniqueReasons.slice(0, 3).join("；") || "—")}</div>
        </div>`;
      }).join("")}
    </div>` : "";
    return `<div class="card" id="risk-graph-card" style="margin-top:16px">
    <div class="rg-head">
      <div>
        <h2 style="margin:0">围标团伙关系图谱</h2>
        <div class="small muted" style="margin-top:4px">卡片为参与企业，连线为异常组合，虚线框表示疑似围标团伙。点击连线直接进入三栏复核。</div>
      </div>
      <div class="rg-legend" aria-hidden="true">
        ${["high", "medium", "low"].map((level) => `<span class="rg-legend-item"><i class="rg-legend-dot rg-risk-${level}"></i>${RISK[level]}风险</span>`).join("")}
      </div>
    </div>
    <div class="rg-filter">
      <button type="button" class="btn small active" data-rg-filter="all" aria-pressed="true">全部连线</button>
      <button type="button" class="btn small" data-rg-filter="significant" aria-pressed="false">仅中高风险</button>
      <span class="spacer"></span>
      <span class="small muted">${num(nodes.length)} 家企业 · ${num(edges.length)} 条异常连线 · ${num(clusters.length)} 个疑似团伙</span>
    </div>
    <div class="rg-board">
      <div class="rg-canvas">${graphSvg(graph)}</div>
      <aside class="rg-side">
        <h3 style="margin:0 0 8px">组合详情</h3>
        <div id="rg-detail" class="rg-detail">${graphDetailHtml(null, project)}</div>
      </aside>
    </div>
    ${clusterList}
  </div>`;
  }

  function bindRiskGraph(container, project, graph) {
    const card = $("#risk-graph-card", container);
    if (!card || !graph) return;
    const edgeList = graph.edges || [];
    const edgeByPair = new Map(edgeList.map((edge) => [edge.pair_id, edge]));
    const nodeByCompany = new Map((graph.nodes || []).map((node) => [node.company_id, node]));
    const detail = $("#rg-detail", card);
    const edgeMarks = $$(".rg-edge", card);
    const nodeMarks = $$(".rg-node", card);

    const showEdge = (mark) => {
      const edge = edgeByPair.get(mark.dataset.pairId);
      if (!edge || !detail) return;
      detail.innerHTML = graphDetailHtml(edge, project);
      edgeMarks.forEach((item) => item.classList.toggle("is-active", item === mark));
      nodeMarks.forEach((item) => {
        const linked = item.dataset.companyId === edge.source || item.dataset.companyId === edge.target;
        item.classList.toggle("is-active", linked);
      });
    };

    const showNode = (mark) => {
      const node = nodeByCompany.get(mark.dataset.companyId);
      if (!node || !detail) return;
      const related = edgeList
        .filter((e) => e.source === node.company_id || e.target === node.company_id)
        .sort((a, b) => graphRiskRank(b.overall_risk) - graphRiskRank(a.overall_risk));
      detail.innerHTML = graphNodeDetailHtml(node, related, project);
      nodeMarks.forEach((item) => item.classList.toggle("is-active", item === mark));
      edgeMarks.forEach((item) => {
        const linked = item.dataset.source === node.company_id || item.dataset.target === node.company_id;
        item.classList.toggle("is-active", linked);
      });
    };

    edgeMarks.forEach((mark) => {
      mark.addEventListener("mouseenter", () => showEdge(mark));
      mark.addEventListener("focus", () => showEdge(mark));
      mark.addEventListener("click", () => {
        location.hash = `#/projects/${project.id}?tab=analysis&pair=${encodeURIComponent(mark.dataset.pairId)}`;
      });
      mark.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          location.hash = `#/projects/${project.id}?tab=analysis&pair=${encodeURIComponent(mark.dataset.pairId)}`;
        }
      });
    });

    nodeMarks.forEach((mark) => {
      mark.addEventListener("mouseenter", () => showNode(mark));
      mark.addEventListener("focus", () => showNode(mark));
      mark.addEventListener("click", () => showNode(mark));
    });

    // 默认选中风险最高的一条组合连线，让右侧面板打开即展示核心摘要
    if (edgeMarks.length) {
      const topMark = [...edgeMarks].sort((a, b) => {
        const ea = edgeByPair.get(a.dataset.pairId);
        const eb = edgeByPair.get(b.dataset.pairId);
        const rankDiff = graphRiskRank(eb?.overall_risk) - graphRiskRank(ea?.overall_risk);
        if (rankDiff !== 0) return rankDiff;
        return num(eb?.weighted_similarity) - num(ea?.weighted_similarity);
      })[0];
      if (topMark) showEdge(topMark);
    }

    const filterButtons = $$("[data-rg-filter]", card);
    filterButtons.forEach((button) => button.addEventListener("click", () => {
      const mode = button.dataset.rgFilter;
      filterButtons.forEach((item) => {
        const active = item === button;
        item.classList.toggle("active", active);
        item.setAttribute("aria-pressed", String(active));
      });
      const significantOnly = mode === "significant";
      const connected = new Set();
      edgeMarks.forEach((mark) => {
        const hidden = significantOnly && graphRiskRank(mark.dataset.risk) < 2;
        mark.classList.toggle("rg-hidden", hidden);
        if (!hidden) {
          connected.add(mark.dataset.source);
          connected.add(mark.dataset.target);
        }
      });
      nodeMarks.forEach((mark) => {
        mark.classList.toggle("rg-dimmed", significantOnly && !connected.has(mark.dataset.companyId));
      });
    }));
  }

  window.BidUI = Object.assign(window.BidUI || {}, {
    GRAPH_RISK_RANK, graphRiskRank, graphEdgeDimensions, graphEdgeLabel,
    graphLayout, graphSvg, graphDetailHtml, graphNodeDetailHtml,
    riskGraphCard, bindRiskGraph,
  });
})();
