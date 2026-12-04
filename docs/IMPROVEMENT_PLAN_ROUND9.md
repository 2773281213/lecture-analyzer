# 第九轮「提问」改进实施记录

- 方案原文：`%TEMP%\lec_round9\ag_round9_proposal.md`（Antigravity 调研版，统筹方已拍板）
- 分支：`feat/qa-round9`，基线 commit `9573bd0`（v0.5.5）
- 基线测试：`uv run pytest -m "not office" -q` → **1093 passed, 9 skipped, 2 deselected**（9 分 28 秒）
- 真实作业副本（只读）：`%TEMP%\lec_round9\attcopy\pharm_hw.docx`、`virology_hw.pdf`
- 拆题基线：药理学 10 题 / 1 次检索 + 4 次回答；病毒学 100 题全选择 / 5 次检索 + 10 次回答

## 一、本轮清单

| 编号 | 内容 |
| --- | --- |
| R9-1 | 逐题作答题型指引与总复习解耦（`QA_TYPE_FORMAT_GUIDES`）、收紧冗长跑题、完善 `has_choice_prefix` |
| R9-2 | Word 完整渲染 Markdown 表格/多级标题/分隔线/引用/缩进；清理纯净导出残留空格与重复推断前缀；标题降级只实现一份 |
| R9-3 | 超星 PDF 断行括号/孤立选项行归一化 + 无节标题同行选项选择题识别 |
| R9-4 | 推断 / 无依据口径统一、速查表状态修正（`cost_scope` 之外的 `inference` 状态） |
| R9-5 | 课件正文截取边界对齐 + 去停用词滑窗 + 单题孤儿高相关页补漏（考前报告零影响） |
| R9-6 | 页内重答与失败重试闭环修复（保留 `reask_indices`、`reask_index` 精确定位、仅当前作业渲染重答、保持讲次范围） |
| R9-7 | 预览费用区分 Harness+API 混配（`cost_scope`）、联动回答风格、补全自然语言短语识别 |
| R9-8 | 大题量网页可读性与快捷交互（卡片题干摘要 + 一键复制速查答案 + 单轮纯净 Word） |

## 二、硬性规则（统筹方原文）

