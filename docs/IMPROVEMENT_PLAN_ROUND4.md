# 第四轮改进计划执行记录

> 第四轮方案讨论全文在仓库外的 `work/decisions/ROUND4_DISCUSSION.md`，本文件只记录执行情况。

## 第 1 批 · 第 1 组：学习效果速赢（L-1、L-2 上半、L-4）

执行日期：2026-11-27。分支 `improve/round3-2026-11-26`，工作区里第三轮未提交改动保持不变。

### L-1 主动回忆遮盖模式 + 例题题干与解答拆分

**完成情况：已完成。**

- 总复习例题：`_review_entry.html` 保持「例题」外层折叠，展开后先显示题干；解答放进嵌套的 `<details class="solution-answer">`，入口文案为「查看解答」。数据本来就把 `problem_md` 和 `solution_md` 分开存放（`pipeline/review.py` 的 `_example_view`），没有改动总复习的模型输入或章节指纹。
- 资料题：`MaterialItem` 本来就有 `answer_md` 字段，只是 `hit_view` 没有传给页面。现在 `hit_view(..., include_answer=True)` 只在总复习条目里带上 `answer_md`（考前报告的 M 证据仍保持原样），页面同样放进嵌套的「查看答案」。该字段只用于展示，不进入 `ChapterInput` / 指纹。
- 自测模式：
  - 总复习页 `review.html` 与考前报告页 `report.html` 工具栏新增「自测模式」开关（`_recall_toggle.html`），默认关闭。
  - 开关状态按课程存在 `localStorage` 的 `lec.recall.<课程编号>`，读取、写入都包在 `try/catch` 里；开新页面时由 `_recall_head.html` 在绘制前先藏好要遮盖的内容，避免刷新时闪出答案。
  - 开启后遮住知识点要点正文（`data-recall`）、例题解答和资料答案（`.solution-answer[data-recall]`）；每条内容前出现「想一想再看」按钮，点击逐条揭开。`app.js` 只用 `createElement` / `textContent`，没有使用 `innerHTML`。
  - 无 JS 时页面不执行遮盖脚本，全部内容照常显示；`@media print` 里恢复所有 `[data-recall]` 内容并隐藏「想一想再看」按钮，打印不受影响。
  - 只展开 ★★★、其余折叠的现有逻辑未改动；自测模式只叠加遮盖。
- 涉及文件：`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/web/templates/_review_entry.html`、`_report_point.html`、`review.html`、`report.html`、新增 `_recall_head.html`、`_recall_toggle.html`、`src/lecture_analyzer/web/static/app.js`、`style.css`。
- 新增测试：`tests/test_round4_learning.py::test_review_splits_example_and_material_answers`、`::test_review_and_report_have_recall_mode`。

### L-2（上半）利用已存的复习时间

**完成情况：上半部分已完成；三态掌握度与复习次数按任务要求不做，留给 Schema v6。**

- `Library.reviewed_times(course_id)` 新增查询，返回 `{归一化名称: reviewed_at}`；原 `reviewed_names()` 保持不变。
- `reviewed_at` 由 `library._now()` 写入，格式是不带时区的本地时间（`datetime.now().isoformat(timespec="seconds")`）。`pipeline/review.py` 新增 `review_age_days()`，按本地时区解析并计算天数；解析失败时返回空，只影响天数显示，不影响「已复习」状态。
- 天数阈值写成常量 `REVIEW_STALE_DAYS = 7`，没有新增配置项。
- 总复习页每条已复习知识点旁显示「今天复习」或「x 天前复习」；超过 7 天的加「该回顾了」：★★★ 知识点用醒目的状态标签优先提示，其余用温和的文字提示。`EntryView` 新增 `review_days` / `review_stale` 字段。
- 课程页原有的「已复习 x/y」旁新增「其中 N 个超过 7 天未回顾」；知识点体系标题旁也显示同一计数。该计数随「已复习」AJAX 勾选一起更新（`reviewed` 接口的 JSON 增加 `kp_stale`）。
- 涉及文件：`src/lecture_analyzer/library.py`、`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/web/views.py`、`src/lecture_analyzer/web/templates/_review_entry.html`、`course.html`、`review.html`、`src/lecture_analyzer/web/static/app.js`、`style.css`。
- 新增测试：`tests/test_round4_learning.py::test_reviewed_times_drive_stale_hint`。
- 既有测试调整：`tests/test_round3_b1_2.py` 的 AJAX JSON 断言补上 `"kp_stale": 0`。这是本次有意扩展的响应字段，断言仍然是严格相等，没有放宽。

### L-4 问答「引导思考」开关

**完成情况：已完成。**

- 存储方式：不改数据库 schema。开关随每次提问写进已有任务参数 `job.params["tutor"]`；回答完成后随结果 JSON 存进 `qa.result_json`（只有开启时才写 `tutor: true` 与 `final_answer_md`，关闭时结果结构不变）。对话页按上一轮结果决定下一问复选框的默认状态，实现「按对话保存」；新对话默认关闭。
- 提示词：`pipeline/qa.py` 新增常量 `TUTOR_INSTRUCTIONS`，只在开启时追加到回答阶段系统提示词末尾（`system + "\n\n" + TUTOR_INSTRUCTIONS`）。没有修改 `prompts/qa_answer.md`。关闭时提示词与改动前逐字一致，测试用 `qa_module._prompt(ctx, "qa_answer")` 直接对比原文。
- 指令内容：先用提问和提示引导学生思考；给出解题思路的关键一步；最后按约定标记 `---完整答案---` 给出完整答案。回答服务端按该标记拆成引导部分和完整答案，页面把完整答案放进可折叠的 `<details>`（「完整答案」）。
- 页面：提问表单新增「引导思考」复选框；回答、进行中任务、失败任务都显示「引导思考」标签；重试表单保留原选择。
- 涉及文件：`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/job_handlers.py`、`src/lecture_analyzer/web/qa_page.py`、`src/lecture_analyzer/web/templates/qa.html`、`src/lecture_analyzer/web/static/style.css`。
- 新增测试：`tests/test_round4_learning.py::test_tutor_instructions_only_appended_when_enabled`、`::test_qa_tutor_flag_saved_per_thread`。

### 测试结果

- 本组新增测试文件：`tests/test_round4_learning.py`（5 个测试）。
- 每个子项完成后均跑全量测试；最终结果：

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
596 passed, 9 skipped, 2 deselected
```

- 前端脚本通过 `node --check src/lecture_analyzer/web/static/app.js`。

### 本组没有做的事

- L-2 下半部分（三态掌握度、复习次数）：按任务要求并入以后的 Schema v6，本组不改 `SCHEMA_VERSION`。
- 未修改依赖、`pyproject.toml` / `uv.lock`、`prompts/*.md`、总复习章节指纹输入、CLI / URL / 配置。
- 未 commit、未 push。
