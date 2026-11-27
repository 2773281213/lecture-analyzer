# lecture-analyzer 产品体验与多维度改进方案（第三轮）

> 评估基准：`master` 分支，版本 `0.3.5`，提交 `50aa0f8`  
> 评估日期：2026-11-26  
> 定位说明：仓库已完成两轮偏底层可靠性与安全性的代码评审（完整记录保留于 [IMPROVEMENT_PLAN.md](./IMPROVEMENT_PLAN.md)，基线测试由 471 增至 514）。本轮在完整通读 `README.md`、`docs/DESIGN.md`、`docs/m0-findings.md` ~ `docs/m4-findings.md`、`docs/releases/v0.1.1.md` ~ `v0.3.5.md` 及全量源码的基础上，严格贴合作者的原始产品意图，**以产品定位（A）、功能设计（B）、交互与体验（C）为主体，以尚未闭环的代码/架构（D）与工程化/交付（E）为补充**，给出可落地的分阶段路线图。

---

## 一、项目现状与本地验证基线

### 1.1 作者设计意图与不可违背的产品边界

结合 `docs/DESIGN.md`、`docs/m0~m4-findings.md` 与 `v0.1.1`–`v0.3.5` 发布记录，本项目有几条极其清晰且经实测打磨出的产品原则，后续一切改进必须**顺应而非违背**：

1. **个人本地工具、Windows 优先**：双击 `setup.exe` 免管理员安装，所有录音、转写、课件和笔记留在本地书库文件夹，无多用户与云端 SaaS；界面采用零前端构建的 FastAPI + Jinja2 + 原生 JS/CSS 四栏工作台（`v0.3.0`）。
2. **「先定考试方案，再分析知识点」**：`v0.2.0` 确立的核心工作流——先弄清考核方式、题型分值与老师答题方向并由用户确认，再驱动单讲笔记、总复习、打分、考前报告和问答。
3. **「克制的结论导向」与「只展开 ★★★ 必考内容」**：`v0.1.1` 与 `m4-findings.md:121-125` 明确约定，考前报告直接给出判断后的知识点要点，不堆砌分数、理由、名次和原话；各页默认展开 ★★★ 必考项，其余折叠保持信息密度清爽。
4. **「外语授课原文理解，分析结果全中文」**：`m4-findings.md:126-130` 明确约定，笔记、知识点、总复习、报告与问答一律全中文且不在括号里附外语原词（通用缩写除外），外语原词只作后台别名用于匹配外语考题；老师原话先显示中文意思，原文收起可核对。
5. **可中断、断点续跑与独立子进程隔离**：所有耗时任务独立子进程执行，关闭书架自动暂停，重启一键继续，已完成的步骤与切片绝不重做（`v0.2.1`、`v0.3.4`）。

### 1.2 本地安装、测试与运行验证记录

| 检查项 | 执行命令 / 环境 | 实测结果 | 说明 |
| --- | --- | --- | --- |
| 环境探查 | Windows + `uv 0.10.9` + `uv` 托管 `CPython 3.12.13` | 满足基础运行要求 | 本机未装系统 `ffmpeg`（程序使用随附 `imageio-ffmpeg`）；未安装 ~3GB `--extra asr`（CUDA PyTorch）。 |
| 依赖同步 | `uv sync --frozen`（失败）→ `uv sync --frozen --offline`（成功） | 成功构建并安装 69 个基础包 | 直连 PyPI 遇 TLS 重置（`os error 10054`）；利用本机 uv 缓存离线安装完成。 |
| 单元测试 | `uv run pytest -m "not office" -q -p no:cacheprovider` | **514 passed, 9 skipped, 2 deselected**（167.02s） | 9 skipped 为需 `numpy`/`torch`/`modelscope` 的本地 ASR 用例；2 deselected 为需本机 Microsoft Office COM 的用例。 |
| CLI 验证 | `uv run lec --help`；`uv run lec models --config config.example.toml` | 正常输出命令列表与模型表 | **实测发现**：`gemini` 档案为 `openai_compat` 且 `base_url` 为空，表格却显示接口地址为「官方」（见 C-1 / D-1）。 |
| Web 冒烟 | `TestClient(create_app(cfg), base_url="http://127.0.0.1")` 请求 `/`、`/settings`、`/jobs`、`/courses/new` | 全部返回 **HTTP 200**，非本机 Host 返回 400（`TrustedHostMiddleware` 生效） | 无头环境未启动桌面 GUI 窗口 `lec desktop`。 |
| Lint / Typecheck | 检查 `pyproject.toml` 与根目录配置 | **未配置，无法运行** | 仓库缺少 `ruff` / `pyright` / `mypy` 配置（见 E-2）。 |

### 1.3 前两轮遗留项（`docs/IMPROVEMENT_PLAN.md` §5.3）本轮重评估

前两轮已闭环的 50+ 项代码/安全缺陷本文不再重复列出；对 §5.3 遗留项结合当前代码与产品优先级重新定级如下：

| 原编号 | 遗留项 | 当前代码核实 | 本轮结论与理由 |
| --- | --- | --- | --- |
| **P3-4（剩余）** | KaTeX 与 Google Fonts 外部 CDN 本地化 | `base.html:30-32` 外链 Google Fonts；5 个模板（`lecture.html:15-18`、`review.html:6-9`、`report.html:7-10`、`qa.html:25-28`、`material.html:4-7`）外链 `cdn.jsdelivr.net` 无 SRI | **升级为 P1，分两步落地**：作为本地桌面软件，国内网络访问 Google Fonts 经常超时拖慢每页加载，校园断网时公式全失效。第 1 批先移除强制 Google Fonts 外链并抽统一公式宏；第 2 批随联网环境打包内置 KaTeX 静态文件（约 1.5MB，MIT 许可）。 |
| **P3-1** | SQLite 二级索引（另新发现 `kp_reference(target_lecture_id, kp_id)` 缺索引） | `library_schema.py:15`（仍为 v5），`signal`/`llm_call`/`kp_signal`/`kp_reference`/`lecture_page`/`report`/`job` 缺索引 | **纳入第 2 批**，与 FTS5 全文检索、个人批注/自测表合并进一次 `SCHEMA_VERSION = 6` 迁移，避免空涨迁移版本号。 |
| **P3-2** | 大模块拆分与 `_now()` 等公共工具去重 | `app.js` (800 行)、`library.py` (601 行)、`review.py` (553 行)、`cli.py` (547 行)、`views.py` (493 行)；`_now()` 重复 5+ 处；新发现 `_examples_by_kp` 与 `type_line`/`type_brief` 重复 | **继续放第 3 批专项重构**，不与本轮产品体验升级混改，控制回归风险。 |
| **P3-6** | `packaging/upload_release_asset.py`（硬编码 `v0.1.0` 与作者本机路径） | `packaging/upload_release_asset.py:12-15` 仍在仓库 | **待作者拍板**是否直接删除（已被 `.github/workflows/release.yml` 替代）。 |

---

## 二、多维度评估（产品与体验为主体，代码与工程化为补充）

> 优先级：**P0**（严重阻断/安全/数据错位）；**P1**（高价值核心体验痛点或显著逻辑/性能缺陷）；**P2**（中低优优化/演进项）。  
> 工作量：**S**（≤ 0.5 天）；**M**（1–3 天）；**L**（≥ 4 天）。

---

### A. 产品定位与用户价值（主体）

#### A.1 目标用户、核心场景与真实差异化

- **核心目标用户**：**以应试/高密度专业课复习为核心诉求的高校本科生、研究生（尤其医学、药学、生命科学、理工及外语/全英/双语授课专业）**；次级用户为听系统系列课程的自学者。
- **核心使用场景**：学期中持续录课/导入课件 → 课后在本地整理出可回听原声、串联前几讲的课程笔记 → 考前导入往年真题/模拟题/复习提纲 → 生成按考法与题型组织的复习讲义与考前考点预测 → 复习中针对不懂的题和概念随时拖图追问。
- **与同类工具的壁垒级差异化**（对比通义听悟、飞书妙记、Otter.ai、NotebookLM）：
  1. **「考法先行」而非「通用纪要」**：市面上录音转写工具止步于单节课摘要，本项目把「考试方案」变成一等公民，贯穿笔记、总复习、打分与按题型分组报告。
  2. **跨讲课程记忆（L2）+ 原话硬溯源**：十几讲课融为一本带章节与跨讲回顾的书，每条考点信号经三级校验直达毫秒级原声或课件原页，从机制上抑制 LLM 幻觉。
  3. **外语授课 + 现场翻译 + 全中文无括注产出**：直击留学生与中外合办课程痛点，同时保留后台外语别名精确命中外语真题。
  4. **纯本地隐私 + 适配中转站与多模型路由**：流式防 Cloudflare 524、内容审核自动二分切片+换型号+本地补转、拒答自动回退，都是在真实长课里打磨出来的稀缺工程力。

#### A.2 核心价值链路缺口分析（输入 → 处理 → 输出 → 复用/复习）

| 编号 | 问题与现象 / 证据 | 影响 | 改进建议 | 优先级 | 工作量 |
| --- | --- | --- | --- | --- | --- |
| **A-1** | **「查找与回溯」链路缺失：一门课上完十几讲后无法按关键词搜索任何内容**<br>证据：全站仅有书架首页按课程名过滤的 `#course-filter`（`web/templates/shelves.html:9`、`web/static/app.js:535-544`）；课程页（`course.html`）、讲阅读页数千句转写（`lecture.html:347-357`）、总复习页（`review.html`）、资料页（`material.html`）与问答历史（`qa.html`）均无任何搜索入口；`library_schema.py` 无 FTS5 索引。 | 备考复习最频繁的动作是“搜索某个药物/通路/定理老师在哪几讲提到过、原话怎么说、真题怎么考”。当前只能靠记忆翻每讲再 `Ctrl+F`，把精心沉淀的结构化课程书库的检索价值浪费了一大半。 | 第 1 批先在讲阅读页右栏补**转写实时关键字过滤**（零成本立见效）；第 2 批在 Schema v6 引入 SQLite FTS5，提供课程内/全书架统一搜索（按转写、笔记、课件页、真题、总复习分类直达并定位时间戳）。 | **P1** | **S（页内）+ M（全局）** |
| **A-2** | **「学完即考」最后一公里断层：已有题库和考点，却只能静态阅读 + 勾选已复习**<br>证据：`materials.py:56-73` 与 `material.html:41-50` 已结构化提取出每道真题/模拟题的题干、`answer_md`、分值与对应知识点；`review.html` 已按星级聚合要点；但整个学习转化闭环只有 `kp_review` 布尔勾选（`_review_toggle.html`），没有自测/隐藏答案刷题/错题标记/记忆卡片输出。 | 学生在考前 3 天真正需要的是“遮住要点/答案自我回忆、把没答出来的标为薄弱项重点复盘”，而不是一遍遍被动通读长网页。数据底座已做到 90 分，学习闭环差最后 10 分。 | 不造重型背诵引擎，采用高性价比方案：① 利用已有 `material_item` 和 `review_chapter` 增加「自测模式」（默认隐藏要点/答案、点击翻看、标记掌握/薄弱）；② 在总复习与考前报告页提供一键**导出 Anki 卡片（TSV/CSV）**，无缝衔接成熟背诵生态。 | **P1** | **M** |
| **A-3** | **「人机协同纠错与个人批注」缺位：除考试方案外全部产物只读，且真实使用已暴露“章节偏碎”痛点**<br>证据：作者在 `docs/m4-findings.md:18, 156` 亲记“病毒学第 1 讲一讲建了 9 章，有的章只有 1 个知识点，章节偏碎”；但 `knowledge.py`、`library.py:451-536`、`web/actions.py` 对转写、笔记、L2 知识点树、总复习和拆题均未提供任何人工整理或批注入口。 | 模型偶发把同一知识点拆成两项、分出 1 个知识点的碎片章、或把专业药名转写错时，用户既无法手动合并/改章，也无法在复习卡片旁写自己的记忆口诀（重跑会被直接覆盖）。 | 第 1 批先在 `prompts/integrate.md` 收紧章节归并约束（减少碎片章）；第 2 批引入与 AI 生成正文分离的**个人批注层**（重生成保留），并开放最高杠杆的轻量人工整理：**合并/改名/调整章节**与**课程级 ASR 错词替换**。 | **P1** | **S（提示词）+ M（轻量编辑）** |
| **A-4** | **「导出与跨设备复用」在界面上只做了一半：考前报告能下载打印，但笔记、总复习、转写和题库在界面上无出口**<br>证据：`web/app.py:222-228` 与 `report.html:33-34` 仅有考前报告的打印 PDF 和下载 Markdown；`lecture.html` 与 `review.html` 均无下载或打印按钮；`_nav.html:24` 只放了一个面向开发者的「导出 book.json」原始链接；`pipeline/review.py:548-552` 导出的 `总复习.md` 只列例题标题却丢掉了题干和解答正文；`books.py:151-170` 也不导出问答历史。 | 很多学生习惯在电脑上处理课程，把 PDF/Markdown 传到 iPad（GoodNotes/Notability/Obsidian）上划重点背诵。当前必须在 `data/books/` 目录手工翻找文件，且 `总复习.md` 缺例题内容、打印讲义还会把管理表单印出来。 | 第 1 批在 Web 端补齐单讲「下载笔记.md / 导出转写.srt」、总复习「打印 PDF / 下载总复习.md」，补全 `总复习.md` 例题正文与打印样式；第 2 批提供整门课一键打包导出（含 Obsidian 友好选项与问答导出）。 | **P1** | **S** |
| **A-5** | **「输入源与资产长期维护」缺口：不支持现成字幕/讲稿入讲，且原始录音挪位置后无法修复**<br>证据：`library.py:261-274` 与 `web/manage_lectures.py:42` 强要求音视频文件，无法导入高校录播平台导出的 `.srt`/`.vtt`/`.txt`；`library.py:292-301` 与 `lecture.html:240-246` 只能追加节，原文件移动/换盘符后 `/media/{id}/{part}` 直接 404（`web/app.py:249-251`），界面既不能重绑路径也不能删除误加的节。 | 有字幕的网课被迫重复花钱/耗时转写；一学期整理磁盘文件夹后整门课原声溯源全部失效，极大损害长期书库的可靠性。 | 第 2 批补齐单节路径重绑/删除重排与课程级「批量替换路径前缀」、导入 `.srt/.vtt/.txt` 免转写入讲，以及课程自定义专业术语热词表。 | **P1** | **M** |

---

### B. 功能设计（主体）

#### B.1 现有功能清单与成熟度评估

