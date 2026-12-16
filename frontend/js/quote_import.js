/* 批量报价导入弹窗：下载模板 -> 选择文件 -> dry_run 预览校验 -> 确认落库。
   无构建步骤，挂载到 window.BidUI.openQuoteImportModal。
   后端接口：GET /projects/{id}/quotes/template、POST /projects/{id}/quotes/import。 */
(function () {
  "use strict";

  const { esc, num, icon, fmtSize } = window.BidUI;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const money = (value) => Number(value || 0).toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }

  function openQuoteImportModal({ project, api, openModal, toast, withBusy, onDone }) {
    let currentFile = null;
    let preview = null;

    const modal = openModal({
      title: "批量导入报价",
      wide: true,
      body: `
        <div class="row" style="justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
          <div class="small muted">优先按「企业名称」匹配本项目企业（统一社会信用代码选填）；先预览校验，确认后才会写入。</div>
          <button type="button" class="btn small" id="quote-template-download">${icon("download")}下载导入模板</button>
        </div>
        <div class="upload-dropzone" id="quote-dropzone" role="button" tabindex="0" aria-label="选择 Excel 或 CSV 报价单">
          <div class="upload-dropzone-icon">${icon("upload")}</div>
          <div class="upload-dropzone-title">选择或拖放报价单</div>
          <div class="small muted">支持 .xlsx / .xls / .csv，单个文件不超过 10MB</div>
        </div>
        <input type="file" id="quote-file-input" accept=".xlsx,.xls,.csv" hidden />
        <div id="quote-file-meta" class="small muted" style="margin-top:8px"></div>
        <div id="quote-preview" style="margin-top:14px"></div>`,
      footer: `<button type="button" class="btn" data-close>取消</button>
        <button type="button" class="btn primary" id="quote-commit" disabled>确认导入</button>`,
    });

    const dropzone = $("#quote-dropzone", modal.root);
    const input = $("#quote-file-input", modal.root);
    const metaEl = $("#quote-file-meta", modal.root);
    const previewEl = $("#quote-preview", modal.root);
    const commitBtn = $("#quote-commit", modal.root);

    const renderPreview = (data) => {
      preview = data;
      const summary = data.summary || {};
      const rows = data.rows || [];
      const errors = data.errors || [];
      const warnings = data.warnings || [];
      const errorHtml = errors.length
        ? `<div class="error-box small" style="margin-top:10px"><strong>校验错误 ${errors.length} 条（修正后才能导入）：</strong>
            <ul>${errors.slice(0, 20).map((item) => `<li>${item.row ? `第 ${item.row} 行 · ` : ""}${esc(item.message)}</li>`).join("")}${errors.length > 20 ? `<li>… 另有 ${errors.length - 20} 条</li>` : ""}</ul></div>`
        : "";
      const warningHtml = warnings.length
        ? `<div class="warn-box small" style="margin-top:10px"><strong>提示 ${warnings.length} 条：</strong>
            <ul>${warnings.slice(0, 20).map((item) => `<li>${item.row ? `第 ${item.row} 行 · ` : ""}${esc(item.message)}</li>`).join("")}${warnings.length > 20 ? `<li>… 另有 ${warnings.length - 20} 条</li>` : ""}</ul></div>`
        : "";
      const rowHtml = rows.map((row) => `
        <tr>
          <td class="num">${num(row.row)}</td>
          <td>${esc(row.company_name)}</td>
          <td class="num">${money(row.amount)}</td>
          <td>${row.amount_upper ? esc(row.amount_upper) : `<span class="muted">—</span>`}</td>
          <td class="small muted">${esc(row.raw_text || "—")}</td>
        </tr>`).join("");
      previewEl.innerHTML = `
        <div class="row small" style="gap:10px;flex-wrap:wrap;margin-bottom:8px">
          <span class="pill ok">匹配企业 ${num(summary.matched_companies)} 家</span>
          <span class="pill ${errors.length ? "high" : ""}">错误 ${num(summary.error_count)} 条</span>
          <span class="pill ${warnings.length ? "warn" : ""}">提示 ${num(summary.warning_count)} 条</span>
          <span class="spacer"></span>
          <span class="muted">预览不会写入数据库</span>
        </div>
        ${rows.length ? `<div class="table-scroll" style="max-height:320px">
          <table><thead><tr><th class="num">行号</th><th>匹配企业</th><th class="num">投标总报价（元）</th><th>大写金额</th><th>备注</th></tr></thead>
          <tbody>${rowHtml}</tbody></table></div>` : `<div class="empty" style="padding:18px">未解析到可导入的报价行</div>`}
        ${errorHtml}
        ${warningHtml}`;
      commitBtn.disabled = errors.length > 0 || rows.length === 0;
      commitBtn.textContent = commitBtn.disabled ? "确认导入" : `确认导入（${rows.length} 家）`;
    };

    const handleFile = async (file) => {
      if (!file) return;
      const lower = file.name.toLowerCase();
      if (![".xlsx", ".xls", ".csv"].some((ext) => lower.endsWith(ext))) {
        toast("仅支持 .xlsx / .xls / .csv 报价单", "error");
        return;
      }
      if (file.size > 10 * 1024 * 1024) {
        toast("报价单文件不能超过 10MB", "error");
        return;
      }
      currentFile = file;
      preview = null;
      commitBtn.disabled = true;
      metaEl.textContent = `已选择：${file.name}（${fmtSize(file.size)}）`;
      previewEl.innerHTML = `<div class="loading" style="padding:24px">正在校验 ${esc(file.name)}…</div>`;
      const form = new FormData();
      form.append("file", file);
      try {
        const data = await api(`/projects/${project.id}/quotes/import?dry_run=true`, { method: "POST", body: form });
        renderPreview(data);
      } catch (error) {
        previewEl.innerHTML = `<div class="error-box small">${esc(error.message)}</div>`;
      }
    };

    dropzone?.addEventListener("click", () => input.click());
    dropzone?.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); input.click(); }
    });
    dropzone?.addEventListener("dragover", (event) => { event.preventDefault(); dropzone.classList.add("dragover"); });
    dropzone?.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone?.addEventListener("drop", (event) => {
      event.preventDefault();
      dropzone.classList.remove("dragover");
      handleFile(event.dataTransfer?.files?.[0]);
    });
    input?.addEventListener("change", () => {
      handleFile(input.files?.[0]);
      input.value = "";
    });

    const templateBtn = $("#quote-template-download", modal.root);
    templateBtn?.addEventListener("click", () => withBusy(templateBtn, async () => {
      try {
        const blob = await api(`/projects/${project.id}/quotes/template`, { blob: true });
        downloadBlob(blob, "报价导入模板.xlsx");
        toast("导入模板已下载", "success");
      } catch (error) {
        toast(error.message, "error");
      }
    }, "下载中…"));

    commitBtn?.addEventListener("click", () => withBusy(commitBtn, async () => {
      if (!currentFile || !preview) return;
      const form = new FormData();
      form.append("file", currentFile);
      try {
        const result = await api(`/projects/${project.id}/quotes/import?dry_run=false`, { method: "POST", body: form });
        if ((result.errors || []).length) {
          renderPreview(result);
          toast("报价单仍有校验错误，未写入数据库", "error");
          return;
        }
        modal.close();
        const matched = num(result.summary?.matched_companies);
        toast(`报价导入完成：写入 ${matched} 家企业`, "success");
        onDone?.();
      } catch (error) {
        toast(error.message, "error");
      }
    }, "导入中…"));
  }

  window.BidUI = Object.assign(window.BidUI || {}, { openQuoteImportModal });
})();
