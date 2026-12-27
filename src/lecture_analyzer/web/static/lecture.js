// 一节课：换着看笔记和老师的话、小标题跟着正文走、网址里的锚点、「管理这一讲」、正在整理时更新页顶那一条。播放在 reader.js。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));
  const page = $(".lesson");
  const main = $("#main");
  const manage = $("#manage");

  // ---------- 笔记｜老师的话：各自记着滚到哪，换回来还在原处 ----------
  const scrolled = {};

  function show(view) {
    const old = page.dataset.view;
    if (view === old || !$('[data-for="' + view + '"]', page)) return;
    scrolled[old] = main.scrollTop;
    page.dataset.view = view;
    $$(".two [data-view-to]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.viewTo === view ? "true" : "false");
    });
    main.scrollTop = scrolled[view] || 0;
    document.dispatchEvent(new CustomEvent("lec:shown", { detail: view }));
    // 记在地址里，刷新、返回还是这一样
    history.replaceState(history.state, "", location.pathname + location.search + (view === page.dataset.first ? "" : "#" + view));
  }

  // 先换过去，reader.js 再滚到那一句（看不见的时候滚不了），所以用捕获阶段
  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-view-to]");
    if (button) show(button.dataset.viewTo);
    if (event.target.closest('#manage [data-dialog="export"]')) manage.close();
    if (event.target.closest('#flap-more [data-dialog="manage"]')) $("#flap-more").close();
  }, true);
  document.addEventListener("lec:view", function (event) { show(event.detail); });

  // ---------- 打印：小窗在 ui.js，这里管哪些考点印、哪些不印；折着的解答和老师的话印的时候打开 ----------
  const notes = $(".notes");
  let unfolded = [];
  window.lec.printing(notes, function (picked) {
    if (picked) show("notes");
    const parts = $$(".part", notes);
    const chosen = parts.filter(function (part) {
      const here = !picked || !picked.part || part.id === picked.part || part.parentElement.id === picked.part;
      return here && (!picked || picked.which === "all" || Boolean(part.dataset.kp && $(".said .hl", part)));
    });
    parts.forEach(function (part) { part.classList.toggle("not-printed", !chosen.includes(part)); });
    $$("details.fold:not([open])", notes).forEach(function (fold) { fold.open = true; unfolded.push(fold); });
    return chosen.length;
  }, (picked) => picked.which === "all" && !picked.part && picked.said, function () {
    $$(".not-printed", notes).forEach(function (part) { part.classList.remove("not-printed"); });
    unfolded.forEach(function (fold) { fold.open = false; });
    unfolded = [];
  });

  // ---------- 小标题：标出正在看的那一节；窄窗口里先收着 ----------
  const links = $$("#toc a");
  const spy = new IntersectionObserver(function (entries) {
    entries.forEach(function (entry) {
      if (!entry.isIntersecting) return;
      links.forEach(function (link) {
        const at = link.hash === "#" + entry.target.id;
        link.toggleAttribute("aria-current", at);
        if (at) {
          link.setAttribute("aria-current", "true");
          const list = link.closest("ol");  // 小标题很多时，亮着的那一个也要看得见
          if (list.scrollHeight > list.clientHeight) list.scrollTop = link.offsetTop - list.offsetTop - list.clientHeight / 2;
        }
      });
    });
  }, { root: main, rootMargin: "-10px 0px -75% 0px" });
  $$(".part[id], #examples").forEach(function (part) { spy.observe(part); });

  const toc = $("[data-toc]");
  if (toc) {
    let wide = null;
    new ResizeObserver(function () {
      const now = getComputedStyle(page).gridTemplateColumns.split(" ").length > 1;
      if (now !== wide) toc.open = wide = now;
    }).observe(page);
    toc.addEventListener("click", function (event) { if (event.target.closest("a") && !wide) toc.open = false; });
  }

  // ---------- 锚点 ----------
  const MOVED = { signals: ".quote", knowledge: ".part[data-kp]", memory: ".rel" };  // 旧网址里的位置 → 现在在哪

  function openHash() {
    const name = decodeURIComponent(location.hash.slice(1));
    if (!name) return;
    if (name === "said" || name === "transcript" || name === "notes") { show(name === "notes" ? "notes" : "said"); return; }
    const target = document.getElementById(name);
    if (target && target.closest("#manage")) {
      if (!manage.open) manage.showModal();
      if (target.matches("details")) target.open = true;
      if (target !== manage) target.scrollIntoView({ block: "nearest" });
      return;
    }
    const at = target || (MOVED[name] && $(MOVED[name], main));
    if (!at) return;
    if (at.closest('[data-for="notes"]')) show("notes");
    for (let box = at.closest("details:not([open])"); box; box = box.parentElement.closest("details:not([open])")) box.open = true;
    at.scrollIntoView({ block: "start" });
  }

  // 关掉以后去掉网址里的锚点，刷新时不会又弹出来
  manage.addEventListener("close", function () {
    const target = location.hash && document.getElementById(location.hash.slice(1));
    if (target && target.closest("#manage")) history.replaceState(history.state, "", location.pathname + location.search);
  });
  window.addEventListener("hashchange", openHash);
  openHash();

  // ---------- 正在整理：跟着进度更新页顶那一条，做完了说一声，不打断正在看的 ----------
  const notice = $("#notice");
  let seen = "";
  document.addEventListener("lec:jobs", async function (event) {
    if (notice.dataset.state !== "running" && notice.dataset.state !== "queued") return;
    const now = JSON.stringify(event.detail.jobs.map(function (job) { return [job.id, job.state, job.progress]; }));
    if (now === seen) return;
    seen = now;
    const response = await fetch(location.pathname, { cache: "no-store" });
    if (!response.ok) return;
    const fresh = $("#notice", new DOMParser().parseFromString(await response.text(), "text/html"));
    if (!fresh) return;
    const state = fresh.dataset.state;
    if (state === "running" || state === "queued" || state === "stopped") {
      notice.innerHTML = fresh.innerHTML;
    } else {
      const box = document.createElement("div");
      box.className = "strip-note";
      box.innerHTML = '<div><b>这一讲整理好了</b><p>现在看到的还是整理前的内容。</p></div><button type="button" class="btn line">看新的</button>';
      $("button", box).addEventListener("click", function () { location.reload(); });
      notice.replaceChildren(box);
    }
    notice.dataset.state = state;
  });
})();
