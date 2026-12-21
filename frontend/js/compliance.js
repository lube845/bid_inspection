/* 合规审查工作台：符合性矩阵 + 审查清单 + 原文溯源 + 专家裁定。
   零构建、严格 CSP：所有动态文本均经 esc() 转义，不使用内联事件处理器。 */
(function () {
  "use strict";

  const STATUS = {
    pass: { label: "符合", text: "✔ 符合" },
    warn: { label: "待核实", text: "⚠ 待核实" },
    fail: { label: "疑似废标", text: "✖ 疑似废标" },
  };

  async function renderCompliance(container, project, ctx) {
    const { api, canManage, canReview, openModal, toast, withBusy, icon, esc, num, priceText } = ctx;
    const base = `/projects/${project.id}/compliance`;

    function statusBadge(status, manual) {
      const item = STATUS[status];
      if (!item) return `<span class="comp-badge comp-badge--none">未预审</span>`;
      return `<span class="comp-badge comp-badge--${esc(status)}">${esc(item.text)}</span>${manual ? `<span class="comp-manual-tag">已裁定</span>` : ""}`;
    }

    function sourceLink(source) {
      if (!source || !source.file_name) return "";
      if (source.file_id) {
        return `<button type="button" class="link-btn comp-source-open" data-open-file="${esc(source.file_id)}" data-page="${Number(source.page_index) || 1}">${esc(source.file_name)} 第${Number(source.page_index) || 1}页</button>`;
      }
      return `<span class="small muted">${esc(source.file_name)}${source.page_index ? ` 第${Number(source.page_index)}页` : ""}</span>`;
    }
    const ui = {
      view: null,
      mode: "matrix",
      category: "",
      abnormalOnly: false,
      selected: null,
    };

    container.innerHTML = `<div class="card"><div class="empty">加载中…</div></div>`;
    const load = async () => {
      ui.view = await api(base);
      render();
    };

    const ruleById = (id) => (ui.view.rules || []).find((rule) => rule.id === id) || null;
    const companyById = (id) => (ui.view.companies || []).find((item) => item.id === id) || null;
    const resultFor = (ruleId, companyId) =>
      (ui.view.results || []).find((item) => item.rule_id === ruleId && item.company_id === companyId) || null;

    const money = (value) => {
      if (value == null) return "未识别报价";
      return `${priceText(value)} 元`;
    };

    function computeKpis(view) {
      const enabled = (view.rules || []).filter((rule) => rule.enabled);
      const companies = view.companies || [];
      let allPass = 0;
      let fail = 0;
      let pending = 0;
      companies.forEach((company) => {
        const statuses = enabled.map((rule) => {
          const result = resultFor(rule.id, company.id);
          return result ? result.effective_status : null;
        });
        if (statuses.some((status) => status === "fail")) fail += 1;
        else if (enabled.length && statuses.every((status) => status === "pass")) allPass += 1;
        else pending += 1;
      });
      return { companies: companies.length, all_pass: allPass, suspected_fail: fail, pending };
    }

    function render() {
      const view = ui.view;
      const kpis = computeKpis(view);
      const enabledRules = (view.rules || []).filter((rule) => rule.enabled);
      const rows = enabledRules.filter((rule) => !ui.category || rule.category === ui.category);
      const visibleRules = ui.abnormalOnly
        ? rows.filter((rule) => (view.companies || []).some((company) => {
            const result = resultFor(rule.id, company.id);
            return result && result.effective_status !== "pass";
          }))
        : rows;

      const matrixToolbar = `
        <div class="comp-tools">
          <div class="comp-switch" role="tablist" aria-label="视图切换">
            <button type="button" class="comp-switch-btn${ui.mode === "matrix" ? " active" : ""}" data-mode="matrix" role="tab" aria-selected="${ui.mode === "matrix"}">符合性矩阵</button>
            <button type="button" class="comp-switch-btn${ui.mode === "rules" ? " active" : ""}" data-mode="rules" role="tab" aria-selected="${ui.mode === "rules"}">审查清单</button>
          </div>
          ${ui.mode === "matrix" ? `
            <div class="row comp-actions">
              <select id="comp-category" aria-label="审查分类">
                <option value="">全部分类</option>
                ${(view.categories || []).map((item) => `<option value="${esc(item.key)}"${ui.category === item.key ? " selected" : ""}>${esc(item.label)}</option>`).join("")}
              </select>
              <label class="comp-check"><input type="checkbox" id="comp-abnormal"${ui.abnormalOnly ? " checked" : ""} /><span>仅看异常项</span></label>
              ${canManage ? `<button type="button" class="btn small" id="comp-run">${icon("refresh")}重新预审</button>` : ""}
              <button type="button" class="btn small" id="comp-export">${icon("download")}导出 Excel</button>
            </div>` : `
            <div class="row comp-actions">
              ${canManage ? `<button type="button" class="btn small" id="comp-extract">${icon("shield")}从招标提取</button>` : ""}
              ${canManage ? `<button type="button" class="btn small primary" id="comp-add-rule">${icon("plus")}新增审查项</button>` : ""}
            </div>`}
        </div>`;

      container.innerHTML = `
        <div class="comp-kpis">
          <div class="comp-kpi"><div class="comp-kpi-value">${num(kpis.companies)}</div><div class="comp-kpi-label">参与企业</div></div>
          <div class="comp-kpi comp-kpi--ok"><div class="comp-kpi-value">${num(kpis.all_pass)}</div><div class="comp-kpi-label">全部通过</div></div>
          <div class="comp-kpi comp-kpi--high"><div class="comp-kpi-value">${num(kpis.suspected_fail)}</div><div class="comp-kpi-label">疑似废标</div></div>
          <div class="comp-kpi comp-kpi--medium"><div class="comp-kpi-value">${num(kpis.pending)}</div><div class="comp-kpi-label">待核实</div></div>
        </div>
        <div class="card comp-card">
          ${matrixToolbar}
          <div id="comp-body"></div>
        </div>
        <div id="comp-detail"></div>`;

      bindToolbar();
      const body = container.querySelector("#comp-body");
      if (ui.mode === "matrix") renderMatrix(body, visibleRules);
      else renderRules(body);
      renderDetail();
    }

    function bindToolbar() {
      container.querySelectorAll("[data-mode]").forEach((btn) => {
        btn.addEventListener("click", () => {
          ui.mode = btn.dataset.mode;
          render();
        });
      });
      const categorySelect = container.querySelector("#comp-category");
      categorySelect?.addEventListener("change", () => {
        ui.category = categorySelect.value;
        render();
      });
      const abnormalCheck = container.querySelector("#comp-abnormal");
      abnormalCheck?.addEventListener("change", () => {
        ui.abnormalOnly = abnormalCheck.checked;
        render();
      });
      const runBtn = container.querySelector("#comp-run");
      runBtn?.addEventListener("click", () => withBusy(runBtn, async () => {
        try {
          ui.view = await api(`${base}/run`, { method: "POST" });
          toast("预审完成", "success");
          render();
        } catch (error) { toast(error.message, "error"); }
      }, "预审中…"));
      const exportBtn = container.querySelector("#comp-export");
      exportBtn?.addEventListener("click", () => withBusy(exportBtn, async () => {
        try {
          const blob = await api(`${base}/export`, { blob: true });
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = `${project.project_name}-符合性审查表.xlsx`;
          document.body.appendChild(link);
          link.click();
          link.remove();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) { toast(error.message, "error"); }
      }, "导出中…"));
      const extractBtn = container.querySelector("#comp-extract");
      extractBtn?.addEventListener("click", () => withBusy(extractBtn, async () => {
        try {
          const data = await api(`${base}/extract-tender`, { method: "POST" });
          ui.view = data;
          const added = data.extract?.added || 0;
          const mode = data.extract?.extract_mode;
          toast(added ? `${mode === "llm" ? "AI 提取了" : "提取了"} ${added} 条审查项` : "未发现新的实质性条款", added ? "success" : "");
          render();
        } catch (error) { toast(error.message, "error"); }
      }, "提取中…"));
      const addBtn = container.querySelector("#comp-add-rule");
      addBtn?.addEventListener("click", openAddRuleModal);
    }

    function renderMatrix(body, rules) {
      const view = ui.view;
      const companies = view.companies || [];
      if (!companies.length) {
        body.innerHTML = `<div class="empty">尚未添加投标企业</div>`;
        return;
      }
      const table = document.createElement("div");
      table.className = "comp-table-wrap";
      table.innerHTML = `
        <table class="comp-table">
          <thead>
            <tr>
              <th class="comp-col-rule">审查项</th>
              ${companies.map((company) => `
                <th>
                  <div class="comp-company-name">${esc(company.company_name)}</div>
                  <div class="comp-company-price">${esc(money(company.total_price))}</div>
                </th>`).join("")}
            </tr>
          </thead>
          <tbody>
            ${rules.map((rule) => `
              <tr>
                <th class="comp-col-rule">
                  <div class="comp-rule-name">${rule.is_critical ? `<span class="comp-star" title="废标项">★</span>` : ""}${esc(rule.name)}</div>
                  <div class="comp-rule-meta"><span class="comp-cat">${esc(rule.category_label)}</span></div>
                </th>
                ${companies.map((company) => {
                  const result = resultFor(rule.id, company.id);
                  const status = result ? result.effective_status : null;
                  const selected = ui.selected === `${rule.id}:${company.id}`;
                  return `<td class="comp-cell comp-cell--${esc(status || "none")}${selected ? " selected" : ""}" data-rule="${esc(rule.id)}" data-company="${esc(company.id)}" tabindex="0" role="button">
                    <div class="comp-cell-status">${statusBadge(status, result?.is_manual)}</div>
                    <div class="comp-cell-summary">${esc(result?.summary || "未预审")}</div>
                  </td>`;
                }).join("")}
              </tr>`).join("") || `<tr><td class="empty" colspan="${companies.length + 1}">没有匹配的审查项</td></tr>`}
          </tbody>
        </table>`;
      body.innerHTML = "";
      body.appendChild(table);
      table.querySelectorAll(".comp-cell").forEach((cell) => {
        const select = () => {
          ui.selected = `${cell.dataset.rule}:${cell.dataset.company}`;
          table.querySelectorAll(".comp-cell.selected").forEach((node) => node.classList.remove("selected"));
          cell.classList.add("selected");
          renderDetail();
        };
        cell.addEventListener("click", select);
        cell.addEventListener("keydown", (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            select();
          }
        });
      });
    }

    function renderRules(body) {
      const rules = ui.view.rules || [];
      body.innerHTML = `
        <div class="comp-table-wrap">
          <table class="comp-table comp-rules-table">
            <thead>
              <tr><th>启用</th><th>审查项</th><th>分类</th><th>来源</th><th>招标要求</th><th>操作</th></tr>
            </thead>
            <tbody>
              ${rules.map((rule) => `
                <tr>
                  <td><input type="checkbox" data-rule-toggle="${esc(rule.id)}"${rule.enabled ? " checked" : ""}${canManage ? "" : " disabled"} aria-label="启用 ${esc(rule.name)}" /></td>
                  <td><div class="comp-rule-name">${rule.is_critical ? `<span class="comp-star" title="废标项">★</span>` : ""}${esc(rule.name)}</div></td>
                  <td><span class="comp-cat">${esc(rule.category_label)}</span></td>
                  <td>${esc(rule.source_label)}</td>
                  <td class="comp-rule-req">${esc(rule.tender_requirement || "—")}</td>
                  <td>${canManage && rule.source !== "builtin" ? `<button type="button" class="btn small danger" data-rule-delete="${esc(rule.id)}">${icon("trash")}删除</button>` : `<span class="muted">—</span>`}</td>
                </tr>`).join("") || `<tr><td class="empty" colspan="6">暂无审查项</td></tr>`}
            </tbody>
          </table>
        </div>`;
      body.querySelectorAll("[data-rule-toggle]").forEach((input) => {
        input.addEventListener("change", async () => {
          const ruleId = input.dataset.ruleToggle;
          input.disabled = true;
          try {
            const updated = await api(`${base}/rules/${ruleId}`, {
              method: "PATCH",
              body: { enabled: input.checked },
            });
            const index = ui.view.rules.findIndex((rule) => rule.id === ruleId);
            if (index >= 0) ui.view.rules[index] = updated;
            if (!updated.enabled && ui.selected && ui.selected.split(":")[0] === ruleId) {
              ui.selected = null;
            }
            render();
          } catch (error) {
            input.checked = !input.checked;
            input.disabled = false;
            toast(error.message, "error");
          }
        });
      });
      body.querySelectorAll("[data-rule-delete]").forEach((btn) => {
        btn.addEventListener("click", () => confirmDeleteRule(btn.dataset.ruleDelete));
      });
    }

    function renderDetail() {
      const host = container.querySelector("#comp-detail");
      if (!host) return;
      if (ui.mode !== "matrix" || !ui.selected) {
        host.innerHTML = "";
        return;
      }
      const [ruleId, companyId] = ui.selected.split(":");
      const rule = ruleById(ruleId);
      const company = companyById(companyId);
      if (!rule || !rule.enabled || !company) {
        host.innerHTML = "";
        return;
      }
      const result = resultFor(ruleId, companyId);
      const evidence = result?.evidence_json || {};
      const tenderSource = rule.tender_source || {};
      const bidSource = result?.bid_source || {};
      const engineLabel = evidence.engine === "llm_rag" ? "AI 预审" : "硬规则";
      const status = result ? result.effective_status : null;
      const reviewBar = canReview && result ? `
        <div class="comp-review">
          <input type="text" id="comp-note" maxlength="500" placeholder="复核意见（可选）" value="${esc(result.manual_note || "")}" aria-label="复核意见" />
          <div class="comp-review-btns">
            <button type="button" class="btn small comp-btn-pass" data-review="pass">${icon("check")}确认符合</button>
            <button type="button" class="btn small comp-btn-warn" data-review="warn">${icon("alert")}待核实</button>
            <button type="button" class="btn small comp-btn-fail" data-review="fail">${icon("close")}确认废标</button>
            ${result.manual_status ? `<button type="button" class="btn small" data-review="clear">清除裁定</button>` : ""}
          </div>
        </div>` : "";
      const manualNote = result?.is_manual && result.manual_note
        ? `<div class="comp-note-view"><span class="muted">复核意见：</span>${esc(result.manual_note)}</div>`
        : "";
      host.innerHTML = `
        <div class="card comp-detail">
          <div class="comp-detail-head">
            <div class="comp-detail-title">
              ${rule.is_critical ? `<span class="comp-star" title="废标项">★</span>` : ""}
              <strong>${esc(rule.name)}</strong>
              <span class="comp-cat">${esc(rule.category_label)}</span>
              <span class="comp-cat" title="判定来源">${esc(engineLabel)}</span>
            </div>
            <div class="comp-detail-status">
              <span class="small muted">${esc(company.company_name)}</span>
              ${statusBadge(status, result?.is_manual)}
            </div>
          </div>
          ${evidence.reason ? `<div class="small muted comp-reason">判定依据：${esc(evidence.reason)}</div>` : ""}
          <div class="comp-source-grid">
            <div class="comp-source">
              <div class="comp-source-label">招标要求 ${sourceLink(tenderSource)}</div>
              <div class="comp-source-text">${esc(rule.tender_requirement || "未填写招标要求")}</div>
            </div>
            <div class="comp-source">
              <div class="comp-source-label">投标响应 ${sourceLink(bidSource)}</div>
              <div class="comp-source-text">${esc(bidSource.snippet || result?.summary || "暂无原文定位")}</div>
            </div>
          </div>
          ${manualNote}
          ${reviewBar}`;
      if (!reviewBar) return;
      host.querySelectorAll("[data-review]").forEach((btn) => {
        btn.addEventListener("click", () => withBusy(btn, async () => {
          const action = btn.dataset.review;
          const noteInput = host.querySelector("#comp-note");
          const note = noteInput ? noteInput.value.trim() : "";
          const payload = action === "clear"
            ? { manual_status: null, manual_note: "" }
            : { manual_status: action, manual_note: note };
          try {
            const updated = await api(`${base}/results/${result.id}/review`, {
              method: "PUT",
              body: payload,
            });
            const index = ui.view.results.findIndex((item) => item.id === result.id);
            if (index >= 0) ui.view.results[index] = updated;
            render();
            toast(action === "clear" ? "已清除裁定" : "已保存裁定", "success");
          } catch (error) { toast(error.message, "error"); }
        }, "保存中…"));
      });
    }

    function confirmDeleteRule(ruleId) {
      const rule = ruleById(ruleId);
      if (!rule) return;
      const modal = openModal({
        title: "删除审查项",
        body: `<p class="small">删除「${esc(rule.name)}」及其预审结果？</p>`,
        footer: `<button class="btn" data-close>取消</button><button class="btn danger" id="comp-rule-delete-confirm">删除</button>`,
      });
      const confirmBtn = modal.root.querySelector("#comp-rule-delete-confirm");
      confirmBtn.addEventListener("click", () => withBusy(confirmBtn, async () => {
        try {
          await api(`${base}/rules/${ruleId}`, { method: "DELETE" });
          modal.close();
          if (ui.selected && ui.selected.split(":")[0] === ruleId) {
            ui.selected = null;
          }
          ui.view = await api(base);
          toast("已删除审查项", "success");
          render();
        } catch (error) { toast(error.message, "error"); }
      }, "删除中…"));
    }

    function openAddRuleModal() {
      const categories = ui.view.categories || [];
      const modal = openModal({
        title: "新增审查项",
        body: `<form id="comp-rule-form">
          <div class="form-row"><label for="comp-rule-name">审查项名称 *</label><input id="comp-rule-name" name="name" maxlength="200" required /></div>
          <div class="form-row"><label for="comp-rule-category">分类</label>
            <select id="comp-rule-category" name="category">${categories.map((item) => `<option value="${esc(item.key)}">${esc(item.label)}</option>`).join("")}</select>
          </div>
          <div class="form-row comp-check"><label><input type="checkbox" name="is_critical" checked /> ★ 废标项</label></div>
          <div class="form-row"><label for="comp-rule-keywords">响应关键词</label><input id="comp-rule-keywords" name="keywords" placeholder="逗号分隔，留空自动提取" /></div>
          <div class="form-row"><label for="comp-rule-req">招标要求</label><textarea id="comp-rule-req" name="tender_requirement" rows="3" maxlength="4000"></textarea></div>
        </form>`,
        footer: `<button class="btn" data-close>取消</button><button class="btn primary" id="comp-rule-submit">保存</button>`,
      });
      const submit = modal.root.querySelector("#comp-rule-submit");
      const form = modal.root.querySelector("#comp-rule-form");
      form?.addEventListener("submit", (event) => {
        event.preventDefault();
        submit.click();
      });
      submit.addEventListener("click", () => withBusy(submit, async () => {
        const root = modal.root;
        const name = root.querySelector("#comp-rule-name").value.trim();
        if (!name) { toast("请填写审查项名称", "error"); return; }
        const keywordsRaw = root.querySelector("#comp-rule-keywords").value.trim();
        const payload = {
          name,
          category: root.querySelector("#comp-rule-category").value,
          is_critical: root.querySelector('#comp-rule-form input[name="is_critical"]').checked,
          tender_requirement: root.querySelector("#comp-rule-req").value.trim(),
          keywords: keywordsRaw ? keywordsRaw.split(/[,，;；\n]+/).map((item) => item.trim()).filter(Boolean) : null,
        };
        try {
          await api(`${base}/rules`, { method: "POST", body: payload });
          modal.close();
          ui.view = await api(base);
          ui.mode = "rules";
          toast("已新增审查项", "success");
          render();
        } catch (error) { toast(error.message, "error"); }
      }, "保存中…"));
    }

    await load();
  }

  window.BidUI = Object.assign(window.BidUI || {}, { renderCompliance });
})();
