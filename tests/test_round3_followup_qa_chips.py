"""第三轮改进 · 第 5 项：多题问答（非选择题）的题号芯片跳转。

覆盖：
- 非选择题的多题作业顶部有一行紧凑题号芯片，点了跳到对应题卡；
- 混合卷（选择题 + 简答）里答案速查只覆盖选择题，简答那几题照样有跳转；
- 只有 3 题时不添这一行；全部题目都有课程依据时不再整排挂依据色框。
"""

from __future__ import annotations

from .test_pipeline_run import _run
from .test_v08_qa import _add_turn, _multi_result
from .test_web_analysis import _client


def _chip_block(page: str) -> str:
    start = page.index('class="qa-quick-grid qa-num-chips no-print"')
    return page[start:page.index("</nav>", start)]


def test_non_choice_homework_gets_number_chips(m1_env):
    """非选择题的多题作业顶部有一行题号芯片，点了跳到对应题卡；全部有依据时不再整排挂依据色框。"""
    _run(m1_env)
    turn_id = _add_turn(m1_env, 1, "作业", _multi_result(grounded=4, total=4))
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=1").text
    chips = _chip_block(page)
    assert "跳到第 1 题" in chips
    assert f'href="#qa-t{turn_id}-q1"' in chips and f'href="#qa-t{turn_id}-q4"' in chips
    assert "qa-basis-course" not in chips


def test_mixed_choice_and_short_homework_still_gets_chips(m1_env):
    """3 道选择 + 4 道简答的混合卷：答案速查只覆盖选择题，简答那几题照样有题号跳转。"""
    _run(m1_env)
    questions = [{"index": index, "label": str(index), "question": f"第{index}题", "basis": "course",
                  "answer_md": f"答案{index}", "choice": "A"} for index in range(1, 4)]
    questions += [{"index": index, "label": str(index), "question": f"第{index}题", "basis": "none",
                   "answer_md": f"答案{index}", "choice": None} for index in range(4, 8)]
    result = _multi_result(grounded=4, total=4)
    result["questions"] = questions
    result["coverage"] = {"total": 7, "grounded": 3, "inferred": 0, "missing": 4, "failed": 0}
    turn_id = _add_turn(m1_env, 2, "作业", result)
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=2").text
    assert 'class="qa-quick-key"' in page  # 选择题仍有答案速查
    chips = _chip_block(page)
    # 有答案的在速查里，题号这一排只列没有答案可查的，两边合起来一题不少
    quick = page.split('class="qa-quick-key"', 1)[1].split("</details>", 1)[0]
    assert f'href="#qa-t{turn_id}-q1"' in quick and f'href="#qa-t{turn_id}-q1"' not in chips
    assert f'href="#qa-t{turn_id}-q7"' in chips
    assert "qa-basis-none" in chips  # 没找到依据的那几题用虚框标出来


def test_short_homework_has_no_chips(m1_env):
    """只有 3 题时不添一行题号芯片：一屏就看完了，加了反而占地方。"""
    _run(m1_env)
    _add_turn(m1_env, 3, "作业", _multi_result(grounded=3, total=3))
    page = _client(m1_env).get(f"/courses/{m1_env.course_id}/qa?thread=3").text
    assert "qa-num-chips" not in page
