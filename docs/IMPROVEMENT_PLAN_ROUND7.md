# 第七轮改进方案：提问功能的交互、导出、输入补盲与可控预览

> 基线：分支 `feat/qa-homework-round6`（第六轮收口工作区，未 commit，全量 `900 passed / 9 skipped`）。
> 约束：不改数据库结构（`result_json` 仅加可选字段）；单题路径默认行为不变；不加第三方依赖；复用已有模块；代码注释中文；不 commit/push；不访问用户真实书库 `F:\桌面文件\2026秋复习`。

## 一、改进方案（R7-1 至 R7-7）

### R7-1：逐题卡片页内操作（重答/补充讲次提示 + 一键重答未找到/失败题 + 状态筛选）
- **价值**：代替手打「第 9 题，答案在第八讲及第九讲…」，一键补救单批失败或未找到的题，100 题快速定位需复核项。
- **改法**：
  - `qa.html` / `qa_page.py` / `app.js` / `style.css`：
    1. 每张题目卡片加 `<details class="qa-reask">` 行内轻表单（无需 JS 也可提交）：含可选「提示讲次」（从已处理讲次勾选，最多 3 讲）、补充说明框、可选风格切换；沿用现有 CSRF、表单大小限制和服务端校验（`reask_label` 必须存在于该对话历史 `questions[]` 中，讲次必须属于本课程且已整合，由服务端拼装规范追问句，不把未经校验的标签原样拼进提示词）。
    2. 整轮汇总栏在 `missing + failed > 0` 时提供「重答未找到/失败的 N 题」按钮，单次上限 30 题（超过时提示分批或填范围）。
    3. 前端轻量状态筛选芯片（全部 / 有依据 / 推断 / 未找到 / 失败）；多题超过 20 题时底部「出处」默认折叠。
- **优先级**：P0；额外调用 0（仅点击重答时按目标题数计费）。

### R7-2：逐题作答导出（Markdown + 纯标准库 Word `.docx`）+ 打印优化
- **价值**：便于学生直接交 Word 作业、核对 100 题超星答案和离线复习。
- **改法**：
  - 修复 `pipeline/qa.py` `_merge_multi` 漏写选择题 `choice` 的问题。
  - 新增 `src/lecture_analyzer/pipeline/qa_export.py`（纯标准库，零第三方依赖）：
    - `merge_thread_questions(turns, turn_id=None)`：默认以最近一次整卷为底、用后续 `reask=True` 追问轮按题号覆盖生成最新完整作业；各轮卡片保留「仅导出本轮」。
    - `render_qa_markdown(..., clean=False)`：顶部概览 + 选择题 ≥3 题时生成答案速查表 + 逐题内容 + 底部展开出处清单（复用 `report_render.evidence_text`）；`clean=True` 剥离 `[N1]` 引用编号并省略出处清单。
    - `render_qa_docx(...)`：纯标准库 `zipfile` + `xml.etree.ElementTree` 生成标准 OOXML（UTF-8，正确转义 `& < >` 及非法 XML 控制字符，公式保留可读文字），支持标题、加粗、段落、列表、选择题速查表；用 `zipfile.testzip()` 和 `_read_docx()` 往返测试验证。
  - `web/qa_page.py` 新增 `GET /courses/{course_id}/qa/{thread}/export.md` 与 `export.docx`；`qa.html` 与 `app.js` / `style.css` 补全导出入口与打印样式（表单 `no-print`，打印前展开 `.qa-item-question`）。
- **优先级**：P0；额外调用 0。

