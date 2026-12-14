/* 压缩包一键批量建企导入弹窗：上传总包 -> 预览分组映射 -> 一键建企并入队解析。
   无构建步骤，挂载到 window.BidUI.openBulkImportModal。 */
(function () {
  "use strict";

  const { esc, num, icon, fmtSize } = window.BidUI;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function openBulkImportModal({ project, api, openModal, toast, withBusy, onDone }) {
    let currentFile = null;
    let previewData = null;

    const modal = openModal({
      title: "压缩包批量导入企业",
      wide: true,
      body: `
        <div class="upload-dropzone" id="bulk-dropzone" role="button" tabindex="0" aria-label="选择 ZIP 或 7Z 压缩包">
          <div class="upload-dropzone-icon">${icon("upload")}</div>
          <div class="upload-dropzone-title">选择或拖放 ZIP / 7Z 压缩包</div>
          <div class="small muted">按一级文件夹或文件名前缀自动分组</div>
        </div>
        <input type="file" id="bulk-file-input" accept=".zip,.7z" hidden />
        <div id="bulk-preview" style="margin-top:14px"></div>`,
      footer: `<button type="button" class="btn" data-close>取消</button>
        <button type="button" class="btn primary" id="bulk-commit" disabled>确认导入</button>`,
    });

    const dropzone = $("#bulk-dropzone", modal.root);
    const input = $("#bulk-file-input", modal.root);
    const previewEl = $("#bulk-preview", modal.root);
    const commitBtn = $("#bulk-commit", modal.root);

    const renderPreview = (data) => {
      const companies = data.companies || [];
      const skipped = data.skipped || [];
      if (!companies.length) {
        previewEl.innerHTML = `<div class="warn-box small">压缩包中未识别到可导入的企业文件。</div>`;
        commitBtn.disabled = true;
        return;
      }
      const rows = companies.map((group, idx) => `
        <tr data-bulk-row="${idx}">
          <td style="width:36px"><input type="checkbox" class="bulk-check" data-origin="${esc(group.company_name)}" checked aria-label="导入 ${esc(group.company_name)}" /></td>
          <td>
            <input type="text" class="bulk-name-input" data-origin="${esc(group.company_name)}" value="${esc(group.company_name)}" maxlength="255" />
          </td>
          <td class="nowrap">${group.exists ? `<span class="pill low">复用已有</span>` : `<span class="pill ok">新建企业</span>`}</td>
          <td class="num">${num((group.files || []).length)} 份</td>
          <td class="small muted">${esc((group.files || []).slice(0, 3).map((f) => f.file_name).join("、"))}${(group.files || []).length > 3 ? ` 等` : ""}</td>
        </tr>`).join("");

      const skippedHtml = skipped.length
        ? `<div class="warn-box small" style="margin-top:10px">已跳过 ${skipped.length} 个不合规条目：${esc(skipped.slice(0, 5).map((s) => `${s.file_name}（${s.reason}）`).join("；"))}${skipped.length > 5 ? " 等" : ""}</div>`
        : "";

      previewEl.innerHTML = `
        <div class="row small" style="margin-bottom:8px">
          <span>识别 <strong>${companies.length}</strong> 家企业 · 共 <strong>${num(data.total_files)}</strong> 份文件</span>
          <span class="spacer"></span>
          <span class="muted">项目上限 ${num(data.company_limit, 20)} 家</span>
        </div>
        <div class="table-scroll" style="max-height:320px">
          <table>
            <thead><tr><th></th><th>目标企业名称</th><th>方式</th><th class="num">文件数</th><th>包含文件</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        ${skippedHtml}`;

      const updateCommitState = () => {
        const checkedCount = $$(".bulk-check:checked", previewEl).length;
        commitBtn.disabled = checkedCount === 0;
        commitBtn.textContent = checkedCount ? `确认导入（${checkedCount} 家）` : "确认导入";
      };
      $$(".bulk-check", previewEl).forEach((box) => box.addEventListener("change", updateCommitState));
      updateCommitState();
    };

    const handleFile = async (file) => {
      if (!file) return;
      const lower = file.name.toLowerCase();
      if (!lower.endsWith(".zip") && !lower.endsWith(".7z")) {
        toast("仅支持 .zip 或 .7z 压缩包", "error");
        return;
      }
      currentFile = file;
      previewData = null;
      commitBtn.disabled = true;
      previewEl.innerHTML = `<div class="loading" style="padding:24px">正在解析压缩包 ${esc(file.name)}（${fmtSize(file.size)}）…</div>`;
      try {
        const form = new FormData();
        form.append("file", file);
        const data = await api(`/projects/${project.id}/bulk-import/preview`, { method: "POST", body: form });
        previewData = data;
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

    commitBtn?.addEventListener("click", () => withBusy(commitBtn, async () => {
      if (!currentFile || !previewData) return;
      const mapping = {};
      $$(".bulk-check", previewEl).forEach((box) => {
        const origin = box.dataset.origin;
        const nameInput = $(`.bulk-name-input[data-origin="${CSS.escape(origin)}"]`, previewEl);
        if (!box.checked) {
          mapping[origin] = null;
        } else {
          const renamed = (nameInput?.value || "").trim();
          if (renamed && renamed !== origin) mapping[origin] = renamed;
        }
      });
      const form = new FormData();
      form.append("file", currentFile);
      if (Object.keys(mapping).length) form.append("mapping", JSON.stringify(mapping));
      try {
        const result = await api(`/projects/${project.id}/bulk-import`, { method: "POST", body: form });
        modal.close();
        const created = num(result.created_companies);
        const imported = num(result.imported_files);
        toast(`批量导入完成：新建 ${created} 家企业，入库 ${imported} 份文件`, "success");
        onDone?.();
      } catch (error) {
        toast(error.message, "error");
      }
    }, "导入中…"));
  }

  window.BidUI = Object.assign(window.BidUI || {}, { openBulkImportModal });
})();
