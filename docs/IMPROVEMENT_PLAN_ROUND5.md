# 第五轮改进方案：提问与考前分析

> 第一阶段：调研与方案；第二阶段执行记录见文末「执行记录（第二阶段）」。
>
> 基线：分支 `feat/qa-report-round5`，HEAD `4d7e8d3`（v0.3.6）。开始前运行
> `uv run pytest -m "not office" -q tests/test_qa.py tests/test_report.py tests/test_exam_plan.py tests/test_web_settings_qa.py`
> 结果为 `46 passed`。

## 0. 约束与判断口径

本方案遵守以下既有原则：

- **考前报告只给结论**（M4）：每个考点仍然只有名称、星级、可能题型、要点；不写理由、分数、名次、证据和推断过程。任何新增字段如果越过这条线，单列为「需用户拍板」。
- **全中文**：新增的页面文字、提示、错误说明一律中文；问答回答仍只写证据编号，不抄原话；课程里没有的直接说明。
- **默认行为不回退**：新增能力尽量只在特定条件（检索失败、没有引用、题型为空、复习状态存在）下出现；不改变正常路径的模型调用次数、结果结构和提示词。
- **证据编号由代码校验**：模型只能引用编号，代码负责过滤、归一化和计数；不把校验交给模型。
- **复用已有模块**：检索复用 `qa._lexically_hits`、`scoring.score_course`；报告复用 `report.resolve_ranking`、`review.review_book`、`scoring.plan_types`；不复制粘贴。
- **不引入新依赖，不做数据库迁移**：本轮所有改动都只写已有的 JSON 结果或页面展示，`SCHEMA_VERSION` 不变。

## 1. 现状核实

### 1.1 问答

#### 1.1.1 确定的问题 / 缺陷

**Q0-1 追问时丢掉「引导思考」的完整答案，且检索只看 200 字**

- 代码：`pipeline/qa.py:289-295` 的 `_history_items` 只读 `turn.result.get("answer_md")`；而引导思考开启时，`pipeline/qa.py:98` 把回答拆成 `answer_md`（引导部分）和 `final_answer_md`（完整答案），`pipeline/qa.py:117-120` 把 `final_answer_md` 单独存进结果。
- 检索阶段的追问摘要只有 200 字：`pipeline/qa.py:194` 调用 `_history_items(ctx.history, 200)`；回答阶段是 600 字：`pipeline/qa.py:391`。
- 实际核实：用 `QATurn(result={"answer_md": "引导部分…", "final_answer_md": "完整答案…"})` 调用 `_history_items`，输出的「答：」只有引导部分，完整答案完全没有进入检索或回答输入。
- 影响：学生开启「引导思考」后再追问（例如「那大剂量呢？」），检索模型和回答模型都看不到上一轮实际给出的完整答案，只能看到提示语；长回答还会在第 200 字被截断，容易找错知识点。`tests/test_round4_learning.py:140-162` 只验证了引导答案的存储和拆分，没有覆盖追问。
- 定性：确定的问题（两个已有功能的交互缺陷）。

**Q0-2 `found=True` 但没有任何有效证据编号时，结果仍被当作有依据**

- 代码：`pipeline/qa.py:97` 用 `clean_citations` 过滤不存在的编号；`pipeline/qa.py:101-116` 直接把 `answer.found` 写进结果，`evidence` 只保留 `cited`。代码没有检查「`found=True` 且 `cited` 为空」。
- 页面：`web/templates/qa.html:62` 只在 `not r.found` 时显示「没有找到答案」；`:76-81` 只在 `r.evidence` 非空时显示「出处」。因此模型如果只写了 `[K1]`（知识点编号，不是证据）或什么编号都没写，页面会显示一段很有信心的回答，却没有任何「无法核对」的提示。
- 实际核实：用假回答 `{"found": true, "answer_md": "阿司匹林小剂量抗血凝。", "supplement_md": ""}` 调用 `answer_question`，结果为 `found=True, evidence={}`，结果里也没有任何标记字段；页面不会显示警告。
- 影响：违反「每处依据后写证据编号」的提示词要求，用户无法核对，也是模型编造内容最容易漏过的路径。
- 定性：确定的问题（证据校验缺口）。

**Q0-3 检索模型失败时整次提问失败，已有的词法命中没有兜底**

- 代码：`pipeline/qa.py:206-214` 捕获 `LLMError` 后只记账，然后 `raise`；`answer_question` 的 `pipeline/qa.py:94` 没有 try/except。
- `_lexically_hits`（`pipeline/qa.py:269-280`）已经能判断问题与知识点名称/别名是否有足够长的公共片段，但目前只在 `_catalog_section`（`pipeline/qa.py:256`）里用于决定大目录的裁剪顺序，不参与检索兜底。
- 影响：检索步骤用的模型临时不可用（中转站 503、本机模型没启动等）时，学生已经问出的问题直接失败，必须重新提问；而问题里往往明确出现了知识点名称，完全可以用现有词法命中先整理证据、再让回答模型基于证据回答（并在结果里注明是兜底）。
- 定性：确定的问题（可靠性缺口）；兜底只在检索调用抛异常时启用，正常路径不变。

#### 1.1.2 可以做得更好的体验

**Q0-4 `found=false` 时只有一句结论，没有下一步**

- 代码：`web/templates/qa.html:62` 只显示「课程内容和附件里都没有找到答案」或「课程内容里没有找到答案」；随后就直接显示 `answer_md`（`:63`），页面没有「换一种问法」「放宽范围」「上传附件」等可操作提示。
- 影响：学生看到「没找到」后不知道是问题问法、范围限制还是课程内容确实没有；尤其是限定某一讲提问时，最自然的下一步是改成整门课再问。
- 定性：体验问题，不是缺陷。

**Q0-5 回答后没有可点击的追问建议**

- 代码：`schemas.py:84-88` 的 `QAAnswer` 只有 `found`、`answer_md`、`supplement_md`；`web/templates/qa.html:82-86` 只列出相关知识点链接，没有基于回答生成追问建议。
- 影响：想继续深挖的学生要自己组织下一个问题；但这项功能需要新增模型输出字段、额外输出 token 和前端交互，本轮不建议做（见第 3.1 节第 1 条）。
- 定性：缺失的产品能力，不是缺陷。

#### 1.1.3 已经具备、本轮不重复做

- **回答已经结合考试方案**：`pipeline/qa.py:507-512` 的 `_prompt` 给回答提示词传入 `plan_block(..., "qa")`；`prompts/qa_answer.md:2` 有 `{{exam_plan}}` 占位符；`exam_plans.py:370-375` 的 `_PLAN_USES["qa"]` 明确要求按方案题型和答题要求组织答案。**这项不需要新做**，但 `tests/test_qa.py` 目前没有覆盖「有已确认方案时 QA 提示词包含方案」，建议在 Q-2/Q-3 的测试里顺带补一条只读断言。
- **证据编号清洗**：`pipeline/qa.py:149-171` 的 `clean_citations` 已经保护代码段、归一化编号、去掉不存在的编号；Q-3 是在它之后补「零引用」的判定，不改清洗逻辑。
- **附件 F 编号**：`pipeline/qa.py:482-490` 把附件加入证据视图；`qa_answer.md:5` 要求引用附件时写 `[F1]`；页面可打开原文件。附件功能本轮不扩展。
- **引导思考提示词关闭时逐字不变**：`pipeline/qa.py:386-387` 只在开启时追加 `TUTOR_INSTRUCTIONS`；`tests/test_round4_learning.py:140-162` 已锁定。本轮 Q-1/Q-2/Q-3/Q-4 都不改提示词。

### 1.2 考前报告

#### 1.2.1 确定的问题 / 缺陷

**R0-1 没有有效证据的考点仍然进入共识和报告**

