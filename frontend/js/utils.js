/* 纯工具函数与文案映射：无构建步骤，挂载到 window.BidUI。
   必须在 app.js 之前加载；不依赖任何 DOM 或应用状态。 */
(function () {
  "use strict";

  /* 项目状态文案：优先使用服务端下发的 status_label，这里仅作兜底 */
  const PROJECT_STATUS = { pending: "准备中", ready: "待分析", analyzing: "分析中", analyzed: "分析完成", analyzed_partial: "分析完成（部分维度未覆盖）", archived: "已归档" };
  const LOGICAL_STATUS = { not_generated: "未生成", generated: "已生成", outdated: "待更新" };
  const COMPANY_STATUS = { incomplete: "待完善", pending_parse: "待解析", parsing: "解析中", pending_confirm: "待确认", analyzable: "可分析", abnormal: "资料异常" };
  const FILE_STATUS = { uploading: "上传中", pending: "待解析", parsing: "解析中", success: "解析成功", partial: "部分成功", failed: "解析失败", superseded: "已失效" };
  const TASK_STATUS = { queued: "排队中", running: "执行中", partial: "部分完成", completed: "已完成", failed: "执行失败", cancelled: "已取消" };
  const RISK = { high: "高", medium: "中", low: "低", none: "无" };
  const REVIEW = { pending: "待审核", confirmed: "确认异常线索", excluded: "正常/排除", undecided: "暂不判断" };
  const TYPE = {
    text: "文本相似",
    personnel: "人员重复",
    price: "价格异常",
    file: "文件指纹",
    metadata: "文档元数据",
  };
  const DIM = { text: "文本相似分析", personnel: "人员重复分析", price: "价格异常分析" };
  const SUBTYPE = {
    text_similarity: "文本相似",
    semantic_similarity: "语义相似（Embedding）",
    exact_name: "完全同名",
    similar_name: "疑似相似姓名",
    high_concentration: "报价高度集中",
    close_deviation: "偏差过小",
    arithmetic_sequence: "等差分布",
    special_tail: "特殊尾数",
    tail_concentration: "尾数集中",
    identical_file: "同一份文件",
    shared_metadata: "元数据同源",
    shared_image: "相同图片",
    shared_rsid: "修订标识同源",
    shared_contact: "共用联系方式",
    unusual_duration_match: "非常规工期一致",
    role_roster_match: "项目班子一致",
    line_item_duplicate: "逐项单价雷同",
    line_item_proportional: "清单等比例系数浮动",
    total_sum_mismatch: "分项合价与总价不一致（质量提示）",
    structure_similarity: "文档结构相似",
    shared_anomaly: "同一处非规范写法",
    amount_case_mismatch: "大小写金额不一致",
    quote_needs_confirmation: "自动识别金额待确认",
  };

  /* 系统级模块用到的标签 */
  const USER_ROLE = { admin: "管理员", user: "用户" };
  const RULE_DIM = { text: "文本相似", personnel: "人员重复", price: "价格异常" };

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = (value, fallback = 0) => (value === null || value === undefined ? fallback : value);
  const icon = (name, cls = "") => `<svg class="icon ${cls}" aria-hidden="true" focusable="false"><use href="#i-${esc(name)}"></use></svg>`;
  const subtypeLabel = (value) => SUBTYPE[value] || value;
  const projectStatusLabel = (project) => project?.status_label || PROJECT_STATUS[project?.status] || project?.status || "—";

  function fmtDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    return date.toLocaleString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  }
  function fmtSize(bytes) {
    if (!bytes) return "0 B";
    if (bytes >= 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + " MB";
    if (bytes >= 1024) return (bytes / 1024).toFixed(1) + " KB";
    return bytes + " B";
  }
  /* 比例 → 百分比文案，统一保留一位小数 */
  const fmtPercent = (value, digits = 1) => `${(num(value) * 100).toFixed(digits)}%`;
  const riskLabel = (value) => RISK[value] || "无";
  const reviewLabel = (value) => REVIEW[value] || value;

  function pill(value, label) {
    const cls = value || "none";
    return `<span class="pill ${esc(cls)}">${esc(label || value || "—")}</span>`;
  }
  function riskPill(value) {
    return `<span class="pill ${esc(value || "none")}">${RISK[value] || "无"}</span>`;
  }

  window.BidUI = Object.assign(window.BidUI || {}, {
    PROJECT_STATUS, LOGICAL_STATUS, COMPANY_STATUS, FILE_STATUS, TASK_STATUS,
    RISK, REVIEW, TYPE, DIM, SUBTYPE, USER_ROLE, RULE_DIM,
    esc, num, icon, subtypeLabel, projectStatusLabel,
    fmtDate, fmtSize, fmtPercent, riskLabel, reviewLabel, pill, riskPill,
  });
})();