| 功能域 | 成熟度 | 主要页面 / 命令入口 | 现状与产品级短板 |
| --- | --- | --- | --- |
| 首次开箱与模型配置 | ★★☆☆☆ | `setup.html`、`/settings?welcome=1`、`lec models` | **最薄弱一环**：引导顺序倒置、默认强绑双模型、无单模型快速配置、Web 缺远端型号查询、默认 `gemini` 空地址有密钥误发陷阱。 |
| 课程与讲次管理 | ★★★★☆ | `shelves.html`、`course.html`、`lec course/lecture` | 多节合一、标签、跨课移讲成熟；缺原始路径重绑、单节删改、字幕入讲、CLI 标签命令。 |
| 音视频与转写 | ★★★★☆ | `asr/*`、`media.py`、`settings.html#asr` | 大模型切片/拦截二分/换型号/本地补转极强；但本地 ASR 无实时进度、`qwen3` 旧显卡不兼容、缺自定义热词。 |
| 课程资料与课件匹配 | ★★★★☆ | `course.html#materials`、`material.html`、`lec material` | 自然排序、压缩包编码识别、去重勾选、手动指定页扎实；但漏页静默写「未识别」、多图文件夹二次导入跳过新图、无单页重识别。 |
| 考试方案关卡 | ★★★★☆ | `_exam_plan.html`、`lec plan` | 表格修改保留出处、改方案自动重跑体验好；但关键词仅中文（外语课漏抓）、部分分值致占比虚高、忽略已导入通知。 |
| 讲的阅读页与笔记 | ★★★★☆ | `lecture.html`、`reader.js` | 时间轴+考点信号+跟随转写+多节无缝条亮点极突出；但缺快捷键、单节无倍速条、无转写内搜索、无导出/打印、桌面全屏受 WebView2 限制。 |
| 课程记忆（L2） | ★★★☆☆ | `course.html#knowledge`、`pipeline/integrate.py` | 确定性重放设计优秀；但章节偏碎、无人工合并/改章、中途失败状态不一致。 |
| 总复习讲义 | ★★★☆☆ | `review.html`、`lec review` | 增量指纹+规则定星克制实用；但勾选复习整页刷新打断心流、无打印/下载按钮、`总复习.md` 缺例题正文、重建后别名勾选卡死。 |
| 考前报告 | ★★★☆☆ | `report.html`、`course.html#analysis`、`lec report` | 结论导向体验极佳；但启用考试方案后题型分组被方案表顺序覆盖失真、多模型串行慢、无事前费用预估。 |
| 问答（含附件） | ★★★★☆ | `qa.html`、`qa_attachments.py` | 整页拖放/`Ctrl+V` 贴图+编号直达原声/课件体验出色；但无 `Ctrl+Enter`、空失败对话删不掉、正则误删 `[H1]`/`[M1]` 术语、纯图漏检检索模型视觉能力。 |
| 后台任务与费用统计 | ★★★☆☆ | `jobs.html`、`job.html`、`settings.html#costs`、`lec cost` | 双队列+暂停/继续/断点续跑很强；但任务页无耗时与日志查看、课程页缺单课费用统计、缺任务级费用预估与预算熔断。 |

#### B.2 值得做的高价值功能清单

| 编号 | 功能设计 | 现状依据（页面 / 命令 / 代码） | 预期收益 | 优先级 | 工作量 |
| --- | --- | --- | --- | --- | --- |
| **B-1** | **设置页「单模型快速模式」+ 页内「获取可用型号」** | `config.example.toml:22-31` 默认步骤拆在 `claude` + `gemini` 两个档案；`cli.py:44, 101-114` 已有 `lec models --remote`，但 `web/settings_page.py` 与 `settings.html:77-84` 没有入口。 | 只有一家 API（如仅 Gemini 或仅 Claude/GPT）的新用户可在界面 1 分钟完成配置，不再需要记型号名、开终端查模型或手改 10 行 `[steps]`。 | **P1** | **S** |
| **B-2** | **阅读页转写页内搜索 + 播放器快捷键 + 全场景统一倍速条** | `lecture.html:304-316, 347-357`、`reader.js:157` 仅多节讲显示自定义倍速条，无任何播放快捷键，无转写搜索框。 | 高频听课核对原话效率翻倍，单节与多节讲播放手感一致。 | **P1** | **S** |
| **B-3** | **全产物 Web 下载（笔记.md / 转写.srt / 总复习.md）与打印净化** | `web/app.py:222-228` 仅报告可下载；`lecture.html`、`review.html` 缺下载/打印入口；`style.css:1010-1023` 未屏蔽管理/删除区块；`pipeline/review.py:548-552` 漏例题正文。 | 打通电脑分析 → iPad/打印/Obsidian 阅读复用闭环，且与现有导出逻辑高度复用。 | **P1** | **S** |
| **B-4** | **课程级费用面板 + 重型任务前预估提示 + 可选费用熔断** | `settings.html:179-196` 只有全库总账，`course.html` 与 `course_view`（`web/views.py:125-152`）未展示本课开销；`cli.py:529-543` `lec cost` 无总计行；`config.py:45-90` 无预算上限。 | 让自费 API 的学生心里有底，避免误导数百页扫描书或反复重跑导致意外高额账单。 | **P1** | **S（课程账单/合计）+ M（预估/熔断）** |
| **B-5** | **全库/课程内 FTS5 全文检索（`Ctrl+K`）** | 全站无跨讲/跨资料搜索（`library_schema.py` 无 FTS5，`web/app.py` 无 `/search`）。 | 彻底释放本地结构化课程书库的长期检索价值。 | **P1** | **M** |
| **B-6** | **轻量自测刷题（利用已有题库）与 Anki 卡片导出** | `materials.py:56-73` 已有完整题目+答案+KP 映射，`review.py` 已有按星级要点，但 `material.html` 与 `review.html` 只能静态读。 | 零额外 LLM 成本即可把「看资料」升级为「主动回忆+错题复盘」。 | **P1** | **M** |
| **B-7** | **L2 知识点轻量整理（合并/改名/调章）与个人批注层** | `m4-findings.md:18, 156` 明确指出章节偏碎；`knowledge.py` 与 `web/actions.py` 无编辑入口。 | 解决 AI 归类偶发碎章/重复 KP 的顽疾，且重跑不丢个人口诀批注。 | **P1** | **M** |
| **B-8** | **原始媒体路径重绑 / 批量替换前缀 & 字幕（SRT/VTT）入讲 & 自定义热词** | `library.py:261-301`、`lecture.html:240-246`、`pipeline/slides.py:202-215`。 | 解决录课文件迁移 404 痛点，覆盖网课自带字幕与无课件课专业术语场景。 | **P1–P2** | **M** |
| **B-9** | **CLI 与 Web 高频能力对齐** | `cli.py` 缺讲标签管理（却有 `lec report --tag`）、`lec report list/remove`、`lec qa`、`lec jobs`、`lec lecture add` 不能省略 `--seq` 自动分配。 | 兼顾 CLI 重度用户与自动化脚本体验。 | **P2** | **M** |

#### B.3 明确“不值得做”的功能（避免过度设计、坚守定位）

1. **不做云端同步、多用户账号或团队共享**：违背「个人本地隐私使用」定位（`README.md:188`、`DESIGN.md:170`），且课堂录音与课件具有明确版权与隐私边界。
2. **不做课中实时录音流式转写/实时笔记**：教室网络不稳、实时断句缺上下文且未对齐课件，课后批处理+课件融合才是准确度最优解；实时会议赛道已有大量免费通用工具，硬碰无优势。
3. **不做内置重型所见即所得（WYSIWYG）笔记编辑器或双链图谱可视化**：开发与维护成本极高，且无法替代 Obsidian/Notion；做好「只读 AI 正文 + 轻量个人批注 + 标准 Markdown/Obsidian 导出」性价比最高。
4. **不做自研复杂间隔重复算法（SM-2/FSRS）**：重度记忆用户已有 Anki，提供一键导出带星级/章节标签的 Anki 卡片即可，不必在书架内再造一个 Anki。
5. **不做说话人分离（Speaker Diarization）**：高校课程以单主讲为主，外语现场翻译已靠语种标记稳定区分老师与译员；引入分离模型只会显著膨胀显存与安装包体积。
6. **不违背作者原则在考前报告里加回“打分明细/模型理由/原话堆积”**：`m4-findings.md:121-125` 已由用户明确否决 M3 的“过程堆砌式报告”，应坚持“报告直给考点结论，点链接去总复习核对出处”。

---

### C. 交互与体验（UX/UI）（主体）

| 编号 | 问题与现象 / 证据（页面 / 模板 / 代码） | 影响 | 改进建议 | 优先级 | 工作量 |
| --- | --- | --- | --- | --- | --- |
| **C-1** | **首次打开设置页（`/settings?welcome=1`）视觉顺序倒置，模型配置繁琐且存在「留空直连官方」误导陷阱**<br>证据：① `web/templates/settings.html:27-57` 把占满一整屏的「外观（6 张主题预览卡片）」放在了 `{% if welcome %}` 欢迎引导与 `#models` **前面**；② 每个模型卡片拆为 3 个独立 `<form>`（`settings.html:77-103`），配置一个模型要分别提交两次、刷新两次；③ `settings.html:82` 提示「留空直连官方接口」，但 `config.example.toml:115-120` 中 `gemini` 默认 `adapter = "openai_compat"` 且无 `base_url`，留空实际会发往 OpenAI；④ `config.example.toml:93` 硬编码了 `claude-opus-5-5`（`m0-findings.md:15` 连作者中转站都曾拒该型号），却把 `gemini` 留空，新用户不知去哪找可用型号。 | 首次使用最关键的 3 分钟体验卡顿：第一屏看不到配置指引；配置繁琐；按提示操作反而触发 401 且误发密钥。 | ① `?welcome=1` 时将欢迎引导与「模型和密钥」置顶（外观移至下方或折叠）；② 提供「单模型快速配置」一键套用全部步骤 + 每张卡片增加「获取可用型号」按钮；③ 卡片准确提示中转站是否必填 `/v1`，阻止非 OpenAI 的 `openai_compat` 留空发送；④ 支持在同一张表单内可选一并保存型号/地址/密钥（留空密码框不改旧密钥）。 | **P0** | **S** |
| **C-2** | **「测试连接」同步阻塞整页，网络异常或代理不可达时最坏卡死 ~41 分钟**<br>证据：`src/lecture_analyzer/llm/probe.py:16-29` 直接沿用档案默认 `timeout_s=600`、`stream_idle_s=300` 与 `retry_transient`（3 次重试 5+20+60s）；`web/settings_page.py:150-159` 在请求里同步等待 `run_in_threadpool(ping, profile)` 后再 303 重定向。 | 用户填错接口地址点「测试连接」后页面长时间无响应、无法中断，连续多点还会占满 Uvicorn 线程池拖垮整个书架。 | `ping()` 与 `list_remote_models()` 强制使用短超时（如 `20s`）并跳过长退避重试；前端改 `fetch` 异步测试，原地展示绿色/红色结果与耗时，不刷新整页也不丢失未保存输入。 | **P1** | **S** |
| **C-3** | **总复习与课程页勾选「已复习」触发整页刷新跳转，严重打断复习心流**<br>证据：`web/templates/_review_toggle.html:2-12` + `web/actions.py:66-77` 每次点击复选按钮都走普通 POST → 303 重定向回 `#k-{key}`。 | 长总复习页上每复习完一个知识点勾一下，页面就闪白重载一次，连带把当前展开的例题、非必考折叠区全部折回去，滚动条也会抖动。 | `actions.py` 对 AJAX 请求（`Accept: application/json`）返回最新状态与课程/重点复习进度；`app.js` 拦截 `.review-toggle` 实现无刷新即时勾选与顶部/侧栏进度条联动更新（无 JS 时无缝降级原表单）。 | **P1** | **S** |
| **C-4** | **讲阅读页（`lecture.html`）高频听读操作不顺手：无播放快捷键、单节无统一倍速条、转写无页内过滤**<br>证据：① `web/static/reader.js:157` 仅 `parts.length > 1` 启用自定义控制条，单节讲只能去浏览器原生控件的三点菜单里调倍速；② `reader.js` 全程无键盘监听（无法空格暂停、`←`/`→` 微调 5 秒）；③ `lecture.html:347-357` 展示整堂课 1000+ 句转写，无页内搜索框；④ `m4-findings.md:102` 指出桌面窗口内 pywebview 6.2.1 全屏仅铺满窗口，缺少清晰提示或窗口全屏联动。 | 看笔记回听录音是用户停留时间最长的核心页面，缺少快捷键与转写过滤让反复听辨老师原话的操作成本居高不下。 | 在 `reader.js` 增加焦点安全的快捷键（`Space` 播放/暂停、`←`/`→` ±5s、`[`/`]` 调速）；对单节讲同样提供轻量倍速快捷切换或统一控制条；右栏转写顶部加实时过滤框（支持一键清空与命中计数）。 | **P1** | **S** |
| **C-5** | **长任务等待的“黑盒感”与失败排障不便**<br>证据：① 本地转写 `asr/funasr_backend.py`、`asr/qwen3_backend.py` 全程未调 `notify()`，转写 15–30 分钟内任务页与底栏一直停在「开始转写…」；② `web/templates/job.html:14-48` 仅有一行文字进度，不显示**已耗时**，任务失败时只把 `job-N.log` 最后几行拼在 `error` 里（`job_runner.py:99-105`），无法查看完整错误上下文；③ `web/templates/jobs.html:36-70` 列出全部历史任务无状态筛选/折叠，任务多后列表过长。 | 本地转写或大课件识别中途，用户常分不清“在正常跑”还是“卡死了”；报错时难以判断是网络问题、型号问题还是文件损坏。 | 为 Qwen3 按批次、FunASR 按阶段补 `notify()` 进度；任务页增加实时「已耗时」计时与失败任务的只读日志折叠查看区；任务页增加状态快速筛选（进行中 / 已暂停 / 失败 / 已完成）。 | **P1** | **S** |
| **C-6** | **问答页（`qa.html`）发送、等待与对话管理小痛点**<br>证据：① `qa.html:125` 提问框不支持 `Ctrl+Enter` 发送；② `qa.html:156` 仅 `{% if thread and turns %}` 显示「删除这段对话」，若新对话首问失败且用户不想重试，这段残缺失败记录无法删除；③ 提交提问后需等待 30–60 秒整页刷新才看到回答，没有流式渐进展示。 | 日常高频追问不够顺手，失败对话残留影响侧栏整洁。 | 第 1 批立即补齐 `Ctrl+Enter` 发送与对含 `failed` 任务的空对话开放删除按钮；第 2/3 批考虑为问答引入 SSE 进度/流式输出。 | **P1** | **S（第 1 批）+ M（流式）** |
| **C-7** | **离线/国内网络下外部 CDN 阻塞首屏与公式渲染失效（继承并升级原 P3-4）**<br>证据：`web/templates/base.html:30-32` 每页加载 `fonts.googleapis.com`（国内直连常挂起数秒）；5 个模板外链 `cdn.jsdelivr.net/npm/katex@0.16.11` 且无 SRI。 | 桌面程序明明运行在 `127.0.0.1`，却在断网/校园内网下出现字体加载卡顿和公式全部退化为 `$...$` 源码的割裂感。 | 第 1 批立即移除无条件外链 Google Fonts（依赖本机高质量中韩英字体栈），并将 5 处 KaTeX 声明抽为共享宏；第 2 批将 KaTeX 静态文件内置到 `web/static/vendor/katex/`，实现 100% 离线公式渲染。 | **P1** | **S** |
| **C-8** | **打印样式污染、分屏窄窗适配与可访问性（a11y）短板**<br>证据：① `style.css:1010-1023` `@media print` 仅适配了 `report.html`，打印 `lecture.html` 时会把 `#organize`、`#manage`（含删除讲表单）、`#processing` 一并印出；② `style.css:995-1009` 媒体查询止步于 `960px`，半屏对照教材阅读（如 760px 宽）时三栏挤压严重；③ `lecture.html:351` 转写句用 `<p data-t>` 无 `tabindex`/键盘支持，`app.js:92, 97` 仍用原生阻塞 `alert/confirm`，`base.html` 缺 skip link。 | 打印单讲笔记/总复习纸面杂乱；半屏分屏学习体验差；键盘导航不完整。 | 第 1 批先为非内容管理区与勾选按钮补齐 `.no-print`；第 2 批补 `< 860px` 分屏折叠右栏样式与键盘可访问性（转写行聚焦、`<dialog>` 替代 `confirm`）。 | **P2** | **S（打印）+ M（窄屏/a11y）** |

