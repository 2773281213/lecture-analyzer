// 几类页面公用的行为：听原话、看出处、看课件图片、选文件；抽屉、弹窗、菜单、提示条、表单在 shell.js 里。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));

  // ---------- 听原话：<button data-hear="讲的编号" data-t="毫秒"> 点开小窗，前后几句一起看，能从这一句开始放 ----------
  const dock = $("#dock");
  const audio = $("[data-dock-audio]", dock);
  const play = $("[data-dock-play]", dock);
  let opener = null;

  function clock(ms) {
    const all = Math.floor(ms / 1000);
    const two = function (n) { return String(n).padStart(2, "0"); };
    const hours = Math.floor(all / 3600);
    const minutes = Math.floor(all / 60) % 60;
    return hours ? hours + ":" + two(minutes) + ":" + two(all % 60) : minutes + ":" + two(all % 60);
  }

  function lineRow(line) {
    const row = document.createElement("p");
    row.className = "ln" + (line[2] ? " on" : "");
    const time = document.createElement("span");
    time.className = "n";
    time.textContent = clock(line[0]);
    const text = document.createElement("span");
    text.textContent = line[1];
    row.append(time, text);
    return row;
  }

  function closeDock() {
    if (dock.hidden) return false;
    dock.hidden = true;
    audio.pause();
    if (opener) opener.focus();
    return true;
  }

  async function hear(button) {
    let data;
    try {
      const response = await fetch("/api/lectures/" + button.dataset.hear + "/around?t=" + button.dataset.t);
      if (!response.ok) throw new Error(String(response.status));
      data = await response.json();
    } catch (error) {
      window.lec.toast("没有读到这一段，稍后再试");
      return;
    }
    if (!dock.contains(button)) opener = button;
    audio.pause();
    $("[data-dock-title]", dock).textContent = "第 " + data.seq + " 讲 " + clock(+button.dataset.t);
    const box = $("[data-dock-lines]", dock);
    box.replaceChildren.apply(box, data.lines.map(lineRow));
    const link = $("[data-dock-open]", dock);
    link.hidden = false;
    link.href = "/lectures/" + button.dataset.hear + "?t=" + button.dataset.t;
    link.textContent = "从这里打开第 " + data.seq + " 讲";
    play.hidden = !data.media;  // 录音文件被移走时只看文字
    $("[data-dock-none]", dock).hidden = Boolean(data.media);
    if (data.media) {
      audio.src = data.media.url;
      audio.dataset.start = data.media.start;
    }
    dock.hidden = false;
    const hit = $(".ln.on", box);
    box.scrollTop = hit ? hit.offsetTop - box.offsetTop - box.clientHeight / 3 : 0;
    (data.media ? play : $("[data-dock-close]", dock)).focus();
    if (data.media && button.hasAttribute("data-play")) play.click();  // 「听这一句」：打开就放
  }

  // ---------- 出处：<button data-cite="L3 S10-S12;M16 P27" data-quote="核对时认定的依据">，点一下在那一条下面展开课内原句 ----------
  function placeRow(place) {
    const box = document.createElement("section");
    box.className = "place";
    const head = document.createElement("header");
    const title = document.createElement("b");
    title.textContent = place.title;
    head.append(title);
    if (place.lecture_id) {
      const more = document.createElement("button");
      more.type = "button";
      more.className = "link";
      more.dataset.hear = place.lecture_id;
      more.dataset.t = place.t;
      more.textContent = place.media ? "听这一段" : "看前后几句";
      head.append(more);
    } else {
      const link = document.createElement("a");
      link.className = "link";
      link.href = "/materials/" + place.material_id;
      link.textContent = "打开这份课件";
      head.append(link);
    }
    box.append(head);
    if (place.lines) place.lines.forEach(function (line) { box.append(lineRow(line)); });
    else {
      const text = document.createElement("div");
      text.className = "prose";
      text.innerHTML = place.html;  // 服务端渲染好的课件文字，已经转义过
      box.append(text);
    }
    return box;
  }

  async function cite(button) {
    const host = button.closest("li, td, th") || button.closest("p, blockquote, pre, h2") || button.parentElement;
    const inside = host.matches("li, td, th");
    const old = inside ? $(":scope > .proof", host) : host.nextElementSibling && host.nextElementSibling.matches(".proof") ? host.nextElementSibling : null;
    const again = old && old.dataset.of === button.dataset.cite;
    if (old) old.remove();
    $$('.cite[aria-expanded="true"]', host).forEach(function (item) { item.setAttribute("aria-expanded", "false"); });
    if (again) return;  // 再点一下收起来
    let data;
    try {
      const query = new URLSearchParams({ at: button.dataset.cite, quote: button.dataset.quote || "" });
      const response = await fetch("/api/courses/" + document.body.dataset.course + "/cite?" + query);
      data = await response.json();
      if (!response.ok) throw new Error(data.error);
    } catch (error) {
      window.lec.toast("没有读到这个出处，录音转的文字或课件可能换过");
      return;
    }
    const box = document.createElement("div");
    box.className = "proof";
    box.dataset.of = button.dataset.cite;
    box.append.apply(box, data.places.map(placeRow));
    if (inside) host.append(box); else host.after(box);
    button.setAttribute("aria-expanded", "true");
    window.lec.math(box);
    box.scrollIntoView({ block: "nearest" });
  }

  function showPlaying() {
    play.classList.toggle("on", !audio.paused);
    play.setAttribute("aria-label", audio.paused ? "播放" : "暂停");
  }

  play.addEventListener("click", function () {
    if (!audio.paused) { audio.pause(); return; }
    if (audio.dataset.start) {  // 第一次点：从这一句开始；暂停后再点接着放
      audio.currentTime = +audio.dataset.start;
      delete audio.dataset.start;
    }
    audio.play().catch(function () { window.lec.toast("放不出来，录音文件可能被移动过"); });
  });
  audio.addEventListener("play", showPlaying);
  audio.addEventListener("pause", showPlaying);
  dock.dataset.trap = "";
  window.lec.closers.unshift(closeDock);
  window.lec.hear = hear;  // 看重点的快捷键 O 也用
  window.lec.closeDock = closeDock;

  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-hear]");
    const source = event.target.closest("[data-cite]");
    if (button) hear(button);
    else if (source) cite(source);
    else if (event.target.closest("[data-dock-close]")) closeDock();
  });

  // ---------- 课件图片：<a class="page-link" data-pages> 在本页翻着看，按住 Ctrl 点仍在新窗口打开 ----------
  // 一大串链接共用一份图片时，图片写在外层的 data-page-set 上，链接只写自己是第几张（data-page-at，从 0 数）
  const viewer = $("#page-viewer");
  if (viewer) {
    const image = $("[data-page-image]", viewer);
    const none = $("[data-page-none]", viewer);
    let pages = [];
    let at = 0;
    const showPage = function (index) {
      at = Math.min(pages.length - 1, Math.max(0, index));
      image.hidden = false;
      none.hidden = true;
      image.alt = pages[at].label;
      image.src = pages[at].url;
      $("#page-title").textContent = pages[at].label;
      $("[data-page-count]", viewer).textContent = (at + 1) + " / " + pages.length;
      $$("[data-page-turn]", viewer).forEach(function (button) { button.disabled = !pages[at + Number(button.dataset.pageTurn)]; });
    };
    image.addEventListener("error", function () { image.hidden = true; none.hidden = false; });
    document.addEventListener("click", function (event) {
      const link = event.target.closest("a[data-pages], a[data-page-at]");
      const turn = event.target.closest("[data-page-turn]");
      if (turn) showPage(at + Number(turn.dataset.pageTurn));
      if (!link || event.ctrlKey || event.metaKey) return;
      event.preventDefault();
      pages = JSON.parse(link.dataset.pages || link.closest("[data-page-set]").dataset.pageSet);
      showPage(Number(link.dataset.pageAt || 0));
      viewer.showModal();
    });
    viewer.addEventListener("keydown", function (event) {
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") showPage(at + (event.key === "ArrowLeft" ? -1 : 1));
    });
  }

  // 「清掉日期」和日期框同名，交上去的要是空的那个
  document.addEventListener("click", function (event) {
    const clear = event.target.closest("[data-clear-date]");
    if (clear) $("input[type=date]", clear.form).disabled = true;
  });

  // ---------- 打印小窗（_print.html），看重点、一节课、问问题、考前报告共用：选的临时套到页面上，印完恢复 ----------
  // sheet 是印出来的那一块。show(选的) 由各页写：不印的藏起来，返回印几个；没打开小窗、直接按 Ctrl+P 时选的是 null。
  // forWord(选的, 表单) 在选项变了时叫一次，返回 Word 里能不能也只存这一部分；不能的，实心按钮换成「直接打印」；
  // 选的这一部分里什么都没有时返回 null，小窗里当场写明，按钮变灰。
  // done 是印完以后还要恢复的。
  // 按钮上写 data-print-part="那一节的编号"，打开小窗时就选好那一节；写成空的就是选回全部。
  window.lec.printing = function (sheet, show, forWord, done) {
    const form = $("[data-print-form]");
    const parts = $("[data-print-parts]", form || document);
    let picked = null;
    const read = function () {
      const which = $("[name=which]:checked", form);
      const said = $("input[type=checkbox][name=said]", form);  // 同名的还有一个藏着的，没勾时交「0」
      return { which: which ? which.value : "all", part: parts ? parts.selectedOptions[0].dataset.part || "" : "",
        said: !said || said.checked, size: form.elements.size.value };
    };
    const prepare = function () {
      document.body.classList.toggle("no-said", Boolean(picked) && !picked.said);
      if (picked && picked.size) sheet.style.setProperty("--print-size", picked.size + "pt");
      return show(picked);
    };
    const restore = function () {
      picked = null;
      document.body.classList.remove("no-said");
      sheet.style.removeProperty("--print-size");
      if (done) done();
    };
    if (form) {
      const word = $("[data-word]", form);
      const direct = $("[data-print]", form);
      const sync = function () {
        const answer = forWord(read(), form);
        const able = answer !== false;
        const empty = answer === null;  // 底下的提示条会被小窗挡住，所以写在小窗里，几个按钮一起变灰
        $("[data-word-note]", form).hidden = able || !word;
        $("[data-empty-note]", form).hidden = !empty;
        $$("[data-word], [data-print]", form).forEach(function (button) { button.disabled = empty; });
        $$("[data-others]", form).forEach(function (box) { box.inert = empty; });
        if (!word) return;
        word.textContent = able ? "存成 Word" : "存整份 Word";
        [[word, able], [direct, !able]].forEach(function (pair) {
          pair[0].classList.toggle("go", pair[1]);
          pair[0].classList.toggle("line", !pair[1]);
        });
      };
      form.addEventListener("change", sync);
      sync();
      document.addEventListener("click", function (event) {
        const from = event.target.closest("[data-print-part]");
        if (!from || !parts) return;
        const wanted = from.dataset.printPart;
        parts.selectedIndex = Math.max(0, Array.from(parts.options).findIndex((option) => (option.dataset.part || "") === wanted));
        if (wanted) parts.closest("details").open = true;
        sync();
      });
      $("[data-print]", form).addEventListener("click", function () {
        picked = read();
        form.closest("dialog").close();
        if (prepare()) window.print();
        else { window.lec.toast("这一部分没有内容可以印"); restore(); }
      });
    }
    window.addEventListener("beforeprint", prepare);
    window.addEventListener("afterprint", restore);
  };

  // ---------- 「显示出处」（考前报告、提问）：记在 Cookie lec_evidence，服务端直出到 <html data-show-evidence> ----------
  document.addEventListener("click", function (event) {
    if (!event.target.closest("[data-evidence-toggle]")) return;
    const on = document.documentElement.toggleAttribute("data-show-evidence");
    window.lec.remember("lec_evidence", on ? "1" : "0");
    $$("[data-evidence-toggle]").forEach(function (button) { button.setAttribute("aria-pressed", on ? "true" : "false"); });
  });

  // ---------- 展开收起：<button data-toggle="编号"> ----------
  function toggleBox(id, open) {
    const box = document.getElementById(id);
    if (!box) return;
    const show = open === undefined ? box.hidden : open;
    box.hidden = !show;
    $$('[data-toggle="' + id + '"][aria-expanded]').forEach(function (button) {
      button.setAttribute("aria-expanded", show ? "true" : "false");
    });
    if (!show) return;
    box.scrollIntoView({ block: "nearest" });
    const first = $("textarea, input:not([type=hidden]), select", box);
    if (first) first.focus({ preventScroll: true });
  }

  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-toggle]");
    if (!button) return;
    toggleBox(button.dataset.toggle);
    const opener = $('[data-toggle="' + button.dataset.toggle + '"][aria-expanded]');
    if (opener && button !== opener) opener.focus();
  });

  // ---------- 选文件：桌面程序里用系统的对话框 ----------
  function nativeApi() { return window.pywebview && window.pywebview.api ? window.pywebview.api : null; }
  function markNative() { if (nativeApi()) document.body.classList.add("has-native"); }
  window.addEventListener("pywebviewready", markNative);
  markNative();

  // 打开书库、配置文件所在的文件夹（只有桌面程序有这个按钮）
  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-open-path]");
    if (button && nativeApi()) nativeApi().open_path(button.dataset.openPath);
  });

  // ---------- 带 # 打开折叠里的内容：先展开，再滚过去；是输入框就聚焦并亮一下（页面写上 data-reveal 才有） ----------
  function reveal() {
    let target = null;
    try { target = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1))); } catch (error) { return; }
    if (!target) return;
    for (let box = target.closest("details:not([open])"); box; box = box.parentElement && box.parentElement.closest("details:not([open])")) box.open = true;
    if (target.id.indexOf("-f-") > 0) {
      target.classList.add("is-field-error");
      setTimeout(function () { target.classList.remove("is-field-error"); }, 3000);
    }
    if (target.matches("input, select, textarea, button")) target.focus({ preventScroll: true });
    target.scrollIntoView({ block: target.matches("input, select, textarea") ? "center" : "start" });
  }
  if ($("[data-reveal]")) {
    window.addEventListener("hashchange", reveal);
    document.addEventListener("click", function (event) {  // 再点同一个链接时没有 hashchange
      if (event.target.closest('a[href^="#"]')) setTimeout(reveal, 0);
    });
    reveal();
  }

  async function pickFiles(button) {
    const api = nativeApi();
    const box = document.getElementById(button.dataset.target);
    if (!api || !box) return;
    const found = await api.pick(button.dataset.pick, button.dataset.types || "");
    if (!found || !found.length) return;
    const before = button.dataset.pick === "file" ? "" : box.value.trim();
    box.value = (before ? before + "\n" : "") + found.join("\n");
    box.dispatchEvent(new Event("input", { bubbles: true }));
  }

  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-pick]");
    if (button) pickFiles(button);
    const twice = event.target.closest("[data-check-duplicates]");
    if (twice) $$("input[data-duplicate]", twice.form).forEach(function (box) { box.checked = true; });
  });

  // 表头的全选框和下面的一致
  document.addEventListener("change", function (event) {
    const all = event.target.closest("[data-check-all]");
    if (all) {
      $$('input[name="' + all.dataset.checkAll + '"]', all.form).forEach(function (box) { box.checked = all.checked; });
    } else if (event.target.form && $("[data-check-all]", event.target.form)) {
      const head = $("[data-check-all]", event.target.form);
      const boxes = $$('input[name="' + head.dataset.checkAll + '"]', event.target.form);
      head.checked = boxes.every(function (box) { return box.checked; });
      head.indeterminate = !head.checked && boxes.some(function (box) { return box.checked; });
    }
  });

  document.addEventListener("input", function (event) {
    if (event.target.form && event.target.form.method === "post") event.target.form.dataset.dirty = "1";
  });

  $$("dialog[data-open]").forEach(function (dialog) { dialog.showModal(); });
})();
