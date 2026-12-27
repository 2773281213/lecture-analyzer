// 考前报告：记「看过了」、只看没看过的、遮住答案、打印时印哪些。
// 目录是抽屉（shell.js），「看出处」和带 # 的地址展开折着的在 ui.js；打印时正文要不要遮、出处印不印由 pages.css 管。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));

  // ---------- 看过了 ----------
  const isReviewed = (point) => Boolean($('button.check[aria-pressed="true"]', point));

  // 报告的进度只算这份报告的考点：按页面上的勾重新数，不用接口返回的整门课进度
  function syncReportProgress() {
    const done = $$("[data-report-point]").filter(isReviewed);
    const stale = done.filter(function (point) { return point.dataset.stale === "1"; }).length;
    $$("[data-report-progress]").forEach(function (el) {
      const total = Number(el.dataset.points || 0);
      el.textContent = "一共 " + total + " 个考点" + (done.length ? "，看过 " + done.length + " 个" : "")
        + (stale ? "，其中 " + stale + " 个超过 " + (el.dataset.days || "7") + " 天没再看" : "");
    });
  }

  function paintCheck(point, on) {
    point.classList.toggle("is-reviewed", on);
    point.dataset.stale = "0";  // 刚勾过的不算过期
    const check = $("button.check", point);
    $('input[name="reviewed"]', point).value = on ? "0" : "1";
    check.setAttribute("aria-pressed", String(on));
  }

  document.addEventListener("submit", async function (event) {
    const form = event.target.closest("form.review-toggle");
    if (!form) return;
    event.preventDefault();
    event.stopPropagation();
    const button = $("button.check", form);
    button.disabled = true;
    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body: new URLSearchParams(new FormData(form)).toString(),
      });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      if (!data || !data.ok) throw new Error("更新失败");
      $$('[data-kp-key="' + data.key + '"]').forEach(function (point) { paintCheck(point, Boolean(data.reviewed)); });
      syncReportProgress();
      applyReviewFilter();  // 正在看「没看过的」时，刚看完的随即从页面上消失
    } catch (error) {
      form.submit();  // 网络或脚本出错时退回普通提交，勾选不丢
    } finally {
      button.disabled = false;
    }
  }, true);

  // ---------- 全部 / 没看过的：只藏已经在页面上的考点，不重新请求 ----------
  // 对不上知识点的旧考点没有勾，不参与筛选、一直显示：一块里只要还有一条看得见，整块就不能藏
  const nav = $("[data-review-filter]");
  const anyShown = (box) => Boolean($(".report-point:not([hidden])", box));

  function applyReviewFilter() {
    if (!nav) return;
    const fresh = $('[aria-pressed="true"]', nav).dataset.reviewScope === "unreviewed";
    $$("[data-report-point]").forEach(function (point) { point.hidden = fresh && isReviewed(point); });
    $$(".report .block, .report details.rest-points").forEach(function (box) {
      if ($("[data-report-point]", box)) box.hidden = !anyShown(box);
    });
    // 折叠着的「其余考点」里还有没看过的就展开，看回全部时收回原样
    $$("details.rest-points").forEach(function (box) {
      if (!$("[data-report-point]", box) || box.hidden) return;
      if (fresh && !box.open) { box.open = true; box.dataset.filterOpened = "1"; }
      else if (!fresh && box.dataset.filterOpened) { box.open = false; delete box.dataset.filterOpened; }
    });
    $("[data-review-empty]").hidden = !fresh || anyShown(document);
  }

  if (nav) {
    nav.addEventListener("click", function (event) {
      const button = event.target.closest("[data-review-scope]");
      if (!button) return;
      $$("[data-review-scope]", nav).forEach(function (item) { item.setAttribute("aria-pressed", String(item === button)); });
      applyReviewFilter();
    });
  }

  // ---------- 遮住答案：和看重点共用一个开关，记在界面状态里（ui_state 的 recall） ----------
  // 开着时每一条各自遮住，点「看答案」只露出这一条，点「再遮住」盖回去；关掉再打开，全部重新遮上
  const report = $("[data-report]");
  document.addEventListener("click", function (event) {
    const peek = event.target.closest("[data-peek]");
    if (peek) {
      const point = peek.closest(".report-point");
      point.classList.toggle("peek");
      // 焦点留在换上来的那个按钮上（「看答案」和「再遮住」轮着出现）
      const next = $$("[data-peek]", point).find(function (button) { return button !== peek; });
      next.focus({ preventScroll: true });
      return;
    }
    const toggle = event.target.closest("[data-recall-toggle]");
    if (!toggle) return;
    const on = report.classList.toggle("recalling");
    toggle.setAttribute("aria-pressed", String(on));
    $$(".report-point.peek").forEach(function (point) { point.classList.remove("peek"); });
    window.lec.flag("recall", on);
  });

  // ---------- 打印：小窗在 ui.js，这里管哪些印；折着的考点全部展开，印完恢复 ----------
  // 直接按 Ctrl+P 印的是屏幕上正看着的（只看没看过的时，看过的不印）；从小窗里印的按小窗里选的来
  const WHICH = { all: () => true, top: (point) => Boolean($(".weight.strong", point)), unseen: (point) => !isReviewed(point) };
  let undo = [];
  window.lec.printing(report, function (picked) {
    const points = $$(".report-point", report);
    const chosen = points.filter(function (point) {
      return picked ? WHICH[picked.which](point) && (!picked.part || point.closest(".report-group").id === picked.part) : !point.hidden;
    });
    const part = picked && (picked.which !== "all" || picked.part);
    points.forEach(function (point) { point.classList.toggle("not-printed", !chosen.includes(point)); });
    // 只印一部分时，没有考点要印的整块不印；怎么考那张表、老师说不考的也不印
    $$(".block", report).forEach(function (box) { box.classList.toggle("not-printed", Boolean(part) && !$(".report-point:not(.not-printed)", box)); });
    $$("details.rest-points", report).forEach(function (box) {
      box.classList.toggle("not-printed", Boolean(part) && !$(".report-point:not(.not-printed)", box));
      if (!box.open) { box.open = true; undo.push(function () { box.open = false; }); }
    });
    if (picked) {  // 屏幕上正在「只看没看过的」：小窗里选了全部，藏着的也要印
      $$(".block[hidden], .rest-points[hidden], .report-point[hidden]", report).forEach(function (box) {
        box.hidden = false;
        undo.push(function () { box.hidden = true; });
      });
    }
    return chosen.length || $(".names", report);  // 旧版报告只有名字，也能印
  }, (picked) => picked.which === "all" && !picked.part, function () {
    $$(".not-printed", report).forEach(function (box) { box.classList.remove("not-printed"); });
    undo.forEach(function (back) { back(); });
    undo = [];
  });
})();