### R7-3：回答风格（「简练标准答案」vs「详细讲解」）+ 题型与考试方案结合
- **价值**：满足用户在「简练标准答案」与「详细讲解」间反复切换的需求，并按名词解释/简答/论述/选择等题型套用考试方案答题要求。
- **改法**：
  - `answer_style: Literal["default", "concise", "detailed"] = "default"`：默认「默认」（单题系统提示词逐字不变）；显式选择记来源 `select` 并在对话内沿用；未显式选择时窄短语自动识别（`简练|标准答案|要点版|背诵版` → `concise`；`详细一点|详细讲解|展开讲|详细说明` → `detailed`）。
  - `qa_questions.py`：`Question` 新增可选 `question_type: str = ""`，优先把 `block.section_title` 交给 `exam_plans.normalize_type()`，无节标题时只对高确定性线索识别。
  - `qa.py` `_question_block` 附带题型；`exam_plans.py` 增加 `_PLAN_USES["qa_multi"]` 引导按题型套用考试方案 `answer_rules`；`qa_answer_batch.md` 注入 `{{style_rule}}`。
- **优先级**：P1；额外调用 0。

### R7-4：提交前拆题与调用/费用预览 + 「只答部分题」+ 检索前缀顺序优化
- **价值**：提交前看清题数、调用批次数与粗略费用区间，支持新传附件只答指定题号/范围；调整检索批顺序使静态目录前置，**对支持自动前缀缓存的接口有效**（本轮不改适配器缓存行为，Claude 适配器未设 `cache_control`，不宣称通用 30–50% 降费）。
- **改法**：
  - `qa.py` 新增 `preview_homework(...)`，`qa_page.py` 新增 `POST /courses/{course_id}/qa/preview`（只读、不调模型、校验 CSRF，复用现有附件读取与大小限制）；前端上传/删除附件后异步展示预览条与可选范围输入 `question_range`。
  - `answer_question()` 支持 `question_range` 及新传附件时问题框里明确的「只答/只做第 X 题」过滤，保留原题号 `index`/`label` 并记 `filtered_from`；有附件时允许问题框留空并补默认问题。
  - `_prepare_retrieve` 将静态「提问范围 / 课程知识点 / 各讲大纲」置于「本批题目」之前，`qa_retrieve_batch.md` system 提示词去掉动态 `{{count}}`（题数放末尾 `ask`）。
- **优先级**：P1；额外调用 0。

### R7-5：DOCX 读取增强（自动编号还原 + 内嵌图片提取 + 公式文字保留）
- **价值**：防止 Word 自动编号作业丢失题号退回单题 8 KP 模式，保留医药 Word 作业中的化学结构式/图表与公式文字。
- **改法**：
  - `qa_attachments.py` `_read_docx`：解析 `word/numbering.xml` + `<w:numPr>` 还原编号前缀；读取 OMML `<m:t>` 公式文字；按 `word/_rels/document.xml.rels` 与 `<a:blip>` 提取内嵌位图，严格复用 `MAX_XML_BYTES` / 单图解压上限与 `image_budget` 防压缩炸弹，格式不支持的图片静默跳过不中断。
- **优先级**：P1；额外调用 0。

### R7-6：拍照/扫描版作业按需转文字进入逐题模式
- **价值**：手机拍照试卷、无文字层扫描 PDF 可按需先转文字再走逐题模式。
- **改法**：
  - 单张图片一律默认不做识别（保单题看图零增量）；预览条检测到 ≥2 页扫描 PDF 或 ≥2 张图片时**主动提示但默认不勾选**，仅当用户显式勾选 `ocr_multi=1` 时启用。
  - 复用 `cfg.profile_for_step("page_digest")` 与 `PageDigestBatch`，新建 `prompts/qa_ocr_homework.md`，单次上限 `MAX_OCR_PAGES = 12` 页，记账步骤 `"qa_ocr"`；档案不可用 / `LLMError` / 识别不足 3 题时无损退回现有单题看图路径。
- **优先级**：P2；仅勾选开启时每 4–6 页增 1 次 `page_digest` 调用。

### R7-7：真实模型端到端验收脚本（本轮只准备、不运行）
- **价值**：等用户授权后即可一键用隔离副本书库做可控费用的真机验收。
- **改法**：脚本放系统临时目录（不入库），从只读副本书库二次拷贝到临时目录运行，内置 `--max-usd 1.50` 费用熔断，覆盖药理 10 题、Q9 详细追问、病毒学 20 题子集及可选扫描件用例。
- **优先级**：P0（本轮仅准备脚本与运行说明，不发起真实 API 调用）。

