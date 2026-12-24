/* 投标文件智能比对与风险分析系统 —— 轻量管理台（无构建步骤） */
const API = "/api/v1";

const state = {
  authenticated: false,
  user: null,
  // 行内 OA 登录是否启用（来自 GET /auth/config，失败时静默降级为 false）
  oaAuthEnabled: false,
  lastProjectId: localStorage.getItem("bid_last_project") || "",
  // 当前项目的权限级别（viewer / reviewer / manager），由项目页加载时写入
  projectRole: null,
};

async function loadAuthConfig() {
  try {
    const config = await api("/auth/config", { allow401: true });
    state.oaAuthEnabled = Boolean(config && config.oa_auth_enabled);
  } catch (_) {
    state.oaAuthEnabled = false;
  }
  const hint = $("#login-oa-hint");
  if (hint) hint.hidden = !state.oaAuthEnabled;
}
/* 清理历史版本留在 localStorage 中的明文令牌，统一使用 HttpOnly Cookie 认证 */
try { localStorage.removeItem("bid_token"); } catch (_) { /* ignore */ }

/* 会话活跃续期与空闲超时自动登出（纯内网安全基线） */
const SESSION_IDLE_MS = 30 * 60 * 1000;
const SESSION_REFRESH_INTERVAL_MS = 10 * 60 * 1000;
let sessionLastActivity = Date.now();
let sessionLastRefresh = 0;
let sessionGuardTimer = null;

function markSessionActivity() {
  sessionLastActivity = Date.now();
}

function startSessionGuard() {
  stopSessionGuard();
  sessionLastActivity = Date.now();
  sessionLastRefresh = Date.now();
  ["click", "keydown", "mousemove", "scroll"].forEach((evt) => {
    window.addEventListener(evt, markSessionActivity, { passive: true });
  });
  sessionGuardTimer = window.setInterval(async () => {
    if (!state.authenticated) return;
    const now = Date.now();
    if (now - sessionLastActivity >= SESSION_IDLE_MS) {
      toast("长时间未操作，已自动退出登录", "error");
      logout();
      return;
    }
    if (now - sessionLastRefresh >= SESSION_REFRESH_INTERVAL_MS) {
      sessionLastRefresh = now;
      try {
        const refreshed = await api("/auth/refresh", { method: "POST", allow401: true });
        if (refreshed?.user) state.user = refreshed.user;
      } catch (_) { /* 续期失败由下次正常请求 401 处理 */ }
    }
  }, 60 * 1000);
}

function stopSessionGuard() {
  if (sessionGuardTimer) {
    clearInterval(sessionGuardTimer);
    sessionGuardTimer = null;
  }
  ["click", "keydown", "mousemove", "scroll"].forEach((evt) => {
    window.removeEventListener(evt, markSessionActivity);
  });
}

/* 纯工具函数与文案映射由 /js/utils.js 提供（无构建步骤，命名空间 window.BidUI） */
const {
  PROJECT_STATUS, LOGICAL_STATUS, COMPANY_STATUS, FILE_STATUS, TASK_STATUS,
  RISK, REVIEW, TYPE, DIM, SUBTYPE, USER_ROLE, RULE_DIM,
  esc, num, icon, fmtDate, fmtSize, projectStatusLabel, subtypeLabel, pill, riskPill,
  riskGraphCard, bindRiskGraph,
  UPLOAD_ACCEPT, UPLOAD_UNSUPPORTED_HINT, MB,
  loadUploadConfig, getUploadConfig, uploadFileIssue, buildUploadBatches, sendUploadBatchWithSplit,
} = window.BidUI;

let pollTimer = null;
let eventSource = null;
let projectListState = { q: "", status: "" };
let logFilterState = { action: "", result: "", source: "", actor_id: "", date_from: "", date_to: "", page: 1, page_size: 50 };
let selectedCompanyByProject = {};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/* 错误页：给出明确出口，避免用户停在死胡同 */
function errorPageHtml(message, { back = "#/projects", backLabel = "返回项目列表" } = {}) {
  return `<div class="error-box" role="alert">
    <div style="margin-bottom:10px">${esc(message)}</div>
    <div class="row">
      <a class="btn" href="#/workbench">回到工作台</a>
      <a class="btn primary" href="${esc(back)}">${esc(backLabel)}</a>
    </div>
  </div>`;
}

/* 产品内确认弹窗：替代浏览器原生 confirm，可写清影响面 */
function confirmDialog({ title = "确认操作", message = "", confirmLabel = "确认", cancelLabel = "取消", danger = false, extraHtml = "" } = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const modal = openModal({
      title,
      body: `<p style="margin:0 0 12px">${esc(message)}</p>${extraHtml}`,
      footer: `<button type="button" class="btn" data-close>${esc(cancelLabel)}</button>
        <button type="button" class="btn ${danger ? "danger" : "primary"}" id="confirm-ok">${esc(confirmLabel)}</button>`,
      /* 按 Esc / 点遮罩关闭时也要结束等待，否则调用方会一直挂着 */
      onClose: () => {
        if (!settled) { settled = true; resolve(false); }
      },
    });
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
      modal.close();
    };
    $("#confirm-ok", modal.root)?.addEventListener("click", () => finish(true));
    $$("[data-close]", modal.root).forEach((button) => button.addEventListener("click", () => finish(false)));
    modal.root.querySelector(".modal-mask")?.addEventListener("click", (event) => {
      if (event.target.classList.contains("modal-mask")) finish(false);
    });
  });
}

/* 通过短期票据打开原始文件，避免把长期登录令牌放进 URL */
async function openFileTab(fileId, page) {
  if (!fileId) return;
  try {
    const { ticket } = await api(`/files/${fileId}/ticket`, { method: "POST" });
    const anchor = page ? `#page=${encodeURIComponent(page)}` : "";
    window.open(`${API}/files/${fileId}/content?ticket=${encodeURIComponent(ticket)}${anchor}`, "_blank", "noopener");
  } catch (error) {
    toast(error.message, "error");
  }
}

/* 触发浏览器下载（Blob 已在内存中，失败时能拿到后端的明确错误） */
function triggerBlobDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/* 正式 Word 核查报告：项目级或单个企业组合 */
async function downloadDocxReport(projectId, { pairId = null, taskId = null, filename = "正式核查报告.docx" } = {}) {
  const params = new URLSearchParams();
  if (taskId) params.set("task_id", taskId);
  if (pairId) params.set("pair_id", pairId);
  const query = params.toString();
  const blob = await api(`/projects/${projectId}/export-docx${query ? `?${query}` : ""}`, { blob: true });
  triggerBlobDownload(blob, filename);
}

/* 离线 PDF 核查报告（防篡改、带页码与水印） */
async function downloadPdfReport(projectId, { pairId = null, taskId = null, watermark = "", filename = "正式核查报告.pdf" } = {}) {
  const params = new URLSearchParams();
  if (taskId) params.set("task_id", taskId);
  if (pairId) params.set("pair_id", pairId);
  if (watermark && watermark.trim()) params.set("watermark", watermark.trim());
  const query = params.toString();
  const blob = await api(`/projects/${projectId}/export-pdf${query ? `?${query}` : ""}`, { blob: true });
  triggerBlobDownload(blob, filename);
}

/* 带上传进度的请求：fetch 不支持上传进度，这里用 XHR */
function uploadWithProgress(path, files, onProgress) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    files.forEach((file) => form.append("files", file));
    const xhr = new XMLHttpRequest();
    xhr.open("POST", API + path);
    xhr.withCredentials = true;
    xhr.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable && onProgress) onProgress(event.loaded / event.total);
    });
    xhr.addEventListener("load", () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText || "null"); } catch (_) { /* ignore */ }
      if (xhr.status >= 200 && xhr.status < 300) {
        onProgress?.(1);
        resolve(data);
      } else if (xhr.status === 401) {
        logout();
        reject(new Error("登录已过期，请重新登录"));
      } else {
        const detail = data && (typeof data.detail === "string" ? data.detail : data.detail ? JSON.stringify(data.detail) : "");
        const error = new Error(detail || `上传失败 (${xhr.status})`);
        error.status = xhr.status;
        error.rejected = data?.rejected || [];
        reject(error);
      }
    });
    xhr.addEventListener("error", () => reject(new Error("网络异常，上传失败，请重试")));
    xhr.addEventListener("abort", () => reject(new Error("上传已取消")));
    xhr.send(form);
  });
}

/* 加载占位：骨架屏比空白 spinner 更能保持布局稳定 */
function skeletonPage(cards = 4) {
  return `<div class="skeleton-stack" aria-busy="true" aria-label="加载中">
    <div class="skeleton skeleton-card"></div>
    ${Array.from({ length: cards }, () => `<div class="skeleton skeleton-card" style="height:56px"></div>`).join("")}
  </div>`;
}
function skeletonBlock(rows = 4) {
  return `<div class="skeleton-stack" aria-busy="true" aria-label="加载中">
    ${Array.from({ length: rows }, (_, index) => `<div class="skeleton skeleton-line ${index === 0 ? "short" : index % 2 ? "medium" : ""}"></div>`).join("")}
  </div>`;
}
/* 异步按钮：禁用 + aria-busy + 旋转指示，结束时恢复原文案 */
async function withBusy(button, task, label = "处理中…") {
  if (!button) return task();
  const original = button.innerHTML;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.innerHTML = `<span class="spinner" aria-hidden="true"></span><span>${esc(label)}</span>`;
  try {
    return await task();
  } finally {
    button.disabled = false;
    button.removeAttribute("aria-busy");
    button.innerHTML = original;
  }
}
/* 文本证据数量口径：识别数 = 招标公共内容排除 + 共同模板排除 + 有效数。
   结果页、报告页、统计卡共用这一个函数，避免同一批结果在不同页面出现
   15 / 11 / 3 / 4 这类互相矛盾的数字（验收报告 F-3）。 */
function textCountNote(stats) {
  const identified = num(stats.text_evidence_count);
  const effective = num(stats.effective_text_count);
  const templateCount = num(stats.template_text_count);
  const coverCount = num(stats.cover_text_count);
  const tenderCount = Math.max(0, identified - effective - templateCount - coverCount);
  if (!identified) return "暂无文本证据";
  const parts = [`有效 ${effective}`];
  if (tenderCount) parts.push(`招标公共内容已排除 ${tenderCount}`);
  if (templateCount) parts.push(`共同模板 ${templateCount}`);
  if (coverCount) parts.push(`封面字段 ${coverCount}`);
  return parts.join(" · ");
}

/* 统计卡片：图标 + 标签 + 数值，保持数据看板的一致节奏。
   link 为空渲染为静态卡片；有值时整卡可点，跳转到对应的工作清单。 */
function statCard(label, value, iconName = "activity", tone = "", sub = "", link = "") {
  const body = `<div class="stat-head"><span class="stat-icon ${tone}">${icon(iconName)}</span><span class="label">${esc(label)}</span></div>
    <div class="value">${value}</div>
    ${sub ? `<div class="stat-sub">${sub}</div>` : ""}`;
  if (!link) return `<div class="stat">${body}</div>`;
  return `<a class="stat stat-link" href="${esc(link)}">${body}</a>`;
}

/* v5 文本证据：单条证据不再定级，展示局部一致度与分块相似度 */
function textEvidenceMetric(item) {
  const local = item.local_similarity_percent != null
    ? num(item.local_similarity_percent)
    : num(item.local_ratio) * 100;
  const chunk = num(item.chunk_similarity) * 100;
  return `局部一致度 ${local.toFixed(1)}% · 分块相似度 ${chunk.toFixed(1)}%`;
}
function textEvidenceFlags(item) {
  const flags = [];
  if (item.excluded_by_tender) flags.push(`<div class="flag tender">招标文件公共内容，不计入相似度</div>`);
  else if (num(item.public_ratio) > 0) flags.push(`<div class="flag tender">其中 ${(num(item.public_ratio) * 100).toFixed(0)}% 出自招标文件，已按比例扣减</div>`);
  if (item.excluded_by_template || item.low_information) {
    flags.push(`<div class="flag tender">模板化重复文本，不计入相似度</div>`);
  }
  return flags.join("");
}
function filePill(value) {
  return `<span class="pill ${esc(value)}">${FILE_STATUS[value] || value}</span>`;
}
function companyPill(value) {
  return `<span class="pill ${esc(value)}">${COMPANY_STATUS[value] || value}</span>`;
}
function taskPill(value) {
  return `<span class="pill ${esc(value)}">${TASK_STATUS[value] || value}</span>`;
}
/* 可实时更新的进度条：节点带 data-dim-fill / data-dim-count，供 SSE 快照就地刷新 */
function liveProgressBar(done, total, dimension) {
  const percent = total ? Math.min(100, Math.round((done / total) * 100)) : 0;
  const label = DIM[dimension] || dimension;
  return `<div class="progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="${total}" aria-valuenow="${done}" aria-label="${esc(label)}进度"><div class="progress-fill" style="width:${percent}%" data-dim-fill="${esc(dimension)}"></div></div>
    <div class="small muted" style="margin-top:4px" data-dim-count="${esc(dimension)}">${done} / ${total}</div>`;
}
function dimStatusLabel(entry) {
  const coverage = entry?.coverage || {};
  if (coverage.status === "no_quote") return "未执行 · 未识别到投标总报价";
  if (coverage.expected > 0) {
    const missing = Math.max(0, num(coverage.expected) - num(coverage.recognized));
    if (missing > 0) return `部分覆盖 · ${missing} 家未识别到报价`;
  }
  const status = entry.status === "completed" ? "完成" : entry.status === "failed" ? "失败" : entry.status === "running" ? "执行中" : "等待中";
  return `${status}${entry.failed ? ` · ${entry.failed} 组失败` : ""}`;
}

function toast(message, type = "") {
  const root = $("#toast-root");
  if (!root) return;
  const item = document.createElement("div");
  item.className = `toast ${type}`;
  const iconName = type === "error" ? "alert" : type === "success" ? "check" : "info";
  item.innerHTML = `${icon(iconName)}<span>${esc(message)}</span><button type="button" class="toast-close" aria-label="关闭提示">${icon("close")}</button>`;
  const remove = () => item.remove();
  item.querySelector(".toast-close").addEventListener("click", remove);
  root.appendChild(item);
  setTimeout(remove, type === "error" ? 6500 : 4200);
}

/* GET 去重：同一数据在短时间内被多个页面/组件重复请求时复用结果 */
const apiGetCache = new Map();
const API_GET_TTL = 1200;

async function api(path, options = {}) {
  const method = options.method || "GET";
  const headers = { ...(options.headers || {}) };
  let body = options.body;
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const cacheable = method === "GET" && !options.blob;
  if (cacheable) {
    const cached = apiGetCache.get(path);
    if (cached && Date.now() - cached.at < API_GET_TTL) return cached.value;
  } else {
    /* 写操作后清空 GET 缓存，保证页面看到最新数据 */
    apiGetCache.clear();
  }
  const response = await fetch(API + path, { method, headers, body, credentials: "same-origin" });
  /* 登录接口的 401 是「账号或密码错误」，不是会话过期：这类请求要原样把
     后端 detail 透出，绝不能触发 logout() 覆盖成过期提示。 */
  if (response.status === 401 && !options.allow401) {
    logout();
    const expired = new Error("登录已过期，请重新登录");
    expired.status = 401;
    throw expired;
  }
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try {
      const data = await response.json();
      if (typeof data.detail === "string") message = data.detail;
      else if (data.detail) message = JSON.stringify(data.detail);
      if (Array.isArray(data.errors) && data.errors.length) {
        message += "：" + data.errors.map((e) => e.message).join("；");
      }
    } catch (_) { /* ignore */ }
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  let result;
  if (options.blob) result = await response.blob();
  else if (response.status === 204) result = null;
  else result = await response.json().catch(() => null);
  if (cacheable) apiGetCache.set(path, { value: result, at: Date.now() });
  return result;
}

/* ---------- 实时事件流（SSE） ---------- */
function closeEventStream() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
}

/* 打开项目事件流：EventSource 无法设置请求头，改用限定到项目的短期票据 */
async function openEventStream(projectId, onSnapshot, onError) {
  closeEventStream();
  if (!state.authenticated) return null;
  let ticket;
  try {
    const data = await api(`/projects/${projectId}/events/ticket`, { method: "POST" });
    ticket = data.ticket;
  } catch (error) {
    if (onError) onError(error);
    return null;
  }
  const url = `${API}/projects/${projectId}/events?ticket=${encodeURIComponent(ticket)}`;
  const source = new EventSource(url);
  source.addEventListener("snapshot", (event) => {
    try { onSnapshot(JSON.parse(event.data)); } catch (_) { /* 忽略非法负载 */ }
  });
  source.addEventListener("error", () => { if (onError) onError(); });
  eventSource = source;
  return source;
}

/* ---------- routing / 移动端抽屉 ---------- */
let drawerPreviousFocus = null;
function setDrawer(open) {
  const sidebar = $("#sidebar");
  const scrim = $("#drawer-scrim");
  const button = $("#menu-btn");
  if (!sidebar || !scrim || !button) return;
  const wasOpen = sidebar.classList.contains("open");
  sidebar.classList.toggle("open", open);
  scrim.classList.toggle("hidden", !open);
  button.setAttribute("aria-expanded", String(open));
  button.setAttribute("aria-label", open ? "关闭导航菜单" : "打开导航菜单");
  document.body.classList.toggle("drawer-open", open);
  if (open && !wasOpen) {
    drawerPreviousFocus = document.activeElement;
    requestAnimationFrame(() => {
      /* 项目态隐藏全局导航，聚焦当前可见导航里的第一个链接 */
      const first = $$("#sidebar nav a[href]").find((el) => el.getClientRects().length > 0);
      if (first) first.focus({ preventScroll: true });
    });
  } else if (!open && wasOpen) {
    const target = drawerPreviousFocus || button;
    drawerPreviousFocus = null;
    requestAnimationFrame(() => {
      if (target && typeof target.focus === "function") target.focus({ preventScroll: true });
    });
  }
}
function showLogin() {
  setDrawer(false);
  $("#login-view").classList.remove("hidden");
  $("#app-shell").classList.add("hidden");
}
function showApp() {
  $("#login-view").classList.add("hidden");
  $("#app-shell").classList.remove("hidden");
  const name = state.user
    ? state.user.display_name || state.user.employee_no || state.user.username
    : "";
  const role = state.user ? USER_ROLE[state.user.role] || state.user.role : "";
  const subline = name === role ? state.user?.employee_no || state.user?.username || "" : role;
  const box = $("#user-box");
  if (box) {
    /* 姓名与角色上下两行，便于和右侧退出按钮排在同一行 */
    box.innerHTML = state.user
      ? `<span class="user-meta"><span class="user-name">${esc(name)}</span><span class="user-sub">${esc(subline)}</span></span>`
      : "";
  }
  const mobile = $("#mobile-user");
  if (mobile) mobile.textContent = name;
  const changePasswordBtn = $("#change-password-btn");
  if (changePasswordBtn) {
    /* OA 账号密码由行内 OA 管理，隐藏本地修改密码入口 */
    changePasswordBtn.classList.toggle("hidden", state.user?.auth_source === "oa");
  }
  const isAdmin = Boolean(state.user && state.user.role === "admin");
  $$("[data-admin-only]").forEach((el) => el.classList.toggle("hidden", !isAdmin));
}
let loggingOut = false;
function logout() {
  /* 先吊销服务端令牌并清除 HttpOnly Cookie，再清理本地视图状态。 */
  if (loggingOut) return;
  loggingOut = true;
  stopSessionGuard();
  if (state.authenticated) api("/auth/logout", { method: "POST", allow401: true }).catch(() => {});
  closeEventStream();
  closeActiveModal();
  const modalRoot = $("#modal-root");
  if (modalRoot) modalRoot.innerHTML = "";
  document.body.classList.remove("modal-open");
  document.body.classList.remove("viewer-focus-mode");
  /* 清空主内容，避免退出后旧页面 DOM（含用户列表等）仍留在页面中 */
  const main = $("#main");
  if (main) main.innerHTML = "";
  clearTimeout(pollTimer);
  pollTimer = null;
  apiGetCache.clear();
  exitProjectSidebar();
  state.authenticated = false;
  state.user = null;
  selectedCompanyByProject = {};
  localStorage.removeItem("bid_token");
  localStorage.removeItem("bid_user");
  showLogin();
  loggingOut = false;
}
function navigate(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}
function setNav(name) {
  $$("#global-side-nav a[data-nav]").forEach((link) => {
    const active = link.dataset.nav === name;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
}

/* 项目上下文侧边栏：进入项目页时替换全局导航，提供返回、项目切换与分组页签 */
const PROJECT_NAV_GROUPS = [
  {
    title: "资料准备",
    items: [
      ["overview", "项目概览", "workbench"],
      ["files", "文件管理", "file"],
      ["parse", "解析中心", "scan"],
    ],
  },
  {
    title: "合规审查",
    items: [["compliance", "合规审查", "shield"]],
  },
  {
    title: "比对分析",
    items: [
      ["task", "分析任务", "clock"],
      ["results", "比对总览", "layers"],
      ["analysis", "比对分析", "arrow-left-right"],
      ["price-matrix", "价格比对", "coins"],
    ],
  },
  {
    title: "输出与管理",
    items: [
      ["report", "分析报告", "download"],
      ["permissions", "权限管理", "shield"],
    ],
  },
];

function exitProjectSidebar() {
  const globalNav = $("#global-side-nav");
  const projectNav = $("#project-side-nav");
  if (globalNav) globalNav.classList.remove("hidden");
  if (projectNav) {
    projectNav.classList.add("hidden");
    projectNav.innerHTML = "";
  }
}

function enterProjectSidebar(project, tab, canManage) {
  const globalNav = $("#global-side-nav");
  const projectNav = $("#project-side-nav");
  if (!projectNav) return;
  if (globalNav) globalNav.classList.add("hidden");
  projectNav.classList.remove("hidden");

  const groupsHtml = PROJECT_NAV_GROUPS.map((group) => {
    const links = group.items
      .filter(([key]) => key !== "permissions" || canManage)
      .map(([key, label, iconName]) => {
        const active = key === tab;
        return `<a class="project-nav-link${active ? " active" : ""}" href="#/projects/${esc(project.id)}?tab=${esc(key)}"${active ? ' aria-current="page"' : ""}>${icon(iconName, "nav-icon")}<span>${esc(label)}</span></a>`;
      })
      .join("");
    if (!links) return "";
    return `<div class="project-nav-group"><div class="project-nav-group-title">${esc(group.title)}</div>${links}</div>`;
  }).join("");

  projectNav.innerHTML = `
    <a class="project-back-link" href="#/projects"><span class="project-back-arrow" aria-hidden="true">←</span><span>返回全部项目</span></a>
    ${groupsHtml}`;
}

async function route() {
  clearTimeout(pollTimer);
  pollTimer = null;
  closeEventStream();
  /* 路由切换（含弹窗内的跳转链接）必须先关掉旧弹窗：
     否则详情弹窗会继续盖在新页面上，用户还得再手动关一次。
     用 closeActiveModal 走完整关闭流程，焦点与滚动锁一并清理。 */
  closeActiveModal();
  setDrawer(false);
  document.body.classList.remove("viewer-focus-mode");
  window.BidUI.detachViewerKeys?.();
  const raw = (location.hash || "#/workbench").slice(1);
  const [path, queryString] = raw.split("?");
  const params = new URLSearchParams(queryString || "");
  /* #/login 不是页面路由：未登录时本来就在登录视图；已登录时视为「回首页」。
     否则登录成功后地址栏停在 #/login，主区域显示「页面不存在」。 */
  if (path === "/login") {
    if (!state.authenticated) { showLogin(); return; }
    location.replace("#/workbench");
    return;
  }
  if (!state.authenticated) { showLogin(); return; }
  showApp();
  const main = $("#main");
  if (!main) return;
  const isProjectRoute = /^\/projects\/[^/]+$/.test(path);
  if (!isProjectRoute) exitProjectSidebar();
  try {
    let match;
    if (path === "/workbench" || path === "") {
      setNav("workbench");
      await renderWorkbench();
    } else if (path === "/risks") {
      /* 旧的「风险管理 / 审核队列」入口已删除：审核改在项目内完成。
         带 project_id 的旧链接转到该项目的比对总览页，否则回项目列表。 */
      const legacyProject = params.get("project_id");
      setNav("projects");
      if (legacyProject) {
        location.replace(`#/projects/${legacyProject}?tab=results`);
      } else {
        location.replace("#/projects");
      }
      return;
    } else if (path === "/settings") {
      setNav("settings");
      await renderSettingsPage();
    } else if (path === "/ops") {
      setNav("ops");
      await renderOpsPageView();
    } else if (path === "/audit") {
      setNav("audit");
      await renderAuditPage();
    } else if (path === "/users") {
      setNav("users");
      await renderUsersPage();
    } else if (path === "/system") {
      /* 旧的「系统管理」入口已拆成三个一级页面：默认落到系统配置 */
      const legacyTab = params.get("tab");
      const target = legacyTab === "logs" ? "audit" : legacyTab === "users" ? "users" : "settings";
      location.replace(`#/${target}`);
      return;
    } else if (path === "/projects") {
      setNav("projects");
      await renderProjects();
    } else if ((match = path.match(/^\/projects\/([^/]+)$/))) {
      const tab = params.get("tab") || "overview";
      setNav("projects");
      /* 分析任务与启动已独立成「分析任务」标签页，旧的 ?tab=analysis&task= 链接自动转到分析任务 */
      let target = tab;
      if (target === "analysis" && params.get("task")) target = "task";
      /* 项目内「审核」页已删除：旧链接统一落到比对总览页 */
      if (target === "review") target = "results";
      await renderProject(match[1], target, {
        pairId: params.get("pair"),
        evidenceId: params.get("evidence"),
      });
    } else {
      main.innerHTML = errorPageHtml("页面不存在。");
    }
  } catch (error) {
    console.error(error);
    if (isProjectRoute) {
      /* 项目加载失败时侧边栏回到全局态，避免残留上一个项目的上下文导航 */
      exitProjectSidebar();
      setNav("projects");
    }
    main.innerHTML = errorPageHtml(error.message || "页面加载失败");
  }
  /* 路由切换后把焦点移到主内容，便于屏幕阅读器感知页面已更新 */
  requestAnimationFrame(() => main.focus({ preventScroll: true }));
}

/* ---------- modal ---------- */
/* 当前打开的弹窗关闭器；路由切换时用它走完整关闭流程 */
let activeModalClose = null;
/* 关闭当前弹窗（若有）。导航、退出登录等场景调用。 */
function closeActiveModal() {
  if (typeof activeModalClose === "function") {
    activeModalClose();
  }
}

function openModal({ title, body, footer = "", wide = false, onClose = null }) {
  const root = $("#modal-root");
  const previousFocus = document.activeElement;
  const titleId = `modal-title-${Date.now()}`;
  root.innerHTML = `
    <div class="modal-mask">
      <div class="modal ${wide ? "wide" : ""}" role="dialog" aria-modal="true" aria-labelledby="${titleId}" tabindex="-1">
        <div class="modal-head"><h2 id="${titleId}">${esc(title)}</h2>
          <button type="button" class="icon-btn" data-close aria-label="关闭对话框">${icon("close")}</button>
        </div>
        <div class="modal-body">${body}</div>
        ${footer ? `<div class="modal-foot">${footer}</div>` : ""}
      </div>
    </div>`;
  const mask = $(".modal-mask", root);
  const dialog = $(".modal", root);
  document.body.classList.add("modal-open");

  const focusableSelector = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  const focusables = () => $$(focusableSelector, dialog).filter((el) => el.offsetWidth || el.offsetHeight || el.getClientRects().length);

  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    if (activeModalClose === close) activeModalClose = null;
    document.removeEventListener("keydown", onKey, true);
    root.innerHTML = "";
    document.body.classList.remove("modal-open");
    if (previousFocus && typeof previousFocus.focus === "function") previousFocus.focus({ preventScroll: true });
    if (typeof onClose === "function") onClose();
  };
  activeModalClose = close;
  const onKey = (event) => {
    if (event.key === "Escape") { event.preventDefault(); close(); return; }
    if (event.key !== "Tab") return;
    const items = focusables();
    if (!items.length) { event.preventDefault(); dialog.focus(); return; }
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  };

  document.addEventListener("keydown", onKey, true);
  $$("[data-close]", root).forEach((btn) => btn.addEventListener("click", close));
  mask.addEventListener("click", (event) => { if (event.target === mask) close(); });

  requestAnimationFrame(() => {
    const initial = $("[autofocus]", dialog)
      || $(".modal-body input, .modal-body select, .modal-body textarea", dialog)
      || $(".modal-body button, .modal-foot .btn.primary", dialog)
      || dialog;
    initial.focus({ preventScroll: true });
  });
  return { root, close };
}

/* ---------- project list ---------- */
async function renderProjects() {
  const main = $("#main");
  const hasFilters = Boolean(projectListState.q || projectListState.status);
  const params = new URLSearchParams();
  if (projectListState.q) params.set("q", projectListState.q);
  if (projectListState.status) params.set("status", projectListState.status);
  params.set("page_size", "100");
  const data = await api(`/projects?${params}`);
  const rows = data.items.map((project) => `
    <tr>
      <td><a href="#/projects/${project.id}"><strong>${esc(project.project_name)}</strong></a>
        <div class="small muted">${esc(project.project_code || "无项目编号")}</div></td>
      <td>${project.is_owner
        ? `<span class="small muted">我创建的</span>`
        : `<span class="pill ${esc(project.my_role || "none")}">${esc(PROJECT_ROLE[project.my_role] || "共享")}</span>`}</td>
      <td>${num(project.company_count)}</td>
      <td>${num(project.file_count)}</td>
      <td>${pill(project.status, projectStatusLabel(project))}</td>
      <td>${fmtDate(project.last_analysis_at)}</td>
      <td>
        <a class="btn small" href="#/projects/${project.id}">进入</a>
        ${project.my_role === "manager" ? `<button class="btn small danger" data-delete="${project.id}" data-name="${esc(project.project_name)}">删除</button>` : ""}
      </td>
    </tr>`).join("");

  main.innerHTML = `
    <div class="page-head">
      <div><h1>项目管理</h1><div class="sub">共 ${data.total} 个项目</div></div>
      <button class="btn primary" id="create-project">${icon("plus")}创建项目</button>
    </div>
    <div class="card">
      <div class="filter-bar" style="margin-bottom:14px">
        <div class="filter-field filter-field--search">
          <label for="filter-q">搜索项目</label>
          <input type="search" id="filter-q" aria-label="搜索项目名称或编号" placeholder="输入项目名称或编号" value="${esc(projectListState.q)}" />
        </div>
        <div class="filter-field filter-field--select">
          <label for="filter-status">项目状态</label>
          <select id="filter-status" aria-label="按项目状态筛选">
            <option value="">全部状态</option>
            ${Object.entries(PROJECT_STATUS).map(([value, label]) => `<option value="${value}" ${projectListState.status === value ? "selected" : ""}>${label}</option>`).join("")}
          </select>
        </div>
        ${hasFilters ? `<div class="filter-actions"><button type="button" class="btn small" id="filter-reset">${icon("refresh")}重置筛选</button></div>` : ""}
      </div>
      ${rows
        ? `<table><thead><tr><th>项目名称</th><th>我的权限</th><th>企业数</th><th>文件数</th><th>项目状态</th><th>最近分析</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`
        : hasFilters
          ? `<div class="empty">无匹配项目<button class="btn small" id="filter-reset-empty">${icon("refresh")}重置筛选</button></div>`
          : `<div class="empty">暂无项目<button class="btn primary" id="empty-create-project">${icon("plus")}创建项目</button></div>`}
    </div>`;

  let searchTimer = null;
  $("#filter-q").addEventListener("input", (event) => {
    projectListState.q = event.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => renderProjects(), 300);
  });
  $("#filter-q").addEventListener("keydown", (event) => {
    if (event.key === "Enter") { clearTimeout(searchTimer); renderProjects(); }
  });
  $("#filter-status").addEventListener("change", (event) => {
    projectListState.status = event.target.value;
    renderProjects();
  });
  $("#filter-reset")?.addEventListener("click", () => {
    projectListState = { q: "", status: "" };
    renderProjects();
  });
  $("#create-project").addEventListener("click", openCreateProject);
  $("#empty-create-project")?.addEventListener("click", openCreateProject);
  $("#filter-reset-empty")?.addEventListener("click", () => {
    projectListState = { q: "", status: "" };
    renderProjects();
  });

  $$("[data-delete]").forEach((btn) => btn.addEventListener("click", () => openDeleteProject(btn)));

}

/* 删除项目：统一为彻底删除，需输入项目名称二次确认，并明确告知不可恢复。 */
function openDeleteProject(btn) {
  const projectId = btn.dataset.delete;
  const projectName = btn.dataset.name || "该项目";
  const modal = openModal({
    title: "删除项目",
    body: `
      <p style="margin:0 0 10px">确认彻底删除项目“<strong>${esc(projectName)}</strong>”？</p>
      <div class="warn-box"><strong>删除后将彻底清理该项目的全部文件、分析记录与证据，不可恢复。</strong></div>
      <label class="small" for="delete-confirm-name">请输入项目名称以确认彻底删除</label>
      <div class="row" style="gap:8px;margin-top:6px">
        <input id="delete-confirm-name" placeholder="${esc(projectName)}" style="flex:1;min-width:0" />
        <button type="button" class="btn small" id="delete-fill-name">一键填入</button>
      </div>
      <div class="small muted" style="margin-top:6px">点击「一键填入」会复制项目名称并填入上方输入框。</div>
      <div id="delete-error" class="form-error" hidden></div>`,
    footer: `<button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn danger" id="delete-submit" disabled>彻底删除</button>`,
  });
  const nameInput = $("#delete-confirm-name", modal.root);
  const submitBtn = $("#delete-submit", modal.root);
  const syncConfirmState = () => {
    const typed = (nameInput?.value || "").trim();
    if (submitBtn) submitBtn.disabled = typed !== projectName;
    if (typed === projectName) {
      const box = $("#delete-error", modal.root);
      if (box) { box.hidden = true; box.textContent = ""; }
    }
  };
  nameInput?.addEventListener("input", syncConfirmState);
  $("#delete-fill-name", modal.root)?.addEventListener("click", () => {
    if (!nameInput) return;
    nameInput.value = projectName;
    nameInput.dispatchEvent(new Event("input", { bubbles: true }));
    nameInput.focus();
    try {
      const copied = navigator.clipboard?.writeText(projectName);
      if (copied && typeof copied.catch === "function") copied.catch(() => {});
    } catch (_) { /* 非安全上下文或浏览器不支持剪贴板时静默忽略 */ }
    toast("已复制并填入项目名称", "info");
  });
  syncConfirmState();
  $("#delete-submit", modal.root)?.addEventListener("click", (event) => {
    const button = event.currentTarget;
    const fail = (message) => {
      const box = $("#delete-error", modal.root);
      if (!box) { toast(message, "error"); return; }
      box.hidden = false;
      box.textContent = message;
      box.setAttribute("tabindex", "-1");
      box.focus();
    };
    const typed = ($("#delete-confirm-name", modal.root)?.value || "").trim();
    if (typed !== projectName) { fail("请输入完整的项目名称以确认彻底删除"); return; }
    withBusy(button, async () => {
      try {
        const result = await api(`/projects/${projectId}?purge=true`, { method: "DELETE" });
        modal.close();
        toast(result.message || "项目已彻底删除", "success");
        renderProjects();
      } catch (error) { fail(error.message); }
    }, "彻底删除中…");
  });
}

async function openCreateProject() {
  const modal = openModal({
    title: "创建项目",
    body: `<form id="project-form">
      <div class="form-row"><label for="project-name">项目名称 *</label><input id="project-name" name="project_name" required maxlength="255" /></div>
      <div class="form-row"><label for="project-code">项目编号</label><input id="project-code" name="project_code" maxlength="128" /></div>
      <div class="form-row"><label for="project-control-price">招标控制价（元）</label><input id="project-control-price" name="control_price" type="number" min="0" step="0.01" placeholder="可选，用于判断是否超控制价" /></div>
      <div class="form-row"><label for="project-desc">项目说明</label><textarea id="project-desc" name="description"></textarea></div>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="project-submit">创建并进入</button>`,
  });
  const submit = $("#project-submit", modal.root);
  submit.addEventListener("click", () => withBusy(submit, async () => {
    const form = $("#project-form", modal.root);
    const nameInput = $("#project-name", modal.root);
    if (!nameInput.value.trim()) {
      toast("请填写项目名称", "error");
      nameInput.focus();
      return;
    }
    const data = Object.fromEntries(new FormData(form).entries());
    if (!data.project_code) delete data.project_code;
    if (!data.description) delete data.description;
    if (data.control_price === "") delete data.control_price;
    else {
      data.control_price = Number(data.control_price);
      if (!Number.isFinite(data.control_price) || data.control_price < 0) {
        toast("招标控制价需为不小于 0 的数字", "error");
        return;
      }
    }
    try {
      const project = await api("/projects", { method: "POST", body: data });
      modal.close();
      navigate(`#/projects/${project.id}`);
    } catch (error) { toast(error.message, "error"); }
  }, "创建中…"));
}

/* ---------- 项目权限管理 ---------- */
const PROJECT_ROLE = { viewer: "查看", reviewer: "审批", manager: "管理" };
/* 当前项目是否可写：查看者只能浏览，页面上所有写操作按钮都要隐藏 */
const canEditProject = () => state.projectRole === "manager";
const canReviewProject = () => state.projectRole === "reviewer" || state.projectRole === "manager";
const PROJECT_ROLE_HINT = {
  viewer: "查看：看项目全部内容（含比对总览、价格比对、导出报告），不能审核、不能改任何资料",
  reviewer: "审批：在「查看」基础上，可审核证据、按线索审核",
  manager: "管理：在「审批」基础上，可改项目设置、增删企业、上传/解析/删除文件、导入报价、发起分析、分享给他人",
};

function projectRoleOptions(selected) {
  return Object.entries(PROJECT_ROLE)
    .map(([value, label]) => `<option value="${value}" ${selected === value ? "selected" : ""}>${label}</option>`)
    .join("");
}

