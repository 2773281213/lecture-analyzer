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

## 第四/五轮 · 第 2 组：稳定性止血（S-1 ~ S-4）

执行日期：2026-11-27。分支 `improve/round3-2026-11-26`，本组改动保留在工作区，未 commit、未 push。

### S-1 保留括号中的外语专有名词

**完成情况：已完成。**

- `textnorm._foreign_aside` 增加 `_is_proper_noun`：括号内只有一个拉丁词且以大写字母开头时按专有名词保留；`PyTorch` 这类大小写混排、`Kaplan-Meier` 这类连字符写法自然覆盖。多个词组成的短语（如 `Receptor desensitization`、`cell membrane`）仍然删除；全大写缩写仍走原有保留规则。
- 统筹方审阅发现的回归已修复：`_foreign_item` 先识别语言标签（英文、英语、韩文、韩语、原文、原词）；只要括注以这些标签开头，**一律按外语括注删除**，不再进入专有名词判断，因此 `（英文：Apoptosis）`、`（原文：Docker）` 也会删除。`又称、也称、简称、俗称、称为、称、即` 等非语言前缀仍剥掉后按专有名词规则处理，所以 `（又称 Linux）`、`（简称 HIV）` 保留。
- `、` `，` 分隔的括注沿用 `_strip_aside` 的逐项判断，专有名词项保留、普通外语项删除。
- 只影响以后新保存的清洗结果；没有改 `pipeline/review.py` 的 `ChapterInput`、`sections`、`item.full` 或系统提示词。
- 涉及文件：`src/lecture_analyzer/textnorm.py`、`tests/test_foreign_language.py`、`tests/test_round4_stability.py`。
- 新增测试：`tests/test_round4_stability.py::test_foreign_asides_keep_proper_nouns`（除任务要求的 Linux、Docker、Softmax、Gag、Ras、PyTorch、Kaplan-Meier、HIV、DNA 与普通外语反例外，补充 `英文：Apoptosis`、`英语：Receptor`、`原文：Docker`、`韩文：Seoul` 删除，以及 `又称 Linux`、`简称 HIV` 保留）、`::test_saved_review_fingerprint_does_not_change`（用改动前代码算出的固定指纹 `1888ef3148e06ec8`，证明已存总复习数据的指纹不变）。
- 既有测试调整：`tests/test_foreign_language.py` 原先断言 `朊病毒 (Prion)` 中的 `Prion` 会被删除；这与所有者“保留括号中的外语专有名词”的决定冲突（`Prion` 是单个首字母大写的蛋白名称），已改为断言保留，并在用例注释中说明原因。
- 已知局限：单个首字母大写的普通单词（例如“受体（Receptor）”）也会被当作专有名词保留；本次规则不依赖词典，无法与真正的专有名词区分。模型通常写小写，实际影响有限。

### S-2 大课问答的“课程知识点”目录超出预算

**完成情况：已完成。**

- 先写回归测试：直接向书库放入 500 个长名称知识点，在修复前调用 `answer_question` 会在 `assemble` 抛 `BudgetError`，已实际复现；修复后同一路径正常完成检索。
- `pipeline/qa.py` 的“课程知识点”改为可裁剪的 `Section`：按目录原顺序保留条目，但为每条设置 `keep` 优先级。问题词法命中、资料题目命中、星级高、提问指定讲次范围内的知识点更晚被裁；其余按顺序裁掉。裁剪说明由 `memory.Section.trim_note` 生成，输入中出现“另有 N 个知识点未列出”。
- 回答阶段的“相关知识点”也设置了 `trim_rank` 与同类裁剪说明（“另有 N 个相关知识点未列出”），避免证据/大纲较大时同一类不可裁剪问题复发。
- 不超预算时只是多了裁剪元数据，实际渲染文本不变；用修改前抓取的完整检索/回答输入快照逐字断言。
- 涉及文件：`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/pipeline/memory.py`、`tests/test_round4_stability.py`。
- 新增测试：`tests/test_round4_stability.py::test_qa_catalog_over_budget_does_not_fail`、`::test_qa_small_course_input_is_unchanged`、`::test_qa_answer_related_knowledge_points_can_trim`。

### S-3 书库位于云同步文件夹时给出提醒

**完成情况：已完成。**

- `apphome.py` 新增 `detect_sync_folder()` / `sync_warning()`：识别 `OneDrive`、`OneDriveConsumer`、`OneDriveCommercial` 环境变量指向的根目录，以及 OneDrive、Dropbox、iCloud Drive、坚果云、百度网盘、Google Drive、Synology Drive、阿里云盘、夸克网盘、腾讯微云、WPS 云盘等常见目录名；路径先 `expanduser` / `resolve(strict=False)` / `normpath`，Windows 下用 `normcase` 做大小写不敏感判断。
- 首次设置页 `setup.html` 在默认书库位置旁显示提醒；桌面 API 新增 `sync_warning(path)`，选择位置或输入路径后动态更新提醒，但仍只提醒、不阻止。设置页“书库数据在 …”处显示同一提醒。`lec` 每次读取配置时由 `cli_common.load_cfg` 在终端给出温和提醒。
- 涉及文件：`src/lecture_analyzer/apphome.py`、`src/lecture_analyzer/desktop.py`、`src/lecture_analyzer/cli_common.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/setup.html`、`src/lecture_analyzer/web/templates/settings.html`、`tests/test_round4_stability.py`。
- 新增测试：`::test_detect_sync_folder`（环境变量、常见目录、普通目录、相似但不匹配目录）、`::test_detect_sync_folder_is_case_insensitive_and_uses_all_onedrive_envs`、`::test_setup_and_settings_show_sync_warning`、`::test_settings_page_shows_sync_warning`、`::test_cli_startup_warns_for_sync_library`。

### S-4 测试连接时一并检测模型能力

**完成情况：已完成。**

- `llm/probe.py` 新增 `check_capabilities()`：对档案声明的 `vision`、`audio`、`structured` 逐项发最小请求；未声明的项不发请求并返回“未声明”。图片使用标准库生成 8×8 红色 PNG，音频使用 `wave` 生成 100ms 16kHz 单声道静音 WAV，结构化请求使用极简 `_ProbeStructured` schema。
- 复用 `generate_text` / `generate_structured` 与各适配器原有 `_complete` 请求路径，没有另写 HTTP；继续使用 `_probe_profile` 的 60 秒短超时、`max_retries=0`、`fallback_profile=None`；结构化新增 `retry_invalid=False`，保证校验失败也不二次请求。
- 设置页“测试连接”旁新增“检测能力”按钮；有 JS 时逐项渲染“支持 / 不支持（错误摘要）/ 未声明”，无 JS 时回退为表单提交后的汇总提示。`settings_view` 同时展示档案的 `structured` 能力标记。
- 涉及文件：`src/lecture_analyzer/llm/base.py`、`src/lecture_analyzer/llm/probe.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`、`src/lecture_analyzer/web/static/app.js`、`src/lecture_analyzer/web/static/style.css`、`tests/test_round4_stability.py`。
- 新增测试：`::test_check_capabilities_uses_probe_profile_and_declared_paths`、`::test_check_capabilities_reports_undeclared_and_failures`、`::test_probe_media_is_generated_and_small`、`::test_settings_capability_check_endpoint_json_and_nojs`，均使用 mock provider，不发送真实请求。

### 本组测试结果

