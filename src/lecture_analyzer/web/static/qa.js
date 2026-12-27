// 问问题：复制答案、只看哪些题、再问一次、加文件（拖放、粘贴、选文件）、先看会带哪些内容、等答案。
(function () {
  "use strict";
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
  // 上标与文字出处的 cite-group），再取文本——「显示出处」打开时复制也不会把出处带出去。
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

  // 一次问很多题的，只看其中一种（全部 / 课里有 / AI 推断 / 没找到 / 没答成）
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
      item.setAttribute("aria-pressed", item === btn ? "true" : "false");
    });
    turn.querySelectorAll(".qa-item-card[data-qa-basis]").forEach(function (card) {
      card.hidden = wanted !== "all" && card.dataset.qaBasis !== wanted;
    });
  });

  // 「再问一次」里的讲次复选框按需挂载，避免 100 题时在 DOM 里复制数千个隐藏节点
  document.addEventListener("toggle", function (event) {
    const details = event.target;
    if (!details || !details.classList || !details.classList.contains("qa-reask") || !details.open) return;
    const slot = details.querySelector("[data-qa-hint-slot]");
    if (!slot || slot.childElementCount > 0) return;
    const turn = details.closest(".qa-turn");
    const tpl = turn ? turn.querySelector("template[data-qa-hint-tpl]") : null;
    if (tpl && tpl.content) slot.appendChild(tpl.content.cloneNode(true));
  }, true);

  // ---------- 打印：小窗在 ui.js，这里管印哪一问；题目原文全部展开，印完恢复 ----------
  // 一次问很多题、正在只看其中几种时，直接按 Ctrl+P 印的是屏幕上的；从小窗里印，选「全部」就连藏着的一起印
  const sheet = document.querySelector("[data-print-form]") && document.querySelector("main .wrap");
  let undo = [];
  if (sheet) {
    window.lec.printing(sheet, function (picked) {
      const all = (selector) => Array.from(sheet.querySelectorAll(selector));
      const turns = all(".qa-turn");
      const chosen = turns.filter((turn) => !picked || (picked.part ? turn.id === picked.part : Boolean(turn.id)));
      turns.forEach(function (turn) { turn.classList.toggle("not-printed", !chosen.includes(turn)); });
      all("details.qa-item-question:not([open])").forEach(function (item) { item.open = true; undo.push(function () { item.open = false; }); });
      if (picked && picked.which === "all") {
        all(".qa-item-card[hidden]").forEach(function (card) { card.hidden = false; undo.push(function () { card.hidden = true; }); });
      }
      return chosen.length;
    }, (picked) => picked.which === "all", function () {
      sheet.querySelectorAll(".not-printed").forEach(function (turn) { turn.classList.remove("not-printed"); });
      undo.forEach(function (back) { back(); });
      undo = [];
    });
  }

  // 从复习页、考前报告的「提问」跳过来时，提问框带 autofocus 且预填了「关于「××」：」——
  // Chromium / WebView2 会把光标放在最开头，直接打字就插到预填内容前面，这里把光标移到文字末尾。
  function setupQuestionPrefill() {
    const box = document.querySelector('textarea[name="question"][autofocus]');
    if (!box || !box.value) return;
    box.setSelectionRange(box.value.length, box.value.length);
  }
  setupQuestionPrefill();

  // ---------- 等答案：跟着顶栏的轮询走，答好了就刷新；提问框里有没交的字、加了文件时只告诉一声 ----------
  document.addEventListener("lec:jobs", function (event) {
    document.querySelectorAll("[data-qa-job]").forEach(function (turn) {
      const job = event.detail.jobs.find(function (item) { return String(item.id) === turn.dataset.qaJob; });
      if (job && job.active) {
        turn.querySelector("[data-job-state]").textContent = job.state === "queued" ? "排着队，马上就答" : "正在答";
        turn.querySelector("[data-job-progress]").textContent = job.progress || "";
        return;
      }
      delete turn.dataset.qaJob;
      const ask = document.querySelector("[data-qa-ask]");
      const typed = ask && (ask.querySelector('textarea[name="question"]').value.trim() || ask.querySelector('[name="attachment"], .attach-item'));
      if (!typed) { location.reload(); return; }
      turn.querySelector("[data-job-state]").textContent = job ? job.state_label : "已经结束";
      const slot = turn.querySelector("[data-job-progress]");
      slot.textContent = "你还有没交的问题，这一页先不动。";
      const link = document.createElement("a");
      link.href = location.pathname + location.search;
      link.textContent = "刷新看结果";
      slot.append(link);
    });
  });

  // ---------- 提问框和附件：先上传到本机书架，提问时只提交附件编号 ----------
  const form = document.querySelector("[data-qa-ask]");
  if (!form) return;
  const input = form.querySelector("[data-attach-input]");
  const list = form.querySelector("[data-attach-list]");
  const status = form.querySelector("[data-attach-status]");
  const tip = form.querySelector("[data-attach-tip]");  // 「先遮住姓名和学号」：要加文件了才说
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
  let looking = false;
  const seen = new Set();

  function attachmentIds() {
    return Array.from(form.querySelectorAll('input[name="attachment"]')).map(function (el) { return el.value; });
  }

  function syncQuestionRequired() {
    const qInput = form.querySelector('textarea[name="question"]');
    if (qInput) qInput.required = added === 0;
    if (added) tip.hidden = false;
  }

  // 要花多少：写得出金额才写。找内容用订阅额度、回答按用量付费时，金额只算付费的那一步，要写明
  function costText(p) {
    const harness = p.answer_is_harness || p.retrieve_is_harness;
    if (p.cost_low_usd != null && p.cost_high_usd != null) {
      const amount = "大约 $" + Number(p.cost_low_usd).toFixed(2) + " 到 $" + Number(p.cost_high_usd).toFixed(2);
      return p.cost_scope === "api_only" ? "，按用量付费的那一步" + amount + "，另一步用订阅额度" : "，" + amount;
    }
    if (p.cost_scope === "unpriced") return harness ? "，一步用订阅额度，一步按用量付费，没填单价算不出多少钱" : "，没填单价算不出多少钱";
    return harness ? "，用订阅额度，不另外收费" : "，没填单价算不出多少钱";
  }

  // 平时只说认出几题、怎么答、要花多少；点了「先看会带哪些内容」（looking）再写分几次、用哪个 AI
  function formatPreview(p) {
    if (p.mode === "multi") {
      const unit = p.topic_outline ? "条" : "题";
      const kinds = [];
      if (!p.topic_outline && p.choice_count) kinds.push(p.choice_count + " 道选择题");
      if (!p.topic_outline && p.free_count) kinds.push(p.free_count + " 道问答题");
      let text = "认出 " + p.question_count + " " + unit + (kinds.length ? "（" + kinds.join("、") + "）" : "") +
        (p.selected_count < p.question_count ? "，这次答 " + p.selected_count + " " + unit : "") +
        (p.topic_outline ? "，会一条一条整理" : "，会一题一题答") + costText(p);
      if (looking) {
        const by = function (name) { return name ? "（" + name + "）" : ""; };
        text += "。分 " + p.retrieve_calls + " 次找内容" + by(p.retrieve_model) + "，" + p.answer_calls + " 次回答" + by(p.answer_model);
        if (p.answer_is_harness && p.answer_concurrency) text += "，同时最多答 " + p.answer_concurrency + " 批";
      }
      if (p.truncated) text += "。文件太长，只看前面一部分";
      if (p.range_error) text += "。" + p.range_error;
      return text + "。";
    }
    if (p.mode === "scanned") {
      if (!p.ocr_available) return "有 " + p.scanned_pages + " 页是图片，会当成一个问题看图回答。没选能认图片的 AI，不能一题一题答。";
      return "有 " + p.scanned_pages + " 页是图片，会当成一个问题看图回答。里面有很多题的话，勾上下面这一项，会先认出题目再一题一题答" +
        (p.ocr_model && looking ? "（由 " + p.ocr_model + " 认，多 " + p.ocr_calls + " 次）" : "") +
        (p.truncated ? "，一次最多认前 " + p.ocr_pages + " 页" : "") + "。";
    }
    return p.truncated ? "文件太长，只看前面一部分。" : "";
  }

  function resetRangeField() {
    // 不是逐题模式时清空并禁用题号范围，避免残留的 question_range 跟着提交
    if (rangeWrap) rangeWrap.hidden = true;
    if (rangeLabel) rangeLabel.textContent = "只答其中几题，不填就全答";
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
      if (looking) showLook("");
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
          ? "只答其中几条，不填就全答" : "只答其中几题，不填就全答";
      } else {
        resetRangeField();
      }
      const showOcr = p.mode === "scanned" && Boolean(p.ocr_available);
      if (ocrWrap) ocrWrap.hidden = !showOcr;
      if (ocrBox && !showOcr) ocrBox.checked = false; // 默认不勾选，仅由用户主动勾选启用
      if (ocrLabel && showOcr) {
        ocrLabel.textContent = "先认出这 " + p.ocr_pages + " 页里的题，再一题一题答";
      }
      previewBox.hidden = !text && p.mode !== "multi" && !showOcr;
      if (looking) showLook(text || (ids.length + " 个文件会一起带上，当成一个问题回答。"));
    } catch (error) {
      // 预览失败（含 403/500 等非 JSON 响应）不影响正常提问，但要把上一次的预览清掉
      hidePreview();
    }
  }

  // 「先看会带哪些内容」：点过以后一直开着，换范围、加文件都跟着变
  const scopeSelect = form.querySelector('select[name="lecture"]');

  function showLook(text) {
    const scope = scopeSelect.value ? scopeSelect.selectedOptions[0].textContent.trim() : "整门课";
    const before = form.querySelector('input[name="thread"]') ? "，再加上最近几问（忘掉的不带）" : "";
    previewText.textContent = (text || "") + "会先在「" + scope +
      "」的笔记、课件和老师的话里找有关的几段，连同你的问题" + before + "一起发给 AI。";
    previewBox.hidden = false;
  }

  form.querySelector("[data-qa-look]").addEventListener("click", function () {
    looking = true;
    refreshPreview();
  });
  scopeSelect.addEventListener("change", function () { if (looking) refreshPreview(); });

  // 「更多选项」里选过的写在外面，不用打开也看得到
  function syncChosen() {
    const picked = [];
    if (styleSelect.value !== "default") picked.push(styleSelect.selectedOptions[0].textContent.trim());
    if (form.elements.tutor.checked) picked.push("先引导我想");
    if (form.elements.course_only.checked) picked.push("只用课上的内容");
    if (scopeSelect.value) picked.unshift("只看" + scopeSelect.selectedOptions[0].textContent.trim().split("「")[0]);
    form.querySelector("[data-qa-chosen]").textContent = picked.join("，");
  }
  form.addEventListener("change", syncChosen);
  syncChosen();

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
    const dot = suffixOf(file.name).slice(1, 5).toUpperCase();
    icon.textContent = dot || "文件";
    icon.setAttribute("aria-hidden", "true");
    const body = document.createElement("span");
    body.className = "attach-body";
    const name = document.createElement("span");
    name.className = "attach-name";
    name.textContent = file.name;
    const meta = document.createElement("span");
    meta.className = "attach-meta";
    meta.textContent = "正在加…";
    body.append(name, meta);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "attach-remove";
    remove.setAttribute("aria-label", "去掉这个文件");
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
      setStatus(added ? "加了 " + added + " 个文件" : "", false);
      syncQuestionRequired();
      refreshPreview();
    }
  }

  async function upload(file) {
    const key = file.name + "\u0000" + file.size;
    if (seen.has(key)) {
      setStatus("「" + file.name + "」已经加过了", false);
      return;
    }
    if (allowed.indexOf(suffixOf(file.name)) < 0) {
      setStatus("「" + file.name + "」这种格式打不开，先另存成 PDF 或图片", true);
      return;
    }
    if (maxBytes && file.size > maxBytes) {
      setStatus("「" + file.name + "」太大，每个不能超过 " + form.dataset.maxSize, true);
      return;
    }
    if (added >= maxFiles) {
      setStatus("一次最多加 " + maxFiles + " 个文件", true);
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
        throw new Error((data && data.error) || "没加上（" + response.status + "）");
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
      setStatus("加了 " + added + " 个文件", false);
      syncQuestionRequired();
    } catch (error) {
      view.row.classList.remove("is-uploading");
      view.row.classList.add("is-failed");
      view.meta.textContent = error.message || "没加上";
      view.remove.disabled = false;
      seen.delete(key);
      added = Math.max(0, added - 1);
      syncQuestionRequired();
      setStatus(error.message || "文件没加上", true);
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

  form.querySelector("[data-attach-pick]").addEventListener("click", function () { tip.hidden = false; input.click(); });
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
    setStatus("文件还在加，稍等一下再问", true);
  }, true);
})();