async function renderProjectPermissions(container, project, perms) {
  const data = perms || await api(`/projects/${project.id}/permissions`);
  const canManage = Boolean(data.can_manage);
  const rows = (data.items || []).map((item) => {
    const identity = item.employee_no || item.email || item.username;
    return `<tr>
      <td><strong>${esc(item.display_name || item.username)}</strong>
        <div class="small muted mono">${esc(identity || "")}</div></td>
      <td class="col-secondary">${esc(item.email || "—")}</td>
      <td>${item.is_owner
        ? `<span class="pill manager">${esc(item.role_label)}</span> <span class="small muted">创建者</span>`
        : canManage
          ? `<select class="perm-role-select" data-member="${esc(item.id)}" aria-label="修改 ${esc(item.display_name)} 的权限">${projectRoleOptions(item.role)}</select>`
          : `<span class="pill ${esc(item.role)}">${esc(item.role_label)}</span>`}</td>
      <td class="small muted">${fmtDate(item.created_at)}</td>
      <td>${canManage && !item.is_owner
        ? `<button class="btn small danger" data-revoke-member="${esc(item.id)}" data-name="${esc(item.display_name || item.username)}">移除</button>`
        : "—"}</td>
    </tr>`;
  }).join("");

  container.innerHTML = `
    <div class="card">
      <div class="row" style="margin-bottom:14px">
        <h2 style="margin:0">成员权限</h2>
        <span class="spacer"></span>
        ${canManage ? `<button class="btn primary small" id="share-project">${icon("users")}添加成员</button>` : ""}
      </div>
      ${rows
        ? `<div class="table-scroll"><table><thead><tr><th>成员</th><th class="col-secondary">邮箱</th><th>权限</th><th>加入时间</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="empty">暂无共享成员</div>`}
    </div>`;

  if (!canManage) return;

  $("#share-project")?.addEventListener("click", () => openShareProjectModal(project, data));

  $$("[data-revoke-member]").forEach((btn) => btn.addEventListener("click", async () => {
    const ok = await confirmDialog({
      title: "移除项目权限",
      message: `确认移除「${btn.dataset.name}」对本项目的访问权限？对方将立即看不到该项目。`,
      confirmLabel: "移除",
      danger: true,
    });
    if (!ok) return;
    try {
      await api(`/projects/${project.id}/permissions/${btn.dataset.revokeMember}`, { method: "DELETE" });
      toast("已移除访问权限", "success");
      renderProject(project.id, "permissions");
    } catch (error) { toast(error.message, "error"); }
  }));

  $$(".perm-role-select").forEach((select) => select.addEventListener("change", async () => {
    try {
      await api(`/projects/${project.id}/permissions/${select.dataset.member}`, {
        method: "PATCH",
        body: { role: select.value },
      });
      toast("权限已更新", "success");
      renderProject(project.id, "permissions");
    } catch (error) {
      toast(error.message, "error");
      renderProject(project.id, "permissions");
    }
  }));
}

/* 分享弹窗：按工号/邮箱输入 → 显示匹配到的用户 → 选权限 → 二次确认 */
function openShareProjectModal(project, perms) {
  const targets = perms.share_targets || [];
  const modal = openModal({
    title: "分享项目",
    body: `<form id="share-form">
      <div class="form-row">
        <label for="share-account">工号或邮箱 *</label>
        <input id="share-account" list="share-account-list" autocomplete="off" placeholder="输入对方的工号或邮箱" required />
        <datalist id="share-account-list">
          ${targets.map((t) => `<option value="${esc(t.employee_no || t.email || "")}">${esc(t.display_name)}</option>`).join("")}
        </datalist>
        <div class="small muted" style="margin-top:6px">按工号或邮箱定位账号。</div>
      </div>
      <div class="form-row">
        <label for="share-role">分配权限 *</label>
        <select id="share-role">${projectRoleOptions("viewer")}</select>
        <div class="small muted" id="share-role-hint" style="margin-top:6px">${PROJECT_ROLE_HINT.viewer}</div>
      </div>
      <p id="share-error" class="form-error" role="alert" hidden></p>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="share-submit">确认分享</button>`,
  });

  const accountInput = $("#share-account", modal.root);
  const roleSelect = $("#share-role", modal.root);
  const hint = $("#share-role-hint", modal.root);
  const errorBox = $("#share-error", modal.root);
  accountInput.focus({ preventScroll: true });

  roleSelect.addEventListener("change", () => {
    hint.textContent = PROJECT_ROLE_HINT[roleSelect.value] || "";
  });

  const showError = (message) => {
    errorBox.hidden = false;
    errorBox.textContent = message;
  };

  const submit = $("#share-submit", modal.root);
  submit.addEventListener("click", () => withBusy(submit, async () => {
    errorBox.hidden = true;
    const account = accountInput.value.trim();
    if (!account) {
      showError("请输入对方的工号或邮箱");
      accountInput.focus();
      return;
    }
    const match = targets.find((t) =>
      (t.employee_no && t.employee_no === account)
      || (t.email && t.email.toLowerCase() === account.toLowerCase()));
    if (!match) {
      showError(`没有找到工号或邮箱为「${account}」的用户`);
      return;
    }
    const role = roleSelect.value;
    const ok = await confirmDialog({
      title: "确认分享",
      message: `把项目「${project.project_name}」分享给 ${match.display_name}（${match.employee_no || match.email}），权限为「${PROJECT_ROLE[role]}」？`,
      confirmLabel: "确认分享",
    });
    if (!ok) return;
    try {
      const result = await api(`/projects/${project.id}/permissions`, {
        method: "POST",
        body: { account, role },
      });
      toast(result.message || "项目已分享", "success");
      modal.close();
      renderProject(project.id, "permissions");
    } catch (error) { showError(error.message); }
  }, "分享中…"));
}

/* ---------- project shell ---------- */
async function renderProject(projectId, tab, options = {}) {
  state.lastProjectId = projectId;
  localStorage.setItem("bid_last_project", projectId);
  const project = await api(`/projects/${projectId}`);
  /* 权限决定页签与按钮：管理者才有权限管理页，其余页签所有人可见 */
  const perms = await api(`/projects/${projectId}/permissions`).catch(() => null);
  state.projectRole = perms?.my_role || null;
  const canManage = Boolean(perms?.can_manage);
  const headMeta = [
    project.project_code ? esc(project.project_code) : "",
    pill(project.status, projectStatusLabel(project)),
  ].filter(Boolean).join(" · ");
  $("#main").innerHTML = `
    <div class="page-head">
      <div>
        <h1>${esc(project.project_name)}</h1>
        <div class="sub">${headMeta}</div>
      </div>
      <div class="row">
        ${canManage && tab !== "permissions" ? `<button class="btn" id="share-project-top">${icon("users")}分享项目</button>` : ""}
        ${canManage ? `<button class="btn" id="edit-project">${icon("edit")}编辑项目</button>` : ""}
        ${canManage
          ? ""
          : `<span class="pill ${esc(perms?.my_role || "none")}">${esc({viewer: "查看权限", reviewer: "审批权限", manager: "管理权限"}[perms?.my_role] || "只读")}</span>`}
      </div>
    </div>
    <div id="tab-content">${skeletonPage(3)}</div>`;

  $("#edit-project")?.addEventListener("click", () => openEditProject(project));
  /* 页头直接开分享弹窗：权限页签在末尾，入口不好找 */
  $("#share-project-top")?.addEventListener("click", async () => {
    const data = perms || await api(`/projects/${projectId}/permissions`);
    openShareProjectModal(project, data);
  });
  enterProjectSidebar(project, tab, canManage);
  const content = $("#tab-content");
  if (tab === "overview") await renderOverview(content, project);
  else if (tab === "files") await renderFiles(content, project);
  else if (tab === "parse") await renderParseCenter(content, project);
  else if (tab === "compliance") await window.BidUI.renderCompliance(content, project, {
    api, canManage, canReview: canReviewProject(), openModal, toast, withBusy,
    icon, esc, num, priceText,
  });
  else if (tab === "task") await renderTaskPage(content, project);
  else if (tab === "analysis") await renderCompare(content, project, { pairId: options.pairId, evidenceId: options.evidenceId });
  else if (tab === "results") await renderResults(content, project);
  else if (tab === "price-matrix") await renderPriceMatrix(content, project);
  else if (tab === "report") await renderReport(content, project);
  else if (tab === "permissions") await renderProjectPermissions(content, project, perms);
  else content.innerHTML = `<div class="empty">未知页面</div>`;
}

async function openEditProject(project) {
  const modal = openModal({
    title: "编辑项目",
    body: `<form id="edit-project-form">
      <div class="form-row"><label for="edit-name">项目名称 *</label><input id="edit-name" name="project_name" required maxlength="255" value="${esc(project.project_name)}" /></div>
      <div class="form-row"><label for="edit-code">项目编号</label><input id="edit-code" name="project_code" maxlength="128" value="${esc(project.project_code || "")}" /></div>
      <div class="form-row"><label for="edit-control-price">招标控制价（元）</label><input id="edit-control-price" name="control_price" type="number" min="0" step="0.01" placeholder="留空表示不设置控制价" value="${project.control_price == null ? "" : esc(project.control_price)}" /></div>
      <div class="form-row"><label for="edit-desc">项目说明</label><textarea id="edit-desc" name="description">${esc(project.description || "")}</textarea></div>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="edit-submit">保存</button>`,
  });
  const submit = $("#edit-submit", modal.root);
  submit.addEventListener("click", () => withBusy(submit, async () => {
    const form = $("#edit-project-form", modal.root);
    const nameInput = $("#edit-name", modal.root);
    if (!nameInput.value.trim()) {
      toast("请填写项目名称", "error");
      nameInput.focus();
      return;
    }
    const data = Object.fromEntries(new FormData(form).entries());
    data.project_code = data.project_code || null;
    data.description = data.description || null;
    data.control_price = data.control_price === "" ? null : Number(data.control_price);
    if (data.control_price != null && (!Number.isFinite(data.control_price) || data.control_price < 0)) {
      toast("招标控制价需为不小于 0 的数字", "error");
      return;
    }
    try {
      await api(`/projects/${project.id}`, { method: "PATCH", body: data });
      modal.close(); toast("项目已更新", "success"); renderProject(project.id, "overview");
    } catch (error) { toast(error.message, "error"); }
  }, "保存中…"));
}

/* ---------- overview ---------- */
async function renderOverview(container, project) {
  const stats = project.stats || {};
  const stages = stats.stages || {};
  const todo = stats.todo || {};
  const priceCoverage = stages.analysis?.price_coverage || {};
  const priceMissing = priceCoverage.expected > 0 ? Math.max(0, num(priceCoverage.expected) - num(priceCoverage.recognized)) : 0;
  const priceMissingNames = (priceCoverage.missing_companies || []).slice(0, 5).join("、");
  const todoTarget = {
    add_company: `#/projects/${project.id}?tab=files`,
    upload_files: `#/projects/${project.id}?tab=files`,
    parse_files: `#/projects/${project.id}?tab=parse`,
    check_parse: `#/projects/${project.id}?tab=parse`,
    view_progress: `#/projects/${project.id}?tab=task`,
    view_results: `#/projects/${project.id}?tab=results`,
    confirm_companies: `#/projects/${project.id}?tab=files`,
    auto_compare: `#/projects/${project.id}?tab=task`,
  };
  const recent = (project.recent_tasks || []).map((task) => `
    <tr>
      <td>#${task.task_no}</td><td>${taskPill(task.status)}</td><td class="num">${task.company_count} 家</td>
      <td>${fmtDate(task.created_at)}</td><td>${fmtDate(task.finished_at)}</td>
      <td><a class="btn small" href="#/projects/${project.id}?tab=task">查看任务</a></td>
    </tr>`).join("");

  container.innerHTML = `
    <div class="grid cols-3">
      ${statCard("投标企业", `${num(stats.company_count)} <small>/ ${num(stats.company_limit, 20)}</small>`, "users")}
      ${statCard("投标文件", num(stats.file_count), "file")}
      ${statCard("已解析文件", `${num(stats.parsed_file_count)} <small>/ ${num(stats.file_count)}</small>`, "scan")}
      ${statCard("可分析企业", num(stats.analyzable_company_count), "shield", "ok")}
      ${statCard(
        "待处理异常",
        num(stats.pending_issue_count),
        "alert",
        num(stats.pending_issue_count) ? "high" : "",
        `解析 ${num(stats.pending_issue_breakdown?.files)} · 资料 ${num(stats.pending_issue_breakdown?.companies)}`
      )}
      ${statCard(
        "证据待审核",
        stats.pending_review_count == null ? "—" : num(stats.pending_review_count),
        "clock",
        num(stats.pending_review_count) ? "high" : "",
        "",
        num(stats.pending_review_count) ? `#/projects/${project.id}?tab=results` : ""
      )}
    </div>
    <div class="next-step">
      <div class="next-step-body">
        <span class="next-step-label">下一步</span>
        <strong>${esc(todo.label || "继续完善项目资料")}</strong>
      </div>
      <a class="btn primary" href="${todoTarget[todo.code] || `#/projects/${project.id}`}">前往处理 →</a>
    </div>
    ${priceMissing ? `<div class="warn-box" style="margin-top:16px" role="alert">
      <strong>价格未全覆盖：</strong>${priceMissing} / ${num(priceCoverage.expected)} 家未识别总报价${priceMissingNames ? `（${esc(priceMissingNames)}）` : ""}
    </div>` : ""}
    <div class="grid cols-2">
      <div class="card">
        <div class="card-head"><h2>项目准备情况</h2></div>
        <dl class="kv">
          <dt>招标文件</dt><dd>${stages.tender?.uploaded ? `已上传 ${stages.tender.file_count} 份` : "未上传"}</dd>
          <dt>企业资料</dt><dd>${num(stages.companies?.analyzable)} 家可分析 · ${num(stages.companies?.abnormal)} 家异常 · ${num(stages.companies?.pending_confirm)} 家待确认</dd>
          <dt>文件解析</dt><dd>${num(stages.files?.parsed)} 份成功 · ${num(stages.files?.partial)} 份部分成功 · ${num(stages.files?.failed)} 份失败</dd>
          <dt>比对分析</dt><dd>${stages.analysis?.started ? `${num(stages.analysis.task_count)} 次任务 · ${TASK_STATUS[stages.analysis.last_status] || stages.analysis.last_status || "—"}` : "未启动"}</dd>
          <dt>总页数</dt><dd>${num(stages.files?.pages)} 页</dd>
        </dl>
      </div>
      <div class="card">
        <div class="card-head"><h2>最近分析任务</h2></div>
        ${recent ? `<div class="table-scroll"><table><thead><tr><th>任务</th><th>状态</th><th class="num">企业</th><th>创建时间</th><th>完成时间</th><th></th></tr></thead><tbody>${recent}</tbody></table></div>` : `<div class="empty">暂无任务</div>`}
      </div>
    </div>`;
}

/* ---------- 上传弹窗 ---------- */
/* 上传限额、扩展名校验、自动拆批与 413 二分重试由 /js/upload.js 提供。 */

/* 上传失败条目弹窗：压缩包内不合规的条目、部分成功跳过项都列清楚 */
function showUploadSkipped(rejected) {
  if (!rejected || !rejected.length) return;
  openModal({
    title: `有 ${rejected.length} 个文件被跳过`,
    body: `<div class="warn-box small" style="margin-bottom:10px">合规文件已入库，以下条目未保存：</div>
      <div class="table-scroll"><table><thead><tr><th>文件</th><th>原因</th></tr></thead><tbody>
      ${rejected.map((item) => `<tr><td>${esc(item.file_name)}</td><td class="small">${esc(item.reason)}</td></tr>`).join("")}
      </tbody></table></div>`,
    footer: `<button type="button" class="btn primary" data-close>知道了</button>`,
  });
}

/* 统一的文件上传弹窗：点击打开本地文件选择，或拖入文件批量上传 */
function openUploadModal({ title, hint = "", endpoint, onDone }) {
  const modal = openModal({
    title,
    body: `
      <div class="upload-dropzone" id="upload-dropzone" role="button" tabindex="0" autofocus
        aria-label="点击选择文件，或将文件拖放到此处批量上传">
        <div class="upload-dropzone-icon">${icon("upload")}</div>
        <div class="upload-dropzone-title">点击或拖放文件上传</div>
        <div class="small muted" id="upload-limit-hint">PDF / DOCX / XLSX / TXT / MD / WPS / ZIP / 7Z</div>
        ${hint ? `<div class="small muted" style="margin-top:6px">${esc(hint)}</div>` : ""}
      </div>
      <input type="file" id="upload-modal-input" multiple accept="${UPLOAD_ACCEPT}" hidden />
      <div class="upload-selected" id="upload-selected"></div>
      <div id="upload-progress" class="upload-progress" hidden style="margin-top:12px">
        <div class="progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
          <div class="progress-fill" id="upload-progress-fill" style="width:0%"></div>
        </div>
        <div class="small muted" id="upload-progress-text" style="margin-top:6px"></div>
      </div>`,
    footer: `<button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn primary" id="upload-submit" disabled>${icon("upload")}开始上传</button>`,
  });

  const dropzone = $("#upload-dropzone", modal.root);
  const input = $("#upload-modal-input", modal.root);
  const selectedBox = $("#upload-selected", modal.root);
  const submitBtn = $("#upload-submit", modal.root);
  let selected = [];

  const renderSelected = () => {
    selectedBox.innerHTML = selected.length
      ? `<div class="small muted">已选择 ${selected.length} 个文件</div>
        ${selected.map((file, index) => `
          <div class="upload-file">
            ${icon("file")}
            <div class="upload-file-name">${esc(file.name)}
              <div class="small muted">${fmtSize(file.size)}</div>
            </div>
            <button type="button" class="btn small ghost" data-remove="${index}" aria-label="移除文件：${esc(file.name)}">${icon("close")}</button>
          </div>`).join("")}`
      : "";
    $$("[data-remove]", selectedBox).forEach((btn) => btn.addEventListener("click", () => {
      selected.splice(Number(btn.dataset.remove), 1);
      renderSelected();
    }));
    submitBtn.disabled = !selected.length;
  };

  const addFiles = (fileList) => {
    const files = Array.from(fileList || []);
    let unsupported = 0;
    let oversized = 0;
    let legacyDoc = 0;
    files.forEach((file) => {
      const issue = uploadFileIssue(file, getUploadConfig());
      if (issue === "legacy_doc") { legacyDoc += 1; return; }
      if (issue === "unsupported") { unsupported += 1; return; }
      if (issue === "oversized") { oversized += 1; return; }
      const key = `${file.name}:${file.size}:${file.lastModified}`;
      if (selected.some((item) => `${item.name}:${item.size}:${item.lastModified}` === key)) return;
      selected.push(file);
    });
    renderSelected();
    if (unsupported) toast(`已跳过 ${unsupported} 个不支持的文件格式`, "error");
    if (legacyDoc) toast(`已跳过 ${legacyDoc} 个旧版 DOC 文件：${UPLOAD_UNSUPPORTED_HINT}`, "error");
    if (oversized) toast(`已跳过 ${oversized} 个超过大小上限的文件`, "error");
  };

  loadUploadConfig().then((config) => {
    const hintEl = $("#upload-limit-hint", modal.root);
    if (hintEl) {
      hintEl.textContent = `支持 PDF / DOCX / TXT / MD / WPS，以及 ZIP / 7Z 压缩包（服务端自动安全展开）；`
        + `单个文档不超过 ${num(config.max_file_mb, 500)}MB，压缩包不超过 ${num(config.max_archive_mb, 500)}MB，`
        + `单目标最多 ${num(config.max_documents_per_target, 30)} 份文档`;
    }
  });

  dropzone.addEventListener("click", () => input.click());
  dropzone.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    input.click();
  });
  input.addEventListener("change", () => { addFiles(input.files); input.value = ""; });
  ["dragenter", "dragover"].forEach((type) => dropzone.addEventListener(type, (event) => {
    event.preventDefault();
    event.stopPropagation();
    dropzone.classList.add("dragover");
  }));
  ["dragleave", "drop"].forEach((type) => dropzone.addEventListener(type, (event) => {
    event.preventDefault();
    event.stopPropagation();
    dropzone.classList.remove("dragover");
  }));
  dropzone.addEventListener("drop", (event) => addFiles(event.dataTransfer?.files));
  /* 防止文件落在弹窗其他位置时被浏览器直接打开 */
  modal.root.addEventListener("dragover", (event) => event.preventDefault());
  modal.root.addEventListener("drop", (event) => event.preventDefault());

  submitBtn.addEventListener("click", () => withBusy(submitBtn, async () => {
    if (!selected.length) return toast("请选择文件", "error");
    const progressBox = $("#upload-progress", modal.root);
    const progressFill = $("#upload-progress-fill", modal.root);
    const progressText = $("#upload-progress-text", modal.root);
    const rows = $$(".upload-file", selectedBox);
    const setStatus = (text) => rows.forEach((row) => {
      let status = row.querySelector(".upload-file-status");
      if (!status) {
        status = document.createElement("span");
        status.className = "upload-file-status small muted";
        row.appendChild(status);
      }
      status.textContent = text;
    });
    const config = await loadUploadConfig();
    const maxBatchBytes = Math.max(1, num(config.max_batch_mb, 500)) * MB;
    /* 按批次上限拆包：单个大压缩包允许独占一批，保证它总能传上去 */
    const batches = buildUploadBatches(selected, maxBatchBytes);

    const merged = { items: [], rejected: [], archives: [] };
    let finishedBytes = 0;
    const totalBytes = selected.reduce((sum, file) => sum + file.size, 0) || 1;
    const updateProgress = (ratio) => {
      const percent = Math.min(99, Math.round(((finishedBytes / totalBytes) + (ratio * (batches[batchIndex]?.reduce((s, f) => s + f.size, 0) || 0)) / totalBytes) * 100));
      progressFill.style.width = `${percent}%`;
      progressFill.parentElement?.setAttribute("aria-valuenow", String(percent));
      progressText.textContent = `正在上传 ${finishedBytes === 0 ? "" : `（已完成 ${Math.round(finishedBytes / totalBytes * 100)}%）`}`;
    };
    let batchIndex = 0;

    /* 请求体超限（413 / nginx 拒绝）时二分重试，避免整批文件一起失败 */
    const sendBatch = (files) => sendUploadBatchWithSplit(
      files,
      (batch) => uploadWithProgress(endpoint, batch, updateProgress),
    );

    progressBox.hidden = false;
    setStatus("上传中…");
    try {
      for (const batch of batches) {
        const result = await sendBatch(batch);
        merged.items.push(...(result.items || []));
        merged.rejected.push(...(result.rejected || []));
        merged.archives.push(...(result.archives || []));
        finishedBytes += batch.reduce((sum, file) => sum + file.size, 0);
        batchIndex += 1;
        updateProgress(0);
      }
      progressFill.style.width = "100%";
      progressFill.parentElement?.setAttribute("aria-valuenow", "100");
      setStatus("已完成");
      const extracted = merged.archives.reduce((sum, item) => sum + num(item.extracted), 0);
      const message = `已上传 ${merged.items.length} 份文件`
        + (extracted ? `（压缩包展开 ${extracted} 份）` : "")
        + (merged.rejected.length ? `，跳过 ${merged.rejected.length} 个条目` : "");
      progressText.textContent = `已完成：${message}`;
      toast(message, "success");
      modal.close();
      if (merged.rejected.length) showUploadSkipped(merged.rejected);
      if (onDone) onDone();
    } catch (error) {
      setStatus("失败");
      progressText.textContent = `上传失败：${error.message}`;
      toast(error.message, "error");
      if (error.rejected?.length) showUploadSkipped(error.rejected);
    }
  }, "上传中…"));
}

/* ---------- files ---------- */
async function renderFiles(container, project) {
  const [companyData, tenderData] = await Promise.all([
    api(`/projects/${project.id}/companies`),
    api(`/projects/${project.id}/files?kind=tender`),
  ]);
  const selectedId = selectedCompanyByProject[project.id];
  let detail = null;
  if (selectedId) {
    try { detail = await api(`/companies/${selectedId}`); }
    catch (_) { selectedCompanyByProject[project.id] = ""; }
  }

  const companyRows = companyData.items.map((company) => `
    <div class="company-row ${detail && detail.id === company.id ? "selected" : ""}">
      <div class="name">${esc(company.company_name)}</div>
      <div class="small muted">${company.file_count} 份文件 · ${company.total_pages} 页</div>
      <div>${companyPill(company.status)}</div>
      <div class="small muted">逻辑标书：${company.logical_document_status === "generated" ? "已生成" : company.logical_document_status === "outdated" ? "待更新" : "未生成"}</div>
      <div class="spacer"></div>
      <div class="small muted">${company.participate_analysis ? "参与分析" : "不参与"}</div>
      <button class="btn small" data-company="${company.id}">${detail && detail.id === company.id ? "收起" : "管理文件"}</button>
    </div>`).join("");

  const tenderRows = tenderData.items.map((file) => `
    <div class="file-row">
      <div class="name">${esc(file.file_name)}</div>
      <div class="small muted">${file.file_type.toUpperCase()} · ${fmtSize(file.file_size)} · ${file.page_count} 页</div>
      <div>${filePill(file.parse_status)}</div>
      <button type="button" class="btn small" data-open-file="${esc(file.id)}">查看</button>
      ${canEditProject() ? `<button class="btn small" data-parse-file="${file.id}">${file.parse_status === "success" ? "重新解析" : "解析"}</button>` : ""}
    </div>`).join("");

  container.innerHTML = `
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <h2 style="margin:0">招标文件</h2>
        ${canEditProject() ? `<button class="btn" id="tender-upload">${icon("upload")}上传文件</button>` : ""}
      </div>
      <div style="margin-top:12px">${tenderRows || `<div class="empty" style="padding:18px">暂无招标文件</div>`}</div>
    </div>
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <h2 style="margin:0">投标企业 <span class="muted" style="font-weight:400">${companyData.total} / ${companyData.limit}</span></h2>
        <div class="row">
          ${canEditProject() ? `<button class="btn small" id="bulk-import-btn" ${companyData.total >= companyData.limit ? "disabled" : ""}>${icon("upload")}压缩包批量导入</button>` : ""}
          ${canEditProject() ? `<button class="btn primary small" id="add-company" ${companyData.total >= companyData.limit ? "disabled" : ""}>${icon("plus")}添加企业</button>` : ""}
        </div>
      </div>
      <div style="margin-top:12px">${companyRows || `<div class="empty">暂无投标企业</div>`}</div>
      ${companyData.total >= companyData.limit ? `<div class="warn-box" style="margin-top:8px">已达 ${num(companyData.limit)} 家企业上限</div>` : ""}
    </div>
    <div id="company-detail">${detail ? companyDetailHtml(detail, project) : ""}</div>`;

  $("#tender-upload")?.addEventListener("click", () => openUploadModal({
    title: "上传招标文件",
    endpoint: `/projects/${project.id}/tender-files`,
    onDone: () => renderFiles(container, project),
  }));
  $("#bulk-import-btn")?.addEventListener("click", () => window.BidUI.openBulkImportModal({
    project, api, openModal, toast, withBusy,
    onDone: () => renderFiles(container, project),
  }));
  $("#add-company")?.addEventListener("click", () => openAddCompany(project, container));
  $$("[data-company]").forEach((btn) => btn.addEventListener("click", () => {
    selectedCompanyByProject[project.id] = selectedCompanyByProject[project.id] === btn.dataset.company ? "" : btn.dataset.company;
    renderFiles(container, project);
  }));
  $$("[data-parse-file]").forEach((btn) => btn.addEventListener("click", () => parseFile(btn.dataset.parseFile, () => renderFiles(container, project))));
  if (detail) bindCompanyDetail(container, detail, project);
}

function companyDetailHtml(company, project) {
  const files = company.files || [];
  const rows = files.map((file, index) => `
    <div class="file-row" draggable="true" data-drag-file="${file.id}">
      <div class="order-handle" title="拖动调整顺序">${icon("grip")}${String(index + 1).padStart(2, "0")}</div>
      <div class="name">${esc(file.file_name)}
        <div class="small muted">${file.file_type.toUpperCase()} · ${fmtSize(file.file_size)} · ${file.page_count} 页 · v${file.version}</div>
        ${file.parse_message ? `<div class="small muted">${esc(file.parse_message)}</div>` : ""}
      </div>
      <div>${filePill(file.parse_status)}</div>
      ${canEditProject() ? `
      <button class="btn small" data-move-up="${file.id}" aria-label="上移文件：${esc(file.file_name)}" ${index === 0 ? "disabled" : ""}>${icon("arrow-up")}</button>
      <button class="btn small" data-move-down="${file.id}" aria-label="下移文件：${esc(file.file_name)}" ${index === files.length - 1 ? "disabled" : ""}>${icon("arrow-down")}</button>` : ""}
      <button type="button" class="btn small" data-open-file="${esc(file.id)}">${icon("eye")}查看</button>
      ${canEditProject() ? `<button class="btn small" data-parse="${file.id}">${file.parse_status === "success" ? "重新解析" : "解析"}</button>
      <button class="btn small danger" data-delete-file="${file.id}" data-file-name="${esc(file.file_name)}" aria-label="删除文件：${esc(file.file_name)}">${icon("trash")}删除</button>` : ""}
    </div>`).join("");

  return `
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div>
          <h2 style="margin:0">${esc(company.company_name)}</h2>
          <div class="small muted">${company.file_count} 份文件 · ${company.total_pages} 页 · 逻辑标书 ${company.logical_document_status === "generated" ? `v${company.logical_document?.version_no || 1} 已生成` : "待生成"}</div>
          <div class="small muted" style="margin-top:4px">
            ${company.credit_code_type === "other" ? "其他证件" : "统一社会信用代码"}：${esc(company.credit_code || "未填写")}
          </div>
          ${priceSummaryHtml(company.price)}
        </div>
        <div class="row">
          <button class="btn small" id="preview-logical">${icon("layers")}预览逻辑标书</button>
          ${canEditProject() ? `<button class="btn small" id="edit-company">${icon("edit")}编辑资料</button>
          <button class="btn small" id="company-file-upload">${icon("upload")}上传标书</button>
          <button class="btn small" id="company-price-upload">${icon("coins")}上传价格 Excel</button>
          ${!company.confirmed && company.file_count > 0 ? `<button class="btn primary small" id="confirm-company">${icon("check")}确认企业资料</button>` : ""}` : ""}
        </div>
      </div>
      ${rows || `<div class="empty" style="padding:20px">暂无文件</div>`}
    </div>`;
}

/* 单企业价格 Excel 上传：解析预览 → 确认导入。导入后总价与清单分项都以它为准。 */
function openCompanyPriceUpload(company, onDone) {
  const modal = openModal({
    title: `上传价格 Excel · ${company.company_name}`,
    wide: true,
    body: `
      <div class="form-row">
        <label for="company-price-file">价格文件（.xlsx / .xlsm / .csv）</label>
        <input type="file" id="company-price-file" accept=".xlsx,.xlsm,.csv" />
      </div>
      <div id="company-price-preview" style="margin-top:12px"></div>`,
    footer: `<button class="btn" data-close>取消</button>
      <button class="btn" id="company-manual-quote">手工录入总价</button>
      <button class="btn" id="company-price-validate">校验预览</button>
      <button class="btn primary" id="company-price-commit" disabled>确认导入</button>`,
  });
  const input = $("#company-price-file", modal.root);
  const preview = $("#company-price-preview", modal.root);
  const commitBtn = $("#company-price-commit", modal.root);
  const money = (value) => Number(value).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 4 });

  const upload = async (dryRun) => {
    const file = input.files[0];
    if (!file) { toast("请选择价格文件", "error"); return null; }
    const form = new FormData();
    form.append("file", file);
    return api(`/companies/${company.id}/price-file?dry_run=${dryRun ? "true" : "false"}`, { method: "POST", body: form });
  };

  const renderPreview = (result) => {
    const issues = [
      ...(result.errors || []).map((item) => ({ ...item, level: "error" })),
      ...(result.warnings || []).map((item) => ({ ...item, level: "warning" })),
    ];
    const items = result.items || [];
    preview.innerHTML = `
      <div class="row small" style="gap:12px">
        <span>总报价：<strong>${result.total_amount == null ? "未识别" : `${money(result.total_amount)} 元`}</strong></span>
        <span>分项 <strong>${num(items.length)}</strong> 条</span>
        <span class="${(result.errors || []).length ? "danger" : ""}">错误 ${num((result.errors || []).length)}</span>
        <span class="muted">提示 ${num((result.warnings || []).length)}</span>
      </div>
      ${issues.length ? `<div class="warn-box" style="margin-top:8px" role="alert"><ul class="small" style="margin:0;padding-left:18px">
        ${issues.slice(0, 20).map((item) => `<li>${item.row ? `第 ${item.row} 行：` : ""}${esc(item.message)}</li>`).join("")}
      </ul></div>` : ""}
      ${items.length ? `<div class="table-scroll" style="margin-top:8px;max-height:260px"><table class="small">
        <thead><tr><th>行</th><th>清单项</th><th>单位</th><th class="num">数量</th><th class="num">单价</th></tr></thead>
        <tbody>${items.slice(0, 200).map((item) => `<tr>
          <td>${num(item.row)}</td><td>${esc(item.name)}</td><td>${esc(item.unit || "—")}</td>
          <td class="num">${item.quantity == null ? "—" : money(item.quantity)}</td>
          <td class="num">${money(item.unit_price)}</td></tr>`).join("")}</tbody>
      </table></div>
      ${items.length > 200 ? `<div class="small muted">仅预览前 200 条。</div>` : ""}` : ""}`;
    commitBtn.disabled = (result.errors || []).length > 0 || (result.total_amount == null && !items.length);
  };

  /* 没有 Excel 时仍可手工录总价（只影响总价，不产生分项） */
  $("#company-manual-quote", modal.root).addEventListener("click", () => {
    modal.close();
    openQuoteEdit(
      { companyId: company.id, companyName: company.company_name, amount: "", amountUpper: "" },
      onDone,
    );
  });

  $("#company-price-validate", modal.root).addEventListener("click", (event) => withBusy(event.currentTarget, async () => {
    try { const result = await upload(true); if (result) renderPreview(result); }
    catch (error) { toast(error.message, "error"); }
  }, "解析中…"));

  commitBtn.addEventListener("click", () => withBusy(commitBtn, async () => {
    try {
      const result = await upload(false);
      if (!result) return;
      if ((result.errors || []).length || result.dry_run) {
        renderPreview(result);
        toast(
          (result.errors || []).length ? "价格文件仍有校验错误，未导入" : "价格文件未导入",
          "error",
        );
        return;
      }
      modal.close();
      toast(`已导入 ${company.company_name} 的价格资料`, "success");
      onDone?.();
    } catch (error) { toast(error.message, "error"); }
  }, "导入中…"));
}

/* 企业的价格资料状态：总价来源 + 清单分项来源。上传过价格 Excel 时以它为准。 */
function priceSummaryHtml(price) {
  if (!price) return "";
  const sourceLabel = { manual: "手工补录", import: "价格 Excel", auto: "自动识别" };
  const total = price.total_amount != null
    ? `${Number(price.total_amount).toLocaleString("zh-CN", { minimumFractionDigits: 2 })} 元（${sourceLabel[price.total_source] || price.total_source || "未知来源"}）`
    : `<span class="muted">未录入总报价</span>`;
  const items = price.item_count
    ? `${num(price.item_count)} 个分项（${sourceLabel[price.item_source] || price.item_source}${price.item_file ? ` · ${esc(price.item_file)}` : ""}）`
    : `<span class="muted">无分项单价</span>`;
  return `<div class="small" style="margin-top:6px">
    <span class="pill ${price.total_source === "import" ? "ok" : price.total_source === "manual" ? "low" : ""}">价格资料</span>
    总价：${total} · 清单：${items}
  </div>`;
}

function bindCompanyDetail(container, company, project) {
  const refresh = () => renderFiles(container, project);
  $("#company-file-upload", container)?.addEventListener("click", () => openUploadModal({
    title: `上传企业文件 · ${company.company_name}`,
    endpoint: `/companies/${company.id}/files`,
    onDone: refresh,
  }));
  $("#company-price-upload", container)?.addEventListener("click", () => openCompanyPriceUpload(company, refresh));
  const confirmBtn = $("#confirm-company", container);
  confirmBtn?.addEventListener("click", () => withBusy(confirmBtn, async () => {
    try { await api(`/companies/${company.id}/confirm`, { method: "POST" }); toast("企业资料已确认", "success"); refresh(); }
    catch (error) { toast(error.message, "error"); }
  }, "确认中…"));
  $("#preview-logical", container)?.addEventListener("click", () => previewLogical(company));
  $("#edit-company", container)?.addEventListener("click", () => openEditCompany(company, refresh));
  $$("[data-parse]", container).forEach((btn) => btn.addEventListener("click", () => parseFile(btn.dataset.parse, refresh)));
  $$("[data-delete-file]", container).forEach((btn) => btn.addEventListener("click", async () => {
    const ok = await confirmDialog({
      title: "删除文件",
      message: `确认删除文件“${btn.dataset.fileName}”？原始文件将标记为失效，历史分析记录不会被覆盖。`,
      confirmLabel: "删除",
      danger: true,
    });
    if (!ok) return;
    try { await api(`/files/${btn.dataset.deleteFile}`, { method: "DELETE" }); toast("文件已删除", "success"); refresh(); }
    catch (error) { toast(error.message, "error"); }
  }));
  const ids = (company.files || []).map((file) => file.id);
  const saveOrder = async (nextIds) => {
    try {
      await api(`/companies/${company.id}/file-order`, { method: "PUT", body: { file_ids: nextIds } });
      toast("文件顺序已保存，逻辑标书已生成新版本", "success");
      refresh();
    } catch (error) { toast(error.message, "error"); }
  };
  const reorder = (fileId, direction) => {
    const index = ids.indexOf(fileId);
    const next = index + direction;
    if (next < 0 || next >= ids.length) return;
    [ids[index], ids[next]] = [ids[next], ids[index]];
    saveOrder([...ids]);
  };
  $$("[data-move-up]", container).forEach((btn) => btn.addEventListener("click", () => reorder(btn.dataset.moveUp, -1)));
  $$("[data-move-down]", container).forEach((btn) => btn.addEventListener("click", () => reorder(btn.dataset.moveDown, 1)));

  let draggedId = null;
  $$("[data-drag-file]", container).forEach((row) => {
    row.addEventListener("dragstart", (event) => {
      draggedId = row.dataset.dragFile;
      row.classList.add("dragging");
      event.dataTransfer.effectAllowed = "move";
    });
    row.addEventListener("dragend", () => {
      draggedId = null;
      row.classList.remove("dragging");
    });
    row.addEventListener("dragover", (event) => event.preventDefault());
    row.addEventListener("drop", (event) => {
      event.preventDefault();
      const targetId = row.dataset.dragFile;
      if (!draggedId || draggedId === targetId) return;
      const nextIds = ids.filter((id) => id !== draggedId);
      nextIds.splice(nextIds.indexOf(targetId), 0, draggedId);
      saveOrder(nextIds);
    });
  });
}

async function parseFile(fileId, refresh) {
  try {
    const result = await api(`/files/${fileId}/parse`, { method: "POST" });
    toast(result.message || "已提交解析任务", "success");
    setTimeout(refresh, 600);
  } catch (error) { toast(error.message, "error"); }
}