- 代码：`pipeline/report.py:250-266` 的 `resolve_ranking` 只检查知识点编号是否有效、是否重复，证据编号只保留存在的；`ids` 为空时仍然 `entries.append(RankedEntry(key, item.reason.strip(), types, ids))`。提示词 `prompts/report_rank.md:6` 要求「至少一个；找不到任何证据的知识点不要选」，但代码没有执行这条。
- 实际核实：构造 `KPRanking` 中 `K2` 的 `evidence` 为空，调用 `resolve_ranking(..., valid_keys={2}, valid_ids={"Q1"})`，返回 `RankedEntry(key=2, reason='没有证据', types=[], evidence=[])`，没有被丢弃。
- 影响：报告只给结论，用户看不到理由和证据；一个没有证据的考点也会参与 Borda 共识，最后以「可能考」的结论出现，违反「结论有依据」的底线。极端情况下所有候选都没有证据，`ReportContext.use_runs`（`pipeline/report.py:98-105`）仍会算出空共识，生成一份没有考点的报告而不是报错。
- 定性：确定的问题（报告判断链条缺一道代码校验）。

**R0-2 更新总复习失败时，实际用的是旧复习而不是「各讲笔记原文」**

- 代码：`pipeline/report.py:160-164` 在 `update_review_for` 失败后调用 `update_review_for(..., generate=False)`，并写入警告「知识点要点没能整理成复习讲义，暂用各讲笔记原文」。
- `pipeline/review.py:324-340` 的 `update_review_for` 最后调用 `review_book(library, course)`；`pipeline/review.py:478-496` 的 `review_book` 对每个已有 `record` 都取 `StoredChapter`，不检查章节指纹；`pipeline/review.py:505-527` 的 `_entry_view` 在 `entry.generated` 为真时直接使用旧要点。
- 实际核实：先生成一章复习（要点「旧要点」），再改这一讲笔记使章节变为 `stale`，调用 `update_review_for(..., generate=False)`，返回的仍是「旧要点」，不是新笔记原文；而报告警告说的是「暂用各讲笔记原文」。
- 影响：复习更新失败时，报告可能继续展示与当前笔记不一致的旧要点，且用户被误导为「已回退到笔记原文」；在考试方案或笔记变更后尤其容易发生。
- 定性：确定的问题（失败路径的行为与文案不一致）。

#### 1.2.2 可以做得更好的体验

**R0-3 题型分组为空时的提示不可操作**

- 代码：`pipeline/report.py:305-322` 的 `plan_sections` 为方案的每个题型都建组，空组也保留；`web/templates/report.html:63` 只显示「这种题型没有排进前列的考点。」；`pipeline/report_render.py:50-51` 的 Markdown 同样只有「（这种题型没有排进前列的考点）」。
- 现状：`pipeline/report.py:182-187` 的 `effective_top_n` 会按题数放大排名个数，`prompts/report_rank.md` 也要求每种题型给出候选，但代码不检查模型是否真的覆盖了每种题型；`tests/test_exam_plan.py:260-290` 已经接受「名词解释」「A1 型选择题」两个空组。
- 影响：学生看到空组时不知道是「方案里有这个题型，但笔记没标注候选」「有候选但没排进前 N」还是「模型漏了」，也不知道该扩大范围、重新生成还是补资料。
- 定性：体验问题，不是缺陷；基础提示已经存在，本轮只把它变得可操作。

**R0-4 每个考点没有按方案题型给出「怎么答」的提示**

- 代码：`web/templates/_report_point.html:1-12` 只渲染名称、星级、可能题型和 `summary_md`；方案的答题要求只在报告顶部 `web/templates/report.html:50-53` 统一列出。
- 现状：`pipeline/review.py:365-369` 的 `_PLAN_USES["review"]` 已经要求总复习按题型和答题要求写要点（名词解释写成定义、简答分点、论述有总述分述小结、病例写诊断/用药依据），报告直接复制这些要点，所以**要点本身已经带有题型适配**；缺的是每条卡片旁边再贴一次「答题要求」。
- 影响与判断：再加一行会超出 M4 的「每考点只有名称、星级、可能题型、要点」四个字段；且全局答题要求表已经可见。**本轮不建议做**；如果用户坚持，需要单独拍板，见第 6 节第 3 问。
- 定性：产品取舍，不是缺陷。

#### 1.2.3 已经具备、本轮不重复做

- **多模型部分成功的提示已经存在**：`pipeline/report.py:155-156` 把失败的模型写进 `warnings`；`web/templates/report.html:37` 用 `notice` 显示；`pipeline/report_render.py:102` 导出 Markdown 时也带 `> 注意`；`tests/test_report.py:158` 已验证。本轮不重复实现，只在 R-1 里补「无证据候选被降级」的提示。
- **报告与复习/主动回忆已经有基础衔接**：报告页有自测模式开关（`web/templates/report.html:29`），考点要点带 `data-recall`（`_report_point.html:10`），名称链接到总复习对应条目（`_report_point.html:11`，`web/rendering.py:65-68`）。本轮只考虑在报告页顶部补一个整体复习进度，不在每个考点里加状态字段（见 R-4）。
- **题型分值表和答题要求**：`pipeline/report_render.py:84-92` 与 `web/templates/report.html:44-54` 已按方案展示；R-3 只补充空组说明，不改表结构。
- **排名输入已带方案和适合题型**：`pipeline/report.py:210-213` 把 `plan_block(..., "report")` 放进系统提示词；`pipeline/report_input.py:195-200` 的知识点行带「适合题型」；`tests/test_exam_plan.py:280-281` 已断言。R-3 不重复往输入里塞一份题型表。

## 2. 改进项

### 2.1 问答

#### Q-1 检索失败时用词法命中兜底

**要解决的问题（对学生的价值）**

检索模型临时失败时，学生的问题不应整次作废；问题里出现知识点名称时，可以用代码已经能算出的词法命中最相关的几个知识点，先整理证据再回答，避免让用户重新组织问题、重新等待。

**改法**

- 文件：`src/lecture_analyzer/pipeline/qa.py`。
- 在 `_retrieve` 的 `except LLMError` 分支里，保留现有的用量记账，然后调用一个新的纯函数（例如 `_lexical_keys(tree, question, scored)`）：
  - 用 `normalize_zh(ctx.question)` 和 `_lexically_hits(kp, question)` 筛出候选；
  - 按 `score_course(...).by_key()[key].score` 从高到低排序，同分按最早讲次、再按 K 编号；
  - 最多取 `MAX_KPS` 个。
- 有候选时返回 `(keys, [], profile.model)`，并在返回值里带一个 `fallback=True` 标记（例如把 `_retrieve` 的返回值扩成四元组，或在 `QAContext` 上记录）；`answer_question` 把 `result["retrieval_fallback"] = True` 写进结果，页面显示一个灰色小标签「检索模型不可用，按问题中的知识点名称找到依据」。
- 没有候选时重新抛出原来的 `LLMError`，保持现有的失败任务/重新提问体验，不静默生成没有课程依据的回答。
- 只在**异常**时兜底；检索模型成功返回空列表时尊重模型的「课程里没有相关内容」判断，不强行覆盖（原因见第 3.1 节第 2 条）。
- 代码注释用中文，说明「只是失败降级，不改变正常检索」。

**默认行为与兼容**

- 正常路径完全不调用兜底，`keys`、`seqs`、证据、回答和以前一致；不新增模型调用。
- 旧问答记录没有 `retrieval_fallback` 字段，模板用 `.get()` 判断，照常显示。
- 不需要数据库迁移；`result_json` 只是多一个可选键。
- 不改 `prompts/qa_retrieve.md` 或 `prompts/qa_answer.md`。

**模型调用 / 费用**

- 正常：0 增加。
- 检索失败时：原本整次失败（只有一次失败的检索调用），现在多一次回答调用；这是用一次回答的费用换取不用重新提问。失败请求的已消耗用量继续按现有 `except` 分支记账。

**测试计划**

- `tests/test_qa.py` 新增 `test_retrieval_failure_falls_back_to_lexical_hits`：让 `QARetrieval` 抛 `LLMError`，问题包含知识点名称，断言回答仍被调用、结果带 `retrieval_fallback`、证据来自该知识点。
- 新增 `test_retrieval_failure_without_lexical_hits_still_fails`：没有词法命中时仍抛错，避免静默降级。
- 复用现有 `_fake_models`/`_inputs` 工具；不引入真实网络。

**预估改动量与优先级**

- `qa.py` 约 30–40 行，`qa.html` 约 5 行；测试约 45 行；1 个源文件 + 1 个模板 + 1 个测试文件。
- 优先级：**P1**。

