/* 项目级经验模板库：查看本项目已学习片段，并对生效中的模板执行撤销。
   严格只请求当前项目作用域：GET/POST /projects/{id}/templates。
   挂载到 window.BidUI.openTemplateLibraryModal。 */
(function () {
  "use strict";

  const { esc, num, fmtDate } = window.BidUI;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function openTemplateLibraryModal({ project, api, openModal, toast, withBusy, canReview }) {
    let includeRevoked = false;

    const modal = openModal({
      title: "经验模板库",
      wide: true,
      body: `
        <div class="row" style="justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
          <div class="small muted">仅展示本项目已学习的模板片段，不包含其他项目或全局模板。撤销后该片段不再参与后续分析。</div>
          <label class="switch">
            <input type="checkbox" id="template-show-revoked" />
            <span class="switch-track" aria-hidden="true"></span>
            <span class="switch-text">显示已撤销</span>
          </label>
        </div>
        <div id="template-list" style="margin-top:14px"></div>`,
      footer: `<button type="button" class="btn" data-close>关闭</button>`,
    });

    const listEl = $("#template-list", modal.root);
    const toggle = $("#template-show-revoked", modal.root);

    const render = (items) => {
      if (!items.length) {
        listEl.innerHTML = `<div class="empty" style="padding:18px">${includeRevoked ? "本项目暂无经验模板片段" : "本项目暂无生效中的经验模板片段"}</div>`;
        return;
      }
      const rows = items.map((item) => {
        const revoked = Boolean(item.revoked_at);
        const status = revoked
          ? `<span class="pill low">已撤销</span>
             <div class="small muted">${fmtDate(item.revoked_at)}${item.revoke_reason ? ` · ${esc(item.revoke_reason)}` : ""}</div>`
          : `<span class="pill ok">生效中</span>`;
        const action = !revoked && canReview
          ? `<button type="button" class="btn small danger" data-revoke-template="${esc(item.id)}">撤销</button>
             <div class="template-revoke-panel" data-revoke-panel="${esc(item.id)}" hidden style="margin-top:8px">
               <input type="text" maxlength="200" data-revoke-reason="${esc(item.id)}" placeholder="撤销原因（可选）" aria-label="撤销原因" />
               <div class="row" style="gap:6px;margin-top:6px">
                 <button type="button" class="btn tiny" data-cancel-revoke="${esc(item.id)}">取消</button>
                 <button type="button" class="btn tiny danger" data-confirm-revoke="${esc(item.id)}">确认撤销</button>
               </div>
             </div>`
          : `<span class="small muted">${revoked ? "—" : "无撤销权限"}</span>`;
        return `<tr>
          <td class="small" style="max-width:440px">
            <div style="max-height:120px;overflow:auto;white-space:pre-wrap;word-break:break-all">${esc(item.normalized_text || "—")}</div>
          </td>
          <td class="num">${num(item.char_count)}</td>
          <td class="num">${num(item.hit_count)}</td>
          <td>${fmtDate(item.created_at)}</td>
          <td>${status}</td>
          <td>${action}</td>
        </tr>`;
      }).join("");
      listEl.innerHTML = `
        <div class="row small" style="margin-bottom:8px">
          <span>共 <strong>${items.length}</strong> 条${includeRevoked ? "（含已撤销）" : "生效中"}</span>
        </div>
        <div class="table-scroll" style="max-height:460px">
          <table><thead><tr><th>模板内容</th><th class="num">字数</th><th class="num">命中次数</th><th>创建时间</th><th>状态</th><th>操作</th></tr></thead>
          <tbody>${rows}</tbody></table>
        </div>`;
      bindActions();
    };

    const bindActions = () => {
      $$("[data-revoke-template]", listEl).forEach((button) => button.addEventListener("click", () => {
        const panel = $(`[data-revoke-panel="${CSS.escape(button.dataset.revokeTemplate)}"]`, listEl);
        if (!panel) return;
        panel.hidden = false;
        button.disabled = true;
        $(`[data-revoke-reason="${CSS.escape(button.dataset.revokeTemplate)}"]`, listEl)?.focus();
      }));
      $$("[data-cancel-revoke]", listEl).forEach((button) => button.addEventListener("click", () => {
        const id = button.dataset.cancelRevoke;
        const panel = $(`[data-revoke-panel="${CSS.escape(id)}"]`, listEl);
        if (panel) panel.hidden = true;
        const trigger = $(`[data-revoke-template="${CSS.escape(id)}"]`, listEl);
        if (trigger) trigger.disabled = false;
      }));
      $$("[data-confirm-revoke]", listEl).forEach((button) => button.addEventListener("click", () => {
        const id = button.dataset.confirmRevoke;
        const reasonInput = $(`[data-revoke-reason="${CSS.escape(id)}"]`, listEl);
        withBusy(button, async () => {
          try {
            await api(`/projects/${project.id}/templates/${id}/revoke`, {
              method: "POST",
              body: { reason: (reasonInput?.value || "").trim() || null },
            });
            toast("模板片段已撤销，后续分析不再使用", "success");
            await load();
          } catch (error) {
            toast(error.message, "error");
          }
        }, "撤销中…");
      }));
    };

    const load = async () => {
      listEl.innerHTML = `<div class="loading" style="padding:18px">加载中…</div>`;
      try {
        const data = await api(`/projects/${project.id}/templates?include_revoked=${includeRevoked ? "true" : "false"}`);
        render(data.items || []);
      } catch (error) {
        listEl.innerHTML = `<div class="error-box small">${esc(error.message)}</div>`;
      }
    };

    toggle?.addEventListener("change", () => {
      includeRevoked = toggle.checked;
      load();
    });
    load();
  }

  window.BidUI = Object.assign(window.BidUI || {}, { openTemplateLibraryModal });
})();