function openAddCompany(project, container) {
  const modal = openModal({
    title: "添加投标企业",
    body: `<form id="company-form">
      <div class="form-row"><label for="company-name">企业名称 *</label><input id="company-name" name="company_name" required maxlength="255" /></div>
      <div class="form-row"><label for="company-credit-type">证件类型</label>
        <select id="company-credit-type" name="credit_code_type">
          <option value="uscc">统一社会信用代码（18 位，自动校验）</option>
          <option value="other">其他证件（外国企业等）</option>
        </select>
      </div>
      <div class="form-row"><label for="company-credit">证件编号</label><input id="company-credit" name="credit_code" maxlength="64" placeholder="选择「其他证件」时可不按 18 位格式填写" /></div>
      <div class="form-row"><label for="company-remark">备注</label><textarea id="company-remark" name="remark"></textarea></div>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="company-submit">添加并进入文件管理</button>`,
  });
  const submit = $("#company-submit", modal.root);
  submit.addEventListener("click", () => withBusy(submit, async () => {
    const form = $("#company-form", modal.root);
    const nameInput = $("#company-name", modal.root);
    if (!nameInput.value.trim()) {
      toast("请填写企业名称", "error");
      nameInput.focus();
      return;
    }
    const data = Object.fromEntries(new FormData(form).entries());
    if (!data.credit_code) delete data.credit_code;
    if (!data.remark) delete data.remark;
    try {
      const company = await api(`/projects/${project.id}/companies`, { method: "POST", body: data });
      selectedCompanyByProject[project.id] = company.id;
      modal.close(); toast("企业已添加", "success"); renderFiles(container, project);
    } catch (error) { toast(error.message, "error"); }
  }, "添加中…"));
}

function openEditCompany(company, onDone) {
  const modal = openModal({
    title: `编辑企业资料 · ${company.company_name}`,
    body: `<form id="edit-company-form">
      <div class="form-row"><label for="edit-company-name">企业名称 *</label><input id="edit-company-name" name="company_name" required maxlength="255" value="${esc(company.company_name)}" /></div>
      <div class="form-row"><label for="edit-company-credit-type">证件类型</label>
        <select id="edit-company-credit-type" name="credit_code_type">
          <option value="uscc" ${company.credit_code_type !== "other" ? "selected" : ""}>统一社会信用代码（18 位，自动校验）</option>
          <option value="other" ${company.credit_code_type === "other" ? "selected" : ""}>其他证件（外国企业等）</option>
        </select>
      </div>
      <div class="form-row"><label for="edit-company-credit">证件编号</label><input id="edit-company-credit" name="credit_code" maxlength="64" value="${esc(company.credit_code || "")}" /></div>
      <div class="form-row"><label for="edit-company-remark">备注</label><textarea id="edit-company-remark" name="remark" maxlength="2000">${esc(company.remark || "")}</textarea></div>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="edit-company-submit">保存</button>`,
  });
  const submit = $("#edit-company-submit", modal.root);
  submit.addEventListener("click", () => withBusy(submit, async () => {
    const data = Object.fromEntries(new FormData($("#edit-company-form", modal.root)).entries());
    if (!data.company_name.trim()) { toast("请填写企业名称", "error"); return; }
    data.credit_code = data.credit_code.trim() || null;
    data.remark = data.remark.trim() || null;
    try {
      await api(`/companies/${company.id}`, { method: "PATCH", body: data });
      modal.close();
      toast("企业资料已更新", "success");
      onDone?.();
    } catch (error) { toast(error.message, "error"); }
  }, "保存中…"));
}

async function previewLogical(company) {
  try {
    const tree = await api(`/companies/${company.id}/logical-document?include_pages=true`);
    const items = (tree.items || []).map((item) => `
      <details style="margin-bottom:8px" open>
        <summary><strong>${String(item.sort_order + 1).padStart(2, "0")} ${esc(item.file_name)}</strong>
          <span class="small muted">（${item.page_count} 页，${FILE_STATUS[item.parse_status] || item.parse_status}）</span></summary>
        <div class="small" style="margin:8px 0 0 18px; max-height:160px; overflow:auto">
          ${(item.pages || []).map((page) => `<button type="button" class="link-btn" data-open-file="${esc(item.file_id)}" data-page="${num(page.page_index)}" style="margin-right:10px">第${page.page_index}页</button>`).join("") || `<span class="muted">该文件尚未解析</span>`}
        </div>
      </details>`).join("");
    openModal({
      title: `逻辑标书预览 · ${company.company_name}`,
      wide: true,
      body: `<div class="small muted" style="margin-bottom:10px">版本 v${tree.version_no || "—"} · ${tree.total_pages} 页 · ${LOGICAL_STATUS[tree.status] || tree.status || "—"}</div>
        ${items || `<div class="empty">尚未生成逻辑标书</div>`}`,
    });
  } catch (error) { toast(error.message, "error"); }
}

/* ---------- parse center ---------- */
async function renderParseCenter(container, project) {
  const data = await api(`/projects/${project.id}/parse-center`);
  const counts = data.counts || {};
  const emptyPages = (data.rows || []).reduce((sum, row) => sum + num(row.empty_pages), 0);
  const ocrPages = (data.rows || []).reduce((sum, row) => sum + num(row.ocr_pages), 0);
  const ocrHint = emptyPages > 0 && ocrPages === 0
    ? `<div class="warn-box small" style="margin-bottom:14px" role="alert">
        <strong>${emptyPages} 页未提取到文本</strong>，当前未启用 OCR。
      </div>` : "";
  const rows = data.rows.map((row) => `
    <tr>
      <td>${esc(row.file_name)}<div class="small muted">${row.file_type.toUpperCase()} · v${row.version}</div></td>
      <td>${esc(row.company_name)}</td>
      <td>${row.page_count}</td>
      <td>${row.success_pages > row.page_count ? `<span class="pill warn" title="成功页数大于总页数，可能是历史重复解析数据">${row.success_pages} · 数据异常</span>` : row.success_pages}</td>
      <td>${row.ocr_pages}</td>
      <td>${row.empty_pages}</td>
      <td>${filePill(row.parse_status)}${row.parse_message ? `<div class="small muted">${esc(row.parse_message)}</div>` : ""}</td>
      <td>
        <button class="btn small" data-pages="${row.id}" data-name="${esc(row.file_name)}">查看解析</button>
        ${["pending", "failed", "partial"].includes(row.parse_status) ? `<button class="btn small" data-retry="${row.id}">${row.parse_status === "failed" ? "重试" : "解析"}</button>` : ""}
      </td>
    </tr>`).join("");

  container.innerHTML = `
    <div class="grid cols-auto" style="margin-bottom:14px">
      ${statCard("总文件数", data.total, "database")}
      ${statCard("待解析", num(counts.pending), "clock")}
      ${statCard("解析中", num(counts.parsing), "activity")}
      ${statCard("成功", num(counts.success), "check", "ok")}
      ${statCard("部分成功", num(counts.partial), "alert", "medium")}
      ${statCard("失败", num(counts.failed), "alert", "high")}
    </div>
    ${ocrHint}
    ${data.analysis?.stale_tender_baseline ? `<div class="warn-box" style="margin-bottom:14px" role="alert">
      <div class="row small">
        <span><strong>招标基准已变更：</strong>${esc(data.analysis.stale_tender_baseline.message)}</span>
        <span class="spacer"></span>
        <button class="btn small primary" id="parse-rerun">重新分析</button>
      </div>
    </div>` : ""}
    <div class="card">
      <div class="row" style="margin-bottom:12px">
        <h2 style="margin:0">文件解析</h2>
        <span class="spacer"></span>
        ${["queued", "running"].includes(data.analysis?.status)
          ? `${taskPill(data.analysis.status)}<a class="btn small" href="#/projects/${project.id}?tab=task">查看任务</a>`
          : ""}
        ${canEditProject() ? `<button class="btn primary small" id="parse-all">${icon("scan")}全部解析</button>` : ""}
      </div>
      <table><thead><tr><th>文件名称</th><th>所属企业</th><th>总页数</th><th>成功页数</th><th>OCR页数</th><th>空白页</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="8"><div class="empty">暂无文件</div></td></tr>`}</tbody></table>
    </div>`;

  const parseAllBtn = $("#parse-all");
  parseAllBtn?.addEventListener("click", () => withBusy(parseAllBtn, async () => {
    try { const result = await api(`/projects/${project.id}/parse`, { method: "POST" }); toast(result.message, "success"); setTimeout(() => renderParseCenter(container, project), 1000); }
    catch (error) { toast(error.message, "error"); }
  }, "提交中…"));
  const rerunBtn = $("#parse-rerun", container);
  rerunBtn?.addEventListener("click", () => withBusy(rerunBtn, async () => {
    try {
      const next = await api(`/projects/${project.id}/analysis/rerun`, { method: "POST" });
      toast("已按新招标文件发起分析", "success");
      location.hash = `#/projects/${project.id}?tab=task&task=${next.id}`;
    } catch (error) { toast(error.message, "error"); }
  }, "发起中…"));
  $$("[data-retry]").forEach((btn) => btn.addEventListener("click", () => parseFile(btn.dataset.retry, () => renderParseCenter(container, project))));
  $$("[data-pages]").forEach((btn) => btn.addEventListener("click", () => openPagesModal(btn.dataset.pages, btn.dataset.name)));
  if (Object.keys(counts).some((key) => ["pending", "parsing", "uploading"].includes(key) && counts[key] > 0)) {
    pollTimer = setTimeout(() => renderParseCenter(container, project), 2500);
  }
}

async function openPagesModal(fileId, fileName) {
  const modal = openModal({
    title: `解析结果 · ${fileName}`,
    wide: true,
    body: `<div class="row" style="margin-bottom:10px">
        <button type="button" class="btn small" data-open-file="${esc(fileId)}">打开原始文件</button>
        <span class="small muted">左侧选择页面，右侧查看提取文本；原始 PDF 可在新窗口查看。</span>
      </div>
    <div class="viewer-grid" style="grid-template-columns:200px 1fr">
      <div><div id="page-list" class="check-list"></div></div>
      <div id="page-content" class="viewer-text muted">选择左侧页面查看提取文本</div>
    </div>`,
  });
  const data = await api(`/files/${fileId}/pages`);
  const list = $("#page-list", modal.root);
  list.innerHTML = data.items.map((page) => `
    <button class="btn small" style="justify-content:space-between" data-page="${page.page_index}">
      第 ${page.page_index} 页 ${page.parse_status === "success" ? "✓" : page.parse_status === "empty" ? "空白" : "失败"}
    </button>`).join("") || `<div class="empty">无页面</div>`;
  /* 大文件单页可能有上万个文本块，接口按块分页返回；这里逐批「加载更多」，
     避免一次渲染整页导致浏览器长时间卡死。 */
  let currentPage = null;
  let loadedBlocks = [];
  let blockTotal = 0;
  const renderPageContent = (page) => {
    const content = $("#page-content", modal.root);
    const header = `<div class="small muted" style="margin-bottom:8px">第 ${page.page_index} 页${page.sheet_name ? ` · Sheet: ${esc(page.sheet_name)}` : ""} · ${page.extraction_method === "ocr" ? "OCR" : "原生文本"} · ${page.parse_status} ${page.note ? `· ${esc(page.note)}` : ""}</div>`;
    const truncatedNote = page.page_text_truncated
      ? `<div class="warn-box small" style="margin-bottom:10px">本页共 ${num(page.page_text_total)} 个字符，此处只展开前 ${num((page.page_text || "").length)} 个；完整内容请「打开原始文件」查看。</div>`
      : "";
    const blocksHtml = loadedBlocks.map((block) => `<div style="margin-bottom:12px">${esc(block.content)}</div>`).join("");
    const more = loadedBlocks.length < blockTotal
      ? `<button type="button" class="btn small" id="page-more">加载更多文本块（已加载 ${num(loadedBlocks.length)} / ${num(blockTotal)}）</button>`
      : "";
    content.innerHTML = `${header}${truncatedNote}${blocksHtml || `<div class="muted">该页没有可提取文本</div>`}${more}`;
    $("#page-more", modal.root)?.addEventListener("click", () => loadPage(currentPage, true));
  };
  const loadPage = async (pageIndex, append = false) => {
    if (!append) {
      currentPage = pageIndex;
      loadedBlocks = [];
      blockTotal = 0;
    }
    const content = $("#page-content", modal.root);
    const moreBtn = $("#page-more", modal.root);
    if (moreBtn) { moreBtn.disabled = true; moreBtn.textContent = "加载中…"; }
    else content.innerHTML = "加载中…";
    try {
      const offset = append ? loadedBlocks.length : 0;
      const detail = await api(`/files/${fileId}/pages/${pageIndex}?block_offset=${offset}&block_limit=500`);
      const page = detail.page;
      blockTotal = num(page.block_total, 0);
      loadedBlocks = append ? loadedBlocks.concat(page.blocks || []) : (page.blocks || []);
      renderPageContent(page);
    } catch (error) {
      content.innerHTML = `<div class="error-box">${esc(error.message)}</div>`;
    }
  };
  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-page]");
    if (!button) return;
    loadPage(button.dataset.page, false);
  });
  const first = $("[data-page]", list);
  if (first) first.click();
}

/* ---------- 比对分析：两两比对工作区 ---------- */
async function renderCompare(container, project, options = {}) {
  const overview = await api(`/projects/${project.id}/results/overview`);
  const pairs = overview.pairs || [];
  const staleReasons = overview.stale_reasons || [];

  const companyMap = new Map();
  pairs.forEach((pair) => {
    if (!companyMap.has(pair.company_a_id)) companyMap.set(pair.company_a_id, pair.company_a);
    if (!companyMap.has(pair.company_b_id)) companyMap.set(pair.company_b_id, pair.company_b);
  });
  const companies = [...companyMap.entries()].map(([id, name]) => ({ id, name }));

  container.innerHTML = `
    <div class="card">
      <div class="row">
        <h2 style="margin:0">两两比对</h2>
        <span class="spacer"></span>
        <span class="small muted">共 ${pairs.length} 组</span>
      </div>
      <div class="row cmp-select-row" style="margin-top:12px">
        <select id="cmp-company-a" aria-label="选择企业A" ${companies.length ? "" : "disabled"}></select>
        <span class="muted" aria-hidden="true">${icon("arrow-left-right")}</span>
        <select id="cmp-company-b" aria-label="选择企业B" ${companies.length ? "" : "disabled"}></select>
        <span id="cmp-risk"></span>
        <span class="spacer"></span>
        <div class="row" style="gap:6px">
          <button class="btn small" id="cmp-export" ${pairs.length && !overview.is_stale ? "" : "disabled"} title="${overview.is_stale ? "结果已过期" : "导出本组合 Excel"}">${icon("download")}Excel</button>
          <button class="btn small" id="cmp-export-docx" ${pairs.length && !overview.is_stale ? "" : "disabled"} title="${overview.is_stale ? "结果已过期" : "导出 Word 核查报告"}">${icon("file")}Word</button>
          <button class="btn small primary" id="cmp-export-pdf" ${pairs.length && !overview.is_stale ? "" : "disabled"} title="${overview.is_stale ? "结果已过期" : "导出 PDF 核查报告"}">${icon("file")}PDF</button>
        </div>
      </div>
      <div class="small muted" style="margin-top:8px" id="cmp-hint"></div>
      ${overview.is_stale ? `<div class="warn-box" style="margin-top:12px" role="alert">
        <strong>结果已过期，导出已禁用：</strong>${staleReasons.map(esc).join("；")}。
        <a class="btn small primary" style="margin-left:8px" href="#/projects/${project.id}?tab=task">重新比对</a>
      </div>` : ""}
    </div>
    <div id="cmp-viewer"></div>`;

  const selectA = $("#cmp-company-a", container);
  const selectB = $("#cmp-company-b", container);
  const optionHtml = companies.map((company) => `<option value="${company.id}">${esc(company.name)}</option>`).join("");
  selectA.innerHTML = optionHtml;
  selectB.innerHTML = optionHtml;

  const viewerEl = $("#cmp-viewer", container);
  let currentPairId = null;

  const findPair = (aId, bId) => pairs.find((pair) =>
    (pair.company_a_id === aId && pair.company_b_id === bId)
    || (pair.company_a_id === bId && pair.company_b_id === aId));

  const loadPair = async (pairId, evidenceId) => {
    currentPairId = pairId;
    const pair = pairs.find((item) => item.pair_id === pairId);
    $("#cmp-risk", container).innerHTML = pair ? `综合风险 ${riskPill(pair.overall_risk)}` : "";
    $("#cmp-hint", container).textContent = pair
      ? [
          `加权相似度 ${(num(pair.weighted_similarity) * 100).toFixed(1)}%`,
          `最高相似度 ${(num(pair.max_similarity) * 100).toFixed(1)}%`,
          `相似字符 ${num(pair.matched_chars)}`,
          `文本证据 ${pair.text_count} 条`,
          `人员重复 ${pair.personnel_count} 条`,
          `价格异常 ${pair.price_count} 条`,
          pair.file_count ? `文件指纹 ${pair.file_count} 条` : "",
          pair.metadata_count ? `元数据 ${pair.metadata_count} 条` : "",
        ].filter(Boolean).join(" · ")
      : "";
    if (!pairId) {
      viewerEl.innerHTML = `<div class="card"><div class="empty">请选择两家企业。</div></div>`;
      return;
    }
    viewerEl.innerHTML = `<div class="card"><div class="loading">加载三栏对比…</div></div>`;
    await mountPairViewer(viewerEl, pairId, evidenceId, { embedded: true });
  };

  const onSelectChange = () => {
    const aId = selectA.value;
    const bId = selectB.value;
    if (!aId || !bId) return;
    if (aId === bId) {
      $("#cmp-hint", container).textContent = "请选择两家不同的企业。";
      return;
    }
    const pair = findPair(aId, bId);
    if (!pair) {
      currentPairId = null;
      $("#cmp-risk", container).innerHTML = "";
      $("#cmp-hint", container).textContent = "该企业组合尚未产生分析结果。";
      viewerEl.innerHTML = `<div class="card"><div class="empty">该企业组合尚未产生分析结果。</div></div>`;
      return;
    }
    selectA.value = pair.company_a_id;
    selectB.value = pair.company_b_id;
    loadPair(pair.pair_id);
  };
  selectA.addEventListener("change", onSelectChange);
  selectB.addEventListener("change", onSelectChange);

  const exportBtn = $("#cmp-export", container);
  exportBtn.addEventListener("click", () => withBusy(exportBtn, async () => {
    if (!currentPairId) return toast("请先选择企业组合", "error");
    const pair = pairs.find((item) => item.pair_id === currentPairId);
    try {
      const blob = await api(`/pairs/${currentPairId}/reports/excel`, { blob: true });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${pair ? `${pair.company_a} vs ${pair.company_b}` : "比对证据"}-比对证据.xlsx`;
      document.body.appendChild(link); link.click(); link.remove();
      URL.revokeObjectURL(url);
      toast("本组合证据已导出", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "导出中…"));

  const docxBtn = $("#cmp-export-docx", container);
  docxBtn.addEventListener("click", () => withBusy(docxBtn, async () => {
    if (!currentPairId) return toast("请先选择企业组合", "error");
    const pair = pairs.find((item) => item.pair_id === currentPairId);
    try {
      await downloadDocxReport(project.id, {
        pairId: currentPairId,
        taskId: overview.task?.id,
        filename: `${pair ? `${pair.company_a} vs ${pair.company_b}` : "比对证据"}-正式核查报告.docx`,
      });
      toast("Word 核查报告已导出", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "生成中…"));

  const pdfBtn = $("#cmp-export-pdf", container);
  pdfBtn?.addEventListener("click", () => withBusy(pdfBtn, async () => {
    if (!currentPairId) return toast("请先选择企业组合", "error");
    const pair = pairs.find((item) => item.pair_id === currentPairId);
    try {
      await downloadPdfReport(project.id, {
        pairId: currentPairId,
        taskId: overview.task?.id,
        filename: `${pair ? `${pair.company_a} vs ${pair.company_b}` : "比对证据"}-核查报告.pdf`,
      });
      toast("PDF 核查报告已导出", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "生成中…"));

  const riskRank = { high: 3, medium: 2, low: 1, none: 0 };
  const ranked = pairs.slice().sort((a, b) => (riskRank[b.overall_risk] || 0) - (riskRank[a.overall_risk] || 0));
  const initial = (options.pairId && pairs.find((pair) => pair.pair_id === options.pairId)) || ranked[0];
  if (initial) {
    selectA.value = initial.company_a_id;
    selectB.value = initial.company_b_id;
    await loadPair(initial.pair_id, options.evidenceId);
  } else {
    viewerEl.innerHTML = `<div class="card"><div class="empty">暂无分析结果<a class="btn primary" href="#/projects/${project.id}?tab=task">前往分析任务</a></div></div>`;
  }
}

/* ---------- 分析任务：左栏历史列表 + 右栏详情工作区 ---------- */
async function renderTaskPage(container, project) {
  const tasks = await api(`/projects/${project.id}/tasks`);
  const items = tasks.items || [];
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const requestedTask = params.get("task");
  const activeTask = (requestedTask && items.some((t) => t.id === requestedTask) ? requestedTask : null) || items[0]?.id || null;

  const taskListHtml = items.map((task) => {
    const active = task.id === activeTask;
    return `
      <a class="task-item${active ? " active" : ""}" href="#/projects/${project.id}?tab=task&task=${esc(task.id)}" aria-current="${active ? "page" : "false"}">
        <div class="task-item-top">
          <strong>任务 #${task.task_no}</strong>
          <span class="spacer"></span>
          ${taskPill(task.status)}
        </div>
        <div class="task-item-meta small muted">
          <span>${num(task.company_count)} 家企业</span>
          ${task.algorithm_version ? `<span>· ${esc(task.algorithm_version)}</span>` : ""}
          ${task.is_stale ? `<span class="pill warn task-stale-tag" title="${esc((task.stale_reasons || []).join("；"))}">已过期</span>` : ""}
        </div>
        <div class="task-item-time small muted">${fmtDate(task.created_at)}</div>
      </a>`;
  }).join("");

  const hasRunning = items.some((t) => ["queued", "running"].includes(t.status));

  container.innerHTML = `
    <div class="task-layout">
      <aside class="card task-sidebar" aria-label="历史分析任务">
        <div class="task-sidebar-head">
          <div>
            <h2 style="margin:0">分析任务</h2>
            <div class="small muted">共 ${items.length} 次比对</div>
          </div>
          <button type="button" class="btn small primary" id="task-rerun-new" ${hasRunning ? "disabled" : ""} title="${hasRunning ? "已有任务正在执行中" : "按当前项目文件与最新规则重新发起比对"}">${icon("refresh")}重新比对</button>
        </div>
        <div class="task-list">
          ${taskListHtml || `<div class="empty" style="padding:24px 14px">暂无分析任务</div>`}
        </div>
      </aside>
      <section class="task-main" id="task-detail">
        ${activeTask ? `<div class="card"><div class="loading">加载中…</div></div>` : `<div class="card"><div class="empty">暂无分析任务</div></div>`}
      </section>
    </div>`;

  const rerunNewBtn = $("#task-rerun-new", container);
  rerunNewBtn?.addEventListener("click", () => withBusy(rerunNewBtn, async () => {
    const ok = await confirmDialog({
      title: "重新发起比对分析",
      message: "将按当前项目全部已解析文件、最新报价与检测规则新建分析任务；历史任务与审核记录完整保留。",
      confirmLabel: "开始比对",
    });
    if (!ok) return;
    try {
      const next = await api(`/projects/${project.id}/analysis/rerun`, { method: "POST" });
      toast("已发起新的分析任务", "success");
      location.hash = `#/projects/${project.id}?tab=task&task=${next.id}`;
    } catch (error) { toast(error.message, "error"); }
  }, "发起中…"));

  if (activeTask) await renderTaskDetail($("#task-detail", container), project, activeTask);
}

function ruleVersionLabel(analysisConfig) {
  const versions = (analysisConfig || {}).rule_versions || {};
  const parts = Object.entries(versions).map(([dimension, entry]) => `${RULE_DIM[dimension] || dimension} v${num(entry.version_no)}`);
  return parts.length ? parts.join(" · ") : "—";
}

async function renderTaskDetail(container, project, taskId) {
  const task = await api(`/tasks/${taskId}`);
  const progressRows = Object.entries(task.progress || {}).map(([dimension, entry]) => `
    <div class="task-dim-card">
      <div class="task-dim-head">
        <strong>${DIM[dimension] || dimension}</strong>
        <span class="small muted" data-dim-label="${esc(dimension)}">${dimStatusLabel(entry)}</span>
      </div>
      ${liveProgressBar(entry.done || 0, entry.total || 0, dimension)}
    </div>`).join("");
  const logs = (task.logs || []).map((log) => `<div class="line ${esc(log.level)}">[${fmtDate(log.created_at)}] ${esc(log.message)}</div>`).join("");
  const companyRows = (task.companies || []).map((company) => `
    <div class="task-company-item">
      <div class="task-company-name">${esc(company.company_name)}</div>
      <div class="task-company-meta small muted">
        <span>${num(company.file_count)} 份文件 · ${num(company.total_pages)} 页</span>
        ${company.complete ? `<span class="pill ok">完整解析</span>` : `<span class="pill warn">部分解析</span>`}
      </div>
    </div>`).join("");
  const priceCoverage = task.progress?.price?.coverage || {};
  const priceMissing = priceCoverage.expected > 0 ? Math.max(0, num(priceCoverage.expected) - num(priceCoverage.recognized)) : 0;
  const priceMissingNames = (priceCoverage.missing_companies || []).slice(0, 5).join("、");
  const priceSourceNote = [
    num(priceCoverage.manual_count) ? `人工录入 ${num(priceCoverage.manual_count)} 家` : "",
    num(priceCoverage.auto_count) ? `正文识别 ${num(priceCoverage.auto_count)} 家` : "",
  ].filter(Boolean).join("、");
  const priceCoverageHtml = priceMissing ? `
    <div class="warn-box small task-alert" role="alert">
      <div class="row">
        <span><strong>未识别总报价：</strong>${priceMissing} / ${num(priceCoverage.expected)} 家${priceMissingNames ? `（${esc(priceMissingNames)}）` : ""}</span>
        <span class="spacer"></span>
        <a class="btn tiny" href="#/projects/${task.project_id}?tab=files">前往补录</a>
      </div>
    </div>` : "";
  const staleTender = task.stale_tender_baseline;
  const staleTenderHtml = staleTender ? `
    <div class="warn-box small task-alert" role="alert">
      <div class="row">
        <span><strong>招标基准已变更：</strong>${esc(staleTender.message)}</span>
        <span class="spacer"></span>
        <button class="btn tiny primary" id="rerun-stale-tender">重新分析</button>
      </div>
    </div>` : "";
  const staleQuotes = task.stale_price_quotes || [];
  const staleHtml = staleQuotes.length ? `
    <div class="warn-box small task-alert" role="alert">
      <div class="row">
        <span><strong>报价已变更：</strong>${staleQuotes.length} 家（${staleQuotes.slice(0, 3).map((item) => esc(item.company_name || item.company_id)).join("、")}${staleQuotes.length > 3 ? " 等" : ""}）</span>
        <span class="spacer"></span>
        <a class="btn tiny" href="#/projects/${task.project_id}?tab=price-matrix">价格比对</a>
        <button class="btn tiny primary" id="rerun-stale-quotes">重新分析</button>
      </div>
    </div>` : "";
  const staleTaskReasons = task.stale_reasons || [];
  const staleTaskHtml = task.is_stale && !staleTender && !staleQuotes.length ? `
    <div class="warn-box small task-alert" role="alert">
      <div class="row">
        <span><strong>结果已过期：</strong>${staleTaskReasons.map(esc).join("；")}</span>
      </div>
    </div>` : "";
  const failedPairs = (task.pairs || []).filter((pair) => pair.status === "failed");
  const failedHtml = failedPairs.length ? `
    <div class="warn-box small task-alert">
      <strong>失败的企业组合（${failedPairs.length}）</strong>
      ${failedPairs.map((pair) => `<div class="row small" style="margin-top:6px">
        <span>${esc(pair.company_a)} ↔ ${esc(pair.company_b)}</span>
        <span class="muted">${esc(pair.error_message || "")}</span>
        <span class="spacer"></span>
        <button class="btn tiny" data-retry-pair="${pair.id}">重试组合</button>
      </div>`).join("")}
    </div>` : "";

  const isDone = ["completed", "partial"].includes(task.status);
  const isRunning = ["queued", "running"].includes(task.status);

  container.innerHTML = `
    <div class="card task-detail-card">
      <div class="task-detail-head">
        <div class="row">
          <h2 style="margin:0">任务 #${task.task_no}</h2>
          <span id="live-task-status" aria-live="polite" aria-atomic="true">${taskPill(task.status)}</span>
          ${task.is_stale ? `<span class="pill warn">结果已过期</span>` : ""}
        </div>
        <div class="row">
          ${isRunning ? `<button class="btn small danger" id="cancel-task">取消比对</button>` : ""}
          ${isDone ? `<a class="btn small" href="#/projects/${project.id}?tab=analysis">三栏比对</a>` : ""}
          ${isDone ? `<a class="btn small primary" href="#/projects/${project.id}?tab=results">查看比对总览 →</a>` : ""}
        </div>
      </div>

      <div class="task-kpi-grid" id="live-task-counts" aria-live="polite">
        <div class="task-kpi">
          <span class="small muted">企业组合</span>
          <strong>${num(task.pair_count)} 组</strong>
          <span class="small muted">完成 ${num(task.completed_pair_count)} · 失败 ${num(task.failed_pair_count)}</span>
        </div>
        <div class="task-kpi">
          <span class="small muted">执行时间</span>
          <strong>${fmtDate(task.finished_at || task.created_at)}</strong>
          <span class="small muted">创建于 ${fmtDate(task.created_at)}</span>
        </div>
        <div class="task-kpi">
          <span class="small muted">算法与规则</span>
          <strong class="mono">${esc(task.algorithm_version || "—")}</strong>
          <span class="small muted">${esc(ruleVersionLabel(task.analysis_config))}</span>
        </div>
      </div>

      ${task.error_message ? `<div class="error-box small task-alert">${esc(task.error_message)}</div>` : ""}
      ${staleTenderHtml}
      ${staleHtml}
      ${staleTaskHtml}
      ${priceCoverageHtml}
      ${failedHtml}

      <div class="task-section">
        <div class="row" style="margin-bottom:10px">
          <h3 style="margin:0">维度进度</h3>
          ${priceSourceNote ? `<span class="spacer"></span><span class="small muted">报价来源：${esc(priceSourceNote)}</span>` : ""}
        </div>
        <div class="task-dim-grid">${progressRows || `<div class="empty">暂无进度</div>`}</div>
      </div>

      <div class="grid cols-2 task-section">
        <div>
          <h3>参与企业（${(task.companies || []).length}）</h3>
          <div class="task-company-list">${companyRows || `<div class="muted small">暂无企业</div>`}</div>
        </div>
        <div>
          <h3>执行日志（${(task.logs || []).length}）</h3>
          <div class="log-list task-log-list">${logs || "暂无日志"}</div>
        </div>
      </div>
    </div>`;
  const cancelBtn = $("#cancel-task", container);
  cancelBtn?.addEventListener("click", async () => {
    const ok = await confirmDialog({
      title: "取消分析任务",
      message: "取消后正在执行的比对会停止；已生成的证据会保留，可重新发起分析。",
      confirmLabel: "取消任务",
      danger: true,
    });
    if (!ok) return;
    withBusy(cancelBtn, async () => {
      try { await api(`/projects/${task.project_id}/analysis-tasks/${task.id}/cancel`, { method: "POST" }); toast("任务已取消", "success"); renderTaskDetail(container, project, task.id); }
      catch (error) { toast(error.message, "error"); }
    }, "取消中…");
  });
  /* 过期原因不同（报价 / 招标基准），重跑入口是同一个 */
  const startRerun = (button) => withBusy(button, async () => {
    const ok = await confirmDialog({
      title: "重新分析",
      message: "将基于当前报价、文件与招标基准新建一个分析任务；当前任务的证据与审核记录会完整保留。",
      confirmLabel: "重新分析",
    });
    if (!ok) return;
    try {
      const next = await api(`/projects/${project.id}/analysis/rerun`, { method: "POST" });
      toast("已发起新的分析任务", "success");
      location.hash = `#/projects/${project.id}?tab=task&task=${next.id}`;
    } catch (error) { toast(error.message, "error"); }
  }, "发起中…");
  const rerunBtn = $("#rerun-stale-quotes", container);
  rerunBtn?.addEventListener("click", () => startRerun(rerunBtn));
  const rerunTenderBtn = $("#rerun-stale-tender", container);
  rerunTenderBtn?.addEventListener("click", () => startRerun(rerunTenderBtn));
  $$("[data-retry-pair]", container).forEach((button) => button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await api(`/tasks/${task.id}/pairs/${button.dataset.retryPair}/retry`, { method: "POST" });
      toast("已提交重新执行", "success");
      setTimeout(() => renderTaskDetail(container, project, task.id), 1500);
    } catch (error) { toast(error.message, "error"); button.disabled = false; }
  }));
  /* 实时进度：优先使用 SSE 事件流推送，连接不可用时退回定时轮询 */
  let lastStatus = task.status;
  let sseBroken = false;
  const applySnapshot = (snapshot) => {
    const live = snapshot && snapshot.task;
    if (!live) return;
    /* 事件流推送的是项目最新任务；正在查看旧任务时不据此刷新 */
    if (live.id !== task.id) return;
    const statusNode = $("#live-task-status", container);
    if (statusNode) statusNode.innerHTML = taskPill(live.status);
    const counts = $("#live-task-counts", container);
    if (counts) {
      const firstKpi = $(".task-kpi", counts);
      if (firstKpi) {
        firstKpi.innerHTML = `
          <span class="small muted">企业组合</span>
          <strong>${num(live.pair_count)} 组</strong>
          <span class="small muted">完成 ${num(live.completed_pair_count)} · 失败 ${num(live.failed_pair_count)} · 证据 ${num(live.evidence_count)} 条</span>`;
      }
    }
    Object.entries(live.progress || {}).forEach(([dimension, entry]) => {
      const done = entry.done || 0;
      const total = entry.total || 0;
      const fill = $(`[data-dim-fill="${dimension}"]`, container);
      const count = $(`[data-dim-count="${dimension}"]`, container);
      const label = $(`[data-dim-label="${dimension}"]`, container);
      if (fill) fill.style.width = `${total ? Math.min(100, Math.round((done / total) * 100)) : 0}%`;
      if (fill && fill.parentElement) {
        fill.parentElement.setAttribute("aria-valuenow", String(done));
        fill.parentElement.setAttribute("aria-valuemax", String(total));
      }
      if (count) count.textContent = `${done} / ${total}`;
      if (label) label.textContent = dimStatusLabel(entry);
    });
    if (live.status !== lastStatus) {
      lastStatus = live.status;
      if (["completed", "partial", "failed", "cancelled"].includes(live.status)) {
        renderTaskDetail(container, project, task.id);
      }
    }
  };
  const fallbackPoll = () => {
    if (sseBroken) return;
    sseBroken = true;
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => {
      if (location.hash.includes(`/projects/${project.id}`)) renderTaskDetail(container, project, task.id);
    }, 3000);
  };
  if (location.hash.includes(`/projects/${project.id}`)) {
    openEventStream(project.id, applySnapshot, fallbackPoll);
  }
}

/* ---------- results ---------- */
async function renderResults(container, project) {
  const [data, graph] = await Promise.all([
    api(`/projects/${project.id}/results/overview`),
    // 图谱是增强信息：失败时不阻塞结果页主体
    api(`/projects/${project.id}/risk-graph`).catch(() => null),
  ]);
  if (!data.task) {
    container.innerHTML = `<div class="card empty">还没有完成的分析结果。<a class="btn primary" href="#/projects/${project.id}?tab=task">前往分析任务</a></div>`;
    return;
  }
  const stats = data.stats;
  const priceCoverage = stats.price_coverage || {};
  const priceMissing = priceCoverage.expected > 0 ? Math.max(0, num(priceCoverage.expected) - num(priceCoverage.recognized)) : 0;
  const missingNames = (priceCoverage.missing_companies || []).slice(0, 5).join("、");
  const priceNote = priceMissing
    ? `未识别 ${priceMissing} 家，可在文件管理补录价格`
    : [num(priceCoverage.manual_count) ? `人工 ${num(priceCoverage.manual_count)} 家` : "", num(priceCoverage.auto_count) ? `识别 ${num(priceCoverage.auto_count)} 家` : ""].filter(Boolean).join(" · ");
  const excludedNote = textCountNote(stats);
  const staleReasons = data.stale_reasons || [];
  const staleBanner = data.is_stale ? `
    <div class="warn-box" style="margin-top:16px" role="alert">
      <div class="row small">
        <span><strong>结果已过期：</strong>${staleReasons.map(esc).join("；")}</span>
        <span class="spacer"></span>
        <a class="btn small primary" href="#/projects/${project.id}?tab=task">重新比对</a>
      </div>
    </div>` : "";
  const riskRank = { high: 3, medium: 2, low: 1, none: 0 };
  const evidenceCount = (pair) => num(pair.text_count) + num(pair.personnel_count)
    + num(pair.price_count) + num(pair.file_count) + num(pair.metadata_count);
  const sortedPairs = data.pairs.slice().sort((a, b) =>
    (riskRank[b.overall_risk] || 0) - (riskRank[a.overall_risk] || 0)
    || evidenceCount(b) - evidenceCount(a)
    || num(b.weighted_similarity) - num(a.weighted_similarity)
  );
  const pairRows = sortedPairs.map((pair) => `
    <tr>
      <td class="cell-main"><a href="#/projects/${project.id}?tab=analysis&pair=${pair.pair_id}">${esc(pair.company_a)} ↔ ${esc(pair.company_b)}</a></td>
      <td class="num">${(num(pair.weighted_similarity) * 100).toFixed(1)}%</td>
      <td class="num">${(num(pair.max_similarity) * 100).toFixed(1)}%</td>
      <td class="num">${num(pair.matched_chars)}</td>
      <td class="num">${pair.text_count}</td><td class="num">${pair.personnel_count}</td><td class="num">${pair.price_count}</td>
      <td class="num">${pair.file_count || 0}</td><td class="num">${pair.metadata_count || 0}</td>
      <td class="col-secondary">${riskPill(pair.text_risk)}</td><td class="col-secondary">${riskPill(pair.personnel_risk)}</td><td class="col-secondary">${riskPill(pair.price_risk)}</td><td class="col-secondary">${riskPill(pair.forensic_risk)}</td>
      <td>${riskPill(pair.overall_risk)}</td>
      <td><a class="btn small" href="#/projects/${project.id}?tab=analysis&pair=${pair.pair_id}">三栏查看</a></td>
    </tr>`).join("");

  const priceWarning = priceMissing > 0 ? `
    <div class="warn-box" style="margin-top:16px" role="alert">
      <strong>未识别总报价：</strong>${priceMissing} / ${num(priceCoverage.expected)} 家${missingNames ? `（${esc(missingNames)}${priceMissing > 5 ? " 等" : ""}）` : ""}
    </div>` : "";

  container.innerHTML = `
    <div class="grid cols-5">
      ${statCard("参与企业", stats.participant_count, "users")}
      ${statCard("比对组合", stats.pair_count, "layers")}
      ${statCard("文本相似证据", stats.text_evidence_count, "file", "medium", excludedNote)}
      ${statCard("重复人员", stats.personnel_duplicate_count, "user", "medium")}
      ${statCard("价格异常企业", stats.price_abnormal_company_count, "coins", "high", priceCoverage.expected ? `已识别报价 ${num(priceCoverage.recognized)} / ${num(priceCoverage.expected)} 家${priceNote ? ` · ${priceNote}` : ""}` : "")}
    </div>
    ${priceWarning}
    ${staleBanner}
    ${riskGraphCard(project, graph)}
    <div class="card">
      <h2>企业组合列表</h2>
      <div class="table-scroll">
        <table><thead><tr><th>企业组合</th><th class="num">加权相似度</th><th class="num">最高相似度</th><th class="num">相似字符</th><th class="num">文本证据</th><th class="num">人员重复</th><th class="num">价格异常</th><th class="num">文件指纹</th><th class="num">元数据</th><th class="col-secondary">文本风险</th><th class="col-secondary">人员风险</th><th class="col-secondary">价格风险</th><th class="col-secondary">取证风险</th><th>综合风险</th><th>操作</th></tr></thead>
          <tbody>${pairRows || `<tr><td colspan="15"><div class="empty">暂无结果</div></td></tr>`}</tbody></table>
      </div>
    </div>`;

  bindRiskGraph(container, project, graph);
}