#### Q-2 追问上下文使用完整答案并统一长度

**要解决的问题（对学生的价值）**

追问应基于上一轮真正给出的内容，而不是只基于引导语或前 200 字。尤其是「引导思考」模式，完整答案才是下一问最需要的上下文。

**改法**

- 文件：`src/lecture_analyzer/pipeline/qa.py`。
- `_history_items`（`:289-295`）取回答时改为：
  - 优先 `turn.result.get("final_answer_md")`（引导思考的完整答案）；
  - 为空时回退到 `turn.result.get("answer_md", "")`（普通回答和旧记录）。
- 新增常量 `HISTORY_ANSWER_CHARS = 600`，检索 `:194` 和回答 `:391` 都使用它（检索从 200 提到 600，回答保持 600）。
- 可选：在历史文本里给引导思考的完整答案加一个短标记「答（完整答案）：」，避免和引导语混淆；不加也不影响功能。

**默认行为与兼容**

- 普通对话的 `answer_md` 行为不变；只有带 `final_answer_md` 的旧记录会多看到完整答案。
- 旧记录没有 `final_answer_md` 时回退，不需要数据迁移。
- 检索输入最多增加约 3 × 400 字（3 轮），在 `QA_BUDGET = 40_000` 下可忽略；回答输入长度不变。
- 不改提示词。

**模型调用 / 费用**

- 0 增加调用；输入 token 略增（最多约 1–2k 字符的 3 轮历史），可忽略。

**测试计划**

- `tests/test_qa.py` 新增 `test_follow_up_uses_tutor_final_answer`：构造带 `final_answer_md` 的 `QATurn`，调用 `answer_question`，断言检索和回答输入都包含完整答案中的关键词。
- 新增 `test_follow_up_keeps_more_than_200_chars`：构造 300 字以上的普通回答，断言检索输入包含第 200 字之后的关键词。
- 现有 `test_qa_jobs_continue_a_thread` 继续覆盖普通追问。

**预估改动量与优先级**

- `qa.py` 约 5–10 行；测试约 35 行；1 个源文件 + 1 个测试文件。
- 优先级：**P1**。

#### Q-3 标记「声称有依据但没有有效引用」的回答

**要解决的问题（对学生的价值）**

当模型说「找到了」却没有给出任何可核对编号时，页面应明确提醒，而不是把一段无法核对的回答伪装成有依据的结论。这是对「每处依据都附出处」的兜底。

**改法**

- 文件：`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/web/templates/qa.html`。
- `answer_question` 在 `clean_citations` 得到 `cited` 后计算：
  - `citation_ok = (not answer.found) or bool(cited)`；
  - 仅当 `answer.found` 为真且 `cited` 为空时，在结果里写 `result["citation_ok"] = False`（正常结果不新增键，保持默认 JSON 形状）。
- `qa.html` 在回答正文之后、补充说明之前增加：
  - `{% if r.get("citation_ok") is sameas false %}` 显示「这条回答没有引用任何课程证据，请结合课程内容核对后再使用。」
  - 使用现有 `.notice` 样式，不新增 JS。
- 可选（如果实现后发现模型经常只写 `[K1]`）：在 `prompts/qa_answer.md` 末尾加一句「K 编号只是知识点编号，不是出处；found 为真时至少引用一个 Q/M/P/E/N/T/F 编号」。本轮先不改提示词，避免影响所有既有问答。

**默认行为与兼容**

- 正常有引用的回答不出现任何新提示；旧记录没有 `citation_ok` 字段，模板判断为否，照常显示。
- 不改变 `found`、不改回答内容、不自动重试（原因见第 3.1 节第 4 条）。
- 不需要数据库迁移；不新增模型调用。

**模型调用 / 费用**

- 0 增加。

**测试计划**

- `tests/test_qa.py` 新增 `test_found_without_citations_is_flagged`：假回答 `found=True` 且无编号，断言 `result["citation_ok"] is False`、`evidence == {}`。
- 在 `tests/test_web_settings_qa.py` 新增页面断言：同一场景下页面出现「没有引用任何课程证据」，正常引用场景不出现。
- 现有 `test_answer_with_evidence_and_citations` 继续验证有引用时不会误报。

**预估改动量与优先级**

- `qa.py` 约 5 行，`qa.html` 约 5 行；测试约 25 行；2 个源文件 + 2 个测试文件。
- 优先级：**P1**。

#### Q-4 `found=false` 时给出可操作的下一步

**要解决的问题（对学生的价值）**

「没找到」不是终点；学生需要知道可以换问法、放宽范围、上传材料或先处理更多讲。把下一步写在回答旁边，减少无效重复提问。

**改法**

- 文件：`src/lecture_analyzer/web/templates/qa.html`、`src/lecture_analyzer/web/static/style.css`（少量样式）。
- 把现有 `:62` 的一行 chip 扩展为一个简短的 `.qa-not-found` 区块：
  - 保留原结论：「课程内容和附件里都没有找到答案」/「课程内容里没有找到答案」；
  - `has_memory` 为真时追加：「可以换一种问法再问一次」；如果 `r.scope` 存在，加「或把范围改为整门课」；「也可以把课件、题目或笔记作为附件」；如果 `r.kps` 非空，提示「先看下面的相关知识点」。链接统一指向 `#qa-ask`，给提问表单加 `id="qa-ask"`（`qa.html:123`）。
  - `has_memory` 为假时（课程记忆被重置等待重建，页面没有提问表单）只显示纯文字「这门课还没有可用的课程记忆，先处理至少一讲，再重新提问。」，不生成指向 `#qa-ask` 的死链接。
- 全部服务端渲染，无 JS；没有 `r.scope` 时自动省略「改为整门课」。

**默认行为与兼容**

- 只在 `found=false` 时出现；有答案的记录完全不变。
- 旧记录同样适用（`found` 字段已有）。
- 不需要数据库迁移；不新增模型调用。

**模型调用 / 费用**

- 0 增加。

**测试计划**

- `tests/test_web_settings_qa.py` 新增 `test_qa_not_found_shows_next_steps`：假回答 `found=False`，断言页面出现「换一种问法」「作为附件」和 `id="qa-ask"`。
- 新增 `test_qa_not_found_without_memory_has_no_dead_form_link`：没有课程记忆时只显示「还没有可用的课程记忆」，不出现 `href="#qa-ask"`。
- 现有 `test_lecture_scope_and_nothing_found` 继续验证 API 行为；页面测试补充 DOM 断言。

**预估改动量与优先级**

- `qa.html` 约 10 行，`style.css` 约 8 行；测试约 20 行；2 个源文件 + 1 个测试文件。
- 优先级：**P2**。

### 2.2 考前报告

#### R-1 无证据候选降级排序，不让老课程出不了报告

**要解决的问题（对学生的价值）**

报告只给结论，用户看不到理由和证据；模型如果漏写证据，候选不能悄无声息地排在前面。但也不能把没有证据的候选直接丢弃：只有录音、没有课件和资料、通过校验的原话很少的课程，`valid_ids` 可能整体为空或极少，直接丢弃会让以前能出的报告变成失败。正确做法是保留候选、把没有证据的候选排到该模型排名的末尾，并明确提示。

**改法**

- 文件：`src/lecture_analyzer/pipeline/report.py`。
- `resolve_ranking`（`:250-266`）先收集所有有效且不重复的知识点，按模型给出的顺序分成两组：
  - 有至少一个有效证据编号的候选；
  - 没有有效证据的候选；
  - 两组各自保持模型给的顺序，有证据的在前、没证据的接在后面，最后再截到 `top_n`。不再遍历到 `top_n` 就提前 `break`，避免无证据候选挤掉后面的有证据候选。
