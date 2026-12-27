// 让 AI 整理一份：交给谁的面板、等待和核对时自动换成新的样子、CodexHost 的会话状态。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));
  const page = $("[data-ai-page]");
  if (!page) return;
  // 没交成时这一页是提交的结果，地址换回来：刷新、自动更新都不会再交一次
  if (!/\/review$|^\/handoffs\/(results\/)?\d+(\/check)?$/.test(location.pathname)) history.replaceState(null, "", page.dataset.aiPage);

  async function get(url) {
    const response = await fetch(url);
    const data = await response.json();
    if (!response.ok) throw data;
    return data;
  }

  // ---------- 交给谁 ----------
  function options(select, items, chosen) {
    select.replaceChildren();
    items.forEach(function (item) { select.add(new Option(item.label, item.id, false, item.id === chosen)); });
  }

  function bind(form) {
    const runner = form.elements.runner;
    const label = $("[data-go-label]", form);
    const blank = { id: "", label: "默认" };
    let loaded = false;
    let current = null;
    const picked = () => $("input[name=harness]:checked", form);
    const note = function (text) { const box = $("[data-codexhost-note]", form); box.textContent = text || ""; box.hidden = !text; };

    function thinking() {
      const model = current && current.models.find((item) => item.id === form.elements.ch_model.value);
      const allowed = model && model.thinking.length ? model.thinking : null;
      options(form.elements.ch_effort, [blank].concat(current ? current.thinking.filter((item) => !allowed || allowed.includes(item.id)) : []));
    }
    async function inspect() {
      const wanted = form.elements.ch_harness.value;
      current = null;
      options(form.elements.ch_model, [blank]);
      thinking();
      if (!wanted) return;
      note("正在查询可用的型号…");
      try {
        const data = await get("/api/codexhost/harnesses/" + encodeURIComponent(wanted));
        if (form.elements.ch_harness.value !== wanted) return;
        current = data;
        options(form.elements.ch_model, [blank].concat(data.models));
        thinking();
        note(data.ready ? "" : data.message);
      } catch (error) { note(error.error || "没有查到型号，用默认的也可以"); }
    }
    async function load() {
      if (loaded) return;
      loaded = true;
      note("正在联系 CodexHost…");
      try {
        const data = await get("/api/codexhost/harnesses");
        options(form.elements.ch_harness, data.harnesses, form.elements.ch_harness.dataset.was);
        $("[data-codexhost-pick]", form).hidden = false;  // 查到了才有得选，没查到时不留一个空的下拉框
        inspect();
      } catch (error) {
        loaded = false;
        note(error.need_path ? "" : error.error || "连不上 CodexHost，先把它打开");  // 要填路径时，下面那一栏已经写了找不到
        if (error.need_path) $("[data-codexhost-path]", form).hidden = false;
      }
    }
    function show() {
      const chosen = picked();
      if (!chosen) return;
      const remote = chosen.value === "codexhost";
      runner.value = remote ? "codexhost" : "native";
      $$("[data-for]", form).forEach(function (box) { box.hidden = (box.dataset.for === "codexhost") !== remote; });
      form.elements.model.placeholder = "默认" + (chosen.dataset.model ? "（" + chosen.dataset.model + "）" : "");
      label.textContent = form.dataset.recheck === chosen.value ? "重新检查"
        : remote ? form.dataset.verbCodexhost : form.dataset.verb.replace("{}", chosen.dataset.label);
      const dialog = form.closest("dialog");
      if (remote && (!dialog || dialog.open)) load();
    }
    $$("input[name=harness]", form).forEach(function (radio) { radio.addEventListener("change", show); });
    form.elements.ch_harness.addEventListener("change", inspect);
    form.elements.ch_model.addEventListener("change", thinking);
    show();
    return show;
  }
  const shows = $$("[data-who]").map(bind);
  $$("dialog[data-open-now]").forEach(function (dialog) { dialog.showModal(); });
  shows.forEach(function (show) { show(); });
  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-copy]");
    if (button) navigator.clipboard.writeText(button.dataset.copy).then(
      function () { window.lec.toast("已复制"); }, function () { window.lec.toast("没有复制上，手动选中再复制"); });
  });

  // ---------- 等待和核对：几秒问一次，到了下一步就换成新的样子 ----------
  const id = page.dataset.handoff;
  if (!id) return;
  const next = function () { location.replace("/handoffs/" + id + "/check"); };
  const busy = () => Boolean($("dialog[open]"));  // 正在弹框里选，先不换

  const box = $("[data-checking]");
  if (box) {
    const paint = function (event) {
      const job = event.detail.jobs.find((item) => String(item.id) === box.dataset.checking);
      if (!job) return;
      if (!job.active) { next(); return; }
      const count = /(\d+)\s*\/\s*(\d+)/.exec(job.progress || "");
      $("[data-check-text]", box).textContent = count ? "正在核对，对过 " + count[1] + " 条，共 " + count[2] + " 条"
        : job.state === "queued" ? "排队等着核对" : /考试提示/.test(job.progress) ? "内容对完了，正在看老师说会考的有没有漏" : "正在核对这份资料";
      const done = count ? 100 * count[1] / count[2] : /考试提示/.test(job.progress) ? 100 : 0;
      $(".meter > i", box).style.width = done + "%";
      $(".meter", box).setAttribute("aria-valuenow", String(Math.round(done)));
    };
    document.addEventListener("lec:jobs", paint);
    get("/api/jobs").then(function (data) { paint({ detail: data }); }, function () {});
    return;
  }
  const says = $("[data-handoff-says]");
  const web = $("[data-handoff-web]");
  async function ask() {
    try {
      const data = await get("/api/handoffs/" + id + "/status");
      if (data.step !== page.dataset.step && !busy()) { next(); return; }
      if (says) says.textContent = data.message + (data.questions.length ? " 它问：" + data.questions.join("；") : "");
      if (web && data.web) {  // 这台电脑打不开会话链接
        web.href = data.web;
        web.hidden = false;
      }
    } catch (error) {
      if (says) says.textContent = error.error || "看不到那边做到哪了";
    }
    setTimeout(ask, "codexhost" in page.dataset ? 10000 : 5000);
  }
  ask();
})();
