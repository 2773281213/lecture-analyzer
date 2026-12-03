# 第八轮「提问」功能改进方案与执行记录

- 分支：`feat/qa-round8`（基于 `d64b261` = v0.5.0）
- 基准测试：`uv run pytest -m "not office" -q` → `1043 passed, 9 skipped, 2 deselected`；QA 专题 → `111 passed`
- 真实作业副本基线：`pharm_hw.docx`（10 题 / 1 检索 + 4 回答）、`virology_hw.pdf`（100 题全选择 / 5 检索 + 10 回答）

## 一、拍板结论（统筹方定案）
1. **一键重答入口**：按钮只放在**最新一轮**多题作业汇总区；服务端从整段对话当前未解决集合（`current_homework_items`）取题，**失败 `error` 优先、其次未找到 `none`**，自动扣除后续重答已解决题，单次上限 30 题；文案明确分批可继续。
2. **`pipeline/review_types.py`**：**一行不改**，只复用已公开的 `resolve_target_types`、`TYPE_FORMAT_GUIDES`，按 `TargetType` 读取 `.rules`。
3. **`experiments/qa_trial.py`**：随本轮提交，默认零费用 `--dry-run`（需显式 `--real` 才调模型），默认合成课程数据，不进入打包与 `pytest`。
4. **空白「其他」题型清理**：复用 `exam_plans.strip_phantom_other_types` 在 `qa.py` 侧过滤；`exam_plans.py`、`llm/harness/*` 一行不改。
5. **真实模型验收**：实施并全量回归通过后，对 `dbcopy3\lecture.db` 二次拷贝只读加载 `config.toml`（严禁读取或泄露 `.env`/密钥，不写原书库）跑 4 组用例 + $2.50 / 400k in / 60k out 熔断，保存产物到系统临时目录并修正暴露的问题。

## 二、改进清单
- **Batch 1（后端核心一致性 + 边界修复）**
  - [x] R8-1 题型与考试方案对齐（`qa_questions.py`、`qa.py` 复用 `review_types` 与 `strip_phantom_other_types`）
  - [x] R8-2 Harness 单讲工作区收紧、预览接口曝光并发/Harness 标记、100 题持久摘要扩容
  - [x] R8-3 部分批次失败原因写入 `result["note"]`、`"1-3 请重答"` 与无节多附件 `_followup_note` 文案修复、无附件追问支持 `question_range`
  - [x] R8-5 `qa_attachments._DocxNumberTracker` 极端 `lvlText` 清理
- **Batch 2（Web 交互与大题量可读性）**
  - [x] R8-2 前端 `app.js` 预览清楚区分 Harness 订阅额度+并发上限 vs API 未填单价
  - [x] R8-3 Web 最新轮重答当前未解决集（扣除已解决、`error` 优先）+ 卡片渲染 `r.note`
  - [x] R8-4 客观题 ≥3 题速查条锚点跳转 + 讲次复选框 `<template>` 按需挂载瘦身 DOM
- **Batch 3（低成本验质脚本 + 文档 + 全量回归）**
  - [x] R8-6 `experiments/qa_trial.py`
  - [x] 同步 `docs/DESIGN.md` 第 21 节
  - [x] 全量 pytest（`1051 passed, 9 skipped, 2 deselected`）+ 探针双份真题复验 + `node --check` + `--dry-run`
- **Batch 4（真实模型端到端验收）**
  - [x] 真实模型实测与统计：用例 1 药理学 10 题（10/10 `course`，`$0.6590`）、用例 2 Q9 详细讲解重答（`$0.1447`）、用例 1 Q8 修复后单测（命中第 7 页「三、解热镇痛抗炎药物分类」，`$0.1352`）、用例 3 病毒学 20 题 `1-10, 27-36`（16 `course` / 1 `inference` / 3 `none`，`$0.4001`）完成；用例 4 心绞痛三种风格因上游 `claude-opus-5-5` 触发 429 冷却（`4h26m42s`，按规则等待 20s 重试 2 次后停止）受阻，未执行。合计真实调用 12 次、`198,988` in / `27,148` out、约 `$1.3390`。
  - [x] 根据真实运行与故障暴露修正 2 项问题并补回归测试：`report_input.py` 捞回「三、解热镇痛抗炎药物分类」孤儿概览页；`qa.py` `_retrieve_batch` 全批检索报错且词法兜底为空时直接抛错/部分报错未命中标 `error` 而非伪装「未找到依据」。

## 三、执行进度日志
- 已完成第 1–3 批实施与全量非 Office 回归（`1051 passed, 9 skipped, 2 deselected`），完成第 4 批真实模型用例 1 / 2 / Q8 补测 / 3（用例 4 因上游 `claude-opus-5-5` 429 冷却受阻，已如实停测，总计 4 组中完成 3 组及 Q8 补测，未改动 `review_types.py`、`exam_plans.py`、`llm/harness/*`，未 commit / push）。

## 四、真实模型验收后的修复与补测（2026-12-03）
- **Q29/Q30 漏判（用例 3 暴露）**：病毒学 Q28/Q29/Q30 共用知识点 K7、K18，Q28 引用了含「隐蔽期/潜伏期」定义的课件页，Q29/Q30 却因按题选页没有选中该页而被判「课程中没有找到依据」。`report_input.build_multi_evidence` 增加同批同知识点已选中页的跨题共享（`MIN_PEER_RARE_HITS = 4`，需对本题命中足够多的稀有领域 2-gram 才共享）与题干正文强相关页兜底；新增回归测试 `test_r8_q28_q29_q30_shared_kp_and_body_strong_slide_rescue`，保留 300 页课件防误召测试。真实模型重跑 `27-30`：4/4 有依据，Q29 选 C（潜伏期）、Q30 选 B，均引用该页课件，花费约 $0.24。
- **选择题答案题头重复**：模型正文以「**答案：X**」开头时，合并结果、导出和网页不再重复加一行答案题头；新增回归测试 `test_r8_choice_answer_header_deduplicated_in_merge_export_and_web`。
- **用例 4 补测（统筹方执行 `experiments/qa_trial.py --real --cases case4`）**：心绞痛单题三种风格各 1 次检索 + 1 次回答，引用全部有效；导出文本长度：简练约 2.0 KB、默认约 3.0 KB、详细约 7.5 KB，结构随风格明显变化。花费约 $0.67。
- **真实模型验收累计**：约 $2.25（上限 $2.50），全部在书库副本上运行，未写入用户书库。