## 二、考虑过但不建议做
1. 逐题作答支持「引导思考（tutor）」（成本翻倍且 10–100 题难读，单题已支持）。
2. 引入本地 OCR 引擎或 `python-docx` 等第三方依赖（违背零新依赖约束）。
3. 重答单题时原地覆写旧轮次 JSON（破坏对话可追溯性；改用合并导出）。
4. 按知识点星级重排整卷题号（打乱学生交作业和核对顺序）。
5. 给单题路径默认开启全课件无标注页兜底（保持单题默认行为不变）。
6. 新增数据库表（违背不改库结构约束）。
7. 无上限一键重答全部缺失题（保留 30 题单次保护上限）。

## 三、拍板结论（2026-12-01）
1. **R7-6 扫描件逐题**：纳入本轮（第 3 批）；≥2 页扫描 PDF 或 ≥2 张图片时预览条主动提示但**默认不勾选**，用户勾选才启用；单张图片不做识别。
2. **R7-2 导出格式**：同时做 Markdown + 纯标准库 `.docx`（公式保留可读文字，正确转义 XML 与控制字符，往返校验）。
3. **R7-2 合并导出**：默认导出合并最新重答的完整作业，各轮卡片保留「仅导出本轮」。
4. **R7-3 回答风格**：默认值为「默认」（单题提示词逐字不变），配合窄短语自动识别；多题不默认切「简练」。
5. **R7-7 真实模型验收**：本轮只准备脚本放系统临时目录、不运行，等用户授权后再跑。
6. **修正项**：检索前缀顺序优化如实描述「对支持自动前缀缓存的接口有效」，不改各适配器缓存逻辑；R7-1 服务端严格校验 `reask_label` 和 `hint_lectures`；R7-4 预览接口校验 CSRF 且只读不调模型；R7-5 提取图片严格限制解压大小与数量并跳过不支持格式。

---

## 四、实施进度记录

- **第 1 批（R7-4 + R7-3）完成**：
  - 改动文件：`pipeline/qa_questions.py`（`Question.question_type` + 节标题/高确定性题干题型推断）、`exam_plans.py`（新增 `_PLAN_USES["qa_multi"]`）、`prompts/qa_retrieve_batch.md`（system 提示词去掉动态 `{{count}}`）、`prompts/qa_answer_batch.md`（新增 `{{style_rule}}` 与题型格式提示）、`pipeline/qa.py`（`answer_style` 三档与窄短语识别、`question_range` 与新传附件子集过滤、`preview_homework` 纯本地预览、检索批静态目录/大纲前置——对支持自动前缀缓存的接口有效）、`job_handlers.py`、`web/qa_page.py`（`POST /courses/{id}/qa/preview` 校验 CSRF 且只读、有附件允许空问题框）、`web/templates/qa.html`、`web/static/app.js`、`web/static/style.css`。
  - 新增测试：`tests/test_qa_round7.py` 5 个测试（默认单题提示词不变与风格规则、题型与考试方案结合、范围过滤与子集提问、多批检索前缀稳定、预览接口与空问题框）。
  - 测试结果：`tests/test_qa_round7.py` + `test_qa_multi.py` + `test_qa.py` + `test_qa_attachments.py` + `test_web.py` + `test_round4_learning.py` 全部通过（122 passed）；`node --check app.js` 通过；真实作业副本探针通过（`pharm_hw.docx` 10 题、`virology_hw.pdf` 100 题全选择题 0 脏数字 0 节标题残留）。