1. **不改**：`pipeline/review_types.py`、`exam_plans.py`、`llm/harness/*`；不改数据库结构，不加第三方依赖。
2. **不 commit、不 push、不切换或新建分支**，改动留在工作区。
3. **不调用任何付费模型**；`experiments/qa_trial.py` 只用零费用预检。
4. **隐私**：不访问用户真实书库，不打开 `.env` 与任何密钥；探针与临时文件放 `%TEMP%\lec_round9\`。
5. 单题提问调用次数不变（1 检索 + 1 回答）；`prompts/qa_answer.md` 不改。
6. 既有测试只允许改 `tests/test_qa_round8.py` 中 `TYPE_FORMAT_GUIDES` 那一行断言，其他改动须在报告里逐条说明。
7. 代码注释用中文。

## 三、拍板结论（覆盖方案第四节）

1. **默认风格下的选择题也收紧（选 A）**：`default` 与 `concise` 下选择题、判断题只写「**答案：X**」加 1–2 句课程依据，不画表、不写多级小标题；只有 `detailed` 才写干扰项排除。
2. **推断选项进速查表（选 A）**：非 course_only 模式下 `basis=inference` 时模型给出的选项由代码转入 `inferred_choice`，速查表显示「X（推断）」；`course_only=True` 时照旧强制清空 `inferred_choice`、`inferred_md`、`supplement`。
3. **一键重答不纳入推断题（选 B）**：`_unsolved_current_items` 保持只取 `error`、`none`，按钮文案不变；**R9-4 第 5 点不做**，第 1–4 点照做。
4. **单题提问补漏一页孤儿课件页（选 A，附加约束）**：必须复用多题选页的同一套补漏判断（把 `_select_question_pages` 里「未收录但标题多处直击或正文稀有术语明显更强」那段提取成小函数，多题与单题都调用，多题行为逐字节不变）；只在 `build_evidence` 的 `page_chars > 0`、`page_question` 非空、整门课提问时启用，最多补 1 页；`page_chars == 0` 路径完全不变，不触发 `store.page_digests`。
5. **真实模型复验**：由统筹方征求用户同意后执行，不由执行方进行。

## 四、实施进度

（每完成一项立即追加一行）

- [x] 环境确认：工作区干净、基线 1093 passed / 9 skipped / 2 deselected；本文件已建立。
- [x] **R9-1 完成**：`pipeline/qa.py`（新增 `QA_TYPE_FORMAT_GUIDES` / `QA_TYPE_FORMAT_GUIDES_DETAILED`，`_batch_type_guidance(plan, questions, answer_style)` 改读逐题专用格式说明、仍用 `resolve_target_types` 取方案名与 `rules`，`_answer_multi` 传 `ctx.answer_style`，`has_choice_prefix` 放宽到 `###`/`正确答案：`/`A（隐蔽期）`）、`prompts/qa_answer_batch.md` 第 10 行、`tests/test_qa_round8.py`（`TYPE_FORMAT_GUIDES` → `QA_TYPE_FORMAT_GUIDES` 断言与 import）。定向测试：`tests/test_qa_round9.py::test_r9_1_*` 通过。
- [x] **R9-2 完成**：`pipeline/qa.py:clean_citations`（私用区哨兵 `_STRIP_MARK` + `_STRAY_SPACE` 清掉被剥引用留下的悬空空格）、`pipeline/qa_export.py`（新增 `strip_inference_prefix`、`demote_headings`、`_docx_table`、`_docx_text_runs`，重写 `_docx_markdown_blocks` 支持表格/四级标题/分隔线/引用/二级缩进/行内代码，`_docx_choice_table` 复用 `_docx_table`，导出与 `_inference_text` 接入标题降级与前缀去重）、`web/qa_page.py` + `web/templates/qa.html`（回答正文与推断区共用同一套函数）。回归：`_docx_choice_table` 生成的 `word/document.xml` 与改动前逐字节一致（SHA256 相同）。第八轮产物回放：case1 悬空空格 121→0、行尾空格 42→0；case3 part2 49→0、part3 14→0；case4 detailed 21→0、concise 7→0；Word 原始 `|`/`####`/`---` 全部 0，`testzip()` 均通过，真表格 0→5/0→5/0→1。
- [x] **R9-3 完成**：`pipeline/qa_questions.py`（新增 `_normalize_question_body`、`_has_inline_options`，`_to_question` 归一化题干、`_looks_like_choice` / `_infer_question_type` 增加同行选项判定）。真题副本探针：`pharm_hw.docx` 仍 10 题（empty 7 / short 2 / essay 1）、1 检索 + 4 回答；`virology_hw.pdf` 仍 100 题全 choice、5 检索 + 10 回答，`broken_paren` 100→0、`standalone_opt_line` 100→0。Batch 1 定向套件：122 passed。
- [x] **R9-4 完成（第 1–4 点，第 5 点按拍板 #3 不做）**：`pipeline/qa.py`（`_NOT_FOUND_TEXT` / `_NOT_FOUND_PREFIX` 把「答案写着课程中没有找到依据却标 inference」的题归回 none 并把余下说明移入 `inferred_md`；`_merge_multi` 为 inference 题补「**推断选项：X**」、为 none 题的推断选项写进推断汇总）、`pipeline/qa_export.py:choice_quick_entries`（`raw_basis == "inference"` 时显示「推断」且 `state="inference"`，不再误标 `—`/none）、`prompts/qa_answer_batch.md` 第 6–7 行（推断选项口径）。`_unsolved_current_items` 未改（仍只取 error/none），按钮文案不变。测试 `test_r9_4_*` 通过。
- [x] **R9-5 完成**：`pipeline/report_input.py`（`_excerpt_with_grams` 起点对齐到换行/句末标点并避开 `$...$` 与 `**`，新增 `_safe_excerpt_start`；`build_multi_evidence` 用去停用词的领域词定位滑窗、该页零命中才退回原始 2-gram；`_rank_page_refs` 主键改为「领域词正文命中 + 2×标题命中」；`build_evidence` 在 `page_chars > 0` 且整门课范围下调用新增的 `_rescue_single_question_page`，最多补 1 页并挂到最相关知识点下；补漏门槛提取为多题、单题共用的 `_rescue_orphan_page`，多题路径行为不变）。测试 `test_r9_5_*` 通过（含 300 页噪声不误召、`page_chars=0` 不读 `page_digests`）。
- [x] **R9-6 完成**：`web/qa_page.py`（新增 `_current_homework_turn_ids`、`_current_homework_lecture_id`、`_validated_reask_indices`；`ask()` 接收并校验重试表单里的 `reask_index`，写入 `params["reask_indices"]`；`reask()` 单题优先按 `reask_index` 精确定位、未勾提示讲次时沿用原作业讲次）、`web/templates/qa.html`（只对当前作业轮渲染重答与讲次模板、卡片带 `reask_index`、失败任务卡片补齐题号/图片识别徽章与 `reask_indices` 隐藏域）。测试 `test_r9_6_*` 通过。
- [x] Batch 2 定向套件：164 passed（`test_qa*.py` + `test_report.py` + `test_round3_b1_7.py` + `test_web_settings_qa.py`）。
- [x] **R9-7 完成**：`pipeline/qa.py`（`_COURSE_ONLY_PATTERN` 增「严格按课件/老师讲的/课程」「只按…」；`_CONCISE_STYLE_PATTERN` 增「简洁一点/简洁版/简明一点/简明扼要/只要要点」；`_estimate_multi_cost(..., answer_style=)` 改为返回 `(low, high, cost_scope)`，选择题批基准输出降到 800–1 600 token、`concise`×0.7、`detailed`×1.5；`preview_homework(..., answer_style=)` 增加 `cost_scope`，旧字段全部保留）、`web/qa_page.py:preview_attachments`（读 `answer_style` 并校验）、`web/static/app.js`（预览请求带 `answer_style`、风格下拉联动刷新、`formatPreview` 按 `cost_scope` 分别显示「约 $X–$Y」「API 步骤约 $X–$Y（另一环节使用本机 Harness 订阅额度）」「使用本机 Harness 订阅额度」「API 档案未填单价，无法估算费用」）。测试 `test_r9_7_*` 通过。
- [x] **R9-8 完成**：`web/templates/qa.html`（题干折叠栏带 40 字摘要、速查条「复制全部答案」按钮与 `data-qa-key-item`、单轮导出的「纯净 Word」链接）、`web/static/app.js`（`copyPlainText` 优先 Clipboard API、退回临时 textarea；按每 10 题一行拼接；按钮短暂显示「已复制」）、`web/static/style.css`（`.qa-quick-head` / `.qa-q-snippet`）。测试 `test_r9_8_*` 通过。
- [x] `docs/DESIGN.md` 第 21 节同步：逐题格式说明与总复习分开维护（含原因）、拆题归一化、单题孤儿页补漏与截取边界、推断口径、`cost_scope`、重答闭环与标题降级/纯净版清理、速查一键复制与题干摘要。
- [x] Batch 3 验证：`node --check src/lecture_analyzer/web/static/app.js` → OK；`uv run python experiments/qa_trial.py --pharm … --virology …`（零费用 dry-run）→ 药理学整份 10 题 / 1 检索 + 4 回答，病毒学 1-10,27-36 共 20 题 / 1 检索 + 2 回答。
- [x] **全量回归**：`uv run pytest -m "not office" -q` → **1102 passed, 9 skipped, 2 deselected**（0 失败；比基线多 9 个新增用例）。

