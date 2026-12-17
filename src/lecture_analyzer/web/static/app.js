// 书架的公共脚本：
// - 桌面程序里（pywebview 提供 window.pywebview.api）用原生对话框选择文件、在资源管理器里打开文件夹；
//   在浏览器里打开书架时没有这些按钮，手动粘贴完整路径；
// - 课件页面在页内弹窗查看；危险操作先确认；提交后按钮变灰，避免重复提交；
// - 勾选后批量操作的表单（如批量删除资料）：表头全选，一个都没勾时提示，确认文字里显示勾选的个数；
// - 后台任务：顶栏显示进行中的任务数；页面上的任务显示进度，结束后刷新页面（页面上有没提交的输入时只提示）；
//   任务页完成后跳到结果。
(function () {
  "use strict";
  const FINISHED = ["done", "failed", "cancelled", "paused"]; // 已暂停的任务不再变化，停止轮询
  const STATE_CLASS = { done: "done", failed: "failed", cancelled: "skipped", paused: "skipped" };

  // ---------- 桌面程序的原生对话框 ----------
  function nativeApi() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function markNative() {
    if (nativeApi()) document.body.classList.add("has-native");
  }
  window.addEventListener("pywebviewready", markNative);
  document.addEventListener("DOMContentLoaded", markNative);

  async function pick(button) {
    const api = nativeApi();
    const target = document.getElementById(button.dataset.target);
    if (!api || !target) return;
    const mode = button.dataset.pick;
    const paths = await api.pick(mode, button.dataset.types || "");
    if (!paths || !paths.length) return;
    const existing = mode === "file" ? "" : target.value.trim();
    target.value = (existing ? existing + "\n" : "") + paths.join("\n");
    target.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // ---------- 批量添加多讲：浏览器只拿得到文件名，用文件夹路径拼完整路径 ----------
  (function () {
    const fileInput = document.getElementById("batch-files");
    const folderInput = document.getElementById("batch-folder");
    const target = document.getElementById("field-batch-paths");
    if (!fileInput || !folderInput || !target) return;
    const fill = function () {
      const files = Array.from(fileInput.files || []);
      if (!files.length) return;
      const folder = folderInput.value.trim().replace(/^["']+|["']+$/g, "").trim().replace(/[\\/]+$/, "");
      const separator = folder.includes("/") && !folder.includes("\\") ? "/" : "\\";
      target.value = files.map(function (file) {
        return folder ? folder + separator + file.name : file.name;
      }).join("\n");
      target.dispatchEvent(new Event("input", { bubbles: true }));
    };
    fileInput.addEventListener("change", fill);
    folderInput.addEventListener("input", function () {
      if (fileInput.files && fileInput.files.length) fill();
    });
  })();

  // ---------- 课件页面弹窗 ----------
  function showPage(link) {
    const viewer = document.getElementById("page-viewer");
    if (!viewer || typeof viewer.showModal !== "function") return false;
    document.getElementById("viewer-image").src = link.href;
    document.getElementById("viewer-image").alt = link.title || link.textContent;
    document.getElementById("viewer-title").textContent = link.title || link.textContent;
    document.getElementById("viewer-open").href = link.href;
    viewer.showModal();
    return true;
  }

  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-pick]");
    if (button) {
      event.preventDefault();
      pick(button);
      return;
    }
    const opener = event.target.closest("[data-open-path]");
    if (opener && nativeApi()) {
      event.preventDefault();
      nativeApi().open_path(opener.dataset.openPath);
      return;
    }
    const page = event.target.closest("a.page-link");
    if (page && !event.ctrlKey && !event.metaKey && showPage(page)) {
      event.preventDefault();
      return;
    }
    const duplicates = event.target.closest("[data-check-duplicates]");  // 资料表：勾选来源重复的几份
    if (duplicates && duplicates.form) {
      duplicates.form.querySelectorAll("input[data-duplicate]").forEach(function (box) { box.checked = true; });
      duplicates.form.dataset.dirty = "1";
      return;
    }
    const dismiss = event.target.closest("[data-dismiss]");
    if (dismiss) dismiss.parentElement.remove();
  });

  // 点弹窗外面（背景）关闭
  document.addEventListener("click", function (event) {
    if (event.target.tagName === "DIALOG" && event.target.open) event.target.close();
  });

  // ---------- 表单：确认、防重复提交、记下有没有改动 ----------
  // data-need-checked 为批量操作的复选框名：一个都没勾时提示 data-empty；确认文字里的 {n} 换成勾选的个数
  function checkedCount(form) {
    return form.querySelectorAll('input[type=checkbox][name="' + form.dataset.needChecked + '"]:checked:not(:disabled)').length;
  }

  document.addEventListener("submit", function (event) {
    const form = event.target;
    const count = form.dataset.needChecked ? checkedCount(form) : null;
    if (count === 0) {
      event.preventDefault();
      window.alert(form.dataset.empty || "请先勾选");
      return;
    }
    let message = (event.submitter && event.submitter.dataset.confirm) || form.dataset.confirm || "";
    if (count !== null) message = message.replace("{n}", String(count));
    if (message && !window.confirm(message)) {
      event.preventDefault();
      return;
    }
    if (form.method === "dialog") return;
    const buttons = new Set(form.querySelectorAll("button:not([type=button]):not(:disabled)"));
    if (form.id) {
      const escaped = form.id.replace(/["\\]/g, "\\$&");
      document.querySelectorAll('button[form="' + escaped + '"]:not([type=button]):not(:disabled)')
        .forEach(function (button) { buttons.add(button); });
    }
    if (event.submitter && event.submitter.tagName === "BUTTON" && !event.submitter.disabled) {
      buttons.add(event.submitter);
    }
    buttons.forEach(function (button) {
      setTimeout(function () {
        button.disabled = true;
        button.dataset.submitting = button.textContent;
        if (button.dataset.busy) button.textContent = button.dataset.busy;
      }, 0);
    });
  });

  // 出错后按「返回」回到这一页时（浏览器缓存的页面），恢复提交时变灰的按钮
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    document.querySelectorAll("button[data-submitting]").forEach(function (button) {
      button.disabled = false;
      button.textContent = button.dataset.submitting;
      delete button.dataset.submitting;
    });
  });

  document.addEventListener("input", function (event) {
    const form = event.target.closest("form");
    if (form) form.dataset.dirty = "1";
  });

  // 表头的全选框：data-check-all 为同一表单里要一起勾选的复选框名
  document.addEventListener("change", function (event) {
    const all = event.target.closest("[data-check-all]");
    const form = all && all.closest("form");
    if (!form) return;
    form.querySelectorAll('input[type=checkbox][name="' + all.dataset.checkAll + '"]').forEach(function (box) {
      box.checked = all.checked;
    });
  });

  function pageIsDirty() {
    return document.querySelector("form[data-dirty]") !== null;
  }

  // ---------- 后台任务 ----------
  async function fetchJson(url) {
    const response = await fetch(url, { cache: "no-store" });
    if (!response.ok) throw new Error(String(response.status));
    return response.json();
  }

  function setState(element, data) {
    if (!element) return;
    element.textContent = data.state_label;
    element.className = "chip state-" + (STATE_CLASS[data.state] || "running");
  }

  function finishedMessage(item, data) {
    const progress = item.querySelector("[data-job-progress]");
    if (!progress) return;
    progress.textContent = data.state === "failed" ? data.error : "已结束，";
    const link = document.createElement("a");
    link.href = location.pathname + location.search;
    link.textContent = "刷新页面查看结果";
    progress.appendChild(link);
  }

  function watchItem(item) {
    const id = item.dataset.jobId;
    async function poll() {
      try {
        const data = await fetchJson("/api/jobs/" + encodeURIComponent(id));
        setState(item.querySelector("[data-job-state]"), data);
        const progress = item.querySelector("[data-job-progress]");
        if (!FINISHED.includes(data.state)) {
          if (progress) progress.textContent = data.progress || "";
          setTimeout(poll, 2000);
          return;
        }
        if ("reload" in item.dataset && !pageIsDirty()) {
          location.reload();
        } else {
          finishedMessage(item, data);
        }
      } catch (error) {
        setTimeout(poll, 5000);
      }
    }
    setTimeout(poll, 1500);
  }

  function watchJobPage(box) {
    const id = box.dataset.job;
    const progress = document.getElementById("job-progress");
    const error = document.getElementById("job-error");
    const elapsedEl = document.getElementById("job-elapsed");
    let timer = null;
    if (elapsedEl && !elapsedEl.dataset.finished && !FINISHED.includes(box.dataset.state) && elapsedEl.dataset.started) {
      const startedAt = Date.parse(elapsedEl.dataset.started);
      if (Number.isFinite(startedAt)) {
        const tick = function () {
          const secs = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
          const h = Math.floor(secs / 3600);
          const m = Math.floor((secs % 3600) / 60);
          const s = secs % 60;
          elapsedEl.textContent = h ? (h + " 小时 " + m + " 分 " + s + " 秒") : (m ? (m + " 分 " + s + " 秒") : (s + " 秒"));
        };
        tick();
        timer = setInterval(tick, 1000);
      }
    }
    async function poll() {
      try {
        const data = await fetchJson("/api/jobs/" + encodeURIComponent(id));
        setState(document.querySelector("#job-state .chip"), data);
        progress.textContent = data.state === "done" && data.summary ? data.summary : data.progress || "";
        error.textContent = data.error || "";
        error.hidden = !data.error;
        if (!FINISHED.includes(data.state)) {
          setTimeout(poll, 2000);
          return;
        }
        if (timer) clearInterval(timer);
        if (data.state !== "done") {
          if (!pageIsDirty()) location.reload(); // 换成「重试」或「继续」按钮
          return;
        }
        const actions = document.getElementById("job-actions");
        if (actions) actions.remove();
        if (data.url && data.url.startsWith("/") && !data.url.startsWith("//")) {
          document.getElementById("job-link").href = data.url;
          document.getElementById("job-result").hidden = false;
          if (!(data.warnings && data.warnings.length)) setTimeout(function () { location.href = data.url; }, 1200);
          else location.reload(); // 有需要注意的事项时留在本页显示
        }
      } catch (e) {
        progress.textContent = "暂时连不上书架程序，稍后自动重试…";
        setTimeout(poll, 5000);
      }
    }
    if (!FINISHED.includes(box.dataset.state)) poll();
  }

  // 状态栏：第一个进行中的任务和进度；书架首页：最近的几个任务
  function showJobs(data) {
    const status = document.getElementById("status-job");
    const text = document.getElementById("status-job-text");
    if (status && text) {
      const running = data.jobs.filter(function (job) { return job.active; });
      const first = running.find(function (job) { return job.state === "running"; }) || running[0];
      status.classList.toggle("is-idle", !first);
      text.textContent = first
        ? "#" + first.id + " " + first.label + (first.progress ? " · " + first.progress : "") +
          (running.length > 1 ? "（共 " + running.length + " 个任务）" : "")
        : "没有进行中的后台任务";
      status.href = first ? "/jobs/" + first.id : "/jobs";
    }
    const recent = document.getElementById("recent-jobs");
    if (!recent) return;
    recent.replaceChildren();
    data.jobs.slice(0, 5).forEach(function (job) {
      const row = document.createElement("tr");
      const id = document.createElement("td");
      id.className = "num muted-cell";
      id.style.width = "56px";
      id.textContent = "#" + job.id;
      const label = document.createElement("td");
      const link = document.createElement("a");
      link.href = "/jobs/" + job.id;
      link.textContent = job.label;
      label.appendChild(link);
      const state = document.createElement("td");
      const chip = document.createElement("span");
      setState(chip, job);
      state.appendChild(chip);
      if (job.active && job.progress) state.append(" " + job.progress);
      const time = document.createElement("td");
      time.className = "num muted-cell";
      time.style.whiteSpace = "nowrap";
      time.textContent = (job.updated_at || job.created_at || "").replace("T", " ").slice(5, 16);
      row.append(id, label, state, time);
      recent.appendChild(row);
    });
    if (!data.jobs.length) {
      const row = recent.insertRow();
      row.insertCell().textContent = "还没有后台任务";
      row.cells[0].className = "muted";
    }
  }

  function watchBadge() {
    const badge = document.getElementById("jobs-badge");
    const count = document.getElementById("jobs-count");
    if (!badge || !count) return;
    async function poll() {
      try {
        const data = await fetchJson("/api/jobs");
        count.textContent = data.active;
        count.hidden = !data.active;
        badge.classList.toggle("is-busy", data.active > 0);
        showJobs(data);
      } catch (e) {
        // 书架程序暂时没响应时下次再试
      }
      setTimeout(poll, 5000);
    }
    // 有任务在跑、或页面上有任务列表时马上读一次（状态栏显示具体是哪个任务）
    setTimeout(poll, document.getElementById("recent-jobs") || !count.hidden ? 0 : 5000);
  }

  // ---------- 折叠内容与报错字段锚点 ----------
  // 跳到折叠区里的知识点或报错字段时，先展开所有未展开的祖先 details（含目标自身），
  // 目标是表单控件时聚焦；带 -f- 的字段锚点短暂高亮。打印时全部展开，打印完恢复。
  function revealHash() {
    if (!location.hash) return;
    let target = null;
    try { target = document.querySelector(decodeURIComponent(location.hash)); } catch (e) { return; }
    if (!target) return;
    let folded = target.closest("details:not([open])");
    while (folded) {
      folded.open = true;
      folded = folded.parentElement ? folded.parentElement.closest("details:not([open])") : null;
    }
    const isField = target.id && target.id.indexOf("-f-") !== -1;
    if (isField) {
      target.classList.add("is-field-error");
      setTimeout(function () { target.classList.remove("is-field-error"); }, 3000);
    }
    if (target.matches && target.matches("input, select, textarea, button")) {
      target.focus({ preventScroll: true });
    }
    target.scrollIntoView();
  }
  window.addEventListener("hashchange", revealHash);
  document.addEventListener("click", function (event) {  // 再次点同一个目录项时没有 hashchange
    if (event.target.closest('a[href^="#"]')) setTimeout(revealHash, 0);
  });
  let openedForPrint = [];
  window.addEventListener("beforeprint", function () {
    openedForPrint = Array.from(document.querySelectorAll(
      "details.rest-points:not([open]), details.qa-item-question:not([open]), details.type-strategy:not([open])"
    ));
    openedForPrint.forEach(function (d) { d.open = true; });
  });
  window.addEventListener("afterprint", function () {
    openedForPrint.forEach(function (d) { d.open = false; });
    openedForPrint = [];
  });

  // 复制纯文本：优先异步剪贴板 API，权限被拒或浏览器不支持时退回临时 textarea
  function copyPlainText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(function () { legacyCopy(text); });
      return;
    }
    legacyCopy(text);
  }

  function legacyCopy(text) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    document.body.appendChild(area);
    area.select();
    try {
      document.execCommand("copy");
    } catch (error) {
      // 复制失败不影响页面其余功能
    }
    document.body.removeChild(area);
  }

  // 复制成功后把按钮文字换成「已复制」，1.5 秒后还原。原文字只在第一次点击时缓存进 dataset：
  // 每次都以当前文字为准的话，连点第二次会把「已复制」当成原文字，之后就再也还原不回来；
  // 连点时先清掉上一个定时器，从最后一次点击重新计时。
  function flashCopied(button) {
    if (!button.dataset.copyLabel) button.dataset.copyLabel = button.textContent;
    clearTimeout(Number(button.dataset.copyTimer));
    button.textContent = "已复制";
    button.dataset.copyTimer = setTimeout(function () {
      button.textContent = button.dataset.copyLabel;
    }, 1500);
  }

  // 问答正文的纯文本：先克隆正文 DOM，去掉依据（[data-evidence]：老师原话、资料出处，以及包着 [N1]
  // 上标与文字出处的 cite-group），再取文本——「显示依据」打开时复制也不会把出处带出去。
  // KaTeX 把每条公式渲染成隐藏的 .katex-mathml 原文 + 可见的 .katex-html 排版两份，直接取文本会重复、
  // 还会被排版节点拆成碎片，所以先把 mathml 整份删掉，再把每个 .katex 换回它 .katex-html 压平后的单行文字。
  // 克隆挂到屏幕外的临时容器里取 innerText，段落、列表才会各占一行（游离节点只有挤在一起的 textContent）。
  function bodyPlainText(source) {
    const clone = source.cloneNode(true);
    clone.querySelectorAll("[data-evidence]").forEach(function (el) { el.remove(); });
    clone.querySelectorAll(".katex-mathml").forEach(function (el) { el.remove(); });
    clone.querySelectorAll(".katex").forEach(function (el) {
      const html = el.querySelector(".katex-html");
      el.replaceWith(document.createTextNode(html ? html.textContent.replace(/\s+/g, " ").trim() : ""));
    });
    const holder = document.createElement("div");
    holder.style.position = "absolute";
    holder.style.left = "-10000px";
    holder.style.top = "0";
    holder.appendChild(clone);
    document.body.appendChild(holder);
    const text = (clone.innerText || clone.textContent || "").replace(/\n{3,}/g, "\n\n").trim();
    document.body.removeChild(holder);
    return text;
  }

  // 问答多题卡片按依据状态筛选（全部 / 有依据 / 推断 / 未找到 / 失败）
  document.addEventListener("click", function (event) {
    const copyBtn = event.target.closest("[data-qa-copy-key]");
    if (copyBtn) {
      event.preventDefault();  // 按钮在 <summary> 里：不要顺带折叠速查条
      const turn = copyBtn.closest(".qa-turn") || document;
      const items = Array.from(turn.querySelectorAll("[data-qa-key-item]"))
        .map(function (el) { return el.getAttribute("data-qa-key-item") || ""; })
        .filter(function (text) { return text; });
      const rows = [];
      for (let i = 0; i < items.length; i += 10) rows.push(items.slice(i, i + 10).join(" "));
      copyPlainText(rows.join("\n"));
      flashCopied(copyBtn);
      return;
    }
    // 单题回答与多题里的非选择题卡片：复制这一条的纯净正文（不带 [N1] 上标与出处文字）
    const copyBody = event.target.closest("[data-qa-copy]");
    if (copyBody) {
      event.preventDefault();
      const body = (copyBody.closest(".qa-item-card") || copyBody.closest(".qa-turn"))
        .querySelector("[data-qa-copy-body]");
      if (!body) return;
      copyPlainText(bodyPlainText(body));
      flashCopied(copyBody);
      return;
    }
    const chip = event.target.closest(".qa-quick-chip");
    if (chip) {
      const targetId = (chip.getAttribute("href") || "").replace(/^#/, "");
      const target = targetId ? document.getElementById(targetId) : null;
      const turn = chip.closest(".qa-turn");
      if (target && target.hidden && turn) {
        const allBtn = turn.querySelector('[data-qa-filter="all"]');
        if (allBtn) allBtn.click();
      }
      return;
    }
    const btn = event.target.closest("[data-qa-filter]");
    if (!btn) return;
    const bar = btn.closest("[data-qa-filters]");
    const turn = btn.closest(".qa-turn");
    if (!bar || !turn) return;
    const wanted = btn.dataset.qaFilter;
    bar.querySelectorAll("[data-qa-filter]").forEach(function (item) {
      item.classList.toggle("is-active", item === btn);
    });
    turn.querySelectorAll(".qa-item-card[data-qa-basis]").forEach(function (card) {
      card.hidden = wanted !== "all" && card.dataset.qaBasis !== wanted;
    });
  });

  // 问答重答讲次复选框按需挂载，避免 100 题时在 DOM 里复制数千个隐藏节点
  document.addEventListener("toggle", function (event) {
    const details = event.target;
    if (!details || !details.classList || !details.classList.contains("qa-reask") || !details.open) return;
    const slot = details.querySelector("[data-qa-hint-slot]");
    if (!slot || slot.childElementCount > 0) return;
    const turn = details.closest(".qa-turn");
    const tpl = turn ? turn.querySelector("template[data-qa-hint-tpl]") : null;
    if (tpl && tpl.content) slot.appendChild(tpl.content.cloneNode(true));
  }, true);

  document.addEventListener("DOMContentLoaded", function () {
    revealHash();
    document.querySelectorAll("[data-job-id]").forEach(watchItem);
    const box = document.getElementById("job");
    if (box) watchJobPage(box);
    watchBadge();
    document.querySelectorAll("dialog[data-open]").forEach(function (dialog) {
      if (typeof dialog.showModal === "function") dialog.showModal();
      else dialog.setAttribute("open", "");
    });
  });
})();