/* ---------- report ---------- */
/* ---------- 价格比对（可视化） ----------
   总价一览 + 「企业 × 清单项」单价矩阵。每个单元格按价格关系着色：
   完全相同（红）、接近（橙）、偏离中位价（紫）、正常同行价（绿）、仅有该家（灰）。
   悬浮显示同项其他企业的价格与原文位置，点击打开原文核对。 */
const PRICE_STATUS = {
  identical: { label: "与其他企业相同", cls: "identical", tone: "high" },
  near: { label: "与其他企业接近", cls: "near", tone: "medium" },
  outlier: { label: "偏离同项中位价", cls: "outlier", tone: "medium" },
  peer: { label: "同行价", cls: "peer", tone: "ok" },
  single: { label: "仅此一家报价", cls: "single", tone: "" },
  missing: { label: "未报价", cls: "missing", tone: "" },
};

const priceText = (value) => Number(value).toLocaleString("zh-CN", {
  minimumFractionDigits: 2, maximumFractionDigits: 4,
});

function priceCellTitle(cell, row, companyName) {
  if (!cell || cell.amount == null) return `${companyName}：未报此分项`;
  const status = PRICE_STATUS[cell.status]?.label || cell.status;
  const peers = (cell.peers || []).filter((value) => value !== cell.amount);
  const lines = [
    `${companyName}：${priceText(cell.amount)} 元`,
    `判定：${status}`,
    `本项中位价：${priceText(row.median)} 元`,
  ];
  if (peers.length) lines.push(`其他企业报价：${peers.map(priceText).join("、")} 元`);
  const source = cell.source || {};
  if (source.file_name) lines.push(`来源：${source.file_name}${source.page_index ? ` 第 ${source.page_index} 页` : ""}`);
  if (source.extraction_method === "ocr") lines.push("（OCR 识别文本）");
  return lines.join("\n");
}

/* 项目级价格异常证据（无企业组合）：报价高度集中、等差分布、尾数异常、
   大小写不一致、分项合价与总价不一致等。此类证据不归属任何企业组合，
   统一在「价格比对」页展示并允许直接审核。 */
function projectPriceEvidenceCard(items) {
  if (!items.length) return "";
  const rows = items.map((item) => {
    const companies = (item.companies || []).filter(Boolean);
    return `<div class="row" style="border:1px solid var(--line);border-radius:var(--radius-sm);padding:10px 12px;gap:8px;flex-wrap:wrap;align-items:center">
      ${riskPill(item.severity)}
      <span class="pill">${esc(subtypeLabel(item.subtype))}</span>
      <span class="pill ${esc(item.review_status || "pending")}">${esc(REVIEW[item.review_status] || item.review_status || "待审核")}</span>
      <span style="flex:1;min-width:220px"><strong>${esc(item.summary || "")}</strong>
        <span class="small muted" style="display:block;margin-top:3px">
          ${item.evidence_code ? `编号 ${esc(item.evidence_code)} · ` : ""}${companies.length ? `涉及企业：${esc(companies.join("、"))} · ` : ""}${fmtDate(item.created_at)}
        </span>
      </span>
      <button type="button" class="btn small" data-price-evidence="${esc(item.id)}">查看详情 / 审核</button>
    </div>`;
  }).join("");
  return `<div class="card" style="margin-bottom:16px">
    <div class="row" style="justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
      <div class="row" style="gap:8px;align-items:center">
        <h2 style="margin:0">项目级价格异常线索</h2>
        <span class="pill warn">${items.length} 条</span>
      </div>
      <span class="small muted">跨企业或单企业报价质量线索，可直接查看详情并审核</span>
    </div>
    <div class="row" style="flex-direction:column;gap:8px;margin-top:12px;align-items:stretch">${rows}</div>
  </div>`;
}

async function openProjectPriceEvidenceModal(evidenceId, project, container) {
  const canReview = state.projectRole === "reviewer" || state.projectRole === "manager";
  const modal = openModal({
    title: "项目级价格异常线索",
    wide: true,
    body: skeletonBlock(4),
  });
  const body = $(".modal-body", modal.root);
  try {
    const evidence = await api(`/evidences/${evidenceId}?include_code=true`);
    const code = evidence.evidence_code
      ? `<div class="small muted mono" style="margin-bottom:8px">证据编号：${esc(evidence.evidence_code)}</div>`
      : "";
    const reviewBlock = canReview
      ? reviewFormHtml(evidence)
      : `<div class="info-box small">当前账号在该项目仅有查看权限，审核需要审批或管理权限。</div>`;
    body.innerHTML = `${code}${evidenceDetailHtml(evidence)}${reviewBlock}`;
    if (canReview) {
      bindReviewForm(modal.root, evidence, async () => {
        modal.close();
        await renderPriceMatrix(container, project);
      });
    }
  } catch (error) {
    body.innerHTML = `<div class="error-box" role="alert">${esc(error.message)}</div>`;
  }
}

function openControlPriceModal(project, current, onSaved) {
  const modal = openModal({
    title: current == null ? "设置招标控制价" : "修改招标控制价",
    body: `<form id="control-price-form">
      <div class="form-row"><label for="control-price-value">招标控制价（元）</label>
        <input id="control-price-value" name="control_price" type="number" min="0" step="0.01" placeholder="留空表示清除控制价" value="${current == null ? "" : esc(current)}" /></div>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="control-price-submit">保存</button>`,
  });
  const form = $("#control-price-form", modal.root);
  const submit = $("#control-price-submit", modal.root);
  const saveControlPrice = () => {
    if (submit.disabled) return;
    return withBusy(submit, async () => {
      const raw = $("#control-price-value", modal.root).value.trim();
      let value = null;
      if (raw !== "") {
        value = Number(raw);
        if (!Number.isFinite(value) || value < 0) {
          toast("招标控制价需为不小于 0 的数字", "error");
          return;
        }
      }
      try {
        await api(`/projects/${project.id}`, { method: "PATCH", body: { control_price: value } });
        project.control_price = value;
        modal.close();
        toast(value == null ? "已清除招标控制价" : "招标控制价已保存", "success");
        onSaved?.();
      } catch (error) { toast(error.message, "error"); }
    }, "保存中…");
  };
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    saveControlPrice();
  });
  submit.addEventListener("click", saveControlPrice);
}

async function renderPriceMatrix(container, project) {
  const money = priceText;
  container.innerHTML = skeletonBlock(5);
  let data;
  let overview = null;
  try {
    [data, overview] = await Promise.all([
      api(`/projects/${project.id}/price-matrix`),
      api(`/projects/${project.id}/results/overview`).catch(() => null),
    ]);
  } catch (error) {
    container.innerHTML = `<div class="error-box" role="alert">${esc(error.message)}</div>`;
    return;
  }
  const summary = data.summary || {};
  const companies = data.companies || [];
  const totals = data.totals || companies;
  const rows = data.rows || [];
  const controlPrice = data.control_price == null ? null : Number(data.control_price);
  const canManage = canEditProject();
  const projectPriceEvidences = (overview?.project_level_evidences || [])
    .filter((item) => item.evidence_type === "price");
  const evidenceCard = projectPriceEvidenceCard(projectPriceEvidences);
  const bindEvidenceCard = () => {
    $$("[data-price-evidence]", container).forEach((button) => button.addEventListener("click", () => {
      openProjectPriceEvidenceModal(button.dataset.priceEvidence, project, container);
    }));
  };
  const openImport = () => window.BidUI.openQuoteImportModal({
    project, api, openModal, toast, withBusy,
    onDone: () => renderPriceMatrix(container, project),
  });
  const importButton = (extra = "") => canManage
    ? `<button type="button" class="btn small primary" id="import-quotes"${extra}>${icon("upload")}批量导入报价</button>`
    : "";

  /* ---------- 顶部 KPI ---------- */
  const quotedCount = summary.quoted_count == null
    ? totals.filter((company) => company.total_amount != null).length
    : Number(summary.quoted_count);
  const totalCompanies = summary.total_companies == null
    ? totals.length
    : Number(summary.total_companies);
  const meanAmount = summary.mean_amount == null ? null : Number(summary.mean_amount);
  const medianAmount = summary.median_amount == null ? null : Number(summary.median_amount);
  const minAmount = summary.min_amount == null ? null : Number(summary.min_amount);
  const maxAmount = summary.max_amount == null ? null : Number(summary.max_amount);
  const closeLow = summary.close_band_low == null ? null : Number(summary.close_band_low);
  const closeHigh = summary.close_band_high == null ? null : Number(summary.close_band_high);
  const cvValue = summary.cv == null ? null : Number(summary.cv);
  const cvThreshold = summary.cv_threshold == null ? 0.05 : Number(summary.cv_threshold);
  const cvIsLow = cvValue != null && cvValue <= cvThreshold;
  const overCount = Number(summary.over_control_count || 0);
  const moneyValue = (value) => value == null ? `<span class="muted">—</span>` : `${money(value)} <small>元</small>`;
  const kpiCard = (label, value, sub = "", iconName = "activity", cls = "") => `<div class="stat price-kpi ${cls}">
    <div class="stat-head"><span class="stat-icon">${icon(iconName)}</span><span class="label">${esc(label)}</span></div>
    <div class="value">${value}</div>
    ${sub ? `<div class="stat-sub">${sub}</div>` : ""}
  </div>`;
  const meanMedianValue = meanAmount == null && medianAmount == null
    ? `<span class="muted">—</span>`
    : `${meanAmount == null ? "—" : money(meanAmount)}<small> / ${medianAmount == null ? "—" : money(medianAmount)}</small>`;
  const controlSub = controlPrice == null
    ? "尚未设置控制价"
    : overCount
      ? `<span class="pill bad">超控制价 ${overCount} 家</span>`
      : quotedCount
        ? `<span class="pill ok">无企业超控制价</span>`
        : "暂无有效报价";
  const kpiHtml = `<div class="price-kpi-grid">
    ${kpiCard("有效报价", `${num(quotedCount)}<small> / ${num(totalCompanies)} 家</small>`, "", "users")}
    ${kpiCard("最低报价", moneyValue(minAmount), "", "arrow-down")}
    ${kpiCard("最高报价", moneyValue(maxAmount), "", "arrow-up")}
    ${kpiCard("均值 / 中位数", meanMedianValue, "", "activity")}
    ${kpiCard(
      "离散系数 CV",
      cvValue == null ? `<span class="muted">—</span>` : `${(cvValue * 100).toFixed(2)}<small>%</small>`,
      cvValue == null
        ? "需至少 2 家报价"
        : cvIsLow
          ? `<span class="pill medium">低于阈值 ${(cvThreshold * 100).toFixed(1)}%</span>`
          : `阈值 ${(cvThreshold * 100).toFixed(1)}%`,
      "layers",
      cvIsLow ? "price-kpi--warn" : ""
    )}
    <div class="stat price-kpi${overCount ? " price-kpi--over" : ""}">
      <div class="stat-head">
        <span class="stat-icon">${icon("coins")}</span><span class="label">招标控制价</span>
        ${canManage ? `<button type="button" class="btn small price-kpi-action" id="edit-control-price">${controlPrice == null ? "设置" : "修改"}</button>` : ""}
      </div>
      <div class="value">${controlPrice == null ? `<span class="muted">未设置</span>` : `${money(controlPrice)} <small>元</small>`}</div>
      <div class="stat-sub">${controlSub}</div>
    </div>
  </div>`;

  /* ---------- 总价对比图：横向条形 + 控制价线 + 均值线 + 接近带 ---------- */
  const plotMax = Math.max(
    ...totals.map((company) => company.total_amount == null ? 0 : Number(company.total_amount)),
    controlPrice == null ? 0 : controlPrice,
    closeHigh == null ? 0 : closeHigh,
    1
  ) * 1.06;
  const pct = (value) => Math.max(0, Math.min(100, (Number(value) / plotMax) * 100));
  let overlayMarkers = "";
  if (meanAmount != null) {
    if (closeLow != null && closeHigh != null) {
      const bandLeft = pct(closeLow);
      const bandHigh = pct(closeHigh);
      overlayMarkers += `<span class="pt-band" style="left:${bandLeft.toFixed(2)}%;width:${Math.max(0, bandHigh - bandLeft).toFixed(2)}%" title="均值 ±1% 接近带：${money(closeLow)} ~ ${money(closeHigh)} 元"></span>`;
    }
    overlayMarkers += `<span class="pt-line pt-line-mean" style="left:${pct(meanAmount).toFixed(2)}%" title="均值 ${money(meanAmount)} 元"><span class="pt-line-label">均值 ${money(meanAmount)}</span></span>`;
  }
  if (controlPrice != null) {
    overlayMarkers += `<span class="pt-line pt-line-control" style="left:${pct(controlPrice).toFixed(2)}%" title="招标控制价 ${money(controlPrice)} 元"><span class="pt-line-label">控制价 ${money(controlPrice)}</span></span>`;
  }
  const totalRowsHtml = totals.map((company, index) => {
    const rowNo = index + 1;
    const amount = company.total_amount;
    const hasAmount = amount != null;
    const width = hasAmount ? Math.max(1.5, pct(amount)) : 0;
    const sourceLabel = company.source_kind === "manual" ? "人工确认"
      : company.source_kind === "import" ? "批量导入"
      : company.source_kind === "auto" ? "自动识别" : "未录入";
    const over = Boolean(company.over_control);
    const rate = company.vs_control_rate == null ? null : Number(company.vs_control_rate);
    const diff = company.vs_control_diff == null ? null : Number(company.vs_control_diff);
    let vsText = "";
    if (controlPrice != null && hasAmount) {
      if (rate != null) {
        const direction = rate > 0 ? "up" : rate < 0 ? "down" : "flat";
        const word = rate > 0 ? "上浮" : rate < 0 ? "下浮" : "持平";
        const diffText = diff == null ? "" : ` · 差额 ${diff >= 0 ? "+" : ""}${money(diff)} 元`;
        vsText = `<span class="pt-rate pt-rate--${direction}" title="较招标控制价${diffText}">${word} ${Math.abs(rate * 100).toFixed(2)}%</span>`;
      } else {
        vsText = `<span class="pt-rate">较控制价 —</span>`;
      }
    }
    const badges = [
      controlPrice != null && hasAmount && over ? `<span class="pill bad">超控制价</span>` : "",
      controlPrice != null && hasAmount && !over ? `<span class="pill ok">未超控制价</span>` : "",
      hasAmount && company.in_close_band ? `<span class="pill low">接近均值</span>` : "",
    ].join("");
    const barTitle = hasAmount
      ? `${company.name}：${money(amount)} 元${controlPrice != null && rate != null ? ` · ${rate > 0 ? "上浮" : rate < 0 ? "下浮" : "持平"} ${Math.abs(rate * 100).toFixed(2)}%` : ""}`
      : `${company.name}：未录入总价`;
    return `
      <div class="pt-name" style="grid-column:1;grid-row:${rowNo}">
        <span class="total-name" title="${esc(company.name)}">${esc(company.name)}</span>
        <span class="pill ${company.source_kind === "manual" ? "ok" : company.needs_confirmation ? "warn" : ""}">${esc(sourceLabel)}${company.needs_confirmation ? " · 待确认" : ""}</span>
      </div>
      <div class="pt-plot" style="grid-column:2;grid-row:${rowNo}">
        ${hasAmount ? `<span class="pt-bar${over ? " pt-bar--over" : ""}" style="width:${width.toFixed(2)}%" title="${esc(barTitle)}"></span>` : ""}
      </div>
      <div class="pt-meta" style="grid-column:3;grid-row:${rowNo}">
        <span class="pt-amount">${hasAmount ? `${money(amount)} 元` : `<span class="muted">未录入</span>`}</span>
        <span class="pt-tags">${vsText}${badges}</span>
      </div>`;
  }).join("");
  const totalChart = totals.length
    ? `<div class="pt-stage">
        <div class="pt-overlay" style="grid-column:2;grid-row:1 / span ${totals.length}">${overlayMarkers}</div>
        ${totalRowsHtml}
      </div>
      <div class="pt-chart-legend small muted">
        <span><i class="pt-swatch pt-swatch-band"></i>均值 ±1% 接近带</span>
        <span><i class="pt-swatch pt-swatch-mean"></i>均值${meanAmount == null ? "" : ` ${money(meanAmount)} 元`}</span>
        <span><i class="pt-swatch pt-swatch-control"></i>招标控制价${controlPrice == null ? "" : ` ${money(controlPrice)} 元`}</span>
        <span><i class="pt-swatch pt-swatch-over"></i>超控制价</span>
      </div>`
    : `<div class="empty">暂无企业报价</div>`;
  const taskLabel = data.task
    ? `任务 #${num(data.task.task_no)} · ${TASK_STATUS[data.task.status] || data.task.status}`
    : "价格 Excel 数据";

  /* ---------- 尾数分布卡片（原生 SVG） ---------- */
  const tailCard = `<div class="card" style="margin-top:16px">
    <div class="row" style="justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
      <h2 style="margin:0">报价尾数分布</h2>
    </div>
    <div id="tail-distribution" class="tail-root"></div>
  </div>`;

  /* ---------- 逐项单价矩阵 + 快速筛选 ---------- */
  const companyById = new Map(companies.map((company) => [company.id, company]));
  const matrixHeader = companies.map((company) => `<th class="pm-company">${esc(company.name)}</th>`).join("");
  let matrixFilter = "all";
  let matrixQuery = "";
  const matrixRowHtml = (row) => {
    const cells = (row.cells || []).map((cell) => {
      const info = PRICE_STATUS[cell.status] || PRICE_STATUS.missing;
      const company = companyById.get(cell.company_id);
      const name = company ? company.name : "";
      if (cell.amount == null) {
        return `<td class="pm-cell pm-missing" title="${esc(priceCellTitle(cell, row, name))}"><span class="pm-dash">—</span></td>`;
      }
      const fileId = cell.source?.file_id || "";
      const pageIdx = num(cell.source?.page_index) || 1;
      const openAttrs = fileId ? ` data-open-file="${esc(fileId)}" data-page="${pageIdx}" role="button" tabindex="0"` : "";
      return `<td class="pm-cell pm-${info.cls}${fileId ? " pm-cell--clickable" : ""}"${openAttrs} title="${esc(priceCellTitle(cell, row, name))}${fileId ? "\n点击打开原件定位" : ""}">
        <span class="pm-amount">${money(cell.amount)}</span>
        <span class="pm-dot" aria-hidden="true"></span>
      </td>`;
    }).join("");
    return `<tr>
      <th scope="row" class="pm-item">
        <span class="pm-item-name">${esc(row.name)}</span>
        <span class="pm-item-meta">中位 ${money(row.median)} · ${num(row.peer_count)} 家</span>
      </th>
      ${cells}
    </tr>`;
  };
  const rowMatches = (row) => {
    if (matrixQuery && !String(row.name || "").toLowerCase().includes(matrixQuery)) return false;
    if (matrixFilter === "all") return true;
    const statuses = new Set((row.cells || []).map((cell) => cell.status));
    if (matrixFilter === "abnormal") return ["identical", "near", "outlier"].some((status) => statuses.has(status));
    return statuses.has(matrixFilter);
  };
  const matrixTotalItems = summary.total_items == null ? rows.length : Number(summary.total_items);
  const filterPills = [
    ["all", "全部"],
    ["abnormal", "仅异常项"],
    ["identical", "只看雷同"],
    ["near", "只看接近"],
    ["outlier", "只看离群"],
  ].map(([key, label]) => `<button type="button" class="pill pm-filter-pill${key === "all" ? " active" : ""}" data-matrix-filter="${key}" aria-pressed="${key === "all"}">${label}</button>`).join("");
  const matrixCard = `<div class="card" style="margin-top:16px">
    <div class="row" style="justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
      <div class="row" style="gap:10px;flex-wrap:wrap;align-items:center">
        <h2 style="margin:0">逐项单价矩阵</h2>
        <span class="small muted">${num(matrixTotalItems)} 项 · 雷同 ${num(summary.identical_item_count)} · 离群 ${num(summary.outlier_item_count)}</span>
      </div>
      <div class="pm-legend">
        ${Object.entries(PRICE_STATUS).filter(([key]) => key !== "missing").map(([key, item]) =>
          `<span class="pm-legend-item"><i class="pm-swatch pm-${item.cls}"></i>${esc(item.label)}</span>`).join("")}
      </div>
    </div>
    ${rows.length ? `
      <div class="pm-toolbar">
        <div class="pm-filter-pills" role="group" aria-label="清单项快速筛选">${filterPills}</div>
        <label class="pm-search">
          <span class="pm-search-icon">${icon("search")}</span>
          <input id="matrix-search" type="search" placeholder="搜索清单项名称" autocomplete="off" aria-label="搜索清单项名称" />
        </label>
        <span class="small muted" id="matrix-showing">显示 ${num(rows.length)} / ${num(rows.length)} 项</span>
      </div>
      <div class="pm-scroll" style="margin-top:12px">
        <table class="pm-table">
          <thead><tr><th class="pm-item">清单项</th>${matrixHeader}</tr></thead>
          <tbody id="matrix-body"></tbody>
        </table>
      </div>` : `
      <div class="empty">${esc(data.reason || "暂无可比较的逐项单价。")}</div>
      <div class="row" style="justify-content:center;gap:8px;margin-top:8px">
        <a class="btn small" href="#/projects/${project.id}?tab=task">查看分析任务</a>
        <a class="btn small" href="#/projects/${project.id}?tab=files">去文件管理上传价格 Excel</a>
      </div>`}
  </div>`;

  container.innerHTML = `${evidenceCard}
    ${kpiHtml}
    <div class="card" style="margin-top:16px">
      <div class="row" style="justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div class="row" style="gap:10px;flex-wrap:wrap;align-items:center">
          <h2 style="margin:0">总价对比</h2>
        </div>
        <div class="row" style="gap:10px">
          ${importButton()}
          <div class="small muted">${esc(taskLabel)}</div>
        </div>
      </div>
      <div style="margin-top:14px">${totalChart}</div>
    </div>
    ${tailCard}
    ${matrixCard}`;

  $("#edit-control-price", container)?.addEventListener("click", () => {
    openControlPriceModal(project, controlPrice, () => renderPriceMatrix(container, project));
  });
  $("#import-quotes", container)?.addEventListener("click", openImport);
  bindEvidenceCard();
  window.BidUI?.priceCharts?.renderTailDistribution(
    $("#tail-distribution", container),
    data.tail_distribution || {}
  );
  if (rows.length) {
    const matrixBody = $("#matrix-body", container);
    const showing = $("#matrix-showing", container);
    const renderMatrixRows = () => {
      const filtered = rows.filter(rowMatches);
      matrixBody.innerHTML = filtered.length
        ? filtered.map(matrixRowHtml).join("")
        : `<tr><td colspan="${companies.length + 1}"><div class="empty">没有符合筛选条件的清单项</div></td></tr>`;
      if (showing) showing.textContent = `显示 ${filtered.length} / ${rows.length} 项`;
    };
    renderMatrixRows();
    $$("[data-matrix-filter]", container).forEach((button) => button.addEventListener("click", () => {
      matrixFilter = button.dataset.matrixFilter || "all";
      $$("[data-matrix-filter]", container).forEach((item) => {
        const active = item === button;
        item.classList.toggle("active", active);
        item.setAttribute("aria-pressed", String(active));
      });
      renderMatrixRows();
    }));
    $("#matrix-search", container)?.addEventListener("input", (event) => {
      matrixQuery = event.target.value.trim().toLowerCase();
      renderMatrixRows();
    });
  }
}