- 给 `resolve_ranking` 增加可选参数 `stats: dict[str, int] | None = None`，返回的 `list[RankedEntry]` 形状不变：`stats["demoted"]` 记录没有有效证据、被排到末尾的候选数；无效知识点和重复编号照旧过滤，不计入这个数。
- `ModelRun` 增加 `demoted: int = 0`；`_finish_rank`（`:234-247`）把 `stats["demoted"]` 写进 `ModelRun`。
- `generate_report`（`:155` 附近）只在 `demoted > 0` 时追加 warning：「{档案名} 有 N 个候选考点没给出有效证据，已排在它的排名末尾」。
- `ReportContext.use_runs`（`:98-105`）在 `borda` 后如果 `self.consensus` 为空，抛出明确的 `LLMError`（例如「模型没有给出所选范围里的有效考点：请换一个模型重新生成，或检查所选的讲和资料范围」），不生成空报告。注意：**全部候选都没有证据但知识点编号有效时，报告仍能生成**（与旧行为一致，候选排在末尾），这条错误只针对没有任何有效知识点编号的情况。
- 不把理由、证据编号或 `demoted` 写进考点字段。

**默认行为与兼容**

- 正常模型返回有效证据时完全不变；没有证据的候选只是排到后面，不消失。
- 只有录音/资料很少的课程仍能按原有方式生成报告，不会因为 `valid_ids` 为空而失败。
- 旧报告 version 2/3 已保存的 JSON 不受影响；不重新校验旧报告。
- 不需要数据库迁移，不新增模型调用；`demoted` 只在后台和 warnings 里。

**模型调用 / 费用**

- 0 增加；只是对已有输出做分组排序。

**测试计划**

- `tests/test_report.py` 新增 `test_resolve_ranking_demotes_entries_without_valid_evidence`：无证据候选排在有证据候选之后、不消失；全部无证据时仍按模型顺序保留；`stats["demoted"]` 计数正确。
- 新增 `test_report_warns_when_model_demotes_candidates_without_evidence`：模型返回无证据 K1 时报告仍生成，warnings 说明已排在末尾。
- 新增 `test_report_raises_when_no_valid_ranking_entries`：所有模型都没有有效知识点编号时抛 `LLMError`。
- 现有 `test_resolve_ranking_validates_keys_and_evidence` 和 `test_report_gives_points_themselves` 保持原断言。

**预估改动量与优先级**

- `report.py` 约 20 行；测试约 60 行；1 个源文件 + 1 个测试文件。
- 优先级：**P1**。

#### R-2 更新总复习失败时真正回退到笔记原文

**要解决的问题（对学生的价值）**

报告里的要点应该与当前笔记一致；更新总复习失败时，不能悄悄展示旧复习要点却说「已回退到笔记原文」。修好后，失败路径和提示文案一致，学生看到的是当前笔记的原文。

**改法**

- 文件：`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/pipeline/report.py`。
- 给 `review_book`（`review.py:478`）增加关键字参数 `only_current: bool = False`：
  - 计算 `state = _chapter_state(record, chapter.fingerprint(system))` 后，只有 `not only_current or state == "ready"` 时才使用 `record` 的 `StoredChapter`；
  - 否则当作没有复习记录，`_entry_view` 会走 `material.fallback_summary(kp)`（各讲笔记原文）。
  - 默认 `False`，总复习页、`books.py`、`web/app.py` 的现有显示不变（仍显示旧要点并标「待更新」）。
- `update_review_for`（`review.py:324-340`）在返回条目时传 `only_current=not generate`：正常生成后取当前章节；`generate=False` 的失败回退只取 ready 章节，stale 章节用笔记原文。
- `report.py:160-164` 的警告文案保持不变（现在与行为一致）。
- 不复制 `review_book` 的取数逻辑；只增加一个开关，复用现有 `ChapterView`/`EntryView`。

**默认行为与兼容**

- 总复习页面行为不变：stale 章节仍显示旧要点和「待更新」提示。
- 报告正常生成路径不变；只有 `update_review_for(..., generate=False)` 的失败回退路径变化。
- 旧报告已保存的 `summary_md` 不会被改写；这是生成时行为，不是迁移。
- 不需要数据库迁移，不新增模型调用。

**模型调用 / 费用**

- 0 增加；失败回退本来就不调用模型。

**测试计划**

- `tests/test_review.py` 新增 `test_review_book_only_current_uses_notes_for_stale_chapter`：生成复习后改笔记使章节 stale，断言默认 `review_book` 仍返回旧要点，`only_current=True` 返回笔记原文。
- `tests/test_report.py` 新增 `test_report_review_failure_uses_notes_even_with_old_review`：已有旧复习记录时让复习模型失败，断言报告 `summary_md` 含当前笔记原文而不是旧要点，warning 仍是「暂用各讲笔记原文」。
- 现有 `test_review_failure_falls_back_to_lecture_notes` 保持通过。

**预估改动量与优先级**

- `review.py` 约 8 行，`report.py` 约 2 行；测试约 60 行；2 个源文件 + 2 个测试文件。
- 优先级：**P1**（失败路径的信任问题）。

#### R-3 题型空组给出「为什么空、怎么办」

**要解决的问题（对学生的价值）**

按题型分组后，空组不应只是一句「没有排进前列的考点」。告诉学生是「笔记没有标注这种题型」「有候选但没排进前 N」，还是「适合这种题型的考点已经按其他题型排进报告」，才能决定扩大范围、补资料还是重新生成。

**改法**

- 文件：`src/lecture_analyzer/pipeline/report.py`、`src/lecture_analyzer/web/templates/report.html`、`src/lecture_analyzer/pipeline/report_render.py`。
- `plan_sections(plan, points, scoring)` 增加 `scoring` 参数，统计时排除已经进入报告的考点：
  - `in_report = {point.get("key") for point in points}`；
  - `candidates` 只数 `item.kp.key not in in_report` 的 `scoring.ranked` 知识点，表示「确实有没排进报告的候选」；
  - 另外用单独字段 `assigned_elsewhere` 统计「已在报告里、但题型分到别的组」的考点；两者不混用。
  - 每个 group 形如 `{"type": name, "ranks": ranks, "candidates": N, "assigned_elsewhere": M}`；`OTHER_GROUP` 两者都填 0。
- `assemble_report`（`report.py:286-302`）调用时传 `ctx.scoring`。
- 报告页 `report.html:63` 的空组文案分三种：
  - `candidates > 0`：「有 {candidates} 个知识点适合这种题型，但没排进本次报告的前 {M} 个，可以在总复习里查看。」其中 `M` 取 `result.points|length`（本次报告实际列出的考点数）；
  - `candidates == 0` 且 `assigned_elsewhere > 0`：「有 {assigned_elsewhere} 个知识点适合这种题型，但已经按其他题型排进本次报告。」
  - 两者都是 0：「方案里有这种题型，但所选范围的笔记里没有标注适合它的知识点；可以扩大范围，或按方案重新整理笔记。」
- `report_render.py:50-51` 的 Markdown 同步三种文案（Markdown 里不嵌入站内链接，只写「可以在总复习里查看」）。
- 旧报告没有 `candidates` / `assigned_elsewhere` 字段：模板先判断字段是否存在，缺失时保留原来的「这种题型没有排进前列的考点。」；Markdown 用 `group.get(...)`，为 `None` 时同样保留原文案。新报告才按字段区分说明。

**默认行为与兼容**

- 有候选的组、正常排进考点的组完全不变；只改空组说明。
- 旧 version 2 没有 groups，不走这段；旧 version 3 缺 `candidates` 时按「字段不存在」处理，保留原文案，不会报错。
- 不需要数据库迁移，不新增模型调用；报告 JSON 多一个可选的 group 字段，版本号仍是 3（增量字段，模板兼容）。
- 不改变排名、共识、考点的四个字段。

**模型调用 / 费用**

- 0 增加。

**测试计划**

- 更新 `tests/test_exam_plan.py::test_report_is_grouped_by_question_type` 的精确 `groups` 断言：名词解释 `candidates=0, assigned_elsewhere=1`，简答题 `candidates=0, assigned_elsewhere=1`，A1 型选择题 `candidates=0, assigned_elsewhere=0`；并断言空组文案包含「已经按其他题型排进本次报告」和「没有标注适合它的知识点」。
- 更新 `tests/test_report.py::test_plan_sections_reports_candidate_counts_for_empty_groups`：覆盖「有未进报告的候选」和「已在报告但分到别组」两种情况，断言 candidates 与 assigned_elsewhere 分开计数。
- `tests/test_web_analysis.py` 新增 `test_old_plan_report_without_candidates_keeps_old_text`，确认旧报告（无这两个字段）不会出现模板错误，并保留原来的空组文案。