---

### D. 代码与架构（补充：仅列前两轮未覆盖的新发现与遗留核查）

> 注：本节所有条目均已对照 `docs/IMPROVEMENT_PLAN.md` 与当前最新提交 `50aa0f8` 逐行核验，**零重复前两轮已修项**。

| 编号 | 类别 | 位置（文件 + 行号） | 现象 / 证据与影响 | 改进建议 | 优先级 | 工作量 |
| --- | --- | --- | --- | --- | --- | --- |
| **D-1** | 安全 / 密钥误发 | `config.example.toml:115-120`、`llm/base.py:112-118`、`llm/openai_compat.py:63`、`cli.py:59`、`web/templates/settings.html:82` | `[models.gemini]` 默认 `adapter = "openai_compat"` 且无 `base_url`，设置页却提示「留空直连官方接口」。留空时 `openai.OpenAI(api_key=GEMINI_API_KEY, base_url=None)` 会把用户的 Google 密钥直接发往 `https://api.openai.com/v1`，必报 401 且泄露密钥。 | 非 OpenAI 档案走 `openai_compat` 且 `base_url` 为空时直接拒绝发请求并抛明确 `LLMError`；界面与 `lec models` 准确标示「需填中转地址」。 | **P0** | **S** |
| **D-2** | 数据一致性 / 状态机 | `pipeline/run.py:90-118`、`pipeline/organize.py:122`、`library.py:300` | `LectureRunner._executed` 仅存内存，上游重跑完成写 `done` 后不清除下游（`STEP_DEPS` 传递闭包）旧 `done` 状态；`move_lecture`（`rerun_from="transcribe"`）未重置 `extract`/`validate`；`add_part` 仅重置 `media`。若在 `extract` 前遇 `AwaitingExamPlan` 关卡或暂停，恢复续跑（`force=[]`）时 `_executed` 为空，`_needs("extract")` 返回 `False`，直接跳过整理笔记把**旧笔记/旧课笔记**整合上架！ | 新增 `downstream_steps(step)`；上游步骤变化落盘 `done`、`move_lecture`、`add_part` 均级联重置下游步骤，彻底消除“新转写配旧笔记”。 | **P0** | **S** |
| **D-3** | 数据一致性 / L2 | `pipeline/integrate.py:84-111` | `integrate_through` 先在 line 91 `memory.reset(course.id)` 清空整门课 L2，但仅在遍历到 `seq > target.seq` 时才 `mark_stale`（line 96-99）。若前面某讲调模型失败抛异常（line 107），后续已整合讲的 L2 数据已被清空，状态却仍显示 `done`（「已上架」），总复习/报告/问答静默丢课。 | 在 `memory.reset` 后、任何模型调用前，先把所有 `seq > target.seq` 及待重跑讲标为 `stale`。 | **P0** | **S** |
| **D-4** | 安全 / 解压注入与炸弹 | `archive.py:169-180, 294, 306-345` | ① `extract_with_tool` 先完整解压落盘后才调用 `_check_extracted`，`.7z`/`.rar` 炸弹可在检查前撑爆磁盘；② line 314/316 传 `str(archive)` 前无 `--`（7-Zip 将 `-`/`@` 开头参数作选项/listfile 解析）；③ 2 层嵌套压缩包各自独立算 `MAX_TOTAL_BYTES` 线性突破上限。 | `extract_with_tool` 统一传 `archive.resolve()` + `--` + `-p`（防注入）；7-Zip 解压前用 `7z l -slt` 预检文件数与总字节；多层嵌套共享跨层总预算。 | **P0** | **S** |
| **D-5** | 数据安全 / 目录碰撞 | `books.py:42-51`、`pipeline/organize.py:210` | SQLite 仅对原 `course.name` 约束 `UNIQUE`，导出目录却按 `safe_name(course.name)` 命名。如 `AI/ML` 与 `AI_ML` 映射到同一目录互相覆盖，删除其一时 `shutil.rmtree` 误删另一门课导出书。 | 在 `Library.add_course` 禁止与现有课程产生相同 `safe_name`（零迁移兼容旧目录）。 | **P0** | **S** |
| **D-6** | 核心业务正确性包 | ① `pipeline/scoring.py:185-188` & `pipeline/report.py:193, 236-264`<br>② `pipeline/qa.py:48, 85, 89, 111-120` & `web/rendering.py:84-97`<br>③ `pipeline/integrate.py:404-432`<br>④ `pipeline/review.py:459-462` & `web/actions.py:66-77`<br>⑤ `exam_plans.py:119` & `pipeline/exam_plan.py:37-40, 251`<br>⑥ `pipeline/qa.py:81, 141-149, 288, 331-338` | ① 考前报告 `plan_types` 强行按方案表顺序重排，抹掉模型首选顺序，把大题考点压进排名靠前的选择题组；<br>② 问答 `clean_citations` 匹配任意 `[A-Za-z]\d+` 且未保护代码段，静默删掉医学/理工正文及补充中的 `[H1]`/`[M1]`/`[T1]`/`[B12]`；`cite_links` 也未跳过 `<code>`；<br>③ `integrate._resolve_signals` 未区分模型显式给 `note_kp=0` 与缺省，仍用 `partial_ratio` 强行错配无关信号；<br>④ KP 重建后旧名落入别名时，取消「已复习」只删新名致状态永久卡死；<br>⑤ 考试方案部分题型有分值时 `share` 分母取题型和而非卷面总分（占比误算 100%），且关键词仅中文（外语课失效）、`ensure_exam_plan` 忽略已导入考试通知；<br>⑥ 问答纯图附件漏检 `qa_retrieve.vision`，且 `Section` 缺 `trim_rank` 使裁剪代码成死代码。 | 全部均为边界清晰、高价值的单点修复，逐项修复并补齐回归单测（详见第 1 批任务 B1-6）。 | **P1** | **M** |
| **D-7** | 严重性能 N+1 | ① `pipeline/report_input.py:58-70, 88-101` & `materials.py:198-212`<br>② `web/exam_plan_page.py:99, 222`<br>③ `books.py:151-221` & `knowledge.py:315-319` | ① `build_evidence`（考前报告和**每次问答**均调用）对每个 KP 全量反序列化整份课件全部页 `doc_page` 正文只为取 `title`（200 KP × 200 页 = 4 万次反序列化）；② 每次打开课程页反序列化全课所有 `LectureNotes` JSON 只为计数 `noted`；③ 导出重复读库与 `course_references` N+1。 | 新增 `MaterialStore.page_titles(refs)` 与 `Library.noted_lecture_count(course_id)`，`LectureCache` 缓存 `note_pages`，`course_references` 改单条 SQL。 | **P1** | **S** |
| **D-8** | 计费、ASR 与媒体边界 | `pipeline/extract.py:138-155`、`pipeline/run.py:211-221`、`pipeline/report.py:169-175`、`llm/base.py:124-125, 356-368`、`asr/models.py:44-48`、`asr/qwen3_backend.py:96`、`media.py:29, 46`、`documents.py:176-215`、`pipeline/page_digest.py:76-85` | ① 除 ASR/资料外其余 7 步均缺 `LLMError` 失败用量记账，多窗口 `extract` 中途失败丢失前序窗口账单，`estimate_cost` 把 `price_cache_read=0.0` 误当假值按原价算；② `required_repos(cfg, "auto")` 返回 `[]`；`qwen3_backend` 硬编码 `bfloat16`（CPU/旧显卡报错）；③ `run_ffmpeg` 无超时且 `extract_audio(max_seconds=0)` 抽全长；④ Office COM 无超时保护且 `finally` 易二次崩溃；⑤ `page_digest._align` 对漏页静默写 `"（未识别）"` 标 `done`。 | 第 1 批修 `extract`/`report` 失败记账、`price_cache_read=0.0`、`required_repos("auto")`、Qwen3 动态 `dtype`、`ffmpeg` 超时与 `max_seconds > 0`；第 2 批收口 COM 超时保护与漏页重试。 | **P1** | **M** |
| **D-9** | 并发、密钥隔离与 LLM 适配器 | `job_runner.py:120-140`、`jobs.py:99-108, 252-299`、`credentials.py:16, 25-43`、`config.py:197-205`、`llm/anthropic_adapter.py:55-57`、`llm/gemini_adapter.py:74-89`、`llm/openai_compat.py:31, 164`、`llm/base.py:217-249` | ① 同开桌面版与 `lec serve` 时主执行器退出后次实例永不接管 `runner.lock`，后续任务永久卡 `queued`；② `load_env_file` 污染进程 `os.environ` 导致 `.env` 密钥透传给 `ffmpeg`/`7z`/`UnRAR` 子进程；凭据全局共享无书库隔离；非法 `api_key_env` 致 `/settings` 500；③ Anthropic/Gemini 适配器忽略 `profile.structured`，Gemini 无流式，OpenAI 兼容层导入私有 `_parsing._completions`，`retry_transient` 无抖动与 `Retry-After`。 | 第 1 批先防非法 `api_key_env` 500 崩溃；第 2/3 批系统收口次实例自动接管、`AppConfig` 独立环境变量字典、适配器流式与抖动重试。 | **P1** | **M** |
| **D-10** | 细节边界与可维护性 | `pipeline/organize.py:110-131`、`pipeline/review.py:356-358, 507, 524`、`pipeline/materials.py:205`、`pipeline/ingest.py:111-118`、`pipeline/validate.py:41-58, 101-109`、`asr/llm_backend.py:211-215`、`textnorm.py:184-190`、`desktop.py:111-119` | 移讲残留悬空 `exam_plan.source_lecture_id`/`qa.lecture_id`/`lecture_note.pages`；总复习跨 KP 引用渲染“第0讲”且未去重；跨批续题传开头 200 字而非末尾；多图文件夹二次导入跳过新图；大模型转写时间码无上界夹紧；`textnorm` 误删 3 字母基因/蛋白名（如 `（Gag）`/`（Ras）`）；`desktop.log` 无轮转。 | 第 1 批顺手修复移讲外键清理、第0讲与去重、续题末尾；其余与第 2/3 批重构（含 P3-1 索引、P3-2 拆模块）合并收口。 | **P2** | **M** |

---

### E. 工程化与交付（补充）

| 编号 | 问题与现象 / 证据 | 影响 | 改进建议 | 优先级 | 工作量 |
| --- | --- | --- | --- | --- | --- |
| **E-1** | **安装包已达 1.99 GB，逼近 GitHub Release 2.00 GiB 硬上限，且纯云端用户被迫下载全量 CUDA 包**<br>证据：`docs/m4-findings.md:52` 实测 `setup.exe` 为 `1.99 GB`；`.github/workflows/release.yml:134` 检查 `>= 2GB` 即构建失败；`packaging/build.ps1:63` 强制打入约 3.7 GB 的 PyTorch CUDA 13.0 运行时。 | 后续任意依赖轻微膨胀就会导致自动发版直接失败；使用 Gemini 大模型转写或无独显笔记本的用户被迫下载近 2 GB 的安装包。 | 拆分两个安装包：**轻量云端版**（不含 PyTorch/FunASR，约 100–150 MB，满足绝大多数使用大模型转写的轻薄本用户）与 **本地 GPU 完整版**（或安装后按需下载本地转写运行库），彻底解除 2 GiB 定时炸弹。 | **P0** | **M** |
| **E-2** | **`PyMuPDF`（AGPL-3.0）与仓库 `MIT` 许可证及安装包分发存在合规冲突**<br>证据：`pyproject.toml:6, 15` 声明 `license = "MIT"`，但直接依赖并随安装包分发 `pymupdf 1.28.2`（元数据为 `GNU AFFERO GPL 3.0 or Artifex Commercial License`）；`packaging/notices.py:13-23` 未提及 AGPL-3.0 条款。 | 开源分发与二进制打包面临强传染协议合规隐患。 | **需作者拍板**：若希望保持 MIT 协议，在后续批次将 PDF 渲染/抽字替换为宽松许可的 `pypdfium2`（Apache-2.0/BSD）+ `pypdf`（BSD）；若接受 AGPL-3.0，则变更项目许可证并补齐完整协议文本。 | **P0** | **L（替换）或 S（改协议）** |
| **E-3** | **安装升级与供应链安全小缺口**<br>证据：① `packaging/installer.iss:20-38` 未配 `AppMutex=LectureAnalyzer.Desktop`（与 `desktop.py:32` 同名互斥体未联动），软件运行中覆盖安装/卸载易文件占用失败；② `packaging/launcher.cs:21-25` 与 `lec.cmd:5` 未传 `-E` 易受宿主 `PYTHONPATH`/`PYTHONHOME` 污染；③ `release.yml:106-113` 下载 `7z2501-x64.msi` 无 SHA-256 校验，line 95 拉取 `issrc` 浮动 `main` 分支；④ `build.ps1:63-66` 剥离锁哈希（`--no-hashes`）并混用 `unsafe-best-match`。 | 覆盖升级易失败；宿主装有其他 Python 软件时可能启动报错；外部二进制下载缺完整性校验。 | 第 1 批立即补齐 `AppMutex`、`-E -s` + `PYTHONUTF8=1` 与 `7z` SHA-256 固定；后续加固 `build.ps1` 哈希校验。 | **P1** | **S** |
| **E-4** | **缺失静态检查、格式化与 wheel 构建 CI 门禁，依赖声明偏宽松**<br>证据：`pyproject.toml:52-55` `dev` 组仅有 `pytest`，无 `ruff` / `pyright`；`.github/workflows/ci.yml` 仅跑基础单测，不跑 `uv build` 自检；`pyproject.toml:8-38` 核心依赖无版本约束，`transformers`/`numpy` 未显式列在 `asr` extra 中。 | 风格漂移、潜在导入/类型错误与打包缺资源难以在提交阶段拦截。 | 第 1 批在 `dev` 与 `ci.yml` 引入 `ruff check` 与 `uv build --wheel` 验证；第 2 批整理依赖版本区间与显式声明 `asr` 直接依赖。 | **P1** | **S** |
| **E-5** | **文档/示例配置漂移与测试盲区**<br>证据：`.env.example:11` 与 `config.example.toml:115-119` 对 Gemini `/v1` 矛盾；`README.md:3` 仍写「笔记可以是任何语言」（与 M4 全中文矛盾）；`pipeline/qa.py:7`、`web/settings_page.py:2`、`web/app.py:70`、`cli_common.py:34`、`experiments/common.py:27` 注释/说明过时；缺 `CHANGELOG.md` / `CONTRIBUTING.md`。 | 误导新用户配置与外部贡献者。 | 第 1 批同步修正所有过时文档与注释；后续补齐 `CONTRIBUTING.md` 与 CLI/打包脚本测试盲区。 | **P2** | **S** |

---

## 三、分阶段改进路线图

### 第 1 批（本次第二阶段立即执行：产品体验感知强 + 关键缺陷止血，免数据库迁移）

> **设计原则**：约 60% 精力落在**用户打开软件立刻能感受到的体验提升**（开箱引导、快捷配置、无刷新复习、页内搜转写、播放快捷键、一键下载与干净打印、本地转写进度、单课费用与失败日志），40% 精力落在**已核实的高危数据/安全/性能缺陷止血**；全部零数据库迁移、零外部前端构建，并可在本会话内完成编码 + `ruff` + 全量 `pytest` 验收。