function openQuoteEdit({ companyId, companyName, amount, amountUpper }, onDone) {
  const modal = openModal({
    title: `${amount ? "修改" : "补录"}报价 · ${companyName}`,
    body: `<form id="quote-form">
      <div class="form-row"><label for="quote-amount">投标总报价（元）*</label><input id="quote-amount" name="amount" type="number" step="0.01" min="0.01" required value="${esc(amount)}" /></div>
      <div class="form-row"><label for="quote-upper">大写金额</label><input id="quote-upper" name="amount_upper" maxlength="128" value="${esc(amountUpper)}" placeholder="可选，用于校验大小写是否一致" /></div>
      <div class="form-row"><label for="quote-remark">备注</label><textarea id="quote-remark" name="remark" maxlength="2000" placeholder="来源、报价文件页码等"></textarea></div>
    </form>`,
    footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="quote-submit">保存</button>`,
  });
  $("#quote-submit", modal.root).addEventListener("click", async (event) => {
    const button = event.currentTarget;
    await withBusy(button, async () => {
      const form = $("#quote-form", modal.root);
      const data = Object.fromEntries(new FormData(form).entries());
      if (!data.amount || Number(data.amount) <= 0) { toast("请填写大于 0 的报价", "error"); return; }
      try {
        await api(`/companies/${companyId}/quote`, { method: "PUT", body: {
          amount: Number(data.amount),
          amount_upper: data.amount_upper || null,
          remark: data.remark || null,
        } });
        modal.close();
        toast("报价已保存", "success");
        onDone?.();
      } catch (error) { toast(error.message, "error"); }
    });
  });
}

async function renderReport(container, project) {
  const data = await api(`/projects/${project.id}/results/overview`);
  const stats = data.stats || {};
  const task = data.task;
  const staleReasons = data.stale_reasons || [];
  const priceCoverage = stats.price_coverage || {};
  const priceMissing = priceCoverage.expected > 0 ? Math.max(0, num(priceCoverage.expected) - num(priceCoverage.recognized)) : 0;
  container.innerHTML = `
    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:14px">
        <div class="row">
          <h2 style="margin:0">分析报告</h2>
          ${task ? `<span class="small muted">任务 #${task.task_no} · ${TASK_STATUS[task.status] || task.status} · ${esc(task.algorithm_version)}</span>` : ""}
        </div>
        <div class="row" style="gap:8px">
          <input type="text" id="pdf-watermark-input" class="pdf-watermark-input" maxlength="60" placeholder="PDF 水印（可选）" aria-label="PDF 水印文字" />
          <button class="btn small" id="download-report" ${task && !data.is_stale ? "" : "disabled"}>${icon("download")}Excel</button>
          <button class="btn small" id="download-docx" ${task && !data.is_stale ? "" : "disabled"} title="${data.is_stale ? "结果已过期" : ""}">${icon("file")}Word</button>
          <button class="btn small primary" id="download-pdf" ${task && !data.is_stale ? "" : "disabled"} title="${data.is_stale ? "结果已过期" : ""}">${icon("file")}PDF 核查报告</button>
        </div>
      </div>
      ${!task ? `<div class="warn-box small">暂无可导出的分析结果</div>` : ""}
      ${data.is_stale ? `<div class="warn-box small" style="margin-bottom:14px" role="alert">
        <div class="row">
          <span><strong>结果已过期：</strong>${staleReasons.map(esc).join("；")}</span>
          <span class="spacer"></span>
          <a class="btn tiny primary" href="#/projects/${project.id}?tab=task">重新比对</a>
        </div>
      </div>` : ""}
      ${priceMissing ? `<div class="warn-box small" style="margin-bottom:14px" role="alert"><strong>价格未全覆盖：</strong>${priceMissing} 家未识别总报价</div>` : ""}
      <div class="grid cols-4">
        ${statCard("参与企业", num(stats.participant_count), "users")}
        ${statCard("比对组合", num(stats.pair_count), "layers")}
        ${statCard("文本相似证据", num(stats.text_evidence_count), "file", "medium", textCountNote(stats))}
        ${statCard("待审核", num(stats.pending_review_count), "clock", num(stats.pending_review_count) ? "high" : "")}
      </div>
    </div>
    <div class="card">
      <h2>历史分析任务</h2>
      <div class="table-scroll">
        <table><thead><tr><th>任务</th><th>状态</th><th>企业数</th><th>创建时间</th><th>完成时间</th><th class="col-secondary">算法版本</th></tr></thead>
          <tbody>${(data.tasks || []).map((t) => `<tr><td>#${t.task_no}</td><td>${taskPill(t.status)}${t.is_stale ? ` <span class="pill warn" title="${esc((t.stale_reasons || []).join("；"))}">过期</span>` : ""}</td><td>${t.company_count}</td><td>${fmtDate(t.created_at)}</td><td>${fmtDate(t.finished_at)}</td><td class="mono col-secondary">${esc(t.algorithm_version)}</td></tr>`).join("") || `<tr><td colspan="6"><div class="empty">暂无任务</div></td></tr>`}</tbody></table>
      </div>
    </div>`;
  const downloadBtn = $("#download-report", container);
  downloadBtn?.addEventListener("click", () => withBusy(downloadBtn, async () => {
    if (data.is_stale) { toast("结果已过期，请重新比对后再导出", "error"); return; }
    try {
      const blob = await api(`/projects/${project.id}/reports/excel`, { blob: true });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url; link.download = `${project.project_name}-分析报告.xlsx`;
      document.body.appendChild(link); link.click(); link.remove();
      URL.revokeObjectURL(url);
      toast("报告已导出", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "生成中…"));

  const docxDownloadBtn = $("#download-docx", container);
  docxDownloadBtn?.addEventListener("click", () => withBusy(docxDownloadBtn, async () => {
    if (data.is_stale) { toast("结果已过期，请重新比对后再导出", "error"); return; }
    try {
      await downloadDocxReport(project.id, {
        taskId: task?.id,
        filename: `${project.project_name}-正式核查报告.docx`,
      });
      toast("Word 核查报告已导出", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "生成中…"));

  const pdfDownloadBtn = $("#download-pdf", container);
  pdfDownloadBtn?.addEventListener("click", () => withBusy(pdfDownloadBtn, async () => {
    if (data.is_stale) { toast("结果已过期，请重新比对后再导出", "error"); return; }
    const watermark = $("#pdf-watermark-input", container)?.value || "";
    try {
      await downloadPdfReport(project.id, {
        taskId: task?.id,
        watermark,
        filename: `${project.project_name}-正式核查报告.pdf`,
      });
      toast("PDF 核查报告已导出", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "生成中…"));
}

/* ---------- 三栏证据查看器：左中两列展示证据片段，右列展示分析信息 ---------- */
/* 证据筛选条件提到模块级：切换企业组合后仍保留，避免审核员每组重设一次 */
let evidenceFilterState = { review: "", severity: "", tender: "", clusterLeadOnly: false, queue: "" };

/* 上下文展示参数：与后端 app/services/evidence_context.py 保持一致 */
const CONTEXT_DEFAULT = { before: 100, after: 100 };
const CONTEXT_STEP = 200;

/* 某一侧用于展示的来源信息：优先用证据对照里的定位，缺失时回退到来源记录 */
function sidePayloadOf(evidence, side) {
  const payload = evidence.sides?.[side];
  if (payload && (payload.segments || []).length) return payload;
  const fallback = side === "a" ? evidence.source_a : evidence.source_b;
  return { ...(fallback || {}), segments: [] };
}

/* 命中片段 + 前后文的分段渲染：相似绿色、差异橙色、上下文灰色 */
function sideSegmentsHtml(payload) {
  const segments = payload?.segments || [];
  if (!segments.length) {
    const snippet = payload?.snippet || "";
    return `<div class="muted small">${snippet ? esc(snippet) : "该证据没有提供此侧原文位置。"}</div>`;
  }
  const parts = [];
  let lastPage = null;
  segments.forEach((segment) => {
    if (segment.page_index && segment.page_index !== lastPage) {
      parts.push(`<span class="ev-page">第 ${segment.page_index} 页</span>`);
      lastPage = segment.page_index;
    }
    const text = esc(segment.text);
    if (segment.kind === "match") parts.push(`<mark class="ev-match">${text}</mark>`);
    else if (segment.kind === "diff") parts.push(`<span class="ev-diff">${text}</span>`);
    else parts.push(`<span class="ev-ctx">${text}</span>`);
  });
  return `<div class="ev-text">${parts.join("")}</div>`;
}

/* 来源信息行：投标人、文件、页码、章节 */
function sideSourceLine(payload, fallbackName) {
  const name = payload?.company_name || fallbackName || "—";
  const file = payload?.file_name || "—";
  const pageStart = payload?.page_start || payload?.page_index;
  const pageEnd = payload?.page_end || payload?.page_index;
  // 文件级证据定位到整份文件，没有具体页码，不显示「第 — 页」
  const pageLabel = payload?.locator_precision === "file"
    ? ""
    : pageStart && pageEnd && pageEnd !== pageStart
      ? `第 ${pageStart}-${pageEnd} 页`
      : `第 ${pageStart ?? "—"} 页`;
  const printed = payload?.printed_page_number ? `（印刷页码 ${esc(payload.printed_page_number)}）` : "";
  // 解析期 section_path 更准确；没有时才退回分块阶段推断的 chapter/section，
  // 避免同一章节路径在定位行里重复出现两次。
  const chapter = payload?.section_path
    ? ""
    : [payload?.chapter, payload?.section].filter(Boolean).join(" / ");
  const parts = [esc(name), esc(file)];
  if (payload?.sheet_name) parts.push(`Sheet: ${esc(payload.sheet_name)}`);
  if (pageLabel || printed) parts.push(`${pageLabel}${printed}`);
  if (payload?.file_version > 1) parts.push(`第 ${payload.file_version} 版`);
  if (chapter) parts.push(esc(chapter));
  if (payload?.section_path) parts.push(esc(payload.section_path));
  return parts.join(" · ");
}

/* ---------- 文件级取证证据：元数据 / 文件指纹 / 图片 / 修订标识 ---------- */

/* 文档元数据的统一展示顺序：A/B 两侧按同一顺序排列，审核员可横向对照。
   只展示供人阅读的属性，图片指纹、修订标识数组属于内部取证数据，不在属性清单里展开。 */
const META_FIELD_ORDER = [
  "author", "last_modified_by", "company",
  "pdf_id", "xmp_document_id", "xmp_instance_id",
  "creator", "producer", "creation_date", "modification_date",
  "title", "subject",
];
const META_FIELD_LABELS = {
  author: "作者",
  last_modified_by: "最后修改人",
  company: "公司/单位",
  pdf_id: "PDF 文档 ID",
  xmp_document_id: "XMP 文档 ID",
  xmp_instance_id: "XMP 实例 ID",
  creator: "创建工具（Creator）",
  producer: "生成工具（Producer）",
  creation_date: "创建时间",
  modification_date: "修改时间",
  title: "文档标题",
  subject: "主题",
};
const META_FIELD_WEIGHTS = {
  pdf_id: 3, xmp_document_id: 3, xmp_instance_id: 3,
  author: 2, last_modified_by: 2, company: 2,
  producer: 1, creator: 1,
};
const META_FIELD_EXPLAIN = {
  pdf_id: "导出 PDF 时生成的唯一内部编号，仅从同一底稿导出才会相同。",
  xmp_document_id: "写入 PDF 扩展信息（XMP）的文档唯一编号，通常随文件另存保留。",
  xmp_instance_id: "XMP 记录的实例编号，同一底稿反复另存或导出时可能保留。",
  author: "Word/WPS 记录的文档创建者名称。",
  last_modified_by: "最后一次保存文档的编辑者名称。",
  company: "文档属性中填写的公司/单位名称。",
  creator: "创建原文档所用的软件环境（Creator）。",
  producer: "导出 PDF 所用的软件或库（Producer）。",
};
const META_MONO_FIELDS = new Set([
  "pdf_id", "xmp_document_id", "xmp_instance_id", "creation_date", "modification_date",
]);
const META_INTERNAL_KEYS = new Set(["images", "image_count", "rsid_ids", "rsid_trace_ids"]);

function metaFieldText(value) {
  if (value === null || value === undefined || typeof value === "object") return "";
  return String(value).trim();
}

function metaVisibleKeys(metaA, metaB) {
  const keys = [...META_FIELD_ORDER];
  [metaA, metaB].forEach((meta) => {
    Object.keys(meta || {}).forEach((key) => {
      if (META_INTERNAL_KEYS.has(key) || keys.includes(key)) return;
      keys.push(key);
    });
  });
  return keys.filter((key) => metaFieldText(metaA?.[key]) || metaFieldText(metaB?.[key]));
}

/* 单侧元数据属性清单：命中共同字段的行高亮并带「一致」徽章 */
function metadataCompareListHtml(metaA, metaB, side, sharedFields) {
  const sharedKeys = new Set(Object.keys(sharedFields || {}));
  const keys = metaVisibleKeys(metaA, metaB);
  if (!keys.length) {
    return `<div class="meta-empty small muted">该文件未提取到可供对照的文档元数据属性。</div>`;
  }
  const meta = side === "a" ? metaA : metaB;
  let matchedCount = 0;
  const rows = keys.map((key) => {
    const value = metaFieldText(meta?.[key]);
    const matched = sharedKeys.has(key) && Boolean(value);
    if (matched) matchedCount += 1;
    const label = META_FIELD_LABELS[key] || key;
    const valueClass = [
      "meta-row-value",
      META_MONO_FIELDS.has(key) ? "mono meta-break" : "",
      matched ? "meta-row-value--match" : "",
      value ? "" : "is-empty",
    ].filter(Boolean).join(" ");
    return `<li class="meta-row${matched ? " meta-row--match" : ""}">
      <div class="meta-row-label">
        <span>${esc(label)}</span>
        ${matched ? `<span class="meta-badge">一致</span>` : ""}
      </div>
      <div class="${valueClass}">${value ? esc(value) : "—"}</div>
    </li>`;
  }).join("");
  return `<ul class="meta-compare-list">${rows}</ul>
    <div class="meta-compare-foot small muted">共 ${keys.length} 项属性${matchedCount ? `，<strong>${matchedCount} 项与对方一致</strong>` : "，本侧无一致属性"}</div>`;
}

function metaCompareHeadHtml(payload, fallbackName, extra = "") {
  const fileName = payload?.file_name || fallbackName || "—";
  return `<div class="meta-compare-head">
    <span class="meta-compare-file">${icon("file")}${esc(fileName)}</span>
    ${extra}
  </div>`;
}

/* 其余 metadata 子类型：没有原文片段时展示核心结构化摘要，避免只剩一句「文件级证据」 */
function forensicFallbackHtml(item, payload, info, side) {
  const subtype = item.subtype || item.evidence_subtype || "";
  const fileName = payload?.file_name || (side === "a" ? info.file_a_name : info.file_b_name) || "—";
  const lines = [];
  if (subtype === "shared_contact") {
    lines.push(`共用联系方式：<span class="mono meta-break">${esc(info.value || "—")}</span>`);
  } else if (subtype === "unusual_duration_match") {
    lines.push(`相同工期：<strong>${esc(info.value || "—")}</strong>`);
  } else if (subtype === "role_roster_match") {
    const roster = info.roster || {};
    const pairs = Object.entries(roster).map(([role, name]) => `${esc(role)}：${esc(name)}`);
    lines.push(pairs.length ? `一致岗位：${pairs.join("；")}` : "一致岗位：—");
  } else if (subtype === "structure_similarity") {
    const comparison = info.comparison || {};
    lines.push(`章节标题同序 ${num(comparison.title_common)} 个 · 表格骨架一致 ${num(comparison.table_pairs)} 张 · 图片顺序一致 ${num(comparison.image_run)} 张`);
  } else if (subtype === "shared_anomaly") {
    lines.push(`非规范写法：<strong>${esc(info.term || "—")}</strong>（应为「${esc(info.correction || "")}」）`);
  } else if (subtype === "identical_file") {
    lines.push(`字节内容 100% 一致 · SHA-256 <span class="mono meta-break">${esc(info.file_hash || "—")}</span>`);
  } else {
    const summary = info.summary || item.summary || "";
    lines.push(summary ? esc(summary) : `<span class="muted">${esc(subtypeLabel(subtype) || "文件级证据")}</span>`);
  }
  return `<div class="meta-compare-card">
    ${metaCompareHeadHtml(payload, fileName)}
    ${lines.map((line) => `<div class="meta-row-value small">${line}</div>`).join("")}
  </div>`;
}

/* 文件级取证证据在某一侧的对照展示 */
function forensicSideBodyHtml(item, side, payload, data) {
  const subtype = item.subtype || item.evidence_subtype || "";
  const info = data || {};
  if (item.evidence_type === "metadata" && subtype === "shared_metadata") {
    const metaA = info.metadata_a || {};
    const metaB = info.metadata_b || {};
    if (Object.keys(metaA).length || Object.keys(metaB).length) {
      const fileFallback = side === "a" ? info.file_a_name : info.file_b_name;
      return `<div class="meta-compare-card">
        ${metaCompareHeadHtml(payload, fileFallback)}
        ${metadataCompareListHtml(metaA, metaB, side, info.shared_fields || {})}
      </div>`;
    }
    return forensicFallbackHtml(item, payload, info, side);
  }
  if (item.evidence_type === "file" || subtype === "identical_file") {
    const fileName = payload?.file_name || (side === "a" ? info.file_a_name : info.file_b_name) || "—";
    const hash = info.file_hash || payload?.file_hash || "";
    return `<div class="meta-compare-card meta-file-card">
      ${metaCompareHeadHtml(payload, fileName)}
      <div class="meta-hash-line">
        <span class="pill high">字节内容 100% 一致</span>
        <span class="meta-hash-tag">SHA-256</span>
        <span class="mono meta-hash">${esc(hash || "—")}</span>
      </div>
      <div class="meta-compare-foot small muted">两份文件的原始字节完全相同，文件指纹一致。</div>
    </div>`;
  }
  if (item.evidence_type === "metadata" && subtype === "shared_image") {
    const fileFallback = side === "a" ? info.file_a_name : info.file_b_name;
    const images = info.images || [];
    const rows = images.map((match, index) => {
      const img = side === "a" ? match.image_a : match.image_b;
      if (!img) return "";
      const identical = Boolean(match.identical);
      const width = num(img.width);
      const height = num(img.height);
      const hash = img.sha256 || "";
      const shortHash = hash ? `${hash.slice(0, 24)}${hash.length > 24 ? "…" : ""}` : "—";
      return `<li class="meta-image-row">
        <div class="meta-row-label">
          <span>命中图片 ${index + 1}</span>
          <span class="pill ${identical ? "high" : "medium"}">${identical ? "完全相同" : "高度相似"}</span>
        </div>
        <div class="meta-row-value small">
          ${width && height ? `${width}×${height} 像素 · ` : ""}SHA-256
          <span class="mono meta-break" title="${esc(hash)}">${esc(shortHash)}</span>
        </div>
      </li>`;
    }).join("");
    return `<div class="meta-compare-card">
      ${metaCompareHeadHtml(payload, fileFallback, `<span class="small muted">命中 ${num(info.match_count, images.length)} 张</span>`)}
      ${rows ? `<ul class="meta-compare-list">${rows}</ul>` : `<div class="meta-empty small muted">本侧未提供图片指纹明细。</div>`}
      <div class="meta-compare-foot small muted">同一张图片出现在两份文件中，可能是公章、证书扫描件或业绩截图被直接复用。</div>
    </div>`;
  }
  if (item.evidence_type === "metadata" && subtype === "shared_rsid") {
    const fileFallback = side === "a" ? info.file_a_name : info.file_b_name;
    const count = num(info.shared_count);
    const trace = num(info.shared_trace_count);
    const overlap = num(info.overlap_ratio) * 100;
    return `<div class="meta-compare-card">
      ${metaCompareHeadHtml(payload, fileFallback)}
      <div class="meta-stats-row">
        <span class="meta-stat">共有编辑会话标识 <strong>${count}</strong> 个</span>
        <span class="meta-stat">其中真实编辑痕迹 <strong>${trace}</strong> 个</span>
        ${info.overlap_ratio != null ? `<span class="meta-stat">重合率 <strong>${overlap.toFixed(1)}%</strong></span>` : ""}
      </div>
      <div class="meta-compare-note small muted">两份 Word 文档保留了相同的内部编辑会话编号，通常来自同一份底稿另存改名。</div>
    </div>`;
  }
  // 其余 metadata 子类型：有原文片段时仍保留片段对照
  if ((payload?.segments || []).length || payload?.snippet) {
    return sideSegmentsHtml(payload);
  }
  return forensicFallbackHtml(item, payload, info, side);
}

/* 一条证据在某一侧的对照卡片 */
function evidenceCardHtml(item, side, index, fallbackName, activeId, forensicData) {
  const payload = item.sides?.[side];
  const group = item.group_size > 1
    ? `<span class="ev-group">第 ${item.group_index}/${item.group_size} 处相似片段</span>`
    : "";
  const contextState = item.context_state?.[side] || {};
  const expanded = (contextState.before || CONTEXT_DEFAULT.before) > CONTEXT_DEFAULT.before
    || (contextState.after || CONTEXT_DEFAULT.after) > CONTEXT_DEFAULT.after;
  // 文件指纹与元数据证据只描述文件本身，没有「片段」可对照，
  // 改为展示两侧各自的文件属性、指纹或匹配明细，便于横向比较。
  const fileLevel = item.evidence_type === "file" || item.evidence_type === "metadata";
  const bodyHtml = fileLevel
    ? forensicSideBodyHtml(item, side, payload, forensicData)
    : sideSegmentsHtml(payload);
  /* 仅 PDF 原件支持同源内嵌预览；页码取证据定位到的页。 */
  const pdfPage = payload?.file_type === "pdf"
    ? (num(payload.page_index) || num(payload.page_start) || 1)
    : 0;
  const previewAction = pdfPage
    ? `<button type="button" class="btn tiny" data-pdf-preview="${pdfPage}" data-label="原件第 ${pdfPage} 页" aria-expanded="false">${icon("file")}原件第 ${pdfPage} 页</button>`
    : "";
  return `
    <article class="ev-card${item.id === activeId ? " active" : ""}" data-evidence-id="${esc(item.id)}" data-side="${side}">
      <header class="ev-card-head">
        <span class="ev-seq">证据 ${index + 1}</span>
        ${group}
        <span class="spacer"></span>
        ${item.evidence_type === "text"
          ? `<span class="small muted">${textEvidenceMetric(item)}</span>`
          : `<span class="pill ${esc(item.severity)}">${RISK[item.severity] || "无"}</span>`}
      </header>
      <div class="ev-source small muted">${sideSourceLine(payload, fallbackName)}</div>
      ${bodyHtml}
      <div class="ev-actions">
        <div class="ev-actions-group">
          <button type="button" class="btn tiny" data-expand="before"${payload?.has_more_before ? "" : " disabled"}>展开前文</button>
          <button type="button" class="btn tiny" data-expand="after"${payload?.has_more_after ? "" : " disabled"}>展开后文</button>
          ${expanded ? `<button type="button" class="btn tiny ghost" data-expand="collapse">收起</button>` : ""}
        </div>
        <div class="ev-actions-group">
          <button type="button" class="btn tiny" data-original>${icon("file")}完整原文</button>
          ${previewAction}
        </div>
      </div>
      <div class="ev-pdf-panel" hidden></div>
    </article>`;
}

async function mountPairViewer(container, pairId, evidenceId, options = {}) {
  const embedded = Boolean(options.embedded);
  const meta = await api(`/pairs/${pairId}`);
  const pair = meta.pair;
  const pairStaleReasons = meta.stale_reasons || [];
  const view = {
    type: "text",
    review: evidenceFilterState.review,
    severity: evidenceFilterState.severity,
    tender: evidenceFilterState.tender,
    clusterLeadOnly: evidenceFilterState.clusterLeadOnly,
    queue: evidenceFilterState.queue,
    page: 1,
    pageSize: 20,
    total: 0,
    items: [],
    counts: meta.counts || {},
    breakdown: meta.count_breakdown || {},
    currentId: evidenceId || null,
  };
  /* 深链进入时按证据类型切换标签页 */
  if (view.currentId) {
    try {
      const linked = await api(`/evidences/${view.currentId}`);
      if (linked.evidence_type && TYPE[linked.evidence_type]) view.type = linked.evidence_type;
    } catch (error) {
      view.currentId = null;
    }
  }

  const standaloneHead = embedded ? "" : `
      <div class="row viewer-pair-head">
        <strong>${esc(pair.company_a)} ↔ ${esc(pair.company_b)}</strong>
        ${riskPill(pair.overall_risk)}
        <span class="small muted">加权相似度 ${(num(pair.weighted_similarity) * 100).toFixed(1)}% · 最高 ${(num(pair.max_similarity) * 100).toFixed(1)}% · 相似字符 ${num(pair.matched_chars)}</span>
      </div>`;
  const standaloneStale = !embedded && meta.is_stale ? `<div class="warn-box small" style="margin-top:10px" role="alert">
        <strong>结果已过期（只读）：</strong>${pairStaleReasons.map(esc).join("；")}。导出已禁用，请重新比对。
      </div>` : "";

  container.innerHTML = `
    <div class="card viewer-toolbar${embedded ? " viewer-toolbar--compact" : ""}">
      ${standaloneHead}
      <div class="row viewer-filter-row">
        <select id="ev-filter-queue" aria-label="按审核队列筛选证据">
          <option value="">全部队列</option>
          <option value="pending" ${view.queue === "pending" ? "selected" : ""}>仅待审核</option>
          <option value="reviewed" ${view.queue === "reviewed" ? "selected" : ""}>仅已审核</option>
        </select>
        <select id="ev-filter-review" aria-label="按审核结论筛选证据"><option value="">全部审核结论</option>${Object.entries(REVIEW).map(([v, l]) => `<option value="${v}" ${view.review === v ? "selected" : ""}>${l}</option>`).join("")}</select>
        <select id="ev-filter-severity" aria-label="按风险等级筛选证据"><option value="">全部风险</option>${Object.entries(RISK).map(([v, l]) => `<option value="${v}" ${view.severity === v ? "selected" : ""}>${l}</option>`).join("")}</select>
        <select id="ev-filter-tender" aria-label="按招标文件命中情况筛选">
          <option value="">全部内容</option>
          <option value="hit" ${view.tender === "hit" ? "selected" : ""}>命中招标说明</option>
          <option value="template" ${view.tender === "template" ? "selected" : ""}>批次共同模板</option>
          <option value="effective" ${view.tender === "effective" ? "selected" : ""}>有效内容（两类都不命中）</option>
        </select>
        <label class="small viewer-checkbox">
          <input type="checkbox" id="ev-cluster-lead" ${view.clusterLeadOnly ? "checked" : ""} /> 按线索折叠
        </label>
        <span class="spacer"></span>
        <button type="button" class="btn small" id="viewer-focus" aria-pressed="false" title="收起侧边栏与右栏清单，专注对照两侧原文">${icon("eye")}专注阅读</button>
      </div>
      <div class="viewer-meta-line">
        <div class="small muted" id="count-note" aria-live="polite"></div>
      </div>
      ${standaloneStale}
    </div>
    <div class="tabs" id="evidence-tabs" role="tablist" aria-label="证据类型">
      ${Object.entries(TYPE).map(([type, label]) => `<button type="button" class="tab ${type === view.type ? "active" : ""}" role="tab" aria-selected="${type === view.type}" data-type="${type}">${label}（${view.counts[type] || 0}）</button>`).join("")}
    </div>
    <div class="viewer-grid">
      <div class="viewer-col" id="viewer-a">
        <div class="col-head"><div class="title">${esc(pair.company_a)}</div><div class="file" id="side-a-count"></div></div>
        <div class="viewer-body" id="side-a-body"></div>
      </div>
      <div class="viewer-col" id="viewer-b">
        <div class="col-head"><div class="title">${esc(pair.company_b)}</div><div class="file" id="side-b-count"></div></div>
        <div class="viewer-body" id="side-b-body"></div>
      </div>
      <div class="viewer-col evidence-col">
        <div class="col-head">
          <div class="row" style="justify-content:space-between">
            <div class="title">证据清单与分析</div>
            <span class="small muted mono" title="键盘快捷键">J/K · E · F</span>
          </div>
          <div class="file" id="evidence-count"></div>
        </div>
        <div class="viewer-body">
          <div class="ev-batch-bar" id="ev-batch-bar">
            <label class="small" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" id="ev-batch-all" aria-label="全选当前列表证据" />
              <span id="ev-batch-count">批量审核</span>
            </label>
            <span class="spacer"></span>
            <button type="button" class="btn tiny primary" data-batch-status="confirmed" disabled>确认</button>
            <button type="button" class="btn tiny" data-batch-status="excluded" disabled>排除</button>
            <button type="button" class="btn tiny" data-batch-status="undecided" disabled>待定</button>
            <button type="button" class="btn tiny ghost" id="ev-batch-clear" hidden>清空</button>
          </div>
          <div class="evidence-list" id="evidence-list"></div>
          <div id="ev-more" class="ev-more"></div>
          <div id="evidence-detail" class="detail-block"><div class="muted small">请选择一条证据</div></div>
        </div>
      </div>
    </div>`;

  const listEl = $("#evidence-list", container);
  const detailEl = $("#evidence-detail", container);
  const bodyA = $("#side-a-body", container);
  const bodyB = $("#side-b-body", container);
  let batchCtrl = null;
  /* 文件级证据的两侧明细（metadata_a / metadata_b / images 等）只随详情接口返回，
     三栏左/中列需要这些字段，因此进入视图时按需补取一次并缓存。 */
  const forensicDataCache = new Map();
  const hydrateForensicData = async (items) => {
    const targets = items.filter((item) => (
      (item.evidence_type === "file" || item.evidence_type === "metadata")
      && !forensicDataCache.has(item.id)
    ));
    if (!targets.length) return;
    await Promise.all(targets.map(async (item) => {
      try {
        const detail = await api(`/evidences/${item.id}`);
        forensicDataCache.set(item.id, detail.evidence_data || {});
      } catch (_) {
        forensicDataCache.set(item.id, {});
      }
    }));
  };

  const renderTabs = () => {
    $$("#evidence-tabs [data-type]", container).forEach((tab) => {
      const active = tab.dataset.type === view.type;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", String(active));
      tab.textContent = `${TYPE[tab.dataset.type] || tab.dataset.type}（${view.counts[tab.dataset.type] || 0}）`;
    });
  };

  const renderList = () => {
    $("#evidence-count", container).textContent = view.items.length === view.total
      ? `${view.total} 条证据`
      : `${view.items.length} / ${view.total} 条（已筛选）`;
    listEl.innerHTML = view.items.map((item) => `
      <div class="evidence-item review-${esc(item.review_status)} ${item.excluded_by_tender ? "tender-hit" : ""} ${item.id === view.currentId ? "active" : ""}"
        data-evidence-id="${esc(item.id)}" role="button" tabindex="0" aria-pressed="${item.id === view.currentId}" aria-label="查看证据：${esc(item.summary)}">
        <div class="row">
          <input type="checkbox" class="ev-select-box" data-select-id="${esc(item.id)}" aria-label="勾选证据" />
          ${item.evidence_type === "text"
          ? `<span class="small muted">${textEvidenceMetric(item)}</span>`
          : `<span class="pill ${esc(item.severity)}">${RISK[item.severity] || "无"}</span>`}
          <span class="small muted">${esc(subtypeLabel(item.subtype))}</span><span class="spacer"></span>
          <span class="pill">${REVIEW[item.review_status] || item.review_status}</span></div>
        ${item.evidence_type === "text" ? textEvidenceFlags(item) : ""}
        <div class="summary">${esc(item.summary)}</div>
        ${item.cluster_size > 1 ? `<div class="meta"><span class="flag">线索 · ${num(item.cluster_size)} 处命中</span>${item.cluster_index ? ` 第 ${num(item.cluster_index)}/${num(item.cluster_size)}` : ""}</div>` : ""}
      </div>`).join("") || `<div class="empty" style="padding:18px">没有符合筛选条件的证据</div>`;
    batchCtrl?.bindListCheckboxes();
    if (view.items.length < view.total) {
      const more = document.createElement("button");
      more.type = "button";
      more.className = "btn small block";
      more.id = "ev-load-more";
      more.textContent = `加载更多证据（还有 ${view.total - view.items.length} 条）`;
      more.addEventListener("click", () => loadItems(false));
      $("#ev-more", container).innerHTML = "";
      $("#ev-more", container).appendChild(more);
    } else {
      $("#ev-more", container).innerHTML = "";
    }
    $$("[data-evidence-id]", listEl).forEach((el) => {
      el.addEventListener("click", () => selectEvidence(el.dataset.evidenceId));
      el.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          selectEvidence(el.dataset.evidenceId);
        }
      });
    });
  };

  /* 下一个待审证据：审核是条队列，审完一条要能直接进下一条 */
  const nextPendingId = (fromId = view.currentId) => {
    const queue = view.items;
    const start = queue.findIndex((item) => item.id === fromId);
    for (let step = 1; step <= queue.length; step += 1) {
      const item = queue[(start + step) % queue.length];
      if (item && item.id !== fromId && item.review_status === "pending") return item.id;
    }
    return null;
  };

  /* 审核后把焦点交还清单，键盘用户不会掉回 body */
  const focusEvidenceItem = (id) => {
    const node = listEl.querySelector(`[data-evidence-id="${id}"]`);
    if (node) node.focus({ preventScroll: false });
  };

  const renderColumn = (side) => {
    const body = side === "a" ? bodyA : bodyB;
    const fallbackName = side === "a" ? pair.company_a : pair.company_b;
    const keepScroll = body.scrollTop;
    body.innerHTML = view.items.map((item, index) =>
      evidenceCardHtml(item, side, index, fallbackName, view.currentId, forensicDataCache.get(item.id))).join("")
      || `<div class="empty">该类型暂无符合条件的证据</div>`;
    $$(`[data-evidence-id]`, body).forEach((card) => {
      card.addEventListener("click", (event) => {
        if (event.target.closest("button")) return;
        selectEvidence(card.dataset.evidenceId);
      });
    });
    $$("[data-expand]", body).forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        expandContext(card_owner(button), side, button.dataset.expand);
      });
    });
    $$("[data-original]", body).forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        openOriginal(card_owner(button), side);
      });
    });
    $$("[data-pdf-preview]", body).forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        togglePdfPreview(button, side);
      });
    });
    // 重绘后保持原来的阅读位置
    body.scrollTop = keepScroll;
  };

  /* 找到按钮所属的证据卡片 */
  const card_owner = (button) => button.closest("[data-evidence-id]")?.dataset.evidenceId;

  const renderColumns = () => {
    renderColumn("a");
    renderColumn("b");
    $("#side-a-count", container).textContent = `${view.items.length} 条证据片段`;
    $("#side-b-count", container).textContent = `${view.items.length} 条证据片段`;
  };

  const highlightActive = () => {
    $$(".ev-card", container).forEach((card) => {
      card.classList.toggle("active", card.dataset.evidenceId === view.currentId);
    });
    $$(".evidence-item", listEl).forEach((item) => {
      const active = item.dataset.evidenceId === view.currentId;
      item.classList.toggle("active", active);
      item.setAttribute("aria-pressed", String(active));
    });
  };

  const scrollToEvidence = (evidenceId) => {
    $$(".ev-card", container).forEach((card) => {
      if (card.dataset.evidenceId !== evidenceId) return;
      const body = card.parentElement;
      const top = card.getBoundingClientRect().top - body.getBoundingClientRect().top;
      body.scrollTo({ top: body.scrollTop + top - 8, behavior: "smooth" });
    });
  };

  const selectEvidence = async (id) => {
    view.currentId = id;
    highlightActive();
    scrollToEvidence(id);
    detailEl.innerHTML = skeletonBlock(4);
    try {
      const evidence = await api(`/evidences/${id}`);
      const cached = forensicDataCache.get(id);
      if (evidence.evidence_data && (!cached || !Object.keys(cached).length)) {
        forensicDataCache.set(id, evidence.evidence_data);
        renderColumns();
        highlightActive();
      }
      renderDetail(evidence);
    } catch (error) {
      detailEl.innerHTML = `<div class="error-box">${esc(error.message)}</div>
        <button class="btn small" id="evidence-retry">重试</button>`;
      $("#evidence-retry", detailEl)?.addEventListener("click", () => selectEvidence(id));
    }
  };

  const renderDetail = (evidence) => {
    detailEl.innerHTML = evidenceDetailHtml(evidence) + clusterMembersHtml(evidence) + reviewFormHtml(evidence);
    bindClusterReview(detailEl, evidence, {
      select: (id) => selectEvidence(id),
      refresh: async () => {
        await loadItems(true);
        const refreshed = await api(`/evidences/${evidence.id}`);
        renderDetail(refreshed);
      },
    });
    bindReviewForm(detailEl, evidence, async () => {
      const refreshed = await api(`/evidences/${evidence.id}`);
      const index = view.items.findIndex((item) => item.id === refreshed.id);
      if (index >= 0) {
        view.items[index] = {
          ...view.items[index],
          review_status: refreshed.review_status,
        };
      }
      renderList();
      renderTabs();
      renderDetail(refreshed);
      focusEvidenceItem(evidence.id);
    });
    const jump = nextPendingId(evidence.id);
    const jumpBtn = $("#review-next", detailEl);
    if (jumpBtn) {
      jumpBtn.disabled = !jump;
      jumpBtn.textContent = jump ? "下一条待审核 →" : "队列已审完";
      jumpBtn.addEventListener("click", () => { if (jump) selectEvidence(jump); });
    }
  };

  /* 展开 / 收起某一侧的上下文：只请求当前证据所需的文本范围 */
  const expandContext = async (evidenceId, side, direction) => {
    const item = view.items.find((entry) => entry.id === evidenceId);
    if (!item) return;
    const state = item.context_state?.[side] || { ...CONTEXT_DEFAULT };
    const next = { ...state };
    if (direction === "before") next.before += CONTEXT_STEP;
    else if (direction === "after") next.after += CONTEXT_STEP;
    else next.before = CONTEXT_DEFAULT.before, next.after = CONTEXT_DEFAULT.after;
    item.context_state = { ...(item.context_state || {}), [side]: next };
    const body = side === "a" ? bodyA : bodyB;
    const card = $(`[data-evidence-id="${evidenceId}"]`, body);
    const button = $("[data-expand]", card);
    if (button) {
      button.disabled = true;
      button.textContent = "加载中…";
    }
    try {
      const data = await api(`/evidences/${evidenceId}/context?side=${side}&before=${next.before}&after=${next.after}`);
      item.sides = { ...item.sides, [side]: data.side_payload };
      renderColumn(side);
      highlightActive();
    } catch (error) {
      toast(error.message, "error");
      renderColumn(side);
    }
  };

  /* PDF 原件页内嵌预览：每次展开都重新签发短期票据，避免票据长期留在 DOM。 */
  const togglePdfPreview = async (button, side) => {
    const card = button.closest("[data-evidence-id]");
    const panel = card ? $(".ev-pdf-panel", card) : null;
    if (!panel) return;
    if (!panel.hidden) {
      panel.hidden = true;
      panel.innerHTML = "";
      button.setAttribute("aria-expanded", "false");
      button.textContent = button.dataset.label || "预览原件";
      return;
    }
    const item = view.items.find((entry) => entry.id === card.dataset.evidenceId);
    const payload = item?.sides?.[side];
    const fileId = payload?.file_id;
    if (!fileId) {
      toast("该证据没有关联的原始文件", "error");
      return;
    }
    const page = num(button.dataset.pdfPreview) || 1;
    panel.hidden = false;
    button.setAttribute("aria-expanded", "true");
    button.textContent = "关闭原件预览";
    panel.innerHTML = `<div class="loading">正在加载原件预览…</div>`;
    try {
      const { ticket } = await api(`/files/${fileId}/ticket`, { method: "POST" });
      const ticketParam = `ticket=${encodeURIComponent(ticket)}`;
      panel.innerHTML = `
        <div class="ev-pdf-toolbar">
          <span class="small muted">${esc(payload.file_name || "原件")} · 第 ${page} 页</span>
          <span class="spacer"></span>
          <a class="btn tiny" href="${API}/files/${fileId}/download?${ticketParam}" rel="noopener">下载原文</a>
        </div>
        <div class="original-frame ev-pdf-frame">
          <iframe src="${API}/files/${fileId}/preview?${ticketParam}#page=${page}" title="${esc(payload.file_name || "PDF 原件")} 第 ${page} 页"></iframe>
        </div>`;
    } catch (error) {
      panel.innerHTML = `<div class="error-box">${esc(error.message)}</div>`;
    }
  };

  /* 查看完整原文：按需加载对应文件并定位到证据所在页 */
  const openOriginal = async (evidenceId, side) => {
    const item = view.items.find((entry) => entry.id === evidenceId);
    const payload = item?.sides?.[side];
    const fileId = payload?.file_id;
    if (!fileId) {
      toast("该证据没有关联的原始文件", "error");
      return;
    }
    const page = payload.page_start || payload.page_index || 1;
    const title = `${payload.file_name || "原始文件"} · 第 ${page} 页`;
    let rawUrl;
    try {
      const { ticket } = await api(`/files/${fileId}/ticket`, { method: "POST" });
      rawUrl = `${API}/files/${fileId}/content?ticket=${encodeURIComponent(ticket)}`;
    } catch (error) {
      toast(error.message, "error");
      return;
    }
    const toolbar = `<div class="original-bar">
        <span class="small muted">${esc(payload.company_name || "")} · ${esc(payload.file_name || "")} · 第 ${page} 页</span>
        <span class="spacer"></span>
        <a class="btn tiny" href="${rawUrl}#page=${page}" target="_blank" rel="noopener">${icon("external")}在新标签页打开</a>
      </div>`;
    if (payload.file_type === "pdf") {
      const url = `${rawUrl}#page=${page}`;
      openModal({
        title,
        wide: true,
        body: `${toolbar}<div class="original-frame"><iframe src="${url}" title="${esc(payload.file_name || "原始文件")}"></iframe></div>`,
      });
      return;
    }
    const modal = openModal({
      title,
      wide: true,
      body: `${toolbar}<div class="loading">加载原文…</div>`,
    });
    const bodyEl = $(".modal-body", modal.root);
    try {
      const ranges = payload.ranges || [];
      const pages = [];
      const firstPage = payload.page_start || page;
      const lastPage = Math.max(firstPage, payload.page_end || page);
      for (let index = firstPage; index <= lastPage; index += 1) pages.push(index);
      /* 每页只取前若干块：超大文本页一次拉全会让浏览器长时间卡住，
         超出部分提示用「打开原始文件 / 新标签页」查看。 */
      const details = await Promise.all(
        pages.map((index) => api(`/files/${fileId}/pages/${index}?block_offset=0&block_limit=800`)),
      );
      bodyEl.innerHTML = details.map((detail) => {
        const truncated = detail.page.has_more_blocks
          ? `<div class="warn-box small" style="margin:8px 0">此页文本块较多，仅显示前 ${num((detail.page.blocks || []).length)} / ${num(detail.page.block_total)} 块；完整内容请在新标签页打开原始文件。</div>`
          : "";
        const blocks = (detail.page.blocks || []).map((block) => {
          const hits = ranges
            .filter((range) => range.block_id === block.id)
            .map((range) => ({
              start: Math.max(0, Math.min(range.start || 0, block.content.length)),
              end: Math.max(0, Math.min(range.end || block.content.length, block.content.length)),
            }))
            .filter((range) => range.end > range.start)
            .sort((a, b) => a.start - b.start);
          if (!hits.length) return `<div class="original-block">${esc(block.content)}</div>`;
          let cursor = 0;
          let marked = "";
          for (const hit of hits) {
            const start = Math.max(cursor, hit.start);
            marked += esc(block.content.slice(cursor, start));
            marked += `<mark>${esc(block.content.slice(start, hit.end))}</mark>`;
            cursor = Math.max(cursor, hit.end);
          }
          marked += esc(block.content.slice(cursor));
          return `<div class="original-block">${marked}</div>`;
        }).join("");
        return `<div class="small muted" style="margin:10px 0 6px">第 ${detail.page.page_index} 页</div>${truncated}${blocks || `<div class="muted">该页没有文本</div>`}`;
      }).join("");
    } catch (error) {
      bodyEl.innerHTML = `<div class="error-box">${esc(error.message)}</div>`;
    }
  };

  const loadItems = async (reset = true) => {
    const params = new URLSearchParams();
    params.set("page", String(view.page));
    params.set("page_size", String(view.pageSize));
    if (view.type) params.set("evidence_type", view.type);
    if (view.review) params.set("review_status", view.review);
    if (view.severity) params.set("severity", view.severity);
    if (view.tender) params.set("tender", view.tender);
    if (view.clusterLeadOnly) params.set("cluster_lead_only", "true");
    if (view.queue) params.set("review_queue", view.queue);
    const button = $("#ev-load-more", listEl);
    if (button) {
      button.disabled = true;
      button.textContent = "加载中…";
    }
    try {
      const data = await api(`/pairs/${pairId}/evidences?${params.toString()}`);
      view.counts = data.counts || view.counts;
      view.total = data.total || 0;
      view.items = reset ? (data.items || []) : [...view.items, ...(data.items || [])];
      await hydrateForensicData(view.items);
      const note = $("#count-note", container);
      if (note) {
        const breakdown = view.breakdown?.[view.type];
        if (breakdown) {
          const templatePart = breakdown.excluded_by_template
            ? `，批次共同模板 ${breakdown.excluded_by_template} 条`
            : "";
          note.textContent = `本组合${TYPE[view.type] || view.type}：识别 ${breakdown.identified} 条，命中招标公共内容已排除 ${breakdown.excluded_by_tender} 条${templatePart}，有效 ${breakdown.effective} 条；当前筛选显示 ${view.total} 条。`;
        } else {
          note.textContent = `本组合${TYPE[view.type] || view.type}：共 ${view.total} 条。`;
        }
      }
      renderTabs();
      renderList();
      renderColumns();
      if (view.currentId && view.items.some((item) => item.id === view.currentId)) {
        highlightActive();
        scrollToEvidence(view.currentId);
      }
    } catch (error) {
      toast(error.message, "error");
    }
  };

  const applyFilters = async () => {
    view.review = $("#ev-filter-review", container).value;
    view.severity = $("#ev-filter-severity", container).value;
    view.tender = $("#ev-filter-tender", container).value;
    view.queue = $("#ev-filter-queue", container).value;
    view.clusterLeadOnly = $("#ev-cluster-lead", container).checked;
    evidenceFilterState = {
      review: view.review, severity: view.severity, tender: view.tender,
      queue: view.queue, clusterLeadOnly: view.clusterLeadOnly,
    };
    view.page = 1;
    await loadItems(true);
    if (view.currentId && !view.items.some((item) => item.id === view.currentId)) {
      view.currentId = null;
      detailEl.innerHTML = `<div class="muted small">当前证据已被筛选条件排除，请重新选择证据。</div>`;
    }
  };

  $("#ev-filter-review", container).addEventListener("change", applyFilters);
  $("#ev-filter-severity", container).addEventListener("change", applyFilters);
  $("#ev-filter-tender", container).addEventListener("change", applyFilters);
  $("#ev-filter-queue", container).addEventListener("change", applyFilters);
  $("#ev-cluster-lead", container).addEventListener("change", applyFilters);

  /* 专注阅读：同时隐藏侧边栏与右栏，把整屏宽度让给两侧原文对照 */
  const focusBtn = $("#viewer-focus", container);
  const toggleFocusMode = () => {
    const grid = $(".viewer-grid", container);
    if (!grid || !focusBtn) return;
    const active = grid.classList.toggle("focus");
    document.body.classList.toggle("viewer-focus-mode", active);
    focusBtn.classList.toggle("primary", active);
    focusBtn.setAttribute("aria-pressed", String(active));
    focusBtn.innerHTML = active ? `${icon("eye-off")}退出专注` : `${icon("eye")}专注阅读`;
  };
  focusBtn?.addEventListener("click", toggleFocusMode);

  batchCtrl = window.BidUI.attachViewerBatchAndKeys?.({
    container,
    getItems: () => view.items,
    getCurrentId: () => view.currentId,
    selectEvidence: (id) => selectEvidence(id),
    toggleFocus: toggleFocusMode,
    api,
    openModal,
    toast,
    withBusy,
    onBatchDone: async () => {
      await loadItems(true);
      if (view.currentId) {
        const refreshed = await api(`/evidences/${view.currentId}`).catch(() => null);
        if (refreshed) renderDetail(refreshed);
      }
    },
  });

  $$("#evidence-tabs [data-type]", container).forEach((tab) => tab.addEventListener("click", async () => {
    view.type = tab.dataset.type;
    view.page = 1;
    view.currentId = null;
    detailEl.innerHTML = `<div class="muted small">请选择一条证据</div>`;
    renderTabs();
    await loadItems(true);
  }));

  /* 双侧滚动同步：两侧证据顺序一致，滚动一侧时另一侧跟随 */
  let suppressScroll = false;
  const syncScroll = (from, to) => {
    if (suppressScroll) {
      suppressScroll = false;
      return;
    }
    const cards = $$(".ev-card", from);
    if (!cards.length) return;
    const fromRect = from.getBoundingClientRect();
    // 找到当前视口顶部所在的那条证据
    let index = 0;
    let found = false;
    let current = null;
    cards.forEach((card, position) => {
      if (!found && card.getBoundingClientRect().bottom > fromRect.top + 4) {
        index = position;
        current = card;
        found = true;
      }
    });
    if (!current) current = cards[cards.length - 1];
    const target = $$(".ev-card", to)[index];
    if (!target) return;
    // 目标列里同一条证据保持相同的相对位置
    const offset = current.getBoundingClientRect().top - fromRect.top;
    const delta = target.getBoundingClientRect().top - to.getBoundingClientRect().top - offset;
    if (Math.abs(delta) < 1) return;
    suppressScroll = true;
    to.scrollTop += delta;
    window.setTimeout(() => { suppressScroll = false; }, 150);
  };
  bodyA.addEventListener("scroll", () => syncScroll(bodyA, bodyB), { passive: true });
  bodyB.addEventListener("scroll", () => syncScroll(bodyB, bodyA), { passive: true });

  await loadItems(true);
  if (view.currentId) {
    highlightActive();
    scrollToEvidence(view.currentId);
    await selectEvidence(view.currentId);
  }
}