// 工作台：主题、侧栏、列表选中后在右栏显示详情、筛选、页签、侧栏目录跟随滚动。
// 界面偏好记在 Cookie 里（web/themes.py 读取）：Cookie 不分端口，桌面程序每次启动端口不同也能记住。
(function () {
  "use strict";
  const root = document.documentElement;
  const YEAR = 365 * 24 * 3600;

  function remember(name, value) {
    document.cookie = name + "=" + encodeURIComponent(value) + "; max-age=" + YEAR + "; path=/; SameSite=Lax";
  }

  // ---------- 阅读字号（存 localStorage；head 里的脚本已在绘制前应用） ----------
  const FONT_SIZES = ["standard", "large", "xlarge"];

  function currentFontSize() {
    try {
      const stored = window.localStorage.getItem("lec_font_size");
      if (FONT_SIZES.indexOf(stored) >= 0) return stored;
    } catch (error) {}
    return root.getAttribute("data-font-size") || "standard";
  }

  function applyFontSize(value, persist) {
    const size = FONT_SIZES.indexOf(value) >= 0 ? value : "standard";
    if (size === "standard") root.removeAttribute("data-font-size");
    else root.setAttribute("data-font-size", size);
    document.querySelectorAll("button[data-font-size]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.fontSize === size ? "true" : "false");
    });
    if (persist) {
      try {
        if (size === "standard") window.localStorage.removeItem("lec_font_size");
        else window.localStorage.setItem("lec_font_size", size);
      } catch (error) {}
    }
  }

  applyFontSize(currentFontSize(), false);
  document.addEventListener("click", function (event) {
    const button = event.target.closest("button[data-font-size]");
    if (!button) return;
    event.preventDefault();
    applyFontSize(button.dataset.fontSize, true);
  });

  // ---------- 主题 ----------
  const menu = document.getElementById("theme-menu");
  const menuButton = document.getElementById("theme-button");
  const systemDark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function syncPrefs() {
    const chosen = root.getAttribute("data-chosen");
    document.querySelectorAll("[data-set-theme]").forEach(function (option) {
      option.setAttribute("aria-checked", option.dataset.setTheme === chosen ? "true" : "false");
    });
    const option = document.querySelector('[data-set-theme="' + chosen + '"]');
    if (option) {
      document.querySelectorAll("[data-theme-name]").forEach(function (el) { el.textContent = option.dataset.name; });
    }
    document.querySelectorAll('[data-pref="autodark"]').forEach(function (box) { box.checked = root.hasAttribute("data-autodark"); });
    document.querySelectorAll('[data-pref="glass"]').forEach(function (box) { box.checked = root.getAttribute("data-glass") !== "off"; });
  }

  function switching(change) {
    root.classList.add("theme-switching");  // 换主题时不播放过渡动画，免得各处颜色先后变化
    change();
    if (window.lecApplyTheme) window.lecApplyTheme();
    syncPrefs();
    requestAnimationFrame(function () {
      requestAnimationFrame(function () { root.classList.remove("theme-switching"); });
    });
  }

  function setTheme(id) {
    switching(function () {
      root.setAttribute("data-chosen", id);
      remember("lec_theme", id);
      // 系统是深色、又开着「跟随系统」时选了浅色主题会看不到变化：明确选的主题优先，关掉跟随
      if (id !== "night" && root.hasAttribute("data-autodark") && systemDark && systemDark.matches) {
        root.removeAttribute("data-autodark");
        remember("lec_autodark", "0");
      }
    });
  }

  function setPref(name, on) {
    switching(function () {
      if (name === "autodark") {
        root.toggleAttribute("data-autodark", on);
        remember("lec_autodark", on ? "1" : "0");
      } else if (name === "glass") {
        if (on) root.removeAttribute("data-glass");
        else root.setAttribute("data-glass", "off");
        remember("lec_glass", on ? "1" : "0");
      }
    });
  }

  function openMenu(open) {
    if (!menu) return;
    menu.hidden = !open;
    if (menuButton) menuButton.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      const current = menu.querySelector('[aria-checked="true"]') || menu.querySelector("[data-set-theme]");
      if (current) current.focus();
    }
  }

  // ---------- 显示依据（总复习、考前报告、问答共用；状态记在 Cookie lec_evidence，与 themes.ui_prefs 对应） ----------
  // 关闭时老师原话、出处清单、模型名与生成信息都不显示（样式表按 html:not([data-show-evidence]) 隐藏）。
  function syncEvidence() {
    const on = root.hasAttribute("data-show-evidence");
    document.querySelectorAll("[data-evidence-toggle]").forEach(function (button) {
      button.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  syncEvidence();
  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-evidence-toggle]");
    if (!button) return;
    event.preventDefault();
    const on = !root.hasAttribute("data-show-evidence");
    root.toggleAttribute("data-show-evidence", on);
    remember("lec_evidence", on ? "1" : "0");
    syncEvidence();
  });

  // 「导出」下拉：点菜单外面就收起来（按 Esc 关闭在下面的 keydown 里）
  document.addEventListener("click", function (event) {
    document.querySelectorAll("details.export-menu[open]").forEach(function (box) {
      if (!box.contains(event.target)) box.open = false;
    });
  });

  // ---------- 侧栏：宽窗口里显示 / 隐藏（记住），窄窗口里临时展开 ----------
  const app = document.getElementById("app");
  const narrow = window.matchMedia ? window.matchMedia("(max-width: 1080px)") : null;

  function toggleSide() {
    if (!app) return;
    if (narrow && narrow.matches) {
      app.classList.toggle("side-peek");
      return;
    }
    const off = !app.classList.contains("side-off");
    app.classList.toggle("side-off", off);
    remember("lec_side", off ? "0" : "1");
  }

  // ---------- 列表选中一行，右栏显示它的详情 ----------
  function select(row) {
    const table = row.closest("table");
    if (!table) return;
    table.querySelectorAll("tr.is-selected").forEach(function (r) { r.classList.remove("is-selected"); });
    row.classList.add("is-selected");
    const id = row.dataset.select;
    document.querySelectorAll(".insp-panel[data-panel]").forEach(function (panel) {
      panel.hidden = panel.dataset.panel !== id;
    });
  }

  // ---------- 页签（右栏的转写 / 考点信号 / 本讲信息） ----------
  function showTab(tab) {
    const list = tab.closest('[role="tablist"]');
    const scope = list.parentElement;
    list.querySelectorAll('[role="tab"]').forEach(function (t) {
      t.setAttribute("aria-selected", t === tab ? "true" : "false");
    });
    scope.querySelectorAll("[data-pane]").forEach(function (pane) { pane.hidden = pane.dataset.pane !== tab.dataset.tab; });
  }

  function filterLectures(button) {
    const wanted = button.dataset.state;
    button.parentElement.querySelectorAll("[data-state]").forEach(function (b) {
      b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
    document.querySelectorAll("#lecture-table tbody tr[data-state]").forEach(function (row) {
      row.hidden = Boolean(wanted) && row.dataset.state !== wanted;
    });
  }

  function filterJobs(button) {
    const wanted = button.dataset.jobGroup;
    button.parentElement.querySelectorAll("[data-job-group]").forEach(function (b) {
      b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
    document.querySelectorAll("#jobs-table tbody tr[data-job-row]").forEach(function (row) {
      row.hidden = Boolean(wanted) && row.dataset.jobRow !== wanted;
    });
  }

  function setShelfView(button) {
    const shelf = document.getElementById("shelf");
    if (shelf) shelf.className = shelf.className.replace(/shelf-view-\w+/, "shelf-view-" + button.dataset.shelfView);
    document.querySelectorAll("[data-shelf-view]").forEach(function (b) {
      b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
    remember("lec_shelf_view", button.dataset.shelfView);
  }

  document.addEventListener("click", function (event) {
    const target = event.target;
    if (target.closest("#theme-button, [data-open-theme]")) {
      if (menu) openMenu(menu.hidden);
      return;
    }
    const option = target.closest("[data-set-theme]");
    if (option) {
      setTheme(option.dataset.setTheme);
      return;
    }
    if (menu && !menu.hidden && !target.closest("#theme-menu")) openMenu(false);
    if (target.closest("#side-toggle")) {
      toggleSide();
      return;
    }
    if (app && app.classList.contains("side-peek") && !target.closest("#side")) app.classList.remove("side-peek");
    const view = target.closest("[data-shelf-view]");
    if (view) {
      setShelfView(view);
      return;
    }
    const stateButton = target.closest("[data-state-filter] [data-state]");
    if (stateButton) {
      filterLectures(stateButton);
      return;
    }
    const jobFilterButton = target.closest("[data-job-filter] [data-job-group]");
    if (jobFilterButton) {
      filterJobs(jobFilterButton);
      return;
    }
    const tab = target.closest('[role="tab"][data-tab]');
    if (tab) {
      showTab(tab);
      return;
    }
    const opener = target.closest("[data-open-details]");
    if (opener) {
      const details = document.getElementById(opener.dataset.openDetails);
      if (details) details.open = true;
    }
    const row = target.closest("tr[data-select]");
    if (row && !target.closest("a, button, input, select, form, label")) select(row);
  });

  // 双击一行打开它（课程、讲）
  document.addEventListener("dblclick", function (event) {
    const row = event.target.closest("tr[data-select]");
    if (!row || event.target.closest("a, button, input, select, form")) return;
    const link = row.querySelector("a[href]");
    if (link) location.href = link.href;
  });

  document.addEventListener("change", function (event) {
    const pref = event.target.closest("[data-pref]");
    if (pref) setPref(pref.dataset.pref, pref.checked);
  });

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      if (menu && !menu.hidden) {
        openMenu(false);
        if (menuButton) menuButton.focus();
      }
      document.querySelectorAll("details.export-menu[open]").forEach(function (box) { box.open = false; });
      if (app) app.classList.remove("side-peek");
      return;
    }
    // 列表里用上下键换选中的行
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    if (event.target.closest("input, select, textarea, audio, video, #theme-menu")) return;
    const current = document.querySelector("tr[data-select].is-selected");
    if (!current) return;
    const step = function (row) { return event.key === "ArrowDown" ? row.nextElementSibling : row.previousElementSibling; };
    let next = step(current);
    while (next && (next.hidden || !next.dataset.select)) next = step(next);
    if (!next) return;
    event.preventDefault();
    select(next);
    next.scrollIntoView({ block: "nearest" });
  });

  // ---------- 书架首页：筛选课程 ----------
  document.addEventListener("input", function (event) {
    if (event.target.id !== "course-filter") return;
    const words = event.target.value.trim().toLowerCase();
    document.querySelectorAll("[data-filter]").forEach(function (el) {
      el.hidden = Boolean(words) && !el.dataset.filter.toLowerCase().includes(words);
    });
    document.querySelectorAll("[data-course-item]").forEach(function (el) {
      el.hidden = Boolean(words) && !el.dataset.courseItem.toLowerCase().includes(words);
    });
  });

  // ---------- 侧栏目录跟随滚动：标出正在看的部分 ----------
  // 目录按章 / 按题型折叠（details.toc-chapter）：高亮到某个知识点时把它所在的组自动展开
  function revealTocChapter(link) {
    const chapter = link.closest ? link.closest("details.toc-chapter") : null;
    if (chapter && !chapter.open) chapter.open = true;
  }

  function spy() {
    const main = document.getElementById("main");
    const links = Array.from(document.querySelectorAll('[data-spy] a[href^="#"]'));
    if (!main || !links.length || !window.IntersectionObserver) return;
    const targets = links.map(function (link) {
      try { return document.querySelector(decodeURIComponent(link.getAttribute("href"))); } catch (e) { return null; }
    });
    const visible = new Set();
    function mark() {
      // 离内容区顶部最近的可见部分；知识点卡片优先标在侧栏的子项上
      let index = -1;
      let best = Infinity;
      targets.forEach(function (el, i) {
        if (!el || !visible.has(el)) return;
        const score = Math.abs(el.getBoundingClientRect().top - 90) - (links[i].classList.contains("side-sub") ? 40 : 0);
        if (score < best) {
          best = score;
          index = i;
        }
      });
      if (index >= 0) {
        links.forEach(function (link, i) {
          const on = i === index;
          link.classList.toggle("is-on", on);
          if (on) revealTocChapter(link);
        });
      }
    }
    const observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) visible.add(entry.target);
        else visible.delete(entry.target);
      });
      mark();
    }, { root: main, rootMargin: "-60px 0px -45% 0px" });
    targets.forEach(function (el) { if (el) observer.observe(el); });
  }

  document.addEventListener("DOMContentLoaded", function () {
    syncPrefs();
    spy();
    // 窗口从窄变宽时收起临时展开的侧栏
    if (narrow && narrow.addEventListener) {
      narrow.addEventListener("change", function () { if (app) app.classList.remove("side-peek"); });
    }
  });
})();