- **第 2 批（R7-1 + R7-2）完成**：
  - 改动文件：新增 `pipeline/qa_export.py`（`merge_thread_questions` 合并最新追问并自动重编冲突证据 ID、`render_qa_markdown` 含速查表/纯净版/出处清单、`render_qa_docx` 纯标准库 OOXML 生成并转义 XML 与非法控制字符）、`pipeline/qa.py`（修复 `_merge_multi` 漏写选择题 `choice`）、`web/qa_page.py`（新增 `POST /courses/{id}/qa/reask` 严格校验 CSRF/标签/课程讲次且一键重答上限 30 题，新增 `export.md`/`export.docx` 下载路由）、`web/templates/qa.html`（页顶与单轮导出按钮、状态筛选芯片、卡片内重答/讲次提示表单、一键重答未找到/失败按钮、>20 题默认折叠底部出处、打印 `no-print`）、`web/static/app.js`（筛选芯片交互、打印展开 `.qa-item-question`）、`web/static/style.css`。
  - 新增测试：`tests/test_qa_round7.py` 新增 3 个测试（累计 8 个）：重答服务端校验与 30 题上限、跨轮证据冲突重编合并与 Markdown/Word 导出往返校验（`zipfile.testzip()` + `_read_docx`）、`_merge_multi` 包含选择题 `choice`。
  - 测试结果：`test_qa_round7.py` + `test_qa_multi.py` + `test_qa.py` + `test_web.py` + `test_web_analysis.py` 全部通过（128 passed）；`node --check app.js` 通过；真实作业副本探针通过（`pharm_hw.docx` 10 题、`virology_hw.pdf` 100 题全选择题 0 脏数字 0 节标题残留）。
- **第 3 批（R7-5 + R7-6）完成**：
  - 改动文件：`qa_attachments.py`（`_read_docx` 增强：解析 `word/numbering.xml` + `<w:numPr>` 还原 Word 自动编号、同步收集 OMML 公式 `<m:t>` 文字、按 `document.xml.rels` 与 `<a:blip>` 提取内嵌位图并复用 `MAX_XML_BYTES` 与 `image_budget` 防压缩炸弹，跳过不支持/损坏图片；`read_attachments` 增加可选 `max_image_pages`）、新增 `prompts/qa_ocr_homework.md`、`pipeline/qa.py`（`_ocr_homework_attachments` 按需复用 `page_digest` 看图档案转写 ≥2 页纯图/扫描件，单次上限 12 页，记账步骤 `qa_ocr`；单张图片一律不识别；无看图档案、`LLMError` 或不足 3 题时无损退回单题路径）、`job_handlers.py`、`web/qa_page.py`、`web/templates/qa.html`、`web/static/app.js`、`web/static/style.css`（预览条检测到 ≥2 页扫描件时主动提示但默认不勾选）。
  - 新增测试：`tests/test_qa_round7.py` 新增 2 个综合测试（累计 10 个）：DOCX 自动编号拆题/OMML 公式/内嵌图片与不支持或超大图片静默跳过/纯截图 DOCX；扫描件默认不触发/单张图强制不触发/2 页扫描件进逐题与 `qa_ocr` 记账/失败与不足 3 题无损降级/14 页截断到 12 页。
  - 测试结果：`test_qa_round7.py` + `test_qa_attachments.py` + `test_qa_multi.py` + `test_qa.py` 全部通过（96 passed）；`node --check app.js` 通过；真实作业副本探针通过（`pharm_hw.docx` 10 题、`virology_hw.pdf` 100 题全选择题 0 脏数字 0 节标题残留）。
- **第 4 批（R7-7 验收脚本准备 + `DESIGN.md` 更新 + 全量验收）完成**：
  - 改动文件：`docs/DESIGN.md`（更新第 21 节覆盖第七轮全部新增能力，检索前缀顺序如实写明「对支持自动前缀缓存的接口有效」）。
  - 真实模型验收脚本（不入库、未运行真实 API）：已写入 `%TEMP%\qa_round7_e2e_real.py` 并通过 `py_compile` 与 `--help` 校验；强制拒绝原书库路径、自动二次拷贝副本书库到独立临时目录、内置 `--max-usd 1.50` 费用熔断与 `--dry-run` 零费用预检，覆盖 `pharm` / `reask` / `viro` / `scan` 四组用例。
  - 最终全量验收：`uv run pytest -m "not office" -q` → **910 passed, 9 skipped, 2 deselected in 266.11s**（较基线 900 新增 10 个测试）；`node --check src/lecture_analyzer/web/static/app.js` 通过；两份真实作业副本探针通过。未 commit、未 push、未访问用户原书库。

