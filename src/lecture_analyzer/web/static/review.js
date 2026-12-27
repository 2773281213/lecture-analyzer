// 看重点：一次显示一个考点，翻过去、标看过了、遮住答案、看出处；目录、范围、找词；一长页；打印。
//
// 考点都在页面里（服务端排好的 .leaves），翻一个只是换一下谁露面，公式等翻到了才排，所以再多也不卡。
// 三种排法共用这一份。「看过了」存在书库里，提交地址写在 #seen-form 上；合成的大题带着全部组成的编号（data-keys），
// 每个都看过才算看过。看到哪、只看哪些、几个开关记在 ui_state（shell.js 的 lec.place、lec.flag）。
// 听原话的小窗、就地展开出处在 ui.js。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));
  const main = $("main.review");
  const spread = $("#spread");
  if (!main || !spread) return;
  const root = document.documentElement;
  const mode = main.dataset.mode;
  const toc = $("#toc");
  const cards = $$(".leaves", spread).map(function (box) {
    return { box: box, id: box.dataset.id, anchor: box.id, name: box.dataset.title, level: +box.dataset.level,
      keys: box.dataset.keys.split(" "), part: box.closest(".part"), row: null, cell: null, text: null, ready: false };
  });
  const byAnchor = new Map(cards.map((card) => [card.anchor, card]));

  // ---------- 公式：翻到哪个排哪个 ----------
  function renderMath(box) {
    (box.matches(".prose") ? [box] : $$(".prose", box)).forEach(function (part) { window.lec.math(part); });
  }

  // 排公式以前先留一份字：排完以后一个公式会变成好几份，找词会找乱
  function textOf(card) {
    if (card.text === null) card.text = $(".body .prose", card.box).textContent.replace(/\s+/g, " ");
    return card.text;
  }

  function prepare(card) {
    if (!card || card.ready) return;
    card.ready = true;
    textOf(card);
    renderMath(card.box);
  }

  // 停下来的时候，把下一个先排好
  const idle = window.requestIdleCallback || function (work) { return setTimeout(work, 60); };

  if (!cards.length) {
    renderMath(spread);
    root.classList.remove("seeking");
    return;
  }

  // ---------- 看过了 ----------
  const seen = new Set((spread.dataset.seen || "").split(" ").filter(Boolean));
  const isSeen = (card) => card.keys.every((key) => seen.has(key));

  async function save(card, on) {
    const form = new FormData($("#seen-form"));
    form.set("name", card.box.dataset.name);
    form.set("key", card.box.dataset.key);
    form.set("reviewed", on ? "1" : "0");
    if (card.keys.length > 1) card.keys.forEach(function (key) { form.append("kp", key); });
    const response = await fetch($("#seen-form").action, {
      method: "POST", headers: { Accept: "application/json" }, body: new URLSearchParams(form), keepalive: true,
    });
    if (!response.ok) throw new Error(String(response.status));
  }

  let saving = Promise.resolve();  // 一个一个存：连点两下时后一下一定最后到
  function mark(card, on) {
    const before = card.keys.filter((key) => seen.has(key));
    card.keys.forEach(function (key) { if (on) seen.add(key); else seen.delete(key); });
    paintSeen();
    saving = saving.then(function () { return save(card, on); }).catch(function () {
      card.keys.forEach(function (key) { seen.delete(key); });
      before.forEach(function (key) { seen.add(key); });
      paintSeen();
      window.lec.toast("「" + card.name + "」没有记上看过，再点一次");
    });
  }

  function paintSeen() {
    cards.forEach(function (card) {
      const on = isSeen(card);
      if (card.box.classList.contains("seen") !== on) {
        card.box.classList.toggle("seen", on);
        const button = $(".mark", card.box);
        button.textContent = on ? "看过了" : "标成看过";
        button.setAttribute("aria-pressed", String(on));
        $(".unsee span", card.box).textContent = "看过了";  // 刚改的，不再说几天前
      }
      if (card.row) card.row.classList.toggle("seen", on);
      if (card.cell) card.cell.classList.toggle("on", on);
    });
    paintCount();
    paintFoot();
  }

  // ---------- 只看哪些 ----------
  // walk 是现在翻的这一串；「没看过的」在选的那一刻定下来，看完一个不会马上从里面消失
  const SCOPES = {
    all: { name: "", test: (card) => card.level > 0 },
    exam: { name: "只看会考的，", test: (card) => card.level >= 4 },
    key: { name: "只看重点，", test: (card) => card.level >= 2 },
    unseen: { name: "没看过的，", test: (card) => card.level > 0 && !isSeen(card) },
    out: { name: "老师说不考的，", test: (card) => card.level === 0 },  // 从目录最后点进来的，不记
  };
  const total = cards.filter(SCOPES.all.test).length;
  // 从考试、问答、报告、首页右上角点进来的，只是临时看一眼：上次用的排法、范围、看到哪一个都不改。
  // 当真看的有三种：「看重点」直接打开的；地址里带 keep 的（目录里换排法、首页那本书）；刷新、退回来的（kept 记在这一条历史里）。
  // 地址里 # 后面带着考点的也是别处点进来的，#change 只是打开小窗，不算
  const address = new URL(location.href);
  const aimed = location.hash.length > 1 && !/^#(change|ai-handoff)$/.test(location.hash);
  let looking = !(history.state && history.state.kept) && (main.hasAttribute("data-look") || (aimed && !address.searchParams.has("keep")));
  const backTo = $("#back-to");     // 「回到刚才看的」；这门课还没看过就没有

  function settle() {
    looking = false;
    address.href = location.href;
    address.searchParams.delete("keep");
    history.replaceState({ kept: true }, "", address);
    if (backTo) backTo.hidden = true;
  }

  function remember(values) { if (!looking) window.lec.place(Object.assign({ view: mode }, values)); }

  let chosen = main.dataset.scope;  // 用户选的，记着
  let scope = "";                   // 现在用的：带编号的链接被范围挡住时会临时换宽一点
  let walk = [];
  let at = 0;                       // 翻到第几个；等于 walk.length 就是翻到底了

  function setWalk(name, list) {
    scope = name;
    walk = list || cards.filter(SCOPES[name].test);
    const inside = new Set(walk);
    cards.forEach(function (card) { card.box.hidden = !inside.has(card); });
    $$(".part", spread).forEach(function (part) {
      part.hidden = part.hasAttribute("data-only-text") ? name !== "all" : !$(".leaves:not([hidden])", part);
    });
    $$("[data-scope]", toc).forEach(function (button) {
      button.setAttribute("aria-pressed", String(button.dataset.scope === name && !list));
    });
    const widen = $("#widen");
    widen.hidden = !total || (name === "all" && !list);
    widen.innerHTML = "看全部<span> " + total + " 个</span>";
    paintTrack();
  }

  // picked 是在目录里自己选的：临时看的从这一刻起也当真
  function chooseScope(name, picked) {
    const stay = walk[at];
    if (picked) settle();
    chosen = name;
    setWalk(name);
    const here = walk.indexOf(stay);
    at = here >= 0 ? here : Math.max(0, walk.findIndex((card) => !isSeen(card)));
    remember({ scope: name });
    const url = new URL(location.href);  // 自己选了范围，地址里临时指定的就不算数了，刷新以后还是自己选的
    url.searchParams.delete("scope");
    url.searchParams.delete("focus");
    history.replaceState(history.state, "", url);
    show();
  }

  // ---------- 顶上一条：在哪一节、第几个、细格子 ----------
  const strip = $("#strip");
  const track = $("#track");
  const MAX_CELLS = 130;

  function paintTrack() {
    cards.forEach(function (card) { card.cell = null; });
    track.replaceChildren();
    track.className = "track " + (walk.length > MAX_CELLS ? "bar" : "cells");
    if (walk.length > MAX_CELLS) {
      track.append(document.createElement("i"));
    } else {
      walk.forEach(function (card, index) {
        if (index && walk[index - 1].part !== card.part) {
          const gap = document.createElement("i");
          gap.className = "gap";
          track.append(gap);
        }
        card.cell = document.createElement("i");
        card.cell.className = (card.level === 4 ? "exam" : "") + (isSeen(card) ? " on" : "");
        track.append(card.cell);
      });
    }
    paintCount();
  }

  function paintCount() {
    const done = walk.filter(isSeen).length;
    $(".tally", strip).textContent = done ? "看过 " + done + " 个" : "还没开始看";
    if (track.classList.contains("bar")) track.firstElementChild.style.width = 100 * done / walk.length + "%";
    const left = $('[data-scope="unseen"]', toc);
    const unseen = cards.filter(SCOPES.unseen.test).length;
    $("[data-n]", left).textContent = unseen;
    left.hidden = !unseen && scope !== "unseen";
  }

  function piece(name, text) {
    const span = document.createElement("span");
    span.className = name;
    span.textContent = text;
    return span;
  }

  function paintStrip() {
    const card = walk[at];
    $(".here", track) && $(".here", track).classList.remove("here");
    if (card && card.cell) card.cell.classList.add("here");
    $(".where", strip).textContent = card ? card.part.dataset.title + (card.part.dataset.note ? "，" + card.part.dataset.note : "") : "";
    // 窄窗口里只写「10 / 41」，两种写法都放着，露哪个由样式定
    const nth = $(".nth", strip);
    nth.textContent = SCOPES[scope].name;
    nth.append(piece("wide", (card ? "第 " + (at + 1) + " 个，" : "") + "共 " + walk.length + " 个"), piece("slim", card ? (at + 1) + " / " + walk.length : "共 " + walk.length + " 个"));
    $$('[aria-current="true"]', toc).forEach(function (link) { link.removeAttribute("aria-current"); });
    if (card && card.row) $("a", card.row).setAttribute("aria-current", "true");
  }

  // ---------- 翻到一个 ----------
  const foot = $("#foot");
  const go = $("[data-go=done]", foot);
  const src = $("[data-go=src]", foot);
  const finish = $("#finish");
  const flags = { long: spread.classList.contains("long"), recall: spread.classList.contains("recall"), sources: spread.classList.contains("show-src") };
  const veiled = () => flags.recall && walk[at] && !walk[at].box.classList.contains("peek");

  function paintFoot() {
    const card = walk[at];
    if (!card) return;
    go.textContent = veiled() ? "看答案" : isSeen(card) ? "看过了，下一个" : "看完了，下一个";
    src.textContent = veiled() ? "不遮了" : flags.sources ? "收起出处" : "看出处";
    if (veiled()) src.removeAttribute("aria-pressed"); else src.setAttribute("aria-pressed", String(flags.sources));
    $("[data-go=prev]", foot).hidden = at === 0;
  }

  const below = () => foot.classList.toggle("more-below", spread.scrollHeight - spread.scrollTop - spread.clientHeight > 12);

  function show(keep) {
    const card = walk[at];
    $$(".leaves.open", spread).forEach(function (box) { if (!card || box !== card.box) box.classList.remove("open", "peek"); });
    finish.hidden = Boolean(card);
    foot.hidden = !card || flags.long;
    main.classList.toggle("quiet", Boolean(card) && card.box.classList.contains("quiet"));
    if (!card) { showEnd(); paintStrip(); return; }
    prepare(card);
    card.box.classList.add("open");
    paintFoot();
    paintStrip();
    if (flags.long) jump(card);
    else if (!keep) spread.scrollTop = 0;
    history.replaceState(history.state, "", "#" + card.anchor);
    if (scope === chosen) remember({ at: card.id });
    requestAnimationFrame(below);
    idle(function () { prepare(walk[at + 1]); });
  }

  function showEnd() {
    const left = walk.filter((card) => !isSeen(card));
    const what = scope === "all" || scope === "out" ? "" : { exam: "会考的", key: "重点", unseen: "没看过的" }[scope];
    $("h2", finish).textContent = left.length ? "翻到底了，还有 " + left.length + " 个没看" : what ? "这 " + walk.length + " 个都看过了" : "都看过了";
    $("p", finish).textContent = left.length ? "跳过的都在这里，可以回去补上。" : "可以遮住答案，自己想一遍再看。";
    const button = $(".btn.go", finish);
    button.dataset.go = left.length ? "left" : "again";
    button.textContent = left.length ? "看没看过的" : "遮住答案再看一遍";
    const all = $("[data-go=all]", finish);
    const rest = cards.filter(SCOPES.unseen.test).length - left.length;
    all.hidden = scope === "all" || rest <= 0;
    all.textContent = "别的还有 " + rest + " 个没看";
    if (finish.contains(document.activeElement) || document.activeElement === document.body || foot.contains(document.activeElement)) $("h2", finish).focus({ preventScroll: true });
    pinned = true;
    spread.scrollTop = flags.long ? spread.scrollHeight : 0;
  }

  function move(to) {
    at = Math.min(walk.length, Math.max(0, to));
    show();
    if (walk[at]) $("#live").textContent = walk[at].name;
  }

  function peek(card) {
    card.box.classList.add("peek");
    paintFoot();
    requestAnimationFrame(below);
  }

  const ACTS = {
    done: function () { if (veiled()) { peek(walk[at]); return; } if (!isSeen(walk[at])) mark(walk[at], true); move(at + 1); },
    skip: function () { move(at + 1); },
    prev: function () { move(at - 1); },
    src: function () { if (veiled()) setFlag("recall", false); else setFlag("sources", !flags.sources); },
    left: function () { setWalk("unseen", walk.filter((card) => !isSeen(card))); move(0); spread.focus({ preventScroll: true }); },
    all: function () { chooseScope("unseen"); move(0); },
    again: function () { setWalk(scope === "unseen" ? "all" : scope); setFlag("recall", true); setFlag("long", false); move(0); spread.focus({ preventScroll: true }); },
  };

  // ---------- 三个开关：遮住答案、一长页、看出处 ----------
  const CLASSES = { long: "long", recall: "recall", sources: "show-src" };

  function setFlag(name, on) {
    if (flags[name] === on) return;
    const top = spread.scrollTop;
    flags[name] = on;
    window.lec.flag(name, on);
    spread.classList.toggle(CLASSES[name], on);
    $$('[data-flag="' + name + '"]').forEach(function (box) { box.checked = on; });
    if (name === "recall") $$(".leaves.peek", spread).forEach(function (box) { box.classList.remove("peek"); });
    if (name === "long") watchLong();
    if (at >= walk.length && !flags.long) return;
    show(name !== "long");
    if (name === "sources") spread.scrollTop = top;
  }

  // ---------- 一长页：压在屏幕上方四成那条线上的，就是正在看的 ----------
  let spy = null;
  let pinned = false;  // 刚跳过来的：排版还在变，先不跟着滚动的位置走

  function watchLong() {
    if (spy) { spy.disconnect(); spy = null; }
    root.classList.toggle("long-page", flags.long);
    if (!flags.long) return;
    spy = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) { if (entry.isIntersecting && !entry.target.hidden) prepare(byAnchor.get(entry.target.id)); });
      follow();  // 刚露面的排好了公式，高矮会变
    }, { root: spread });
    cards.forEach(function (card) { spy.observe(card.box); });
  }

  // 人自己滚的时候跟着走。考点从上往下排，对半找最后一个已经越过那条线的；最后几个太短，够不着线，滚到底就算看到了
  function follow() {
    if (!flags.long || pinned || !walk.length) return;
    const line = spread.getBoundingClientRect().top + spread.clientHeight * .4;
    let first = 0;
    let last = walk.length - 1;
    if (spread.scrollHeight - spread.scrollTop - spread.clientHeight < 2) first = last;
    while (first < last) {
      const middle = Math.ceil((first + last) / 2);
      if (walk[middle].box.getBoundingClientRect().top <= line) first = middle; else last = middle - 1;
    }
    arrive(walk[first]);
  }

  function arrive(card) {
    const index = walk.indexOf(card);
    if (index < 0 || index === at) return;
    at = index;
    paintStrip();
    history.replaceState(history.state, "", "#" + card.anchor);
    if (scope === chosen) remember({ at: card.id });
  }

  function jump(card) {
    pinned = true;
    card.box.scrollIntoView({ block: "start" });
    // 远处的还没排过版，高度是估的：排好以后再对一次
    requestAnimationFrame(function () { requestAnimationFrame(function () { card.box.scrollIntoView({ block: "start" }); }); });
  }
  ["wheel", "touchmove", "pointerdown", "keydown"].forEach(function (name) {
    spread.addEventListener(name, function () { pinned = false; }, { passive: true });
  });

  // ---------- 目录 ----------
  const button = $("#toc-btn");
  const find = $("#find", toc);
  const none = $("#toc-none");
  $$("[data-for]", toc).forEach(function (row) { byAnchor.get(row.dataset.for).row = row; });
  toc.hidden = true;

  function openToc() {
    toc.hidden = false;
    button.setAttribute("aria-expanded", "true");
    main.classList.add("toc-open");
    find.value = "";
    listToc();
    const here = $('[aria-current="true"]', toc);
    toc.scrollTop = 0;
    if (here && here.closest("[data-for]")) here.scrollIntoView({ block: "center" });
    // 目录头上的排法和范围看得见比对准当前这一个要紧：离开头不远就停在最上面
    if (toc.scrollTop < toc.clientHeight * .6) toc.scrollTop = 0;
    toc.focus({ preventScroll: true });
  }

  function closeToc() {
    if (toc.hidden) return false;
    toc.hidden = true;
    button.setAttribute("aria-expanded", "false");
    main.classList.remove("toc-open");
    (flags.recall ? spread : button).focus({ preventScroll: true });  // 遮住答案时空格是「看答案」，不能停在按钮上
    return true;
  }

  // 一段话里有这个词的地方，前后各留几个字
  function around(text, word) {
    const index = text.toLowerCase().indexOf(word);
    return index < 0 ? "" : (index > 12 ? "…" : "") + text.slice(Math.max(0, index - 12), index + word.length + 22).trim() + "…";
  }

  function listToc() {
    const word = find.value.trim().toLowerCase();
    const inside = new Set(walk);
    let shown = 0;
    let outside = 0;
    cards.forEach(function (card) {
      if (!card.row || card.level === 0) return;
      const inName = !word || card.name.toLowerCase().includes(word);
      const hit = inName || textOf(card).toLowerCase().includes(word);
      card.row.hidden = !hit || !inside.has(card);
      if (hit && !inside.has(card)) outside += 1;
      if (!card.row.hidden) shown += 1;
      const small = $(".hit", card.row);
      small.hidden = inName;
      small.textContent = inName ? "" : around(textOf(card), word);
    });
    $$("[data-part]", toc).forEach(function (part) {
      const rows = $$("[data-for]", part);
      const folds = $(".toc-folds", part);
      if (folds) folds.hidden = Boolean(word);
      part.hidden = rows.length ? rows.every((row) => row.hidden) : Boolean(word) || scope !== "all";
    });
    const skipped = $(".skipped", toc);
    if (skipped) skipped.hidden = Boolean(word);
    none.hidden = !word || (shown > 0 && !outside);
    if (!none.hidden) {
      $("span", none).textContent = shown ? "" : "没有找到「" + find.value.trim() + "」。" + (outside ? "" : "换个词试试，或者去问一问。");
      const more = $("button", none);
      more.hidden = !outside;
      more.textContent = (shown ? "另外还有 " : "不在这个范围里的有 ") + outside + " 个，一起看";
    }
  }

  // 「这一节讲什么」「答题要求」：从书页里那一节的开头取，点开了才取
  toc.addEventListener("toggle", function (event) {
    const fold = event.target;
    if (!fold.open || !fold.dataset.from) return;
    const slot = fold.lastElementChild;
    if (slot.childElementCount) return;
    const part = document.getElementById(fold.closest("[data-part]").dataset.part);
    const from = $("[data-part-" + fold.dataset.from + "]", part).cloneNode(true);
    slot.append(from);
    renderMath(from);
  }, true);

  function openPart(id) {
    if (scope !== "all") setWalk("all");
    openToc();
    const part = $('[data-part="' + CSS.escape(id) + '"]', toc);
    const fold = $("[data-from]", part);
    if (fold) fold.open = true;
    part.scrollIntoView({ block: "start" });
  }

  button.addEventListener("click", function () { if (toc.hidden) openToc(); else closeToc(); });
  find.addEventListener("input", function () { listToc(); toc.scrollTop = 0; });
  toc.addEventListener("click", function (event) {
    const pick = event.target.closest("button[data-scope]");  // 只认按钮：<main> 上也有 data-scope，写的是打开时的范围
    const row = event.target.closest("[data-for] a");
    if (pick) { chooseScope(pick.dataset.scope, true); listToc(); toc.scrollTop = 0; }
    else if (event.target.closest("#toc-none button")) { const word = find.value; chooseScope("all"); find.value = word; listToc(); }
    else if (row) { event.preventDefault(); closeToc(); reveal(row.hash); spread.focus({ preventScroll: true }); }
  });
  window.lec.closers.push(closeToc);

  // ---------- 地址里 # 后面的：考点、一节，旧网址也认 ----------
  // k-编号 是考点（合成的大题里有它也算），t-题型-k-编号、q-编号 是这种排法里的一个，ch-、t-、s- 是一节；
  // 「回到刚才看的」带的是记着的那个编号（data-id）
  function reveal(hash) {
    let id = "";
    try { id = decodeURIComponent((hash || "").slice(1)); } catch (error) { return false; }
    if (!id) return false;
    if ((id === "change" || id === "ai-handoff") && $("#checked")) {
      if (!$("dialog[open]")) $("#checked").showModal();
      return false;
    }
    const key = /(?:^|-)k-(\d+)$/.exec(id);
    // 同一个考点可能在两种题型里：地址里写了是哪种题型的（改放、撤销以后回来），先认那一种里的
    const has = (item) => item.keys.includes(key[1]);
    const card = byAnchor.get(id) || cards.find((item) => item.id === id)
      || (key && (cards.find((item) => has(item) && item.part.id === main.dataset.openAt) || cards.find(has)));
    if (card) { turnTo(card); return true; }
    if (key && mode === "types") { location.replace(main.dataset.home + "/review?mode=points#k-" + key[1]); return true; }
    const part = $$(".part", spread).find((item) => item.id === id);
    if (!part) return false;
    const first = walk.find((item) => item.part === part) || cards.find((item) => item.part === part && item.level > 0);
    if (first) turnTo(first); else openPart(id);
    return Boolean(first);
  }

  // 被范围挡住的，临时换成能看到它的范围；不改用户选的，下次打开还是原来那个范围
  function turnTo(card) {
    if (!walk.includes(card)) setWalk(card.level === 0 ? "out" : mode === "points" && card.level >= 2 ? "key" : "all");
    move(walk.indexOf(card));
  }

  // ---------- 点 ----------
  document.addEventListener("click", function (event) {
    const target = event.target;
    const act = target.closest("[data-go]");
    const box = target.closest(".leaves");
    const card = box && byAnchor.get(box.id);
    if (act) ACTS[act.dataset.go]();
    else if (target.closest("[data-quote]")) {
      const quote = target.closest(".quote");
      const on = quote.classList.toggle("open");
      $$("[data-quote]", quote).forEach(function (button) { button.setAttribute("aria-expanded", String(on)); });
      requestAnimationFrame(below);
    } else if (target.closest("[data-rest]")) {
      target.closest(".quotes").classList.add("all");
      requestAnimationFrame(below);
    } else if (target.closest("[data-mark]")) mark(card, !isSeen(card));
    else if (target.closest("[data-peek]")) { box.classList.add("peek"); prepare(card); } 
    else if (target.closest("[data-part-open]")) openPart(target.closest("[data-part-open]").dataset.partOpen);
    else if (target.closest("#widen")) { chooseScope("all"); if (!toc.hidden) listToc(); }
    else if (target.closest("[data-step-close]")) step(false);
    else if (target.closest("[data-step-open]")) step(true);
    else if (target.closest("[data-reload]")) location.reload();
    else if (target.closest("[data-ask]")) {
      event.preventDefault();
      const now = walk[Math.min(at, walk.length - 1)];
      const name = "?about=" + encodeURIComponent(now.name.slice(0, 60));
      location.href = main.dataset.home + "/qa" + (mode === "ai" ? name : "?kp=" + now.box.dataset.key);
    }
  });
  document.addEventListener("change", function (event) {
    const flag = event.target.closest("[data-flag]");
    if (!flag) return;
    setFlag(flag.dataset.flag, flag.checked);
    const layer = flag.closest("dialog");
    if (layer && layer.open) layer.dataset.moved = "";
  });
  // 抽屉和小窗关上以后，浏览器把焦点还给打开它的那个按钮，这时按空格会把它又打开。
  // 拨过「看的时候」的开关，或者正遮着答案（空格是「看答案」），就把焦点放回书页上
  document.addEventListener("close", function (event) {
    if (!event.target.matches("dialog")) return;
    const moved = "moved" in event.target.dataset;
    delete event.target.dataset.moved;
    if ((moved || flags.recall) && document.activeElement.closest("[data-dialog], body") && !finish.contains(document.activeElement)) spread.focus({ preventScroll: true });
  }, true);

  // 没通过核对的那一份：先是说哪几条的整页，关上以后看正文
  const stepPage = $("#step");
  function step(on) {
    if (!stepPage) return;
    stepPage.hidden = !on;
    main.classList.toggle("step-open", on);
    // 盖在下面的书看不见，键盘也不能走进去
    Array.from(main.children).forEach(function (box) { if (box !== stepPage && !box.matches("dialog")) box.inert = on; });
    if (!on) spread.focus({ preventScroll: true });
  }
  if (stepPage) {
    if (location.hash) stepPage.hidden = true; else step(true);
    stepPage.addEventListener("click", function (event) { if (event.target.closest('a[href^="#"]')) step(false); });
  }

  // 改放题型、写讲义这些交上去以后还回到这一页：原来是当真看的，回来也还是，见 actions._keep
  document.addEventListener("submit", function (event) {
    const form = event.target;
    if (looking || form.method !== "post" || !/\/review\/(move|generate|delete)$/.test(form.action) || form.elements.keep) return;
    const field = document.createElement("input");
    field.type = "hidden";
    field.name = "keep";
    field.value = "1";
    form.append(field);
  }, true);

  // ---------- 按键 ----------
  function hearQuote() {
    const card = walk[at];
    const quote = card && $(".quote", card.box);
    if (!quote) { window.lec.toast("这一个没有老师的原话"); return; }
    const local = $("[data-hear][data-play]", quote) || $("[data-hear]", quote);
    if (local) window.lec.hear(local); else $("[data-quote]", quote).click();
  }

  document.addEventListener("keydown", function (event) {
    if (event.ctrlKey || event.altKey || event.metaKey || event.target.matches("input, textarea, select")) return;
    const key = event.key.toLowerCase();
    if (key === "o" && !$("#dock").hidden) { window.lec.closeDock(); return; }
    if ($("dialog[open], details[data-pop][open]") || !toc.hidden || !$("#dock").hidden || main.classList.contains("step-open")) return;
    const table = event.target.closest(".table-wrap, .katex-display");
    if ((key === "arrowright" && !table) || key === "j") move(Math.min(at + 1, walk.length));
    else if ((key === "arrowleft" && !table) || key === "k") move(at - 1);
    else if (!walk[at]) return;
    else if (key === "x") { if (!isSeen(walk[at])) mark(walk[at], true); move(at + 1); }
    else if (key === "o") hearQuote();
    else if (key === " " && veiled() && !event.target.closest("button, a, summary")) { event.preventDefault(); peek(walk[at]); }
    else return;
    if (!/^(o| )$/.test(key) && !finish.contains(document.activeElement)) spread.focus({ preventScroll: true });
  });

  // ---------- 打印：小窗在 ui.js，这里管哪些印、哪些不印 ----------
  // 印全部时，老师说不考的也列出名字（样式里只留标题）；直接按 Ctrl+P 印的是现在翻的这一串
  function cardsFor(picked) {
    return picked ? cards.filter((card) => (picked.which === "all" || SCOPES[picked.which].test(card)) && (!picked.part || card.part.id === picked.part)) : walk;
  }

  function printing(picked) {
    const chosenCards = cardsFor(picked);
    const inside = new Set(chosenCards);
    cards.forEach(function (card) { card.box.classList.toggle("not-printed", !inside.has(card)); if (inside.has(card)) prepare(card); });
    $$(".part", spread).forEach(function (part) {
      const text = part.hasAttribute("data-only-text");
      const wanted = text ? (picked ? picked.which === "all" && (!picked.part || picked.part === part.id) : scope === "all") : $(".leaves:not(.not-printed)", part);
      part.classList.toggle("not-printed", !wanted);
      if (wanted) renderMath($(".part-head", part));
    });
    $("[data-print-count]").textContent = "共 " + chosenCards.filter((card) => card.level > 0).length + " 个考点。";
    return $$(".part:not(.not-printed)", spread).length;  // 只有几句话的一节也能单独印
  }

  // 选了哪一部分，Word 和 Markdown 也只存那一部分（part_export.py）；Markdown 是链接，把选的写进地址
  function forWord(picked, form) {
    $$("a[data-file]", form).forEach(function (file) {
      const url = new URL(file.href);
      new FormData(form).forEach(function (value, name) { url.searchParams.set(name, value); });
      file.href = url.href;
    });
    const words = picked.which === "all" && picked.part && document.getElementById(picked.part).hasAttribute("data-only-text");
    return words || cardsFor(picked).length ? true : null;
  }
  window.lec.printing(spread, printing, forWord);

  // ---------- 讲义写完了：不自动刷新（正看到一半），给个按钮；没写成的照实说 ----------
  const ENDINGS = { failed: "没有写成", cancelled: "不写了", paused: "停下了，还没写完" };
  const writing = (main.dataset.writing || "").split(" ").filter(Boolean);
  if (writing.length) {
    document.addEventListener("lec:jobs", function (event) {
      const mine = event.detail.jobs.filter((job) => writing.includes(String(job.id)));
      const box = $("[data-notice]", main);
      if (!box || !mine.length || mine.some((job) => job.active)) return;
      const bad = mine.find((job) => ENDINGS[job.state]);
      $("b", box).textContent = (bad ? ENDINGS[bad.state] : "写完了") + "。";
      $("span", box).textContent = bad ? "写好的都留着，原因在「处理记录」里。" : "现在看到的还是原来的。";
      const reload = $("[data-reload]", box);
      reload.hidden = false;
      if (bad) reload.textContent = "刷新看看";
    });
  }

  // ---------- 开始 ----------
  spread.addEventListener("scroll", function () { below(); follow(); }, { passive: true });
  spread.addEventListener("scrollend", follow);
  new ResizeObserver(below).observe(spread);
  if (!looking) settle();
  if (backTo) backTo.hidden = !looking;
  setWalk(total ? chosen : "out");
  const start = byAnchor.get(main.dataset.start);
  at = Math.max(0, walk.indexOf(start));
  watchLong();
  if (!reveal(location.hash) && !(main.dataset.openAt && reveal("#" + main.dataset.openAt))) show();
  paintSeen();
  if (!$("dialog[open]") && !(stepPage && !stepPage.hidden)) spread.focus({ preventScroll: true });
  root.classList.remove("seeking");
  window.addEventListener("hashchange", function () { step(false); if (!toc.hidden) closeToc(); reveal(location.hash); });
})();
