// 抽屉、弹窗、外观、菜单、提示条、表单、记住看到哪：每一页都有的行为。
//
// 页面里这样用，不用写脚本：
// - <button data-dialog="编号"> 打开 <dialog id="编号">，抽屉（class="flap"）和小窗（class="card"）都是；
//   里面 data-close 的按钮、点背景、按 Esc 都会关掉它；按钮带 aria-expanded 的会跟着变；
// - <details data-pop> 是小菜单：点外面、点里面的链接、按 Esc 会收起来，焦点回到按钮上；
// - 表单 data-confirm 先确认，data-need-checked 要求先勾选，提交后按钮变灰（data-busy 换文字）；
//   data-auto-submit 的表单改了选项就提交；
// - data-words 的标题按词断行，不会把一个词拆在两行。
// 别的脚本用 window.lec：
//   toast(文字, 小字)、remember(Cookie 名, 值)、closeTop()、cutWords(元素)、math(元素)（把里面 $ 包着的公式排出来）；
//   place({ view, at, scope }) 记下这门课看到哪，合并着发，离开页面前会发完；flag(名字, 开关) 记下一长页、遮住答案、看出处。
// 不要用 localStorage 记东西：桌面程序每次启动端口都不同，会丢。
(function () {
  "use strict";
  const root = document.documentElement;
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));
  const YEAR = 365 * 24 * 3600;

  function remember(name, value) {
    document.cookie = name + "=" + encodeURIComponent(value) + "; max-age=" + YEAR + "; path=/; SameSite=Lax";
  }

  // ---------- 提示条 ----------
  const toastBox = $("#toast");
  let toastTimer = null;

  function hideToast() {
    clearTimeout(toastTimer);
    if (toastBox) toastBox.hidden = true;
  }

  function fadeToast(delay) {
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      // 鼠标停在上面、焦点在里面（正要点链接）时先不收
      if (toastBox.matches(":hover, :focus-within")) fadeToast(1500);
      else hideToast();
    }, delay);
  }

  function toast(text, small) {
    if (!toastBox) return;
    const slot = $("[data-toast-text]", toastBox);
    const undo = $("form", toastBox);  // 上一条提示的「撤销」不能留给这一条
    if (undo) undo.remove();
    slot.textContent = text;
    if (small) {
      const line = document.createElement("small");
      line.textContent = small;
      slot.append(line);
    }
    toastBox.hidden = false;
    fadeToast(4000);
  }

  // 服务端带来的提示：出错的一直留着，等用户自己关
  if (toastBox && !toastBox.hidden && (toastBox.dataset.kind || "ok") === "ok") fadeToast(8000);

  // ---------- 配色：晚上、白天各记一套；不跟着 Windows 换时，点了哪套就用哪套 ----------
  const looks = $("#flap-looks");

  function syncTheme() {
    $$("[data-set-theme]").forEach(function (option) {
      const on = option.dataset.setTheme === root.getAttribute("data-" + option.dataset.kind);
      option.setAttribute("aria-pressed", on ? "true" : "false");
    });
    $$('[data-pref="follow"]').forEach(function (box) { box.checked = root.hasAttribute("data-follow"); });
  }

  // Cookie 已经写好，跟着请求一起过去，服务端抄一份给桌面程序下次开窗口时用；没抄上不影响换配色
  function keepTheme() { send("/ui/theme", {}); }

  function setTheme(id, kind) {
    root.setAttribute("data-" + kind, id);
    root.setAttribute("data-chosen", id);
    remember("lec_" + kind, id);
    remember("lec_theme", id);
    keepTheme();
    window.lecApplyTheme();
    const later = root.getAttribute("data-theme") !== id;  // 跟着 Windows 换，现在却不是用它的时候：先看一眼，关上就变回来
    if (later) {
      root.setAttribute("data-theme", id);
      root.setAttribute("data-tone", kind === "night" ? "dark" : "light");
    }
    const hint = $("[data-look-hint]", looks);
    hint.hidden = !later;
    hint.textContent = later ? (kind === "night" ? "Windows 变深" : "Windows 变浅") + "的时候会用这套。先给你看一眼，关上就变回来。" : "";
    syncTheme();
  }

  function setFollow(on) {
    root.toggleAttribute("data-follow", on);
    remember("lec_autodark", on ? "1" : "0");
    root.setAttribute("data-chosen", root.getAttribute("data-theme"));  // 不跟着换了：就停在现在看到的这一套
    remember("lec_theme", root.getAttribute("data-theme"));
    keepTheme();
    window.lecApplyTheme();
    $("[data-look-hint]", looks).hidden = true;
    syncTheme();
  }

  // ---------- 字体和字号：存在书库里（POST /looks），导出 Word 也用 ----------
  const TARGETS = {
    font: { title: "字体", variables: ["--font-ui", "--font-book"], stack: "ui", none: "默认" },
    said: { title: "老师原话的字体", variables: ["--font-said"], stack: "said", none: "默认，宋体" },
  };
  let target = "font";
  let groups = null;

  async function saveLooks(values) {
    const body = new URLSearchParams(Object.assign({ csrf: looks.dataset.csrf }, values));
    try {
      const response = await fetch("/looks", { method: "POST", body: body });
      if (!response.ok) throw new Error(String(response.status));
    } catch (error) {
      toast("没有存上，关掉软件后会恢复原样", "刷新页面再选一次");
    }
  }

  function setSize(size) {
    root.setAttribute("data-font-size", size);
    $$("[data-set-size]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.setSize === size ? "true" : "false");
    });
  }

  function currentFont() {
    return $('[data-font-name="' + target + '"]', looks).dataset.value || "";
  }

  function setFont(option) {
    const info = TARGETS[target];
    info.variables.forEach(function (name) {
      if (option.name) root.style.setProperty(name, option[info.stack]);
      else root.style.removeProperty(name);
    });
    if (target === "font") root.toggleAttribute("data-face", Boolean(option.name));
    const label = $('[data-font-name="' + target + '"]', looks);
    label.textContent = option.label || info.none;
    label.dataset.value = option.name;
    markFonts();
    saveLooks({ [target]: option.name });
  }

  function markFonts() {
    const chosen = currentFont();
    $$("[data-font]", looks).forEach(function (item) {
      item.setAttribute("aria-pressed", item.dataset.font === chosen ? "true" : "false");
    });
  }

  function fontItem(option) {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "do";
    item.dataset.font = option.name;
    item.textContent = option.label;
    if (option.name) item.style.fontFamily = option[TARGETS[target].stack];  // 每个名字用它自己的字体写
    item.addEventListener("click", function () { setFont(option); });
    return item;
  }

  function listFonts() {
    const box = $("[data-fonts]", looks);
    const word = $("[data-font-find]", looks).value.trim().toLowerCase();
    const wanted = function (option) { return !word || (option.label + option.name).toLowerCase().includes(word); };
    box.replaceChildren();
    const add = function (title, options) {
      const shown = options.filter(wanted);
      if (!shown.length) return;
      if (title) {
        const heading = document.createElement("h3");
        heading.textContent = title;
        box.append(heading);
      }
      shown.forEach(function (option) { box.append(fontItem(option)); });
    };
    add("", [{ name: "", label: TARGETS[target].none }].concat(groups.common));
    add("电脑上装的其他字体", groups.chinese);
    add("只有英文字母和数字，汉字仍用默认字体", groups.latin);
    if (!box.children.length) fontNote("没有找到这个字体。");
    markFonts();
  }

  function fontNote(text) {
    const note = document.createElement("p");
    note.className = "note";
    note.textContent = text;
    $("[data-fonts]", looks).replaceChildren(note);
  }

  async function openFonts(which) {
    target = which;
    $("[data-fonts-title]", looks).textContent = TARGETS[which].title;
    $("[data-sample]", looks).style.fontFamily = which === "said" ? "var(--font-said)" : "var(--font-ui)";
    $("[data-font-find]", looks).value = "";
    showView("fonts");
    if (!groups) {
      fontNote("正在读取…");
      try {
        const response = await fetch("/api/fonts", { cache: "no-store" });
        if (!response.ok) throw new Error(String(response.status));
        groups = await response.json();
      } catch (error) {
        fontNote("读不到电脑上的字体，刷新页面再试。");
        return;
      }
    }
    listFonts();
    const chosen = $('[data-font][aria-pressed="true"]', looks);
    if (chosen) chosen.scrollIntoView({ block: "nearest" });
  }

  function showView(name) {
    $$("[data-looks-view]", looks).forEach(function (view) { view.hidden = view.dataset.looksView !== name; });
    looks.scrollTop = 0;
    if (name === "fonts") $("[data-fonts-back]", looks).focus();
    else $('[data-font-target="' + target + '"]', looks).focus();
  }

  if (looks) {
    $$("[data-font-name]", looks).forEach(function (label) {
      label.dataset.value = label.dataset.value || "";
    });
    $("[data-font-find]", looks).addEventListener("input", function () { if (groups) listFonts(); });
    looks.addEventListener("close", function () {
      window.lecApplyTheme();  // 先看一眼的那套变回来
      $("[data-look-hint]", looks).hidden = true;
      $$("[data-looks-view]", looks).forEach(function (view) { view.hidden = view.dataset.looksView !== "main"; });
    });
    // 在字体列表里按 Esc 先回到上一层，再按才关掉
    looks.addEventListener("cancel", function (event) {
      if (!$('[data-looks-view="main"]', looks).hidden) return;
      event.preventDefault();
      showView("main");
    });
    // 以前的版本把字号记在浏览器里，换了存法以后搬过来一次
    if (looks.dataset.sizeSaved !== "1") {
      try {
        const old = window.localStorage.getItem("lec_font_size");
        if (old && $('[data-set-size="' + CSS.escape(old) + '"]', looks)) {
          setSize(old);
          saveLooks({ size: old });
        }
      } catch (error) { /* 读不到就用标准字号 */ }
    }
  }

  // ---------- 小菜单、弹窗 ----------
  function closePops(except, focusBack) {
    let closed = false;
    $$("details[data-pop][open]").forEach(function (box) {
      if (except && box.contains(except)) return;
      box.open = false;
      closed = true;
      if (focusBack) $("summary", box).focus();
    });
    return closed;
  }

  // 菜单开在窗口底边附近时，把它整个滚进来
  document.addEventListener("toggle", function (event) {
    if (event.target.open && event.target.matches("details[data-pop]")) {
      const pop = $(".pop", event.target);
      if (pop) pop.scrollIntoView({ block: "nearest" });
    }
  }, true);

  // 按 Esc 时关掉最上面的一层；关了东西返回 true。弹窗由浏览器自己处理
  const closers = [
    function () { return closePops(null, true); },
  ];

  function closeTop() {
    return closers.some(function (close) { return close(); });
  }

  // Tab 只在打开的小窗里转，不会跑到后面看不清的页面上
  function trapTab(event) {
    const box = event.target.closest("[data-trap]");
    if (!box) return;
    const items = $$("a[href], button, input, select, summary", box).filter(function (item) {
      return !item.disabled && item.checkVisibility({ visibilityProperty: true });
    });
    const edge = event.shiftKey ? items[0] : items[items.length - 1];
    if (event.target !== edge) return;
    event.preventDefault();
    (event.shiftKey ? items[items.length - 1] : items[0]).focus();
  }

  document.addEventListener("keydown", function (event) {
    if (event.key === "Tab") trapTab(event);
    if (event.key !== "Escape" || $("dialog[open]")) return;
    if (closeTop()) event.stopImmediatePropagation();
    else hideToast();
  });

  // ---------- 抽屉和小窗 ----------
  function openDialog(dialog, opener) {
    if (!dialog || dialog.open) return;
    dialog.showModal();
    if (dialog.matches(".flap")) dialog.focus({ preventScroll: true });  // 抽屉先停在自己身上，不把「关上」圈起来；按 Tab 从头走
    if (!opener.hasAttribute("aria-expanded")) return;
    opener.setAttribute("aria-expanded", "true");
    dialog.addEventListener("close", function () { opener.setAttribute("aria-expanded", "false"); }, { once: true });
  }

  function outside(box, event) {
    const at = box.getBoundingClientRect();
    return event.clientX < at.left || event.clientX > at.right || event.clientY < at.top || event.clientY > at.bottom;
  }

  // 「以后不用提醒」：不离开当前页，这一条直接收起来
  async function dismiss(form) {
    const response = await fetch(form.action, { method: "POST", body: new URLSearchParams(new FormData(form)) }).catch(function () { return null; });
    if (!response || !response.ok) { toast("没有存上，刷新页面再试"); return; }
    const group = form.closest("[data-offers]");
    form.closest("[data-offer]").remove();
    const folded = group && $("[data-more-offers]", group);
    if (folded) {  // 露着的那一条收走了，折着的补一条上来
      if (!$(":scope > [data-offer]", group)) folded.before(folded.children[1]);  // 第 0 个是 summary
      const left = folded.children.length - 1;
      if (left) $("summary", folded).textContent = "还有 " + left + " 件可做可不做";
      else folded.remove();
    }
    if (group && !$("[data-offer], .do", group)) group.remove();
    const more = $("#flap-more[open]");
    if (more) more.close();
    toast("好，这一条以后不提醒了");
  }

  // ---------- 按词断行 ----------
  const cutter = window.Intl && Intl.Segmenter ? new Intl.Segmenter("zh", { granularity: "word" }) : null;

  function cutWords(from) {
    if (!cutter) return;
    $$("[data-words]", from).forEach(function (box) {
      if (box.childElementCount) return;
      const parts = [];
      Array.from(cutter.segment(box.textContent)).forEach(function (word) {
        if (word.isWordLike && !/^[的了地得着过]$/.test(word.segment)) parts.push(document.createElement("wbr"));
        parts.push(word.segment);
      });
      box.replaceChildren.apply(box, parts);
    });
  }

  // ---------- 公式：每一页都从这里排 ----------
  // 资料里的写法不动，只在显示的时候改成 KaTeX 认得的：
  // 小空格后面直接跟上标、下标（0\,^\circ\mathrm{C}）给它补一个空的底；没写反斜杠的 % 会把后半截当注释丢掉，补上。
  function fixMath(source) {
    return source.replace(/(\\[,:;!> ]|\\(?:thinspace|enspace|space|quad|qquad)(?![a-zA-Z])|~)\s*(?=[\^_])/g, "$1{}")
      .replace(/(?<!\\)%/g, "\\%");
  }

  const SIGNS = new Map(("times × cdot · div ÷ pm ± circ ° degree ° to → rightarrow → longrightarrow → leftarrow ← rightleftharpoons ⇌ "
    + "leq ≤ le ≤ geq ≥ ge ≥ neq ≠ ne ≠ approx ≈ sim ~ propto ∝ infty ∞ sum ∑ int ∫ ln ln log log lg lg exp exp max max min min "
    + "Delta Δ Omega Ω Sigma Σ alpha α beta β gamma γ delta δ epsilon ε varepsilon ε eta η theta θ kappa κ lambda λ mu μ nu ν "
    + "pi π rho ρ sigma σ tau τ phi φ varphi φ psi ψ omega ω in ∈ prime ′ dots … ldots … cdots …").match(/\S+ \S+/g).map((pair) => pair.split(" ")));

  // 实在排不出来的写成普通字：换成认得的符号，去掉命令和花括号
  function plainMath(source) {
    return source.replace(/\\\\/g, " ")
      .replace(/\\[dt]?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}/g, "$1/$2")
      .replace(/\^\s*(?:\{\s*\\circ\s*\}|\\circ(?![a-zA-Z]))/g, "°")
      .replace(/\\([a-zA-Z]+)\s?/g, (all, name) => SIGNS.get(name) || "")
      .replace(/\\([%#&$_{}])|\\./g, (all, sign) => sign || " ")
      .replace(/[{}&_]/g, "").replace(/\s+/g, " ").trim();
  }

  function math(box) {
    if (!window.renderMathInElement || !box.textContent.includes("$")) return;
    window.renderMathInElement(box, {
      delimiters: [{ left: "$$", right: "$$", display: true }, { left: "$", right: "$", display: false }],
      throwOnError: false,
      preProcess: fixMath,
    });
    $$(".katex-error", box).forEach(function (bad) {
      const plain = document.createElement("span");
      plain.className = "math-plain";
      plain.textContent = plainMath(bad.textContent);
      bad.replaceWith(plain);
    });
  }

  // ---------- 记住看到哪：翻得再快也不会一翻一卡，停下来才存；离开页面前存好 ----------
  // 离开时发的那一条可能比下一页的还晚到，所以带上人最后翻动的时刻，服务端认得出是旧的，不会把排法改回去
  let pending = null;
  let sending = null;  // 已经发出去、还没存好的那一条
  let placeTimer = null;

  function send(url, values, leaving) {
    const body = new URLSearchParams(Object.assign({ csrf: document.body.dataset.csrf }, values));
    if (leaving && navigator.sendBeacon) return navigator.sendBeacon(url, body);
    return fetch(url, { method: "POST", body: body, keepalive: true }).catch(function () { /* 没存上就少记一次位置 */ });
  }

  function flushPlace(leaving) {
    clearTimeout(placeTimer);
    if (!pending) return;
    const sent = send("/ui/place", pending, leaving);
    pending = null;
    if (leaving) return;
    sending = sent;
    sent.then(function () { if (sending === sent) sending = null; });
  }

  function place(values) {
    // 换了排法，前一种的位置先存好，不能记到后一种名下
    if (pending && values.view && pending.view !== values.view) flushPlace(false);
    pending = Object.assign(pending || { course: document.body.dataset.course }, values, { when: Date.now() });
    clearTimeout(placeTimer);
    placeTimer = setTimeout(flushPlace, 800);
  }

  // 点站内的链接时先存好再走，不然首页打开得比存得早，写的还是前面那一个。没有要存的就不拦；最多等 0.3 秒，存不完也走。
  // 挂在 window 上：等页面自己的点击都处理完，拦下来另有安排的、开新窗口的、只在本页里跳的都不管
  const LEAVE_WAIT = 300;
  // 按下去就开始存，松手时多半已经存好了，感觉不到在等
  window.addEventListener("pointerdown", function (event) { if (event.target.closest && event.target.closest("a[href]")) flushPlace(false); });
  window.addEventListener("click", function (event) {
    const link = event.target.closest && event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.shiftKey || event.metaKey || event.altKey) return;
    if ((link.target && link.target !== "_self") || link.hasAttribute("download") || link.origin !== location.origin) return;
    if (link.hash && link.pathname === location.pathname && link.search === location.search) return;
    flushPlace(false);
    if (!sending) return;
    event.preventDefault();
    const leave = function () { location.href = link.href; };
    Promise.race([sending, new Promise(function (done) { setTimeout(done, LEAVE_WAIT); })]).then(leave);
  });

  function flag(name, on) { return send("/ui/flag", { name: name, on: on ? "1" : "0" }); }

  window.addEventListener("pagehide", function () { flushPlace(true); });
  document.addEventListener("visibilitychange", function () { if (document.hidden) flushPlace(true); });

  // ---------- 点击 ----------
  document.addEventListener("click", function (event) {
    const at = event.target;
    closePops(at.closest(".pop a, .pop button.item") ? null : at);

    const theme = at.closest("[data-set-theme]");
    if (theme) { setTheme(theme.dataset.setTheme, theme.dataset.kind); return; }
    const size = at.closest("[data-set-size]");
    if (size) { setSize(size.dataset.setSize); saveLooks({ size: size.dataset.setSize }); return; }
    const font = at.closest("[data-font-target]");
    if (font) { openFonts(font.dataset.fontTarget); return; }
    if (at.closest("[data-fonts-back]")) { showView("main"); return; }
    if (at.closest("[data-toast-close]")) { hideToast(); return; }

    const opener = at.closest("[data-dialog]");
    if (opener) {
      openDialog(document.getElementById(opener.dataset.dialog), opener);
      return;
    }
    const closer = at.closest("[data-close], dialog.flap a[href]");
    if (closer) {
      closer.closest("dialog").close();
      if (!closer.matches("a")) return;
    }
    if (at.tagName === "DIALOG" && at.open && outside(at, event)) { at.close(); return; }  // 点到背景
  });

  document.addEventListener("change", function (event) {
    const pref = event.target.closest("[data-pref]");
    if (pref) setFollow(pref.checked);
    const form = event.target.closest("form[data-auto-submit]");
    if (form) form.requestSubmit();
  });

  // ---------- 表单：确认、防重复提交 ----------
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
    if (form.hasAttribute("data-dismiss")) {
      event.preventDefault();
      dismiss(form);
      return;
    }
    const buttons = new Set(form.querySelectorAll("button:not([type=button]):not(:disabled)"));
    if (form.getAttribute("id")) {
      const escaped = form.getAttribute("id").replace(/["\\]/g, "\\$&");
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
      // 交上去只是存一个文件、页面不会换的（data-download），过一会儿让按钮能再点
      if (form.hasAttribute("data-download")) setTimeout(function () { release(button); }, 2000);
    });
  });

  // 出错后按「返回」回到这一页时（浏览器缓存的页面），恢复提交时变灰的按钮
  function release(button) {
    button.disabled = false;
    if (button.dataset.busy) button.textContent = button.dataset.submitting;
    delete button.dataset.submitting;
  }
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) document.querySelectorAll("button[data-submitting]").forEach(release);
  });

  // ---------- 正在做的事：做到哪了 ----------
  function showNow(data) {
    const box = $("#now");
    if (!box) return;
    $("span", box).textContent = data.now || "";
    box.classList.toggle("stop", Boolean(data.stop));
    if (data.href) box.href = data.href;
    box.hidden = !data.now || (document.body.classList.contains("home") && Boolean(data.course));  // 首页上，课的事写在书上
  }

  // 交出去的事做完了，不管现在在哪一页都弹一句结果；记在会话里，换了页面也不会漏
  const WATCH = "lec_watch";

  function watched() {
    const box = $("#now");
    const here = box && box.dataset.watch ? box.dataset.watch.split(" ") : [];
    let kept = [];
    try { kept = JSON.parse(sessionStorage.getItem(WATCH) || "[]"); } catch (error) { /* 读不到就只看这一页的 */ }
    return new Set(here.concat(kept).map(Number));
  }

  const watching = watched();

  function tellFinished(jobs) {
    const done = jobs.filter(function (job) { return watching.has(job.id) && !job.active; });
    jobs.forEach(function (job) {
      if (job.active && job.kind !== "qa" && job.kind !== "handoff_import") watching.add(job.id);
      else watching.delete(job.id);
    });
    try { sessionStorage.setItem(WATCH, JSON.stringify(Array.from(watching))); } catch (error) { /* 存不了就算了 */ }
    const told = done.filter(function (job) { return job.outcome; });
    if (told.length) toast(told[0].outcome, told.length > 1 ? "还有 " + (told.length - 1) + " 件也做完了，见处理记录" : "");
    return done.length > 0;
  }

  async function pollNow() {
    try {
      const response = await fetch("/api/jobs", { cache: "no-store" });
      if (response.ok) {
        const data = await response.json();
        showNow(data);
        data.finished = tellFinished(data.jobs);
        document.dispatchEvent(new CustomEvent("lec:jobs", { detail: data }));
      }
    } catch (error) {  // 软件暂时没回应，下次再问
      document.dispatchEvent(new CustomEvent("lec:jobs-lost"));
    }
    setTimeout(pollNow, 5000);
  }
  setTimeout(pollNow, watching.size ? 1500 : 5000);

  cutWords();
  syncTheme();
  window.lec = { toast: toast, remember: remember, closeTop: closeTop, closers: closers, cutWords: cutWords, math: math, place: place, flag: flag };
})();