- 新增测试文件：`tests/test_round4_stability.py`（24 个测试，含参数化用例）。
- 最终全量测试：

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
620 passed, 9 skipped, 2 deselected
```

- 前端脚本通过 `node --check src/lecture_analyzer/web/static/app.js`，`setup.html` 内联脚本另行抽取后也通过 `node --check`。

### 本组没有做的事

- 按任务要求未做 C-1（所有者已否决）、C-3 提示缓存（留待 Schema v6）、J-1、J-2、L-5；未改数据库 `SCHEMA_VERSION`、依赖、`prompts/*.md` 或总复习章节指纹输入。
- 未 commit、未 push。

## 第四/五轮 · 第 3 组：提速（C-2 有限并发、C-5 改考试方案时二选一）

执行日期：2026-11-27。分支 `improve/round3-2026-11-26`，本组改动保留在工作区，未 commit、未 push。

### C-2 大模型转写切片、总复习章节、多模型报告改为有限并发

**完成情况：已完成。**

#### 现状核实与并发边界

- 全仓唯一的并发先例是 `pipeline/ingest.py:229-231` 的 `ThreadPoolExecutor` + `as_completed`：完成一批就落库一批、汇报一次进度。本组新增的调度只做这一件事，没有另起一套任务/重试框架。
- 线程约束：`library.py` 用 `sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)` 打开书库，没有传 `check_same_thread=False`，即 SQLite 默认 `check_same_thread=True` —— 连接只能由创建它的线程使用。因此并发层严格只把模型调用放进线程；`save_review`、`log_call`、`save_notes`、进度汇报、共识计算都在提交任务的线程里做，线程里只碰模型适配器和切片缓存文件。
- 新增 `src/lecture_analyzer/parallel.py` 的 `run_ordered()`：
  - 有界的提交循环：同一时刻最多 `workers` 个请求，完成一个才提交下一个；结果按提交顺序返回（完成顺序可以不同）。
  - `on_submit` / `on_done` / `on_error` 都在调用方线程调用，写库、记账、进度都放在这些回调里。
  - 某一项失败后不再提交新任务，已经在跑的项照常完成并交给 `on_done`（已完成项不丢），最后抛出提交顺序最早的错误，与串行“从这里失败”的语义一致。
  - `stop` 返回真（任务被暂停或取消）时不再提交新任务，等在跑的项结束后抛 `ParallelStopped`；已完成项都已交回主线程。
  - `workers <= 1` 时逐个执行，行为与改动前完全一样（现有测试直接构造这些类时仍走串行分支）。

#### 大模型转写切片（`asr/llm_backend.py`）

- 每片仍按型号缓存到工作目录（`{片名}.{型号}.json`），缓存写入在线程里完成；失败、暂停或崩溃后重跑只请求没有缓存的片，断点续跑语义不变。
- 线程里只做 `_request` / 对半切重试 / 写缓存；用量先收进本片的小列表，完成一片后由主线程 `_add_usage` 统一记账并触发 `on_usage`（`log_call` 不跨线程）。没能转写的区间也由主线程合并进 `skipped`，最后按片顺序拼回整讲时间轴，与串行逐字一致。
- 每个切片在线程里单独创建适配器（`provider_factory` / `alternate_factories`，与逐页识别“每批单独创建适配器”一致），不共用 HTTP 连接；直接构造 `LLMTranscriber` 且不提供工厂时仍共用传入的 provider，`workers` 默认 1（现有单元测试行为不变）。
- 进度在提交每一片时于主线程报告「第 i/N 片」，不再由线程直接调用 `notify`。
- 内容审核拦截、对半切、备用型号、本地补转等现有逻辑全部保留；失败请求已消耗的用量仍记入费用统计。

#### 总复习章节（`pipeline/review.py`）

- `ReviewContext` 新增 `workers`（默认 1，直接构造时串行）、`provider_factory`（生产路径每章单独建适配器）、`stop`。`review_context()` 从 `cfg.memory.review_workers` 取并发数（默认 2）。
- 每章仍是“输入组装（纯计算）→ 模型调用（线程）→ `resolve_review` / `save_review` / `log_call` / 进度（主线程）”；完成一章就落库一章，失败章节不影响其他已完成章节，下次只补缺失章节。失败请求的用量在 `on_error` 里由主线程记账。
- 章节顺序、每章说明的顺序都按 `planned` 的提交顺序返回，与串行版本逐字一致（测试用串行/并发两次运行的 `result_json` 对比证明）。

#### 多模型报告（`pipeline/report.py`）

- 每个模型的排名拆成 `_rank_call`（线程：建 provider、组装输入、调用模型）和 `_finish_rank`（主线程：记账、失败汇报、校验排名）；并发数等于参与模型的数量，上限 3。`_rank_with` 保留为串行入口（旧测试与排查仍可用）。
- 结果仍按 `plan.profiles` 的顺序组装 `models` 与共识，模型之间的失败互不影响（某个模型异常只写进它的 `ModelRun.error`）。
- 报告里的总复习章节更新也走 `review_workers`；`ParallelStopped` 会中止并避免保存半份报告。

#### 暂停、取消与失败语义

- 现有任务系统的暂停/取消本来就是结束整个 worker 子进程（`job_runner.py`），进程一结束就不会再提交新请求；本次另加了协作式 `stop` 检查，兜住“另一个书架程序先改了任务状态、进程还没被结束”的窗口：
  - 运行讲：`RunOptions.stop` → `LectureRunner` 转给 `ASRBackend.should_stop`；
  - 总复习/报告任务：`job_handlers._stopped()` 读 `JobStore` 状态，传给 `review_context(stop=...)` / `generate_report(stop=...)`。
- 收到停止信号后不再提交新请求；在跑的请求结束后结果照常落库/记账，然后抛 `ParallelStopped`。`LectureRunner` 不把这一步记为失败；任务已暂停/取消时 `JobStore.fail/finish` 也不会生效，状态保持一致。
- 失败隔离：ASR 的某个切片失败时其余已完成的切片保留缓存、已消耗用量记账；总复习某一章失败时其余已完成章节照常保存；报告某个模型失败时其余模型照常排名（与串行版本的容错一致）。
- 没有在并发层新增任何重试；429/限流仍由各适配器现有的 `retry_transient` 处理。

#### 配置

- `[asr] llm_workers`：默认 3；`[memory] review_workers`：默认 2；均写入 `config.example.toml` 并加中文注释，说明设成 1 就恢复串行、中转站限流时调小。旧配置文件没有这两项时使用默认值（Pydantic 默认值，测试覆盖）。
- 多模型报告的并发数按任务要求等于参与模型的数量、上限 3，不新增配置项；`config.example.toml` 的 `[report]` 注释说明。
- 报告并发只影响墙钟时间，不改变报告内容与顺序。

#### 新增测试（`tests/test_round4_speed.py`，C-2 部分）

- `test_run_ordered_keeps_submission_order_and_stops_submitting`
- `test_transcribe_pieces_concurrently_and_join_in_time_order`（固定输入 + 随机延迟假 provider；串行/并发结果逐字一致，记账回调只在主线程）
- `test_failed_piece_keeps_finished_caches_and_resumes_only_missing`
- `test_review_chapters_generate_concurrently_with_identical_results`（串行/并发各章 `result_json` 逐字一致）
- `test_review_failure_is_isolated_and_resumes`
- `test_review_stops_submitting_after_pause`
- `test_report_runs_models_concurrently_and_keeps_model_order`（4 个模型、并发上限 3、模型顺序不变）
- `test_parallel_config_defaults_and_backward_compatibility`

#### 涉及文件

`src/lecture_analyzer/parallel.py`（新增）、`src/lecture_analyzer/asr/llm_backend.py`、`asr/__init__.py`、`asr/base.py`、`pipeline/run.py`、`pipeline/review.py`、`pipeline/report.py`、`job_handlers.py`、`config.py`、`config.example.toml`。

### C-5 改动或补充考试方案时让用户二选一

**完成情况：已完成。**

#### 改动前的实际行为（已核实）

- `exam_plans.py` 的 `_PLAN_USES["extract"]`（改动前第 295–301 行）确实把题型、分值占比（“分值占比高的题型对应的内容记得更细”）和“方案说不考的内容不要标为考点信号”写进整理笔记的系统提示词；`plan_block()` 只在方案已确认时进入提示词。
- 方案确认/修改后的判定依据是**方案内容指纹**，不是每讲的步骤状态：
  - `ExamPlanStore.confirm()` 用 `ExamPlan.fingerprint()`（`model_dump` 去掉各条出处后的内容）与 `confirmed_fingerprint` 比较，返回 `changed`；
  - `web/exam_plan_page.py` 的 `save` 在 `action=confirm` 后调用 `_continue(rerun=changed)`；
  - `_continue` 只有在 `changed` **且** `library.noted_lecture_count(course.id) > 0`（已经有整理过笔记的讲）且课程已选择课件时，才提交 `run` 任务 `{"lectures": [], "force": ["extract"]}`；`process_lectures` 对全部讲强制重跑 `extract`，再按 `STEP_DEPS` 级联重跑 `validate`、`integrate`、`book`（`Library.set_step(..., reset=downstream_steps("extract"))`）。课程还没有笔记或内容没变时 `rerun=False`，只处理还没完成的讲；跳过方案同样只处理未完成的讲。
  - 也就是说，旧行为下“改任意一个字段”都会让全部已整理讲重新调用 `extract + integrate`；判断只看方案指纹是否变化和是否已有笔记，不看某讲的 `extract` 步骤状态（步骤状态只用于决定“哪些讲还没处理完”）。
- 总复习章节的指纹包含方案文字（`build_system_prompt(course, exam_plan)` 进 `ChapterInput.fingerprint`），所以方案一变，已生成章节自动显示“待更新”；考点打分每次按当前方案实时计算，考前报告/问答在调用时读取当前方案。真正被“冻住”的只有已保存的各讲笔记。
- 因此 C-5 要解决的是：方案变了、已有笔记时，让用户决定是否为重写笔记再付一次钱。

#### 新行为

- 确认表单在“方案内容有变且已有笔记”时（含首次补充方案：前几讲按“跳过方案”整理、后来才补录考法）显示两个单选项，普通表单提交，无 JS 也能用：
  1. **只更新打分与总复习**（默认，`renotes=keep`）：不重置任何讲的处理进度、不提交重跑任务、笔记逐字不变，也不产生整理笔记的费用；以后新处理的讲在整理时读取已确认的新方案。总复习章节按指纹自动变为待更新，总复习页原有的一键“只重写这些章节”入口可更新。
  2. **按新方案重新整理全部讲的笔记**（`renotes=all`）：沿用原来的 `run` 任务 `{"lectures": [], "force": ["extract"]}`，从整理笔记起级联重跑校验、整合和上架。
- 费用与耗时预估（选项 2 的说明文字，服务端渲染，标明“仅供参考”）：新增 `pipeline/renotes.py` 的 `estimate_renotes()`，按各讲转写长度 + 笔记所用课件页 + 系统提示词字数，乘各档案的 `tokens_per_char` 估算输入 token；输出按 M0/M3 实测比例估算；整理笔记与整合课程记忆分别用 `cfg.profile_for_step("extract"/"integrate")` 的 `ModelProfile.estimate_cost()` 按档案单价计价；耗时按 M3 实测的每讲约 110 秒估算。有档案没填单价时显示“费用暂时无法估算”，不硬凑数字。
- 旧笔记的标记：整理笔记完成时在 `lecture.status["extract"]["plan_fp"]` 记下当时已确认方案的指纹（`""` 表示当时没有方案）。确认新方案时，对没有标记的旧笔记用**上一版** `confirmed_fingerprint` 补标记（升级前整理的笔记不会因为缺标记被误判；首次补充方案时补 `""`）。不新增表、不改 `SCHEMA_VERSION`。
- 提示与入口：
  - 课程页考试方案卡片下方一行灰字「第 N、M 讲的笔记按旧版考试方案整理。」+「按新方案重新整理」按钮（只提交这几讲的编号）；
  - 讲阅读页标题下一行灰字「这一讲的笔记按旧版考试方案整理。」+ 同样的按钮（只提交本讲）；
  - 新增 `POST /courses/{id}/exam-plan/renotes`，复用 `read_form` 的 CSRF 校验，可选多个 `lecture`；不传时重做全部讲。课件还没选择时不提交任务，而是温和提示先选课件。
- 命令行：`lec plan confirm` 新增 `--renotes/--no-renotes`（默认 `--no-renotes`，等同选项 1）。默认行为会打印“笔记保持不变……”和两种重新整理的方式；`--renotes` 会先打印费用/耗时预估，再按 `force extract` 处理全部讲。`auto_confirm = true` 的自动采用路径按默认选项保留旧笔记并打标记。
- 未改 `prompts/*.md`，未改 `ChapterInput` / `sections` / `item.full` / 总复习系统提示词，也未改总复习章节指纹的输入；新方案原本就会进入总复习提示词，这是既有行为。

#### 新增测试（`tests/test_round4_speed.py`，C-5 部分）

- `test_estimate_renotes_uses_model_prices_and_is_labelled`：费用/耗时预估使用档案单价与 `tokens_per_char`，文案含“仅供参考”。
- `test_confirm_keeps_notes_by_default_and_offers_rewrite`：首次补充方案的场景；默认选项不重置 `extract/validate/integrate/book`、不提交任务、笔记逐字不变；课程页有灰字提示和入口；讲阅读页有提示。
- `test_modifying_an_existing_plan_keeps_notes_until_user_rewrites`：改已有方案默认仍保留笔记；「按新方案重新整理」入口提交的任务只点名该讲。
- `test_confirm_renotes_reextracts_all_notes`：选项 2 提交 `force: ["extract"]` 的全课任务，执行后笔记方案版本更新、后续步骤仍为 done。
- `test_cli_plan_confirm_has_renotes_switch`：CLI 默认保留笔记；`--renotes` 真的重新整理。
- `test_keep_option_marks_review_chapters_stale`：默认选项下总复习章节按新方案变为待更新。

#### 既有测试的调整

- `tests/test_exam_plan.py::test_course_page_card_save_confirm_and_skip`：原断言“确认后自动提交重新整理任务”是 C-5 要改掉的旧行为；该用例的确认请求加上 `renotes="all"`，继续验证“用户明确选择重新整理时”的原有语义。其余断言未放宽。

#### 涉及文件

`src/lecture_analyzer/library.py`、`exam_plans.py`、`pipeline/exam_plan.py`、`pipeline/renotes.py`（新增）、`pipeline/run.py`、`web/exam_plan_page.py`、`web/views.py`、`web/templates/_exam_plan.html`、`web/templates/lecture.html`、`web/static/style.css`、`cli_plan.py`、`tests/test_round4_speed.py`、`tests/test_exam_plan.py`（仅上述一处）。

### 统筹方审阅后的修复（G1–G8）

统筹方用两个只读审查代理复现了 8 条问题（G1–G8），本组逐条先写回归测试（`tests/test_round4_speed.py`，确认在修复前的代码上失败），再修代码。计费三条统一遵守：**已经付费的请求，必须在结果被使用或缓存之前、在主线程里记账**；有缓存的结果一定已经记过账，进程在任何时刻被结束，已完成请求的用量都已写库。

- **G1（报告记账时机）**：`generate_report` 改为给 `run_ordered` 传 `on_done`，每完成一个模型就在主线程调用 `_finish_rank`（记账、汇报、整理排名），结果按下标存进 `runs_by_index`，最后仍按 `plan.profiles` 的顺序组装。暂停或 `ParallelStopped` 时已完成模型已记账；`workers=1` 时也是每排完一个就记账，与基线一致。新增 `test_g1_report_bills_each_model_before_next_finishes`、`test_g1_report_bills_completed_models_when_stopped`。
- **G2（转写每请求记账）**：并发转写时，线程里每次请求把 `(计费档案, 用量)` 放进 `SimpleQueue`，主线程通过 `run_ordered` 新增的 `poll` 回调（等待超时 0.1 秒）及时 `_add_usage` 并触发 `on_usage`；线程等到主线程确认记账后才写该片缓存。串行路径（`workers=1`）仍逐请求直接记账，行为不变。新增 `test_g2_transcribe_bills_each_request_before_writing_cache`。
- **G3（调度循环异常时的在跑结果）**：`run_ordered` 用 `try/except BaseException/finally` 包住调度循环；遇到 `KeyboardInterrupt`、`on_done`/`on_submit`/`stop`/`poll` 抛错时不再提交新任务，对剩下的 future 继续 `wait`（带超时，保证能继续排空记账队列）并逐个调用 `on_done`/`on_error`；回调里的二次异常只打印，不掩盖原始异常，最后重新抛出原始异常。新增 `test_g3_run_ordered_delivers_inflight_results_after_callback_error`、`test_g3_ctrl_c_during_parallel_transcribe_still_bills`。
- **G4（已确认且未修改时也显示二选一）**：`plan_context` 的二选一展示条件改为“已有笔记、有方案”即显示（默认仍为 keep），不再预先用 `changed` 隐藏；到底改没改，以提交时 `store.confirm` 返回的 `changed` 为准。新增 `test_g4_choice_is_shown_for_confirmed_unchanged_plan`。
- **G5 / G6（明确选重新整理就一定要执行）**：`save` 不再用 `changed` 决定是否执行；用户选 `renotes=all` 时，方案变了走原来的全课 `force extract`，方案没变则对 `stale_note_lectures`（没有过时讲时用全部已有笔记的讲）提交 `{"lectures": [这些讲], "force": ["extract"]}`。`slides=unset` 时不提交任务，并明确提示“还没有选择是否提供课件，所以没有重新整理笔记”。CLI `--renotes` 同样：`changed=False` 也执行；`check_slides_choice` 报错时明确退出（不会静默跳过）。新增 `test_g5_cli_renotes_runs_when_plan_unchanged`、`test_g5_cli_renotes_without_slides_explains`、`test_g6_renotes_all_runs_even_when_fingerprint_is_unchanged`、`test_g6_web_renotes_all_without_slides_explains`。
- **G7（未确认修改不触发旧笔记提示）**：`lecture_notes_stale` / `stale_note_lectures` 改用 `stored.confirmed_fingerprint` 比较，不再用 `active()` 的当前内容（`active()` 会把“只保存”的未确认修改也带进来）；`/exam-plan/renotes` 入口在课程未确认、或存在未保存并确认的修改时拒绝执行，并提示先保存并确认，保证重整只用已确认方案。新增 `test_g7_unconfirmed_edit_does_not_mark_notes_stale_and_entry_refuses`。
- **G8（重整失败保留旧标记）**：`LectureRunner.run()` 的失败分支在 `step == "extract"` 时读取旧笔记的 `plan_fp`，非空则通过 `set_step(..., extra={"plan_fp": 旧值})` 保留；旧笔记还在，页面继续提示“按旧版方案整理”并可重试。新增 `test_g8_failed_reextract_keeps_note_plan_fingerprint`。

新增测试 12 个（`tests/test_round4_speed.py` 合计 26 个），全量测试结果见文末。涉及文件：`src/lecture_analyzer/parallel.py`、`asr/llm_backend.py`、`pipeline/report.py`、`pipeline/run.py`、`exam_plans.py`、`web/exam_plan_page.py`、`cli_plan.py`、`tests/test_round4_speed.py`。

### 未做的事与原因

- C-1（默认模型策略与省钱预设）：仓库所有者已否决，本组不做。
- 没有在确认“只更新打分与总复习”后自动提交总复习生成任务：沿用现有“指纹变化 → 总复习页显示待更新、一键重写”的行为，避免用户没预期地再花一笔总复习费用；确认后的提示已说明这一点。若以后希望“确认即重建总复习”，可在任务层再加一步。
- 没有为报告并发新增配置项：任务说明明确“并发数等于参与模型的数量，上限 3”，用代码上限即可，避免多一个容易配错的项。
- 没有改 `SCHEMA_VERSION`、依赖、`prompts/*.md` 或总复习指纹输入；没有 commit / push。

### 本组测试结果

- 新增测试文件：`tests/test_round4_speed.py`（26 个测试；C-2 8 个、C-5 6 个、统筹方审阅后的 G1–G8 修复 12 个）。
- 每个子项完成后均跑全量测试；最终结果：

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
646 passed, 9 skipped, 2 deselected
```

- 前端脚本通过 `node --check src/lecture_analyzer/web/static/app.js`；本组没有改 JS（二选一用普通表单单选按钮，无 JS 可用）。

## 第四/五轮 · 第 4 组：可访问性与上手（A11Y-1、A11Y-2、A11Y-3、J-3、J-5）

执行日期：2026-11-27。分支 `improve/round3-2026-11-26`；第三轮、第四轮第 1～3 组未提交改动保持不变。本组只改工作区，不 commit、不 push。

### A11Y-1 桌面窗口适配高 DPI 与小屏幕

**完成情况：已完成。**

- `desktop.py` 新增纯函数 `compute_window_geometry(work_area, saved_size=..., default_size=..., min_size=..., ratio=0.9)`：
  - 第一次打开：宽、高分别不超过工作区的 90%，返回工作区内的居中 `x/y`；
  - 记住过尺寸：直接使用用户上次的宽高，但仍夹在当前工作区内；小于最小尺寸时按最小尺寸；
  - 工作区比最小尺寸还小时，最小尺寸也一起夹到工作区，避免 `min_size` 大于屏幕。
- 屏幕信息按任务要求分三层获取：
  1. `_work_area_from_pywebview()`：优先用 `webview.screens` 里原点为 `(0,0)` 的主屏 `frame`（Windows 上就是扣掉任务栏的 `WorkingArea`），不再直接取 `screens[0]`；`select_primary_screen()` 是纯函数，便于单测；
  2. `_work_area_from_windows()`：`SystemParametersInfoW(SPI_GETWORKAREA)`；如果进程已声明 DPI 感知，再用 `GetDpiForSystem`/`GetThreadDpiAwarenessContext` 和纯函数 `logical_work_area()` 把物理像素换算成逻辑像素；
  3. 都拿不到时 `compute_window_geometry(None)` 返回原来的固定 `1280×860`。
- 窗口尺寸与最大化状态记在 `%APPDATA%\LectureAnalyzer\settings.json` 的 `window_width` / `window_height` / `window_maximized`；关窗前 `DesktopApp._remember_window()` 写入（读不到真实窗口或尺寸不合理时不写）。`DesktopApp` 订阅 pywebview 的 `maximized` / `restored` / `minimized` 事件自己维护状态；最大化或最小化时只更新 `window_maximized`，不把最大化后的尺寸覆盖正常尺寸。下次启动先按记下的正常尺寸创建窗口，等 `shown` 事件后再最大化，保证用户还原时回到原来的大小。
- 最小尺寸从 `(900, 600)` 下调为 `(720, 480)`。理由：`style.css` 的响应式断点是 `max-width: 1080px` 时收起左侧栏（改为临时浮层）、`max-width: 960px` 时详情栏降到 280px；720px 宽时导航栏 60px + 详情栏 280px 后正文仍有约 380px，表格和表单不会被挤坏；再低到 640px 正文只剩约 300px，阅读体验明显变差。
- 涉及文件：`src/lecture_analyzer/desktop.py`。
- 新增测试：`tests/test_round4_a11y.py` 的 `test_compute_window_geometry`（1920×1040、1280×672、1092×614 等 7 种工作区/记住尺寸组合）、`test_compute_window_geometry_without_screen_info_uses_fixed_default`、`test_logical_work_area_converts_dpi_scaled_pixels`（1.5/1.25/1.0/负坐标）、`test_primary_work_area_falls_back_from_pywebview_to_windows`、`test_remember_window_size_round_trip`。

### A11Y-2 主题对比度达到 WCAG AA，并支持字号档位与减少动效

**完成情况：已完成。**

#### 对比度计算与颜色微调

- 新增测试从 `style.css` 解析 6 套主题根块（`:root, [data-theme="paper"]` 与 `[data-theme="fluent" / "mono" / "academy" / "night" / "aurora"]`），再叠加 `[data-theme="aurora"][data-glass="off"]` 覆盖变量，得到 7 个组合。
- 半透明背景按实际叠加计算：先取面板下面的实际底色作为不透明底，对 `rgba(...)` / `transparent` 背景按 `c = fg * a + bg * (1 - a)` 合成出实际颜色；再按 WCAG 2.1 相对亮度公式 `L = 0.2126R + 0.7152G + 0.0722B`（各通道先做 sRGB 线性化）计算 `(L_light + 0.05) / (L_dark + 0.05)`。
- 审阅后把测试加到最不利的真实底色：`--muted` 同时检查 `--main-bg`、`--panel-bg`、`--th-bg`、`--card-bg`、`--card-alt`；aurora 的半透明面板按 `.app` 的径向渐变底色（`#b4c4ff`、`#f6bfe8`、`#b2ecdb`、`#e6e8fa`）并叠加 `backdrop-filter: saturate(1.3)` 计算，关闭毛玻璃时用未饱和的渐变；Fluent 的透明侧栏/导轨按 `.app` 的线性渐变计算。每组都断言 `>= 4.5:1`。
- 颜色只改 HSL 明度（色相、饱和度不变）。下表“修复后”的对比度是压在最不利底色上的最小值：

| 主题 | 变量 | 统筹前颜色 | 统筹前记录 | 修复后颜色 | 修复后最不利对比度 |
| --- | --- | --- | --- | --- | ---: |
| paper | `--muted` | `#7d7267` | 4.58 | `#766c62` | 4.61 |
| paper | `--side-muted` | `#74695d` | 4.56 | `#73685d` | 4.62 |
| paper | `--rail-fg` | `#685d53` | 4.59 | `#675d53` | 4.60 |
| fluent | `--muted` | `#707070` | 4.87 | 不变 | 4.62 |
| fluent | `--side-muted` | `#6b6b6b` | 4.70 | `#646464` | 4.66 |
| fluent | `--rail-fg` | `#5c5c5c` | 5.90 | 不变 | 5.26 |
| mono | `--muted` | `#777572` | 4.59 | `#747270` | 4.63 |
| mono | `--side-muted` | `#757370` | 4.57 | `#747270` | 4.63 |
| mono | `--rail-fg` | `#777572` | 4.59 | `#767572` | 4.61 |
| academy | `--muted` | `#6f7369` | 4.57 | `#696c63` | 4.62 |
| academy | `--side-muted` | `#86a093` | 4.56 | `#87a194` | 4.62 |
| academy | `--rail-fg` | `#7f9a8e` | 5.11 | 不变 | 5.11 |
| night | `--muted` | `#7f8491` | 4.55 | `#858996` | 4.60 |
| night | `--side-muted` | `#7b818d` | 4.58 | `#7c828d` | 4.64 |
| night | `--rail-fg` | `#757b89` | 4.58 | `#757c8a` | 4.63 |
| aurora | `--muted` | `#6c7095` | 4.56 | `#5e6182` | 4.62 |
| aurora | `--side-muted` | `#686b91` | 4.59 | `#5c5e80` | 4.60 |
| aurora | `--rail-fg` | `#5e6283` | 5.22 | `#585b7a` | 4.63 |

- aurora 关闭毛玻璃时三组分别为 `--muted` 4.65、`--side-muted` 5.85、`--rail-fg` 6.02，也全部达标。上一版记录里 aurora `--rail-fg` 的“5.21”是笔误，实际按旧测试法为 5.22；本表已统一为修复后新测试法的数值。没有改主题的其他颜色、布局或 `--warn` / `--ok`。

#### 字号档位与减少动效

- `style.css` 把全部文字字号从固定 `px` 改成 `rem`（根字号 14px 时与改动前逐一等价），并新增：
  - `html[data-font-size="large"] { font-size: 16px; }`
  - `html[data-font-size="xlarge"] { font-size: 18px; }`
- 设置页“外观”区新增“阅读字号：标准 / 大 / 特大”三个按钮（`.seg`，`data-font-size`）。`app.js` 点击时设置根元素属性，并用 `localStorage` 的 `lec_font_size` 记住；读写都包在 `try/catch` 里。`base.html` 在样式表之前的内联脚本里读取该键并设置根元素属性，因此页面首次绘制前就是目标字号，不会先闪一下标准字号。
- 新增 `@media (prefers-reduced-motion: reduce)`：把过渡和动画压到几乎为零，转圈动画停下。
- 键盘可达性：
  - `lecture.html` 的转写句 `<p class="line" data-t=...>` 增加 `tabindex="0"`；`reader.js` 只监听 `Enter` 跳转到该句对应时间。空格不拦截，仍走播放器全局的“空格 播放/暂停”，和页面提示一致；键盘用户可以 Tab 到某句后按 Enter 跳转。
  - `base.html` 在 `<body>` 开头增加 `<a class="skip-link" href="#main">跳到正文</a>`，`#main` 加 `tabindex="-1"`，焦点样式为可见的 `:focus-visible` 外框。
- 涉及文件：`src/lecture_analyzer/web/static/style.css`、`web/static/app.js`、`web/static/reader.js`、`web/templates/base.html`、`web/templates/settings.html`、`web/templates/lecture.html`。
- 新增测试：`test_small_text_meets_wcag_aa`（7 个主题组合）、`test_contrast_helper_composites_translucent_backgrounds`、`test_font_size_preference_and_reduced_motion_are_wired`、`test_skip_link_and_transcript_keyboard_access`。

### A11Y-3 录像外挂字幕（WebVTT）

**完成情况：已完成。**

- 先核实了播放器：`views.lecture_view()` 用 `books.lecture_media_type()` 判断整讲有没有任何一节是录像（`media_type(part.media_path) == "video"`）；只要有一节是录像就用 `<video>`，否则用 `<audio>`。多节讲通过 `#parts-data` JSON（每节的 `src`、`offset`、`duration`、`video`）和 `reader.js` 的 `loadPart(index)` 切换媒体，整讲时间轴由各节 `part_offsets()` 拼成。
- 新增 `GET /lectures/{id}/vtt`，可选 `?part=N`（节号从 1 开始）：
  - 复用 `render_srt()` 生成主体，再补 `WEBVTT` 文件头、把时间码逗号换成点；没有复制一套 SRT 转换代码；
  - `render_vtt(segments, offset_ms=..., duration_ms=...)` 把整讲时间轴上的句子裁到指定节并平移到从 0 开始；
  - cue 文本里的 `&`、`<`、`>` 先转义，块之间空行分隔；
  - 讲不存在或节号越界返回 404；尚无转写的讲返回合法的空 `WEBVTT`；
  - 中文文件名用 RFC 5987 `filename*=UTF-8''...`，响应头是 `inline`（字幕资源不应触发下载）。
- `lecture.html` 的视频分支增加 `<track id="player-track" kind="subtitles" srclang="zh" label="转写" default src="/lectures/{id}/vtt?part=1">`；音频分支不加。`reader.js` 的 `loadPart()` 同步更新字幕轨：先设 `mode = "hidden"` 再改 `src`（Chromium 才会重新加载 cue），然后按用户是否主动关闭字幕决定 `showing` 还是 `disabled`；音频节临时禁用，切回录像节不会把用户关掉的字幕强制打开。
- 播放器区域改成原生 `<details id="player-details" open>`，点击“播放器”即可折叠；折叠状态存在 `localStorage` 的 `lec_player_collapsed`，页面里紧挨 `details` 的内联脚本在绘制前按记录收起，避免闪一下再折叠；无 JS 时默认展开、照常播放。
- 涉及文件：`src/lecture_analyzer/render.py`、`web/app.py`、`web/templates/lecture.html`、`web/static/reader.js`、`web/static/style.css`。
- 新增测试：`test_render_vtt_format_escaping_and_blank_lines`、`test_render_vtt_offsets_and_clips_to_part`、`test_vtt_endpoint_and_rfc5987_filename`（含 404）、`test_vtt_part_offsets_and_player_track`（含音频/视频轨道差异）、`test_player_can_collapse_and_remembers_state`。

### J-3 批量添加多讲

**完成情况：已完成。**

- 新增纯函数模块 `src/lecture_analyzer/lecture_batch.py`：
  - `plan_batch_lectures(paths, next_seq, existing_seqs)` 负责解析、归组、排序、分配讲次和标冲突；
  - 支持 `第3讲-1.mp4`、`第三讲-2.mp4`、`3-2.mp4`、`3.2.mp4`、`3_2.mp4`、`L03_part2.mp4`、`Lecture 3 Part 2.mp4` 等命名；同一讲的多个文件按节号/文件名自然顺序合成一讲的多节；
  - 节号必须是 **从 1 开始的连续 1..N** 才归为一讲；`3-2`、`3-3` 这种没有第 1 节的，或 `09-01`、`9.8`、`26-09-01` 这种日期式/三段数字，都退回“每个文件单独一讲”，宁可让用户在预览里手动合并，也不错误拼接；
  - `第3讲（上/中/下）` 映射为第 1/2/3 节，`第3讲（前/后）` 映射为第 1/2 节；`第0讲`、`Lecture 0` 和小于 1 的讲次按无编号文件处理，不会再和第 1 讲撞成同一个 `seq`；
  - 文件夹名是讲次时（如 `第3讲/1.mp4`、`第3讲/2.mp4`）也归到同一讲；日期样子的文件夹（如 `09-01/`）不当作讲次；
  - 无讲次命名的文件每个单独一讲，按文件名自然排序后从 `next_seq` 依次编号；批内 `seq` 重复时 `conflict=True` 且带“讲次在本批重复”的原因，预览表直接标红；
  - 带讲次命名的文件用命名里的讲次作为默认 `seq`（如 `第3讲` → 3），这样课程已有第 3 讲时预览表能立即标出冲突；如果一律从 `next_free_seq` 起编号，默认流程永远不会与已有讲次相遇，冲突提示就失去意义。用户仍可在预览表里改讲次。
- 网页流程：
  - 课程页“添加一讲”下方新增“批量添加多讲”表单；桌面版沿用 `data-pick="files"` 原生多选对话框；
  - 网页版提供 `<input type="file" multiple>` 与“文件所在文件夹”输入框，`app.js` 只把浏览器能拿到的文件名和用户填的文件夹拼成完整路径，再交给现有添加讲接口同样的 `path_list()` 校验（不复制、不上传原文件）；无 JS 时仍可直接粘贴完整路径；
  - 提交后进入 `batch_preview.html` 预览表：逐行显示讲次、标题、包含的文件，可改讲次、改标题或取消勾选；
  - 预览表对已存在的讲次和批内重复讲次标红并提示；确认接口在创建前再次校验重复讲次和已有讲次，并校验讲次上限 `1..9999`，冲突时返回 400，不静默覆盖；
  - 确认成功后整批讲（含各节）在同一个 SQLite 事务里写入；任何一行失败都 `rollback` 全部，不会留下“前几行已经创建”的半批数据。单个添加 `add_lecture` 的行为保持不变。
- 命令行：`lec lecture add` 的 `--seq` 改为可选，省略时用 `next_free_seq(library, course)` 自动取下一讲；显式传 `--seq` 的行为不变。
- 涉及文件：新增 `src/lecture_analyzer/lecture_batch.py`、`src/lecture_analyzer/web/templates/batch_preview.html`；修改 `src/lecture_analyzer/archive.py`（抽出公开的 `number_value()` 供自然排序与讲次解析共用）、`web/manage_lectures.py`、`web/templates/course.html`、`web/static/app.js`、`web/static/style.css`、`cli.py`。
- 新增测试：`test_plan_batch_lectures_groups_common_part_names`、`test_plan_batch_lectures_handles_number_and_l_prefixes`、`test_plan_batch_lectures_natural_order_chinese_numbers_and_conflicts`、`test_plan_batch_lectures_uses_parent_folder_as_lecture`、`test_plan_batch_lectures_plain_files_keep_natural_order`、`test_batch_preview_and_confirm_create_grouped_lectures`、`test_batch_preview_marks_conflict_and_confirm_refuses`、`test_batch_confirm_can_skip_unchecked_rows`、`test_cli_lecture_add_without_seq_uses_next_number`。

### J-5 设置页切换 Gemini 的接入方式

**完成情况：已完成。**

- `config_edit.py` 新增 `is_gemini_profile()` 与 `set_gemini_access(cfg, name, mode)`：
  - `relay`（中转站 / OpenAI 兼容 `/v1`）：`adapter = "openai_compat"`、`structured = "json_object"`；只在 `options` 里没有 `stream` 时补 `stream = true`（带示例注释），用户自己设置的 `stream` 值/注释不覆盖；
  - `official`（Google 官方直连）：`adapter = "gemini"`、`structured = "native"`；只删中转站默认的 `options.stream = true`，用户显式设的 `stream = false` 保留，以便再切回中转站时还是用户的选择。`[models.gemini.options]` 表、表里的其他键、被注释掉的备用项和相邻注释都不删除；
  - 已经是目标 adapter 且 `structured` 也一致时直接返回、不写盘，重复点“切换”是幂等的；
  - 用 tomlkit 解析、修改、原子写回，保留注释和顺序；只动指定的 Gemini 类档案，其他档案和 `config.example.toml` 默认值都不变；写盘前仍走临时文件试读。
- `settings_page.py` 的档案行增加 `gemini` / `access_mode`；设置页模型卡片新增“接入方式”下拉与“切换”按钮，POST `/settings/models/{name}/access` 复用 `read_form` 的 CSRF 校验。切换成功的提示明确要求重新“测试连接”和“检测能力”。
- 涉及文件：`src/lecture_analyzer/config_edit.py`、`web/settings_page.py`、`web/templates/settings.html`、`web/static/style.css`。
- 新增测试：`test_gemini_access_switch_preserves_comments_and_is_idempotent`（字段、注释、其他档案、往返幂等）、`test_settings_page_offers_gemini_access_mode`（页面入口、成功提示、非法模式 400）。

### 未做的事与原因

- J-1（显示外语 aliases 开关）、J-2（非应试自学模式）、C-1（默认模型策略与省钱预设）、L-5（覆盖率提示与“必考”改名）：仓库所有者已在 `work/decisions/OWNER_DECISIONS.md` 明确否决，本组不做。
- T-5（代码签名）、Q1、Q2 不在本组范围；没有改依赖、`uv.lock`、`SCHEMA_VERSION`、`prompts/*.md`，没有改总复习章节指纹输入。
- 没有把字号档位做成服务端 Cookie 配置：任务明确要求 `localStorage`，且 `base.html` 的内联脚本已在绘制前应用；这样设置页和阅读页都不依赖服务端往返。
- 没有把批量预览做成前端实时重算：预览表用服务端渲染 + 普通表单行编辑，无 JS 也能完成“改讲次/标题、取消行、确认”，不引入前端构建链。

### 本组测试结果

- 新增测试文件：`tests/test_round4_a11y.py`（审阅修复后 55 个测试，覆盖 A11Y-1/2/3、J-3、J-5 和 H1～H14 回归）。
- 修复前：40 个测试，`686 passed, 9 skipped, 2 deselected`；统筹方审阅修复后：

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
701 passed, 9 skipped, 2 deselected
```

- 前端脚本通过 `node --check src/lecture_analyzer/web/static/app.js` 与 `node --check src/lecture_analyzer/web/static/reader.js`（审阅修复后再次执行）。
- 本组没有 commit、没有 push；改动全部留在工作区。


### 统筹方审阅后的修复

统筹方审阅提出 H1～H14，下面逐项先补失败测试、再修代码；`tests/test_round4_a11y.py` 从 40 个测试增加到 55 个。

- **H1/H9 空格键冲突：已修。** 转写句的 keydown 只处理 `Enter`，不再拦截空格；空格仍由播放器全局快捷键处理。新增 `test_transcript_keydown_only_enter_keeps_global_space_shortcut`。无头 Chrome 实测：Tab/聚焦到第 3 秒的句子后按 Enter 跳到 3.12s，再按空格暂停在 3.12s；页面提示“空格 播放”保持一致。记录里已写明“键盘用户可 Tab 到某句后按 Enter 跳转”。
- **H2 换节字幕不刷新/强制打开：已修。** `syncTrack()` 在改 `src` 前先把 `mode` 设为 `hidden`（Chromium 才重新加载 cue）；用 `subtitlesOff` / `autoDisabled` 区分“用户主动关闭”和“音频节临时禁用”。用户关掉字幕后换节保持关闭，音频节切回录像节也不会强制打开。新增 `test_track_switch_sets_mode_before_src_and_respects_user_choice`；无头 Chrome 实测混合讲从音频节切到录像节会请求 `?part=2`、cue 正常加载，关闭字幕后自动续播第 2 节仍保持关闭。
- **H3 日期被误认成讲-节：已修。** 节号必须从 1 连续到 N 才归组；`09-01`、`9.8`、`26-09-01`、日期式文件夹都退回每个文件单独一讲；`3-2` 没有第 1 节也不合并。新增 `test_plan_batch_lectures_does_not_group_date_names`、`test_plan_batch_lectures_requires_consecutive_parts_from_one`。
- **H4 第 0 讲撞第 1 讲/批内重复：已修。** 讲次小于 1（`第0讲`、`Lecture 0`、`0.mp4`）按无编号文件处理；批内重复会在 `BatchLecture.conflict_reason` 标记，预览表用红色 chip 显示。新增 `test_plan_batch_lectures_treats_nonpositive_numbers_as_unnumbered`。
- **H5 上/中/下、前/后：已修。** 分别映射为第 1/2/3、1/2 节，按节号排序。新增 `test_plan_batch_lectures_orders_chinese_part_suffixes`。
- **H6 批量确认非原子：已修。** `Library` 抽出不提交的 `_insert_lecture()`，新增 `add_lectures()` 在一个事务里写完整批；任一行失败回滚全部。确认接口在写库前校验 `seq <= 9999`，超出返回 400。单条 `add_lecture` 的行为不变。新增 `test_library_add_lectures_rolls_back_whole_batch`、`test_batch_confirm_rejects_too_large_seq_without_partial_write`；直接对 `add_lectures` 注入重复讲次，确认第一行也不会留下。
- **H7 文件夹引号：已修。** 网页版批量选择器先去掉资源管理器复制路径两端的单/双引号，再去尾部斜杠。新增 `test_batch_folder_input_strips_quotes`。
- **H8 VTT 空行截断 cue：已修。** `render_vtt()` 在复用 `render_srt()` 前把句子内部空行折叠成单换行；`render_srt()` 输出不变。新增 `test_render_vtt_collapses_internal_blank_lines_without_changing_srt`。
- **H10 最大化尺寸被写成正常尺寸：已修。** 订阅 pywebview 的 `maximized`/`restored`/`minimized` 事件维护自己的 `_maximized`/`_minimized`；最大化或最小化时只写 `window_maximized`，不覆盖正常宽高。启动时先按正常尺寸建窗，`shown` 后再最大化。另加尺寸兜底：事件未触发但窗口已接近工作区时也按最大化处理。新增 `test_remember_window_preserves_normal_size_when_maximized`、`test_maximize_events_update_state_and_startup_uses_normal_size`。
- **H11 对比度最不利底色：已修。** 测试新增 `--muted` 对 `--panel-bg`、`--th-bg`、`--card-alt` 的检查；aurora 按 `.app` 径向渐变 `#b4c4ff` / `#f6bfe8` / `#b2ecdb` / `#e6e8fa` 叠加 `saturate(1.3)` 后合成，关闭毛玻璃用未饱和渐变；Fluent 透明侧栏/导轨按线性渐变检查。按 HSL 明度重调了 paper/fluent/mono/academy/night/aurora 的 `--muted`、`--side-muted`、`--rail-fg`，全部最不利值 ≥ 4.5:1（见上表）。记录里 aurora `--rail-fg` 的 5.21 笔误改为 5.22（旧测试法），新测试法数值 4.63。
- **H12/H13 切 Gemini 接入方式破坏 options：已修。** 只增删 `options.stream` 这一个键及其行尾注释；`[models.gemini.options]` 表、空表、被注释掉的备用项和相邻注释都保留；relay 只在没有 `stream` 时补默认值，不覆盖用户 `stream=false`；已经是同一模式时直接返回、不写盘，重复点击幂等。新增 `test_gemini_access_keeps_options_table_and_trivia`、`test_gemini_relay_switch_does_not_overwrite_user_stream`，覆盖 custom options、注释、行内表和 official→relay 往返。
- **H14 多显示器主屏取错：已修。** 新增纯函数 `select_primary_screen()`，在 `webview.screens` 里选原点 `(0,0)` 的主屏，找不到才退回第一块；`_work_area_from_pywebview()` 使用它。新增 `test_primary_screen_selection_prefers_origin`。

**验证与约束：** 全量 `uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider` 为 `701 passed, 9 skipped, 2 deselected`；`node --check` 检查 app.js/reader.js 通过。没有改 `prompts/*.md`、章节指纹输入、`SCHEMA_VERSION`、依赖或 `uv.lock`；没有 commit/push；第三轮和第四轮第 1～3 组的未提交改动保持不动。

## 第四/五轮 · 第 5 组：可靠性与透明（R-2、R-1、P-1/P-2、O-1/O-3）

执行日期：2026-11-27。分支 `improve/round3-2026-11-26`；第三轮和第四轮第 1～4 组的未提交改动保持不变。本组只改工作区，不 commit、不 push。

### R-2 数据库在线热备与恢复

**完成情况：已完成。**

#### 在线备份

- 新增 `src/lecture_analyzer/backup.py`，所有复制都走 `sqlite3.Connection.backup()`（在线备份 API），不直接复制 `.db` 文件。WAL 中尚未 checkpoint 的已提交数据会按事务页一并写入备份；备份文件统一切换成 `journal_mode=DELETE`，是单文件，不需要同时拷贝 `-wal` / `-shm`。
- 备份目录为 `<书库数据目录>/backups/`；文件名 `lecture-YYYYmmdd-HHMMSS.db`，同一秒内重复备份自动加 `-1`、`-2`。先写到同目录的临时文件，做 `PRAGMA quick_check` 后再 `os.replace` 原子改名；失败时删除临时文件。
- `KEEP_BACKUPS = 7`（常量），普通备份滚动保留最近 7 份；`pre-restore-…` 恢复前副本不参与滚动删除，避免恢复操作把“后悔药”删掉。`BACKUP_INTERVAL_HOURS = 24` 也是常量。
- `web/app.py` 的 `lifespan` 在 `jobs.start()` 之前调用 `backup.startup_backup_quietly()`：`desktop`、桌面版无 WebView2 时的浏览器模式、`lec serve` 都走 `create_app`，因此都会执行；距上次备份不足 24 小时或还没有数据库时跳过。任何异常只写日志（`logging` 的 warning，桌面版会进 `desktop.log`），不会阻断启动。
- **批量写入（批量添加多讲）之前没有额外自动备份**，理由：批量添加走 `Library.add_lectures()` 的单个 SQLite 事务，只新增讲和节、不修改或删除已有数据，任何一行失败会整体回滚；它不构成“覆盖旧数据”的高风险操作。为了每次批量补录都复制整库会明显拖慢常用流程，而启动时 24 小时热备和原有的 schema 迁移前备份已经覆盖了可回滚范围。真正会改动已有数据的危险操作（schema 升级）仍沿用原来的 `lecture.db.bak-vN` 备份。
- 涉及文件：新增 `src/lecture_analyzer/backup.py`；修改 `src/lecture_analyzer/web/app.py`。

#### 命令行

- 新增 `src/lecture_analyzer/cli_backup.py`：
  - `lec backup list`：列出备份文件名、时间、大小，并提示最近一次备份和恢复命令；
  - `lec backup now`：立即做一次在线备份（可在书架运行时使用，依靠 SQLite 在线备份 API）；
  - `lec backup restore <名称>`：先按名称在备份目录里精确查找（拒绝路径分隔符）；恢复期间一直持有 `data/work/jobs/runner.lock`（复用现有执行器锁），拿不到就拒绝；任务表中还有 queued / running / paused 的任务也拒绝。确认后先把当前数据库另存为 `pre-restore-…`，再用备份 API 覆盖当前库，并做 `quick_check`。
- `BackupError` 加入 `cli_common.FRIENDLY_ERRORS`，失败时给出中文说明而不是堆栈。
- 涉及文件：新增 `src/lecture_analyzer/cli_backup.py`；修改 `src/lecture_analyzer/cli.py`、`src/lecture_analyzer/cli_common.py`。

#### 设置页

- `settings_view` 增加备份列表、上次备份时间、保留份数和间隔；设置页新增「备份与恢复」区块，只显示列表、上次备份时间和命令 `lec backup restore <名称>` / `lec backup list`，**没有任何网页恢复按钮或 POST 恢复路由**。
- 涉及文件：`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`。

#### 新增测试（`tests/test_round4_reliability.py`）

- `test_backup_contains_uncheckpointed_wal_data`：保持连接打开、WAL 尚未 checkpoint 时备份，备份文件能读到已提交数据，且没有伴随 `-wal`；
- `test_backup_rolling_keeps_latest_seven_and_pre_restore_copies`：连续 9 次备份只留最近 7 份；`pre-restore` 副本不被滚动删除；
- `test_backup_due_after_24_hours`：上次备份 23 小时 59 分不备份，满 24 小时备份；
- `test_backup_failure_does_not_block_startup`：把 `create_backup` 替换成抛 `OSError`，`TestClient` 仍能打开书架且日志有“自动备份书库失败”；
- `test_restore_refuses_when_shelf_or_jobs_running`：执行器锁被持有、任务表有未结束任务时均拒绝恢复；
- `test_restore_saves_current_database_first`：恢复后当前库回到备份内容，`pre-restore-…` 里保留恢复前的新数据；
- `test_cli_backup_now_list_and_restore`：命令行备份、列出、恢复全流程。

### R-1 版本号、环境体检与诊断包

**完成情况：已完成。**

#### 版本号

- `base.html` 底部状态栏增加 `v{{ app_version }}`；`app.py` 把 `lecture_analyzer.__version__` 注入模板全局。设置页标题副行显示「版本 v…」。`app_version` 直接来自 `__version__`，没有另设版本常量。
- 涉及文件：`src/lecture_analyzer/web/app.py`、`src/lecture_analyzer/web/templates/base.html`、`src/lecture_analyzer/web/templates/settings.html`、`src/lecture_analyzer/web/static/style.css`。

#### `lec doctor`

- 新增 `src/lecture_analyzer/doctor.py`，`run_doctor()` 只读检查以下项目，全部输出「正常 / 注意 / 问题」：
  1. Python 版本与运行方式：根据 `lecture_analyzer` 包旁边是否有 `pyproject.toml` 判断源码运行/安装版；
  2. ffmpeg：`media.ffmpeg_exe()` 存在并实际执行 `-version`；
  3. 7-Zip：复用 `archive.find_tool(".7z")`（找不到时只记「注意」，zip 仍可用）；
  4. `config.toml`：`load_config()` 能否加载，`cfg.check()` 的问题逐条列出；
  5. 各模型档案：型号是否填写、OpenAI 兼容档案接口地址是否填写、`api_key_env` 对应密钥是否存在；默认不联网，`--online` 才调用第 2 组已有的 `llm.probe.ping()` 和 `check_capabilities()`；
  6. 书库和数据目录能否写入、磁盘剩余空间（< 500 MB 记问题，< 2 GB 记注意）；
  7. 是否位于云同步文件夹：复用 `apphome.sync_warning()`；
  8. 本地语音识别依赖：用 `importlib.util.find_spec` 检查 numpy、torch、funasr、transformers、modelscope（与现有延迟导入的模块一致），当前默认用本地转写时缺依赖记问题，默认大模型转写时记注意；
  9. 数据库 `PRAGMA user_version` 与 `SCHEMA_VERSION` 对比、`PRAGMA quick_check`、最近一次备份（无备份或超过 7 天记注意）。
- 新增 `src/lecture_analyzer/cli_diagnostics.py`，在 `cli.py` 注册 `lec doctor`；有「问题」时以退出码 1 结束，方便脚本判断。`--bundle` 与报告同时输出。
- 涉及文件：新增 `src/lecture_analyzer/doctor.py`、`src/lecture_analyzer/cli_diagnostics.py`；修改 `src/lecture_analyzer/cli.py`。

#### 诊断包与脱敏

- `lec doctor --bundle <路径.zip>` 和设置页「导出诊断包」按钮（POST `/settings/diagnostics/bundle`，复用 `read_form` 的 CSRF 校验，在浏览器下载 zip）共用 `doctor.write_bundle()` / `bundle_bytes()`。
- 包内包含：`doctor.txt`（体检报告，同样经过脱敏）、`config.redacted.toml`、`env.keys.txt`（只列 `.env` 键名）、`logs/job-*.log`（最近 5 个任务日志末尾各 120 行）、`desktop.log.tail.txt`（末尾 200 行）、`system.txt`（版本、运行方式、Python、平台、架构）、`database.txt`（schema 版本与各表行数）、`README.txt`（内容清单、脱敏说明、分享前自行检查的提醒）。
- 脱敏是纯函数并单独测试：
  - `redact_text()` 按 `api_key_env` 的实际值、`.env` 中名字像密钥的值、`sk-…`、`AIza…`、GitHub token、AWS key、`Bearer …` 等常见格式去除密钥/令牌；
  - `redact_home()` 把用户主目录（含 Windows `C:\Users\<名字>` 和 `/home`、`/Users`）替换为 `~`；
  - `redact_paths()` 把 Windows 盘符绝对路径、`/home`、`/Users` 等绝对路径以及 `~` 下带扩展名的课程素材文件缩减为文件名；
  - `redact_urls()` 只保留 `协议://主机名`，去掉账号、端口、路径和查询参数；
  - `redact_config_text()` 另行把 `api_key` / `token` / `secret` / `password` / `authorization` 等键的值替换为 `***`，但保留 `api_key_env`、`model_env`、`base_url_env` 等“变量名”；
  - `book.json` 导出不在诊断包内，单独在 P-2 处理。
- 涉及文件：`src/lecture_analyzer/doctor.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/forms.py`（抽出 `attachment_headers` / `inline_headers` 供下载复用）、`src/lecture_analyzer/web/app.py`、`src/lecture_analyzer/web/templates/settings.html`。

#### `desktop.log` 轮转

- `desktop._log_to_file()` 改用 `logging.handlers.RotatingFileHandler` 包装的文本流：`DESKTOP_LOG_MAX_BYTES = 5 * 1024 * 1024`、`DESKTOP_LOG_BACKUPS = 3`。写入前按“当前大小 + 本次文本字节数”判断是否轮转，避免把最新一行留在空文件里；`rotate` 后继续写新文件。`print` / `traceback` 的输出路径不变。
- 涉及文件：`src/lecture_analyzer/desktop.py`。

#### 新增测试（`tests/test_round4_reliability.py`）

- `test_doctor_report_covers_all_required_items`：九项检查键齐全、状态在「正常/注意/问题」里、报告含全部检查项和“不会自动发送”；
- `test_doctor_online_uses_existing_probe`：`--online` 路径调用 `probe.ping` / `check_capabilities`；
- `test_redaction_functions_remove_keys_paths_and_relay_paths`：密钥、Bearer、主目录、Windows/课程素材路径、中转站 URL 路径均被去除，`api_key_env` 变量名保留；
- `test_bundle_has_expected_files_and_no_secrets`：真实生成 zip，检查文件清单、README、数据库行数、`env.keys.txt`，并扫描整包确认没有密钥、主目录和 `/v1` 路径；
- `test_bundle_doctor_report_is_redacted`：`doctor.txt` 里的主目录也被替换；
- `test_cli_doctor_prints_report_and_writes_bundle`：`lec doctor --bundle` 生成 zip；
- `test_desktop_log_rotates_by_size`：小阈值下产生 `.1`，最多保留当前 + 2 份，最新内容仍在当前文件。

### P-1 / P-2 数据流向透明与隐私提示

**完成情况：已完成。**

#### 数据流向卡片

- 新增 `src/lecture_analyzer/dataflow.py`：按 `cfg.steps` 生成每个联网步骤的「步骤 / 会发送的内容 / 模型档案 / 主机名」，内容覆盖课件页图片与文字、转写片段、考试方案相关转写、笔记与课程记忆、资料页面、总复习、问题与附件等；按当前配置动态计算，不写死档案名。
- 主机名取自档案实际解析出的接口地址（含 `OPENAI_BASE_URL` 环境变量）；已知官方主机（Anthropic、Google、OpenAI、DeepSeek、Moonshot、通义、智谱、火山、MiniMax、百度千帆、腾讯混元）不标中转；本机 `127.0.0.1` / `localhost` 标为「本机」；其他自定义地址标「第三方中转」。
- 设置页新增「数据会发往哪里」卡片：顶部说明“录音原件、课件副本、笔记和数据库只在本机”；表格逐步骤列出；本地语音识别时显示「在本机处理，不外发」，大模型转写时显示「录音切片（MP3）」及目标档案。
- 档案使用中转站地址时，模型卡片标题下增加一行灰字：「数据会经过第三方中转服务（主机名），请勿上传涉密或含隐私的材料。」
- 涉及文件：新增 `src/lecture_analyzer/dataflow.py`；修改 `src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`。

#### 问答附件提示

- `qa_page.qa_page()` 把问答步骤实际使用的主机名传入模板；`qa.html` 附件选择区上方增加一行灰字：「附件内容会发给问答模型（主机名）处理；截图前请遮挡姓名、学号等个人信息。」没有 JS 时同样可见。
- 涉及文件：`src/lecture_analyzer/web/qa_page.py`、`src/lecture_analyzer/web/templates/qa.html`。

#### `book.json` 导出路径脱敏

- 先核实了导出里的路径字段：`第NN讲/lecture.json` 的 `lecture.parts[].media_path` 是录音录像的绝对路径；`book.json` 的 `materials[].source` 是资料的原始位置（可能是绝对路径，也可能是 `压缩包!内部路径`）。其他字段是标题、编号、时长、状态、页码、文件名等，不含本机目录。
- 全仓检查后确认没有任何代码读取这两个导出字段（导出是只写产物；播放、删除、重绑都直接读书库里的 `lecture_part.media_path` / `material.source`）。因此不存在“删掉字段会破坏功能”的依赖。
- 处理方式：为了保持 `BOOK_SCHEMA_VERSION = 3` 的字段形状不突变，没有删除键，而是把值统一交给新增的 `books.public_name()`：绝对路径、`压缩包!内部路径` 都只保留最后的文件名。`book.json` 和 `lecture.json` 都不再出现本机用户名、盘符或目录层级；执行记录在此说明该取舍。
- 涉及文件：`src/lecture_analyzer/books.py`。
- 新增测试：`test_dataflow_rows_are_built_from_config`（官方/中转/本机、未配置档案、本地 ASR 不外发）、`test_book_export_does_not_contain_absolute_paths`（导出 JSON 不含临时目录或主目录，媒体与资料字段只剩文件名）、`test_qa_page_shows_attachment_privacy_hint`。

### O-1 / O-3 社区与反馈入口

**完成情况：已完成。**

- 新增 `.github/ISSUE_TEMPLATE/bug_report.yml`：引导附 `lec doctor` 输出或诊断包，要求填写版本、运行方式、系统硬件，并在提交前勾选“已检查粘贴/上传内容没有密钥和隐私”；
- 新增 `.github/ISSUE_TEMPLATE/feature_request.yml`：问题、建议、现有绕过方式、涉及模块，并提示项目对离线、零遥测、无内置密钥、无前端构建链的原则；
- 新增 `.github/ISSUE_TEMPLATE/config.yml`：指向 GitHub Discussions 和私密安全报告；
- 新增 `.github/PULL_REQUEST_TEMPLATE.md`：改动说明、关联 Issue、测试命令、敏感信息/依赖/Schema/提示词检查清单；
- 新增 `SECURITY.md`：使用 GitHub 的 Private vulnerability reporting（Security → Report a vulnerability），明确不留个人邮箱，说明报告应包含的信息、处理方式和不在范围内的项目；
- `README.md` 增加「反馈与支持」小节：`lec doctor` / 诊断包、Issue 模板、Discussions、SECURITY.md，并重申零遥测；
- 设置页新增「反馈与支持」区块：「导出诊断包」按钮、GitHub「反馈问题」链接（`https://github.com/2773281213/lecture-analyzer/issues/new/choose`）和 Discussions 链接，并注明只是打开网页、不会自动附带任何数据。
- 涉及文件：`.github/ISSUE_TEMPLATE/bug_report.yml`、`.github/ISSUE_TEMPLATE/feature_request.yml`、`.github/ISSUE_TEMPLATE/config.yml`、`.github/PULL_REQUEST_TEMPLATE.md`、`SECURITY.md`、`README.md`、`src/lecture_analyzer/community.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`。

### 未做的事与原因

- 没有做 T-5、Q1、Q2，也没有做 J-1、J-2、C-1、L-5：不在本组范围或仓库所有者已否决。
- 没有新增配置项：备份间隔/保留份数按任务要求写成常量；诊断包内容也固定，避免多一个容易配错的项。
- 没有引入网络上报、遥测或崩溃自动上传：诊断包只在用户点击/执行时于本机生成；`lec doctor` 默认不联网，`--online` 是用户明确要求。
- 没有改 `SCHEMA_VERSION`、依赖、`pyproject.toml` / `uv.lock`、`prompts/*.md` 或总复习章节指纹输入；没有 commit / push。

### 本组测试结果

- 新增测试文件：`tests/test_round4_reliability.py`（37 个测试，含统筹方审阅后的回归用例）。
- 每个子项完成后均跑全量测试；最终结果：

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
738 passed, 9 skipped, 2 deselected
```

- 前端脚本通过 `node --check src/lecture_analyzer/web/static/app.js` 与 `node --check src/lecture_analyzer/web/static/reader.js`（本组没有改前端脚本，设置页与问答提示均为服务端渲染，无 JS 也可用）。
- 本组没有 commit、没有 push；改动全部留在工作区。


### 统筹方审阅后的修复（K1～K18）

统筹方用只读审查代理复现了 18 条问题；本组逐条先补/改回归测试，再修代码。审查脚本位于仓库外临时目录，只读运行验证，没有修改脚本。

- **K1（高危，路径脱敏）：已修。** `doctor.redact_paths()` 现在把分隔符看作一个或多个 `\` 或 `/`：支持单反斜杠、Python repr 的双反斜杠、正斜杠、`WindowsPath('…')`、UNC 路径和同一行的多个盘符路径；`redact_home()` 同样处理主目录的双反斜杠/正斜杠写法；`redact_config_text()` 的 `data_dir` / `model_dir` 先走 `_redact_config_path()`（主目录保留 `~`，其余绝对路径只留文件名）。新增纯函数测试覆盖真实 `OSError` 文本、`tomlkit` 写出的 TOML、`D:/…`、UNC、`WindowsPath(...)` 和同一行两个路径。诊断包生成时再对每个文本文件做兜底扫描：把当前用户名（`USERNAME` 与主目录最后一段）、主目录的各种写法和实际密钥值再替换一次；如果仍有残留，抛 `BundleError` 停止生成并提示原因。`README.txt` 的脱敏说明已同步为实际行为。
- **K2（恢复当前库损坏/丢失）：已修。** 恢复前另存改为 `_archive_current_best_effort()`：当前库在线备份失败时，原样复制 `lecture.db`、`-wal`、`-shm` 为 `pre-restore-…-raw.*`；当前库不存在时跳过另存。恢复时先把备份通过 backup API 写到同目录临时文件，`quick_check` 通过后再删除旧库及 `-wal/-shm`、`os.replace` 覆盖；报错区分“备份文件有问题”“当前数据库被占用”“当前库另存失败”。新增当前库损坏、当前库丢失、同连接占用安全失败三种回归测试。
- **K3（恢复确认与锁顺序）：已修。** `lec backup restore` 先 `find_backup` 和 `typer.confirm`，确认后才拿 `runner.lock`；拿到锁立即复查 queued/running/paused 任务并执行恢复，不在持锁期间等待输入。边界说明：书架作为**非执行器**运行时（例如桌面版是执行器、另开的 `lec serve` 只提交任务）本身不持有 `runner.lock`，现有锁检测不到它；这是本实现的已知边界，执行记录在此写明。桌面版执行器关闭后 `lec serve` 仍可能继续服务但未持有锁，恢复前应关闭所有书架窗口/进程。
- **K4（滚动删除与时钟异常）：已修。** `prune_backups(..., protect=本次 target)` 跳过刚生成的备份；`due_for_backup()` 发现文件名时间在未来（超过 1 小时）时视为时钟异常，照常触发备份；`create_backup()` 把 OSError 统一包装为 `BackupError`。新增时钟回拨、未来时间、备份目录被占测试。
- **K5（UNC 只读打开）：已修。** `backup._check_database()`、`doctor._database_check()`、`doctor.database_summary()`、`cli_backup._unfinished_jobs()` 不再拼 `file:` URI，统一用普通路径打开后 `PRAGMA query_only = ON`；`_unfinished_jobs` 打不开任务表时拒绝恢复而不是放行。`unc_case.py` 在 `\\localhost\C$` 和 `\\127.0.0.1\C$` 上备份成功。
- **K6（desktop.log 轮转健壮性）：已修。** `_RotatingTextStream` 加 `threading.Lock`；`doRollover` 失败时调用 `handler._open()` 重新打开并继续追加；`write` / `flush` 捕获所有异常，日志写入不再向外抛。`desktop.main()` 把 `_log_to_file()` 移到单实例检测之后，第二个实例不会先占用日志。审查脚本 `log_rotate.py`、`log_race.py` 全部通过。
- **K7（非 UTF-8 配置）：已修。** `run_doctor()` 捕获 `UnicodeDecodeError` / `OSError` / `ValueError` 并作为「配置文件」检查的问题输出；`_write_bundle()` 读取 config.toml 也捕获 `UnicodeDecodeError`。新增 GBK 编码 `config.toml` 与 `.env` 回归测试。
- **K8（更多密钥写法）：已修。** `_SECRET_KEY` 覆盖 `api_key`、`x-api-key`、`authorization` 等；`_QUOTED_SECRET_ASSIGN` 支持 JSON/dict 的引号键和值；`_UNQUOTED_SECRET_ASSIGN` 支持 `Authorization: Basic …` / 裸 token；`_TOKEN_PATTERNS` 增加 `Basic …`；`_URL` 支持任意 `scheme://` 并去掉 userinfo/端口/路径/`key=`/`token=` 参数。新增 JSON、dict、Basic、裸 Authorization、`socks5://user:pass@host` 测试。
- **K9（问答附件双档案）：已修。** `qa_page` 传入 `qa_hosts = [qa_retrieve 主机, qa 主机]`（去重）；模板改为「附件内容会发给问答模型：检索模型（host1）和回答模型（host2）处理」；`STEP_CONTENT["qa_retrieve"]` 补上「提问附件」。新增双主机页面提示测试。
- **K10（拒答备用档案）：已修。** `DataFlowRow` 新增 `fallbacks`，沿 `profile.fallback_profile` 链收集档案名、主机和中转标记；设置页 ASR/步骤行显示「拒答时改发给：…」。新增 fallback 卡片测试。
- **K11（课程级转写）：已修。** `asr_row()` 解析 `llm:<档案>`，`course_asr_rows()` 读取各课程 `course.asr` 并以「录音转写（课程：课程名）」列出；`local_asr_row()` 发现任何课程使用大模型转写时不再显示「本机处理，不外发」。设置页路由把课程列表传给 `settings_view`。新增课程级 LLM 转写测试。
- **K12（社区入口）：已修。** 仓库没有开启 Discussions 和私密漏洞报告，所以 README、设置页、`config.yml` 全部改为指向 Issues；`community.py` 删除 `DISCUSSIONS_URL`；设置页只保留「反馈问题」。`SECURITY.md` 仍推荐 GitHub 私下漏洞报告，并新增备用方式：入口不可用时先开一个不含漏洞细节的 Issue、标题写「请求私下联系」；不留个人邮箱。
- **K13（SDK base_url 环境变量）：已修。** `dataflow.request_url()` 按适配器读取 `ANTHROPIC_BASE_URL`、`GOOGLE_GEMINI_BASE_URL`、`OPENAI_BASE_URL`，卡片主机名与 SDK 实际请求一致，中转提示随之出现。新增环境变量测试。
- **K14（发送内容补全）：已修。** `STEP_CONTENT` 的 `exam_plan`、`extract`、`integrate`、`review`、`report`、`qa_retrieve` 补上转写原文、老师原话、考试说明/通知、例题和附件等内容。
- **K15（本机地址措辞）：已修。** 指向 `127.0.0.1` / `localhost` 的转写档案只显示「本机服务；如果是转发网关，数据仍可能外发」，不再断言「不外发」；只有真正的本地 FunASR / Qwen3-ASR 才保留「在本机处理，不外发」。
- **K16（文件名带 !）：已修。** `books.public_name()` 只在 `!` 前缀后缀是 `.zip` / `.7z` / `.rar` 时才按压缩包内路径切分，`media_path` 不走切分；`重要!期末复习.pdf` 和 `Hello!.pdf` 保持原名。
- **K17（Issue 模板附件）：已修。** `bug_report.yml` 拆成 `doctor`（`render: text`，粘贴体检输出）和 `bundle`（不设 `render`，可拖入诊断包 zip）两个字段。
- **K18（临时文件）：已修。** 删除仓库根目录 `tmp_settings.html`；确认没有其他 `tmp_*` 调试文件残留；`.gitignore` 增加 `tmp_*.html` / `tmp_*.txt`。以后临时渲染页面放到仓库外临时目录。

新增/调整测试（`tests/test_round4_reliability.py`，37 个）：K1 真实路径/TOML/UNC/多路径、兜底拒绝；K2 损坏/丢失当前库恢复；K3 确认前不持锁；K4 时钟回拨/未来时间；K6 轮转失败与并发；K7 GBK 配置；K8 JSON/dict/Basic/userinfo；K9 双主机提示；K10 fallback 卡片；K11 课程级转写；K13 SDK 环境变量；K14 内容；K15 本机措辞；K16 `!` 文件名；K17 模板字段；K12 Issues-only 与 K18 临时文件检查。

**最终测试结果：**

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
738 passed, 9 skipped, 2 deselected
```

审查脚本只读运行结果：`redact_unit.py`、`doctor_txt_leak.py`、`doctor_robust.py`、`backup_cases.py`、`unc_case.py`、`log_rotate.py`、`log_race.py`、`restore_prompt_lock.py` 均不再复现对应问题（`config.redacted.toml` 的注释里仍会出现文档性的 `/v1` 字样，不是接口地址或敏感信息）。没有修改审查脚本；没有 commit / push；没有回退第 2～4 组改动。

## 本地大模型最小适配（L1~L4）执行记录

执行日期：2026-11-29。目标：让 Ollama（`http://127.0.0.1:11434/v1`）、LM Studio（`http://127.0.0.1:1234/v1`）、llama.cpp / vLLM 等 OpenAI 兼容本机服务能直接跑通，同时解决云端推理模型 `<think>` 污染 JSON、`extra_body` 无法透传、`include_usage` 无法关闭这三个高频问题。零新增第三方依赖，不改 `pyproject.toml` / `uv.lock`、`SCHEMA_VERSION`、`prompts/*.md` 和总复习章节指纹输入。

### L1：本机回环地址免密与全站就绪态收敛

- **做了什么**：在 `ModelProfile` 上收口 `LOCAL_HOSTS`（`localhost` / `127.0.0.1` / `::1`，仅回环，不含局域网）、`request_url()`、`is_local_endpoint`、`allows_empty_api_key`、`has_usable_auth`。本机回环地址没有密钥时 `required_api_key()` 返回占位串 `"local"`（openai SDK 要求非空），用户配置了真实密钥时仍优先使用真实密钥；密钥变量名不合法、档案漏填地址（D-1 防护）或指向 OpenAI 官方接口时一律不放行。设置页 / 课程与任务页 / `lec models` / `lec doctor` / `dataflow.py` 统一改用同一口径，修掉“界面显示就绪、点击测试连接却报缺少密钥”的断层。
- **改动的文件**：`src/lecture_analyzer/llm/base.py`、`src/lecture_analyzer/dataflow.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`（本机档案保留密钥框并显示“本机免密（可选填）”）、`src/lecture_analyzer/web/views.py`、`src/lecture_analyzer/cli.py`、`src/lecture_analyzer/doctor.py`。
- **新增测试**：`tests/test_local_llm.py` 的 A 组，覆盖三种回环写法和 `OPENAI_BASE_URL`、`api_key_env` 为 `""` / `OPENAI_API_KEY` / 其他变量、真实密钥优先、远程与局域网地址仍强制密钥、`allow_empty_key` 显式放行、D-1 空地址拦截、非法密钥变量名、设置页 / 课程页 / CLI / doctor 四处就绪态一致，以及 `dataflow` 与 `ModelProfile` 共用同一回环定义。

### L2：`extra_body` 透传与 `include_usage` 开关

- **做了什么**：`openai_compat` 在 `_request_kwargs()` 中读取 `options.extra_body`，必须是字典（非字典抛出清晰的 `LLMError`），非空时浅拷贝后交给 openai SDK 的 `extra_body` 参数；`_stream()` 读取 `options.include_usage`（默认 `True`），为 `false` 时不再发送 `stream_options`，用量按 `Usage(0, 0, 0)` 兜底。这样 Ollama 可以用 `{"options": {"num_ctx": 32768}, "keep_alive": "1m"}` 防止静默截断和显存长期占用，也能兼容不认识 `stream_options` 的旧版 llama.cpp / LM Studio。
- **改动的文件**：`src/lecture_analyzer/llm/openai_compat.py`。
- **新增测试**：B 组单元测试验证流式与非流式均透传 `extra_body`、空表不带、非字典不发送请求；`include_usage` 默认行为不变、关闭后请求不含 `stream_options` 且用量为 0；真实回环 SSE 测试进一步验证了 SDK 对 `extra_body` 的顶层合并和假服务端收到 `stream_options` 就返回 400 的场景。

### L3：前置 `<think>…</think>` 安全剥离

- **做了什么**：新增 `strip_thinking()`，只剥离响应开头（允许前导空白和连续多个块）已经闭合的 `<think ...>…</think>`，再交给原有 `extract_json_text()` 扫描；JSON 字符串内部的 `<think>` 字面量保持不变。若输出以未闭合的 `<think>` 开头，抛出明确的 `ValueError`（“模型输出停留在未结束的 <think> 思考块中……”），由 `generate_structured` 走现有纠错重试，绝不再从思考草稿里抓半成品 JSON。
- **改动的文件**：`src/lecture_analyzer/llm/base.py`。
- **新增测试**：C 组覆盖思考块内含草稿 JSON、连续多个/带属性的思考块、正文 JSON 字符串里的 `<think>` 字面量、未闭合报错、纠错重试第二次成功，以及连续两次未闭合转成 `StructuredOutputError`。

### L4：注释态 Ollama 范例、README 诚实说明与文档记录

- **做了什么**：`config.example.toml` 末尾新增整段注释态的 `# [models.ollama]` 范例（`adapter = "openai_compat"`、`base_url = "http://127.0.0.1:11434/v1"`、`structured = "json_object"`、`max_context = 32768`、`max_output = 8000`、`timeout_s = 1200`、`stream = true`、`stream_idle_s = 600`、`max_retries = 0`、`extra_body = { options = { num_ctx = 32768 }, keep_alive = "1m" }`），默认不启用，避免没装 Ollama 的用户多一张空卡片；README「新增模型」补充本地模型说明，如实写明 7B–14B 仅建议用于 `match` / `qa_retrieve` / 简单问答，`extract` / `integrate` 建议 32B 及以上，`page_digest` 时把 `digest_batch` 调到 1–2。
- **改动的文件**：`config.example.toml`、`README.md`、`docs/IMPROVEMENT_PLAN_ROUND4.md`（本记录）、`tests/test_local_llm.py`。
- **新增测试**：E 组验证注释块可直接取消注释并通过 `tomllib` 解析、默认配置不含 `ollama`、范例参数与 `max_context` 对齐；README 必须包含本机免密、7B–14B / 32B 分工和 `digest_batch` 说明；另验证 32K 上下文的 90 分钟长讲会被 `plan_windows()` 拆成多段。

### 测试方式与结果

- 新增 `tests/test_local_llm.py`（40 条测试），先用标准库 `ThreadingHTTPServer` 在 `127.0.0.1:0` 启动假 Ollama，实测真实 `openai` SDK 的探活、`/v1/models`、SSE 流式、结构化输出、`extra_body`、`include_usage = false` 和 `<think>` 剥离；全程不访问外网。
- 每个子项完成后均运行全量测试（TDD 红色阶段只允许尚未实现的后续子项失败）：L1 后 776 passed / 10 failed（失败均为 L2~L4 新测试），L2 后 778 passed / 8 failed，L3 后 784 passed / 2 failed；最终结果见下。
- 最终全量：

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
786 passed, 9 skipped, 2 deselected
```

### 未做的事与原因

- 没有把 `[models.ollama]` 作为默认启用的活跃档案：按统筹方决定只提供注释块，避免默认新书库多一张“没填型号”卡片和 `lec doctor` 的默认注意项。
- 没有对 `192.168.x.x` / `10.x.x.x` 等局域网地址自动免密：只有本机回环地址自动放行；局域网无鉴权服务必须在 `config.toml` 显式写 `options.allow_empty_key = true`（只留空 `api_key_env` 不再视为授权），数据去向仍如实标为内网地址。
- 没有新增依赖、没有改 `pyproject.toml` / `uv.lock` / `SCHEMA_VERSION` / `prompts/*.md` / 总复习指纹输入；没有 commit、没有 push。
- 没有实现模型自动下载、Ollama 原生 API（非 OpenAI 兼容层）或模型管理界面：不在本次“最小适配”范围内，保持改动可回滚。

### 发布前安全边界核查

执行日期：2026-11-29。对本地大模型适配做了一次对抗性自查，重点核对 `LOCAL_HOSTS`、`request_url()`、`is_local_endpoint`、`allows_empty_api_key`、`has_usable_auth`、`required_api_key()`、`missing_base_url`，以及 `strip_thinking()` 的解析边界。

- **发现并修复：非回环地址会被空密钥变量误放行。** 原实现最后的 `allow_empty_key` / `not api_key_env` 兜底，使 `api_key_env = ""` 的任意非官方地址都显示“免密”，包括 `http://127.0.0.1.evil.com/v1`、`http://localhost.example.org/v1`，以及 `OPENAI_BASE_URL` 指向的外部地址。现在只有 `request_url()` 解析出的主机名精确等于 `localhost` / `127.0.0.1` / `::1` 时才自动免密；其他地址一律要求真实密钥，局域网无鉴权服务必须显式设置 `options.allow_empty_key = true`。`api.openai.com`（含末尾带点的写法）始终拒绝占位密钥。
- **发现并加固：`OPENAI_BASE_URL` 指向官方时也会把非 OpenAI 密钥发出去。** 原 `missing_base_url` 只要从环境变量解析出地址就放行；若进程环境变量 `OPENAI_BASE_URL` 指向 `api.openai.com`、档案又没有显式 `base_url`，密钥不是 `OPENAI_API_KEY` 时请求仍会发往官方。现在只要档案没有显式填写 `base_url`、实际请求主机名为 `api.openai.com`（含末尾带点的写法），且密钥不是 `OPENAI_API_KEY`，就在创建客户端前拦截并提示填写接口地址。显式写在档案 `base_url` 里的官方地址、`OPENAI_API_KEY` 档案直连官方、`OPENAI_BASE_URL` 指向中转站均不受影响。新增 2 条回归测试（`tests/test_local_llm.py` 安全边界用例共 63 条）。
- **发现并修复：UTF-8 BOM 会让思考块剥离失效。** BOM（`U+FEFF`）不属于 Python 正则的 `\s`，原实现遇到 BOM 开头的 `<think>` 时既不剥离也不报错，可能把思考草稿里的伪 JSON 当成结果。现在前导空白/BOM、连续多个思考块、大小写混用都能正确处理；未闭合的 `<think>` 仍抛出明确错误，`generate_structured` 最多只发两次请求。
- **边界判定（保守口径）：** `http://user@127.0.0.1/v1` 的目标主机仍是精确回环地址，按免密处理；`http://0.0.0.0:11434/v1`、`http://127.0.0.2/v1`、`http://[::ffff:127.0.0.1]/v1` 都不在最小精确白名单里，按非本机处理、要求密钥。`anthropic` / `gemini` 适配器即使地址指向本机，也不继承 OpenAI 兼容适配器的免密规则。
- **全站结论一致：** 设置页、课程/任务页、`lec models`、`lec doctor` 的就绪判定，以及 `dataflow` 的本机/中转标记，对同一档案使用同一套 `ModelProfile` 口径；`required_api_key()` 和 `create_provider()` 在同样配置下给出相同结论。设置页对“非回环地址且没有密钥变量”的文案也改为“未设置密钥变量”，不再误显示“不需要密钥”。
- **新增测试：** `tests/test_local_llm.py` 增加 23 条安全边界用例（共 63 条），覆盖后缀伪装、大小写与 IPv6、`OPENAI_BASE_URL` 本机/外部与官方地址、D-1（包括带真实密钥的环境变量分支和显式官方地址的反例）、五种界面/命令结论、`allow_empty_key` 显式放行，以及 BOM/空白/连续思考块/伪 JSON/JSON 内 `<think>` 字面量和未闭合重试上限。
- **最终全量：**

```
uv run --frozen --offline pytest -m "not office" -q -p no:cacheprovider
809 passed, 9 skipped, 2 deselected
```