| 任务组 | 面向维度 | 核心改动内容 | 计划改动文件 | 验收标准 |
| --- | --- | --- | --- | --- |
| **B1-1 首次使用引导与模型配置减负** | C-1、B-1、D-1、E-5 | 1. `/settings?welcome=1` 将欢迎说明与「模型和密钥」置顶到「外观」之前；<br>2. 设置页新增「**单模型快速配置**」（选 1 个就绪档案一键套用全部兼容步骤）与「**获取可用型号**」接口/按钮（复用 `list_remote_models`）；<br>3. 阻止 `openai_compat` 的非 OpenAI 档案（如 `gemini`）留空 `base_url` 时误把密钥发往 `api.openai.com`，设置页与 `lec models` 明确区分「需填中转地址」与「官方直连」；<br>4. 修正 `.env.example`、`README.md` 与多处过时注释/说明。 | `config.example.toml`、`.env.example`、`README.md`、`src/lecture_analyzer/llm/openai_compat.py`、`src/lecture_analyzer/config_edit.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`、`src/lecture_analyzer/web/static/app.js`、`src/lecture_analyzer/cli.py`、`tests/test_openai_compat.py`、`tests/test_web_settings_qa.py` | 1. 首次跳转 `/settings?welcome=1` 首屏直达模型配置；<br>2. 点「单模型快速配置」可一键更新全部兼容步骤，`config.toml` 注释保留；<br>3. 页内「获取可用型号」可拉取并一键填入输入框；<br>4. `gemini` 留空 `base_url` 直接抛清晰 `LLMError` 不发外部请求；<br>5. 新增对应单测通过。 |
| **B1-2 探活秒返、无刷新勾选复习与复习锁死修复** | C-2、C-3、D-6(④) | 1. `llm/probe.py` 强制短超时（20s）且关闭长退避重试，设置页「测试连接」改异步反馈不阻塞整页；<br>2. 总复习/课程页勾选「已复习」改 AJAX 无刷新切换并即时更新进度计数与进度条（保留无 JS 降级）；<br>3. 取消「已复习」时按该 KP 的全部 `norm_names` 清除记录，修复重建后别名导致状态卡死。 | `src/lecture_analyzer/llm/probe.py`、`src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/actions.py`、`src/lecture_analyzer/web/templates/_review_toggle.html`、`src/lecture_analyzer/web/static/app.js`、`tests/test_web.py`、`tests/test_web_settings_qa.py` | 1. `ping()` 在超时/503 场景下不再触发 3 次长退避；<br>2. 勾选/取消复习返回 JSON 且页面不重载、已展开 `<details>` 保持打开；<br>3. 别名命中已复习记录后可正常取消勾选。 |
| **B1-3 讲阅读页与问答页高频学习体验升级** | A-1(页内)、B-2、C-4、C-6、D-6(②) | 1. 讲阅读页右栏转写顶部新增**实时关键字过滤框**（显示命中句数、支持一键清空、点中即跳原声）；<br>2. 播放器新增键盘快捷键（`Space` 播放/暂停、`←`/`→` ±5s、`[`/`]` 调速，输入框聚焦自动屏蔽），并为**单节讲**开放倍速快捷控制；<br>3. 问答页支持 `Ctrl+Enter` 发送，允许删除仅有失败任务的空对话；<br>4. 修复 `clean_citations` 仅处理 `[QMPENTF]\d+` 并保护代码段（不再误删 `[H1]`/`[M1]`/`[T1]`），`cite_links` 跳过 `<code>`。 | `src/lecture_analyzer/web/templates/lecture.html`、`src/lecture_analyzer/web/templates/qa.html`、`src/lecture_analyzer/web/static/reader.js`、`src/lecture_analyzer/web/static/app.js`、`src/lecture_analyzer/web/static/style.css`、`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/web/rendering.py`、`tests/test_qa.py`、`tests/test_web_ui.py` | 1. 转写过滤实时生效且不破坏当前句高亮与跳转；<br>2. 单节/多节讲均可快捷键与倍速播放，文本框输入空格不误触播放；<br>3. 空失败对话在侧栏和页面均可删除；<br>4. `[H1]`/`[M1]`/`[T1]` 在回答与补充中完整保留。 |
| **B1-4 全产物导出/打印补齐、去阻塞外链字体与章节防碎** | A-3(提示词)、A-4、B-3、C-7(第一步)、C-8(打印) | 1. 新增单讲「下载笔记 Markdown」「导出转写 SRT」与总复习「打印 / 另存 PDF」「下载总复习 Markdown」入口；`_nav.html` 导出 `book.json` 附下载头；<br>2. 补全 `总复习.md` 中例题与资料正文，修复空行粘连，并清理 `review.py` 重复引用与“第0讲”；<br>3. `lecture.html`/`review.html` 的管理/删除/勾选区补 `.no-print`，确保打印纯净；<br>4. 移除 `base.html:30-32` 的 Google Fonts 阻塞外链（改用本机系统字体栈），将 5 处 KaTeX 声明抽为共享模板宏；<br>5. 收紧 `prompts/integrate.md` 章节归并规则，减少 1 个知识点的碎片章。 | `src/lecture_analyzer/web/app.py`、`src/lecture_analyzer/pipeline/review.py`、`src/lecture_analyzer/prompts/integrate.md`、`src/lecture_analyzer/web/templates/base.html`、`src/lecture_analyzer/web/templates/_nav.html`、`src/lecture_analyzer/web/templates/lecture.html`、`src/lecture_analyzer/web/templates/review.html`、`src/lecture_analyzer/web/templates/report.html`、`src/lecture_analyzer/web/templates/qa.html`、`src/lecture_analyzer/web/templates/material.html`、`src/lecture_analyzer/web/static/style.css`、`tests/test_review.py`、`tests/test_web.py` | 1. `/lectures/{id}/markdown`、`/lectures/{id}/srt`、`/courses/{id}/review/markdown` 返回正确 UTF-8 附件；<br>2. `总复习.md` 含例题正文且不出现“第0讲”；<br>3. `base.html` 不再请求 `fonts.googleapis.com`；<br>4. 现有与新增导出/渲染单测全部通过。 |
| **B1-5 进度可见性、失败日志查看与课程费用账单** | B-4(部分)、C-5 | 1. 为 `qwen3_backend.py`（按批）与 `funasr_backend.py`（按阶段）补 `self.notify()` 进度回调；<br>2. 任务详情页（`job.html`）增加「已耗时」展示与失败任务的只读日志折叠查看区（只读展示 `job-N.log` 尾部）；<br>3. 课程页补充本课费用汇总卡片（复用 `library.cost_summary(course)`），`lec cost` 表格补总计行。 | `src/lecture_analyzer/asr/qwen3_backend.py`、`src/lecture_analyzer/asr/funasr_backend.py`、`src/lecture_analyzer/web/views.py`、`src/lecture_analyzer/web/templates/job.html`、`src/lecture_analyzer/web/templates/course.html`、`src/lecture_analyzer/cli.py`、`tests/test_web_ui.py`、`tests/test_cli.py` | 1. 本地转写 mock 测试验证触发分阶段 `notify`；<br>2. 失败任务页可展开查看日志内容且不存在路径穿越风险；<br>3. 课程页正确展示本课调用与估算费用，`lec cost` 显示合计行。 |
| **B1-6 流水线状态机、L2 一致性与解压安全止血（P0）** | D-2、D-3、D-4、D-5、D-10(移讲) | 1. `pipeline/run.py` 新增 `downstream_steps`；上游步骤变化、`move_lecture`、`add_part` 级联重置下游步骤；<br>2. `integrate_through` 在 `memory.reset` 后先将后续讲标 `stale` 再调模型；`_resolve_signals` 尊重显式 `note_kp=0`；<br>3. `move_lecture` 清理跨课悬空 `exam_plan.source_lecture_id`、`qa.lecture_id` 与 `lecture_note.pages`；`add_course` 禁止 `safe_name` 碰撞；<br>4. `archive.py` 外部解压加 `archive.resolve()` + `--` + `-p` 与 `7z l -slt` 预检拦截炸弹，跨层累计嵌套预算。 | `src/lecture_analyzer/pipeline/run.py`、`src/lecture_analyzer/pipeline/organize.py`、`src/lecture_analyzer/pipeline/integrate.py`、`src/lecture_analyzer/library.py`、`src/lecture_analyzer/archive.py`、`tests/test_pipeline_run.py`、`tests/test_integrate.py`、`tests/test_concurrent_manage.py`、`tests/test_round2_boundaries.py` | 1. 回归测试覆盖“移讲/追加节 → `AwaitingExamPlan`/暂停 → 续跑”必重跑 `extract`；<br>2. 模拟 `integrate_through` 第 2 讲异常，第 3–5 讲明确为 `stale`；<br>3. `-x.7z`/`@list.7z` 与超限压缩包均在解压前拦截；<br>4. `safe_name` 碰撞课程注册报错拦截。 |
| **B1-7 考前报告分组、考试方案与高频性能 N+1 修复（P1）** | D-6(①⑤⑥)、D-7、D-8(部分) | 1. `plan_types` 保留模型首选顺序，修复考前报告题型分组失真；<br>2. 考试方案 `share` 分母取 `max(types_total, total_points)`，补英/韩/日考试关键词并允许仅凭考试通知通过关卡；问答补纯图附件 `qa_retrieve.vision` 校验与 `trim_rank`；<br>3. 新增 `MaterialStore.page_titles` 与 `Library.noted_lecture_count`，消除 `build_evidence` 与 `plan_context` 的 N+1 反序列化；<br>4. `extract_lecture` 逐窗 `on_call` 记账，关键步骤 `LLMError` 记录 `exc.usage`，修复 `price_cache_read=0.0`、`required_repos("auto")`、Qwen3 `dtype` 与 `run_ffmpeg` 超时/`max_seconds > 0`。 | `src/lecture_analyzer/pipeline/scoring.py`、`src/lecture_analyzer/pipeline/report.py`、`src/lecture_analyzer/pipeline/report_input.py`、`src/lecture_analyzer/exam_plans.py`、`src/lecture_analyzer/pipeline/exam_plan.py`、`src/lecture_analyzer/pipeline/qa.py`、`src/lecture_analyzer/materials.py`、`src/lecture_analyzer/knowledge.py`、`src/lecture_analyzer/library.py`、`src/lecture_analyzer/web/exam_plan_page.py`、`src/lecture_analyzer/llm/base.py`、`src/lecture_analyzer/pipeline/extract.py`、`src/lecture_analyzer/asr/models.py`、`src/lecture_analyzer/asr/qwen3_backend.py`、`src/lecture_analyzer/media.py` | 1. 报告按模型首选顺序归组（单测验证论述题不再被挤进选择题）；<br>2. 外语课转写能抓取英文/韩语/日语考试关键词；<br>3. `build_evidence` 与 `plan_context` 不再全量读取 `doc_page.content_md` / `LectureNotes`；<br>4. 全部单测通过。 |
| **B1-8 工程质量基线与打包安全小加固** | E-3、E-4、D-9(部分) | 1. `pyproject.toml` 与 `.github/workflows/ci.yml` 增加 `ruff check` 与 `uv build --wheel` 检查；<br>2. `packaging/installer.iss` 增加 `AppMutex=LectureAnalyzer.Desktop`，`launcher.cs`/`lec.cmd` 传 `-E -s` + `PYTHONUTF8=1`，`release.yml` 固定 `7z` SHA-256；<br>3. `ModelProfile` / `cfg.check()` 校验 `api_key_env` 格式防止 `/settings` 500。 | `pyproject.toml`、`.github/workflows/ci.yml`、`.github/workflows/release.yml`、`packaging/installer.iss`、`packaging/launcher.cs`、`packaging/lec.cmd`、`src/lecture_analyzer/config.py`、`src/lecture_analyzer/credentials.py` | 1. `uv run ruff check` 0 error；<br>2. `uv build --wheel` 成功且内含 `config.example.toml`；<br>3. 全量 `uv run pytest -m "not office"` 全部通过。 |

---

### 第 2 批（中期产品演进：检索、学习闭环、人工整理与离线化，设计说明）

1. **数据库 Schema v6 统一迁移**（沿用 `lecture.db.bak-v5` 自动备份机制）：
   - 一次性补齐全部二级索引（原 P3-1 + 新增 `kp_reference(target_lecture_id, kp_id)`）；
   - 新增 SQLite **FTS5 全文检索虚表**（覆盖转写、笔记、课件页、资料题目、总复习），提供顶部/快捷 `Ctrl+K` 课程内与全书架搜索，命中直达时间戳或课件页图；
   - 新增**个人批注表**（`kp_note`）与**自测错题表**（`item_practice`），独立于 AI 生成内容，重跑不覆盖。
2. **学习转化闭环（主动回忆）**：
   - 基于现有 `material_item` 上线「自测刷题页」（按章节/考点/★★★ 筛选，默认折叠答案与解析，一键标“已掌握 / 错题”）；
   - 在总复习与考前报告页增加「导出 Anki 卡片（TSV/CSV）」按钮（正面：知识点名/题型/题干；背面：中文要点/答案；标签：课程名+章节+星级）。
3. **轻量人机协同与长期资产维护**：
   - L2 知识点轻度人工整理（合并两个重复 KP、重命名、移动章节），以覆写操作层参与重放；
   - 原始媒体路径重绑、课程级「批量替换路径前缀」及单节删改重排；
   - 支持导入外部字幕（`.srt`/`.vtt`/`.txt`）免转写入讲与课程自定义专业术语热词表；
   - 逐页识别支持单页/整份资料强制重识别（解决漏页兜底为「未识别」后无法刷新问题）。
4. **完全离线化、预算控制与并发体验完善**：
   - 将 KaTeX（JS/CSS/woff2，MIT 许可）打包内置进 `web/static/vendor/katex/`，实现桌面版 100% 离线公式渲染；
   - 增加重型任务提交前预估（调用次数/参考费用）与可选 `[budget] max_job_usd` 熔断；
   - 修复多实例 `JobRunner` 主执行器退出后次实例自动接管 `runner.lock` 及 `JobStore` 原子去重入队；
   - Office COM 转换补超时防护与安全清理，分屏窄窗（`< 860px`）与键盘可访问性打磨。

---

### 第 3 批及以后（长期架构、合规与分发演进，设计说明）

1. **双安装包拆分（E-1）**：将现已达 1.99 GB 的单安装包拆为「轻量云端版（不含 PyTorch，约 100–150 MB）」与「本地 GPU 完整版」，彻底解除 GitHub Release 2 GiB 硬限制并极大降低纯云端转写用户的下载与安装门槛。
2. **PDF 栈许可证合规整改（E-2）**：根据作者拍板方向，将 `PyMuPDF`（AGPL-3.0）替换为 `pypdfium2`（Apache-2.0/BSD）+ `pypdf`（BSD）以维持 MIT 协议，或切换整体许可证至 AGPL-3.0 并补全随附声明。
3. **密钥/环境隔离与 LLM 适配器增强（D-9）**：`AppConfig` 实例内存持有 `.env` 键值不再污染全局 `os.environ`（杜绝子进程继承密钥）；凭据按书库隔离；`Anthropic`/`Gemini` 适配器支持 `structured` 分支与 Gemini 流式防 524；`retry_transient` 增加随机抖动与 `Retry-After`；问答演进为 SSE 实时流式展示。
4. **代码模块化重构与 CLI 对等补齐（原 P3-2、B-9）**：按职责拆分 `app.js`、`library.py`、`review.py`、`cli.py`、`views.py` 并抽取公共时间/证据/Web 查找工具；补齐 `lec qa`、`lec lecture tag`、`lec jobs`、`lec report list/remove` 与 `CONTRIBUTING.md` / `CHANGELOG.md`。