---

## 五、独立复审后的修复（Antigravity 第七轮复审）

- **P1-1 多附件分节作业页内重答**：`qa.py` 新增 `label_base()`（剥离「2-」附件前缀），`_section_of_label` / `_label_matches_section` / `_label_matches_number` 全部按原始显示编号比较；`_followup_note` 在无节号时给出完整示例（不再出现「、第 3 题」）；页内重答改为把目标题的全局序号作为结构化参数 `reask_indices`（`qa_page.py` → `job_handlers.py` → `answer_question` → `_followup_questions`）确定地取回原题，`_canonical_ref_text` 遇到附件前缀改用全局序号拼引用。新增测试 `test_review_reask_multi_attachment_sections_and_numbering`（双附件分节重答命中「2-一、1」、双附件无节重答命中「2-1」、重号提示完整）。测试：`test_qa_round7.py`+`test_qa_multi.py`+`test_qa.py` 94 passed。
- **P1-5 只答部分题后追问越过本轮**：`qa.py` 新增共用函数 `current_homework_items()`（遇到「非追问的多题轮」即止步，不再要求本轮 ≥3 题），`_followup_questions` 与 `qa_page._thread_homework_items` 都改为调用它；`_followup_questions` 同时支持按 `reask_indices` 定位。新增测试 `test_review_partial_answer_then_followup_stays_in_current_homework`（第 1 轮 10 题、第 2 轮只答 2 题，追问「第 5 题」不再答到旧作业）。测试同上 94 passed。
- **P1-2 `.docx` 导出规范化**：`qa_export.py` 的 `_docx_run` 把换行拆成多个 `<w:t>` 并用 `<w:br/>` 连接（不再把 `\n` 写进 `<w:t>`）；`_docx_choice_table` 在 `<w:tblPr>` 后补 `<w:tblGrid>` 与每列 `<w:gridCol>`（`_DOCX_TEXT_WIDTH=9360` 按「题号 | 答案」均分）。新增测试 `test_review_docx_export_grid_and_line_breaks`（检查 `word/document.xml` 有 `tblGrid`/`gridCol`、`<w:t>` 内无原始换行、多行题干与多行推断往返仍按行读出）。`test_qa_round7.py` 19 passed。
- **P1-3 含「判断」字样的选择题**：`qa_questions.py` 新增 `_CHOICE_WORD_HINT`（单选/多选/选择题，不含判断题）与 `_option_lines()`；`_infer_question_type` 仅当选项行 <2 且无这些字样时才按「判断/是非/正误」判为判断题，`_looks_like_choice` 复用 `_option_lines`。新增测试 `test_review_judge_word_with_options_stays_choice`（A–D 选项 + 「请判断」→ choice；真判断题仍为 judge）。
- **P1-4 题号范围解析**：`qa.py` 重写 `_parse_range_refs`：先按列表分隔符 `[,，、;；]|和|与|及` 切分，`_RANGE_SPACE` 去掉范围符号两侧空格（`1 - 5`/`1 到 5`/`1 ~ 5` → 1–5），后续题号继承最近一次显式节号（`二、1、3`、`二、1-3、5`），题号展开仍复用 `_expand_number_spec`；纯中文数字段只在后面还有题号时才当节标题（`第三题`、`第九到第十二题` 不受影响）。新增测试 `test_review_range_parser_spaces_and_section_inheritance`，覆盖新旧写法。
- **P1-6 扫描件识别三处**：`qa.py` 新增 `_scanned_contents()`/`_scanned_pages()`（把「没文字但图片额度被前面附件用尽、被截断」的附件也算扫描件，预览与 `ocr_multi` 判断共用）；`_ocr_homework_attachments` 的 `LLMError` 降级改用 `list(contents)`（默认 8 张图），重读判断改为 `page_count > len(images)`；`qa_attachments._read_docx` 纯图时 `page_count` 用文档内有效图片总数（含超出额度的），`truncated` 如实标记；`preview_homework` 的 `scanned` 分支 `truncated` 合并附件截断标记。新增测试 `test_review_scanned_limits_and_ocr_fallback`（OCR 失败只发 8 张图；10 图纯图 DOCX 报 page_count=10/truncated 并在识别前重读 10 张；额度耗尽后的 2 页扫描件仍判 scanned 并触发识别）。
- **P2-7 DOCX 编号健壮性**：`qa_attachments.py` 的 `_docx_numbering` 跳过非数字 `ilvl`（`<w:lvlText/>` 缺 `w:val` 也不再抛错）；`_DocxNumberTracker` 改用 `_PERCENT_LEVEL` 一次性正则替换 `%n`：越界 `%n` 连同前面的分隔符一起清掉（不再残留 `%2`、也不再出现 `5..`）、`%10` 不会被 `%1` 误替换、父层没出现时用父层 `start`；段落文字改由 `_docx_paragraph_text` 提取，`<w:br/>`/`<w:cr/>` 还原成换行。新增测试 `test_review_docx_numbering_robust_to_bad_values`。
- **P2-8 图文混排 DOCX 逐题带图**：`qa_attachments._read_docx` 在有正文时按图片出现位置插入「【图 N】」标记，并在 `_extract_docx_images` 返回「成员路径 → 图片编号」；`qa.py` 的 `_placeholder_images` 扩展为「纯图占位题按页取图 + 题干含【图 N】的题按编号取图」，图片随该题所在的检索批、回答批发送，`_unique_attachment_contents` 按附件与图片编号去重。新增测试 `test_review_docx_mixed_images_follow_their_question`（第 2 题带图的 4 题 DOCX：检索批 1 张图、回答批第一批 1 张、第二批 0 张，题干保留【图 1】）。
- **P2-9 前端预览控件**：`app.js` 新增 `resetRangeField()`（非逐题模式清空并禁用题号范围）与 `hidePreview()`（隐藏预览、清文字、重置范围与 OCR 控件）；预览返回非 multi 时清空禁用范围框，请求失败（含 403/500 非 JSON）走 `catch` 隐藏旧预览。新增测试 `test_review_frontend_preview_resets_range_and_hides_on_failure`；`node --check src/lecture_analyzer/web/static/app.js` 通过。
- **本轮定向测试**：`tests/test_qa.py` + `test_qa_multi.py` + `test_qa_round7.py` + `test_qa_attachments.py` + `test_web.py` + `test_report.py` → 144 passed。
- **最终验收**：`docs/DESIGN.md` 第 21 节同步（题号范围写法、判断/选择题判定、纯图 DOCX 页数与【图 N】标记、OCR 失败回默认图片上限、扫描件判定共用、重答结构化序号、追问止步规则、导出表格 grid 与 `<w:br/>` 分行）。`uv run pytest -m "not office" -q` → **919 passed, 9 skipped, 2 deselected in 286.09s**（较第七轮基线 910 新增 9 个测试，均在 `tests/test_qa_round7.py`）；`node --check src/lecture_analyzer/web/static/app.js` 通过。真实作业副本只读探针：`pharm_hw.docx` 拆出 10 题、预览 1 次检索 + 4 次回答；`virology_hw.pdf` 拆出 100 题（全部选择题、0 纯数字噪声、0 节标题残留）、预览 5 次检索 + 10 次回答。复审复现脚本 `verify_r7.py` 复跑：`has tblGrid: True`、`newline inside w:t: False`、`"1 - 5"`/`"1 到 5"`/`"1-5"` 均展开为 1–5、`"二、1、3"` → 二节第 1、3 题。未 commit、未 push、未访问用户真实书库。

