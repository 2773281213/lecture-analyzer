// 首页：找一门课；有事做完、停下来时，把书架换成新的。
(function () {
  "use strict";
  const shelves = document.getElementById("shelves");
  if (!shelves) return;

  // ---------- 找一门课：打字以后换成一层找到的 ----------
  const filter = document.getElementById("course-filter");
  const found = document.getElementById("found");

  function applyFilter() {
    const word = filter.value.trim().toLowerCase();
    let shown = 0;
    found.querySelectorAll("[data-filter]").forEach(function (book) {
      book.hidden = !book.dataset.filter.toLowerCase().includes(word);
      if (!book.hidden) shown += 1;
    });
    shelves.hidden = Boolean(word);
    found.hidden = !word;
    document.getElementById("no-course").hidden = shown > 0;
  }
  if (filter) filter.addEventListener("input", applyFilter);

  // ---------- 正在做的事有变化：只换书架这一块，正在填的小窗不动 ----------
  let last = null;
  document.addEventListener("lec:jobs", async function (event) {
    const now = JSON.stringify(event.detail.jobs.map(function (job) { return [job.id, job.state, job.progress]; }));
    const first = last === null;
    if (now === last || document.querySelector("dialog[open]")) return;
    last = now;
    if (first && !event.detail.finished) return;
    const response = await fetch(location.pathname, { cache: "no-store" });
    if (!response.ok) return;
    const fresh = new DOMParser().parseFromString(await response.text(), "text/html").getElementById("shelves");
    if (!fresh || fresh.innerHTML === shelves.innerHTML) return;
    const at = shelves.contains(document.activeElement) ? document.activeElement.textContent : null;
    shelves.innerHTML = fresh.innerHTML;
    window.lec.cutWords(shelves);
    const same = at && Array.from(shelves.querySelectorAll("a, button")).find(function (item) { return item.textContent === at; });
    if (same) same.focus();
  });
})();