**预估改动量与优先级**

- `report.py` 约 10 行，`report.html` 约 6 行，`report_render.py` 约 6 行；测试约 35 行；3 个源文件 + 3 个测试文件。
- 优先级：**P2**。

#### R-4 报告页顶部显示本报告考点的复习进度

**要解决的问题（对学生的价值）**

考前报告给出的是「最该复习的考点」；学生打开报告时想知道这些考点里有多少已经复习过、还剩多少，避免重复或漏掉。现有报告已有「查看知识点详细内容」到总复习的链接，但缺少整体进度。

**改法**

- 文件：`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/web/views.py`、`src/lecture_analyzer/web/templates/report.html`。
- 把 `review._entry_view` 里「是否已复习」和「距上次几天 / 是否超过 `REVIEW_STALE_DAYS`」的判断提成 `review_state(kp, reviewed, reviewed_times)`，返回 `(是否已复习, 天数, 是否该回顾)`；`_entry_view`、课程页的 `_kp_row` 和报告页共用这一处判断（含别名 `kp.norm_names`，不另写名称匹配）。
- `report_view`（`views.py:416-420`）在已有 `course` 之外计算：
  - `points = report.result.get("points", [])`（version 2/3）；
  - 从 `CourseMemory(library).tree(course)` 建 `by_key` 和 `by_name`（展开 `kp.norm_names`，含别名）；
  - 先按 `point["key"]` 找，只有 `kp is not None and normalize_zh(point["name"]) in kp.norm_names` 才采用；key 对不上名称时，再按归一化名称/别名找一次；两次都找不到（讲/知识点已删除、合并或改名）的考点不计入分母，避免重建课程记忆后旧 K 编号被别的知识点占用时算成别人的复习状态；
  - 对找到的每个 `kp` 调用 `review_state(kp, library.reviewed_names(course.id), library.reviewed_times(course.id))`；
  - 返回 `review_progress = {"reviewed": n, "total": len(statuses), "stale": n_stale}`。
- `report.html` 的 header `meta` 行加一句：
  - 「复习进度：已复习 {{ review_progress.reviewed }}/{{ review_progress.total }} 个考点{% if review_progress.stale %}（{{ review_progress.stale }} 个超过 {{ REVIEW_STALE_DAYS }} 天未回顾）{% endif %} · <a href="/courses/{{ course.id }}/review">去总复习</a>」
  - 天数阈值使用模板全局 `REVIEW_STALE_DAYS`，与课程页、总复习页一致，不写死 7 天。
  - 没有考点（`total=0`）时不显示这一段；有考点但还没复习时显示「已复习 0/N」。
- 不在每个考点卡片里增加「已复习」字段，保持 M4 的四字段约束；不加写操作按钮（总复习页已有 `_review_toggle.html`）。

**默认行为与兼容**

- 页面只多一行统计，旧报告（v1/v2/v3）没有 `points` 时自动隐藏；有考点但尚未复习时显示 0/N。
- 复习状态是查看时实时计算，不写入报告 JSON；旧报告不需要重新生成。
- 不需要数据库迁移，不新增模型调用。

**模型调用 / 费用**

- 0 增加。

**测试计划**

- `tests/test_web_analysis.py` 新增 `test_report_page_shows_review_progress`：构造两个考点，其中一个的 key 不在课程记忆里，`library.set_reviewed` 标记另一个，断言页面显示「已复习 1/1 个考点」和「去总复习」链接（找不到 key 的不计入分母）。
- 新增 `test_report_progress_checks_name_when_key_was_reused`：旧报告的 key 被另一个名称的知识点占用时，按名称找到原知识点，不按占用者计数。
- 现有 `test_report_shows_must_points_and_folds_the_rest` 不受影响；`tests/test_review.py` 的复习进度测试继续覆盖 `_entry_view`。

**预估改动量与优先级**

- `review.py` 约 10 行，`views.py` 约 12 行，`report.html` 约 5 行；测试约 25 行；3 个源文件 + 1 个测试文件。
- 优先级：**P2**。

## 3. 考虑过但不建议做

### 3.1 问答

1. **回答后自动生成可点击的追问建议**：需要给 `QAAnswer` 增加 `follow_ups` 字段、每轮多输出 2–3 个问题、前端增加 chips；建议往往泛泛（「还想了解什么？」），而且会增加输出 token 和模型不按格式返回的风险。本轮不做；如果以后做，建议只作为设置项，默认关闭。
2. **检索返回空列表时也强行用词法命中兜底**：检索模型成功返回空，代表它判断「课程里没有相关内容」；强行塞入词法命中可能把不相关的知识点变成「有依据」，反而破坏 `found=false` 的可信度。只对**调用失败**兜底，空结果保留原判断。
3. **把 K 编号当作出处**：K 是知识点编号，不是证据；允许 `[K1]` 当引用会让「证据编号由代码校验」失效。正确做法是 Q-3 的警告，而不是放宽编号集合。
4. **回答没有引用时自动再调用一次模型补引用**：会多一次完整回答调用和等待，且模型可能仍然不引用；先用 Q-3 的页面警告观察实际频率，再决定是否值得重试。
5. **把检索和回答合并成一次模型调用**：能省一次调用，但会失去「代码按知识点整理证据、模型只引用编号」的两段式校验，违反现有设计，不建议。

### 3.2 考前报告

1. **每个考点逐条显示方案的答题要求**：会超出 M4 的「名称、星级、可能题型、要点」四个字段；全局的题型分值表和答题要求表已经存在，总复习的要点也已按题型要求编写。若用户坚持，标为**需用户拍板**；实现上也只需在 `_report_point.html` 里按 `point.types[0]` 匹配 `plan.answer_rules`，不增加模型调用。
2. **强制每种题型至少 N 个候选**：Borda 共识是「各模型独立排名后取共识」，强行按题型配额会扭曲排序，也会把不相关知识点塞进报告。用 R-3 的提示和 `effective_top_n` 的放大即可，不强制。
3. **报告里加理由、分数、名次或证据**：M4 明确禁止，不做。
4. **报告每个考点加「已复习」勾选按钮**：每个考点多一个状态字段和写操作，且要从报告页回到正确位置；总复习页已有勾选，R-4 会提供报告页顶部的整体进度与入口，足够。
5. **在排名输入里再复制一份题型覆盖表**：`plan_block(..., "report")` 已在系统提示词里给出完整方案，`report_input._kp_line` 也有「适合题型」；再复制会浪费输入 token，且容易与方案表不同步。

## 4. 实施顺序与分组

建议按「先正确性、后体验」分三批，每批单独跑测试、单独审阅：

### 第 1 批：问答正确性（Q-2、Q-3、Q-1）

1. **Q-2**：先修追问上下文（`_history_items` 用 `final_answer_md`，200→600），因为它影响所有追问，改动最小、最容易验证。
2. **Q-3**：加 `citation_ok` 和页面警告；与 Q-2 共用 `tests/test_qa.py` 的假模型工具。
3. **Q-1**：最后加检索失败兜底；它会改变 `_retrieve` 的返回结构和失败路径，放在 Q-2/Q-3 之后避免同时改 `answer_question` 结果。

验收：`tests/test_qa.py`、`tests/test_web_settings_qa.py` 全部通过；正常问答的输入/输出快照与改动前一致（除新增可选字段）。

### 第 2 批：报告判断可靠性（R-1、R-2）

1. **R-1**：`resolve_ranking` 把无证据候选降级排序、`use_runs` 防空共识；这是报告结论的底线。
2. **R-2**：`review_book(only_current=...)` 让失败回退与警告一致；与 R-1 都涉及 `report.py`，放在同一批减少合并冲突。

验收：`tests/test_report.py`、`tests/test_review.py`、`tests/test_exam_plan.py` 全部通过；旧 version 2/3 报告的页面和 Markdown 快照不变。

### 第 3 批：体验与衔接（Q-4、R-3、R-4）

1. **Q-4**：`qa.html` 的 `found=false` 下一步区块。
2. **R-3**：题型空组说明和 `candidates` 字段（注意更新 `test_exam_plan.py` 的精确断言）。
3. **R-4**：报告页顶部复习进度。