/* 金额展示：单价保留 4 位、汇总金额 2 位，避免长小数把表格撑破 */
function priceAmountText(value, digits = 2) {
  return Number(value || 0).toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

/* 价格证据的结构化详情：三栏详情与结果页详情弹窗共用，
   避免同一子类型在两个入口出现不同的字段口径。 */
function priceEvidenceFields(evidence) {
  const data = evidence.evidence_data || {};
  const subtype = evidence.evidence_subtype || evidence.subtype || data.rule;
  const quality = !!data.quality_only;
  if (subtype === "line_item_proportional") {
    const items = data.items || [];
    const ratioMedian = Number(data.ratio_median || 0);
    const matchedRatio = num(data.matched_ratio) * 100;
    const tolerance = num(data.tolerance) * 100;
    return `
      <dt>异常规则</dt><dd>${esc(data.rule_label || "清单等比例系数浮动")}</dd>
      <dt>推算系数</dt><dd><strong>${ratioMedian.toFixed(4)}</strong> 倍 <span class="small muted">（乙企业单价 / 甲企业单价的中位数）</span></dd>
      <dt>命中情况</dt><dd>共同分项 ${num(data.shared_count)} 项，其中 <strong>${num(data.matched_count)}</strong> 项围绕同一系数浮动（${matchedRatio.toFixed(1)}%）；允许相对容差 ±${tolerance.toFixed(2)}%</dd>
      <dt>代表性明细</dt><dd>
        <table class="small"><thead><tr><th>分项</th><th class="num">A 单价</th><th class="num">B 单价</th><th class="num">比值</th><th>是否同系数</th></tr></thead><tbody>
        ${items.map((item) => `<tr><td>${esc(item.name)}</td><td class="num">${priceAmountText(item.unit_price_a, 4)}</td><td class="num">${priceAmountText(item.unit_price_b, 4)}</td><td class="num">${Number(item.ratio || 0).toFixed(4)}</td><td>${item.matched ? `<span class="pill high">命中</span>` : `<span class="pill">未命中</span>`}</td></tr>`).join("") || `<tr><td colspan="5" class="muted">暂无明细</td></tr>`}
        </tbody></table></dd>
      <dt>说明</dt><dd class="small muted">${esc(data.note || "整表单价按同一系数缩放可能源于套用同一份报价底稿，需结合清单来源与工程量核实。")}</dd>`;
  }
  if (subtype === "total_sum_mismatch") {
    const metrics = data.metrics || {};
    const declared = num(metrics.declared_total);
    const itemSum = num(metrics.item_sum);
    const difference = num(metrics.difference);
    const deviation = num(metrics.deviation_ratio) * 100;
    const tolerance = num(metrics.tolerance) * 100;
    const quotes = data.quotes || [];
    return `
      <dt>异常规则</dt><dd>${esc(data.rule_label || "申报总价与分项汇总不一致")} <span class="pill">单家质量提示 · 不计入组合风险</span></dd>
      <dt>申报总价</dt><dd>${priceAmountText(declared)} 元</dd>
      <dt>分项汇总</dt><dd>${priceAmountText(itemSum)} 元 <span class="small muted">（覆盖 ${num(metrics.covered_count)} / ${num(metrics.item_count)} 项）</span></dd>
      <dt>偏差</dt><dd>${difference >= 0 ? "申报总价高于分项汇总" : "申报总价低于分项汇总"} ${priceAmountText(Math.abs(difference))} 元（<strong>${deviation.toFixed(2)}%</strong>，容差 ${tolerance.toFixed(2)}%）</dd>
      <dt>报价明细</dt><dd>
        <table class="small"><thead><tr><th>企业</th><th class="num">申报总价</th><th>来源</th></tr></thead><tbody>
        ${quotes.map((quote) => `<tr><td>${esc(quote.company_name)}</td><td class="num">${priceAmountText(quote.amount)}</td><td>${quote.source?.file_id ? `<button type="button" class="link-btn" data-open-file="${esc(quote.source.file_id)}" data-page="${num(quote.source.page_index)}">${esc(quote.source.file_name)} 第${num(quote.source.page_index)}页</button>` : `<span class="small muted">${quote.origin === "auto" ? "正文识别" : "人工录入"}</span>`}</td></tr>`).join("") || `<tr><td colspan="3" class="muted">暂无报价</td></tr>`}
        </tbody></table></dd>
      <dt>说明</dt><dd class="small muted">${esc(data.note || "报价文件本身存在矛盾，需人工核对；不参与组合价格风险计算。")}</dd>`;
  }
  if (subtype === "line_item_duplicate") {
    const items = data.items || [];
    return `
      <dt>异常规则</dt><dd>${esc(data.rule_label || "逐项单价雷同")}</dd>
      <dt>共同分项</dt><dd>${num(data.shared_count)} 项，其中完全相同 <strong>${num(data.identical_count)}</strong> 项（${(num(data.identical_ratio) * 100).toFixed(1)}%）</dd>
      <dt>分项明细</dt><dd>
        <table class="small"><thead><tr><th>分项</th><th>A 单价</th><th>B 单价</th><th>差异</th></tr></thead><tbody>
        ${items.map((item) => `<tr><td>${esc(item.name)}</td><td class="num">${Number(item.unit_price_a || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2 })}</td><td class="num">${Number(item.unit_price_b || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2 })}</td><td>${item.same_price ? "相同" : `${(num(item.relative_diff) * 100).toFixed(2)}%`}</td></tr>`).join("")}
        </tbody></table></dd>
      <dt>说明</dt><dd class="small muted">${esc(data.note || "")}</dd>`;
  }
  const quotes = data.quotes || [];
  return `
    <dt>异常规则</dt><dd>${esc(data.rule_label || subtype)}${quality ? ` <span class="pill">单家质量提示 · 不计入组合风险</span>` : ""}</dd>
    <dt>平均报价</dt><dd>${Number(data.mean || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2 })} 元</dd>
    <dt>参与企业</dt><dd>${quotes.length} 家</dd>
    <dt>报价明细</dt><dd>
      <table class="small"><thead><tr><th>企业</th><th>总报价</th><th>偏差率</th><th>来源</th></tr></thead><tbody>
      ${quotes.map((quote) => `<tr><td>${esc(quote.company_name)}</td><td>${Number(quote.amount || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2 })}</td><td>${(num(quote.deviation_rate) * 100).toFixed(2)}%</td>
        <td>${quote.source?.file_id ? `<button type="button" class="link-btn" data-open-file="${esc(quote.source.file_id)}" data-page="${num(quote.source.page_index)}">${esc(quote.source.file_name)} 第${num(quote.source.page_index)}页</button>` : `<span class="small muted">${quote.origin === "auto" ? "正文识别" : "人工录入"}</span>`}</td></tr>`).join("")}
      </tbody></table></dd>
    <dt>说明</dt><dd class="small muted">${esc(data.note || "")}</dd>`;
}

function evidenceDetailHtml(evidence) {
  const data = evidence.evidence_data || {};
  const sides = evidence.sides || {};
  const sideA = sidePayloadOf(evidence, "a");
  const sideB = sidePayloadOf(evidence, "b");
  /* 详情接口返回 evidence_subtype，列表接口返回 subtype；两者都兼容 */
  const subtype = evidence.evidence_subtype || evidence.subtype || "";
  let fields = "";
  if (evidence.evidence_type === "text") {
    const local = data.local_similarity_percent != null ? num(data.local_similarity_percent) : num(data.local_ratio) * 100;
    const chunk = num(data.chunk_similarity) * 100;
    const publicRatio = num(data.public_ratio != null ? data.public_ratio : data.exclusion_ratio);
    const chapterA = sideA.section_path || [sideA.chapter, sideA.section].filter(Boolean).join(" / ");
    const chapterB = sideB.section_path || [sideB.chapter, sideB.section].filter(Boolean).join(" / ");
    const tenderNote = data.excluded_by_tender
      ? `<span class="pill warn">招标文件公共内容，不计入相似度</span>`
      : publicRatio > 0
        ? `其中 ${(publicRatio * 100).toFixed(0)}% 出自招标文件，已按比例扣减`
        : "否";
    fields = `
      <dt>局部一致度</dt><dd><strong>${local.toFixed(1)}%</strong> · 雷同 ${num(data.matched_chars)} 字 · 有效 ${num(data.effective_chars)} 字</dd>
      <dt>分块相似度</dt><dd>${chunk.toFixed(1)}%（仅作上下文参考，不参与定级）</dd>
      <dt>命中区间</dt><dd>${num(data.match_interval_count, 1)} 处相似片段${data.match_interval_count > 1 ? "（已分别高亮）" : ""}</dd>
      <dt>差异说明</dt><dd class="small">${esc(sides.diff?.summary || "—")}</dd>
      <dt>来源定位</dt><dd class="small">A：${sideSourceLine(sideA, evidence.company_a) || "—"}<br>B：${sideSourceLine(sideB, evidence.company_b) || "—"}</dd>
      <dt>章节定位</dt><dd class="small">A：${esc(chapterA || "—")}<br>B：${esc(chapterB || "—")}</dd>
      <dt>招标文件扣减</dt><dd>${tenderNote}</dd>
      <dt>其他提示</dt><dd>${[
        data.excluded_by_template || data.low_information ? `<span class="pill">模板化重复文本，不计入相似度</span>` : "",
        data.cover_only ? `<span class="pill">封面字段雷同（不计入风险）</span>` : "",
      ].filter(Boolean).join(" ") || "—"}</dd>
      <dt>匹配文本</dt><dd><div class="marker" style="max-height:160px; overflow:auto">${esc(data.matched_text || "")}</div></dd>`;
  } else if (evidence.evidence_type === "personnel") {
    const occurrences = [...(data.occurrences_a || []), ...(data.occurrences_b || [])];
    fields = `
      <dt>重复姓名</dt><dd><strong>${esc(data.name || `${data.name_a} / ${data.name_b}`)}</strong></dd>
      <dt>匹配类型</dt><dd>${data.match_type === "exact" ? "完全同名" : `疑似相似姓名（${num(data.similarity)}）`}</dd>
      <dt>涉及岗位</dt><dd>${esc((data.roles || []).join("、") || "未标注")}</dd>
      <dt>出现位置</dt><dd>${occurrences.map((occ) => `<div class="small">${esc(occ.company_name || "")} · ${esc(occ.role || "")} · ${esc(occ.file_name || "")} 第${occ.page_index}页</div>`).join("") || "—"}</dd>
      <dt>说明</dt><dd class="small muted">${esc(data.note || "同名不代表同一人，需要结合证件号码、资格证书等进一步核实。")}</dd>`;
  } else if (evidence.evidence_type === "price") {
    /* 逐项单价雷同 / 清单等比例浮动 / 总价与分项汇总各有独立结构，
       统一由 priceEvidenceFields 按子类型渲染。 */
    fields = priceEvidenceFields(evidence);
  } else if (evidence.evidence_type === "file") {
    fields = `
      <dt>文件指纹</dt><dd><span class="pill high">字节内容 100% 一致</span> <span class="mono meta-break">${esc(data.file_hash || "—")}</span></dd>
      <dt>完全相同</dt><dd>A：${esc(data.file_a_name || "—")}<br>B：${esc(data.file_b_name || "—")}</dd>
      <dt>通俗解读</dt><dd><div class="meta-explain"><div class="meta-explain-text">两家投标人提交的原始文件字节完全一致（SHA-256 指纹相同），相当于同一份文件被当作两家标书提交，通常不存在「独立编写」的解释空间。</div></div></dd>
      <dt>说明</dt><dd class="small muted">${esc(data.note || "")}</dd>`;
  } else if (evidence.evidence_type === "metadata" || subtype === "shared_anomaly") {
    const shared = data.shared_fields || {};
    const labels = data.shared_field_labels || {};
    const keys = Object.keys(shared);
    /* 取证类证据的 subtype 不同，展示的重点也不同：
       shared_metadata 看共同字段与计分依据；shared_image 看图片；shared_rsid 看修订标识；
       shared_contact / unusual_duration_match / role_roster_match 看具体事实值。 */
    let detailBlock = "";
    if (subtype === "shared_metadata" && keys.length) {
      const weightTotal = data.weight != null
        ? num(data.weight)
        : keys.reduce((sum, key) => sum + (META_FIELD_WEIGHTS[key] || 0), 0);
      const riskText = weightTotal >= 4 ? "高风险" : weightTotal >= 2 ? "中风险" : "不足以单独构成异常";
      const scoreRows = keys.map((key) => {
        const label = labels[key] || META_FIELD_LABELS[key] || key;
        const weight = META_FIELD_WEIGHTS[key] ?? 0;
        return `<li class="meta-score-row">
          <span class="meta-score-field">${esc(label)} <span class="meta-score-weight">${weight} 分</span></span>
          <span class="meta-score-value mono meta-break">${esc(shared[key])}</span>
        </li>`;
      }).join("");
      const hitRows = keys.map((key) => {
        const label = labels[key] || META_FIELD_LABELS[key] || key;
        const weight = META_FIELD_WEIGHTS[key] ?? 0;
        const explain = META_FIELD_EXPLAIN[key] || "该属性在双方文件中完全一致。";
        return `<div class="meta-hit-item">
          <div class="meta-hit-head">
            <strong>${esc(label)}</strong>
            <span class="pill">${weight} 分</span>
          </div>
          <div class="meta-hit-value mono">${esc(shared[key])}</div>
          <div class="meta-hit-explain small muted">${esc(explain)}</div>
        </div>`;
      }).join("");
      detailBlock = `
        <dt>判定依据</dt><dd>
          <div class="meta-explain">
            <div class="meta-explain-title">为什么判为${esc(riskText)}</div>
            <div class="meta-explain-text">系统按共同属性的辨识强度累计计分，命中的属性如下：</div>
            <ul class="meta-score-list">${scoreRows}</ul>
            <div class="meta-score-total">合计 <strong>${weightTotal} 分</strong> → <span class="pill ${esc(evidence.severity)}">${esc(riskText)}</span></div>
            <div class="meta-explain-text small">计分规则：文档 ID / XMP ID 各 3 分；作者 / 最后修改人 / 公司名各 2 分；创建 / 生成工具各 1 分。合计 ≥ 4 分判高风险，2~3 分判中风险；仅软件工具相同（合计不足 2 分）不构成异常。</div>
          </div>
        </dd>
        <dt>命中属性解读</dt><dd>
          <div class="meta-hit-list">${hitRows}</div>
        </dd>
        <dt>核查指引</dt><dd class="small muted">${esc(data.note || "元数据一致提示两份文件可能出自同一编写者或设备。")} 建议核对作者/修改人是否为同一人员或同一代做机构，并结合文件内容与其他证据综合判断。</dd>`;
    } else if (keys.length) {
      detailBlock = `<dt>共同字段</dt><dd><table class="small"><thead><tr><th>字段</th><th>值</th></tr></thead><tbody>
        ${keys.map((key) => `<tr><td>${esc(labels[key] || key)}</td><td class="mono">${esc(shared[key])}</td></tr>`).join("")}
        </tbody></table></dd>`;
    } else if (subtype === "shared_image") {
      const images = data.images || [];
      const matchCount = num(data.match_count, images.length);
      const identicalCount = num(data.identical_count);
      const imageRows = images.map((match, index) => {
        const identical = Boolean(match.identical);
        const imageA = match.image_a || {};
        const imageB = match.image_b || {};
        const sizeA = imageA.width && imageA.height ? `${num(imageA.width)}×${num(imageA.height)} 像素 · ` : "";
        const sizeB = imageB.width && imageB.height ? `${num(imageB.width)}×${num(imageB.height)} 像素 · ` : "";
        return `<div class="meta-hit-item">
          <div class="meta-hit-head">
            <strong>匹配图片 ${index + 1}</strong>
            <span class="pill ${identical ? "high" : "medium"}">${identical ? "完全相同" : "高度相似"}</span>
          </div>
          <div class="small">A 侧：${sizeA}SHA-256 <span class="mono meta-break">${esc(imageA.sha256 || "—")}</span></div>
          <div class="small">B 侧：${sizeB}SHA-256 <span class="mono meta-break">${esc(imageB.sha256 || "—")}</span></div>
          <div class="small muted">感知哈希差异：dHash ${num(match.hamming_distance)} / aHash ${num(match.ahash_distance)}（数值越小越相似，字节完全相同则为 0）</div>
        </div>`;
      }).join("");
      detailBlock = `
        <dt>匹配图片</dt><dd>共 <strong>${matchCount}</strong> 张匹配，其中完全相同 <strong>${identicalCount}</strong> 张</dd>
        <dt>通俗解读</dt><dd><div class="meta-explain"><div class="meta-explain-text">同一张图片同时出现在两家企业的标书中，常见于公章、资质证书扫描件、业绩截图等素材被直接复用。字节完全相同属于强关联；高度相似通常是同一张图被重新压缩、裁剪或截图。</div></div></dd>
        <dt>核查指引</dt><dd class="small muted">${esc(data.note || "图片相同通常说明双方共用了同一份素材。")} 建议核对图片所在页码与业务归属，排除公开图库、通用公章样式或招标代理统一发放的模板素材；若为印章或证书扫描件且双方无法说明来源，可确认异常。</dd>
        <dt>图片明细</dt><dd><div class="meta-hit-list">${imageRows || '<div class="small muted">未提供图片明细</div>'}</div></dd>`;
    } else if (subtype === "shared_rsid") {
      const sharedIds = data.shared_ids || [];
      const overlap = data.overlap_ratio != null ? `${(num(data.overlap_ratio) * 100).toFixed(1)}%` : "—";
      detailBlock = `
        <dt>修订标识</dt><dd>共同 <strong>${num(data.shared_count)}</strong> 个，其中真实编辑痕迹 <strong>${num(data.shared_trace_count)}</strong> 个（标识重合率 ${esc(overlap)}）</dd>
        <dt>通俗解读</dt><dd><div class="meta-explain"><div class="meta-explain-text">Word 每次编辑会话都会随机生成内部修订标识（RSID）。正常独立编写的文档不会得到同一批随机编号；只有从同一份底稿另存、改名或继续修改时，这些编号才会成批保留，改抬头、换措辞都清不掉。</div></div></dd>
        <dt>核查指引</dt><dd class="small muted">${esc(data.note || "Word 修订标识由编辑会话随机生成，成批相同通常来自同一份底稿。")} 建议结合两份文档的正文、提交时间与制作人员核实是否共用底稿；真实编辑痕迹达到门槛时，线索强度更高。</dd>
        ${sharedIds.length ? `<dt>共有标识示例</dt><dd><div class="meta-id-chips">${sharedIds.slice(0, 20).map((id) => `<span class="meta-id-chip mono">${esc(id)}</span>`).join("")}</div></dd>` : ""}`;
    } else if (subtype === "shared_contact") {
      detailBlock = `<dt>共用${esc(data.fact === "email" ? "邮箱" : "联系方式")}</dt><dd class="mono">${esc(data.value || "—")}</dd>`;
    } else if (subtype === "unusual_duration_match") {
      detailBlock = `<dt>相同工期</dt><dd class="mono">${esc(data.value || "—")}</dd>`;
    } else if (subtype === "role_roster_match") {
      const roster = data.roster || {};
      detailBlock = `<dt>一致岗位</dt><dd>${Object.entries(roster).map(([role, name]) => `${esc(role)}：${esc(name)}`).join("<br>") || "—"}</dd>`;
    } else if (subtype === "shared_anomaly") {
      detailBlock = `
        <dt>非规范写法</dt><dd><strong>${esc(data.term || "—")}</strong> <span class="muted">（应为「${esc(data.correction || "")}」）</span></dd>
        <dt>相同上下文</dt><dd class="mono small">${esc(data.context || "—")}</dd>
        <dt>出现次数</dt><dd>A 侧 ${num(data.occurrences_a)} 处 · B 侧 ${num(data.occurrences_b)} 处</dd>
        ${data.batch_common ? `<dt>批次共性</dt><dd class="small">该写法在本批次多家文件中出现，按行业通病处理，不计入风险</dd>` : ""}`;
    } else if (subtype === "structure_similarity") {
      const comparison = data.comparison || {};
      const samples = (comparison.title_samples || []).map((title) => `<li>${esc(title)}</li>`).join("");
      detailBlock = `
        <dt>章节标题</dt><dd>${num(comparison.title_common)} 个标题按相同顺序一致（A 侧共 ${num(comparison.title_total_a)}、B 侧共 ${num(comparison.title_total_b)} 个非公共标题）</dd>
        <dt>相似标题</dt><dd class="small">${samples ? `<ul style="margin:0;padding-left:18px">${samples}</ul>` : "—"}</dd>
        <dt>表格结构</dt><dd>${num(comparison.table_pairs)} 张表格列数与表头一致</dd>
        <dt>图片顺序</dt><dd>${num(comparison.image_run)} 张图片按相同顺序出现</dd>`;
    }
    fields = `
      ${detailBlock}
      ${subtype === "shared_anomaly" ? "" : `<dt>涉及文件</dt><dd class="small">A：${esc(data.file_a_name || "—")}<br>B：${esc(data.file_b_name || "—")}</dd>`}
      <dt>说明</dt><dd class="small muted">${esc(data.note || "")}</dd>`;
  }

  return `
    <div class="small muted" style="font-weight:600; margin-bottom:6px">证据详情</div>
    <div class="row"><span class="pill ${esc(evidence.severity)}">${RISK[evidence.severity] || "无"}</span>
      <span class="small muted">${TYPE[evidence.evidence_type] || evidence.evidence_type}</span>
      <span class="spacer"></span><span class="pill">${REVIEW[evidence.review_status] || evidence.review_status}</span></div>
    <p style="margin:8px 0">${esc(evidence.summary)}</p>
    <dl class="kv">${fields}</dl>
    ${renderHistory(evidence.review_records || [])}`;
}


/* 线索成员：同一段落的多处命中合并成一条线索后，成员清单可折叠查看 */
function clusterMembersHtml(evidence) {
  const members = evidence.cluster_members || [];
  if (members.length <= 1) return "";
  const rows = members.map((member) => `
    <div class="row small" style="padding:4px 0;border-top:1px solid var(--line)">
      <span class="muted">第 ${num(member.cluster_index)} 处</span>
      <span class="pill ${esc(member.severity)}">${RISK[member.severity] || "无"}</span>
      ${member.page_index ? `<span class="muted">第 ${num(member.page_index)} 页</span>` : ""}
      <span class="spacer"></span>
      <span class="pill">${REVIEW[member.review_status] || member.review_status}</span>
      <button type="button" class="btn small ghost" data-cluster-jump="${esc(member.id)}">定位</button>
    </div>`).join("");
  return `<details class="detail-block">
    <summary class="small" style="font-weight:600;cursor:pointer">线索成员 ${members.length} 处（同一段落的多处命中）</summary>
    <div style="margin-top:6px">${rows}</div>
      <div class="row small" style="margin-top:8px">
        <span class="spacer"></span>
        <button type="button" class="btn small primary" data-cluster-review="confirmed">整条线索确认</button>
        <button type="button" class="btn small" data-cluster-review="excluded">整条线索排除</button>
      </div>
  </details>`;
}

function bindClusterReview(root, evidence, view) {
  $$("[data-cluster-jump]", root).forEach((button) => button.addEventListener("click", () => {
    const id = button.dataset.clusterJump;
    if (typeof view.select === "function") view.select(id);
  }));
  $$("[data-cluster-review]", root).forEach((button) => button.addEventListener("click", async () => {
    const status = button.dataset.clusterReview;
    const members = evidence.cluster_members || [];
    const ids = members.map((member) => member.id);
    if (!ids.length) return;
    const comment = $("#review-comment", root)?.value?.trim() || "";
    if (status === "confirmed" && !comment) {
      toast("整条线索确认前请在审核说明里写清判断依据", "error");
      return;
    }
    const ok = await confirmDialog({
      title: "按线索审核",
      message: `将把整条线索的 ${ids.length} 处命中一并标记为「${status === "confirmed" ? "确认异常线索" : "正常 / 排除"}」。每条成员都会留一条审核记录，可随时撤回。`,
      confirmLabel: "一并处理",
      danger: status === "confirmed",
    });
    if (!ok) return;
    await withBusy(button, async () => {
      try {
        const result = await api("/evidences/cluster-review", {
          method: "POST",
          body: { evidence_ids: ids, status, comment: comment || null, skip_reviewed: false },
        });
        toast(`已处理 ${result.updated} 处命中`, "success");
        if (typeof view.refresh === "function") await view.refresh();
      } catch (error) { toast(error.message, "error"); }
    }, "处理中…");
  }));
}

function renderHistory(records) {
  if (!records.length) return "";
  return `<div class="review-history"><div class="small" style="font-weight:600; margin-bottom:6px">审核记录</div>
    ${records.map((record) => `<div class="item"><strong>${esc(record.reviewer_name)}</strong> · ${fmtDate(record.created_at)} · ${REVIEW[record.old_status] || record.old_status} → ${REVIEW[record.new_status] || record.new_status}
      ${record.comment ? `<div class="muted">${esc(record.comment)}</div>` : ""}</div>`).join("")}</div>`;
}

/* 审核表单：确认异常线索是本系统里后果最重的动作，必须带理由并二次确认；
   排除与暂不判断保留轻量路径。撤回走追加记录，不覆盖历史。 */
function reviewFormHtml(evidence) {
  const status = evidence.review_status || "pending";
  const records = evidence.review_records || [];
  const last = records[records.length - 1];
  const revoke = last
    ? `<button class="btn small" data-review-revoke="1" title="以一条新的审核记录把状态改回待审核，历史记录保留">撤回本次审核</button>`
    : "";
  const label = status === "pending" ? "尚未审核" : `当前结论：${REVIEW[status] || status}`;
  const nextLabel = "下一条待审核 →";
  return `<div class="detail-block">
    <div class="small" style="font-weight:600">人工审核</div>
    <div class="small muted" style="margin:4px 0 8px">${esc(label)}${last ? ` · 最近一位审核人 ${esc(last.reviewer_name)} · ${fmtDate(last.created_at)}` : ""}</div>
    <label class="small">审核说明<span class="muted">（确认时必填）</span>
      <textarea id="review-comment" placeholder="填写审核依据"></textarea>
    </label>
    <p id="review-error" class="form-error" role="alert" hidden></p>
    <div class="review-actions">
      <button class="btn small primary" data-review-status="confirmed">确认异常线索</button>
      <button class="btn small" data-review-status="excluded">正常 / 排除</button>
      <button class="btn small" data-review-status="undecided">暂不判断</button>
      ${revoke}
    </div>
    <div class="review-actions">
      <button class="btn small" id="review-next" type="button" disabled>${nextLabel}</button>
    </div>
  </div>`;
}

function bindReviewForm(root, evidence, refresh) {
  const commentValue = () => $("#review-comment", root)?.value || "";
  const fail = (message) => {
    const box = $("#review-error", root);
    if (box) { box.hidden = false; box.textContent = message; box.setAttribute("tabindex", "-1"); box.focus(); }
    else toast(message, "error");
  };
  const submit = async (button, status, comment) => {
    await withBusy(button, async () => {
      try {
        await api(`/evidences/${evidence.id}/review`, {
          method: "POST",
          body: {
            status,
            comment: comment || null,
          },
        });
        toast(
          status === "pending" ? "审核结论已撤回" : "审核结论已保存",
          "success",
        );
        await refresh();
      } catch (error) { toast(error.message, "error"); }
    }, "保存中…");
  };

  $$("[data-review-status]", root).forEach((button) => button.addEventListener("click", () => {
    const status = button.dataset.reviewStatus;
    const comment = commentValue().trim();
    const box = $("#review-error", root);
    if (box) { box.hidden = true; box.textContent = ""; }
    if (status === "confirmed") {
      if (!comment) { fail("确认异常线索前必须填写审核说明：这条结论会进入导出报告，事后需要能复核。"); return; }
      const ok = confirm(`将把这条证据标记为「确认异常线索」，并写入导出报告。\n\n待核对：${evidence.summary}\n\n确认继续？`);
      if (!ok) return;
      submit(button, status, comment);
      return;
    }
    submit(button, status, comment);
  }));

  $$("[data-review-revoke]", root).forEach((button) => button.addEventListener("click", () => {
    if (!confirm("撤回本次审核？\n\n会追加一条「改回待审核」的记录，原审核记录与结论历史都保留。")) return;
    submit(button, "pending", "撤回本次审核");
  }));
}

/* ---------- 工作台（PRD 4.1） ---------- */
/* 审核入口在项目内（比对总览页）：工作台的证据类指标落到「审核进度」卡片，
   该卡片里按项目列出待审条数，点进哪个项目就审哪个项目的。 */
const WORKBENCH_STAT_LINKS = {
  project_total: "#/projects",
  project_active: "#/projects",
  task_completed: "#recent-tasks",
  evidence_total: "#review-progress",
  evidence_pending_review: "#review-progress",
};

async function renderWorkbench() {
  const main = $("#main");
  main.innerHTML = skeletonPage(3);
  const data = await api("/workbench");
  const stats = data.stats || {};
  const risk = data.risk || {};

  const allTodos = data.todos || [];
  const TODO_PREVIEW_LIMIT = 6;
  const todoRowHtml = (todo, hidden = false) => `
    <tr${hidden ? ' class="todo-extra hidden"' : ""}>
      <td class="nowrap">${pill(todo.severity === "high" ? "high" : todo.severity === "medium" ? "medium" : "low", todo.type_label)}</td>
      <td class="cell-main"><a href="#/projects/${esc(todo.project_id)}">${esc(todo.project_name)}</a></td>
      <td><div class="todo-title">${esc(todo.title)}</div>${todo.detail ? `<div class="small muted todo-detail" title="${esc(todo.detail)}">${esc(todo.detail)}</div>` : ""}</td>
      <td class="col-secondary nowrap">${fmtDate(todo.created_at)}</td>
      <td class="nowrap">${pill(todo.status, todo.status === "failed" ? "需处理" : "待处理")}</td>
      <td class="nowrap"><a class="btn small" href="${esc(todo.link)}">去处理</a></td>
    </tr>`;
  const todoRows = allTodos.map((todo, idx) => todoRowHtml(todo, idx >= TODO_PREVIEW_LIMIT)).join("");

  /* 审核入口在项目内（比对总览页）：取待审最多的项目作为「去处理」的落点 */
  const firstPendingProject = (data.recent_projects || [])
    .filter((project) => num(project.pending_review_count) > 0)
    .sort((a, b) => num(b.pending_review_count) - num(a.pending_review_count))[0] || null;

  const projectRows = (data.recent_projects || []).map((project) => `
    <tr>
      <td><a href="#/projects/${esc(project.id)}"><strong>${esc(project.project_name)}</strong></a>
        <div class="small muted">${esc(project.project_code || "无项目编号")}</div></td>
      <td>${pill(project.status, projectStatusLabel(project))}</td>
      <td class="col-secondary">${num(project.company_count)}</td>
      <td class="col-secondary">${fmtDate(project.last_analysis_at)}</td>
      <td>${num(project.pending_review_count)
        ? `<a href="#/projects/${esc(project.id)}?tab=results" title="打开本项目的比对总览页审核">${num(project.pending_review_count)}</a>`
        : "0"}</td>
      <td><a class="btn small" href="#/projects/${esc(project.id)}">进入</a></td>
    </tr>`).join("");

  const taskRows = (data.recent_tasks || []).map((task) => `
    <tr>
      <td>#${num(task.task_no)}</td>
      <td><a href="#/projects/${esc(task.project_id)}">${esc(task.project_name)}</a></td>
      <td>${num(task.company_count)}</td>
      <td>${fmtDate(task.created_at)}</td>
      <td class="col-secondary">${fmtDate(task.finished_at)}</td>
      <td>${taskPill(task.status)}</td>
      <td class="mono small col-secondary">${esc(task.algorithm_version || "—")}</td>
      <td class="small muted col-secondary">${esc(task.rule_version_label || "—")}</td>
      <td><a class="btn small" href="${esc(task.link)}">查看</a></td>
    </tr>`).join("");

  const typeIcons = { text: "file", personnel: "user", price: "coins", file: "shield", metadata: "database" };

  /* 风险分布：不再用 11 张等大卡片平铺，改为一条可读的分布条 + 明细。
     分布条让「风险集中在哪」一眼可见，卡片墙只能让人逐个相加。 */
  const bySeverity = risk.by_severity || {};
  const severityOrder = ["high", "medium", "low", "none"];
  const severityTotal = severityOrder.reduce((sum, key) => sum + num(bySeverity[key]), 0);
  const severityBar = severityTotal
    ? `<div class="dist-bar" role="img" aria-label="风险等级分布：${severityOrder.map((k) => `${RISK[k]}风险 ${num(bySeverity[k])} 条`).join("，")}">
        ${severityOrder.map((key) => {
          const value = num(bySeverity[key]);
          if (!value) return "";
          return `<span class="dist-seg seg-${key}" style="flex:${value}" title="${RISK[key]}风险 ${value} 条"></span>`;
        }).join("")}
      </div>`
    : `<div class="muted small">暂无风险数据</div>`;
  const severityLegend = severityOrder.map((key) => `
    <span class="dist-legend"><i class="dot seg-${key}"></i>${RISK[key]}风险 <b>${num(bySeverity[key])}</b></span>`).join("");

  const byReview = risk.by_review_status || {};
  const reviewOrder = ["pending", "confirmed", "excluded", "undecided"];
  const reviewTotal = reviewOrder.reduce((sum, key) => sum + num(byReview[key]), 0);
  const reviewedCount = num(byReview.confirmed) + num(byReview.excluded) + num(byReview.undecided);
  const reviewedPercent = reviewTotal ? Math.round((reviewedCount / reviewTotal) * 100) : 0;

  const typeRows = Object.entries(risk.by_type || {}).map(([key, value]) => `
    <div class="dist-row">
      <span class="dist-row-label">${icon(typeIcons[key] || "layers")}${TYPE[key] || key}</span>
      <span class="dist-row-value">${num(value)}</span>
    </div>`).join("");

  main.innerHTML = `
    <div class="page-head">
      <h1>工作台</h1>
      <button class="btn" id="refresh-workbench">${icon("refresh")}刷新</button>
    </div>

    <div class="kpi-strip">
      <button type="button" class="kpi" data-stat="evidence_pending_review">
        <span class="kpi-label">待审核证据</span>
        <span class="kpi-value tone-high">${num(stats.evidence_pending_review)}</span>
      </button>
      <button type="button" class="kpi" data-stat="project_active">
        <span class="kpi-label">进行中项目</span>
        <span class="kpi-value">${num(stats.project_active)}</span>
        <span class="kpi-foot">共 ${num(stats.project_total)} 个</span>
      </button>
      <button type="button" class="kpi" data-stat="evidence_total">
        <span class="kpi-label">异常证据总数</span>
        <span class="kpi-value">${num(stats.evidence_total)}</span>
        <span class="kpi-foot">已审 ${reviewedPercent}%</span>
      </button>
      <button type="button" class="kpi" data-stat="task_completed">
        <span class="kpi-label">已完成任务</span>
        <span class="kpi-value">${num(stats.task_completed)}</span>
      </button>
    </div>

    <div class="card">
      <div class="card-head">
        <h2>待办事项</h2>
        <span class="small muted">${allTodos.length} 项</span>
      </div>
      ${todoRows ? `<div class="table-scroll"><table><thead><tr><th>类型</th><th>所属项目</th><th>事项</th><th class="col-secondary">创建时间</th><th>状态</th><th>操作</th></tr></thead><tbody>${todoRows}</tbody></table></div>
        ${allTodos.length > TODO_PREVIEW_LIMIT ? `<div class="todo-toggle-bar"><button type="button" class="btn small ghost" id="todo-toggle-btn" aria-expanded="false">展开其余 ${allTodos.length - TODO_PREVIEW_LIMIT} 项</button></div>` : ""}`
        : `<div class="empty">暂无待办</div>`}
    </div>

    <div class="grid cols-2">
      <div class="card">
        <div class="card-head"><h2>风险等级分布</h2><span class="small muted">共 ${severityTotal} 条</span></div>
        ${severityBar}
        <div class="dist-legend-row">${severityLegend}</div>
        <div class="card-head" style="margin-top:18px"><h2>按维度</h2></div>
        ${typeRows || `<div class="muted small">暂无数据</div>`}
      </div>
      <div class="card review-progress-card">
        <div class="card-head" id="review-progress"><h2>审核进度</h2><span class="small muted">${reviewedCount} / ${reviewTotal}</span></div>
        <div class="review-progress-hero">
          <span class="review-progress-pct">${reviewedPercent}<small>%</small></span>
          <span class="small muted">${reviewTotal ? `待审核 ${num(byReview.pending)} 条` : "暂无数据"}</span>
        </div>
        ${reviewTotal
          ? `<div class="dist-bar" role="progressbar" aria-valuemin="0" aria-valuemax="${reviewTotal}" aria-valuenow="${reviewedCount}" aria-label="证据审核进度">
              ${reviewOrder.map((key) => {
                const value = num(byReview[key]);
                if (!value) return "";
                return `<span class="dist-seg seg-${key}" style="flex:${value}" title="${REVIEW[key]} ${value} 条"></span>`;
              }).join("")}
            </div>`
          : `<div class="progress-track"><div class="progress-fill" style="width:0%"></div></div>`}
        <div class="dist-legend-row">
          ${reviewOrder.map((key) => `<span class="dist-legend"><i class="dot seg-${key}"></i>${REVIEW[key]} <b>${num(byReview[key])}</b></span>`).join("")}
        </div>
        <div class="review-progress-cta">
          ${num(byReview.pending)
            ? `${firstPendingProject
                ? `<a class="btn small primary" href="#/projects/${esc(firstPendingProject.id)}?tab=results">去「${esc(firstPendingProject.project_name)}」审核 →</a>`
                : `<a class="btn small primary" href="#/projects">进入项目审核 →</a>`}`
            : `<span class="small muted">已全部审核</span>`}
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head"><h2>最近项目</h2><a class="small" href="#/projects">全部项目 →</a></div>
      ${projectRows ? `<div class="table-scroll"><table><thead><tr><th>项目</th><th>状态</th><th class="col-secondary">企业数</th><th class="col-secondary">最近分析</th><th>待审核</th><th>操作</th></tr></thead><tbody>${projectRows}</tbody></table></div>`
        : `<div class="empty">暂无项目。</div>`}
    </div>

    <div class="card" id="recent-tasks">
      <div class="card-head"><h2>最近分析任务</h2></div>
      ${taskRows ? `<div class="table-scroll"><table><thead><tr><th>任务</th><th>项目</th><th>企业数</th><th>创建</th><th class="col-secondary">完成</th><th>状态</th><th class="col-secondary">算法版本</th><th class="col-secondary">规则版本</th><th>操作</th></tr></thead><tbody>${taskRows}</tbody></table></div>`
        : `<div class="empty">暂无分析任务。</div>`}
    </div>`;

  $$("[data-stat]").forEach((card) => card.addEventListener("click", () => {
    const link = WORKBENCH_STAT_LINKS[card.dataset.stat];
    if (!link) return;
    if (link.startsWith("#/")) { location.hash = link; return; }
    document.querySelector(link)?.scrollIntoView({ behavior: "smooth" });
  }));
  const todoToggleBtn = $("#todo-toggle-btn");
  if (todoToggleBtn) {
    todoToggleBtn.addEventListener("click", () => {
      const expanded = todoToggleBtn.getAttribute("aria-expanded") === "true";
      const next = !expanded;
      $$(".todo-extra", main).forEach((row) => row.classList.toggle("hidden", !next));
      todoToggleBtn.setAttribute("aria-expanded", String(next));
      todoToggleBtn.textContent = next
        ? "收起待办列表"
        : `展开其余 ${allTodos.length - TODO_PREVIEW_LIMIT} 项待办`;
    });
  }
  const refreshBtn = $("#refresh-workbench");
  refreshBtn.addEventListener("click", () => withBusy(refreshBtn, renderWorkbench, "刷新中…"));
}


/* ---------- 系统配置 / 审计日志 / 用户管理（PRD 4.13） ----------
   三者原本是「系统管理」下的标签页；现在各自是一级页面，每次渲染
   整页内容，不再有共享的外壳与标签栏。 */

/* 一级页面共用的标题区：标题 + 说明，返回页面内容容器 */
function pageShell(main, { title, sub = "" }) {
  main.innerHTML = `
    <div class="page-head">
      <div>
        <h1>${esc(title)}</h1>
        ${sub ? `<div class="sub">${esc(sub)}</div>` : ""}
      </div>
    </div>
    <div id="page-content">${skeletonBlock(6)}</div>`;
  return $("#page-content");
}

async function renderSettingsPage() {
  const isAdmin = Boolean(state.user && state.user.role === "admin");
  const container = pageShell($("#main"), { title: "系统配置" });
  if (!isAdmin) {
    container.innerHTML = `<div class="info-box">系统配置需要系统管理员权限。</div>`;
    return;
  }
  await renderSystemRules(container);
}