---

## 六、第三轮第 1 批执行记录

> 执行分支：`improve/round3-2026-11-26`（所有改动保留于工作区，未 commit、未 push）  
> 约束核验：`SCHEMA_VERSION` 未变更（零数据库迁移）；`docs/IMPROVEMENT_PLAN.md`、`src/lecture_analyzer/prompts/*.md`、`config.example.toml`、`packaging/upload_release_asset.py` 均未改动；Google Fonts 保留并改为非阻塞加载。

### 6.1 B1-6 级联重置副作用专项核实结论

针对 B1-6 将 `add_part`、`move_lecture` 及 `LectureRunner` 上游变更由“仅清上游”改为“级联清空下游步骤（`downstream_steps`）”后的副作用逐项核实如下：

1. **旧笔记仍在库、`extract`/`validate`/`integrate` 被清空时的页面与分析可用性**：
   - **已核实正常**：讲阅读页（`lecture_view`）、课程页（`course_view`）、总复习（`review_book`）、考前打分（`score_course`）与问答（`qa_page`）均直接读取库中 `lecture_note`、`segment`、`signal` 与 `CourseMemory` 表，不因步骤状态为空报错或出现“空白讲”；追加节后课程页状态正确显示为「待处理」（优于原设计仍显示「已上架」）。
2. **`validate` 被清空期间其他讲触发课程记忆整合是否导致该讲 L2 丢失**：
   - **核实发现真实隐患并已修复**：原 B1-6 改完后，已整合的第 1 讲在追加分节清空 `validate`/`integrate` 后会暂时退出 `eligible_lectures`；若在其重跑前有后续讲（如第 3 讲）触发 `integrate_through` 或 `restore_prefix`，`memory.reset` 会清空 L2 且跳过第 1 讲，导致第 1 讲旧 L2 静默丢失且第 2 讲在缺失前置上下文的情况下错误重放。
   - **修复方案**（`src/lecture_analyzer/pipeline/integrate.py`）：新增 `_can_replay_snapshot(memory, lecture)`。当某讲尚未完成新校验且新笔记尚未覆写（`extract != "done"` 且 `validate != "done"`）但库中保留同课旧 `integration_log`、且位于一致前缀中时，`integrate_through` 与 `restore_prefix` 先重放其旧日志保住 L2（绝不花钱调模型重整合旧笔记，也不改回其待重跑状态）；若新笔记已覆写或该讲位于本次变更之后，则清理过时日志并中断前缀重放。等该讲自身重跑完成并执行 `rebuild` 后即可平滑更新恢复。
   - **回归测试**：已在 `tests/test_round3_b1_6.py` 补齐 `test_b1_6_cascade_reset_keeps_pages_readable_and_process_all_reruns` 与 `test_b1_6_add_part_preserves_l2_when_later_lecture_integrates_and_recovers`。
3. **追加分节、跨课移讲后的重跑触发行为**：
   - **已核实一致**：Web 与 CLI 的 `add_part`、`move_lecture` 原设计均不自动创建后台任务，而是提示用户点「处理」/运行 `lec run`；点击课程页「处理全部讲」（`process_lectures(..., lectures=None)`）仍按 `all(step_state in FINISHED)` 判定，级联清空后照常自动选中并重跑，且中途停在考试方案关卡或暂停后恢复不会跳过下游步骤。

### 6.2 各任务组逐项执行明细

| 任务组 | 子项 | 状态 | 复现 / 执行说明 |
| --- | --- | --- | --- |
| **B1-1** | `/settings?welcome=1` 欢迎引导与模型配置置顶 | 已完成 | 使用 `appearance_section` 宏，在 `?welcome=1` 时将引导与 `#models`、`#steps` 置顶于 `#appearance` 之前，侧栏顺序同步调整。 |
| **B1-1** | 单表单兼存型号/地址/密钥 + 单模型快速配置 | 已完成 | `POST /settings/models/{name}` 支持可选 `key` 字段（留空不改旧密钥，原 `/key` 路由保留兼容）；新增 `config_edit.apply_single_model` 与 `POST /settings/steps/quick` 一键套用全部兼容步骤并保留 `config.toml` 注释。 |
| **B1-1** | 页内「获取可用型号」 | 已完成 | `llm/probe.py` 新增 60s 短超时 `list_remote_models`，CLI 与 Web `POST /settings/models/{name}/remote` 复用；支持 AJAX JSON 点选填入与无 JS 表单降级。 |
| **B1-1** | D-1 非 OpenAI `openai_compat` 留空地址防误发密钥 | 已完成（先复现后修） | 复现确认 `gemini` 空 `base_url` 会直接构造 `openai.OpenAI(base_url=None)`、且 `lec models` 标“官方”、设置页写“留空直连官方接口”。修法遵循统筹方决定：保持 `gemini` 为 `openai_compat`，`ModelProfile` 新增 `requires_explicit_base_url` / `endpoint_label()` / `base_url_hint()`；发请求前抛 `LLMError`。判定规则见 6.3。 |
| **B1-1** | E-5 过时文档与注释同步 | 已完成 | 修正 `.env.example`、`README.md`、`pipeline/qa.py`、`web/settings_page.py`、`web/app.py`、`cli_common.py`、`experiments/common.py` 中与 M4 现状矛盾的说明。 |
| **B1-2** | C-2 探活 60 秒短超时、关闭长退避与异步测试连接 | 已完成（先复现后修） | 复现确认 `ping()` 沿用 600s 超时并触发 3 次长退避重试。按统筹方要求将 `PROBE_TIMEOUT_SECONDS` 设为 **60.0 秒**，在 `retry_transient` 增加 `max_retries=0` 选项（三适配器透传）；`/settings/models/{name}/test` 支持带 CSRF 的 AJAX JSON 原地反馈与无 JS 降级。 |
| **B1-2** | C-3 总复习/课程页勾选「已复习」AJAX 无刷新 | 已完成 | `POST /courses/{id}/reviewed` 按 `Accept: application/json` 返回最新进度计数，前端拦截 `.review-toggle` 携带 CSRF 令牌原地翻转状态与更新全部进度计数，不重载页面、不折叠 `<details>`，保留无 JS 303 重定向降级。 |
| **B1-2** | D-6(④) 重建改名后旧别名残留致取消复习卡死 | 已完成（先复现后修） | 复现确认旧名落入 `aliases` 后提交新名 `reviewed=0` 仅删新名导致状态卡死。新增 `Library.clear_reviewed` 在取消勾选时一并清除该 KP 全部 `norm_names`。 |
| **B1-3** | A-1(页内) 讲阅读页右栏转写实时关键字过滤 | 已完成 | `lecture.html` 右栏转写顶部新增过滤输入框、命中计数与一键清空；`reader.js` 支持空格多词过滤且不破坏当前句高亮与点中跳转。 |
| **B1-3** | B-2 / C-4 播放器焦点安全快捷键与单节倍速条 | 已完成 | `reader.js` 增加 `Space`（播放/暂停）、`←`/`→`（±5s）、`[`/`]`（调速），自动跳过输入框及修饰键；单节讲新增 `.player-speed-bar` 倍速按钮并与多节控制条统一 `setRate()`。 |
| **B1-3** | C-6 问答 `Ctrl+Enter` 发送与删除空失败对话 | 已完成（先复现后修） | 复现确认首问失败的空对话页面无删除按钮且侧栏不可见。开放 `thread and (turns or failed or pending)` 删除入口，侧栏列出空失败/进行中对话，`delete_thread` 清理该对话历史失败任务及日志（保留本次新取消任务的 `cancelled` 记录兼容原测试），输入框支持 `Ctrl/Cmd+Enter` 快捷发送。 |
| **B1-3** | D-6(②) 问答 `clean_citations` 误删术语与 `cite_links` 侵入 `<code>` | 已完成（先复现后修） | 复现确认 `[H1]`/`[B12]` 及代码块内编号被误删、`cite_links` 会替换 `<code>[N1]</code>`。将 `_CITATION` 收窄为 `[QMPENTFK]\d+` 并用 `split_code` 保护代码段；`supplement_md` 仅移除本次实际证据及 K 编号，完整保留 `[H1]`/`[M1]`/`[T1]`/`[B12]`；`cite_links` 按 `<code>` 嵌套深度跳过代码标签。同步将 `tests/test_qa.py` 中无效编号样例 `[X9]` 调整为 `[Q9]`。 |
| **B1-4** | A-4 / B-3 笔记 `.md`、转写 `.srt`、总复习 `.md`、`book.json` 下载接口与页面按钮 | 已完成 | 新增只读 GET `/lectures/{id}/markdown`、`/lectures/{id}/srt`、`/courses/{id}/review/markdown` 及 `/api/courses/{id}?download=1`，统一复用现有导出/渲染函数与 RFC 5987 `filename*=UTF-8''...` 头，缺失返回 404；阅读页与总复习页新增下载/打印入口。 |
| **B1-4** | D-10 / A-4 总复习「第0讲」、重复引用、`总复习.md` 例题/资料正文与空行粘连 | 已完成（先复现后修） | 复现确认跨 KP 引用输出 `[1, 1, 0]` 与缺少例题正文。严格只在渲染/导出层修复：`CourseMaterial.lecture_seqs` 反查真实讲次并过滤失效讲，来源/信号/例题去重，`render_review_markdown` 补空行及例题题干/解答与资料正文；新增指纹不变性测试验证改动前后指纹严格一致（`28f8a6051ef6a28e`）。 |
| **B1-4** | C-7 Google Fonts 非阻塞加载 + KaTeX 共享模板宏 | 已完成（按统筹方修订） | 保留全部 Google Fonts，改为 `media="print" onload="this.media='all'"` + `<noscript>` 兜底；新建 `_katex.html` 共享宏供 5 个公式页复用，CDN 与版本 `0.16.11` 保持不变。 |
| **B1-4** | C-8 打印净化 `.no-print` | 已完成 | 为 `lecture.html`（操作区、stale 提示、`#organize`、`#manage`、`#processing`）、`review.html`（工具栏操作区、生成表单）及 `_review_toggle.html` 补齐 `.no-print`。 |
| **B1-4** | A-3(提示词) 修改 `prompts/integrate.md` | **跳过** | 按统筹方第四节第 2 条约束：提示词效果无法离线验证，禁止修改任何 `prompts/*.md`，留到第 2 批配合真实课程对比。 |
| **B1-5** | C-5 本地 ASR（Qwen3 / FunASR）分阶段/分批进度回调 | 已完成 | `qwen3_backend.py` 按 VAD 分段与批次调用 `self.notify()`；`funasr_backend.py` 按加载模型、语音识别、汇总句数调用 `self.notify()`。 |
| **B1-5** | C-5 任务页已耗时、只读失败日志折叠查看与状态筛选 | 已完成 | `views.read_job_log_tail` 仅按正整数任务 ID 读取 `data/work/jobs/job-<id>.log` 末尾最多 64 KB（拒符号链接与非整数 ID），模板自动 HTML 转义输出；`job.html` 展示并实时递增已耗时；`jobs.html` 新增按状态快速筛选条。 |
| **B1-5** | B-4(部分) 课程页费用汇总卡片与 `lec cost` 合计行 | 已完成 | 课程页复用 `library.cost_summary(course)` 增加 `#course-costs` 折叠明细卡片；`cli.py` `lec cost` 表格末尾新增总计行。 |
| **B1-6** | D-2 状态机级联重置、D-3 L2 失败标 stale、D-6(③) 尊重 `note_kp=0`、D-10 移讲外键清理、D-5 目录碰撞、D-4 解压预检与共享预算 | 已完成（先复现后修） | 原会话已完成主体并在本轮补齐 L2 前缀快照重放保底修复与 3 项副作用核实回归测试（详见 6.1）。 |
| **B1-7** | D-6(①⑤⑥) 报告首选题型归组、考试方案分母/多语关键词/通知放行、问答纯图视觉校验与 `trim_rank`；D-7 N+1 消除；D-8 失败记账/缓存零价/`auto` 模型/Qwen3 `dtype`/ffmpeg 超时 | 已完成（先复现后修） | 原会话已完成并通过全部回归测试（`tests/test_round3_b1_7.py`）。 |
| **B1-8** | E-4 `ruff` 接入 dev 依赖与 CI | **跳过** | 本机直连 PyPI 发生 TLS 重置（`os error 10054`），且本机 uv 缓存中无 Windows 版 `ruff` wheel，无法将 `ruff` 加入 dev 依赖并更新 `uv.lock`；按第四节第 8 条跳过并记录。 |
| **B1-8** | E-4 CI 增加 `uv build --wheel` 自检 | 已完成 | `.github/workflows/ci.yml` 增加 `uv build --wheel` 并校验产物内含 `lecture_analyzer/config.example.toml`；本机离线构建实测通过（129 项）。 |
| **B1-8** | E-3 `installer.iss` 增加 `AppMutex`、`launcher.cs`/`lec.cmd` 传 `-E -s -X utf8`、`release.yml` 固定 7-Zip SHA-256 | 已完成 | 核实 `desktop.py:32,79` 互斥体名为 `LectureAnalyzer.Desktop`，已写入 `installer.iss`；核实 `build.ps1` 独立 Python 自身以 `-I -X utf8` 运行且无 `_pth` 依赖，在 `launcher.cs`/`lec.cmd` 启用 `-E -s -X utf8`（并保留 `PYTHONNOUSERSITE=1`/`PYTHONUTF8=1` 给子进程，`csc.exe` 编译退出码 0）；通过 GitHub 官方 `ip7z/7zip` 25.01 Release API 核对 `7z2501-x64.msi` 的 SHA-256 为 `e7eb0b7ed5efa4e087b7b17f191797f7af5b7f442d1290c66f3a21777005ef57` 并在 `release.yml` 强校验。 |
| **B1-8** | D-9(部分) 非法 `api_key_env` 防 `/settings` 500 | 已完成（先复现后修） | 复现确认非法 `api_key_env` 致 `/settings` 返回 HTTP 500。在 `credentials.py` 新增 `is_valid_name` 并让只读查询（`stored`/`get_secret`/`secret_source`）优雅降级返回 `None`/`"invalid"`；`config.py` `AppConfig.check()` 报出非法 `api_key_env`/`model_env`/`base_url_env`；设置页卡片标示「密钥变量名不合法」。 |

### 6.3 D-1 运行时判定规则说明

位于 `src/lecture_analyzer/llm/base.py`（`ModelProfile.requires_explicit_base_url`）并在 `OpenAICompatProvider.__init__` 构造客户端前拦截：

1. 仅对 `adapter == "openai_compat"` 生效；原生 `anthropic` / `gemini` 适配器留空即直连各自官方，直接放行。
2. 明确面向 OpenAI 的档案（`api_key_env == "OPENAI_API_KEY"` 或 `base_url_env == "OPENAI_BASE_URL"`）直接放行，保证 `gpt` 档案直连官方与通过 `OPENAI_BASE_URL` 走中转站的行为不变。
3. 声明了非 `OPENAI_BASE_URL` 的自有 `base_url_env`（如 `GEMINI_BASE_URL`）且解析为空时，拦截并抛 `LLMError`。
4. `api_key_env` 含已知非 OpenAI 厂商关键词（`GEMINI`/`GOOGLE`/`ANTHROPIC`/`CLAUDE`/`DEEPSEEK`/`DASHSCOPE`/`QWEN`/`MOONSHOT`/`KIMI`/`ZHIPU`/`GLM`/`MINIMAX`/`ARK`/`DOUBAO`/`SILICONFLOW`/`OPENROUTER`）且不含 `OPENAI` 时，拦截。
5. 档案名或型号以已知非 OpenAI 系列前缀开头，且当前进程未通过 `OPENAI_BASE_URL` 环境变量配置兼容中转站时，拦截。
6. 其余中性自定义兼容档案放行，避免误伤已有可用配置。