// 问答页的附件：拖入微信、资源管理器里的文件，先上传到本机书架，提问时只提交附件编号。
(function () {
  "use strict";
  const form = document.querySelector("[data-qa-ask]");
  if (!form) return;
  const field = form.querySelector("[data-attach-field]");
  const drop = form.querySelector("[data-attach-drop]");
  const input = form.querySelector("[data-attach-input]");
  const list = form.querySelector("[data-attach-list]");
  const status = form.querySelector("[data-attach-status]");
  const previewBox = form.querySelector("[data-qa-preview]");
  const previewText = form.querySelector("[data-qa-preview-text]");
  const rangeWrap = form.querySelector("[data-qa-range-wrap]");
  const rangeLabel = form.querySelector("[data-qa-range-label]");
  const rangeInput = form.querySelector("[data-qa-range]");
  const ocrWrap = form.querySelector("[data-qa-ocr-wrap]");
  const ocrBox = form.querySelector("[data-qa-ocr]");
  const ocrLabel = form.querySelector("[data-qa-ocr-label]");
  const styleSelect = form.querySelector('select[name="answer_style"]');
  const questionInput = form.querySelector('textarea[name="question"]');
  const submit = form.querySelector("[data-ask-submit]");
  const csrf = form.querySelector('input[name="csrf"]').value;
  const uploadUrl = form.dataset.uploadUrl;
  const previewUrl = form.dataset.previewUrl || "";
  const maxFiles = Number(form.dataset.maxFiles || "6");
  const maxBytes = Number(form.dataset.maxBytes || "0");
  const allowed = [".pdf", ".doc", ".docx", ".ppt", ".pptx", ".txt", ".md", ".png", ".jpg", ".jpeg", ".bmp"];
  let pending = 0;
  let added = 0;
  let dragDepth = 0;
  let previewSeq = 0;
  let previewTimer = null;
  const seen = new Set();

  function attachmentIds() {
    return Array.from(form.querySelectorAll('input[name="attachment"]')).map(function (el) { return el.value; });
  }

  function syncQuestionRequired() {
    const qInput = form.querySelector('textarea[name="question"]');
    if (qInput) qInput.required = added === 0;
  }

  function formatPreview(p) {
    if (p.mode === "multi") {
      const topicOutline = Boolean(p.topic_outline);
      const unit = topicOutline ? "条" : "题";
      const kinds = [];
      if (!topicOutline && p.choice_count) kinds.push(p.choice_count + " 道客观题");
      if (!topicOutline && p.free_count) kinds.push(p.free_count + " 道问答题");
      const countText = p.selected_count < p.question_count
        ? "共识别 " + p.question_count + " " + unit + "，本次将答 " + p.selected_count + " " + unit
        : "已识别 " + p.question_count + " " + unit;
      const rModel = p.retrieve_model ? "（" + p.retrieve_model + "）" : "";
      const aModel = p.answer_model ? "（" + p.answer_model + "）" : "";
      let text = countText + (kinds.length ? "（" + kinds.join("、") + "）" : "") +
        (topicOutline ? " · 将逐条整理：预计 " : " · 将进入逐题作答：预计 ") + p.retrieve_calls + " 次检索" + rModel +
        " + " + p.answer_calls + " 次回答" + aModel;
      const priced = p.cost_low_usd !== null && p.cost_low_usd !== undefined;
      const scope = p.cost_scope || "";
      if (priced && p.cost_high_usd !== null && p.cost_high_usd !== undefined) {
        const amount = "约 $" + Number(p.cost_low_usd).toFixed(2) + "–$" + Number(p.cost_high_usd).toFixed(2);
        // 检索走本机 Harness、回答走付费 API 时，金额只算 API 那一步，必须写明
        text += (scope === "api_only" ? "，API 步骤" + amount + "（另一环节使用本机 Harness 订阅额度）" : "，" + amount);
      } else if (scope === "unpriced") {
        text += (p.answer_is_harness || p.retrieve_is_harness)
          ? " · 本机 Harness + API（API 档案未填单价，无法估算费用）"
          : "（未填模型单价，无法估算费用）";
      } else if (p.answer_is_harness || p.retrieve_is_harness) {
        text += " · 使用本机 Harness 订阅额度（不按 API 美元计费）";
      } else {
        text += "（未填模型单价，无法估算费用）";
      }
      if (p.answer_is_harness && p.answer_concurrency) {
        text += "，问答并发上限 " + p.answer_concurrency + " 批";
        if (p.answer_calls > p.answer_concurrency) text += "（批数较多时耗时偏长）";
      }
      if (p.truncated) text += " · 附件较长，仅展开前面一部分";
      if (p.range_error) text += " · " + p.range_error;
      return text;
    }
    if (p.mode === "scanned") {
      if (p.ocr_available) {
        const modelText = p.ocr_model ? "（" + p.ocr_model + "）" : "";
        let text = "检测到 " + p.scanned_pages + " 页图片/扫描件（默认走单题看图路径）；" +
          "勾选下方选项可先用页面识别模型" + modelText + "转文字再逐题作答（预计增加 " + p.ocr_calls + " 次识别）";
        if (p.truncated) text += " · 单次最多识别前 " + p.ocr_pages + " 页";
        return text + "。";
      }
      return "检测到 " + p.scanned_pages + " 页图片/扫描件（当前未配置看图识别档案，将按单题看图回答）。";
    }
    return p.truncated ? "附件较长，仅展开前面一部分。" : "";
  }

  function resetRangeField() {
    // 不是逐题模式时清空并禁用题号范围，避免残留的 question_range 跟着提交
    if (rangeWrap) rangeWrap.hidden = true;
    if (rangeLabel) rangeLabel.textContent = "只答部分题（留空答全部）";
    if (rangeInput) {
      rangeInput.value = "";
      rangeInput.disabled = true;
    }
  }

  function hidePreview() {
    if (!previewBox || !previewText) return;
    previewBox.hidden = true;
    previewText.textContent = "";
    previewText.classList.remove("is-error");
    resetRangeField();
    if (ocrWrap) ocrWrap.hidden = true;
    if (ocrBox) ocrBox.checked = false;
  }

  async function refreshPreview() {
    if (!previewBox || !previewText || !previewUrl) return;
    const ids = attachmentIds();
    if (!ids.length) {
      hidePreview();
      return;
    }
    const seq = ++previewSeq;
    try {
      const resp = await fetch(previewUrl, {
        method: "POST",
        headers: { "X-CSRF": csrf, "Content-Type": "application/json" },
        body: JSON.stringify({
          attachments: ids,
          question: questionInput ? questionInput.value.trim() : "",
          question_range: rangeInput ? rangeInput.value.trim() : "",
          answer_style: styleSelect ? styleSelect.value : "default",
        }),
      });
      if (seq !== previewSeq) return;
      const data = await resp.json();
      if (!resp.ok || !data || !data.preview) {
        hidePreview();
        return;
      }
      const p = data.preview;
      const text = formatPreview(p);
      previewText.textContent = text;
      previewText.classList.toggle("is-error", Boolean(p.range_error));
      if (p.mode === "multi") {
        if (rangeWrap) rangeWrap.hidden = false;
        if (rangeInput) rangeInput.disabled = false;
        if (rangeLabel) rangeLabel.textContent = p.topic_outline
          ? "只答部分要点（留空答全部）" : "只答部分题（留空答全部）";
      } else {
        resetRangeField();
      }
      const showOcr = p.mode === "scanned" && Boolean(p.ocr_available);
      if (ocrWrap) ocrWrap.hidden = !showOcr;
      if (ocrBox && !showOcr) ocrBox.checked = false; // 默认不勾选，仅由用户主动勾选启用
      if (ocrLabel && showOcr) {
        ocrLabel.textContent = "先识别这 " + p.ocr_pages + " 页里的题目再逐题作答（默认不勾选）";
      }
      previewBox.hidden = !text && p.mode !== "multi" && !showOcr;
    } catch (error) {
      // 预览失败（含 403/500 等非 JSON 响应）不影响正常提问，但要把上一次的预览清掉
      hidePreview();
    }
  }

  function setStatus(text, error) {
    status.textContent = text || "";
    status.classList.toggle("is-error", Boolean(error));
  }

  function suffixOf(name) {
    const dot = name.lastIndexOf(".");
    return dot < 0 ? "" : name.slice(dot).toLowerCase();
  }

  function isFileDrag(event) {
    return Boolean(event.dataTransfer) && Array.from(event.dataTransfer.types || []).indexOf("Files") >= 0;
  }

  function makeRow(file) {
    const row = document.createElement("li");
    row.className = "attach-item is-uploading";
    const icon = document.createElement("span");
    icon.className = "attach-icon";
    icon.innerHTML = '<svg class="i" aria-hidden="true"><use href="#i-file"/></svg>';
    const body = document.createElement("span");
    body.className = "attach-body";
    const name = document.createElement("span");
    name.className = "attach-name";
    name.textContent = file.name;
    const meta = document.createElement("span");
    meta.className = "attach-meta";
    meta.textContent = "上传中…";
    body.append(name, meta);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "attach-remove";
    remove.setAttribute("aria-label", "移除附件");
    remove.textContent = "×";
    remove.disabled = true;
    remove.addEventListener("click", function () { removeRow(row); });
    row.append(icon, body, remove);
    list.append(row);
    list.hidden = false;
    return { row, meta, remove };
  }

  function removeRow(row) {
    const id = row.dataset.id;
    if (id) {
      const hidden = Array.from(form.querySelectorAll('input[name="attachment"]'))
        .find(function (item) { return item.value === id; });
      if (hidden) hidden.remove();
      fetch(uploadUrl + "/" + encodeURIComponent(id), { method: "DELETE", headers: { "X-CSRF": csrf } })
        .catch(function () { /* 没删掉也会在两天后自动清理 */ });
      if (row.dataset.key) seen.delete(row.dataset.key);
      added = Math.max(0, added - 1);
    }
    row.remove();
    if (!list.children.length) list.hidden = true;
    if (!pending) {
      submit.disabled = false;
      setStatus(added ? "已添加 " + added + " 个附件" : "", false);
      syncQuestionRequired();
      refreshPreview();
    }
  }

  async function upload(file) {
    const key = file.name + "\u0000" + file.size;
    if (seen.has(key)) {
      setStatus("已经添加过「" + file.name + "」", false);
      return;
    }
    if (allowed.indexOf(suffixOf(file.name)) < 0) {
      setStatus("不支持「" + file.name + "」这种格式，请先另存为 PDF 或图片", true);
      return;
    }
    if (maxBytes && file.size > maxBytes) {
      setStatus("「" + file.name + "」太大，单个附件不能超过 " + form.dataset.maxSize, true);
      return;
    }
    if (added >= maxFiles) {
      setStatus("一次最多添加 " + maxFiles + " 个附件", true);
      return;
    }
    seen.add(key);
    added += 1;
    pending += 1;
    submit.disabled = true;
    const view = makeRow(file);
    view.row.dataset.key = key;
    try {
      const response = await fetch(uploadUrl + "?name=" + encodeURIComponent(file.name), {
        method: "POST",
        headers: { "X-CSRF": csrf, "Content-Type": "application/octet-stream" },
        body: file
      });
      let data = null;
      try { data = await response.json(); } catch (error) { data = null; }
      if (!response.ok || !data || !data.attachment) {
        throw new Error((data && data.error) || "上传失败（" + response.status + "）");
      }
      const attachment = data.attachment;
      view.row.dataset.id = attachment.id;
      view.row.classList.remove("is-uploading", "is-failed");
      view.row.classList.toggle("is-image", Boolean(attachment.is_image));
      view.meta.textContent = attachment.size_text;
      view.remove.disabled = false;
      const hidden = document.createElement("input");
      hidden.type = "hidden";
      hidden.name = "attachment";
      hidden.value = attachment.id;
      form.append(hidden);
      setStatus("已添加 " + added + " 个附件", false);
      syncQuestionRequired();
    } catch (error) {
      view.row.classList.remove("is-uploading");
      view.row.classList.add("is-failed");
      view.meta.textContent = error.message || "上传失败";
      view.remove.disabled = false;
      seen.delete(key);
      added = Math.max(0, added - 1);
      syncQuestionRequired();
      setStatus(error.message || "附件上传失败", true);
    } finally {
      pending -= 1;
      if (!pending) {
        submit.disabled = false;
        refreshPreview();
      }
    }
  }

  async function addFiles(files) {
    const selected = Array.from(files || []);
    if (!selected.length) return;
    for (const file of selected) {
      await upload(file);
    }
  }

  drop.setAttribute("role", "button");
  drop.setAttribute("tabindex", "0");
  drop.addEventListener("click", function (event) {
    const button = event.target.closest("button");
    if (!button || button.closest("[data-attach-pick]")) input.click();
  });
  drop.addEventListener("keydown", function (event) {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      input.click();
    }
  });
  input.addEventListener("change", function () {
    addFiles(input.files);
    input.value = "";
  });

  // 整个问答页都接收文件拖放：从微信、QQ、资源管理器直接拖进来，不用先点选位置。
  document.addEventListener("dragenter", function (event) {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    dragDepth += 1;
    form.classList.add("is-file-dragover");
  });
  document.addEventListener("dragover", function (event) {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
  });
  document.addEventListener("dragleave", function (event) {
    if (!isFileDrag(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) form.classList.remove("is-file-dragover");
  });
  document.addEventListener("drop", function (event) {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    dragDepth = 0;
    form.classList.remove("is-file-dragover");
    addFiles(event.dataTransfer.files);
  });
  document.addEventListener("dragend", function () {
    dragDepth = 0;
    form.classList.remove("is-file-dragover");
  });

  // 截图后直接 Ctrl+V 也可以添加到问题。
  document.addEventListener("paste", function (event) {
    if (!form.contains(event.target) || !event.clipboardData || !event.clipboardData.files.length) return;
    event.preventDefault();
    addFiles(event.clipboardData.files);
  });

  if (rangeInput) {
    rangeInput.addEventListener("input", function () {
      clearTimeout(previewTimer);
      previewTimer = setTimeout(refreshPreview, 250);
    });
  }

  // 切换回答风格时重新估算：详细讲解的输出 token 明显更多，预览要跟着变
  if (styleSelect) {
    styleSelect.addEventListener("change", function () {
      if (!attachmentIds().length) return;
      clearTimeout(previewTimer);
      previewTimer = setTimeout(refreshPreview, 0);
    });
  }

  // 问答输入框支持 Ctrl+Enter / Cmd+Enter 快捷发送
  if (questionInput) {
    questionInput.addEventListener("input", function () {
      if (!attachmentIds().length) return;
      clearTimeout(previewTimer);
      previewTimer = setTimeout(refreshPreview, 250);
    });
    questionInput.addEventListener("keydown", function (event) {
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        if (pending || (!questionInput.value.trim() && added === 0)) return;
        event.preventDefault();
        if (typeof form.requestSubmit === "function") form.requestSubmit();
        else form.submit();
      }
    });
  }

  // 还在上传时不要提交，否则会少掉刚选的文件。捕获阶段先于公共的提交处理。
  document.addEventListener("submit", function (event) {
    if (event.target !== form || !pending) return;
    event.preventDefault();
    event.stopPropagation();
    setStatus("附件还在上传，稍等一下再提问", true);
  }, true);
})();