验收：`tests/test_web_settings_qa.py`、`tests/test_web_analysis.py`、`tests/test_exam_plan.py` 全部通过；无 JS 时页面仍可读；旧报告不报错。

### 全量验收

- `uv run pytest -m "not office" -q` 全量通过（预计在现有 800+ 测试基础上新增约 10–14 个测试）。
- `node --check src/lecture_analyzer/web/static/app.js`（如果本轮不改 JS，可只做静态检查；Q-4/R-3/R-4 都不需要 JS）。
- 手工检查：无方案/无引导思考时 `qa_answer` 提示词逐字不变；旧问答记录、旧 version 2/3 报告页面正常；没有数据库迁移、没有新增依赖、没有修改 `prompts/*.md`。
- 不 commit、不 push；改动留在工作区，供统筹方审阅。

## 5. 工作量与优先级汇总

| 编号 | 内容 | 优先级 | 模型调用增量 | 数据库迁移 | 主要文件 |
| --- | --- | --- | --- | --- | --- |
| Q-1 | 检索失败词法兜底 | P1 | 失败路径多 1 次回答调用 | 无 | `pipeline/qa.py`、`qa.html` |
| Q-2 | 追问用完整答案 + 600 字 | P1 | 0 | 无 | `pipeline/qa.py` |
| Q-3 | 零引用警告 | P1 | 0 | 无 | `pipeline/qa.py`、`qa.html` |
| Q-4 | `found=false` 下一步 | P2 | 0 | 无 | `qa.html`、`style.css` |
| R-1 | 无证据候选降级排序，空共识报错 | P1 | 0 | 无 | `pipeline/report.py` |
| R-2 | 失败回退真正用笔记原文 | P1 | 0 | 无 | `pipeline/review.py`、`pipeline/report.py` |
| R-3 | 题型空组显示候选数与总复习入口 | P2 | 0 | 无 | `pipeline/report.py`、`report.html`、`report_render.py` |
| R-4 | 报告页复习进度（复用总复习判断） | P2 | 0 | 无 | `pipeline/review.py`、`web/views.py`、`report.html` |

合计：8 项，8 个源文件/模板/样式文件、6 个测试文件；预计新增 10–14 个测试。没有新增第三方依赖，没有 `SCHEMA_VERSION` 变更。

## 6. 已拍板结论

1. **Q-1**：只在检索**调用抛 `LLMError`** 时用词法命中兜底；检索成功但返回空时保留「课程里没有」的判断。
2. **Q-3**：保留回答、只显示「没有引用任何课程证据」的警告；不改 `found`、不自动重试、不改提示词。
3. **考点答题要求**：不做每个考点逐条显示，守住 M4 的四字段约束；全局答题要求表和按题型写的要点已经覆盖。
4. **追问建议**：本轮不做可点击追问建议。

---

## 执行记录（第二阶段）

执行日期：2026-11-30。分支 `feat/qa-report-round5`，基线 HEAD `4d7e8d3`（v0.3.6）。
本阶段未修改 `prompts/*.md`、未改 `SCHEMA_VERSION`、未新增依赖、未 commit / push；改动留在工作区。

### 第 1 批：问答正确性（Q-2、Q-3、Q-1）

#### Q-2 追问上下文使用完整答案并统一长度

**完成情况：已完成。**

- `pipeline/qa.py`：新增 `HISTORY_ANSWER_CHARS = 600`；`_history_items` 优先读取 `turn.result["final_answer_md"]`，为空时回退 `answer_md`；检索和回答都使用 600 字（检索原来是 200 字）。
- 涉及文件：`src/lecture_analyzer/pipeline/qa.py`。
- 新增测试：`tests/test_qa.py::test_follow_up_uses_tutor_final_answer_and_keeps_more_than_200_chars`（引导思考完整答案进入检索/回答输入；普通回答第 200 字之后的内容仍保留）。
- 兼容：旧记录没有 `final_answer_md` 时回退；普通对话行为不变；不新增模型调用。

#### Q-3 标记「声称有依据但没有有效引用」的回答

**完成情况：已完成。**

- `pipeline/qa.py`：`answer_question` 在 `clean_citations` 后增加 `citation_ok = (not answer.found) or bool(cited)`；仅当 `found=True` 且 `cited` 为空时写 `result["citation_ok"] = False`（正常结果不新增键）。
- `web/templates/qa.html`：回答正文后显示「这条回答没有引用任何课程证据，请结合课程内容核对后再使用。」
- 涉及文件：`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/web/templates/qa.html`。
- 新增测试：`tests/test_qa.py::test_found_without_citations_is_flagged`、`tests/test_web_settings_qa.py::test_qa_page_warns_when_answer_has_no_citations`。
- 兼容：旧记录没有 `citation_ok` 字段，模板按未设置处理；不改变 `found`、不重试、不改提示词；0 新增模型调用。

#### Q-1 检索失败时用词法命中兜底

**完成情况：已完成。**

- `pipeline/qa.py`：`_retrieve` 返回四元组 `(keys, seqs, model, retrieval_fallback)`；只捕获 `LLMError`，保留原有用量记账；调用新增 `_lexical_fallback(tree, question, scored)`（复用 `_retrieve` 已算好的 `scored`，按参考分、最早讲次、K 编号排序，最多 `MAX_KPS`）。没有词法命中时重新抛出原异常。
- 把 `_catalog_section` 里的讲次正则提成 `_lecture_seqs_in_question`，兜底时用它解析「第 N 讲」，并限定在 `ctx.lectures` 内、最多 `MAX_LECTURES` 讲。
- `answer_question` 在兜底时写 `result["retrieval_fallback"] = True`；`web/templates/qa.html` 显示「检索模型不可用，已按问题中的知识点名称查找依据」。任务日志里同时写入异常类型和原因（例如「检索模型不可用（LLMError: …），改用问题中的知识点名称查找」），页面文案不变。`models.retrieve` 保持配置的型号，兜底状态由该字段表达（这是拍板意见允许的「二选一」）。
- 涉及文件：`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/web/templates/qa.html`。
- 新增测试：
  - `tests/test_qa.py::test_retrieval_failure_falls_back_to_lexical_hits`（问题点名第 3 讲、兜底命中 K1、`retrieval_fallback` 为真、证据来自 N1）；
  - `tests/test_qa.py::test_retrieval_failure_without_lexical_hits_still_fails`（没有词法命中仍抛 `LLMError`）。
- 兼容：正常检索路径完全不变；检索成功返回空不兜底；旧记录没有 `retrieval_fallback` 字段；0 新增正常调用，失败路径多一次回答调用。
- 既有测试调整：`tests/test_web_settings_qa.py::test_failed_question_stays_in_thread_and_can_be_asked_again` 的问题改成不含知识点名称的「考试安排是什么？」，否则它会被新的词法兜底救活，无法再验证失败任务留在对话里的行为。测试目的不变，断言未放宽。

**第 1 批测试**：`uv run pytest -q tests/test_qa.py tests/test_web_settings_qa.py` → **16 passed**。

### 第 2 批：报告判断可靠性（R-1、R-2）

#### R-1 无证据候选降级排序，不让老课程出不了报告

**完成情况：已完成（按统筹方拍板版本，不是原方案的「丢弃」）。**

- `pipeline/report.py`：
  - `resolve_ranking` 先收集有效、不重复的候选，再按模型顺序分成「有有效证据」和「没有有效证据」两组；两组各自保持模型顺序，有证据的在前、没证据的接在后面，最后截到 `top_n`。
  - 新增可选参数 `stats: dict[str, int] | None = None`，`stats["demoted"]` 记录无有效证据、被排到末尾的候选数；无效/重复编号不计入。
  - `ModelRun` 新增 `demoted: int = 0`；`_finish_rank` 写入；`generate_report` 只在 `demoted > 0` 时追加 warning「{档案名} 有 N 个候选考点没给出有效证据，已排在它的排名末尾」。
  - `ReportContext.use_runs` 在 Borda 后如果 `consensus` 为空，抛出中文 `LLMError`「模型没有给出所选范围里的有效考点：请换一个模型重新生成，或检查所选的讲和资料范围」。