## 五、统筹方复核后的修复

- [x] **修复 1（P1）`$$…$$` 独立公式边界**：`pipeline/report_input.py` 新增 `_formula_bounds`（先按不重叠方式数 `$$` 判断是否落在独立公式里，再抹掉已配对的 `$$` 按 `$` 奇偶判断行内公式）与 `_last_unpaired_dollar`、`_keeps_hits`；`_safe_excerpt_start` 改为「落在公式里 → 先退回公式开头；守卫不允许（会把右侧已命中术语挤出窗口）→ 尝试前移到闭合 `$$` 之后；再不行保持原起点」。测试 `test_r9_fix1_display_formula_boundary_keeps_dollars`。
- [x] **修复 2（P1）字母列举误判选择题**：`pipeline/qa_questions.py:_INLINE_OPTION` 增加 `(?![A-H]\s*[.．、)）])`，标点后必须跟着真正的选项正文才计数；`_has_inline_options` 注释同步。反例「A、B、C、D、E五型肝炎病毒…」「比较A、B、C三类抗心律失常药…」「简述HBV的A、B、C、D基因型…」「维生素B1 / A型和B型」均不判 choice，正例（同行四选项、两列排布、超星断行）照旧。测试 `test_r9_fix2_letter_lists_are_not_choice_questions`。
- [x] **修复 3（P1）「没有找到依据」判定收紧**：`pipeline/qa.py` 用 `_leading_not_found`（剥掉开头空白与 `**`/`>`/`#`/列表符号/编号后，只有**以这句话开头**才归回 none）替换原来的 `in` 判断，正文中间出现这句话时保持 `inference` 且不再丢内容；开头情形的余下说明仍移入 `inferred_md`；`course_only` 仍全部清空。测试 `test_r9_fix3_not_found_prefix_only_at_start`。
- [x] **修复 4（P2）提示词自相矛盾**：`prompts/qa_answer_batch.md` 第 7 行加粗句改为「**没有课程证据时不要编造；推断出的选项只能配 basis=inference，不能标成 course；只用课程内容时不要给推断选项**」，与第 6 行一致。测试 `test_r9_fix4_answer_batch_prompt_basis_wording`。
- [x] **修复 5（P2）句中删引用留双空格**：`pipeline/qa.py` 新增 `_STRIP_MARK_GAP`，哨兵两侧都有空格时只保留一个（左侧原本没空格就不凭空加）；`tests/test_round3_review_fixes.py` 与 `tests/test_qa.py::test_clean_citations_and_excerpt` 的期望串同步改为单空格（修正旧缺陷，不是放松断言）。断言并入 `test_r9_2_clean_citations_no_stray_space_and_docx_tables_headings`。
- [x] 修复后验证：全量 `uv run pytest -m "not office" -q` → **1106 passed, 9 skipped, 2 deselected**（0 失败）；`node --check` OK；两份作业副本仍 10 题（empty 7 / short 2 / essay 1，1 检索 + 4 回答）与 100 题全 choice（5 检索 + 10 回答），`broken_paren` / `standalone_opt_line` 均 0；第八轮产物导出回放指标与修复前一致（悬空空格 0、Word 原始 `|`/`####`/`---` 0、`testzip()` 通过）。
- [x] **第二次复核修复 1（P1）括号字母列举**：`pipeline/qa_questions.py:_INLINE_OPTION` 再加一层 `(?![、，,；;。])`——选项标点后的正文不能以列举分隔符开头，`甲型（A）、乙型（B）、丙型（C）流感病毒的区别` 不再判为选择题；`（A）潜伏期 （B）隐蔽期 （C）成熟期 （D）释放期`、`(A) xx (B) yy (C) zz` 仍判为选择题。反例与正例都并入 `test_r9_fix2_letter_lists_are_not_choice_questions`。
- [x] **第二次复核修复 2（P2）孤立 `**`**：`pipeline/qa.py:_leading_not_found` 改为交替剥离开头的标点与 Markdown 标记（最多 4 轮，直到不再变化），`**课程中没有找到依据。**材料只讲了X` → `材料只讲了X`，推断区不再残留孤立 `**`。断言并入 `test_r9_fix3_not_found_prefix_only_at_start`。
- [x] 第二次复核修复后验证：`uv run pytest -m "not office" -q tests/test_qa_round9.py tests/test_qa.py tests/test_qa_multi.py tests/test_qa_attachments.py` → **103 passed**；全量 `uv run pytest -m "not office" -q` → **1106 passed, 9 skipped, 2 deselected**（0 失败）；`node --check` OK；两份作业副本拆题结果与批次数不变（10 题 / 1 检索 + 4 回答；100 题全 choice / 5 检索 + 10 回答，`broken_paren` 与 `standalone_opt_line` 均 0）。





