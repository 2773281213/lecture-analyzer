// 设置页：查可用型号、测能不能用（不刷新页面，没有脚本时按普通表单提交）、按服务商自动填、分类跟着滚动亮。
(function () {
  "use strict";

  // 统一解析设置页 AJAX 的 JSON 响应：遇到 403 HTML（如页面令牌过期）等非 JSON 响应时给出易懂提示，不抛解析错误
  async function readJsonResponse(resp, actionLabel) {
    const contentType = (resp.headers.get("content-type") || "").toLowerCase();
    let data = null;
    if (contentType.includes("application/json")) {
      try { data = await resp.json(); } catch (e) { data = null; }
    }
    if (!data) {
      if (resp.status === 403) {
        throw new Error("页面已过期，刷新以后再试一次");
      }
      throw new Error(actionLabel + "失败，服务端返回异常响应，刷新以后再试一次（HTTP " + resp.status + "）");
    }
    return data;
  }

  // U-4：测试连接 / 检测能力成功后，用服务端返回的 status 立即更新卡片头部的状态 chip
  function applyStatus(card, status) {
    if (!card || !status) return;
    const chip = card.querySelector("[data-status-chip]");
    if (!chip) return;
    chip.className = "chip " + (status.cls || "");
    chip.textContent = status.label || "";
    if (status.title) chip.title = status.title;
    else chip.removeAttribute("title");
  }

  // U-12：把服务端返回的 fix 渲染成「一句人话 + 去改某字段的锚点链接」，
  // 原来的报错放在可展开的 details 里；只展示建议，不自动保存。
  function renderFix(card, fix, detail) {
    if (!card) return;
    const box = card.querySelector("[data-fix-box]");
    if (!box) return;
    box.replaceChildren();
    if (!fix && !detail) {
      box.hidden = true;
      return;
    }
    if (fix) {
      const text = document.createElement("p");
      text.className = "probe-fix-text";
      text.textContent = fix.text || "";
      box.appendChild(text);
      if (fix.suggested !== null && fix.suggested !== undefined && fix.suggested !== "") {
        const suggestion = document.createElement("p");
        suggestion.className = "note";
        suggestion.textContent = "建议改为 " + fix.suggested;
        box.appendChild(suggestion);
      }
      if (fix.href) {
        const link = document.createElement("a");
        link.href = fix.href;
        link.textContent = "去改：" + (fix.label || "对应字段");
        box.appendChild(link);
      }
    }
    if (detail) {
      const folded = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "原来的报错";
      const code = document.createElement("code");
      code.textContent = detail;
      folded.append(summary, code);
      box.appendChild(folded);
    }
    box.hidden = false;
  }

  // U-3/U-5：通用的「用户改过就不覆盖」默认值填充（预设联动与 Harness 型号联动共用）
  function applyDefaultValue(field, value) {
    if (!field) return;
    const text = value == null ? "" : String(value);
    const last = field.dataset.lastDefault == null ? field.value : field.dataset.lastDefault;
    if (!field.dataset.userEdited || field.value === last) {
      field.value = text;
      field.dataset.lastDefault = text;
    }
  }

  // U-3：presence 默认 disabled，无 JS 提交不带它（沿用预设）；由预设联动或用户操作勾选框后启用。
  function enablePresetPresence(form, name) {
    if (!form || !name) return;
    const field = form.querySelector('input[type="hidden"][data-preset-presence="' + name + '"]');
    if (field) field.disabled = false;
  }

  function syncPreset(form, select, applyValues) {
    if (!form || !select) return;
    const opt = select.options[select.selectedIndex];
    const preset = Boolean(opt && opt.value);
    function fill(name, value) {
      if (!applyValues) return;
      const field = form.querySelector('[data-preset-field="' + name + '"]');
      if (!field) return;
      if (field.type === "checkbox") {
        if (!field.dataset.userEdited) {
          field.checked = Boolean(value);
          field.dataset.lastDefault = field.checked ? "1" : "0";
        }
      } else {
        applyDefaultValue(field, value);
      }
    }
    if (opt) {
      fill("adapter", opt.dataset.adapter || "");
      fill("structured", opt.dataset.structured || "");
      fill("base_url", opt.dataset.baseUrl || "");
      fill("vision", opt.dataset.vision === "1");
      fill("audio", opt.dataset.audio === "1");
      if (applyValues && opt.value && opt.dataset.adapter) {
        enablePresetPresence(form, "vision");
        enablePresetPresence(form, "audio");
      }
    }
    const summary = form.querySelector("[data-preset-summary]");
    if (summary) {
      if (!preset) {
        summary.textContent = "空着的项都按默认值来。";
      } else {
        let text = "空着的项都按这家的默认值来：一次最多写 " + (opt.dataset.maxOutput || "默认长度")
          + "，边写边传" + (opt.dataset.stream === "1" ? "开着" : opt.dataset.stream === "0" ? "关着" : "按接口格式定") + "。";
        if (opt.dataset.conservative === "1") text += "长度取得保守，长课会分几段写。";
        if (opt.dataset.note) text += opt.dataset.note;
        summary.textContent = text;
      }
    }
    syncPresetUrlHint(form);
  }

  function syncPresetUrlHint(form) {
    if (!form) return;
    const hint = form.querySelector("[data-url-hint]");
    if (!hint) return;
    const select = form.querySelector("[data-preset-select]");
    const opt = select && select.selectedOptions && select.selectedOptions[0];
    const adapterField = form.querySelector('[data-preset-field="adapter"]');
    const urlField = form.querySelector('[data-preset-field="base_url"]');
    const adapter = (adapterField && adapterField.value) || (opt && opt.dataset.adapter) || "";
    let text = "";
    let kind = "";
    if (adapter === "openai_compat" && urlField) {
      const url = urlField.value.trim();
      const presetUrl = (opt && opt.dataset.baseUrl) || "";
      if (url && (!presetUrl || url !== presetUrl)) {
        if (/\/v1\/?$/.test(url)) { text = "已含 /v1 ✓"; kind = "is-ok"; }
        else { text = "可能缺少 /v1"; kind = "is-error"; }
      }
    }
    hint.textContent = text;
    hint.classList.toggle("is-ok", kind === "is-ok");
    hint.classList.toggle("is-error", kind === "is-error");
  }

  // 设置页：步骤勾选清单、无状态模式联动与高风险工作区二次确认
  function syncStepAvailability(select) {
    const form = select && select.closest("form");
    const opt = select && select.selectedOptions && select.selectedOptions[0];
    if (!form || !opt) return;
    const allowed = new Set((opt.dataset.usable || "").split(",").filter(Boolean));
    form.querySelectorAll('[data-steps-checklist] input[type=checkbox][name="steps"]').forEach(function (box) {
      box.disabled = !allowed.has(box.value);
    });
  }

  function syncWorkspaceMode(form) {
    if (!form) return;
    const select = form.querySelector("[data-workspace-mode]");
    const field = form.querySelector("[data-workspace-field]");
    if (!select || !field) return;
    const stateless = select.value === "stateless";
    const box = field.querySelector('input[name="workspace_access"]');
    const present = field.querySelector('input[name="workspace_access_present"]');
    const note = field.querySelector("[data-workspace-stateless-note]");
    if (box) box.disabled = stateless;
    if (present) present.disabled = stateless;
    if (note) note.hidden = !stateless;
  }

  function setupSettingsEnhancements() {
    document.querySelectorAll("[data-steps-checklist]").forEach(function (list) {
      list.querySelectorAll("[data-steps-all], [data-steps-none]").forEach(function (button) {
        button.hidden = false;
      });
      const all = list.querySelector("[data-steps-all]");
      const none = list.querySelector("[data-steps-none]");
      if (all) all.addEventListener("click", function () {
        list.querySelectorAll('input[type=checkbox][name="steps"]').forEach(function (box) {
          if (!box.disabled) box.checked = true;
        });
      });
      if (none) none.addEventListener("click", function () {
        list.querySelectorAll('input[type=checkbox][name="steps"]').forEach(function (box) {
          if (!box.disabled) box.checked = false;
        });
      });
    });
    document.querySelectorAll("select[data-steps-select]").forEach(syncStepAvailability);
    document.querySelectorAll("form [data-workspace-mode]").forEach(function (select) {
      syncWorkspaceMode(select.closest("form"));
    });
    document.querySelectorAll("[data-preset-form]").forEach(function (form) {
      syncPreset(form, form.querySelector("[data-preset-select]"), false);
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setupSettingsEnhancements);
  else setupSettingsEnhancements();

  document.addEventListener("input", function (event) {
    const field = event.target.closest("[data-preset-field]");
    if (field) {
      field.dataset.userEdited = "1";
      if (field.dataset.presetField === "base_url") syncPresetUrlHint(field.closest("[data-preset-form]"));
    }
  });

  document.addEventListener("change", function (event) {
    const presetSelect = event.target.closest("[data-preset-select]");
    if (presetSelect) syncPreset(presetSelect.closest("[data-preset-form]"), presetSelect, true);
    const presetField = event.target.closest("[data-preset-field]");
    if (presetField) {
      presetField.dataset.userEdited = "1";
      if (presetField.tagName === "INPUT" && presetField.type === "checkbox") {
        enablePresetPresence(presetField.closest("[data-preset-form]"), presetField.name);
      }
      if (presetField.dataset.presetField === "adapter" || presetField.dataset.presetField === "base_url") {
        syncPresetUrlHint(presetField.closest("[data-preset-form]"));
      }
    }
    const select = event.target.closest("select[data-steps-select]");
    if (select) syncStepAvailability(select);
    const mode = event.target.closest("select[data-workspace-mode]");
    if (mode) syncWorkspaceMode(mode.closest("form"));
    const toggle = event.target.closest("[data-workspace-toggle]");
    if (toggle) {
      const form = toggle.closest("form");
      if (form) {
        if (toggle.checked) {
          form.dataset.confirm = toggle.dataset.workspaceConfirm || "确定开启只读工作区？";
        } else {
          delete form.dataset.confirm;
        }
      }
    }
  });

  document.addEventListener("submit", async function (event) {
    const form = event.target.closest("form[data-fetch-remote]");
    if (!form) return;
    event.preventDefault();
    event.stopPropagation();
    const card = form.closest("[data-profile-card]");
    if (!card) return;
    const button = form.querySelector("button");
    const status = card.querySelector("[data-probe-status]");
    const box = card.querySelector("[data-remote-box]");
    const modelInput = card.querySelector('input[name="model"]');
    const urlInput = card.querySelector('input[name="base_url"]');
    const csrfInput = form.querySelector('input[name="csrf"]');
    const original = button ? button.textContent : "";
    if (button) {
      button.disabled = true;
      button.textContent = button.dataset.busy || "正在查…";
    }
    if (status) {
      status.textContent = "正在查可用型号…";
      status.classList.remove("is-error", "is-ok");
    }
    try {
      const body = new URLSearchParams();
      if (csrfInput) body.set("csrf", csrfInput.value);
      if (urlInput && urlInput.value.trim()) body.set("base_url", urlInput.value.trim());
      const resp = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body: body.toString(),
      });
      const data = await readJsonResponse(resp, "查询");
      if (!resp.ok || !data.ok) {
        renderFix(card, data.fix, data.detail);
        throw new Error(data.error || data.message || "查询失败（HTTP " + resp.status + "）");
      }
      renderFix(card, null);
      const list = data.models || [];
      if (!box) return;
      box.replaceChildren();
      box.hidden = false;
      if (!list.length) {
        if (status) {
          status.textContent = "没有查到可用型号";
          status.classList.add("is-error");
        }
        return;
      }
      if (status) {
        status.textContent = "查到 " + list.length + " 个型号，点一个就填进去";
        status.classList.add("is-ok");
      }
      const filter = document.createElement("input");
      filter.type = "search";
      filter.className = "remote-models-filter";
      filter.placeholder = "筛选型号名…";
      const wrap = document.createElement("div");
      wrap.className = "remote-models-list";
      const buttons = list.map(function (name) {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "btn line remote-model-item";
        item.textContent = name;
        item.addEventListener("click", function () {
          if (modelInput) {
            modelInput.value = name;
            modelInput.dispatchEvent(new Event("input", { bubbles: true }));
            modelInput.focus();
          }
          if (status) status.textContent = "已填入「" + name + "」，点「存好」才算数";
        });
        wrap.appendChild(item);
        return item;
      });
      filter.addEventListener("input", function () {
        const q = filter.value.trim().toLowerCase();
        buttons.forEach(function (btn) {
          btn.hidden = Boolean(q) && !btn.textContent.toLowerCase().includes(q);
        });
      });
      box.append(filter, wrap);
    } catch (error) {
      if (status) {
        status.textContent = error.message || "没查成，检查一下网络";
        status.classList.add("is-error");
      }
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = original;
      }
    }
  }, true);

  // 设置页：异步测试模型连接（不刷新页面，不丢失未保存输入；无 JS 时自动降级为表单提交）
  document.addEventListener("submit", async function (event) {
    const form = event.target.closest("form[data-test-profile]");
    if (!form) return;
    event.preventDefault();
    event.stopPropagation();
    const card = form.closest("[data-profile-card]");
    const button = form.querySelector("button");
    const status = card && card.querySelector("[data-probe-status]");
    const csrfInput = form.querySelector('input[name="csrf"]');
    const original = button ? button.textContent : "";
    if (button) {
      button.disabled = true;
      button.textContent = button.dataset.busy || "正在测…";
    }
    if (status) {
      status.textContent = "正在问它一句话…";
      status.classList.remove("is-error", "is-ok");
    }
    try {
      const body = new URLSearchParams();
      if (csrfInput) body.set("csrf", csrfInput.value);
      const resp = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body: body.toString(),
      });
      const data = await readJsonResponse(resp, "测试");
      if (!resp.ok) throw new Error(data.error || data.message || "测试失败（HTTP " + resp.status + "）");
      renderFix(card, data.fix, data.ok ? null : data.detail);
      if (status) {
        status.textContent = data.message || (data.ok ? "能用" : "用不了");
        status.classList.toggle("is-ok", Boolean(data.ok));
        status.classList.toggle("is-error", !data.ok);
      }
      applyStatus(card, data.status);
    } catch (error) {
      if (status) {
        status.textContent = "测试失败：" + (error.message || "网络错误");
        status.classList.add("is-error");
      }
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = original;
      }
    }
  }, true);

  // 设置页：逐项检测模型声明的能力（图片、音频、结构化输出；无 JS 时表单提交后显示汇总）
  document.addEventListener("submit", async function (event) {
    const form = event.target.closest("form[data-check-capabilities]");
    if (!form) return;
    event.preventDefault();
    event.stopPropagation();
    const card = form.closest("[data-profile-card]");
    const button = form.querySelector("button");
    const box = card && card.querySelector("[data-capability-box]");
    const status = card && card.querySelector("[data-probe-status]");
    const csrfInput = form.querySelector('input[name="csrf"]');
    const original = button ? button.textContent : "";
    if (button) {
      button.disabled = true;
      button.textContent = button.dataset.busy || "正在测…";
    }
    if (status) {
      status.textContent = "正在测看图和听录音…";
      status.classList.remove("is-error", "is-ok");
    }
    if (box) {
      box.hidden = true;
      box.replaceChildren();
    }
    try {
      const body = new URLSearchParams();
      if (csrfInput) body.set("csrf", csrfInput.value);
      const resp = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body: body.toString(),
      });
      const data = await readJsonResponse(resp, "能力检测");
      if (data.discarded) {
        // U-4：配置已改变/结果被丢弃：采用服务端返回的当前状态，清空旧能力结果后结束。
        applyStatus(card, data.status);
        renderFix(card, null);
        if (box) {
          box.replaceChildren();
          box.hidden = true;
        }
        if (status) {
          status.textContent = data.message || "设置改过了，这次测的没有记下";
          status.classList.remove("is-ok");
          status.classList.add("is-error");
        }
        return;
      }
      if (!resp.ok || !data.ok) throw new Error(data.error || data.message || "检测失败（HTTP " + resp.status + "）");
      if (status) {
        status.classList.remove("is-error");
        status.textContent = data.message || "测完了";
      }
      applyStatus(card, data.status);
      const results = data.results || [];
      const rawDetail = results
        .filter(function (result) { return result.status === "failed" || result.status === "inconclusive"; })
        .map(function (result) { return (result.label || result.key || "") + "：" + (result.detail || "未知错误"); })
        .join("；");
      renderFix(card, data.fix, rawDetail || null);
      if (!box) return;
      results.forEach(function (result) {
        const row = document.createElement("div");
        row.className = "capability-result";
        const name = document.createElement("span");
        name.className = "capability-name";
        name.textContent = result.label;
        const state = document.createElement("span");
        const statusText = result.status === "ok"
          ? "支持"
          : result.status === "skipped"
            ? "没勾选，没测"
            : result.status === "inconclusive"
              ? "没测成"
              : result.status === "transport_only"
                ? "仅验证传输"
                : "不支持";
        state.className = "capability-state " + (result.status === "ok" ? "is-ok"
          : (result.status === "failed" ? "is-error" : "is-skipped"));
        state.textContent = statusText;
        row.append(name, state);
        if (result.detail && result.status !== "ok" && result.status !== "skipped") {
          const folded = document.createElement("details");
          const summary = document.createElement("summary");
          summary.textContent = "详情";
          const code = document.createElement("code");
          code.textContent = result.detail;
          folded.append(summary, code);
          row.appendChild(folded);
        }
        box.appendChild(row);
      });
      box.hidden = !results.length;
    } catch (error) {
      if (status) {
        status.textContent = "没测成：" + (error.message || "网络错误");
        status.classList.add("is-error");
      }
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = original;
      }
    }
  }, true);

  // 设置页：添加电脑上的工具时随工具切换自动更新默认型号（用户手动改过则保留）
  document.addEventListener("change", function (event) {
    const sel = event.target.closest("[data-harness-select]");
    if (!sel || !sel.form) return;
    const modelInput = sel.form.querySelector("[data-harness-model]");
    const opt = sel.options[sel.selectedIndex];
    if (!modelInput || !opt) return;
    applyDefaultValue(modelInput, opt.dataset.defaultModel || "");
  });
  document.addEventListener("input", function (event) {
    const inp = event.target.closest("[data-harness-model]");
    if (inp) inp.dataset.userEdited = "1";
  });

  // 同时只开一件事：点开这一件时上面那件收起来，标题会跑到屏幕外面，把它带回来
  document.querySelectorAll(".settings details[name] > summary").forEach(function (summary) {
    summary.addEventListener("click", function () {
      setTimeout(function () { if (summary.parentElement.open) summary.scrollIntoView({ block: "nearest" }); }, 0);
    });
  });
})();