- 涉及文件：`src/lecture_analyzer/pipeline/report.py`。
- 新增测试：
  - `tests/test_report.py::test_resolve_ranking_demotes_entries_without_valid_evidence`（有证据在前、无证据在后且不消失；全部无证据仍按模型顺序保留；`demoted` 计数）；
  - `tests/test_report.py::test_report_warns_when_model_demotes_candidates_without_evidence`（无证据候选仍出报告，warning 说明已排在末尾）；
  - `tests/test_report.py::test_report_raises_when_no_valid_ranking_entries`（没有任何有效知识点编号时抛 `LLMError`）。
- 兼容：正常模型返回有效证据时不变；只有录音/课件/资料很少的课程仍能出报告；旧 version 2/3 报告不受影响；0 新增模型调用、无迁移。
- 既有测试调整：`tests/test_report.py::test_resolve_ranking_validates_keys_and_evidence` 保持原断言；`tests/test_round3_b1_7.py` 的 `ModelRun(...)` 位置参数仍兼容新增的默认字段。

#### R-2 更新总复习失败时真正回退到笔记原文

**完成情况：已完成。**

- `pipeline/review.py`：`review_book` 新增仅关键字参数 `only_current: bool = False`；为真时只有章节指纹为 `ready` 才使用 `StoredChapter`，`stale` 章节当作没有复习记录，`_entry_view` 改用 `material.fallback_summary(kp)`（各讲笔记原文）。默认 `False`，总复习页/导出行为不变。
- `pipeline/review.py` 的 `update_review_for` 在返回条目时传 `only_current=not generate`；报告失败回退（`generate=False`）因此真正使用当前笔记原文。
- 涉及文件：`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/pipeline/report.py`（调用路径无需改文案）。
- 新增测试：
  - `tests/test_review.py::test_review_book_only_current_uses_notes_for_stale_chapter`（默认仍返回旧要点，`only_current=True` 返回新笔记原文）；
  - `tests/test_report.py::test_report_review_failure_uses_notes_even_with_old_review`（已有旧复习时失败回退用新笔记原文，warning 保持「暂用各讲笔记原文」）。
- 兼容：总复习页面仍显示旧要点并标「待更新」；旧报告已保存的 `summary_md` 不改写；0 新增模型调用、无迁移。

**第 2 批测试**：`uv run pytest -q tests/test_report.py tests/test_review.py tests/test_exam_plan.py` → **45 passed**。

### 第 3 批：体验与衔接（Q-4、R-3、R-4）

#### Q-4 `found=false` 时给出可操作的下一步

**完成情况：已完成。**

- `web/templates/qa.html`：`found=false` 时显示 `.qa-not-found` 区块，保留原结论并给出「换一种问法再问一次」「把范围改为整门课」（有限定范围时）「把课件、题目或笔记作为附件」；给提问表单加 `id="qa-ask"`，所有提示链接指向它。`has_memory` 为假时不显示链接，改为纯文字「这门课还没有可用的课程记忆，先处理至少一讲，再重新提问。」（第二轮审阅修复）。
- `web/static/style.css`：新增 `.qa-not-found { margin: 10px 0 14px; }`。
- 涉及文件：`src/lecture_analyzer/web/templates/qa.html`、`src/lecture_analyzer/web/static/style.css`。
- 新增测试：`tests/test_web_settings_qa.py::test_qa_not_found_shows_next_steps`、`::test_qa_not_found_without_memory_has_no_dead_form_link`。
- 兼容：只在 `found=false` 时出现；旧记录同样适用；0 新增模型调用、无迁移、无 JS。

#### R-3 题型空组给出「为什么空、怎么办」

**完成情况：已完成。**

- `pipeline/report.py`：`plan_sections(plan, points, scoring)` 新增 `scoring` 参数；`in_report = {point.get("key") for point in points}`，`candidates` 只统计不在报告里的知识点，另用独立字段 `assigned_elsewhere` 统计「已在报告但归到别的题型组」的知识点（两者不混用；`OTHER_GROUP` 均为 0）。
- `web/templates/report.html`：空组时按字段区分：
  - `candidates > 0`：「有 N 个知识点适合这种题型，但没排进本次报告的前 M 个，可以在总复习里查看。」M 取 `result.points|length`（本次报告实际列出的考点数），并链接到 `/courses/<课程>/review`；
  - `candidates == 0` 且 `assigned_elsewhere > 0`：「有 N 个知识点适合这种题型，但已经按其他题型排进本次报告。」
  - 两者都是 0：「方案里有这种题型，但所选范围的笔记里没有标注适合它的知识点；可以扩大范围，或按方案重新整理笔记。」
  - 字段不存在（旧 version 3）：保留原来的「这种题型没有排进前列的考点。」
- `pipeline/report_render.py`：Markdown 同步上述三种文案；Markdown 不嵌站内链接，只写「可以在总复习里查看」。
- 涉及文件：`src/lecture_analyzer/pipeline/report.py`、`src/lecture_analyzer/web/templates/report.html`、`src/lecture_analyzer/pipeline/report_render.py`。
- 新增/调整测试：
  - `tests/test_report.py::test_plan_sections_reports_candidate_counts_for_empty_groups`（分别断言「只有已在报告的考点」时 candidates=0/assigned_elsewhere=1，以及「另有一个未进报告的候选」时 candidates=1/assigned_elsewhere=1）；
  - `tests/test_exam_plan.py::test_report_is_grouped_by_question_type`（`groups` 增加 `candidates` 和 `assigned_elsewhere`，页面/Markdown 断言新文案）；
  - `tests/test_web_analysis.py::test_old_plan_report_without_candidates_keeps_old_text`（旧报告缺字段保留原文案）。
- 兼容：正常有候选的组不变；旧 version 2 没有 groups 不走这段；旧 version 3 缺字段保留原文案；报告版本仍为 3（增量字段）；0 新增模型调用、无迁移。

#### R-4 报告页顶部显示本报告考点的复习进度

**完成情况：已完成（复用总复习判断，不另写名称匹配）。**

- `pipeline/review.py`：新增 `review_state(kp, reviewed, reviewed_times)`，返回 `(是否已复习, 距上次天数, 是否该回顾)`；`_entry_view`、课程页 `_kp_row`、报告页共用，包含 `kp.norm_names` 的别名匹配和 `REVIEW_STALE_DAYS` 判断。
- `web/views.py`：`report_view` 从 `CourseMemory(library).tree(course)` 建 `by_key` 和 `by_name`（展开 `kp.norm_names`）；先按 `point["key"]` 找并核对 `normalize_zh(point["name"]) in kp.norm_names`，对不上时按名称/别名再找一次；两次都找不到（知识点已删除/合并/改名，或重建后 key 被别的知识点占用）的不计入分母；返回 `review_progress = {"reviewed", "total", "stale"}`。
- `web/templates/report.html`：header 增加「复习进度：已复习 x/y 个考点（z 个超过 REVIEW_STALE_DAYS 天未回顾）· 去总复习」；`total=0` 时不显示，有考点但未复习时显示 0/N；天数阈值使用模板全局 `REVIEW_STALE_DAYS`，不再写死 7 天。
- 涉及文件：`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/web/views.py`、`src/lecture_analyzer/web/templates/report.html`。
- 新增测试：`tests/test_web_analysis.py::test_report_page_shows_review_progress`（两个考点、其中一个 key 不存在，显示「已复习 1/1」；验证删除/合并的旧知识不计分母）、`::test_report_progress_checks_name_when_key_was_reused`（旧报告 key 被另一个名称的知识点占用时，按名称找到原知识点，不按占用者计数）。
- 兼容：旧报告（v1/v2/v3）没有 `points` 时自动隐藏；状态查看时实时计算，不写入报告 JSON；0 新增模型调用、无迁移；不在每个考点里加状态字段，守住 M4 四字段。

**第 3 批测试**：`uv run pytest -q tests/test_web_settings_qa.py tests/test_web_analysis.py tests/test_exam_plan.py` → **47 passed**。

### 全量测试结果

执行：

```
uv run pytest -m "not office" -q
```

结果：

```
825 passed, 9 skipped, 2 deselected in 255.91s (0:04:15)
```