---

## 六、发布前修复与发版准备（v0.3.8 收口）

- **1. P1（已修）：前置带图有字附件占满放宽图片额度时，`ocr_multi=True` 跳过识别且单题发 12 图**
  - **改动**：`pipeline/qa.py` 新增 `_is_scanned_content()`（由 `_scanned_contents()` 与 `_ocr_homework_attachments()` 共用）；`_ocr_homework_attachments()` 重读时只读取扫描附件本身（`[attachments[idx] for idx in scanned_indices]`），再按原下标回填进 `working`，不再让前置带图有字附件占光 `MAX_OCR_PAGES=12` 名额；`len(pages) < 2` 等所有不进入识别分支统一返回 `list(contents)`（保留默认 `MAX_IMAGE_PAGES=8` 上限）；识别完成后若不足 3 题退回单题，保留已识别文字同时把各附件 `images` 限制回原 `contents` 的默认图片列表，避免突破单题 8 张图上限。
  - **测试**：`tests/test_qa_round7.py` 新增 `test_prerelease_p1_mixed_image_text_pdf_plus_scan_ocr_and_fallback`（12 页图文 PDF + 2 页扫描 PDF 预览与提交一致触发 `PageDigestBatch(2)` 并完成 4 题逐题作答；识别不足 3 题、10 图里 9 张损坏、重读异常不足 2 页三种退回场景下，`QARetrieval` 与 `QAAnswer` 图片数均不超过 `MAX_IMAGE_PAGES=8`）。