async function renderOpsPageView() {
  const main = $("#main");
  const isAdmin = Boolean(state.user && state.user.role === "admin");
  const container = pageShell(main, { title: "系统运维" });
  await window.BidUI.renderOpsPage(container, { api, isAdmin, toast, confirmDialog, withBusy });
}

async function renderAuditPage() {
  const main = $("#main");
  const isAdmin = Boolean(state.user && state.user.role === "admin");
  const container = pageShell(main, { title: "审计日志" });
  await renderSystemLogs(container, isAdmin);
}

async function renderUsersPage() {
  const main = $("#main");
  const isAdmin = Boolean(state.user && state.user.role === "admin");
  const container = pageShell(main, { title: "用户管理" });
  await renderSystemUsers(container, isAdmin);
}

/* ---------- 检测规则：维度切换 + 参数分组 ---------- */

/* 系统配置里选中的检测维度 */
let systemRuleDim = "text";

/* 脱敏占位符：与后端 rule_service.SECRET_MASK 保持一致 */
const RULE_SECRET_MASK = "********";

/* 各维度的参数分组：把一长串阈值拆成可读的板块 */
const RULE_PARAM_GROUPS = {
  text: [
    { title: "召回与局部对齐", keys: ["text_shingle_size", "text_min_match_chars", "text_min_block_chars", "max_candidate_pairs", "max_matches_per_pair", "merge_gap_chars", "text_cross_type_guard_chars"] },
    { title: "文本分块", keys: ["text_chunk_target_min", "text_chunk_target_max", "text_chunk_max_chars", "text_chunk_min_chars"] },
    { title: "招标公共内容与模板", keys: ["tender_exclusion_ratio", "text_similarity", "template_min_companies", "template_max_informativeness", "template_max_chars_guard"] },
    { title: "风险分级（加权相似度）", keys: ["risk_text_high_similarity", "risk_text_medium_similarity"] },
    { title: "文档结构指纹", keys: ["structure_min_titles", "structure_title_ratio", "structure_table_min"] },
  ],
  personnel: [
    { title: "姓名匹配", keys: ["similar_name_ratio", "name_match_modes", "key_positions"] },
    { title: "风险分级", keys: ["risk_personnel_high_count", "risk_personnel_medium_count"] },
  ],
  price: [
    { title: "报价偏差", keys: ["price_cv", "price_close_deviation", "price_sequence_tolerance"] },
    { title: "尾数特征", keys: ["special_tail", "common_tail_values", "tail_concentration_min_count"] },
    { title: "逐项单价", keys: ["price_line_item_min_shared", "price_line_item_min_identical", "price_line_item_min_ratio"] },
    { title: "价格比对矩阵与等比例浮动", keys: ["price_line_item_identical_tolerance", "price_matrix_outlier_ratio", "price_proportional_min_shared", "price_proportional_min_ratio_diff", "price_proportional_tolerance", "price_proportional_min_count", "price_proportional_min_ratio"] },
    { title: "报价文件质量", keys: ["price_total_sum_tolerance", "price_amount_case_consistency"] },
  ],
  ocr: [
    { title: "百度 OCR 凭据", keys: ["baidu_api_key", "baidu_secret_key"] },
    { title: "识别参数", keys: ["baidu_language_type", "baidu_detect_direction", "baidu_probability", "ocr_timeout_seconds", "ocr_max_file_mb"] },
  ],
  semantic: [
    { title: "外部 Embedding 接口", keys: ["semantic_provider", "semantic_endpoint", "semantic_model", "semantic_api_key"] },
    { title: "召回参数", keys: ["semantic_min_score", "semantic_top_k", "semantic_timeout_seconds"] },
  ],
  llm: [
    { title: "OpenAI 兼容接口", keys: ["llm_provider", "llm_endpoint", "llm_model", "llm_api_key"] },
    { title: "生成参数", keys: ["llm_reasoning_effort", "llm_timeout_seconds", "llm_temperature"] },
    { title: "合规审查提示词", keys: ["llm_extract_prompt", "llm_review_prompt"] },
  ],
  oa: [
    { title: "行内 OA 登录", keys: ["oa_base_url", "oa_secret_key", "oa_api_identifier"] },
    { title: "令牌与时钟", keys: ["oa_token_expire_minutes", "oa_time_offset_seconds"] },
  ],
  limits: [
    { title: "业务限额", keys: ["max_companies_per_project", "max_documents_per_target"] },
  ],
};

/* 参数说明：规则页只解释「这个参数管什么」，具体口径见各维度文档 */
const RULE_PARAM_HINTS = {
  text_similarity: "批次共同模板识别时，两个文本块的整块相似度达到该值视为近似副本",
  text_min_match_chars: "单条局部相似片段的最短字数",
  text_min_block_chars: "参与比较的文本块最短长度",
  tender_exclusion_ratio: "命中招标文件的比例达到该值即标记公共内容；权重始终按实际占比连续扣减",
  text_chunk_target_min: "文本块目标长度下限",
  text_chunk_target_max: "文本块目标长度上限",
  text_chunk_max_chars: "按规范化字符数切块的单块上限（默认 400）",
  text_chunk_min_chars: "尾块低于该长度时并入前一块",
  text_shingle_size: "字符级 Shingle 长度（默认 3-gram）",
  max_candidate_pairs: "单个企业组合的候选文本块对上限",
  max_matches_per_pair: "单个企业组合保留的最大证据数",
  merge_gap_chars: "同一对文件两侧间隔不超过该字数时，相邻证据融合为连续片段",
  text_cross_type_guard_chars: "跨章节类型（技术标 vs 商务标）的命中需达到的长度",
  risk_text_high_similarity: "组合加权相似度达到该值判为高风险",
  risk_text_medium_similarity: "组合加权相似度达到该值判为中风险",
  structure_min_titles: "至少几个非公共标题按相同顺序命中",
  structure_title_ratio: "命中标题占各自标题的最低比例",
  structure_table_min: "列数与表头一致的表格最少张数",
  similar_name_ratio: "姓名相似度达到该值视为疑似同名",
  name_match_modes: "姓名匹配方式",
  key_positions: "纳入比对的关键岗位；留空表示不按岗位筛选，所有岗位都参与比对",
  risk_personnel_high_count: "重复人数达到该值判为高风险",
  risk_personnel_medium_count: "重复人数达到该值判为中风险",
  price_cv: "报价变异系数阈值",
  price_close_deviation: "报价偏差率小于该值视为异常接近",
  price_sequence_tolerance: "等差数列的允许误差",
  special_tail: "纳入特殊尾数识别的取值",
  common_tail_values: "常见的取整尾数，默认不作为「尾数集中」信号",
  tail_concentration_min_count: "同一尾数集中出现的最少家数",
  price_line_item_identical_tolerance: "矩阵与逐项单价共用：单价相对差不超过该值视为「完全相同」（>= 0）",
  price_matrix_outlier_ratio: "单价与同项中位价的偏差达到该比例时标为「偏离」（0～1）",
  price_proportional_min_shared: "等比例浮动的最少共同分项数",
  price_proportional_min_ratio_diff: "比值中位数偏离 1.0 的最小幅度，低于该值视为价格相近",
  price_proportional_tolerance: "分项比值围绕中位数的最大相对容差",
  price_proportional_min_count: "围绕同一系数浮动的最少命中条数",
  price_proportional_min_ratio: "命中条数占共同分项的最低比例（0～1）",
  price_total_sum_tolerance: "申报总价与分项汇总的相对偏差超过该比例时提示（>= 0）",
  price_amount_case_consistency: "校验大写金额与数字金额是否一致（单家质量项）",
  ocr_enabled: "只对没有文本层的扫描页生效",
  ocr_provider: "OCR 服务的调用方式",
  baidu_api_key: "百度智能云应用的 API Key",
  baidu_secret_key: "百度智能云应用的 Secret Key",
  baidu_language_type: "识别语言类型",
  baidu_detect_direction: "检测图片朝向",
  baidu_probability: "返回每行识别结果的置信度",
  ocr_timeout_seconds: "单页识别超时时间",
  ocr_max_file_mb: "超过该大小的 PDF 会自动拆分成多个文件逐份上传；百度接口 base64 后上限 8MB，原始文件最大 6MB",
  llm_enabled: "启用在招标条款提取与逐条偏离审查中调用大模型",
  llm_provider: "大模型服务的调用方式",
  llm_endpoint: "OpenAI 兼容 Chat Completions 接口地址",
  llm_model: "大模型名称",
  llm_api_key: "接口鉴权密钥（可选，自建无鉴权网关可留空）",
  llm_reasoning_effort: "推理强度：留空不传；推理模型可选 low / medium / high / max",
  llm_timeout_seconds: "单次大模型请求超时时间",
  llm_temperature: "采样温度（越低越稳定）",
  llm_extract_prompt: "从招标文件抽取实质性审查项的 System Prompt；留空保存时自动回退系统默认",
  llm_review_prompt: "逐条核验投标响应是否符合的 System Prompt；留空保存时自动回退系统默认",
  oa_base_url: "行内泛微 OA 地址（http:// 或 https:// 开头）；留空回退 .env 默认值，未配置则不启用",
  oa_secret_key: "OA 接口密钥；留空保存时保留当前已配置的密钥",
  oa_api_identifier: "OA 接口标识（按行内 OA 要求填写）",
  oa_token_expire_minutes: "OA 登录令牌有效期（分钟，1～1440）",
  oa_time_offset_seconds: "OA 服务器与本地时钟偏移补偿（秒，-3600～3600）",
  max_companies_per_project: "单个项目可添加的投标企业数量上限（2～200）",
  max_documents_per_target: "单个招标文件或每家企业标书的文档份数上限（1～200）",
};

/* 参数在编辑表单里的呈现方式 */
const RULE_PARAM_KINDS = {
  ocr_enabled: "switch",
  ocr_provider: "provider",
  baidu_api_key: "secret",
  baidu_secret_key: "secret",
  baidu_language_type: "language",
  baidu_detect_direction: "switch",
  baidu_probability: "switch",
  ocr_timeout_seconds: "number",
  ocr_max_file_mb: "size",
  semantic_enabled: "switch",
  semantic_provider: "semantic_provider",
  semantic_api_key: "secret",
  semantic_min_score: "number",
  semantic_top_k: "number",
  semantic_timeout_seconds: "number",
  llm_enabled: "switch",
  llm_provider: "llm_provider",
  llm_api_key: "secret",
  llm_reasoning_effort: "reasoning_effort",
  llm_timeout_seconds: "number",
  llm_temperature: "number",
  llm_extract_prompt: "textarea",
  llm_review_prompt: "textarea",
  oa_secret_key: "secret",
  oa_token_expire_minutes: "number",
  oa_time_offset_seconds: "number",
  max_companies_per_project: "number",
  max_documents_per_target: "number",
};

const SEMANTIC_PROVIDER_OPTIONS = [
  ["none", "未启用"],
  ["http", "OpenAI 兼容接口（HTTP）"],
  ["openai_compatible", "OpenAI 兼容接口（别名）"],
];

const LLM_PROVIDER_OPTIONS = [
  ["none", "未启用"],
  ["http", "OpenAI 兼容接口（HTTP）"],
];

const LLM_REASONING_EFFORT_OPTIONS = [
  ["", "默认不传"],
  ["low", "low（低）"],
  ["medium", "medium（中）"],
  ["high", "high（高）"],
  ["max", "max（最高）"],
];

const OCR_LANGUAGE_OPTIONS = [
  ["CHN_ENG", "中英文混合"],
  ["ENG", "英文"],
  ["JAP", "日语"],
  ["KOR", "韩语"],
  ["FRE", "法语"],
  ["SPA", "西班牙语"],
  ["POR", "葡萄牙语"],
  ["GER", "德语"],
  ["ITA", "意大利语"],
  ["RUS", "俄语"],
];

function ruleParamLabel(key) {
  return {
    text_similarity: "文本相似度阈值",
    text_min_match_chars: "最小匹配字数",
    text_min_block_chars: "最小文本块长度",
    text_chunk_target_min: "文本块目标长度下限",
    text_chunk_target_max: "文本块目标长度上限",
    text_chunk_max_chars: "文本块最大长度",
    text_chunk_min_chars: "文本块最小有效长度",
    text_shingle_size: "Shingle 长度",
    max_candidate_pairs: "候选召回上限",
    max_matches_per_pair: "每组合最大证据数",
    merge_gap_chars: "相邻证据融合间隔",
    text_cross_type_guard_chars: "跨章节命中长度门槛",
    tender_exclusion_ratio: "招标公共内容豁免阈值",
    template_min_companies: "共同模板最少企业数",
    template_max_informativeness: "模板最大信息量阈值",
    template_max_chars_guard: "模板字数保护上限",
    structure_min_titles: "结构比对最少标题数",
    structure_title_ratio: "结构标题相似阈值",
    structure_table_min: "结构比对最少表格数",
    risk_text_high_similarity: "文本高风险加权相似度阈值",
    risk_text_medium_similarity: "文本中风险加权相似度阈值",
    similar_name_ratio: "近名相似度阈值",
    name_match_modes: "姓名匹配方式",
    key_positions: "关键岗位范围（留空 = 不筛选）",
    risk_personnel_high_count: "人员高风险人数阈值",
    risk_personnel_medium_count: "人员中风险人数阈值",
    price_cv: "变异系数阈值",
    price_close_deviation: "报价偏差率阈值",
    price_sequence_tolerance: "等差数列误差阈值",
    special_tail: "特殊尾数取值",
    common_tail_values: "常见取整尾数",
    tail_concentration_min_count: "尾数集中最少家数",
    price_line_item_min_shared: "逐项单价雷同的最少共同分项数",
    price_line_item_min_identical: "逐项单价完全相同的最少条数",
    price_line_item_min_ratio: "逐项单价相同的占比阈值",
    price_line_item_identical_tolerance: "单价「完全相同」相对容差",
    price_matrix_outlier_ratio: "矩阵偏离中位价比例",
    price_proportional_min_shared: "等比例浮动最少共同分项数",
    price_proportional_min_ratio_diff: "等比例浮动最小系数偏差",
    price_proportional_tolerance: "等比例浮动容差",
    price_proportional_min_count: "等比例浮动最少命中条数",
    price_proportional_min_ratio: "等比例浮动最低命中占比",
    price_total_sum_tolerance: "总价与分项汇总偏差容差",
    price_amount_case_consistency: "大小写金额一致性检查",
    id_card_match: "身份证号匹配规则",
    certificate_match: "证书编号匹配规则",
    title_filter: "常见称谓过滤规则",
    ocr_enabled: "启用 OCR 识别",
    ocr_provider: "OCR 调用方式",
    baidu_api_key: "百度 API Key",
    baidu_secret_key: "百度 Secret Key",
    baidu_language_type: "识别语言",
    baidu_detect_direction: "检测图片朝向",
    baidu_probability: "返回识别置信度",
    ocr_timeout_seconds: "单页识别超时（秒）",
    ocr_max_file_mb: "单次 OCR 文件大小上限（MB）",
    semantic_enabled: "启用语义查重",
    semantic_provider: "调用方式",
    semantic_endpoint: "Embedding 接口地址",
    semantic_model: "模型名称",
    semantic_api_key: "API Key（可选）",
    semantic_min_score: "最低余弦相似度",
    semantic_top_k: "每组合最大召回数",
    semantic_timeout_seconds: "请求超时（秒）",
    llm_enabled: "启用大模型（LLM）",
    llm_provider: "调用方式",
    llm_endpoint: "Chat Completions 接口地址",
    llm_model: "模型名称",
    llm_api_key: "API Key（可选）",
    llm_reasoning_effort: "推理强度（reasoning_effort）",
    llm_timeout_seconds: "请求超时（秒）",
    llm_temperature: "采样温度",
    llm_extract_prompt: "招标条款提取 Prompt",
    llm_review_prompt: "合规偏离核验 Prompt",
    oa_base_url: "OA 地址",
    oa_secret_key: "OA 接口密钥",
    oa_api_identifier: "OA 接口标识",
    oa_token_expire_minutes: "令牌有效期（分钟）",
    oa_time_offset_seconds: "时间偏移（秒）",
    max_companies_per_project: "单项目投标企业上限",
    max_documents_per_target: "单目标文档份数上限",
  }[key] || key;
}

function ruleParamValue(value) {
  if (typeof value === "boolean") return value ? "启用" : "关闭";
  if (Array.isArray(value)) return value.join("、");
  if (typeof value === "number") return String(value);
  return String(value ?? "—");
}

function isRulePromptKey(key) {
  return key === "llm_extract_prompt" || key === "llm_review_prompt";
}

/* 详情/历史里的长文本：等宽多行预格式化，保持换行且不撑破布局 */
function ruleParamCell(key, value) {
  if (isRulePromptKey(key)) {
    const text = String(value ?? "").trim();
    return `<pre class="rule-prompt">${esc(text || "系统默认")}</pre>`;
  }
  return esc(ruleParamDisplay(key, value));
}

/* 敏感参数在清单里只显示「已配置 / 未配置」，不显示真实值 */
function ruleParamDisplay(key, value) {
  if (key === "baidu_api_key" || key === "baidu_secret_key" || key === "semantic_api_key" || key === "ocr_api_token" || key === "llm_api_key" || key === "oa_secret_key") {
    return String(value || "").trim() ? "已配置" : "未配置";
  }
  if (key === "semantic_provider") {
    const found = SEMANTIC_PROVIDER_OPTIONS.find(([code]) => code === value);
    return found ? found[1] : ruleParamValue(value);
  }
  if (key === "llm_provider") {
    const found = LLM_PROVIDER_OPTIONS.find(([code]) => code === value);
    return found ? found[1] : ruleParamValue(value);
  }
  if (key === "llm_reasoning_effort") {
    const found = LLM_REASONING_EFFORT_OPTIONS.find(([code]) => code === (value || ""));
    return found ? found[1] : ruleParamValue(value);
  }
  return ruleParamValue(value);
}

/* 数值参数的安全区间。缺省时按当前值推断，保证合法输入不受影响。 */
const RULE_PARAM_BOUND = {
  text_similarity: { min: 0, max: 1, step: 0.01 },
  text_lsh_threshold: { min: 0, max: 1, step: 0.01 },
  tender_exclusion_ratio: { min: 0, max: 1, step: 0.01 },
  price_cv: { min: 0, max: 1, step: 0.001 },
  price_close_deviation: { min: 0, max: 1, step: 0.001 },
  price_sequence_tolerance: { min: 0, max: 1, step: 0.001 },
  similar_name_ratio: { min: 0, max: 1, step: 0.01 },
  risk_text_high_similarity: { min: 0, max: 1, step: 0.01 },
  risk_text_medium_similarity: { min: 0, max: 1, step: 0.01 },
  text_min_match_chars: { min: 1, max: 5000, step: 1 },
  text_min_block_chars: { min: 1, max: 5000, step: 1 },
  text_chunk_target_min: { min: 1, max: 10000, step: 1 },
  text_chunk_target_max: { min: 1, max: 10000, step: 1 },
  text_chunk_max_chars: { min: 1, max: 20000, step: 1 },
  text_chunk_min_chars: { min: 1, max: 5000, step: 1 },
  text_shingle_size: { min: 1, max: 10, step: 1 },
  max_candidate_pairs: { min: 1, max: 1000000, step: 100 },
  max_matches_per_pair: { min: 1, max: 10000, step: 1 },
  merge_gap_chars: { min: 0, max: 10000, step: 1 },
  text_cross_type_guard_chars: { min: 0, max: 10000, step: 1 },
  risk_personnel_high_count: { min: 0, max: 1000, step: 1 },
  risk_personnel_medium_count: { min: 0, max: 1000, step: 1 },
  tail_concentration_min_count: { min: 0, max: 100, step: 1 },
  price_line_item_min_shared: { min: 1, max: 1000, step: 1 },
  price_line_item_min_identical: { min: 1, max: 1000, step: 1 },
  price_line_item_min_ratio: { min: 0, max: 1, step: 0.01 },
  price_line_item_identical_tolerance: { min: 0, max: 1, step: 0.0001 },
  price_matrix_outlier_ratio: { min: 0, max: 1, step: 0.01 },
  price_proportional_min_shared: { min: 1, max: 1000, step: 1 },
  price_proportional_min_ratio_diff: { min: 0, max: 1, step: 0.001 },
  price_proportional_tolerance: { min: 0, max: 1, step: 0.001 },
  price_proportional_min_count: { min: 1, max: 1000, step: 1 },
  price_proportional_min_ratio: { min: 0, max: 1, step: 0.01 },
  price_total_sum_tolerance: { min: 0, max: 1, step: 0.001 },
  structure_min_titles: { min: 1, max: 50, step: 1 },
  structure_title_ratio: { min: 0, max: 1, step: 0.01 },
  structure_table_min: { min: 1, max: 50, step: 1 },
  semantic_min_score: { min: 0, max: 1, step: 0.01 },
  semantic_top_k: { min: 1, max: 200, step: 1 },
  semantic_timeout_seconds: { min: 1, max: 600, step: 1 },
  llm_timeout_seconds: { min: 5, max: 300, step: 1 },
  llm_temperature: { min: 0, max: 1, step: 0.01 },
  oa_token_expire_minutes: { min: 1, max: 1440, step: 1 },
  oa_time_offset_seconds: { min: -3600, max: 3600, step: 1 },
  max_companies_per_project: { min: 2, max: 200, step: 1 },
  max_documents_per_target: { min: 1, max: 200, step: 1 },
};

function ruleParamBound(key, value) {
  const bound = RULE_PARAM_BOUND[key];
  if (bound) return bound;
  const magnitude = Math.max(Math.abs(Number(value) || 0), 1);
  return { min: 0, max: magnitude * 100, step: Number.isInteger(value) ? 1 : 0.01 };
}

function ruleDimButton(item, isCurrent) {
  const version = item.active;
  return `<button type="button" class="rule-dim${isCurrent ? " active" : ""}" data-dim="${esc(item.dimension)}" aria-pressed="${isCurrent}">
      <span class="name">${esc(item.label)}</span>
      <span class="meta">${version ? `v${num(version.version_no)} · ${esc(version.status_label)}` : "未配置"}</span>
    </button>`;
}

function databaseDimButton(isCurrent) {
  return `<button type="button" class="rule-dim${isCurrent ? " active" : ""}" data-dim="database" aria-pressed="${isCurrent}">
      <span class="name">数据库连接</span>
      <span class="meta">${isCurrent ? "连接与自动重启" : "连接配置"}</span>
    </button>`;
}

function bindSystemDimNav(container) {
  $$("[data-dim]", container).forEach((button) => button.addEventListener("click", () => {
    systemRuleDim = button.dataset.dim;
    renderSystemRules(container);
  }));
}

/* 数据库连接配置：测试连接、保存并自动重启、恢复默认 */
async function renderSystemDatabasePanel(container, dimNav) {
  const config = await api("/system/database");
  const dbType = config.db_type || "postgresql";
  const sourceLabel = config.source === "override" ? "页面配置" : ".env 默认";
  const summary = `${dbType} · ${config.host || "—"}:${config.port ?? "—"} / ${config.database || "—"}`;
  const typeOptions = [["postgresql", "PostgreSQL"], ["mysql", "MySQL 8"]];
  const extraType = dbType && !typeOptions.some(([value]) => value === dbType)
    ? `<option value="${esc(dbType)}" selected>${esc(dbType)}</option>`
    : "";
  const optionsHtml = typeOptions.map(([value, label]) =>
    `<option value="${value}" ${value === dbType ? "selected" : ""}>${label}</option>`).join("") + extraType;
  const portValue = config.port ?? (dbType === "mysql" ? 3306 : 5432);
  const passwordValue = config.has_password ? "********" : "";

  container.innerHTML = `
    <div class="rule-layout">
      <nav class="rule-dims" role="tablist" aria-label="系统配置">
        ${dimNav}
      </nav>
      <div class="rule-main">
        <div class="card db-config-card">
          <div class="row" style="margin-bottom:12px">
            <h2 style="margin:0">数据库连接</h2>
            <span class="spacer"></span>
            ${pill(config.source === "override" ? "active" : "none", sourceLabel)}
          </div>
          <div class="db-status-bar">
            <div><span class="small muted">当前生效</span> <strong class="mono">${esc(summary)}</strong></div>
            <div class="small muted">${config.source === "override" && config.updated_at ? `更新于 ${esc(fmtDate(config.updated_at))} · ` : ""}保存后自动重启 api 与解析 / 分析 Worker</div>
          </div>
          <form id="db-config-form" class="db-config-form" autocomplete="off" novalidate>
            <div class="form-row">
              <label for="db-type">数据库类型</label>
              <select id="db-type" name="db_type">${optionsHtml}</select>
            </div>
            <div class="form-row">
              <label for="db-host">主机地址</label>
              <input id="db-host" name="host" value="${esc(config.host || "")}" placeholder="例如 db 或 10.0.0.8" required />
            </div>
            <div class="form-row">
              <label for="db-port">端口</label>
              <input id="db-port" name="port" type="number" min="1" max="65535" value="${esc(portValue)}" required />
            </div>
            <div class="form-row">
              <label for="db-name">数据库名</label>
              <input id="db-name" name="database" value="${esc(config.database || "")}" placeholder="bid_inspection" required />
            </div>
            <div class="form-row">
              <label for="db-user">账号</label>
              <input id="db-user" name="username" value="${esc(config.username || "")}" autocomplete="off" required />
            </div>
            <div class="form-row">
              <label for="db-password">密码</label>
              <input id="db-password" name="password" type="password" value="${esc(passwordValue)}" autocomplete="new-password"
                placeholder="${config.has_password ? "已保存密码不回显，保留 ******** 表示不修改" : "请输入数据库密码"}" />
            </div>
          </form>
          <div class="db-config-actions">
            <button type="button" class="btn" id="db-test-btn">${icon("refresh")}测试连接</button>
            <span class="spacer"></span>
            ${config.source === "override" ? `<button type="button" class="btn danger" id="db-reset-btn">恢复默认配置</button>` : ""}
            <button type="button" class="btn primary" id="db-save-btn">${icon("check")}保存并重启生效</button>
          </div>
          <div id="db-restart-status" class="db-restart-status hidden" role="status" aria-live="polite"></div>
        </div>
      </div>
    </div>`;

  bindSystemDimNav(container);

  const typeSelect = $("#db-type", container);
  const portInput = $("#db-port", container);
  typeSelect?.addEventListener("change", () => {
    const defaults = { postgresql: "5432", mysql: "3306" };
    const currentPort = String(portInput?.value || "").trim();
    if (portInput && defaults[typeSelect.value] && (!currentPort || currentPort === "5432" || currentPort === "3306")) {
      portInput.value = defaults[typeSelect.value];
    }
  });

  const collect = () => ({
    db_type: typeSelect?.value || "postgresql",
    host: ($("#db-host", container)?.value || "").trim(),
    port: Number($("#db-port", container)?.value || 0),
    database: ($("#db-name", container)?.value || "").trim(),
    username: ($("#db-user", container)?.value || "").trim(),
    password: $("#db-password", container)?.value || "",
  });

  const testBtn = $("#db-test-btn", container);
  testBtn?.addEventListener("click", () => withBusy(testBtn, async () => {
    try {
      const result = await api("/system/database/test", { method: "POST", body: collect() });
      toast(result.message || "数据库连接正常", "success");
    } catch (error) { toast(error.message, "error"); }
  }, "测试中…"));

  const saveBtn = $("#db-save-btn", container);
  saveBtn?.addEventListener("click", async () => {
    const confirmed = await confirmDialog({
      title: "保存数据库配置",
      message: "保存后将自动重启服务并在新库建表，约需 5~10 秒，随后需重新登录。",
      confirmLabel: "保存并重启",
    });
    if (!confirmed) return;
    let result;
    try {
      result = await withBusy(saveBtn, () => api("/system/database", {
        method: "PUT",
        body: { ...collect(), auto_restart: true },
      }), "保存中…");
    } catch (error) { toast(error.message, "error"); return; }
    if (result?.restarting) await handleDatabaseRestart(container, result?.boot_id);
    else {
      toast(result?.message || "数据库配置已保存", "success");
      renderSystemRules(container);
    }
  });

  const resetBtn = $("#db-reset-btn", container);
  resetBtn?.addEventListener("click", async () => {
    const confirmed = await confirmDialog({
      title: "恢复默认数据库配置",
      message: "删除页面配置并恢复使用 .env 默认数据库，保存后将自动重启服务。",
      confirmLabel: "恢复并重启",
      danger: true,
    });
    if (!confirmed) return;
    let result;
    try {
      result = await withBusy(resetBtn, () => api("/system/database", {
        method: "DELETE",
        body: { auto_restart: true },
      }), "处理中…");
    } catch (error) { toast(error.message, "error"); return; }
    if (result?.restarting) await handleDatabaseRestart(container, result?.boot_id);
    else {
      toast(result?.message || "已恢复默认数据库配置", "success");
      renderSystemRules(container);
    }
  });
}

/* 服务自动重启：先记下旧进程 boot_id，再等 2 秒并轮询 /health 最多 45 秒 */
async function handleDatabaseRestart(container, oldBootId = null) {
  const status = $("#db-restart-status", container);
  const controls = $$("input, select, button", container);
  controls.forEach((el) => { el.disabled = true; });
  if (status) {
    status.classList.remove("hidden");
    status.innerHTML = `<span class="spinner" aria-hidden="true"></span><span>服务重启中，请稍候…</span>`;
  }
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const readBootId = async () => {
    try {
      const response = await fetch("/health", { cache: "no-store" });
      if (!response.ok) return null;
      const data = await response.json();
      return data && data.boot_id ? String(data.boot_id) : null;
    } catch (_) { return null; }
  };
  if (!oldBootId) oldBootId = await readBootId();
  await sleep(2000);
  const deadline = Date.now() + 45000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch("/health", { cache: "no-store" });
      if (response.ok) {
        let newBootId = null;
        try {
          const data = await response.json();
          if (data && data.boot_id) newBootId = String(data.boot_id);
        } catch (_) { /* 非 JSON 响应按旧逻辑处理 */ }
        const restarted = !oldBootId || (newBootId && newBootId !== oldBootId);
        if (restarted) {
          toast("服务已重启，请重新登录", "success");
          logout();
          if (location.hash !== "#/login") location.hash = "#/login";
          return;
        }
      }
    } catch (_) { /* 重启期间短暂连接失败属于预期 */ }
    await sleep(2000);
  }
  controls.forEach((el) => { el.disabled = false; });
  if (status) status.innerHTML = `<span>服务重启超时，请稍后刷新页面或查看容器日志。</span>`;
  toast("服务重启超时，请稍后刷新页面", "error");
}

async function renderSystemRules(container) {
  const data = await api("/system/rules");
  const isAdmin = state.user && state.user.role === "admin";
  const dimensions = data.dimensions || [];
  const versionsByDimension = {};
  (data.versions || []).forEach((version) => {
    (versionsByDimension[version.dimension] = versionsByDimension[version.dimension] || []).push(version);
  });
  if (systemRuleDim === "database") {
    const dimNav = dimensions.map((item) => ruleDimButton(item, false)).join("") + databaseDimButton(true);
    await renderSystemDatabasePanel(container, dimNav);
    return;
  }

  const dimension = dimensions.find((item) => item.dimension === systemRuleDim) || dimensions[0];
  if (!dimension) {
    container.innerHTML = `<div class="empty">暂无检测规则。</div>`;
    return;
  }
  systemRuleDim = dimension.dimension;
  const active = dimension.active;
  const params = (active && active.params) || dimension.default_params || {};
  const history = versionsByDimension[dimension.dimension] || [];

  const dimNav = dimensions.map((item) => ruleDimButton(item, item.dimension === systemRuleDim)).join("") + databaseDimButton(false);

  const groups = (RULE_PARAM_GROUPS[systemRuleDim] || []).map((group) => {
    const rows = group.keys
      .filter((key) => key in params)
      .map((key) => `
        <dt title="${esc(RULE_PARAM_HINTS[key] || "")}">${esc(ruleParamLabel(key))}</dt>
        <dd>${ruleParamCell(key, params[key])}</dd>`).join("");
    const wide = group.keys.some(isRulePromptKey) ? " rule-group-wide" : "";
    return rows ? `<section class="rule-group${wide}"><h3>${esc(group.title)}</h3><dl class="kv">${rows}</dl></section>` : "";
  }).join("");

  const ocrCredentialReady = params.ocr_provider === "http"
    ? Boolean(params.ocr_endpoint)
    : Boolean(params.baidu_api_key);
  const ocrPanel = systemRuleDim === "ocr" ? `
    <div class="rule-switch-row">
      <label class="switch">
        <input type="checkbox" id="ocr-enabled" ${params.ocr_enabled ? "checked" : ""} ${isAdmin ? "" : "disabled"}>
        <span class="switch-track" aria-hidden="true"></span>
        <span class="switch-text">启用 OCR 识别</span>
      </label>
    </div>
    <div class="rule-ocr-bar">
      <span class="small">调用方式 <strong>${esc(params.ocr_provider === "http" ? "外部 OCR 容器（HTTP）" : "百度智能云 OCR")}</strong></span>
      <span class="spacer"></span>
      <span class="small muted">凭据 ${ocrCredentialReady ? "已配置" : "未配置"}</span>
      <span class="small muted">单次上限 ${num(params.ocr_max_file_mb, 6)} MB</span>
      ${isAdmin ? `<button type="button" class="btn small" id="ocr-test">${icon("refresh")}测试连接</button>` : ""}
    </div>` : "";

  const semanticPanel = systemRuleDim === "semantic" ? `
    <div class="rule-switch-row">
      <label class="switch">
        <input type="checkbox" id="semantic-enabled" ${params.semantic_enabled ? "checked" : ""} ${isAdmin ? "" : "disabled"}>
        <span class="switch-track" aria-hidden="true"></span>
        <span class="switch-text">启用语义查重（Embedding）</span>
      </label>
    </div>
    <div class="rule-ocr-bar">
      <span class="small">接口 <strong>${esc(params.semantic_endpoint || "未配置")}</strong></span>
      <span class="spacer"></span>
      <span class="small muted">模型 ${esc(params.semantic_model || "—")}</span>
      <span class="small muted">阈值 ${num(params.semantic_min_score, 0.85)}</span>
      ${isAdmin ? `<button type="button" class="btn small" id="semantic-test">${icon("refresh")}测试连接</button>` : ""}
    </div>` : "";

  const llmPanel = systemRuleDim === "llm" ? `
    <div class="rule-switch-row">
      <label class="switch">
        <input type="checkbox" id="llm-enabled" ${params.llm_enabled ? "checked" : ""} ${isAdmin ? "" : "disabled"}>
        <span class="switch-track" aria-hidden="true"></span>
        <span class="switch-text">启用大模型（LLM）</span>
      </label>
    </div>
    <div class="rule-ocr-bar">
      <span class="small">接口 <strong>${esc(params.llm_endpoint || "未配置")}</strong></span>
      <span class="spacer"></span>
      <span class="small muted">模型 ${esc(params.llm_model || "—")}</span>
      ${params.llm_reasoning_effort ? `<span class="small muted">推理强度 ${esc(params.llm_reasoning_effort)}</span>` : ""}
      <span class="small muted">温度 ${num(params.llm_temperature, 0.1)}</span>
      ${isAdmin ? `<button type="button" class="btn small" id="llm-test">${icon("refresh")}测试连接</button>` : ""}
    </div>` : "";

  const oaEnabled = /^https?:\/\//i.test(String(params.oa_base_url || "").trim());
  const oaPanel = systemRuleDim === "oa" ? `
    <div class="rule-ocr-bar">
      <span class="small">OA 登录 <strong>${oaEnabled ? "已启用" : "未启用"}</strong></span>
      <span class="small muted">地址 ${esc(params.oa_base_url || "未配置")}</span>
      <span class="spacer"></span>
      <span class="small muted">密钥 ${params.oa_secret_key ? "已配置" : "未配置"}</span>
      ${isAdmin ? `<button type="button" class="btn small" id="oa-test">${icon("refresh")}测试连接</button>` : ""}
    </div>` : "";

  const historyRows = history.map((version) => {
    const changed = (version.changed || []).map((item) => `
      <tr><td>${esc(ruleParamLabel(item.key))}</td>
        <td class="mono small">${ruleParamCell(item.key, item.before)}</td>
        <td class="mono small">${ruleParamCell(item.key, item.after)}</td></tr>`).join("");
    return `<tr>
      <td>#${num(version.version_no)}</td>
      <td>${pill(version.status, version.status_label)}</td>
      <td>${esc(version.created_by_name || "—")}</td>
      <td>${fmtDate(version.created_at)}</td>
      <td>${esc(version.change_reason || "—")}</td>
      <td><details><summary class="small">查看差异</summary>
        ${changed ? `<table><thead><tr><th>参数</th><th>修改前</th><th>修改后</th></tr></thead><tbody>${changed}</tbody></table>` : `<div class="small muted">无参数变更</div>`}
      </details></td>
    </tr>`;
  }).join("");

  container.innerHTML = `
    <div class="rule-layout">
      <nav class="rule-dims" role="tablist" aria-label="检测规则维度">
        ${dimNav}
      </nav>
      <div class="rule-main">
        <div class="card">
          <div class="row">
            <h2 style="margin:0">${esc(dimension.label)}</h2>
            <span class="spacer"></span>
            ${active ? `<span class="small muted">当前生效 v${num(active.version_no)} · ${fmtDate(active.activated_at)} · ${esc(active.created_by_name || "系统")}</span>` : `<span class="small muted">尚未创建规则版本</span>`}
            ${isAdmin ? `<button class="btn small primary" data-new-rule="${esc(dimension.dimension)}">${icon("plus")}新建版本</button>` : ""}
          </div>
          ${ocrPanel}
          ${semanticPanel}
          ${llmPanel}
          ${oaPanel}
          ${groups ? `<div class="rule-groups">${groups}</div>` : `<div class="muted small" style="margin-top:12px">该维度暂无参数。</div>`}
          ${(active && (active.not_enforced_params || []).length) ? `<div class="warn-box small">以下参数在 V1.0 仅记录与展示，尚未接入检测引擎：${esc((active.not_enforced_params || []).map(ruleParamLabel).join("、"))}</div>` : ""}
        </div>
        <div class="card">
          <div class="row" style="margin-bottom:10px">
            <h2 style="margin:0">版本历史</h2>
            <span class="spacer"></span>
            <span class="small muted">共 ${history.length} 个版本</span>
          </div>
          ${historyRows ? `<div class="table-scroll"><table><thead><tr><th>版本</th><th>状态</th><th>修改人</th><th>修改时间</th><th>修改原因</th><th>变更前后</th></tr></thead><tbody>${historyRows}</tbody></table></div>` : `<div class="small muted">暂无历史版本</div>`}
        </div>
      </div>
    </div>`;

  bindSystemDimNav(container);

  $$("[data-new-rule]", container).forEach((button) => button.addEventListener("click", () => {
    openRuleVersionModal(dimension, data, container);
  }));

  const ocrToggle = $("#ocr-enabled", container);
  ocrToggle?.addEventListener("change", async () => {
    const enabled = ocrToggle.checked;
    ocrToggle.disabled = true;
    try {
      await api("/system/rules/versions", {
        method: "POST",
        body: {
          dimension: "ocr",
          params: { ...params, ocr_enabled: enabled },
          change_reason: enabled ? "启用 OCR 识别" : "停用 OCR 识别",
          activate: true,
          confirmed: true,
        },
      });
      toast(enabled ? "已启用 OCR 识别" : "已停用 OCR 识别", "success");
    } catch (error) {
      toast(error.message, "error");
      ocrToggle.checked = !enabled;
    }
    await renderSystemRules(container);
  });

  const testBtn = $("#ocr-test", container);
  testBtn?.addEventListener("click", () => withBusy(testBtn, async () => {
    try {
      const result = await api("/system/ocr/test", { method: "POST", body: {} });
      toast(result.message, "success");
    } catch (error) { toast(error.message, "error"); }
  }, "测试中…"));

  const semanticToggle = $("#semantic-enabled", container);
  semanticToggle?.addEventListener("change", async () => {
    const enabled = semanticToggle.checked;
    semanticToggle.disabled = true;
    try {
      await api("/system/rules/versions", {
        method: "POST",
        body: {
          dimension: "semantic",
          params: {
            ...params,
            semantic_enabled: enabled,
            semantic_provider: enabled && (!params.semantic_provider || params.semantic_provider === "none") ? "http" : params.semantic_provider,
          },
          change_reason: enabled ? "启用语义查重" : "停用语义查重",
          activate: true,
          confirmed: true,
        },
      });
      toast(enabled ? "已启用语义查重" : "已停用语义查重", "success");
    } catch (error) {
      toast(error.message, "error");
      semanticToggle.checked = !enabled;
    }
    await renderSystemRules(container);
  });

  const semanticTestBtn = $("#semantic-test", container);
  semanticTestBtn?.addEventListener("click", () => withBusy(semanticTestBtn, async () => {
    try {
      const result = await api("/system/semantic/test", { method: "POST", body: {} });
      toast(result.message, "success");
    } catch (error) { toast(error.message, "error"); }
  }, "测试中…"));

  const llmToggle = $("#llm-enabled", container);
  llmToggle?.addEventListener("change", async () => {
    const enabled = llmToggle.checked;
    llmToggle.disabled = true;
    try {
      await api("/system/rules/versions", {
        method: "POST",
        body: {
          dimension: "llm",
          params: {
            ...params,
            llm_enabled: enabled,
            llm_provider: enabled && (!params.llm_provider || params.llm_provider === "none") ? "http" : params.llm_provider,
          },
          change_reason: enabled ? "启用大模型（LLM）" : "停用大模型（LLM）",
          activate: true,
          confirmed: true,
        },
      });
      toast(enabled ? "已启用大模型（LLM）" : "已停用大模型（LLM）", "success");
    } catch (error) {
      toast(error.message, "error");
      llmToggle.checked = !enabled;
    }
    await renderSystemRules(container);
  });

  const llmTestBtn = $("#llm-test", container);
  llmTestBtn?.addEventListener("click", () => withBusy(llmTestBtn, async () => {
    try {
      const result = await api("/system/llm/test", {
        method: "POST",
        body: { reasoning_effort: params.llm_reasoning_effort || "" },
      });
      toast(result.message, "success");
    } catch (error) { toast(error.message, "error"); }
  }, "测试中…"));

  const oaTestBtn = $("#oa-test", container);
  oaTestBtn?.addEventListener("click", () => withBusy(oaTestBtn, async () => {
    try {
      const result = await api("/system/oa/test", {
        method: "POST",
        body: { oa_base_url: params.oa_base_url || "" },
      });
      toast(result.message, result.ok === false ? "error" : "success");
    } catch (error) { toast(error.message, "error"); }
  }, "测试中…"));
}