### 6.4 新增测试与改动文件

- **新增测试文件（8 个）**：
  - `tests/test_round3_b1_1.py`（D-1 防误发/端点展示、欢迎页顺序、单表单兼存密钥、单模型快速配置、页内获取可用型号）
  - `tests/test_round3_b1_2.py`（探活 60s 短超时与无重试、异步测试连接、AJAX 勾选复习与无 JS 降级、别名取消卡死）
  - `tests/test_round3_b1_3.py`（引用正则保护术语与代码段、`cite_links` 跳过 `<code>`、空失败对话侧栏可见与彻底删除、转写过滤与单节倍速栏）
  - `tests/test_round3_b1_4.py`（总复习章节指纹不变性、无第0讲/去重/例题正文、4 处下载接口与 RFC 5987/404、Google Fonts 非阻塞、KaTeX 宏与 `.no-print`）
  - `tests/test_round3_b1_5.py`（Qwen3/FunASR 进度回调、任务耗时与安全日志尾部截断/转义、任务状态筛选、课程费用卡片与 `lec cost` 合计行）
  - `tests/test_round3_b1_6.py`（状态机级联重置、L2 失败标 stale、级联重置后 L2 快照重放与恢复、信号显式 0、移讲清理、目录碰撞、解压预检与共享预算）
  - `tests/test_round3_b1_7.py`（报告题型首选顺序、考试方案分母/外语关键词/通知放行、问答附件校验与裁剪、N+1 消除、计费/ASR/媒体边界）
  - `tests/test_round3_b1_8.py`（非法 `api_key_env`/`model_env` 防 `/settings` 500、`AppMutex`、`launcher.cs`/`lec.cmd`、7-Zip SHA-256 与 CI wheel 检查）
- **新增源码文件（1 个）**：
  - `src/lecture_analyzer/web/templates/_katex.html`
- **修改文件（66 个，详见 `git diff --stat`）**：覆盖 `llm/`、`asr/`、`pipeline/`、`web/`（路由、模板、`app.js`、`reader.js`、`style.css`）、`archive.py`、`books.py`、`cli.py`、`cli_common.py`、`config.py`、`config_edit.py`、`credentials.py`、`exam_plans.py`、`knowledge.py`、`library.py`、`materials.py`、`media.py`、`render.py`、`timecode.py`、`packaging/*`、`.github/workflows/*`、`.env.example`、`README.md`、`experiments/common.py` 及 4 个受行为更新影响的既有单测（`tests/test_funasr_backend.py`、`tests/test_library.py`、`tests/test_qa.py`、`tests/test_round2_consistency.py`）。

### 6.5 最终验证结果

- **全量测试**（`uv run pytest -m "not office" -q`）：**568 passed, 9 skipped, 2 deselected**（基线 514 passed → +54 个新增回归/功能用例，全部通过）。
- **Wheel 离线构建校验**（`uv build --wheel --offline`）：成功产出 `lecture_analyzer-0.3.5-py3-none-any.whl`，验证内含 `lecture_analyzer/config.example.toml`（共 129 个条目）。
- **桌面启动器编译校验**（`csc.exe /target:winexe packaging\launcher.cs`）：退出码 `0`，零警告零错误。

### 6.6 需作者拍板事项（本轮暂不执行）

1. **KaTeX 静态文件内置**（约 1.5 MB，MIT 许可）：规划留到第 2 批随离线化方案一起内置到 `web/static/vendor/katex/`。
2. **双安装包拆分（E-1）**：当前完整安装包已达 1.99 GB（逼近 GitHub Release 2 GiB 上限），是否拆分为「轻量云端版」与「本地 GPU 完整版」需作者决定。
3. **PyMuPDF（AGPL-3.0）与仓库 MIT 许可证合规整改（E-2）**：需作者拍板是替换为 `pypdfium2` + `pypdf` 维持 MIT，还是切换项目协议至 AGPL-3.0 并补齐声明。
4. **删除 `packaging/upload_release_asset.py`（原 P3-6）**：文件内含硬编码 `v0.1.0` 与本机路径，已被 `.github/workflows/release.yml` 替代，待作者确认是否移除。

---

## 七、统筹方审阅后的修复记录

> 审阅复现与修复遵循「先写失败回归测试 → 修复代码 → 回归与全量测试通过」流程；数据库 `SCHEMA_VERSION` 保持 `5` 不变，`docs/IMPROVEMENT_PLAN.md`、`src/lecture_analyzer/prompts/*.md` 与总复习章节指纹均未改动。

### 7.1 逐条处理明细（R1–R13 与额外 A–D）

| 编号 | 处理方式与根因修复 | 新增 / 更新测试 | 改动文件 |
| --- | --- | --- | --- |
| **R1** | `Library.set_step(..., reset=...)` 与 `Library.reset_steps(...)` 抽取公共 `_clear_step`：仅当 `extract` 之前的上游变更级联清空下游且原 `integrate` 为 `"done"`（或已保留标记）时，写入 `{"state": "", "log_current": True}`（不改数据库 schema，`step_state()` 仍返回 `""`）；原状态为 `stale`/`failed`/空或由 `extract`/`validate`/单独重置 `integrate` 触发时一律直接清除；`save_notes` 覆写笔记时同步清掉残留的 `log_current` 标记。`_can_replay_snapshot` 额外校验 `lecture.integrate_log_current`；`views.lecture_state` 改为检查 `any(lecture.step_state(s) for s in STEPS)` 防止被标成“处理中”。 | `tests/test_round3_review_fixes.py`（`test_r1_stale_prefix_lecture_after_add_part_does_not_replay_old_log`、`test_r1_failed_or_paused_new_notes_after_add_part_does_not_replay_old_log`、`test_r1_restore_prefix_rejects_stale_snapshot`） | `src/lecture_analyzer/library.py`、`src/lecture_analyzer/pipeline/integrate.py`、`src/lecture_analyzer/web/views.py` |
| **R2** | 将 `_ACTIVE_BUDGET` 的 `set/reset` 从 `expand()` 移入 `_expand_archive()` 的 `depth == 0` 入口，使预算作用域收窄为“单个顶层压缩包及其嵌套内容”；同次导入的多个顶层包及文件夹内多个压缩包各自独立计费，多层嵌套仍共享父层预算。 | `tests/test_round3_review_fixes.py`（`test_r2_multiple_top_level_and_folder_archives_have_independent_budgets`） | `src/lecture_analyzer/archive.py` |
| **R3** | 收窄 `KEYWORDS` 外语词表：移除 `points?`/`score`/`grade`/`final`/`중간`/`과제`/`성적`/`출석`/`単位`/`テスト`/`記述` 等日常高频词，改用 `final[- ]exam`/`midterm[- ]exam`、`중간고사`/`기말고사`、`期末試験`/`中間試験` 等复合词；重构 `transcript_excerpt` 使开头 `lead_minutes` 独立成条（不与后续关键词窗口合并），并为后续合并窗口块设置单块字数上限（`MAX_WINDOW_CHARS = 10_000`），保证超预算时不会把开头段整段裁掉。 | `tests/test_round3_review_fixes.py`（`test_r3_everyday_foreign_words_ignored_and_lead_preserved`） | `src/lecture_analyzer/pipeline/exam_plan.py` |
| **R4** | 在 `pipeline/qa.py` 新增 `_normalize_ref`（复用 `report.normalize_id` 与 `integrate.parse_key`），在 `clean_citations` 中统一归一化证据编号与 `K` 编号，使 `supplement_md` 的 `strip_only` 正确去除 `[K3]`、`[N2, K7]`、`[k 3]` 等知识点编号并继续保留 `[H1]`/`[M1]`/`[B12]` 术语。 | `tests/test_round3_review_fixes.py`（`test_r4_clean_citations_strip_only_removes_k_ids`） | `src/lecture_analyzer/pipeline/qa.py` |
| **R5** | 按统筹方决定简化 D-1 规则并移除关键词/前缀启发式表：`requires_explicit_base_url` 仅判定 `adapter == "openai_compat" and api_key_env != "OPENAI_API_KEY"`；`missing_base_url` 在此基础上要求档案 `resolved_base_url()` 为空**且**进程 `OPENAI_BASE_URL` 为空；`OpenAICompatProvider` 按 `missing_base_url` 拦截并如实报错「留空会把 `<api_key_env>` 发往 OpenAI 官方 api.openai.com」；档案留空但设置了 `OPENAI_BASE_URL` 时放行，且 `endpoint_label()` 显示「`<地址>（来自 OPENAI_BASE_URL）`」。同步更新受新规则约束的既有单测。 | `tests/test_round3_review_fixes.py`（`test_r5_simplified_d1_rule_and_openai_base_url_env`）、`tests/test_round3_b1_1.py`、`tests/test_openai_compat.py`、`tests/test_review_fixes.py` | `src/lecture_analyzer/llm/base.py`、`src/lecture_analyzer/llm/openai_compat.py` |
| **R6** | 为 `#quick-single-model` 表单增加 `data-confirm`，明确写出将覆盖的步骤数量（按档案兼容步骤数计算，切换下拉选项时由 `app.js` 同步更新步骤数与档案名）；提交后 flash 消息附带被修改步骤的「原分配」，便于人工恢复。 | `tests/test_round3_review_fixes.py`（`test_r6_quick_single_model_form_has_confirm_with_step_count`） | `src/lecture_analyzer/web/settings_page.py`、`src/lecture_analyzer/web/templates/settings.html`、`src/lecture_analyzer/web/static/app.js` |
| **R7** | 在 `style.css` 基础区增加全局 `[hidden] { display: none !important; }`，修复 `.line { display: grid }` 覆盖 HTML `hidden` 属性导致讲阅读页转写关键字过滤不隐藏句子的问题。 | `tests/test_round3_review_fixes.py`（`test_r7_r8_css_hidden_rule_protects_line_and_pill`） | `src/lecture_analyzer/web/static/style.css` |
| **R8** | 同 R7，全局 `[hidden] { display: none !important; }` 修复 `.pill { display: inline-flex }` 覆盖 `hidden` 属性导致设置页「获取可用型号」筛选框不隐藏按钮的问题。 | `tests/test_round3_review_fixes.py`（`test_r7_r8_css_hidden_rule_protects_line_and_pill`） | `src/lecture_analyzer/web/static/style.css` |
| **R9** | `web/qa_page.py` 的 `delete_thread` 改为先调用 `discard_saved` 清理附件，再以 `with suppress(OSError):` 删除任务日志（与 `job_runner.clear_failed` 一致），修复 Windows 上日志句柄被占用时返回 500 且附件永久孤立的问题。 | `tests/test_round3_review_fixes.py`（`test_r9_delete_thread_with_locked_log_returns_303_and_cleans_attachments`） | `src/lecture_analyzer/web/qa_page.py` |
| **R10** | `config_edit.set_profile` 落盘前预先校验 `model_env`/`base_url_env`；`settings_page.save_profile` 落盘前先校验 `api_key_env`（非法变量名直接拒绝，零半写入）；型号与地址落盘后立即同步 `app.state.cfg`，若随后写凭据管理器失败（如 `KeyringError`）则保留同步后的配置并明确提示「已保存型号和接口地址，但密钥保存失败」。 | `tests/test_round3_review_fixes.py`（`test_r10_save_profile_validates_key_before_write_and_syncs_memory_on_keyring_error`） | `src/lecture_analyzer/config_edit.py`、`src/lecture_analyzer/web/settings_page.py` |
| **R11** | `web/views.py` 的 `job_view` 对已暂停任务（`job.finished or job.paused`）同样按 `job.updated_at` 计算已耗时；`job.html` 在相同条件下输出 `data-finished`；`app.js` 的 `watchJobPage` 启动计时器前额外检查 `!FINISHED.includes(box.dataset.state)`。 | `tests/test_round3_review_fixes.py`（`test_r11_paused_job_elapsed_stops_at_updated_at`） | `src/lecture_analyzer/web/views.py`、`src/lecture_analyzer/web/templates/job.html`、`src/lecture_analyzer/web/static/app.js` |
| **R12** | 按最小修法：`packaging/launcher.cs` 在 `ProcessStartInfo` 中移除 `PYTHONPATH` 与 `PYTHONHOME` 环境变量，`packaging/lec.cmd` 在 `setlocal` 后执行 `set "PYTHONPATH="` 与 `set "PYTHONHOME="`，保证后台 worker 子进程不受宿主环境变量污染（未改动 `job_runner` 命令）；已通过 `csc.exe` 零错误零警告编译验证。 | `tests/test_round3_review_fixes.py`（`test_r12_launcher_and_lec_cmd_clear_python_env_vars`） | `packaging/launcher.cs`、`packaging/lec.cmd` |
| **R13** | `tests/test_cli.py::test_models_lists_profiles_and_problems` 增加 `monkeypatch.delenv("OPENAI_BASE_URL", raising=False)`，收紧断言为 `"api.openai.com"` 与 `gemini` 行包含 `"/v1"`，更新注释，消除对宿主环境的隐式依赖。 | `tests/test_cli.py`、`tests/test_round3_review_fixes.py`（`test_r13_cli_models_with_host_openai_base_url`） | `tests/test_cli.py` |
| **额外 A** | 恢复 `ModelProfile.price_cache_read: float = 0.0` 及 `estimate_cost` 的 `self.price_cache_read or self.price_in` 原语义（0 或未填表示未知，按 `price_in` 计费），与 `config.example.toml` 注释一致。 | `tests/test_round3_b1_7.py`（`test_d8_price_cache_read_zero_falls_back_to_price_in`）、`tests/test_round3_review_fixes.py`（`test_extra_a_price_cache_read_zero_falls_back_to_price_in`） | `src/lecture_analyzer/llm/base.py`、`tests/test_round3_b1_7.py` |
| **额外 B** | `pipeline/qa.py` 移除对 `qa_retrieve` 档案的强制看图校验，仅要求回答档案 `qa` 支持看图；当 `qa_retrieve` 不支持看图时，检索阶段自动跳过图片只传文本且 `_attachment_budget` 不扣减图片 token 预算，回答阶段仍正常将图片交给 `qa` 模型。 | `tests/test_round3_b1_7.py`（`test_d6_6_qa_checks_retrieve_vision_for_image_only_attachment`）、`tests/test_round3_review_fixes.py`（`test_extra_b_qa_retrieve_without_vision_degrades_while_qa_requires_vision`） | `src/lecture_analyzer/pipeline/qa.py`、`tests/test_round3_b1_7.py` |
| **额外 C** | 收紧 `tests/test_round3_b1_7.py` 中的 `before >= 0` 为断言调用前无 `report` 记录、调用后总行数 `+1` 且 `calls == 1`，同时为长附件裁剪测试补充 `res["note"]` 含「精简 / 学生上传的附件」校验；收紧 `tests/test_round3_b1_5.py` 中对 `#course-costs` 面板及 `lec cost` 合计行按列拆分后的精确单元格断言。 | `tests/test_round3_b1_5.py`、`tests/test_round3_b1_7.py` | `tests/test_round3_b1_5.py`、`tests/test_round3_b1_7.py` |
| **额外 D** | 在 `app.js` 设置页模块新增统一 `readJsonResponse(resp, actionLabel)` 供「获取可用型号」与「测试连接」复用：先按 `Content-Type` 安全解析 JSON，遇非 JSON 的 403 响应（如页面令牌过期）直接提示「页面已过期，请刷新后重试」，其他非 JSON 响应提示「服务端返回异常响应，请刷新后重试（HTTP 状态码）」，不再抛出原始 JSON 解析异常。 | `tests/test_round3_review_fixes.py`（`test_extra_d_ajax_probe_and_remote_handle_non_json_response`） | `src/lecture_analyzer/web/static/app.js` |

