/* 管理员系统运维面板：运行指标、存储占用与孤儿清理、僵尸任务回收。
   无构建步骤，挂载到 window.BidUI.renderOpsPage。 */
(function () {
  "use strict";

  const { esc, num, icon, fmtDate, pill } = window.BidUI;
  const $ = (sel, root = document) => root.querySelector(sel);

  function segBar(entries) {
    const total = entries.reduce((sum, item) => sum + num(item.value), 0);
    if (!total) return `<div class="muted small">暂无数据</div>`;
    return `<div class="dist-bar">
      ${entries.map((item) => {
        const v = num(item.value);
        if (!v) return "";
        return `<span class="dist-seg ${esc(item.cls)}" style="flex:${v}" title="${esc(item.label)} ${v}"></span>`;
      }).join("")}
    </div>
    <div class="dist-legend-row">
      ${entries.map((item) => `<span class="dist-legend"><i class="dot ${esc(item.cls)}"></i>${esc(item.label)} <b>${num(item.value)}</b></span>`).join("")}
    </div>`;
  }

  async function renderOpsPage(container, { api, isAdmin, toast, confirmDialog, withBusy }) {
    if (!isAdmin) {
      container.innerHTML = `<div class="info-box">需要系统管理员权限。</div>`;
      return;
    }

    const load = async () => {
      const [metrics, storage] = await Promise.all([
        api("/system/metrics"),
        api("/system/storage"),
      ]);
      const parse = metrics.file_parse_status || {};
      const tasks = metrics.analysis_task_status || {};

      container.innerHTML = `
        <div class="ops-toolbar">
          <span class="small muted">更新时间：${fmtDate(metrics.generated_at)}</span>
          <span class="spacer"></span>
          <button type="button" class="btn small" id="ops-refresh">${icon("refresh")}刷新</button>
        </div>

        <div class="kpi-strip">
          <div class="kpi kpi--static">
            <span class="kpi-label">项目总数</span>
            <span class="kpi-value">${num(metrics.project_count)}</span>
          </div>
          <div class="kpi kpi--static">
            <span class="kpi-label">投标企业</span>
            <span class="kpi-value">${num(metrics.company_count)}</span>
          </div>
          <div class="kpi kpi--static">
            <span class="kpi-label">活跃文件</span>
            <span class="kpi-value">${num(metrics.file_count)}</span>
            <span class="kpi-foot">已解析 ${num(parse.parsed)} · 失败 ${num(parse.failed)}</span>
          </div>
          <div class="kpi kpi--static">
            <span class="kpi-label">分析任务</span>
            <span class="kpi-value">${num(metrics.analysis_task_count)}</span>
            <span class="kpi-foot">近 24h 新增 ${num(metrics.analysis_tasks_last_24h)}</span>
          </div>
        </div>

        <div class="grid cols-2">
          <div class="card">
            <div class="card-head"><h2>文件解析分布</h2><span class="small muted">${num(metrics.file_count)} 份</span></div>
            ${segBar([
              { label: "已解析", value: parse.parsed, cls: "seg-excluded" },
              { label: "解析中", value: parse.parsing, cls: "seg-low" },
              { label: "待解析", value: parse.pending, cls: "seg-pending" },
              { label: "失败", value: parse.failed, cls: "seg-high" },
            ])}
          </div>
          <div class="card">
            <div class="card-head"><h2>分析任务分布</h2><span class="small muted">${num(metrics.analysis_task_count)} 次</span></div>
            ${segBar([
              { label: "已完成", value: tasks.completed, cls: "seg-excluded" },
              { label: "部分完成", value: tasks.partial, cls: "seg-undecided" },
              { label: "执行中", value: tasks.running, cls: "seg-low" },
              { label: "排队中", value: tasks.queued, cls: "seg-pending" },
              { label: "失败", value: tasks.failed, cls: "seg-high" },
              { label: "已取消", value: tasks.cancelled, cls: "seg-none" },
            ])}
          </div>
        </div>

        <div class="grid cols-2" style="margin-top:14px">
          <div class="card">
            <div class="card-head">
              <h2>存储占用与孤儿清理</h2>
              <div class="row" style="gap:6px">
                <span class="pill ${storage.backend === "s3" ? "low" : ""}">${storage.backend === "s3" ? "S3 / COS / MinIO" : "本地存储"}</span>
                <span class="pill ${num(storage.orphan_file_count) ? "warn" : "ok"}">${num(storage.orphan_file_count) ? `孤儿 ${num(storage.orphan_file_count)} 个` : "无孤儿文件"}</span>
              </div>
            </div>
            <dl class="kv">
              <dt>${storage.backend === "s3" ? "对象存储" : "存储路径"}</dt>
              <dd class="mono">${esc(storage.backend === "s3" ? `${storage.s3?.bucket || "—"}${storage.s3?.endpoint ? ` (${storage.s3.endpoint})` : ""}` : (storage.storage_root || "—"))}</dd>
              <dt>物理文件</dt><dd>${num(storage.file_count)} 个 · <strong>${esc(storage.total_size || "0 B")}</strong></dd>
              <dt>数据库引用</dt><dd>${num(storage.referenced_file_count)} 个（有效记录 ${num(storage.active_file_count)} 条）</dd>
              <dt>孤儿文件</dt><dd>${num(storage.orphan_file_count)} 个 · <strong>${esc(storage.orphan_size || "0 B")}</strong></dd>
            </dl>
            <div class="row" style="margin-top:14px">
              <button type="button" class="btn small" id="ops-storage-test">${icon("check")}测试连通性</button>
              <button type="button" class="btn small" id="ops-cleanup-preview">${icon("search")}预览清理</button>
              <button type="button" class="btn small danger" id="ops-cleanup-run" ${num(storage.orphan_file_count) ? "" : "disabled"}>${icon("trash")}执行清理</button>
            </div>
            <div id="ops-cleanup-result" style="margin-top:12px"></div>
          </div>

          <div class="card">
            <div class="card-head">
              <h2>僵尸任务回收</h2>
              <span class="small muted">running / parsing 超时扫描</span>
            </div>
            <div class="ops-recover-form">
              <label class="small">超时阈值（秒，留空用默认配置）
                <input type="number" id="ops-stale-seconds" min="60" step="60" placeholder="例如 1800" />
              </label>
              <div class="row" style="margin-top:12px">
                <button type="button" class="btn small primary" id="ops-recover-fail">回收并标记失败</button>
                <button type="button" class="btn small" id="ops-recover-requeue">回收并重新入队</button>
              </div>
            </div>
            <div id="ops-recover-result" style="margin-top:12px"></div>
          </div>
        </div>`;

      const refreshBtn = $("#ops-refresh", container);
      refreshBtn?.addEventListener("click", () => withBusy(refreshBtn, load, "刷新中…"));

      const renderCleanupResult = (res) => {
        const box = $("#ops-cleanup-result", container);
        if (!box) return;
        const keys = res.eligible_keys || [];
        box.innerHTML = `<div class="${res.dry_run ? "info-box" : "warn-box"} small" style="margin:0">
          <div><strong>${res.dry_run ? "预览结果" : "已执行清理"}：</strong>扫描 ${num(res.scanned_files)} 个，孤儿 ${num(res.orphan_files)} 个，可清理 ${num(res.eligible_files)} 个${res.dry_run ? "" : `，已删除 ${num(res.deleted_files)} 个（释放 ${esc(res.deleted_size)}）`}</div>
          ${keys.length ? `<div class="mono ops-key-list">${keys.slice(0, 20).map(esc).join("\n")}${keys.length > 20 ? `\n… 其余 ${keys.length - 20} 个` : ""}</div>` : ""}
        </div>`;
      };

      const testStorageBtn = $("#ops-storage-test", container);
      testStorageBtn?.addEventListener("click", () => withBusy(testStorageBtn, async () => {
        try {
          const res = await api("/system/storage/test", { method: "POST" });
          toast(res.message || "存储连通性正常", "success");
          const box = $("#ops-cleanup-result", container);
          if (box) {
            box.innerHTML = `<div class="info-box small" style="margin:0">
              <strong>连通性正常（${esc(res.backend)}）：</strong>${esc(res.message || res.target || "")}
            </div>`;
          }
        } catch (error) { toast(error.message, "error"); }
      }, "检测中…"));

      const previewBtn = $("#ops-cleanup-preview", container);
      previewBtn?.addEventListener("click", () => withBusy(previewBtn, async () => {
        try {
          const res = await api("/system/storage/cleanup", { method: "POST", body: { dry_run: true } });
          renderCleanupResult(res);
        } catch (error) { toast(error.message, "error"); }
      }, "扫描中…"));

      const runBtn = $("#ops-cleanup-run", container);
      runBtn?.addEventListener("click", async () => {
        const ok = await confirmDialog({
          title: "清理孤儿文件",
          message: "将永久删除无数据库引用且超过保护期的物理文件，确认执行？",
          confirmLabel: "确认清理",
          danger: true,
        });
        if (!ok) return;
        await withBusy(runBtn, async () => {
          try {
            const res = await api("/system/storage/cleanup", { method: "POST", body: { dry_run: false } });
            toast(`已清理 ${num(res.deleted_files)} 个文件，释放 ${res.deleted_size}`, "success");
            await load();
            renderCleanupResult(res);
          } catch (error) { toast(error.message, "error"); }
        }, "清理中…");
      });

      const doRecover = async (button, requeue) => {
        const rawSec = $("#ops-stale-seconds", container)?.value?.trim();
        const staleAfter = rawSec ? Number(rawSec) : null;
        const ok = await confirmDialog({
          title: requeue ? "回收并重新入队" : "回收僵尸任务",
          message: requeue
            ? "将超时卡死的解析与分析任务重置并重新入队，确认执行？"
            : "将超时卡死的解析与分析任务标记为失败，确认执行？",
          confirmLabel: "确认回收",
          danger: !requeue,
        });
        if (!ok) return;
        await withBusy(button, async () => {
          try {
            const body = { requeue };
            if (staleAfter && staleAfter > 0) body.stale_after_seconds = staleAfter;
            const res = await api("/system/recover-stale-tasks", { method: "POST", body });
            const taskTotal = num((res.failed_tasks || []).length) + num((res.requeued_tasks || []).length);
            const fileTotal = num((res.failed_files || []).length) + num((res.requeued_files || []).length);
            toast(`回收完成：任务 ${taskTotal} 个，文件 ${fileTotal} 个`, "success");
            const box = $("#ops-recover-result", container);
            if (box) {
              box.innerHTML = `<div class="info-box small" style="margin:0">
                本次回收：分析任务 <strong>${taskTotal}</strong> 个 · 解析文件 <strong>${fileTotal}</strong> 个 · 涉及项目 ${num((res.affected_projects || []).length)} 个
              </div>`;
            }
          } catch (error) { toast(error.message, "error"); }
        }, "回收中…");
      };

      const failBtn = $("#ops-recover-fail", container);
      failBtn?.addEventListener("click", () => doRecover(failBtn, false));
      const requeueBtn = $("#ops-recover-requeue", container);
      requeueBtn?.addEventListener("click", () => doRecover(requeueBtn, true));
    };

    await load();
  }

  window.BidUI = Object.assign(window.BidUI || {}, { renderOpsPage });
})();