本轮新增测试 16 个（Q-2 1、Q-3 2、Q-1 2、R-1 3、R-2 2、Q-4 2、R-3 2、R-4 2）；`test_exam_plan.py`、`test_web_settings_qa.py` 的既有用例按新行为做了必要调整（未放宽断言目的）。

### 涉及文件

- 源码/模板/样式：
  - `src/lecture_analyzer/pipeline/qa.py`
  - `src/lecture_analyzer/pipeline/report.py`
  - `src/lecture_analyzer/pipeline/report_render.py`
  - `src/lecture_analyzer/pipeline/review.py`
  - `src/lecture_analyzer/web/views.py`
  - `src/lecture_analyzer/web/templates/qa.html`
  - `src/lecture_analyzer/web/templates/report.html`
  - `src/lecture_analyzer/web/static/style.css`
- 测试：
  - `tests/test_qa.py`
  - `tests/test_report.py`
  - `tests/test_review.py`
  - `tests/test_exam_plan.py`
  - `tests/test_web_analysis.py`
  - `tests/test_web_settings_qa.py`
- 文档：`docs/DESIGN.md`（第 18、21 节）、`docs/IMPROVEMENT_PLAN_ROUND5.md`（本记录）。

### 未做的事与原因

- 没有改 `prompts/*.md`：Q-1/Q-2/Q-3/Q-4 都不需要提示词变更；Q-3 的「K 编号不是出处」提示只作为以后可选的观察项，本轮按拍板意见不改提示词。
- 没有改 `SCHEMA_VERSION`、没有数据库迁移：新字段只写入已有 `qa.result_json` / `report.result_json`，报告页复习进度实时计算。
- 没有新增第三方依赖、没有改 `pyproject.toml` / `uv.lock`。
- 没有改 `app.js`：Q-4/R-3/R-4 全部服务端渲染，不需要 JS 检查。
- 没有做可点击追问建议、没有在每个考点逐条显示答题要求（按拍板意见）。
- 没有 commit / push：改动保留在工作区，供统筹方审阅。

### 偏离意见的地方

- **Q-1 的兜底标记**：采用顶层 `result["retrieval_fallback"] = True`，`result["models"]["retrieve"]` 仍保留配置型号；拍板意见允许「空字符串或 `retrieval_fallback: True` 二选一」，这里选了后者，页面也显示说明。
- **R-3 的 M**：报告 JSON 没有保存 `top_n`，所以取本次报告实际列出的考点数 `result.points|length` 作为「前 M 个」；这比理论 `top_n` 更贴近用户实际看到的报告。
- **R-1 的 `demoted`**：统计的是模型输出里所有有效、不重复但没有有效证据的候选（包括最终被 `top_n` 截掉的尾巴）；warning 只说明「排在它的排名末尾」，不声称它们都出现在最终报告里。

### 统筹方审阅后的修复（第二轮）

统筹方独立复审确认 5 处问题；下面逐条修复并补测试。

#### 1. R-3：空组 candidates 不再把「已在报告、分到别的组」的考点算进去

**已修。**

- `pipeline/report.py` 的 `plan_sections` 增加 `in_report = {point.get("key") for point in points}`；`candidates` 只统计 `item.kp.key not in in_report` 的 `scoring.ranked` 知识点，表示「确实没排进报告的候选」。
- 另加独立字段 `assigned_elsewhere`，统计已在报告里、但题型分到别的组的考点；HTML 和 Markdown 使用单独文案「有 N 个知识点适合这种题型，但已经按其他题型排进本次报告」，不与 `candidates` 混用。旧报告缺字段时仍保留原来的「这种题型没有排进前列的考点」。
- 涉及文件：`src/lecture_analyzer/pipeline/report.py`、`src/lecture_analyzer/web/templates/report.html`、`src/lecture_analyzer/pipeline/report_render.py`。
- 测试调整：
  - `tests/test_report.py::test_plan_sections_reports_candidate_counts_for_empty_groups` 覆盖「只有已在报告的考点」时 `candidates=0, assigned_elsewhere=1`，以及「另有一个未进报告的候选」时 `candidates=1, assigned_elsewhere=1`；
  - `tests/test_exam_plan.py::test_report_is_grouped_by_question_type` 的 `groups` 期望改为 `candidates` 和 `assigned_elsewhere` 分开，页面/Markdown 断言新文案；
  - `tests/test_web_analysis.py::test_old_plan_report_without_candidates_keeps_old_text` 继续验证旧报告缺字段的兼容。

#### 2. R-4：旧报告 key 被别的知识点占用时按名称核对

**已修。**

- `web/views.py` 的 `report_view` 先从 `CourseMemory(library).tree(course)` 建 `by_key` 和 `by_name`（展开 `kp.norm_names`，含别名）；先按 `point["key"]` 找，只有 `normalize_zh(point["name"]) in kp.norm_names` 才采用；key 名称对不上时按归一化名称/别名再找一次；两次都找不到的不计入分母。这样重建课程记忆后 key 被别的知识点占用时，不会把别人的复习状态算给旧报告。
- 涉及文件：`src/lecture_analyzer/web/views.py`。
- 新增测试：`tests/test_web_analysis.py::test_report_progress_checks_name_when_key_was_reused`（key 2 被「后来新建的知识点」占用，报告名称仍是「阿司匹林的剂量分段」，进度按原知识点算 1/1）。

#### 3. Q-4：没有课程记忆时不再生成指向 `#qa-ask` 的死链接

**已修。**

- `web/templates/qa.html` 的 `found=false` 区块按 `has_memory` 分支：有课程记忆时才显示「换一种问法」「改为整门课」「上传附件」等链接；没有课程记忆时只显示纯文字「这门课还没有可用的课程记忆，先处理至少一讲，再重新提问。」
- 涉及文件：`src/lecture_analyzer/web/templates/qa.html`。
- 新增测试：`tests/test_web_settings_qa.py::test_qa_not_found_without_memory_has_no_dead_form_link`（直接写入一条 `found=false` 的旧问答，页面无 `href="#qa-ask"`）。

#### 4. R-4：报告页复习进度的天数使用 `REVIEW_STALE_DAYS`

**已修。**

- `web/templates/report.html` 把「超过 7 天未回顾」改为 `{{ REVIEW_STALE_DAYS }}`，与课程页、总复习页共用 `web/app.py` 注入的模板全局变量，不再写死。
- 涉及文件：`src/lecture_analyzer/web/templates/report.html`。
- 执行记录和 `docs/DESIGN.md` 第 18 节同步改为使用 `REVIEW_STALE_DAYS`；现有 R-4 页面测试继续通过。

#### 5. 空共识的报错文案改为「没有所选范围里的有效考点」

**已修。**

- `pipeline/report.py` 的 `ReportContext.use_runs` 改为抛出「模型没有给出所选范围里的有效考点：请换一个模型重新生成，或检查所选的讲和资料范围」。R-1 已改为降级排序，这个错误只会在所有模型给出的知识点编号都无效（或一个都没给）时出现，跟「有没有证据」无关。
- 涉及文件：`src/lecture_analyzer/pipeline/report.py`。
- `tests/test_report.py::test_report_raises_when_no_valid_ranking_entries` 的匹配文本同步改为「没有给出所选范围里的有效考点」；`docs/DESIGN.md` 和本文件的相关描述同步。

#### 可选改进：Q-1 日志带上检索失败原因

**已做。**

- `pipeline/qa.py` 的兜底日志改为 `report(f"检索模型不可用（{type(exc).__name__}: {exc}），改用问题中的知识点名称查找")`；只影响任务日志，页面提示仍是「检索模型不可用，已按问题中的知识点名称查找依据」。
- `tests/test_qa.py::test_retrieval_failure_falls_back_to_lexical_hits` 增加断言：日志同时包含「检索模型不可用」和原始异常说明。

#### 第二轮测试结果

```text
uv run pytest -m "not office" -q
825 passed, 9 skipped, 2 deselected in 255.91s (0:04:15)
```

本轮共新增测试 16 个（含第一轮 14 个、第二轮 Q-4/R-4 各 1 个）；未修改 `prompts/*.md`、`SCHEMA_VERSION`、依赖；未 commit / push。