### 7.2 本次修复验证结果

- **全量单元测试**（`uv run --frozen --offline pytest -m "not office" -q`）：**585 passed, 9 skipped, 2 deselected**（基线 568 passed → 新增 17 个回归用例，零失败）。
- **复现脚本复验**：统筹方只读复现脚本 `repro_stale_prefix.py`、`repro_stale_log.py`、`repro_budget.py`、`exam_kw_ko.py`、`exam_kw.py`、`qa_cite.py`、`d1_openai_env.py`、`d1_matrix.py` 与 `test_web_review.py` 全部复验通过。
- **前端与打包校验**：`node --check` 校验 `app.js` / `reader.js` 通过；`readJsonResponse` 在 Node 实测 403/500 HTML 与 200 JSON 均按预期处理；`csc.exe /target:winexe /codepage:65001 packaging\launcher.cs` 编译退出码 `0`。
- **R7 / R8 人工验证方式**：打开任意已转写讲的阅读页，在右栏转写顶部搜索框输入关键字，确认未命中的转写句实际隐藏（不再占位显示）且命中句数与显示条数一致；打开设置页点击某档案「获取可用型号」后在型号筛选框输入关键字，确认不匹配的型号按钮立即隐藏。

---

## 八、四项决策执行记录（Q3、Q4）

> 执行依据：`work/decisions/ROUND3_DECISIONS.md`（Q3 直接删除、Q4 采用 KaTeX `0.16.11` 离线内置 + 字体折中方案 E）  
> 执行分支：`improve/round3-2026-11-26`（全部改动留在工作区，未 commit、未 push；未修改 `docs/IMPROVEMENT_PLAN.md` 与 `src/lecture_analyzer/prompts/*.md`；Q1、Q2 本轮未执行）

### 8.1 Q3：删除遗留发布脚本 `packaging/upload_release_asset.py`

- **引用排查**：全仓 `git grep` 与未跟踪文件扫描确认代码、脚本、打包配置与 GitHub Actions 均 0 引用（仅 `docs/IMPROVEMENT_PLAN.md` §5.3 将其列为遗留项 `P3-6`；按约束未改动 `docs/IMPROVEMENT_PLAN.md`，在此记录 `P3-6` 已闭环处理）。
- **执行操作**：直接从工作区删除 `packaging/upload_release_asset.py`（未暂存，与本分支其他改动保持一致）。
- **阶段验证**：删除后立即运行 `uv run --frozen --offline pytest -m "not office" -q`，结果 **585 passed, 9 skipped, 2 deselected**。

### 8.2 Q4：下载来源与双源 Integrity 核对结果

所有 tarball 均在仓库外临时目录下载并解压，仅将所需文件复制入仓；三个包均通过 `registry.npmmirror.com` 与 `registry.npmjs.org` 双源元数据比对，两者返回的 `dist.integrity`（SHA-512）与 `dist.shasum`（SHA-1）完全一致，下载后的压缩包逐一校验通过：

| 上游包与版本 | 许可证 | 实际下载源与大小 | 双源核对结果 | `dist.integrity`（SHA-512）与 `dist.shasum`（SHA-1） |
| --- | --- | --- | --- | --- |
| `katex@0.16.11` | `MIT` | `https://registry.npmmirror.com/katex/-/katex-0.16.11.tgz`（1,475,583 B） | `npmmirror` 与 `npmjs` 一致，实测通过 | `sha512-RQrI8rlHY92OLf3rho/Ts8i/XvjgguEjOkO1BEXcU3N8BqPpSzBNwV/G0Ukr+P/l3ivvJUE/Fa/CwbS6HesGNQ==`<br>`shasum: 4bc84d5584f996abece5f01c6ad11304276a33f5` |
| `@fontsource-variable/inter@5.3.0` | `OFL-1.1` | `https://registry.npmmirror.com/@fontsource-variable/inter/-/inter-5.3.0.tgz`（1,885,281 B） | `npmmirror` 与 `npmjs` 一致，实测通过 | `sha512-OupL48va4JNofb97w6NYeF9S7W/kHNKM0Er8Dem5nqi4jeOLrVJDoE8tZEpnMJmtkvNbB1EIPPwHcdkF6b1oUA==`<br>`shasum: 351dd1e02dab63a6cf66d57ec36dcfd10c07f07b` |
| `@fontsource-variable/jetbrains-mono@5.3.0` | `OFL-1.1` | `https://registry.npmmirror.com/@fontsource-variable/jetbrains-mono/-/jetbrains-mono-5.3.0.tgz`（186,796 B） | `npmmirror` 与 `npmjs` 一致，实测通过 | `sha512-F32xpS2NsGYoQi2ADSkKTgpJj7ozajsGgDJ8woTnqjmIB+dxDIqImjl4pXZVEExu8UFZ2ndhmX18EBS/hdz3Lw==`<br>`shasum: 5738dedd3af40606b0d9b7626f4ba7c4586cb39b` |

> KaTeX 三核心文件官方 SHA-384 SRI 复验均匹配：`katex.min.js`（`sha384-7zkQWkzuo3B5mTepMUcHkMB5jZaolc2xDwL6VFqjFALcbeS9Ggm/Yr2r3Dy4lfFg`）、`katex.min.css`（`sha384-nB0miv6/jRmo5UMMR1wu3Gz6NLsoTkbqJghGIsx//Rlm+ZU03BU6SQNC66uf4l5+`）、`contrib/auto-render.min.js`（`sha384-43gviWU0YVjaDtb/GhzOouOXtZMP/7XUzwPTstBeZFe/+rCMvRwr4yROQP43s0Xk`）。

### 8.3 `src/lecture_analyzer/web/static/vendor/` 文件清单（31 个文件，总计 763,050 B / 745.17 KiB）

- `vendor/katex/`：24 个文件，**563,129 B（549.93 KiB）**（`katex.min.css` 的 20 条 `@font-face` 均以 `woff2` 排首位，仅保留 20 个 `.woff2`）
- `vendor/fonts/`：7 个文件，**199,921 B（195.24 KiB）**（4 个可变字体 `.woff2` + 2 份 OFL 1.1 LICENSE + 独立 `fonts.css`）

| 相对路径（`web/static/vendor/` 下） | 大小（B） | SHA-256 |
| --- | ---: | --- |
| `fonts/LICENSE-Inter.txt` | 4,477 | `3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345` |
| `fonts/LICENSE-JetBrainsMono.txt` | 4,524 | `403581b69dac5cff4079205e01c6b467e56af449ecbd7247693ddb1baafa005b` |
| `fonts/fonts.css` | 1,996 | `30bdc48b087a03d02b56a9da9cae3ce5322ab8777eb258f3b2846444c7409360` |
| `fonts/inter-latin-ext-wght-normal.woff2` | 85,068 | `34b9c504cab7a73e37b746343a449132e56cf7b5481af2cb81dc74dcff25c956` |
| `fonts/inter-latin-wght-normal.woff2` | 48,256 | `3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62` |
| `fonts/jetbrains-mono-latin-ext-wght-normal.woff2` | 15,196 | `79bfdab9ba467e26eea4122e6f2567e188dd8a09a8c730d501fc487c4ab99c6e` |
| `fonts/jetbrains-mono-latin-wght-normal.woff2` | 40,404 | `18be452724bfdc236c074ca94a249a7f41a86752c7d04ab258ce9ed5651f6a7e` |
| `katex/LICENSE` | 1,107 | `766ccc1f306c885aa45542a9846bbd0a505b27a0374f146778171c2254ce18e3` |
| `katex/contrib/auto-render.min.js` | 3,481 | `7b57d427ac6270677daf8d8380ded2cc73336f9149a167b8e1fe0d6ef66604ae` |
| `katex/fonts/KaTeX_AMS-Regular.woff2` | 28,076 | `0cdd387c9590a1a9f9794560022dbb59654a7d86f187aa0c81495ad42d3a7308` |
| `katex/fonts/KaTeX_Caligraphic-Bold.woff2` | 6,912 | `de7701e42cf1f4cf0b766c03fb27977207eee2f4fd5d76fa82188406da43ea4c` |
| `katex/fonts/KaTeX_Caligraphic-Regular.woff2` | 6,908 | `5d53e70ad607c2352162dec9e0923fb54ecdafaccbf604cd8dcf7d00facb989b` |
| `katex/fonts/KaTeX_Fraktur-Bold.woff2` | 11,348 | `74444efd593c005e3f4573b44524704c0af0a937fe911cca9e94068d0d140d3f` |
| `katex/fonts/KaTeX_Fraktur-Regular.woff2` | 11,316 | `51814d270d06ff0255dba0799994fa4d8c84d11f09951d47595f4abb1f3602dc` |
| `katex/fonts/KaTeX_Main-Bold.woff2` | 25,324 | `0f60d1b897938ec918c8ce073092411baf9438f6739465693ff18b0f9d20b021` |
| `katex/fonts/KaTeX_Main-BoldItalic.woff2` | 16,780 | `99cd42a3c072d918f2f44984a807cf7aa16e13545fd0875fc07c6c65f99e715b` |
| `katex/fonts/KaTeX_Main-Italic.woff2` | 16,988 | `97479ca6cce906abc961ecac96faa5f9ca2e61b8e7670d475826bcdee9a7c267` |
| `katex/fonts/KaTeX_Main-Regular.woff2` | 26,272 | `c2342cd8b869e01752a9321dc17213fc40d4d04c79688c1d43f2cf316abd7866` |
| `katex/fonts/KaTeX_Math-BoldItalic.woff2` | 16,400 | `dc47344dbb6cb5b655c8460d561f4df5f501b90c804ad3c6cec65fe322351ab1` |
| `katex/fonts/KaTeX_Math-Italic.woff2` | 16,440 | `7af58c5ec8f132a2ddde9027c6d7814decce4d3b822a11192a42a20e2e973264` |
| `katex/fonts/KaTeX_SansSerif-Bold.woff2` | 12,216 | `e99ae51144bf1232efcc1bfe5add36262c6866b0faab24fa75740e1b98577a62` |
| `katex/fonts/KaTeX_SansSerif-Italic.woff2` | 12,028 | `00b26ac825e2095056396e0553b8ac26d3f8ad158c3826e28b4c45b385c4714a` |
| `katex/fonts/KaTeX_SansSerif-Regular.woff2` | 10,344 | `68e8c73ef42afd3ccec58bf0fba302cce448938e7fc020a5e31f8a952eee1342` |
| `katex/fonts/KaTeX_Script-Regular.woff2` | 9,644 | `036d4e95149b69ff9bcc0cd55771efeb25ffa3947293e69acd78d5ac328c684b` |
| `katex/fonts/KaTeX_Size1-Regular.woff2` | 5,468 | `6b47c40166b6dbe21a5dfca7718413f2147fd2399be1ba605d8ad39cedf25dfe` |
| `katex/fonts/KaTeX_Size2-Regular.woff2` | 5,208 | `d04c54219f9eaec6d4d4fd42dfb28785975a4794d6b2fc71e566b9cd6db842dd` |
| `katex/fonts/KaTeX_Size3-Regular.woff2` | 3,624 | `73d591271b1604960cb10bb90fee021670af7297017e0e98480b332d11f51995` |
| `katex/fonts/KaTeX_Size4-Regular.woff2` | 4,928 | `a4af7d414440a1c1790825cfb700cf9cf43b0f2c4b04f0ebc523011ad9853ec0` |
| `katex/fonts/KaTeX_Typewriter-Regular.woff2` | 13,568 | `71d517d67827787cfabdf186914cc3358eda539e37931941f2b2fd4a21f68c0b` |
| `katex/katex.min.css` | 23,335 | `717bc9ae7853b61f0f76455dddf0ecd4f527a783f42de2ac24684899c1c46258` |
| `katex/katex.min.js` | 275,414 | `e6bfe5deebd4c7ccd272055bab63bd3ab2c73b907b6e6a22d352740a81381fd4` |

### 8.4 改动文件与新增测试

- **删除（1 个）**：`packaging/upload_release_asset.py`（Q3）。
- **新增（33 个）**：
  - `src/lecture_analyzer/web/static/vendor/` 下全部 31 个文件（KaTeX 24 个 + 西文字体 7 个）；
  - `.gitattributes`（限定 `src/lecture_analyzer/web/static/vendor/** -text`，防止 Windows `core.autocrlf` 改写 `katex.min.css` 等文件换行符破坏完整性校验）；
  - `tests/test_round3_q4_offline_assets.py`（6 项测试：Q3 删除核验、31 个 vendor 文件齐全与 SHA-256/SHA-384 校验及样式零外链、书架/新建课程/课程/课程设置/讲阅读页/总复习/考前报告/问答/资料/设置/首次欢迎/任务列表/任务详情/404 错误页/`setup.html` 零外部资源链接与 KaTeX 顺序、全部 31 个 `/static/vendor/...` 返回 200 及正确 Content-Type、`_static_version()` 递归感知 vendor 子目录变更且启动仅计算一次、`packaging/notices.py` 包含三项新增许可声明）。
- **修改（8 个）**：
  - `src/lecture_analyzer/web/templates/_katex.html`：改为本地 `/static/vendor/katex/...?v={{ static_version }}`，保持脚本顺序、`defer` 与 `onload="renderMath()"` 不变；
  - `src/lecture_analyzer/web/templates/base.html`：彻底删除 Google Fonts 的 `preconnect`、非阻塞 `<link>` 与 `<noscript>`，在 `style.css` 之前引入本地 `/static/vendor/fonts/fonts.css?v={{ static_version }}`；
  - `src/lecture_analyzer/web/static/style.css`：按决策文档调整六套主题的西文/中文字体回退栈（不改动配色与布局；不写 `@font-face` 或 `url(...)`，确保 `setup.html` 内联 `style.css` 无坏链）；
  - `src/lecture_analyzer/web/static/reader.js`：`window.renderMath` 增加幂等守卫与 `DOMContentLoaded` 兜底，更新离线说明注释（`node --check` 退出码 0）；
  - `src/lecture_analyzer/web/app.py`：模块级注册 `mimetypes.add_type("font/woff2", ".woff2")`（修正 Windows 下 Python 默认不识别 `.woff2` 的问题）；`_static_version()` 改为 `rglob("*")` 递归扫描并仍仅在 `create_app()` 启动时计算一次；
  - `packaging/notices.py`：`HEADER` 补充 KaTeX 0.16.11（MIT）、Inter 5.3.0（SIL OFL 1.1）、JetBrains Mono 5.3.0（SIL OFL 1.1）及对应许可证路径；
  - `docs/DESIGN.md`：同步第 9 节离线 KaTeX 与西文字体说明；
  - `tests/test_round3_b1_4.py`：同步 `test_b1_4_non_blocking_fonts_katex_macro_and_print_purification` 中关于外链字体与 KaTeX 的断言为 Q4 离线内置后的行为。

### 8.5 Wheel 打包与最终验证结果

