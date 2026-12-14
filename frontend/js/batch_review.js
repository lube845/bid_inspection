/* 三栏证据批量审核栏 + 键盘快捷键控制器（J/K 切条、C 确认、E 排除、F 专注阅读）。
   无构建步骤，挂载到 window.BidUI.attachViewerBatchAndKeys。 */
(function () {
  "use strict";

  const { esc, num } = window.BidUI;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  let activeKeyHandler = null;

  function detachViewerKeys() {
    if (activeKeyHandler) {
      document.removeEventListener("keydown", activeKeyHandler);
      activeKeyHandler = null;
    }
  }

  function attachViewerBatchAndKeys({
    container,
    getItems,
    getCurrentId,
    selectEvidence,
    toggleFocus,
    api,
    openModal,
    toast,
    withBusy,
    onBatchDone,
  }) {
    detachViewerKeys();

    const selectedIds = new Set();
    const barEl = $("#ev-batch-bar", container);
    const listEl = $("#evidence-list", container);

    const syncBar = () => {
      if (!barEl) return;
      const items = getItems() || [];
      // 移除筛选后已不在当前列表中的勾选
      const validIds = new Set(items.map((item) => item.id));
      [...selectedIds].forEach((id) => { if (!validIds.has(id)) selectedIds.delete(id); });
      const count = selectedIds.size;
      const countEl = $("#ev-batch-count", barEl);
      if (countEl) countEl.textContent = count ? `已选 ${count} 条` : "批量审核";
      const allBox = $("#ev-batch-all", barEl);
      if (allBox) {
        allBox.checked = items.length > 0 && count === items.length;
        allBox.indeterminate = count > 0 && count < items.length;
      }
      $$("[data-batch-status]", barEl).forEach((btn) => { btn.disabled = count === 0; });
      const clearBtn = $("#ev-batch-clear", barEl);
      if (clearBtn) clearBtn.hidden = count === 0;
    };

    const syncCheckboxes = () => {
      if (!listEl) return;
      $$(".ev-select-box", listEl).forEach((box) => {
        box.checked = selectedIds.has(box.dataset.selectId);
      });
      syncBar();
    };

    const runBatch = async (button, status) => {
      const ids = [...selectedIds];
      if (!ids.length) return;
      let comment = null;
      if (status === "confirmed") {
        comment = await new Promise((resolve) => {
          let settled = false;
          const modal = openModal({
            title: `批量确认异常线索（${ids.length} 条）`,
            body: `<label class="small">审核说明（必填）<textarea id="batch-confirm-comment" placeholder="填写审核依据"></textarea></label>
              <div id="batch-confirm-err" class="form-error" hidden></div>`,
            footer: `<button type="button" class="btn" data-close>取消</button>
              <button type="button" class="btn primary" id="batch-confirm-ok">确认提交</button>`,
            onClose: () => { if (!settled) { settled = true; resolve(null); } },
          });
          $("#batch-confirm-ok", modal.root)?.addEventListener("click", () => {
            const val = ($("#batch-confirm-comment", modal.root)?.value || "").trim();
            if (!val) {
              const err = $("#batch-confirm-err", modal.root);
              if (err) { err.hidden = false; err.textContent = "确认异常线索时必须填写审核说明"; }
              return;
            }
            settled = true;
            modal.close();
            resolve(val);
          });
        });
        if (!comment) return;
      }
      await withBusy(button, async () => {
        try {
          const res = await api("/evidences/batch-review", {
            method: "POST",
            body: { evidence_ids: ids, status, comment },
          });
          selectedIds.clear();
          syncBar();
          toast(`已批量更新 ${num(res.updated)} 条${res.skipped ? `（跳过 ${num(res.skipped)} 条）` : ""}`, "success");
          await onBatchDone?.();
        } catch (error) {
          toast(error.message, "error");
        }
      }, "提交中…");
    };

    if (barEl) {
      $("#ev-batch-all", barEl)?.addEventListener("change", (event) => {
        const items = getItems() || [];
        if (event.target.checked) items.forEach((item) => selectedIds.add(item.id));
        else selectedIds.clear();
        syncCheckboxes();
      });
      $("#ev-batch-clear", barEl)?.addEventListener("click", () => {
        selectedIds.clear();
        syncCheckboxes();
      });
      $$("[data-batch-status]", barEl).forEach((button) => {
        button.addEventListener("click", () => runBatch(button, button.dataset.batchStatus));
      });
    }

    const bindListCheckboxes = () => {
      if (!listEl) return;
      $$(".ev-select-box", listEl).forEach((box) => {
        box.checked = selectedIds.has(box.dataset.selectId);
        box.addEventListener("click", (event) => event.stopPropagation());
        box.addEventListener("change", () => {
          const id = box.dataset.selectId;
          if (box.checked) selectedIds.add(id);
          else selectedIds.delete(id);
          syncBar();
        });
      });
      syncBar();
    };

    /* 键盘快捷键：J/K 上下条、C 聚焦审核说明、E 快捷排除、F 专注阅读 */
    activeKeyHandler = (event) => {
      if (!document.body.contains(container)) {
        detachViewerKeys();
        return;
      }
      if (document.body.classList.contains("modal-open")) return;
      const tag = (event.target?.tagName || "").toUpperCase();
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || event.target?.isContentEditable) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;

      const key = event.key.toLowerCase();
      if (key === "f") {
        event.preventDefault();
        toggleFocus?.();
        return;
      }
      const items = getItems() || [];
      if (!items.length) return;
      const currentId = getCurrentId();
      const idx = items.findIndex((item) => item.id === currentId);

      if (key === "j") {
        event.preventDefault();
        const next = items[idx < 0 ? 0 : Math.min(items.length - 1, idx + 1)];
        if (next) selectEvidence(next.id);
      } else if (key === "k") {
        event.preventDefault();
        const prev = items[idx <= 0 ? 0 : idx - 1];
        if (prev) selectEvidence(prev.id);
      } else if (key === "c") {
        const commentBox = $("#review-comment", container);
        if (commentBox) {
          event.preventDefault();
          commentBox.focus();
        }
      } else if (key === "e") {
        const excludeBtn = $('[data-review-status="excluded"]', container);
        if (excludeBtn && !excludeBtn.disabled) {
          event.preventDefault();
          excludeBtn.click();
        }
      }
    };
    document.addEventListener("keydown", activeKeyHandler);

    return {
      bindListCheckboxes,
      clearSelection: () => { selectedIds.clear(); syncCheckboxes(); },
      detach: detachViewerKeys,
      hasSelection: (id) => selectedIds.has(id),
    };
  }

  window.BidUI = Object.assign(window.BidUI || {}, {
    attachViewerBatchAndKeys,
    detachViewerKeys,
  });
})();
