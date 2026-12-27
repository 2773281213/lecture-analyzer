"""页面脚本里容易出错的几段，截出来用 node 真的跑：临时看一眼、一长页滚到哪算看到哪、点链接前先存好位置。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from .conftest import REPO_ROOT

STATIC = REPO_ROOT / "src/lecture_analyzer/web/static"

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node 不在 PATH")


def _cut(name: str, start: str, end: str) -> str:
    """脚本里从 start 到 end 之前的那一段。"""
    source = (STATIC / name).read_text(encoding="utf-8")
    first = source.index(start)
    return source[first:source.index(end, first)]


def _node(tmp_path: Path, script: str) -> Any:
    path = tmp_path / "piece.js"
    path.write_text(script, encoding="utf-8")
    done = subprocess.run(["node", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(("url", "marked", "kept", "looking"), [
    ("/courses/4/review", False, False, False),  # 书脊上的「看重点」
    ("/courses/4/review?mode=ai&keep=1#q-20", False, False, False),  # 首页接着看、目录里换排法
    ("/courses/4/review#q-20", False, True, False),  # 看着看着刷新、从别处退回来
    ("/courses/4/review?mode=ai#change", False, False, False),  # 只是打开「这份资料怎么来的」
    ("/courses/4/review#k-24", False, False, True),  # 从考试、问答点进来，服务端看不到 # 后面的
    ("/courses/4/review?mode=points#k-24", True, False, True),
    ("/courses/4/review?mode=ai&scope=exam", True, False, True),  # 首页右上角「会考的还有几个没看」
])
def test_only_real_reading_is_remembered(tmp_path, url, marked, kept, looking):
    piece = _cut("review.js", "  const address = new URL", "  let chosen = main.dataset.scope;")
    result = _node(tmp_path, f"""
const location = new URL("http://127.0.0.1:9/" + {json.dumps(url[1:])});
const history = {{ state: {json.dumps({"kept": True} if kept else None)}, replaceState(state, title, to) {{ this.state = state; location.href = String(to); }} }};
const main = {{ hasAttribute: () => {json.dumps(marked)} }}, back = {{ hidden: false }}, $ = () => back, mode = "points", saved = [];
const window = {{ lec: {{ place: (values) => saved.push(values) }} }};
{piece}
const first = looking;
remember({{ at: "k-1" }});
const before = saved.length;
settle();  // 自己去目录里换了范围
remember({{ at: "k-2" }});
console.log(JSON.stringify({{ first, before, saved: saved.at(-1), state: history.state, url: location.href, hidden: back.hidden }}));
""")
    assert result["first"] is looking and result["before"] == (0 if looking else 1)
    assert result["saved"] == {"view": "points", "at": "k-2"} and result["state"] == {"kept": True}  # 从那一刻起当真
    assert "keep" not in result["url"] and result["hidden"] is True


@pytest.mark.parametrize(("answer_ms", "event", "gone", "waited"), [
    (20, {}, True, (15, 200)),  # 存好了马上走
    (5000, {}, True, (250, 700)),  # 软件没回应：最多等 0.3 秒，照样走
    (20, {"ctrlKey": True}, False, None), (20, {"button": 1}, False, None),  # 开新窗口的不拦，交给浏览器
    (20, {"defaultPrevented": True}, False, None),  # 页面自己另有安排
])
def test_links_wait_until_the_place_is_saved(tmp_path, answer_ms, event, gone, waited):
    """翻完马上点「书架」：先存好再走，首页写的才是刚才看到的那个；不能一直等，也不能弄坏别的点法。"""
    piece = _cut("shell.js", "  let pending = null;", "  function flag(name, on)")
    result = _node(tmp_path, f"""
const sent = [], moves = [], started = Date.now();
const location = {{ origin: "http://a", pathname: "/courses/4/review", search: "", set href(to) {{ moves.push([to, Date.now() - started]); }} }};
const document = {{ body: {{ dataset: {{ csrf: "x", course: "4" }} }} }}, navigator = {{}};
let click = null;
const window = {{ addEventListener: (name, work) => {{ if (name === "click") click = work; }} }};
const fetch = (url, options) => new Promise((done) => {{ sent.push(String(options.body)); setTimeout(() => {{ sent.push("存好了"); done({{}}); }}, {answer_ms}).unref(); }});
{piece}
const link = {{ href: "http://a/", origin: "http://a", pathname: "/", search: "", hash: "", target: "", hasAttribute: () => false }};
let stopped = 0;
const press = (more, to) => click(Object.assign({{ target: {{ closest: () => Object.assign({{}}, link, to) }}, button: 0, preventDefault: () => {{ stopped += 1; }} }}, more));
press({{}}, {{}});  // 没有要存的：不拦，和平常一样快
const idle = stopped;
place({{ view: "ai", at: "b" }});
press({{}}, {{ pathname: "/courses/4/review", hash: "#q-3" }});  // 只在本页里跳
const inside = stopped;
press({json.dumps(event)}, {{}});
setTimeout(() => {{ console.log(JSON.stringify({{ idle, inside, stopped, moves, sent }})); process.exit(0); }}, 900);
""")
    assert result["idle"] == 0 and result["inside"] == 0
    assert result["stopped"] == (1 if gone else 0) and len(result["moves"]) == (1 if gone else 0)
    if gone:
        assert waited[0] <= result["moves"][0][1] <= waited[1] and result["moves"][0][0] == "http://a/"
        assert "at=b" in result["sent"][0]


@pytest.mark.parametrize(("scroll", "expected"), [
    (0, 1),  # 最上面：第 1 个高 500，压着线
    (290, 2),  # 第 1 个只剩一点，线在第 2 个上
    (670, 2), (690, 3),  # 第 3 个从 1000 开始，线在 滚过的 + 320
    (3000, 6),  # 一下滚很远也对
    (3850, 9),  # 滚到底：最后几个太短，够不着线，也算看到最后一个了
])
def test_long_page_counts_the_point_on_the_line(tmp_path, scroll, expected):
    """一长页：压在屏幕上方四成那条线上的，就是第几个；慢滚时不能慢一个。刚跳过来的先不跟，人动了滚轮才跟。"""
    piece = _cut("review.js", "  function follow() {", "  function arrive(card)")
    heights = [500, 500, 700, 700, 700, 700, 100, 80, 70]
    result = _node(tmp_path, f"""