- **Wheel 离线构建校验**：`uv build --wheel --offline` 产出 `lecture_analyzer-0.3.5-py3-none-any.whl`（输出至仓库外临时目录，总计 **160 个条目**，较改动前 129 条目净增 31 条），校验全部 31 个 `lecture_analyzer/web/static/vendor/...` 条目完整包含且逐文件 SHA-256 与工作区完全一致，同时保留 `lecture_analyzer/config.example.toml`。核实 `pyproject.toml`（`packages = ["src/lecture_analyzer"]`）、`packaging/build.ps1`（从 wheel 安装到 `runtime` 并运行 `notices.py`）及 `packaging/installer.iss`（`recursesubdirs` 打包全部目录）均无需额外白名单即可完整打入安装包。
- **第三方声明生成校验**：实测运行 `packaging/notices.py` 生成的 `THIRD-PARTY-NOTICES.txt` 已完整包含 KaTeX（MIT）、Inter（SIL OFL 1.1）、JetBrains Mono（SIL OFL 1.1）三条声明及各自许可证路径。
- **全量单元测试**（`uv run --frozen --offline pytest -m "not office" -q`）：**591 passed, 9 skipped, 2 deselected**（基线 585 passed → 新增 6 个 Q3/Q4 离线资源与打包测试，全部通过）。

---

## 九、四项决策执行记录（Q2）

> 执行依据：`work/decisions/ROUND3_DECISIONS.md` Q2 方案 A（`pypdfium2>=4.30` + `pillow>=11.0` 替换 `PyMuPDF`，保持 MIT）  
> 执行状态：**停在第 2 步（依赖与 `uv.lock` 锁定）**。已完成第 1 步（在删除 PyMuPDF 前生成 9 份自包含测试夹具并完成完整 A/B 对比与 200 页压测）；第 2 步因本机无法连通官方 PyPI（`https://pypi.org/simple`）与 PyTorch 源（`https://download.pytorch.org/whl/cu130`），且本机 uv 缓存仅在清华/阿里云镜像槽位存有 `pypdfium2` / `pillow`、官方 PyPI 缓存槽位缺少其索引与 wheel，按规程执行 `git checkout -- uv.lock pyproject.toml` 放弃并恢复依赖文件，停止后续代码/许可证/测试替换，待网络可访问官方 PyPI 时继续执行第 2–5 步。

### 9.1 测试夹具清单（`tests/fixtures/pdf/`）

利用 `.venv` 中现有 `PyMuPDF 1.28.2` 生成 9 份自包含测试夹具，全部使用 PDF 标准内置字体（`china-s` / `korea` / `helv`），**不依赖任何 Windows/系统字体路径**，单文件最大 `5.53 KB`（远低于 50 KB 上限），合计 `18,623 B`（`18.19 KB`）：

| 夹具文件名 | 大小（B / KB） | 覆盖场景 |
| --- | ---: | --- |
| `zh_text.pdf` | 2,438 B（2.38 KB） | 中文多行文本与自动换行段落（内置 `china-s`）、全角/半角标点、数字与公式混排 |
| `ko_text.pdf` | 2,204 B（2.15 KB） | 韩文多行文本与自动换行段落（内置 `korea`）及英文术语混排 |
| `en_text.pdf` | 1,819 B（1.78 KB） | 英文多行文本与自动换行段落（内置 `helv`）、公式符号与标点 |
| `embedded_image.pdf` | 4,157 B（4.06 KB） | 中文说明文字 + 直接嵌入 200×100 PNG 图片 |
| `form_xobject_image.pdf` | 5,085 B（4.97 KB） | 图片位于嵌套 Form XObject 内部（经两次 `show_pdf_page` 包装，图片位于深度 level 4） |
| `blank_page.pdf` | 518 B（0.51 KB） | 空白页（612×792 pt，无文字、无图片） |
| `huge_page.pdf` | 851 B（0.83 KB） | PDF 最大尺寸超大页（14400×14400 pt，含定位英文文本，验证预夹紧缩放防 OOM） |
| `multipage.pdf` | 5,659 B（5.53 KB） | 4 页混合文档（P1 中文纯文、P2 韩文+嵌图、P3 英文纯文、P4 空白页） |
| `corrupt.pdf` | 70 B（0.07 KB） | 截断/损坏的 PDF 字节流（无有效对象与 xref/EOF，确保两套引擎均拒绝打开） |

### 9.2 A/B 对比结果（`PyMuPDF 1.28.2` vs `pypdfium2 5.15.2` + `Pillow 13.0.0`）

对比脚本置于仓库外临时目录，分别在独立进程中以 `.venv`（`PyMuPDF 1.28.2`）与临时环境（`uv run --no-project --python 3.12 --with "pypdfium2>=4.30" --with "pillow>=11.0"`，不修改项目依赖）执行等价 `iter_pages` 逻辑（默认 `dpi=110`、`max_side=2000`；超大页额外测 `max_side=1600`）：

#### 1）逐夹具对比表

| 夹具（页） | 抽字差异（规范化空白后字符差异数 / 差异类型） | `has_images`（旧 vs 新） | 渲染 PNG 尺寸（旧 vs 新） | 结论 |
| --- | --- | --- | --- | --- |
| `zh_text.pdf` (P1) | `0`（原始输出仅存在 `\r\n` vs `\n` 换行符差异，统一 `\r\n -> \n` 后逐字完全一致） | `False` vs `False` | `(910, 1287)` vs `(910, 1287)` | 完全一致 |
| `ko_text.pdf` (P1) | `0`（同上，统一换行符后逐字完全一致） | `False` vs `False` | `(910, 1287)` vs `(910, 1287)` | 完全一致 |
| `en_text.pdf` (P1) | `0`（同上，统一换行符后逐字完全一致） | `False` vs `False` | `(935, 1210)` vs `(935, 1210)` | 完全一致 |
| `embedded_image.pdf` (P1) | `0`（逐字完全一致） | `True` vs `True` | `(935, 1210)` vs `(935, 1210)` | 完全一致 |
| `form_xobject_image.pdf` (P1) | `0`（逐字完全一致） | `True` vs `True`（**注 1**） | `(935, 1210)` vs `(935, 1210)` | 调整 `max_depth=15` 后完全一致 |
| `blank_page.pdf` (P1) | `0`（均为空字符串 `""`） | `False` vs `False` | `(935, 1210)` vs `(935, 1210)` | 完全一致 |
| `huge_page.pdf` (P1) | `0`（逐字完全一致） | `False` vs `False` | `max_side=2000`: `(2000, 2000)` vs `(2000, 2000)`<br>`max_side=1600`: `(1600, 1600)` vs `(1600, 1600)` | 完全一致，预夹紧缩放无 OOM |
| `multipage.pdf` (P1–P4) | P1–P4 均为 `0`（统一换行符后逐字完全一致） | P1 `False`、P2 `True`、P3 `False`、P4 `False`（4 页全一致） | P1/P2 `(910, 1287)`、P3/P4 `(935, 1210)`（4 页全一致） | 完全一致 |
| `corrupt.pdf` | 旧引擎抛 `FileDataError`；新引擎抛 `PdfiumError`（均拒绝打开） | N/A | N/A | 后续实现中统一包装为 `DocumentError` 并保持内存打开不锁句柄 |

#### 2）关键技术发现与下游影响评估

- **抽字差异类型与下游影响**：
  - 唯一观测到的差异是 **`pypdfium2` 的 `get_text_bounded()` 原生返回 `\r\n` 换行符**，而 `PyMuPDF` 返回 `\n`。
  - 在抽字后执行 `.replace("\r\n", "\n").replace("\r", "\n").strip()` 后，全部 8 份有效夹具及 200 页压测文档**逐字完全一致（`char_diff = 0`）**，**无空格漂移、无全角半角变化、无字符缺失、无乱码**。
  - **下游影响判断**：对页面摘要（`pipeline/page_digest.py`）、课件匹配（`pipeline/slides.py`）和问答附件（`qa_attachments.py`）**零负面影响**；后续正式替换必须在 `documents.py` 的统一抽字函数中保留 `\r\n` / `\r` 规范化。
- **注 1（重要发现：`Form XObject` 嵌套深度）**：
  - 决策文档 2.5 节原建议 `page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_IMAGE,), max_depth=4)`。在 `form_xobject_image.pdf` 实测中，通过两层 `show_pdf_page` 生成的 PDF 含 4 层 Form XObject 包装（level 0–3），图像对象位于 `level=4`，导致 `max_depth=4` 返回 **`False`（漏检）**。
  - 核查 `pypdfium2` 源码 `PdfPage.get_objects` 确认其内置默认递归深度即为 `max_depth=15`（`level < max_depth - 1`），且搭配 `any(True for ...)` 命中首张图立即短路。改为 `max_depth=15` 后，`form_xobject_image.pdf` 正确检出 `True`（`depth1=False`、`depth4=False`、`depth15=True`），与 PyMuPDF 100% 一致。后续实施应采用 `max_depth=15`。

#### 3）200 页长文档基准测试（仓库外临时生成 `long_200pages.pdf`，`129.34 KB`，中/韩/英混排、每 5 页嵌图）

| 指标 | 旧实现（`PyMuPDF 1.28.2`） | 新实现（`pypdfium2 5.15.2` + `Pillow 13.0.0`） | 对比变化 |
| --- | ---: | ---: | --- |
| 总耗时（200 页抽字 + 检图 + 110 DPI 渲染 PNG） | `5.297 s` | **`2.470 s`** | **快 53.4%（约 2.14×）** |
| 进程峰值 WorkingSet（Win32 `GetProcessMemoryInfo`） | `71.23 MB` | **`61.28 MB`** | **峰值降低 9.95 MB** |
| 处理前 / 处理后 WorkingSet（释放校验） | `49.56 MB` → `49.91 MB`（+0.35 MB） | `31.91 MB` → `31.99 MB`（**+0.08 MB**） | 显式 `close()` 有效，无原生内存泄漏 |
| Python 堆 `tracemalloc` 峰值 | `0.313 MB` | `7.029 MB` | 单页 PIL/PNG 瞬态缓冲，随页释放 |
| 200 页逐页核对（抽字 / `has_images` / PNG 尺寸） | 基线 | `0` / `0` / `0` 差异 | 200 页 100% 一致 |

### 9.3 依赖锁定与 `uv.lock` 处理记录（中止原因）

按既定顺序修改 `pyproject.toml`（`"pymupdf"` → `"pypdfium2>=4.30"`、`"pillow>=11.0"`）并依次尝试锁定 `uv.lock`：

1. **官方 PyPI 直连（`UV_HTTP_TIMEOUT=60`，重试 3 次 `uv lock`）**：全部失败。
   - 第 1 次：`Failed to fetch: https://pypi.org/simple/tomlkit/ — client error (Connect): operation timed out`（35.6s）
   - 第 2 次：`Failed to fetch: https://pypi.org/simple/pillow/ — client error (Connect): operation timed out`（45.4s）
   - 第 3 次：`Failed to fetch: https://pypi.org/simple/pywin32/ — client error (Connect): operation timed out`（44.9s）
   - 另经 `curl.exe` 独立复核，`https://pypi.org/simple/pypdfium2/`、`https://pypi.org/simple/pillow/` 与 `https://download.pytorch.org/whl/cu130/torchaudio/` 均在 0.7–0.9s 内返回 `curl: (35) Recv failure: Connection was reset`。
2. **离线缓存锁定（`uv lock --offline`）**：失败。
   - 报错：`Because pillow was not found in the cache and your project depends on pillow>=11.0, we can conclude that your project's requirements are unsatisfiable.`
   - 核查本机 uv 缓存（`%LOCALAPPDATA%\uv\cache`）：官方 PyPI 槽位（`simple-v20\pypi\`、`wheels-v6\pypi\`）确无 `pillow` / `pypdfium2` 的索引元数据与 wheel（仅有 0 字节 `.lock` 文件）；本机缓存中已有的 `pypdfium2 5.15.2`（`py3-none-win_amd64`）与 `pillow 13.0.0`（`cp312-cp312-win_amd64`）位于清华镜像槽位 `index\46901b1a4cb2cba0\`（`https://pypi.tuna.tsinghua.edu.cn/simple`），`pillow 12.3.0`（`cp314-cp314-win_amd64`）位于阿里云镜像槽位 `index\3ba65c4f41aac3a1\`（`https://mirrors.aliyun.com/pypi/simple`）。由于 `uv` 按索引 URL 隔离缓存，面向官方源执行 `uv lock --offline` 不会复用镜像槽位中的包。
3. **镜像兜底尝试（`UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple`）**：联网与离线均失败且不合规。
   - 联网 `uv lock`：因 `[tool.uv.sources]` 中的显式 PyTorch 源超时而失败：`Failed to fetch: https://download.pytorch.org/whl/cu130/torchaudio/ — operation timed out`（43.7s）；
   - 离线 `uv lock --offline`（在仓库外隔离副本实测）：报错 `Because there is no version of cuda-toolkit[cublas]==13.0.2 and torch==2.11.0+cu130 depends on cuda-toolkit[cublas]==13.0.2`（镜像缓存槽位缺少 `cuda-toolkit` 元数据）；
   - 且即使完成锁定，该方式也会将非官方镜像 registry 地址写入 `uv.lock`，不符合「`uv.lock` 仅允许 `https://pypi.org/simple`（及已有显式 PyTorch 源）」的硬约束。
4. **恢复操作**：立即执行 `git checkout -- uv.lock pyproject.toml`，确认 `git diff pyproject.toml uv.lock` 为空，`.venv` 未被改动（仍保留原锁定环境与 `pymupdf 1.28.2`），并按规程停止 Q2 后续步骤（代码替换、`notices.py`、文档与 Q2 回归测试均未改动）。

### 9.4 改动文件、新增测试与安装包体积变化估算

- **本轮留存文件**：
  - 新增 `tests/fixtures/pdf/` 下 9 份自包含测试夹具 PDF（总计 18.19 KB，已通过 PyMuPDF vs pypdfium2 A/B 验证，供网络恢复后直接复用）；
  - 更新 `docs/IMPROVEMENT_PLAN_ROUND3.md`（追加本节执行记录）。
- **已恢复 / 未改动项**：`pyproject.toml`、`uv.lock` 已用 `git checkout --` 恢复原状；`src/lecture_analyzer/documents.py`、`src/lecture_analyzer/qa_attachments.py`、`packaging/make_icon.py`、`packaging/notices.py`、`README.md`、`docs/DESIGN.md` 及既有测试文件均未修改；`tests/test_round3_q2_pdf_engine.py` 待完成依赖锁定后创建。
- **安装包体积变化估算（基于本机实测字节）**：
  - 移除 `pymupdf 1.28.2`：`win_amd64` wheel **18.91 MiB**（`19,826,532 B`），解压安装体积 **48.10 MiB**（`50,439,042 B`，122 个文件）。
  - 引入 `pypdfium2 5.15.2` + `pillow 13.0.0`（零额外传递依赖）：`win_amd64` wheel 合计 **10.9 MiB**（`4.0 + 6.9 MiB`），解压安装体积合计 **22.34 MiB**（`8.14 + 14.20 MiB`）。
  - **净变化估算**：程序目录 `runtime\Lib\site-packages` 预计净瘦身 **约 25.76 MiB（~27.0 MB）**，压缩 wheel 净减少 **约 8.0 MiB**，Inno Setup（LZMA2）最终安装包预计净瘦身 **约 7–10 MiB**（同时彻底消除 AGPL-3.0 依赖及 84 MiB 上游源码托管义务）。

### 9.5 恢复后基线验证结果

- **全量单元测试**（`uv run --frozen --offline pytest -m "not office" -q`）：恢复依赖文件后重跑确认保持基线 **591 passed, 9 skipped, 2 deselected**，工作区无破坏。
