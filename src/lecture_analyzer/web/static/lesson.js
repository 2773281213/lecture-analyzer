// 每节课、考试、课件、加录音、核对分讲、课程设置、一节课里的表单：选文件、换页、找一讲、边改边说清楚。
// 选文件的按钮（data-pick）、展开收起（data-toggle）在 ui.js；一节课的播放在 reader.js，换着看在 lecture.js。
(function () {
  "use strict";
  const $ = (selector, from) => (from || document).querySelector(selector);
  const $$ = (selector, from) => Array.from((from || document).querySelectorAll(selector));
  const root = document.documentElement;

  // ---------- 选好的文件：框里每行一个路径，桌面程序里不给人看路径，只列文件名，能一个个去掉 ----------
  const paths = function (box) { return box.value.split("\n").map(function (line) { return line.trim(); }).filter(Boolean); };

  function listChosen(box, list) {
    const rows = paths(box);
    list.hidden = !rows.length;
    list.replaceChildren.apply(list, rows.map(function (path, at) {
      const row = document.createElement("li"), name = document.createElement("span"), gone = document.createElement("button");
      name.textContent = path.replace(/^"|"$/g, "").split(/[\\/]/).pop();
      name.title = path;
      gone.type = "button";
      gone.className = "x";
      gone.textContent = "×";
      gone.setAttribute("aria-label", "不要「" + name.textContent + "」");
      gone.addEventListener("click", function () {
        box.value = rows.filter(function (_, index) { return index !== at; }).join("\n");
        box.dispatchEvent(new Event("input", { bubbles: true }));
      });
      row.append(name, gone);
      return row;
    }));
    return rows.length;
  }

  $$("[data-picker]").forEach(function (picker) {
    const box = $("textarea", picker), list = $("[data-chosen]", picker);
    box.addEventListener("input", function () { listChosen(box, list); });
    if (picker.hasAttribute("data-required")) {  // 桌面程序里框是藏着的，浏览器自带的「请填写」弹不出来，自己说
      box.form.addEventListener("submit", function (event) {
        if (paths(box).length) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        window.lec.toast("先选文件");
      }, true);
    }
  });

  // ---------- 重做：选了会换掉现在笔记的那几种，交之前先问一句；只做没做完的、只重新导出文件不用问 ----------
  $$("form.redo[data-ask]").forEach(function (form) {
    form.addEventListener("change", function () {
      const force = $("[name=force]:checked", form).value;
      if (force && force !== "book") form.dataset.confirm = form.dataset.ask;
      else delete form.dataset.confirm;
    });
  });

  // ---------- 新开一门课：有没有现场翻译，写在折着的那一行上；老师只说翻译成的那种话时，就不算有翻译 ----------
  const like = $("[data-like]");
  if (like) {
    const form = like.closest("form") || $("#course-form"), to = form.elements.interpreted_to, usual = to.value;
    const spoken = function () { return Array.from(form.elements).filter((item) => item.name === "teaching" && item.checked); };
    const words = function () { return spoken().map((item) => item.parentElement.textContent.trim()).join("、"); };
    const first = words();
    let chosen = false;  // 自己选过有没有翻译，就不替他改了
    document.addEventListener("change", function (event) {
      const item = event.target;
      if (item.form !== form) return;
      if (item === to) chosen = true;
      else if (item.name !== "teaching") return;
      if (!chosen) to.value = spoken().some((one) => one.value !== usual) ? usual : "";
      const same = words() === first && to.value === usual;
      like.textContent = to.value ? (same ? like.dataset.like : "") + words() + "，现场" + to.selectedOptions[0].textContent : "";
    });
  }

  // ---------- 课程设置：封面点一下就在后台换，正在写的课名和要求不动；书脊、「换一本」里的小封面当场跟着变 ----------
  const covers = $("form.covers");
  if (covers) {
    let kept = covers.elements.cover.value;
    let saving = Promise.resolve();  // 一个一个存：连着点几张，最后一张一定最后到
    const wear = function (cover) {
      const small = $("#flap-swap [aria-current] .mini");
      document.body.dataset.cover = cover;
      if (small) small.dataset.cover = cover;
      $$(".spine .foot-art use, #flap-swap [aria-current] .mini use").forEach(function (art) {
        art.setAttribute("href", art.getAttribute("href").replace(/#.*$/, "#cover-" + cover));
      });
    };
    covers.addEventListener("change", function () {
      const cover = covers.elements.cover.value, body = new URLSearchParams(new FormData(covers));
      wear(cover);
      saving = saving.then(async function () {
        const response = await fetch(covers.action, { method: "POST", body: body }).catch(function () { return null; });
        if (response && response.ok) { kept = cover; return; }
        if (covers.elements.cover.value !== cover) return;  // 又点了别的，看那一张存没存上
        covers.elements.cover.value = kept;
        wear(kept);
        window.lec.toast("封面没有换上，过一会儿再试", "可能是磁盘满了");
      });
    });
  }

  // 正在整理录音时课名先不让改；做完了不用刷新就能改
  const waiting = $("#name-wait");
  if (waiting) {
    document.addEventListener("lec:jobs", function (event) {
      const mine = event.detail.jobs.some(function (job) { return job.kind === "run" && job.state === "running" && String(job.course) === document.body.dataset.course; });
      $("#course-form [name=name]").disabled = mine;
      waiting.hidden = !mine;
    });
  }

  // ---------- 加录音：挑哪门课，选录音；一个文件直接加，几个文件先分讲再核对 ----------
  const adding = $("form[data-add]");
  if (adding) {
    const box = $("[name=paths]", adding), button = $("[data-add-button]", adding), plainText = button.textContent;
    const seq = $("[name=seq]", adding), name = $("[name=name]", adding);
    const sync = function () {
      const picked = $("[name=course]:checked", adding), fresh = picked.value === "new";
      const count = listChosen(box, $("[data-chosen]", adding)), many = count > 1 && $("[name=split]:checked", adding).value === "1";
      $$("[data-new-book]", adding).forEach(function (item) { item.hidden = !fresh; });
      $$("[data-only-for]", adding).forEach(function (item) { item.hidden = item.dataset.onlyFor !== picked.value; });
      name.required = fresh;
      adding.action = many ? picked.dataset.many : picked.dataset.one;
      $("[data-before]", adding).hidden = count > 0;
      $("[data-after]", adding).hidden = !count;
      $("[data-chosen-title]", adding).textContent = count > 1 ? "选好了 " + count + " 个" : "选好了";
      $("[data-start]", adding).classList.toggle("ready", count > 0);
      $("[data-many-files]", adding).hidden = count < 2;
      $$("[data-one-lecture]", adding).forEach(function (field) {
        field.hidden = many;
        $$("input, textarea", field).forEach(function (input) { input.disabled = many; });
      });
      button.textContent = many ? button.dataset.manyText : plainText;
      return count;
    };
    adding.addEventListener("input", sync);
    adding.addEventListener("change", function (event) {
      if (event.target.name === "course") {
        seq.value = event.target.dataset.next;
        if (event.target.value === "new") setTimeout(function () { name.focus(); }, 0);
      }
      sync();
    });
    adding.addEventListener("submit", function (event) {
      if (sync()) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      window.lec.toast("先选录音");
    }, true);
    seq.value = $("[name=course]:checked", adding).dataset.next;
    sync();
  }

  // ---------- 一门课里的三页：每节课、考试、课件 ----------
  const course = $("main[data-watch]");
  if (course && window.lecPanel) {
    const TITLES = { chapters: "每节课", "exam-plan": "考试", materials: "课件" };
    const name = document.title.split(" · ").pop();

    const showPanel = function (event) {
      const at = location.hash.slice(1);
      if (window.lecMoved[at]) { location.replace(window.lecMoved[at]); return; }
      if (/^k-\d+$/.test(at)) { location.replace(location.pathname + "/review#" + at); return; }
      const panel = window.lecPanel(at), moved = root.dataset.panel !== panel;
      root.dataset.panel = panel;
      document.title = TITLES[panel] + " · " + name;
      // 考试和课件是从「更多」进去的，书脊上亮「更多」
      const lessons = $(".spine li a[href$='" + location.pathname + "']"), more = $(".spine [data-dialog=flap-more]");
      if (lessons) lessons.toggleAttribute("aria-current", panel === "chapters");
      if (lessons && panel === "chapters") lessons.setAttribute("aria-current", "page");
      if (more) panel === "chapters" ? more.removeAttribute("aria-current") : more.setAttribute("aria-current", "true");
      const box = at === "import-material" && $("#import-material");
      if (box && box.hidden) $("[data-toggle=import-material]").click();
      const target = at && document.getElementById(at);
      const fold = target && target.closest("details:not([open])");
      if (fold) fold.open = true;
      if (["analysis", "report", "plan-rule-suggestions", "phantom-other", "exam-plan-rules"].includes(at) || /^lec-/.test(at)) {
        if (target) target.scrollIntoView({ block: "start" });
      } else if (moved || event) course.scrollTop = 0;
    };
    window.addEventListener("hashchange", showPanel);
    showPanel();

    // 填考试日期：在后台存，下面正在改的分数不动；写着日期的几处当场换
    const day = $("#exam-day form");
    day.addEventListener("submit", async function (event) {
      event.preventDefault();
      event.stopPropagation();
      const box = $("[type=date]", day);
      const body = new URLSearchParams(new FormData(day, event.submitter));
      box.disabled = false;  // 点「清掉」时 ui.js 把它停用了，交上去的才是空的
      const response = await fetch(day.action, { method: "POST", headers: { Accept: "application/json" }, body: body }).catch(function () { return null; });
      if (!response || !response.ok) { window.lec.toast("考试日期没有存上，再试一次"); return; }
      const now = await response.json(), left = document.createElement("span"), shown = $(".exam-day .big");
      left.textContent = now.left;
      shown.replaceChildren(now.day, left);
      shown.hidden = !now.value;
      $$(".exam-day .note, [data-no-day]").forEach(function (line) { line.hidden = Boolean(now.value); });
      $(".exam-day [data-dialog]").textContent = now.value ? "改日期" : "填考试日期";
      box.value = box.defaultValue = now.value;
      $("[data-clear-date]", day).hidden = !now.value;
      $("[data-close]", day).textContent = now.value ? "不改了" : "先不填";
      [["#flap-more a[href$='#exam-plan'] .state", now.menu], ["#flap-swap [aria-current] .state", now.note]].forEach(function (pair) {
        const slot = $(pair[0]);
        if (slot) slot.textContent = pair[1];
      });
      day.closest("dialog").close();
      window.lec.toast(now.message);
    });

    // 找一讲：写数字就按第几讲找，写字就在标题、日期、标签里找；和「只看这几讲」一起起作用
    let only = "";
    const applyOnly = function () {
      const button = $("[data-only]"), find = $("[data-find-lecture]");
      if (!button) only = "";
      const word = find ? find.value.trim().toLowerCase().replace(/^第|讲$/g, "").trim() : "";
      let shown = 0;
      $$(".chapters > li").forEach(function (row) {
        const number = $(".n", row).textContent.trim();
        const hit = !word || (/^\d+$/.test(word) ? number === word || $(".t", row).textContent.includes(word) : row.textContent.toLowerCase().includes(word));
        row.hidden = !hit || (Boolean(only) && row.dataset.state !== only);
        shown += row.hidden ? 0 : 1;
      });
      const none = $("[data-none]");
      if (none) none.hidden = shown > 0;
      if (button) {
        button.setAttribute("aria-pressed", only ? "true" : "false");
        button.dataset.text = button.dataset.text || button.textContent;
        button.textContent = only ? "看全部" : button.dataset.text;
      }
    };
    document.addEventListener("input", function (event) { if (event.target.matches("[data-find-lecture]")) applyOnly(); });
    document.addEventListener("click", function (event) {
      const button = event.target.closest("[data-only]");
      if (!button) return;
      only = only ? "" : button.dataset.only;
      applyOnly();
    });

    // 正在整理：每次问到新进度，只换会变的几块，正在填的表单不动
    let seen = "";
    const busy = function (part) { return part.contains(document.activeElement) && $("input:checked", part); };
    document.addEventListener("lec:jobs", async function (event) {
      const mine = event.detail.jobs.filter(function (job) { return job.active; });
      const now = JSON.stringify(mine.map(function (job) { return [job.id, job.state, job.progress]; }));
      const first = !seen;
      if (now === seen && !event.detail.finished) return;
      seen = now;
      if (first && !event.detail.finished && !course.dataset.watch) return;
      const response = await fetch(location.pathname + location.search, { cache: "no-store" });
      if (!response.ok) return;
      const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
      $$("[data-live]").forEach(function (part) {
        const next = $('[data-live="' + part.dataset.live + '"]', fresh);
        if (!next || busy(part) || next.innerHTML === part.innerHTML) return;
        const at = part.contains(document.activeElement) ? document.activeElement.textContent : null;
        part.innerHTML = next.innerHTML;
        const same = at && $$("a, button, summary", part).find(function (item) { return item.textContent === at; });
        if (same) same.focus();
      });
      applyOnly();
      // 考试说明找到了：表格整块都变了，没在填的话重新打开这一页
      const found = $("#analysis", fresh);
      if (event.detail.finished && found && !$("form[data-dirty]") && !$("dialog[open]") && root.dataset.panel === "exam-plan") location.reload();
    });
  }

  // ---------- 考试 › 各章占多少分 ----------
  // 一行是「从哪一章到哪一章，占多少」，最后一行固定是其余各章，占剩下的。交上去的还是书库里那几样：
  // 每一段的名字、范围、百分之几，和每一章算在哪一段。没动过就原样交回去（「前六章」这样的名字、不连着的几章都不变），动过才重算。
  function weightRows(form, paperTotal) {
    const list = $('[data-plan-list="cw"]', form), rest = $("[data-rest]", list);
    const owners = $$('input[name="ch_group"]', form), note = $("[data-weights-note]", form), units = $("[data-units]", form);
    const get = (row, name) => $('[name="cw_' + name + '"]', row);
    const rows = () => $$("[data-span]", list);
    const share = (row) => $("[data-share]", row);
    const chaptersOf = (row) => row.dataset.chapters.split(" ").filter(Boolean).map(Number);
    const tidy = (value) => String(Math.round(value * 100) / 100);
    const number = (text) => { const value = Number(String(text).trim()); return isFinite(value) && value > 0 ? value : 0; };
    const range = (from, to) => from === to ? "第 " + from + " 章" : "第 " + from + " 到 " + to + " 章";
    let total = paperTotal(), next = 1, moved = false;
    // 百分之几换成分数：存的时候只留两位小数，差那一点点的按整分、半分写（33.33% × 90 是 30 分）
    function inPoints(percent) {
      const value = percent * total / 100, near = Math.round(value * 2) / 2;
      return Math.abs(value - near) <= total * .00011 ? near : value;
    }
    // 知道总分、又都是整的分数，就按分数写；不知道总分只能写百分之几
    let points = total > 0 && rows().every((row) => Number.isInteger(inPoints(number(get(row, "percent").value)) * 2));

    function words(numbers) {  // [1, 2, 3, 5] → 第 1 到 3 章、第 5 章
      const runs = [];
      numbers.forEach(function (n) {
        const last = runs[runs.length - 1];
        if (last && last[1] === n - 1) last[1] = n; else runs.push([n, n]);
      });
      return runs.map((run) => range(run[0], run[1])).join("、");
    }

    // 这几章一共几个考点
    function count(numbers) { return "共 " + numbers.reduce((sum, n) => sum + Number(owners[n - 1].dataset.points), 0) + " 个考点"; }

    function paint() {  // 换了单位、总分变了：把百分之几重新写成现在的单位
      units.hidden = !total;
      $$("[data-unit]", units).forEach((button) => button.setAttribute("aria-pressed", String((button.dataset.unit === "points") === points)));
      rows().forEach(function (row) {
        const percent = number(get(row, "percent").value);
        share(row).value = percent ? tidy(points ? inPoints(percent) : percent) : "";
      });
      $$("[data-unit-name]", list).forEach(function (name) { name.textContent = points ? "分" : "%"; });
    }

    // 哪里不对：[写什么, 该改哪一格, 是不是只是还没填]。还没填的不急着说，点「存好」时浏览器会指出来
    function problem(spans, left, uncovered) {
      const taken = new Set();
      for (const row of spans) {
        const mine = chaptersOf(row), twice = mine.filter((n) => taken.has(n));
        if (!mine.length) return ["还有一行没选是哪几章", $("[data-from]", row), true];
        if (twice.length) return [words(twice) + "选了两次", $("[data-from]", row)];
        if (!number(share(row).value)) return ["还有一行没填占多少", share(row), true];
        mine.forEach((n) => taken.add(n));
      }
      const last = spans.length && share(spans[spans.length - 1]);
      if (left < 0) return ["加起来多了 " + tidy(-left) + (points ? " 分" : "%"), last];
      if (!left && uncovered.length) return [words(uncovered) + "还没有算进去。把上面的减一点，剩下的就是它们的", last];
      return null;
    }

    function update() {
      const spans = rows(), full = points ? total : 100;
      if (moved) spans.forEach(function (row) { get(row, "percent").value = share(row).dataset.typed ? tidy(number(share(row).value) / full * 100) : get(row, "percent").value; });
      const covered = new Set(spans.flatMap(chaptersOf)), uncovered = owners.map((_, i) => i + 1).filter((n) => !covered.has(n));
      let left = Math.round((full - spans.reduce((sum, row) => sum + number(share(row).value), 0)) * 100) / 100;
      const percents = spans.reduce((sum, row) => sum + number(get(row, "percent").value), 0);
      if (moved) {
        const wanted = spans.length > 0 && left > 0;
        // 三段各 30 分、总分 90：各是 33.33%，加起来差一点点，补在最后一段上
        if (!left && spans.length) { const end = get(spans[spans.length - 1], "percent"); end.value = tidy(number(end.value) + 100 - percents); }
        get(rest, "name").value = wanted ? get(rest, "name").defaultValue || "其余章节" : "";
        get(rest, "range").value = wanted ? "rest" : "";
        get(rest, "percent").value = wanted ? tidy(100 - percents) : "";
        owners.forEach(function (owner, i) {
          const row = spans.find((item) => chaptersOf(item).includes(i + 1));
          owner.value = row ? get(row, "id").value : wanted ? get(rest, "id").value : "";
        });
      }
      const inUse = Boolean(get(rest, "name").value), kept = number(get(rest, "percent").value);
      rest.hidden = !inUse;
      $("[data-rest-clear]", rest).hidden = spans.length > 0;
      $("[data-rest-chapters]", rest).textContent = uncovered.length ? words(uncovered) + "，" + count(uncovered) : owners.length ? "现在没有，以后新分出来的章算在这里" : "";
      $("[data-rest-share]", rest).textContent = kept ? "占剩下的 " + (points ? tidy(inPoints(kept)) + " 分" : tidy(kept) + "%") : "";
      spans.forEach(function (row) {
        const line = $("[data-span-points]", row), mine = chaptersOf(row);
        if (line) line.textContent = mine.length ? count(mine) : "";
      });
      const wrong = owners.length ? problem(spans, left, uncovered) : null;
      $$("input, select", list).forEach((item) => item.setCustomValidity(""));
      if (wrong && moved && wrong[1]) wrong[1].setCustomValidity(wrong[0]);
      note.hidden = !(wrong && moved && !wrong[2]);
      note.textContent = wrong ? wrong[0] + "。" : "";
    }

    function change() { moved = true; form.dataset.dirty = "1"; update(); }

    function picked(row, select) {
      const from = $("[data-from]", row), to = $("[data-to]", row);
      if (!select.value) { from.value = to.value = ""; }
      else if (!from.value || !to.value || +to.value < +from.value) (select === from ? to : from).value = select.value;
      const first = +from.value, last = +to.value, mine = [];
      for (let n = first; n && n <= last; n += 1) mine.push(n);
      row.dataset.chapters = mine.join(" ");
      get(row, "name").value = first ? range(first, last) : "";
      get(row, "range").value = !first ? "" : first === last ? String(first) : first + "-" + last;
      change();
    }

    list.addEventListener("change", function (event) {
      if (event.target.matches("[data-from], [data-to]")) picked(event.target.closest("[data-span]"), event.target);
    });
    list.addEventListener("input", function (event) {
      if (event.target.matches("[data-share]")) { event.target.dataset.typed = "1"; change(); }
    });
    form.addEventListener("click", function (event) {
      const unit = event.target.closest("[data-unit]"), again = event.target.closest("[data-repick]");
      if (unit) { points = unit.dataset.unit === "points"; $$("[data-share]", list).forEach((item) => { delete item.dataset.typed; }); paint(); update(); }
      if (again) {
        const row = again.closest("[data-span]");
        again.parentElement.remove();
        $(".span-pick", row).hidden = false;
        $("[data-from]", row).focus();
        picked(row, $("[data-from]", row));
      }
      if (event.target.closest("[data-rest-clear]")) change();
    });
    paint();
    update();
    return {
      change: change,
      // 新加的一行：先放上还没算进去的第一章；「其余各章」一直排在最后
      add: function (row) {
        const covered = new Set(rows().flatMap(chaptersOf));
        get(row, "id").value = "n" + next++;
        if (rest === list.lastElementChild) rest.before(row); else list.append(row);
        $("[data-unit-name]", row).textContent = points ? "分" : "%";
        const free = owners.findIndex((_, i) => !covered.has(i + 1)) + 1, from = $("[data-from]", row);
        from.value = $("[data-to]", row).value = free || "";
        picked(row, from);
        from.focus();
      },
      retotal: function () {
        const now = paperTotal();
        if (now === total) return;
        points = now > 0 && (points || !total);
        total = now;
        $$("[data-share]", list).forEach((item) => { delete item.dataset.typed; });
        paint();
        update();
      },
    };
  }

  // ---------- 考试：题型、答题要求这些加一行、删一行 ----------
  (function () {
    var container = document.getElementById("plan-edit");
    var form = container ? container.querySelector("form.plan-form") : null;
    if (!form) return;
    var focusSelectors = {
      qt: 'input[name="qt_name"]',
      rule: 'input[name="rule_text"]',
      scope: 'input[name="scope_text"]',
      comp: 'input[name="comp_name"]'
    };
    // ---- 一种题型多少分：题数和每题几分都有就替用户算，这一格不能改；缺一样时留着原来的分数，直接能改 ----
    var kinds = form.querySelector('[data-plan-list="qt"]'), sides = form.querySelector('[data-plan-side="qt"]');
    var totalLine = form.querySelector("[data-plan-total]");
    function field(row, name) { return row.querySelector('[name="' + name + '"]'); }
    function numeric(input) {
      var value = Number((input.value || "").trim());
      return isFinite(value) && value > 0 ? value : 0;
    }
    function tidy(value) { return String(Math.round(value * 100) / 100); }
    function tally() {
      var sum = 0;
      Array.prototype.forEach.call(kinds.children, function (row) {
        var count = field(row, "qt_count"), each = field(row, "qt_points"), total = field(row, "qt_total");
        var known = numeric(count) * numeric(each);
        if (known) total.value = tidy(known);
        else if (total.readOnly && !(field(row, "qt_name").value + count.value + each.value).trim()) total.value = "";
        total.readOnly = Boolean(known);
        row.classList.toggle("auto", total.readOnly);
        sum += numeric(total);
      });
      var paper = numeric(field(form, "total_points")), text = "";
      totalLine.replaceChildren();
      if (!sum) return;
      totalLine.append("一共 ", Object.assign(document.createElement("b"), { textContent: tidy(sum) }), " 分");
      if (paper && tidy(paper) !== tidy(sum)) text = "和总分 " + tidy(paper) + " 分对不上";
      if (text) totalLine.append(Object.assign(document.createElement("span"), { className: "bad", textContent: text }));
    }
    // 改了名字：折着的那一行跟着改；换成了另一种题，原来选的归类就不算数了
    function renamed(row) {
      var side = sides.children[Array.prototype.indexOf.call(kinds.children, row)];
      var input = field(row, "qt_name"), name = input.value.trim(), before = input.defaultValue.trim();
      var select = side.querySelector("select");
      side.querySelector("[data-plan-name]").textContent = name || "新加的题型";
      if (!name || !before || select.dataset.chosen) return;
      var same = Array.prototype.filter.call(select.options, function (option) { return option.textContent === name; })[0];
      var first = Array.prototype.filter.call(select.options, function (option) { return option.defaultSelected; })[0];
      if (same) select.value = same.value;
      else select.value = name.includes(before) || before.includes(name) ? first.value : "other";
    }

    // ---- 笔记默认不重写；自己勾了要重写的，存的时候再问一句 ----
    var again = form.querySelector('input[name="renotes"]');
    if (again) again.addEventListener("change", function () {
      Array.prototype.forEach.call(form.elements, function (item) {
        if (item.name !== "action" || item.value !== "confirm") return;
        if (again.checked) item.dataset.confirm = again.dataset.ask;
        else delete item.dataset.confirm;
      });
    });

    function rowCount(list) { return list ? list.children.length : 0; }

    function refreshAddButtons() {
      form.querySelectorAll("button[data-plan-add]").forEach(function (button) {
        var kind = button.getAttribute("data-plan-add");
        var list = form.querySelector('[data-plan-list="' + kind + '"]');
        var max = parseInt(list && list.getAttribute("data-plan-max") || "0", 10);
        var full = max > 0 && rowCount(list) >= max;
        button.disabled = full;
        var hint = form.querySelector('[data-plan-limit="' + kind + '"]');
        if (hint) hint.hidden = !full;
      });
    }

    // 记忆不完整时按钮默认禁用，但用户删光全部分组行（或清空全部组名）后应恢复可用：
    // 服务端本就放行「整套删除分布」，前端据此解除两个保存按钮的禁用。
    var saveButtons = Array.prototype.filter.call(form.elements, function (item) { return item.name === "action"; });
    function refreshSaveButtons() {
      var incomplete = form.getAttribute("data-memory-incomplete") === "1";
      var anyGroup = Array.prototype.some.call(
        form.querySelectorAll('input[name="cw_name"]'),
        function (input) { return (input.value || "").trim() !== ""; }
      );
      saveButtons.forEach(function (button) { button.disabled = incomplete && anyGroup; });
    }

    function addRow(kind) {
      var list = form.querySelector('[data-plan-list="' + kind + '"]');
      var tpl = container.querySelector('template[data-plan-tpl="' + kind + '"]');
      if (!list || !tpl || !tpl.content) return;
      var max = parseInt(list.getAttribute("data-plan-max") || "0", 10);
      if (max > 0 && rowCount(list) >= max) {
        refreshAddButtons();
        return;
      }
      var fragment = tpl.content.cloneNode(true);
      var row = fragment.firstElementChild;
      if (!row) return;
      if (kind === "qt") sides.appendChild(fragment.lastElementChild);
      if (kind === "cw") weights.add(row);
      else list.appendChild(row);
      form.dataset.dirty = "1";
      refreshSaveButtons();
      refreshAddButtons();
      var focusTarget = focusSelectors[kind] ? row.querySelector(focusSelectors[kind]) : null;
      if (focusTarget) focusTarget.focus();
    }

    form.addEventListener("input", function (event) {
      var kind = event.target.closest('[data-plan-list="qt"] > li');
      if (kind && event.target.name === "qt_name") renamed(kind);
      if (event.target.name === "qt_key") event.target.dataset.chosen = "1";
      if (kind || event.target.name === "total_points") { tally(); weights.retotal(); }
    });

    form.addEventListener("click", function (event) {
      var addBtn = event.target.closest("button[data-plan-add]");
      if (addBtn) {
        addRow(addBtn.getAttribute("data-plan-add"));
        return;
      }
      var removeBtn = event.target.closest("button.plan-row-remove");
      if (removeBtn) {
        var li = removeBtn.closest("li"), kindAt = Array.prototype.indexOf.call(kinds.children, li);
        if (kindAt >= 0) sides.children[kindAt].remove();
        li.remove();
        if (kindAt >= 0) { tally(); weights.retotal(); }
        if (li.matches("[data-span]")) weights.change();
        form.dataset.dirty = "1";
        refreshSaveButtons();
        refreshAddButtons();
      }
    });
    // 折起来以后还有一格没填对：先展开，浏览器才能指给人看
    form.addEventListener("invalid", function (event) {
      var fold = event.target.closest("details");
      if (fold) fold.open = true;
    }, true);

    tally();
    var weights = weightRows(form, function () {
      return numeric(field(form, "total_points")) || Array.prototype.reduce.call(kinds.children, function (sum, row) { return sum + numeric(field(row, "qt_total")); }, 0);
    });
    refreshSaveButtons();
    refreshAddButtons();
  })();

  // ---------- 核对分讲：第几讲改成一样的几行会接成一讲，边改边说清楚 ----------
  const batch = $("[data-batch]");
  if (batch) {
    const refresh = function () {
      const seen = new Set();
      $$("[data-batch-row]", batch).forEach(function (row) {
        const seq = Number($("[data-batch-seq]", row).value) || 0;
        const wanted = $("[data-batch-tick]", row).checked;
        const joined = $("[data-batch-joined]", row);
        joined.hidden = !(wanted && seq && seen.has(seq));
        joined.textContent = joined.hidden ? "" : "接在上面的第 " + seq + " 讲后面";
        row.classList.toggle("off", !wanted);
        const taken = $("[data-batch-taken]", row);
        if (taken) {
          taken.hidden = Number(taken.dataset.batchTaken) !== seq;
          row.classList.toggle("is-conflict", !taken.hidden && wanted);
        }
        if (wanted) seen.add(seq);
      });
      const submit = $("[data-batch-submit]", batch);
      submit.textContent = seen.size ? "加进去 " + seen.size + " 讲" : "一个都没勾";
      submit.disabled = !seen.size;
    };
    batch.addEventListener("input", refresh);
    refresh();
  }
})();