// 设置页：页内异步获取可用型号（点击即填入型号框；无 JS 时自动降级为表单提交）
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
        throw new Error("页面已过期，请刷新后重试");
      }
      throw new Error(actionLabel + "失败，服务端返回异常响应，请刷新后重试（HTTP " + resp.status + "）");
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
  // 原始错误放在可展开的 details 里；只展示建议，不自动保存。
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
        suggestion.className = "muted small";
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
      summary.textContent = "原始错误";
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
        summary.textContent = "预设将写入：structured=按预设 · stream=按预设 · max_output=按预设。自定义档案可按需填写接入方式与结构化输出。";
      } else {
        const streamText = opt.dataset.stream === "1" ? "开" : (opt.dataset.stream === "0" ? "关" : "按适配器");
        let text = "预设将写入：structured=" + (opt.dataset.structured || "按预设")
          + " · stream=" + streamText + " · max_output=" + (opt.dataset.maxOutput || "按预设");
        if (opt.dataset.maxTokensParam) text += " · max_tokens_param=" + opt.dataset.maxTokensParam;
        if (opt.dataset.conservative === "1") text += "（保守值，长课会多分段）";
        if (opt.dataset.note) text += "。" + opt.dataset.note;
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
      button.textContent = button.dataset.busy || "获取中…";
    }
    if (status) {
      status.textContent = "正在查询服务端可用型号…";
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
          status.textContent = "服务端没有返回可用型号";
          status.classList.add("is-error");
        }
        return;
      }
      if (status) {
        status.textContent = "共获取到 " + list.length + " 个可用型号，点击即可填入型号框";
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
        item.className = "pill remote-model-item";
        item.textContent = name;
        item.addEventListener("click", function () {
          if (modelInput) {
            modelInput.value = name;
            modelInput.dispatchEvent(new Event("input", { bubbles: true }));
            modelInput.focus();
          }
          if (status) status.textContent = "已填入「" + name + "」，请点「保存」使其生效";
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
        status.textContent = "查询失败：" + (error.message || "网络错误");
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
      button.textContent = button.dataset.busy || "测试中…";
    }
    if (status) {
      status.textContent = "正在发送测试请求…";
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
        status.textContent = data.message || (data.ok ? "连接成功" : "连接失败");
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
      button.textContent = button.dataset.busy || "检测中…";
    }
    if (status) {
      status.textContent = "正在逐项检测模型能力…";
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
          status.textContent = data.message || "配置已改变，本次结果未保存";
          status.classList.remove("is-ok");
          status.classList.add("is-error");
        }
        return;
      }
      if (!resp.ok || !data.ok) throw new Error(data.error || data.message || "检测失败（HTTP " + resp.status + "）");
      if (status) {
        status.classList.remove("is-error");
        status.textContent = data.message || "能力检测完成";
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
            ? "未声明"
            : result.status === "inconclusive"
              ? "结论不明"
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
        status.textContent = "能力检测失败：" + (error.message || "网络错误");
        status.classList.add("is-error");
      }
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = original;
      }
    }
  }, true);

  // 总复习与课程页：AJAX 无刷新勾选「已复习」并实时更新计数（保留无 JS 表单降级）
  function syncReviewProgress(data) {
    const kpText = data.kp_reviewed + "/" + data.kp_total;
    const keyText = data.key_reviewed + "/" + data.key_total;
    document.querySelectorAll("[data-review-ratio]").forEach(function (el) { el.textContent = kpText; });
    document.querySelectorAll("[data-review-kp]").forEach(function (el) { el.textContent = String(data.kp_reviewed); });
    document.querySelectorAll("[data-review-summary]").forEach(function (el) {
      el.textContent = "已复习 " + kpText;
    });
    document.querySelectorAll("[data-review-full]").forEach(function (el) {
      el.textContent = "已复习 " + kpText + "（重点 " + keyText + "）";
    });
    document.querySelectorAll("[data-review-full-kp]").forEach(function (el) {
      el.textContent = "已复习 " + kpText + " 个知识点（重点 " + keyText + "）";
    });
    document.querySelectorAll("[data-review-heading]").forEach(function (el) {
      el.textContent = data.kp_total + " 个 · 已复习 " + data.kp_reviewed;
    });
    document.querySelectorAll("[data-review-stale]").forEach(function (el) {
      const days = el.dataset.days || "7";
      el.textContent = "其中 " + (data.kp_stale || 0) + " 个超过 " + days + " 天未回顾";
    });
  }

  // 考前报告：考点卡片上的勾选同步顶部「已复习 X/N」。报告的进度只统计这份报告的考点，
  // 所以按页面上已渲染的勾选按钮重新数一遍，不用接口返回的全课进度。
  function syncReportProgress() {
    const cards = document.querySelectorAll("[data-report-point]");
    if (!cards.length) return;
    let reviewed = 0;
    let stale = 0;
    cards.forEach(function (card) {
      const pressed = card.querySelector('button.check[aria-pressed="true"]');
      if (!pressed) return;
      reviewed += 1;
      if (card.dataset.stale === "1") stale += 1;
    });
    document.querySelectorAll("[data-report-progress]").forEach(function (el) {
      const total = Number(el.dataset.points || 0);
      const reviewable = Number(el.dataset.reviewable || 0);
      const days = el.dataset.days || "7";
      if (reviewable >= total) {
        el.textContent = "复习进度：已复习 " + reviewed + "/" + total + " 个考点"
          + (stale ? "（" + stale + " 个超过 " + days + " 天未回顾）" : "");
      } else {
        el.textContent = "共 " + total + " 个考点" + (reviewed ? "（已复习 " + reviewed + " 个）" : "");
      }
    });
  }

  // 总复习与考前报告：页内筛选（全部｜重点｜未复习，报告页只有全部｜未复习）与搜索。纯前端过滤已经
  // 渲染好的卡片，不改后端、不重新请求：「重点」= ★★ 及以上（与服务端 ?focus=1 同一个口径），
  // 「未复习」看卡片上的勾选状态；报告里只有能勾选的考点（带 data-report-point）参与筛选，
  // 对不上知识点的旧考点照常显示。命中的知识点在章节/题型/「其余考点」的折叠区里时自动展开，
  // 整块一张都不剩时把这块收起。
  function applyReviewFilter() {
    const nav = document.querySelector("[data-review-filter]");
    if (!nav) return;
    const pressed = nav.querySelector('[data-review-scope][aria-pressed="true"]');
    const scope = pressed ? pressed.dataset.reviewScope : "all";
    const search = document.querySelector("[data-review-search]");
    const query = search ? search.value.trim().toLowerCase() : "";
    const active = scope !== "all" || Boolean(query);
    let shown = 0;
    document.querySelectorAll(".review-entry, .report-point[data-report-point]").forEach(function (card) {
      const pressedCheck = card.querySelector('button.check[aria-pressed="true"]');
      const reviewed = Boolean(pressedCheck) || card.classList.contains("is-reviewed");
      let visible = true;
      if (scope === "focus") visible = Number(card.dataset.kpPriority || 0) >= 2;
      else if (scope === "unreviewed") visible = !reviewed;
      if (visible && query) visible = card.textContent.toLowerCase().indexOf(query) >= 0;
      card.hidden = !visible;
      if (visible) shown += 1;
    });
    document.querySelectorAll("main .block").forEach(function (block) {
      const cards = block.querySelectorAll(".review-entry, .report-point[data-report-point]");
      if (!cards.length) return;  // 没有卡片的块（未生成提示、管理区、题型与分值表）不参与筛选
      // 报告里对不上知识点的旧考点不参与筛选、会一直显示：只要这一块还有一张卡片看得见，整块就不能藏
      block.hidden = !block.querySelector(".review-entry:not([hidden]), .report-point:not([hidden])");
    });
    // 折叠区（本题型其余知识点、本章其余一般知识点、报告里「本题型其余 N 个考点」）：命中的卡片被筛掉时
    // 连折叠块一起收起，不留一个点开是空的框；「不考的知识点」这类只列名称、没有卡片的折叠块不参与筛选。
    document.querySelectorAll("details.rest-points").forEach(function (box) {
      if (!box.querySelector(".review-entry, .report-point[data-report-point]")) return;
      const hasMatch = Boolean(box.querySelector(".review-entry:not([hidden]), .report-point:not([hidden])"));
      box.hidden = !hasMatch;
      if (!hasMatch) return;
      if (!active) {
        if (box.dataset.filterOpened) {
          box.open = false;
          delete box.dataset.filterOpened;  // 清空筛选后收回自动展开的原样
        }
        return;
      }
      if (box.open) return;
      box.open = true;
      box.dataset.filterOpened = "1";
    });
    const empty = document.querySelector("[data-review-empty]");
    // 页面本来就没有卡片时，服务端已经给出「没有标为重点的知识点」之类的提示，这里不再叠一条；
    // 报告页里还有对不上知识点的旧考点，它们不参与筛选、会一直显示，所以按页面上所有还看得见的
    // .report-point 判空：一个都不剩时才提示「都已经复习完了」。
    const anyVisible = Boolean(document.querySelector(".report-point:not([hidden])"));
    if (empty) {
      empty.hidden = !active || shown > 0 || anyVisible || !document.querySelector(".review-entry, .report-point");
    }
  }

  (function setupReviewFilter() {
    const nav = document.querySelector("[data-review-filter]");
    if (!nav) return;
    nav.addEventListener("click", function (event) {
      const button = event.target.closest("[data-review-scope]");
      if (!button) return;
      event.preventDefault();
      // 从 ?focus=1 打开的页面里服务端只渲染了 ★★ 及以上：点「全部」或「未复习」得回到
      // 不带 focus 的完整页面，否则筛出来的「全部」其实还是裁剪后的内容
      if (nav.dataset.serverFocus === "1" && nav.dataset.fullUrl && button.dataset.reviewScope !== "focus") {
        window.location.href = nav.dataset.fullUrl;
        return;
      }
      nav.querySelectorAll("[data-review-scope]").forEach(function (item) {
        item.setAttribute("aria-pressed", item === button ? "true" : "false");
      });
      applyReviewFilter();
    });
    const search = document.querySelector("[data-review-search]");
    if (search) search.addEventListener("input", applyReviewFilter);
    applyReviewFilter();  // 带 ?focus=1 打开时页面直接落在「重点」
  })();

  document.addEventListener("submit", async function (event) {
    const form = event.target.closest("form.review-toggle");
    if (!form) return;
    event.preventDefault();
    event.stopPropagation();
    const button = form.querySelector("button.check");
    const reviewedInput = form.querySelector('input[name="reviewed"]');
    if (!button || !reviewedInput) return;
    button.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const resp = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body: body.toString(),
      });
      if (!resp.ok) throw new Error(String(resp.status));
      const data = await resp.json();
      if (!data || !data.ok) throw new Error("更新失败");
      const on = Boolean(data.reviewed);
      reviewedInput.value = on ? "0" : "1";
      button.setAttribute("aria-pressed", on ? "true" : "false");
      button.title = on ? "已复习，点击取消" : "标记为已复习";
      button.setAttribute("aria-label", on ? "取消已复习" : "标记为已复习");
      const container = form.closest(".kp-row, .review-entry, .report-point");
      if (container) container.classList.toggle("is-reviewed", on);
      // 同一个知识点可能出现在多个卡片里（如按题型复习的多个分组），把所有卡片的复习状态同步掉
      document.querySelectorAll('[data-kp-key="' + data.key + '"]').forEach(function (card) {
        card.classList.toggle("is-reviewed", on);
        // 考前报告的卡片记着「是不是超过 N 天没回顾」：刚勾过的当前不算过期
        if (card.hasAttribute("data-report-point")) card.dataset.stale = "0";
        const input = card.querySelector('input[name="reviewed"]');
        if (input) input.value = on ? "0" : "1";
        const check = card.querySelector("button.check");
        if (check) {
          check.setAttribute("aria-pressed", on ? "true" : "false");
          check.title = on ? "已复习，点击取消" : "标记为已复习";
          check.setAttribute("aria-label", on ? "取消已复习" : "标记为已复习");
        }
      });
      syncReviewProgress(data);
      syncReportProgress();
      applyReviewFilter();  // 正在看「未复习」时，刚勾掉的卡片随即从页面上消失
    } catch (error) {
      // 网络或脚本异常时退回原生表单提交，保证用户操作不丢
      form.submit();
    } finally {
      button.disabled = false;
    }
  }, true);

  // 总复习与考前报告：自测模式。开启后遮住要点、例题解答和资料答案，点「想一想再看」逐条揭开。
  // 状态按课程存在 localStorage（读写都在 try/catch 里）；无脚本或存储不可用时页面照常显示全部内容。
  // 单条揭开后上方给「再遮住」，自测开关旁的「全部遮住」可一次重新盖上全页（含被筛选隐藏的卡片）。
  function recallKey(courseId) {
    return "lec.recall." + courseId;
  }

  // 去掉紧挨在正文前的遮罩 / 再遮住按钮（两种控件都插在 [data-recall] 的正上方）
  function removeRecallControl(el) {
    const control = el.previousElementSibling;
    if (control && (control.classList.contains("recall-cover") || control.classList.contains("recall-rehide"))) {
      control.remove();
    }
  }

  // 「全部遮住」只在「自测开启 + 至少揭开过 1 条」时浮现；两个条件不满足时保持 hidden
  function syncRecallReset(toggle) {
    const reset = document.querySelector("[data-recall-reset]");
    if (!reset) return;
    reset.hidden = !(toggle && toggle.checked && document.querySelector(".recall-rehide"));
  }

  function restoreRecall(el) {
    el.classList.remove("is-recall-hidden");
    if (el.tagName === "DETAILS" && el.dataset.recallWasOpen !== undefined) {
      el.open = el.dataset.recallWasOpen === "1";
      delete el.dataset.recallWasOpen;
    }
    removeRecallControl(el);
    delete el.dataset.recallReady;
  }

  // 单条揭开后的「再遮住」：插在正文上方，点一下立刻盖回去
  function addRecallRehide(el, toggle) {
    removeRecallControl(el);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "recall-rehide no-print";
    button.textContent = "再遮住";
    button.addEventListener("click", function () {
      coverRecall(el, toggle);
      syncRecallReset(toggle);
    });
    el.parentNode.insertBefore(button, el);
  }

  function coverRecall(el, toggle) {
    if (el.dataset.recallReady === "covered") return;
    removeRecallControl(el);  // 已揭开的那条也可以重新盖上
    if (el.tagName === "DETAILS" && el.dataset.recallWasOpen === undefined) {
      el.dataset.recallWasOpen = el.open ? "1" : "0";
    }
    el.dataset.recallReady = "covered";
    if (el.tagName === "DETAILS") el.open = false;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "recall-cover";
    button.textContent = el.dataset.recallLabel || "想一想再看";
    button.addEventListener("click", function () {
      button.remove();
      el.classList.remove("is-recall-hidden");
      if (el.tagName === "DETAILS") el.open = true;
      el.dataset.recallReady = "revealed";
      addRecallRehide(el, toggle);
      syncRecallReset(toggle);
    });
    el.parentNode.insertBefore(button, el);
    el.classList.add("is-recall-hidden");
  }

  function applyRecall(toggle) {
    document.querySelectorAll("[data-recall]").forEach(function (el) {
      if (toggle.checked) coverRecall(el, toggle);
      else if (el.dataset.recallReady) restoreRecall(el);
    });
    syncRecallReset(toggle);
  }

  function setupRecall() {
    const toggle = document.querySelector("[data-recall-toggle]");
    if (!toggle) {
      document.documentElement.classList.remove("recall-pending");
      return;
    }
    const courseId = toggle.dataset.courseId || "";
    let enabled = false;
    try {
      enabled = window.localStorage.getItem(recallKey(courseId)) === "on";
    } catch (error) {}
    toggle.checked = enabled;
    applyRecall(toggle);
    document.documentElement.classList.remove("recall-pending");  // 先藏好再取消临时遮挡，避免闪出答案
    const reset = document.querySelector("[data-recall-reset]");
    if (reset) {
      // 全页重置：连当前被筛选 / 搜索隐藏起来的卡片一起盖上，清掉筛选后不会半遮半开
      reset.addEventListener("click", function () {
        if (!toggle.checked) return;
        document.querySelectorAll("[data-recall]").forEach(function (el) {
          coverRecall(el, toggle);
        });
        syncRecallReset(toggle);
      });
    }
    toggle.addEventListener("change", function () {
      applyRecall(toggle);
      try {
        if (toggle.checked) window.localStorage.setItem(recallKey(courseId), "on");
        else window.localStorage.removeItem(recallKey(courseId));
      } catch (error) {}
    });
  }

  // 设置页：添加本机 Harness 档案时随工具切换自动更新默认型号（用户手动改过则保留）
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

  // 从总复习 / 考前报告卡片上的「提问」跳过来时，提问框带 autofocus 且预填了「关于「××」：」——
  // Chromium / WebView2 会把光标放在最开头，直接打字就插到预填内容前面，这里把光标移到文字末尾。
  function setupQuestionPrefill() {
    const box = document.querySelector('textarea[name="question"][autofocus]');
    if (!box || !box.value) return;
    box.setSelectionRange(box.value.length, box.value.length);
  }

  function onReady() {
    setupRecall();
    setupQuestionPrefill();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", onReady);
  else onReady();
})();