/* 编辑表单里的一个参数控件 */
function ruleParamField(key, value, providers, defaults) {
  const label = ruleParamLabel(key);
  const hint = RULE_PARAM_HINTS[key] || "";
  const kind = RULE_PARAM_KINDS[key]
    || (typeof value === "boolean" ? "switch"
      : (typeof value === "number" ? "number" : (Array.isArray(value) ? "list" : "text")));
  if (kind === "textarea") {
    return `<label class="small">${esc(label)}
      <div class="rule-prompt-edit">
        <textarea rows="6" name="param" data-param="${esc(key)}" data-kind="textarea"
          maxlength="4000">${esc(value ?? "")}</textarea>
        <button type="button" class="btn small" data-reset-default="${esc(key)}">恢复默认</button>
      </div>
      <span class="field-hint">${esc(hint)}</span>
    </label>`;
  }
  if (kind === "switch") {
    return `<label class="switch-row">
      <input type="checkbox" name="param" data-param="${esc(key)}" ${value ? "checked" : ""}>
      <span class="switch-track" aria-hidden="true"></span>
      <span class="switch-text">${esc(label)}</span>
    </label>`;
  }
  if (kind === "secret") {
    return `<label class="small">${esc(label)}
      <input type="password" name="param" data-param="${esc(key)}" data-kind="secret" value="" autocomplete="new-password"
        placeholder="${value ? "已配置，留空表示不修改" : (key === "oa_secret_key" ? "请输入 OA 接口密钥" : "请输入 API Key / 凭据")}">
      <span class="field-hint">${esc(hint)}${value ? " · 已配置，留空表示不修改" : ""}
        <button type="button" class="link-btn" data-clear-secret>清除</button>
      </span>
    </label>`;
  }
  if (kind === "semantic_provider") {
    const options = SEMANTIC_PROVIDER_OPTIONS.map(([code, text]) =>
      `<option value="${esc(code)}" ${code === value ? "selected" : ""}>${esc(text)}</option>`).join("");
    return `<label class="small">${esc(label)}
      <select name="param" data-param="${esc(key)}" data-kind="provider">${options}</select>
    </label>`;
  }
  if (kind === "llm_provider") {
    const options = LLM_PROVIDER_OPTIONS.map(([code, text]) =>
      `<option value="${esc(code)}" ${code === value ? "selected" : ""}>${esc(text)}</option>`).join("");
    return `<label class="small">${esc(label)}
      <select name="param" data-param="${esc(key)}" data-kind="provider">${options}</select>
      <span class="field-hint">${esc(hint)}</span>
    </label>`;
  }
  if (kind === "reasoning_effort") {
    const current = value || "";
    const options = LLM_REASONING_EFFORT_OPTIONS.map(([code, text]) =>
      `<option value="${esc(code)}" ${code === current ? "selected" : ""}>${esc(text)}</option>`).join("");
    return `<label class="small">${esc(label)}
      <select name="param" data-param="${esc(key)}" data-kind="reasoning_effort">${options}</select>
      <span class="field-hint">${esc(hint)}</span>
    </label>`;
  }
  if (kind === "provider") {
    const options = (providers || []).map((item) =>
      `<option value="${esc(item.value)}" ${item.value === value ? "selected" : ""}>${esc(item.label)}</option>`).join("");
    return `<label class="small">${esc(label)}
      <select name="param" data-param="${esc(key)}" data-kind="provider">${options}</select>
      <span class="field-hint">${esc(hint)}</span>
    </label>`;
  }
  if (kind === "language") {
    const options = OCR_LANGUAGE_OPTIONS.map(([code, text]) =>
      `<option value="${code}" ${code === value ? "selected" : ""}>${text}（${code}）</option>`).join("");
    return `<label class="small">${esc(label)}
      <select name="param" data-param="${esc(key)}" data-kind="language">${options}</select>
      <span class="field-hint">${esc(hint)}</span>
    </label>`;
  }
  if (kind === "size") {
    return `<label class="small">${esc(label)}<input type="number" min="1" max="6" step="1" name="param" data-param="${esc(key)}" value="${esc(value)}" data-kind="number"><span class="field-hint">${esc(hint)}</span></label>`;
  }
  if (kind === "number") {
    /* 给数值参数一个安全区间，越界由提交前的 validate() 拦下 */
    const bound = ruleParamBound(key, value);
    return `<label class="small">${esc(label)}<input type="number" min="${bound.min}" max="${bound.max}" step="${bound.step}" name="param" data-param="${esc(key)}" value="${esc(value)}" data-kind="number"><span class="field-hint">${esc(hint)}</span></label>`;
  }
  if (kind === "list") {
    return `<label class="small">${esc(label)}（逗号分隔）<input type="text" name="param" data-param="${esc(key)}" value="${esc((value || []).join(","))}" data-kind="list"><span class="field-hint">${esc(hint)}</span></label>`;
  }
  return `<label class="small">${esc(label)}<input type="text" name="param" data-param="${esc(key)}" value="${esc(value)}"><span class="field-hint">${esc(hint)}</span></label>`;
}

function openRuleVersionModal(dimension, data, container) {
  if (!dimension) return;
  const active = dimension.active;
  const params = active ? active.params : dimension.default_params;
  /* 参数键一律走 data-param（值在 value 里）：用 value 当键会把 {text_similarity: 0.6}
     提交成 {"0.6": 0.6}，阈值被静默写坏。 */
  const defaults = dimension.default_params || {};
  const fields = Object.entries(params || {}).map(([key, value]) =>
    ruleParamField(key, value, data?.ocr_providers, defaults)).join("");

  const modal = openModal({
    title: `新建规则版本 · ${dimension.label}`,
    wide: true,
    body: `
      <form id="rule-version-form">
        <div class="form-row">${fields}</div>
        <label class="small">修改原因（必填）<textarea id="rule-reason" placeholder="说明本次调整的依据"></textarea></label>
        <label class="small"><input type="checkbox" id="rule-confirm"> 我已确认本次规则变更内容</label>
      </form>`,
    footer: `
      ${dimension.dimension === "ocr" ? `<button type="button" class="btn" id="rule-ocr-test">${icon("refresh")}测试连接</button>` : ""}
      <button type="button" class="btn" data-close>取消</button>
      <button type="button" class="btn primary" id="rule-save-active">保存并立即生效</button>`,
  });

  const collect = () => {
    const result = {};
    $$("[name=param]", modal.root).forEach((input) => {
      const key = input.dataset.param;
      if (!key) return;
      if (input.type === "checkbox") { result[key] = input.checked; return; }
      if (input.dataset.kind === "number") {
        /* 空输入不再静默变成 0，交给 validate() 拦截 */
        const raw = String(input.value ?? "").trim();
        result[key] = raw === "" ? null : Number(raw);
        return;
      }
      if (input.dataset.kind === "list") { result[key] = input.value.split(/[,，]/).map((item) => item.trim()).filter(Boolean); return; }
      if (input.dataset.kind === "secret") {
        // 留空 = 保留原值（回传脱敏占位符）；点「清除」才真正清空
        result[key] = input.dataset.cleared === "1" ? "" : (input.value.trim() || RULE_SECRET_MASK);
        return;
      }
      result[key] = input.value;
    });
    return result;
  };

  $$("[data-reset-default]", modal.root).forEach((button) => button.addEventListener("click", () => {
    const key = button.dataset.resetDefault;
    const input = modal.root.querySelector(`textarea[data-param="${key}"]`);
    if (!input) return;
    const fallback = defaults[key];
    if (typeof fallback === "string") input.value = fallback;
    input.focus();
  }));

  $$("[data-clear-secret]", modal.root).forEach((button) => button.addEventListener("click", () => {
    const input = button.closest("label").querySelector("input");
    if (!input) return;
    input.dataset.cleared = "1";
    input.value = "";
    input.placeholder = "保存后将清空该凭据";
    button.disabled = true;
  }));

  $$("[data-kind=secret]", modal.root).forEach((input) => {
    const clearButton = input.closest("label")?.querySelector("[data-clear-secret]");
    const originalPlaceholder = input.placeholder;
    input.addEventListener("input", () => {
      if (!input.value.trim()) return;
      delete input.dataset.cleared;
      input.placeholder = originalPlaceholder;
      if (clearButton) clearButton.disabled = false;
    });
  });

  /* 提交前逐项校验：空值、非数值、越界都当场指出，不让坏阈值落库 */
  const validate = (payload) => {
    const problems = [];
    $$("[name=param]", modal.root).forEach((input) => {
      const key = input.dataset.param;
      if (!key) return;
      const label = ruleParamLabel(key);
      if (input.dataset.kind === "number") {
        const value = payload[key];
        if (value === null || value === undefined || value === "" || Number.isNaN(value)) {
          problems.push(`「${label}」不能为空`);
          return;
        }
        const bound = ruleParamBound(key, value);
        if (value < bound.min || value > bound.max) {
          problems.push(`「${label}」应在 ${bound.min}–${bound.max} 之间`);
        }
      } else if (input.dataset.kind === "list") {
        /* 关键岗位范围留空 = 不筛选；常见取整尾数允许清空 */
        const optionalList = key === "key_positions" || key === "common_tail_values";
        if (!optionalList && (!Array.isArray(payload[key]) || payload[key].length === 0)) {
          problems.push(`「${label}」至少填写一项`);
        }
      } else if (input.dataset.kind === "textarea") {
        const raw = String(payload[key] ?? "").trim();
        if (raw.length > 4000) {
          problems.push(`「${label}」不能超过 4000 个字符`);
        }
      }
    });
    return problems;
  };

  const save = async () => {
    const reason = $("#rule-reason", modal.root)?.value || "";
    if (!reason.trim()) { toast("请填写修改原因", "error"); return; }
    if (!$("#rule-confirm", modal.root)?.checked) { toast("立即生效需要勾选生效确认", "error"); return; }
    const payload = collect();
    const problems = validate(payload);
    if (problems.length) { toast(problems.slice(0, 2).join("；"), "error"); return; }
    try {
      await api("/system/rules/versions", {
        method: "POST",
        body: {
          dimension: dimension.dimension,
          params: payload,
          change_reason: reason,
          activate: true,
          confirmed: true,
        },
      });
      toast("规则版本已立即生效", "success");
      modal.close();
      if (container) renderSystemRules(container);
      else renderSettingsPage();
    } catch (error) { toast(error.message, "error"); }
  };
  const activeBtn = $("#rule-save-active", modal.root);
  activeBtn?.addEventListener("click", () => withBusy(activeBtn, save, "保存中…"));

  const testBtn = $("#rule-ocr-test", modal.root);
  testBtn?.addEventListener("click", () => withBusy(testBtn, async () => {
    const values = collect();
    const secretOrEmpty = (value) => (value === RULE_SECRET_MASK ? "" : (value || ""));
    try {
      const result = await api("/system/ocr/test", {
        method: "POST",
        body: {
          api_key: secretOrEmpty(values.baidu_api_key),
          secret_key: secretOrEmpty(values.baidu_secret_key),
        },
      });
      toast(result.message, "success");
    } catch (error) { toast(error.message, "error"); }
  }, "测试中…"));
}

async function renderSystemLogs(container, isAdmin) {
  if (!isAdmin) {
    container.innerHTML = `<div class="info-box">审计日志需要系统管理员权限。</div>`;
    return;
  }
  container.innerHTML = skeletonBlock(6);
  const params = new URLSearchParams();
  Object.entries(logFilterState).forEach(([key, value]) => {
    if (key === "page" || key === "page_size") return;
    if (value) params.set(key, value);
  });
  const logPageSize = 50;
  params.set("page", String(logFilterState.page || 1));
  params.set("page_size", String(logPageSize));
  const [options, data] = await Promise.all([
    api("/system/log-options"),
    api(`/system/logs?${params.toString()}`),
  ]);
  const logTotalPages = Math.max(1, Math.ceil(num(data.total) / logPageSize));
  const rows = (data.items || []).map((item) => `
    <tr>
      <td>${esc(item.actor_name || "—")}</td>
      <td>${fmtDate(item.created_at)}</td>
      <td>${esc(item.action_label || item.action)}</td>
      <td>${esc(item.entity_label || item.entity_type)}${item.entity_name ? ` · ${esc(item.entity_name)}` : ""}</td>
      <td>${pill(item.result, item.result_label)}</td>
      <td>${esc(item.source_label || item.source)}</td>
      <td><details><summary class="small">变更前后</summary>
        <div class="rule-diff mono small">修改前：${esc(JSON.stringify(item.before || {}))}<br>修改后：${esc(JSON.stringify(item.after || {}))}</div>
      </details></td>
    </tr>`).join("");
  container.innerHTML = `
    <div class="card">
      <div class="filter-bar filter-bar--logs" style="margin-bottom:12px">
        <div class="filter-field filter-field--select">
          <label for="log-action">操作类型</label>
          <select id="log-action" aria-label="按操作类型筛选">
            <option value="">全部操作</option>
            ${(options.actions || []).map((action) => `<option value="${esc(action.value)}" ${logFilterState.action === action.value ? "selected" : ""}>${esc(action.label)}</option>`).join("")}
          </select>
        </div>
        <div class="filter-field filter-field--select">
          <label for="log-result">操作结果</label>
          <select id="log-result" aria-label="按操作结果筛选">
            <option value="">全部结果</option>
            ${(options.results || []).map((item) => `<option value="${esc(item.value)}" ${logFilterState.result === item.value ? "selected" : ""}>${esc(item.label)}</option>`).join("")}
          </select>
        </div>
        <div class="filter-field filter-field--select">
          <label for="log-source">操作来源</label>
          <select id="log-source" aria-label="按操作来源筛选">
            <option value="">全部来源</option>
            ${(options.sources || []).map((item) => `<option value="${esc(item.value)}" ${logFilterState.source === item.value ? "selected" : ""}>${esc(item.label)}</option>`).join("")}
          </select>
        </div>
        <div class="filter-field filter-field--select">
          <label for="log-actor">操作人</label>
          <select id="log-actor" aria-label="按操作人筛选">
            <option value="">全部操作人</option>
            ${(options.actors || []).map((actor) => `<option value="${esc(actor.id)}" ${logFilterState.actor_id === actor.id ? "selected" : ""}>${esc(actor.name)}</option>`).join("")}
          </select>
        </div>
        <div class="filter-field filter-field--date">
          <label for="log-from">操作时间</label>
          <div class="filter-date-range">
            <input type="date" id="log-from" aria-label="开始时间" value="${esc(logFilterState.date_from)}" title="开始时间">
            <span class="sep" aria-hidden="true">至</span>
            <input type="date" id="log-to" aria-label="结束时间" value="${esc(logFilterState.date_to)}" title="结束时间">
          </div>
        </div>
        <div class="filter-actions">
          <button class="btn primary" id="log-query">${icon("search")}查询</button>
          <button class="btn" id="log-reset">${icon("refresh")}重置</button>
        </div>
      </div>
      ${rows ? `<div class="table-scroll"><table><thead><tr>
        <th>操作人</th><th>操作时间</th><th>操作类型</th><th>操作对象</th><th>操作结果</th><th>操作来源</th><th>变更前后</th>
      </tr></thead><tbody>${rows}</tbody></table></div>` : `<div class="empty">暂无审计日志。</div>`}
      <div class="row" style="margin-top:12px">
        <span class="small muted">第 ${num(data.page) || 1} / ${logTotalPages} 页，共 ${num(data.total)} 条</span>
        <span class="spacer"></span>
        <button class="btn small" id="log-prev" ${(num(data.page) || 1) <= 1 ? "disabled" : ""}>上一页</button>
        <button class="btn small" id="log-next" ${(num(data.page) || 1) >= logTotalPages ? "disabled" : ""}>下一页</button>
      </div>
    </div>`;

  const bind = (selector, key) => {
    const element = $(selector);
    if (element) element.addEventListener("change", () => {
      logFilterState[key] = element.value;
      logFilterState.page = 1;
      renderSystemLogs(container, isAdmin);
    });
  };
  bind("#log-action", "action");
  bind("#log-result", "result");
  bind("#log-source", "source");
  bind("#log-actor", "actor_id");
  bind("#log-from", "date_from");
  bind("#log-to", "date_to");
  const logQueryBtn = $("#log-query");
  logQueryBtn.addEventListener("click", () => withBusy(logQueryBtn, () => renderSystemLogs(container, isAdmin), "查询中…"));
  $("#log-prev")?.addEventListener("click", () => {
    logFilterState.page = Math.max(1, (num(data.page) || 1) - 1);
    renderSystemLogs(container, isAdmin);
  });
  $("#log-next")?.addEventListener("click", () => {
    logFilterState.page = Math.min(logTotalPages, (num(data.page) || 1) + 1);
    renderSystemLogs(container, isAdmin);
  });
  $("#log-reset").addEventListener("click", () => {
    logFilterState = { action: "", result: "", source: "", actor_id: "", date_from: "", date_to: "", page: 1, page_size: 50 };
    renderSystemLogs(container, isAdmin);
  });
}

/* 用户列表的筛选条件：重绘表格时不能把已输入的搜索词丢掉 */
const userListState = { q: "" };

async function renderSystemUsers(container, isAdmin) {
  if (!isAdmin) {
    container.innerHTML = `<div class="info-box">用户管理需要系统管理员权限。</div>`;
    return;
  }
  if (!container.childElementCount) container.innerHTML = skeletonBlock(5);
  /* 搜索框输入会触发整卡重绘，记下焦点位置，重绘后原样还原 */
  const active = document.activeElement;
  const focusId = active && container.contains(active) ? active.id : "";
  const caret = active && typeof active.selectionStart === "number" ? active.selectionStart : null;
  const userQuery = new URLSearchParams();
  if (userListState.q) userQuery.set("q", userListState.q);
  const data = await api(`/system/users${userQuery.toString() ? `?${userQuery}` : ""}`);
  const hasUserFilters = Boolean(userListState.q);
  const rows = (data.items || []).map((user) => {
    const isOa = user.auth_source === "oa";
    return `
    <tr>
      <td>${esc(user.username)}${user.employee_no ? `<div class="small muted mono">${esc(user.employee_no)}</div>` : ""}</td>
      <td class="col-secondary">${esc(user.email || "—")}</td>
      <td>${esc(user.display_name || "—")}</td>
      <td>${esc(user.department || "—")}</td>
      <td>${pill(isOa ? "oa" : "local", isOa ? "OA 账号" : "本地账号")}</td>
      <td>${pill(user.role, user.role_label)}</td>
      <td>${pill(user.is_active ? "ok" : "bad", user.is_active ? "启用" : "禁用")}</td>
      <td>${fmtDate(user.created_at)}</td>
      <td class="row" style="gap:6px">
        <button class="btn small" data-edit-user="${esc(user.id)}" data-username="${esc(user.username)}" data-employee="${esc(user.employee_no || "")}" data-email="${esc(user.email || "")}" data-display="${esc(user.display_name || "")}" data-department="${esc(user.department || "")}" data-auth-source="${esc(user.auth_source || "local")}" data-role="${esc(user.role)}">编辑</button>
        <button class="btn small" data-toggle-user="${esc(user.id)}" data-active="${user.is_active}">${user.is_active ? "禁用" : "启用"}</button>
        ${isOa ? "" : `<button class="btn small" data-reset-user="${esc(user.id)}" data-name="${esc(user.username)}">重置密码</button>`}
      </td>
    </tr>`;
  }).join("");
  container.innerHTML = `
    <div class="card">
      <div class="row" style="margin-bottom:12px">
        <h2 style="margin:0">用户账号</h2>
        <span class="spacer"></span>
        <button class="btn primary" id="create-user">${icon("plus")}新增用户</button>
      </div>
      <div class="filter-bar" style="margin-bottom:14px">
        <div class="filter-field filter-field--search">
          <label for="user-filter-q">搜索用户</label>
          <input type="search" id="user-filter-q" aria-label="搜索用户名、工号、邮箱或显示名" placeholder="用户名 / 工号 / 邮箱 / 显示名" value="${esc(userListState.q)}" />
        </div>
        ${hasUserFilters ? `<div class="filter-actions"><button type="button" class="btn small" id="user-filter-reset">${icon("refresh")}重置筛选</button></div>` : ""}
      </div>
      ${rows ? `<table><thead><tr><th>用户名 / 工号</th><th class="col-secondary">邮箱</th><th>显示名</th><th>部门</th><th>来源</th><th>角色</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`
        : hasUserFilters
          ? `<div class="empty">没有符合当前筛选条件的用户。</div>`
          : `<div class="empty">暂无用户。</div>`}
    </div>`;

  let userSearchTimer = null;
  $("#user-filter-q").addEventListener("input", (event) => {
    userListState.q = event.target.value;
    clearTimeout(userSearchTimer);
    userSearchTimer = setTimeout(() => renderSystemUsers(container, isAdmin), 300);
  });
  $("#user-filter-reset")?.addEventListener("click", () => {
    userListState.q = "";
    renderSystemUsers(container, isAdmin);
  });
  const restore = focusId ? $("#" + focusId, container) : null;
  if (restore) {
    restore.focus({ preventScroll: true });
    if (caret !== null && typeof restore.setSelectionRange === "function") {
      try { restore.setSelectionRange(caret, caret); } catch (_) { /* 数字类输入不支持选区 */ }
    }
  }

  $("#create-user").addEventListener("click", () => {
    const modal = openModal({
      title: "新增用户",
      body: `<form id="create-user-form">
        <label class="small">用户名 *<input type="text" id="new-username" required autocomplete="off"></label>
        <label class="small">工号<input type="text" id="new-employee" autocomplete="off" placeholder="工号与邮箱至少填写一项"></label>
        <label class="small">邮箱<input type="email" id="new-email" autocomplete="off"></label>
        <label class="small">显示名<input type="text" id="new-display"></label>
        <label class="small">初始密码<input type="password" id="new-password" required autocomplete="new-password"></label>
        <label class="small">角色<input type="text" value="普通用户（本地账号）" readonly disabled></label>
      </form>`,
      footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="save-user">创建</button>`,
    });
    const saveBtn = $("#save-user", modal.root);
    saveBtn.addEventListener("click", () => withBusy(saveBtn, async () => {
      try {
        await api("/system/users", {
          method: "POST",
          body: {
            username: $("#new-username", modal.root).value,
            employee_no: $("#new-employee", modal.root).value.trim() || null,
            email: $("#new-email", modal.root).value.trim() || null,
            display_name: $("#new-display", modal.root).value,
            password: $("#new-password", modal.root).value,
            role: "user",
          },
        });
        toast("用户已创建", "success");
        modal.close();
        renderSystemUsers(container, isAdmin);
      } catch (error) { toast(error.message, "error"); }
    }, "创建中…"));
  });

  $$("[data-edit-user]").forEach((button) => button.addEventListener("click", () => {
    const isOa = button.dataset.authSource === "oa";
    if (isOa) {
      openModal({
        title: `编辑用户 · ${button.dataset.username}`,
        body: `<div class="info-box small">该账号为行内 OA 账号，姓名、工号、邮箱与部门由行内 OA 自动同步，此处仅支持启用/停用。</div>
          <label class="small">用户名<input type="text" value="${esc(button.dataset.username)}" readonly></label>
          <label class="small">工号<input type="text" value="${esc(button.dataset.employee || "—")}" readonly></label>
          <label class="small">邮箱<input type="text" value="${esc(button.dataset.email || "—")}" readonly></label>
          <label class="small">显示名<input type="text" value="${esc(button.dataset.display || "—")}" readonly></label>
          <label class="small">部门<input type="text" value="${esc(button.dataset.department || "—")}" readonly></label>
          <label class="small">来源<input type="text" value="OA 账号" readonly></label>`,
        footer: `<button class="btn" data-close>关闭</button>`,
      });
      return;
    }
    const roleValue = button.dataset.role === "admin" ? "admin" : "user";
    const modal = openModal({
      title: `编辑用户 · ${button.dataset.username}`,
      body: `<form id="edit-user-form">
        <label class="small">用户名 *<input type="text" id="edit-username" required value="${esc(button.dataset.username)}"></label>
        <label class="small">工号<input type="text" id="edit-employee" value="${esc(button.dataset.employee)}" placeholder="工号与邮箱至少填写一项"></label>
        <label class="small">邮箱<input type="email" id="edit-email" value="${esc(button.dataset.email)}"></label>
        <label class="small">显示名<input type="text" id="edit-display" value="${esc(button.dataset.display)}"></label>
        <label class="small">角色<select id="edit-role">
          <option value="${roleValue}" selected>${esc(USER_ROLE[roleValue] || roleValue)}</option>
        </select></label>
      </form>`,
      footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="save-user-edit">保存</button>`,
    });
    const saveBtn = $("#save-user-edit", modal.root);
    saveBtn.addEventListener("click", () => withBusy(saveBtn, async () => {
      try {
        await api(`/system/users/${button.dataset.editUser}`, {
          method: "PATCH",
          body: {
            username: $("#edit-username", modal.root).value.trim(),
            employee_no: $("#edit-employee", modal.root).value.trim() || null,
            email: $("#edit-email", modal.root).value.trim() || null,
            display_name: $("#edit-display", modal.root).value,
            role: roleValue,
          },
        });
        toast("用户已更新", "success");
        modal.close();
        renderSystemUsers(container, isAdmin);
      } catch (error) { toast(error.message, "error"); }
    }, "保存中…"));
  }));

  $$("[data-toggle-user]").forEach((button) => button.addEventListener("click", () => {
    const isActive = button.dataset.active === "true";
    withBusy(button, async () => {
      try {
        await api(`/system/users/${button.dataset.toggleUser}`, { method: "PATCH", body: { is_active: !isActive } });
        toast(isActive ? "用户已禁用" : "用户已启用", "success");
        renderSystemUsers(container, isAdmin);
      } catch (error) { toast(error.message, "error"); }
    }, "处理中…");
  }));

  $$("[data-reset-user]").forEach((button) => button.addEventListener("click", () => {
    const modal = openModal({
      title: `重置密码 · ${button.dataset.name}`,
      body: `<label class="small">新密码<input type="password" id="reset-password" autocomplete="new-password" required></label>`,
      footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="save-password">重置</button>`,
    });
    const saveBtn = $("#save-password", modal.root);
    saveBtn.addEventListener("click", () => withBusy(saveBtn, async () => {
      try {
        await api(`/system/users/${button.dataset.resetUser}/password`, {
          method: "POST",
          body: { password: $("#reset-password", modal.root).value },
        });
        toast("密码已重置", "success");
        modal.close();
      } catch (error) { toast(error.message, "error"); }
    }, "重置中…"));
  }));
}

/* ---------- 渲染后增强：表头作用域 + 移动端表格横向滚动 ---------- */
function enhanceRendered() {
  $$("#main th:not([scope])").forEach((th) => th.setAttribute("scope", "col"));
  $$("#main .card > table").forEach((table) => {
    if (table.parentElement && table.parentElement.classList.contains("table-scroll")) return;
    const wrap = document.createElement("div");
    wrap.className = "table-scroll";
    table.parentNode.insertBefore(wrap, table);
    wrap.appendChild(table);
  });
  /* 标签栏现在换行显示（不再横向滚动），仅把当前标签滚入视口，
     防止页签变多后在窄屏上落到首屏之外 */
  $$("#main .tabs").forEach((tabs) => {
    const active = tabs.querySelector(".active");
    if (!active) return;
    const box = tabs.getBoundingClientRect();
    const rect = active.getBoundingClientRect();
    if (rect.top < box.top - 4 || rect.bottom > box.bottom + 4) {
      active.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  });
}

/* ---------- boot ---------- */

/* ---------- 修改密码 ---------- */
/* 自己改自己的密码：管理员重置密码只能由他人操作，初始口令必须由本人改掉。 */
function openChangePassword({ forced = false, username = "" } = {}) {
  if (state.user?.auth_source === "oa") {
    toast("OA 账号请前往行内 OA 系统修改密码", "error");
    return;
  }
  const modal = openModal({
    title: forced ? "请先修改初始密码" : "修改密码",
    body: `${forced ? `<div class="warn-box small" style="margin-bottom:12px" role="alert">
        当前账号${username ? `（${esc(username)}）` : ""}仍在使用部署时下发的初始口令。为避免口令泄露，请立即设置新密码。
      </div>` : ""}
      <form id="change-password-form">
        <div class="form-row"><label for="cp-current">原密码 *</label><input id="cp-current" type="password" autocomplete="current-password" required /></div>
        <div class="form-row"><label for="cp-new">新密码 *</label><input id="cp-new" type="password" autocomplete="new-password" minlength="8" required />
          <div class="small muted" style="margin-top:4px">至少 8 位，不要与初始口令相同。</div></div>
        <div class="form-row"><label for="cp-confirm">确认新密码 *</label><input id="cp-confirm" type="password" autocomplete="new-password" minlength="8" required /></div>
        <div id="cp-error" class="form-error" hidden></div>
      </form>`,
    footer: `<button type="button" class="btn" data-close>${forced ? "稍后再说" : "取消"}</button>
      <button type="button" class="btn primary" id="cp-submit">保存并重新登录</button>`,
  });
  const fail = (message) => {
    const box = $("#cp-error", modal.root);
    if (!box) return;
    box.hidden = false;
    box.textContent = message;
    box.setAttribute("tabindex", "-1");
    box.focus();
  };
  $("#cp-submit", modal.root)?.addEventListener("click", (event) => {
    const button = event.currentTarget;
    withBusy(button, async () => {
      const current = $("#cp-current", modal.root)?.value || "";
      const next = $("#cp-new", modal.root)?.value || "";
      const confirm = $("#cp-confirm", modal.root)?.value || "";
      if (!current) { fail("请输入原密码"); return; }
      if (next.length < 8) { fail("新密码至少 8 位"); return; }
      if (next !== confirm) { fail("两次输入的新密码不一致"); return; }
      try {
        await api("/auth/change-password", {
          method: "POST",
          body: { current_password: current, new_password: next },
        });
        modal.close();
        toast("密码已修改，请使用新密码重新登录", "success");
        logout();
      } catch (error) { fail(error.message); }
    }, "保存中…");
  });
}

$("#change-password-btn")?.addEventListener("click", () => openChangePassword());

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = $("button[type=submit]", form);
  const errorBox = $("#login-error");
  if (errorBox) { errorBox.hidden = true; errorBox.textContent = ""; }
  const username = $("#login-username")?.value.trim() || "";
  const password = $("#login-password")?.value || "";
  if (!username || !password) {
    const message = "请输入工号/邮箱和密码";
    if (errorBox) { errorBox.hidden = false; errorBox.textContent = message; errorBox.focus(); }
    return;
  }
  await withBusy(button, async () => {
    try {
      const data = Object.fromEntries(new FormData(form).entries());
      const result = await api("/auth/login", { method: "POST", body: data, allow401: true });
      state.authenticated = true;
      state.user = result.user;
      localStorage.setItem("bid_user", JSON.stringify(state.user));
      startSessionGuard();
      showApp();
      /* 登录成功后统一回到工作台：地址栏残留的 #/login 或退出前的旧路由
         都可能指向登录页/不存在页，因此这里显式重置。 */
      if (!location.hash || /^#\/login(\?|$)/.test(location.hash)) {
        location.hash = "#/workbench";
      }
      await route();
      if (result.user?.warn_default_password) {
        /* 仍在用部署配置的初始口令：登录后直接弹出改密引导弹窗，不再叠加重复错误 Toast。 */
        openChangePassword({ forced: true, username: result.user.username });
      }
    } catch (error) {
      if (errorBox) {
        errorBox.hidden = false;
        errorBox.textContent = error.message;
        errorBox.setAttribute("tabindex", "-1");
        errorBox.focus();
      }
      toast(error.message, "error");
    }
  }, "登录中…");
});

/* 密码显示 / 隐藏 */
const passwordToggle = $("#password-toggle");
passwordToggle?.addEventListener("click", () => {
  const input = $("#login-password");
  if (!input) return;
  const show = input.type === "password";
  input.type = show ? "text" : "password";
  passwordToggle.setAttribute("aria-pressed", String(show));
  passwordToggle.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
  passwordToggle.innerHTML = icon(show ? "eye-off" : "eye");
});

/* 移动端导航抽屉 */
$("#menu-btn")?.addEventListener("click", () => {
  const sidebar = $("#sidebar");
  setDrawer(!(sidebar && sidebar.classList.contains("open")));
});
$("#drawer-scrim")?.addEventListener("click", () => setDrawer(false));
$("#drawer-close")?.addEventListener("click", () => setDrawer(false));
$$("#global-side-nav a[data-nav]").forEach((link) => link.addEventListener("click", () => setDrawer(false)));
/* 项目上下文导航是动态渲染的，用事件委托处理点击关闭抽屉 */
const projectSideNav = $("#project-side-nav");
projectSideNav?.addEventListener("click", (event) => {
  if (event.target.closest("a")) setDrawer(false);
});
document.addEventListener("keydown", (event) => {
  const sidebar = $("#sidebar");
  if (!sidebar || !sidebar.classList.contains("open")) return;
  if (event.key === "Escape") { setDrawer(false); return; }
  if (event.key !== "Tab") return;
  /* 抽屉展开时把焦点限制在导航内部，避免 Tab 逃逸到被遮挡的页面内容 */
  const items = $$("a[href], button:not([disabled])", sidebar).filter((el) => el.offsetWidth || el.offsetHeight);
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
});
window.addEventListener("resize", () => {
  if (window.innerWidth > 1024) setDrawer(false);
});

$("#logout-btn")?.addEventListener("click", logout);
window.addEventListener("hashchange", route);

/* 原始文件统一走短期票据打开（委托绑定，适配动态渲染的按钮） */
document.addEventListener("click", (event) => {
  const trigger = event.target.closest("[data-open-file]");
  if (!trigger) return;
  event.preventDefault();
  openFileTab(trigger.dataset.openFile, trigger.dataset.page);
});

const mainEl = $("#main");
if (mainEl && typeof MutationObserver !== "undefined") {
  new MutationObserver(enhanceRendered).observe(mainEl, { childList: true, subtree: true });
  enhanceRendered();
}

(async function boot() {
  try {
    await loadAuthConfig();
    const me = await api("/auth/me", { allow401: true });
    state.authenticated = true;
    state.user = me;
    localStorage.setItem("bid_user", JSON.stringify(me));
    startSessionGuard();
    showApp();
    await route();
  } catch (error) {
    /* 401 表示无有效 HttpOnly Cookie，直接展示登录页 */
    if (error.status === 401) {
      state.authenticated = false;
      state.user = null;
      localStorage.removeItem("bid_user");
      showLogin();
      return;
    }
    showApp();
    const main = $("#main");
    if (main) {
      main.innerHTML = `<div class="error-box" role="alert">
        <div style="margin-bottom:10px">${esc(error.message || "网络异常，暂时无法连接服务")}</div>
        <div class="row">
          <button class="btn primary" id="boot-retry">重试</button>
          <button class="btn" id="boot-logout">退出登录</button>
        </div>
      </div>`;
      $("#boot-retry")?.addEventListener("click", () => boot());
      $("#boot-logout")?.addEventListener("click", logout);
    }
  }
})();