- **2. P2-A（已修）：图文混排 DOCX 共用材料里的「【图 N】」随批发送**
  - **改动**：`pipeline/qa.py` `_placeholder_images` 改为同时扫描 `question.shared` 与 `question.text` 提取 `【图 N】`；重写 `_unique_attachment_contents` 按 `(attachment.id, image_no)` 对每张图去重并合并同一附件图片，避免同批内多题共用同一张图时重复传入 `ImagePart`。
  - **测试**：`tests/test_qa_round7.py` 新增 `test_prerelease_p2a_docx_shared_images_sent_per_batch_and_deduped`（共用材料带图 1、Q2 带图 2 的 4 题 DOCX：`QARetrievalBatch` 收到 2 张图；`QAAnswerBatch` 第 1 批含 Q1–Q3 收 2 张去重图、第 2 批含 Q4 收 1 张图）。
- **3. P2-B（已修）：纯图 DOCX 只统计解码成功的图片，超额按非空支持格式记截断**
  - **改动**：`qa_attachments.py` `_extract_docx_images` 把 `total += 1` 移至 `pixmap_to_png` 解码成功后，不再计入损坏跳过图片；超出 `image_budget` 时通过 `archive.getinfo(member).file_size > 0` 按「非空且后缀受支持」计为 `truncated = True` 并累计 `total`，使纯图 DOCX 的 `page_count` 与 `truncated` 保持一致。
  - **测试**：`tests/test_qa_round7.py` 新增 `test_prerelease_p2b_pure_docx_corrupt_images_not_counted`（10 图含 2 张坏图实出 8 图时 `page_count=8, truncated=False`；含 1 张坏图实出 9 图时 `page_count=9, truncated=True`；超额成员为 0 字节空文件时不计入且不标截断）。
- **4. 未做的事（本版不修及原因）**
  - **P2-C 无节多附件重号提示「1-3」**：同一对话页内卡片已直接提供「重答这道题」按钮（通过结构化 `reask_indices` 确定性定位，不经由自然语言解析），且在范围输入框内 `"1-3"` 仍应保持区间语义，暂不在本版改动提示或解析规则。
  - **`%n` 极端异形 Word 编号模板**：`(%9)`、`%2.%1.`、`%1-%3-%4` 这类逆序/全部越界/非标分隔符的畸形 `lvlText` 在真实文档中极罕见，常规多级模板（如 `(%1.%2.%3)`、`%1.%2.`）已干净还原，延后按需处理。
- **5. 发版文件与文档**：
  - `pyproject.toml`、`src/lecture_analyzer/__init__.py`、`uv.lock`（仅 `lecture-analyzer` 自身条目）版本号升至 `0.3.8`；
  - 新建 `docs/releases/v0.3.8.md`，按学生视角重写并核对各开关/条件与费用估算（「预计 10 道大题约为原来的 2 倍…」）；
  - 同步更新 `docs/DESIGN.md` 第 21 节。
- **定向验证**：`tests/test_qa_round7.py` + `tests/test_qa_attachments.py` + `tests/test_qa_multi.py` → **100 passed in 38.48s**。

