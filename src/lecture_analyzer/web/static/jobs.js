// 处理记录（/jobs）和单独一条（/jobs/编号）：筛选；跟着右上角的轮询更新做到哪了，做完就刷新或跳到结果。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));
  const FINISHED = ["done", "failed", "cancelled", "paused"];
  const WORDS = { queued: "排着队", running: "正在做" };  // 和 jobs_page._STATES 一样

  // ---------- 看哪些：选的那一种写进地址，刷新后还在 ----------
  const filter = $("[data-log-filter]");

  function show(kind) {
    const button = $$("[data-log]", filter).find(function (item) { return item.dataset.log === kind; });
    if (!button) return show("");
    $$("[data-log]", filter).forEach(function (item) { item.setAttribute("aria-pressed", String(item === button)); });
    $$("[data-log-part]").forEach(function (part) {
      const rows = $$("[data-log-row]", part);
      rows.forEach(function (row) { row.hidden = Boolean(kind) && row.dataset.logRow !== kind; });
      part.hidden = rows.every(function (row) { return row.hidden; });
    });
  }

  function setAddress(change) {
    const url = new URL(location.href);
    change(url);
    history.replaceState(history.state, "", url);
  }

  if (filter) {
    filter.addEventListener("click", function (event) {
      const button = event.target.closest("[data-log]");
      if (!button) return;
      show(button.dataset.log);
      setAddress(function (url) {
        url.hash = "";
        if (button.dataset.log) url.searchParams.set("show", button.dataset.log);
        else url.searchParams.delete("show");
      });
    });
    show(new URL(location.href).searchParams.get("show") || "");
    // 从别处点进来指着某一条时，筛选不能把它藏起来
    window.addEventListener("hashchange", function () {
      const target = document.getElementById(location.hash.slice(1));
      if (target && target.closest("[hidden]")) { show(""); target.scrollIntoView(); }
    });
  }

  // ---------- 正在做的：更新做到哪了 ----------
  // 右上角问来的只有最近 30 条，更早的单独问一次
  async function find(id, jobs) {
    const job = jobs.find(function (item) { return String(item.id) === id; });
    if (job) return job;
    const response = await fetch("/api/jobs/" + encodeURIComponent(id), { cache: "no-store" });
    if (!response.ok) throw new Error(String(response.status));
    return response.json();
  }

  async function updateList(jobs) {
    const rows = $$("[data-job]");
    if (!rows.length) return;
    const found = await Promise.all(rows.map(function (row) { return find(row.dataset.job, jobs); }));
    if (found.some(function (job) { return FINISHED.includes(job.state); })) {
      // 展开着的那一条，刷新后照样展开
      const open = $("[data-log-row] details[open]");
      if (open) setAddress(function (url) { url.hash = open.id; });
      location.reload();
      return;
    }
    found.forEach(function (job, index) {
      $("[data-job-state]", rows[index]).textContent = WORDS[job.state];
      $("[data-job-progress]", rows[index]).textContent = job.progress;
    });
  }

  const box = $("#job");

  function tickElapsed() {
    const elapsed = $("#job-elapsed");
    if (!elapsed || elapsed.dataset.finished || FINISHED.includes(box.dataset.state)) return;
    const started = Date.parse(elapsed.dataset.started);
    if (!Number.isFinite(started)) return;
    setInterval(function () {
      const total = Math.max(0, Math.floor((Date.now() - started) / 1000));
      const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
      elapsed.textContent = (h ? h + " 小时 " : "") + (h || m ? m + " 分 " : "") + s + " 秒";
    }, 1000);
  }

  async function updatePage(jobs) {
    if (FINISHED.includes(box.dataset.state)) return;
    const job = await find(box.dataset.jobPage, jobs);
    if (!FINISHED.includes(job.state)) {
      $("#job-state").textContent = WORDS[job.state];
      $("#job-progress").textContent = job.progress;
      return;
    }
    box.dataset.state = job.state;
    const safe = job.url && job.url.startsWith("/") && !job.url.startsWith("//");
    // 有要留意的事项、没做成、停下了：留在这一页说清楚；顺利做完的看一眼结果就过去
    if (job.state !== "done" || !safe || (job.warnings && job.warnings.length)) { location.reload(); return; }
    $("#job-state").textContent = "做完了，正在打开结果";
    $("#job-progress").textContent = job.summary;
    $("#job-actions").replaceChildren();
    setTimeout(function () { location.href = job.url; }, 1200);
  }

  document.addEventListener("lec:jobs", function (event) {
    const jobs = event.detail.jobs;
    (box ? updatePage(jobs) : updateList(jobs)).catch(function () { /* 暂时没回应，下次再问 */ });
  });
  document.addEventListener("lec:jobs-lost", function () {
    if (box && !FINISHED.includes(box.dataset.state)) $("#job-progress").textContent = "暂时连不上软件，过一会儿自己再试";
  });
  if (box) tickElapsed();
})();