const heights = {heights}, spread = {{ scrollTop: {scroll}, clientHeight: 800, scrollHeight: 4650, getBoundingClientRect: () => ({{ top: 60 }}) }};
let y = 600 - 600, flags = {{ long: true }}, pinned = true, seen = [];
const walk = heights.map((height, index) => {{ const top = y; y += height + (index === 6 ? 600 : 0); return {{ index: index + 1, box: {{ getBoundingClientRect: () => ({{ top: 60 + top - spread.scrollTop }}) }} }}; }});
const arrive = (card) => seen.push(card.index);
{piece}
follow();
const jumped = seen.length;
pinned = false;
follow();
console.log(JSON.stringify({{ jumped, seen }}));
""")
    assert result == {"jumped": 0, "seen": [expected]}


@pytest.mark.parametrize(("target", "open_at", "found"), [
    ("#k-9", "t-4", "t-4-k-9"),  # 改放、撤销以后回来，地址里写着是哪种题型的
    ("#k-9", "", "t-1-k-9"),  # 没写的认第一处
    ("#" + "%E7%AE%80%E7%AD%94%E9%A2%98-k-9", "", "t-4-k-9"),  # 「回到刚才看的」带的是记着的那个：简答题-k-9
    ("#t-4-k-9", "t-1", "t-4-k-9"),
])
def test_link_opens_the_point_under_the_right_question_type(tmp_path, target, open_at, found):
    piece = _cut("review.js", "  function reveal(hash) {", "  // 被范围挡住的，临时换成")
    result = _node(tmp_path, f"""
const card = (anchor, id, part) => ({{ anchor, id, keys: ["9"], part: {{ id: part }}, level: 2 }});
const cards = [card("t-1-k-9", "选择题-k-9", "t-1"), card("t-4-k-9", "简答题-k-9", "t-4")], byAnchor = new Map(cards.map((item) => [item.anchor, item]));
const main = {{ dataset: {{ openAt: {json.dumps(open_at)}, home: "" }} }}, mode = "types", $ = () => null, turned = [], turnTo = (item) => turned.push(item.anchor);
{piece}
reveal({json.dumps(target)});
console.log(JSON.stringify(turned));
""")
    assert result == [found]


@pytest.mark.parametrize(("source", "fixed", "plain"), [
    (r"0\,^\circ\mathrm{C}", r"0\,{}^\circ\mathrm{C}", "0 °C"),  # 书库里真有的写法：小空格后面直接跟上标
    (r"121\; ^{\circ}\text{C}", r"121\;{}^{\circ}\text{C}", "121 °C"),
    (r"\quad_{2}", r"\quad{}_{2}", "2"),
    (r"37^\circ\mathrm{C}", r"37^\circ\mathrm{C}", "37°C"),  # 本来就对的不动
    (r"10^{5}\,\mathrm{mol}", r"10^{5}\,\mathrm{mol}", "10^5 mol"),
    (r"\frac{95%}{2}", r"\frac{95\%}{2}", "95%/2"),  # 没写反斜杠的 % 会把后面的吃掉
    (r"50\%", r"50\%", "50%"),
    (r"\ce{H2O} \rightarrow \mu_{max}", r"\ce{H2O} \rightarrow \mu_{max}", "H2O →μmax"),
])
def test_formulas_are_fixed_on_screen_and_never_show_source(tmp_path, source, fixed, plain):
    """公式只在显示的时候改；补过的用真的 KaTeX 排得出来，排不出来的写成普通字。"""
    piece = _cut("shell.js", "  function fixMath(source) {", "  function math(box) {")
    katex = json.dumps(str(STATIC / "vendor/katex/katex.min.js"))
    result = _node(tmp_path, f"""
{piece}
const katex = require({katex}), source = {json.dumps(source)};
let drawn = true;
try {{ katex.renderToString(fixMath(source), {{ throwOnError: true, strict: "ignore" }}); }} catch (error) {{ drawn = false; }}
console.log(JSON.stringify([fixMath(source), plainMath(fixMath(source)), drawn]));
""")
    assert result == [fixed, plain, "\\ce" not in source]


def test_every_page_draws_formulas_the_same_way():
    """排公式只有 shell.js 里那一处，别处自己排就会漏掉修补，又露出红的源码。"""
    users = [path.name for path in STATIC.glob("*.js") if "renderMathInElement(" in path.read_text(encoding="utf-8")]
    assert users == ["shell.js"]
    assert '".katex-error"' in (STATIC / "shell.js").read_text(encoding="utf-8")


def test_choosing_in_the_contents_is_the_only_way_to_switch():
    """目录里点范围才算自己换的；顶上「看全部」、翻到底的「别的还有几个」，临时看的时候都不改上次的。"""
    source = (STATIC / "review.js").read_text(encoding="utf-8")
    assert "chooseScope(pick.dataset.scope, true)" in source and source.count(", true); listToc()") == 1
    assert "window.lec.place(" in source and source.count("window.lec.place(") == 1  # 都从 remember 走，漏不掉
