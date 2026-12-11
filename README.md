# lecture-analyzer

课程录音分析与考点预测工具，个人本地使用。任何课程都能用：放进录音录像、课件（PPT、PDF 等）和复习资料（往年真题、模拟题、复习提纲……），任何授课语言都能用，分析与笔记一律用中文输出。

- 把老师上课的录像/录音转写成带时间戳的文字，自动把课件匹配到各讲，整理每节课的结构化笔记
- 分析新课时自动带入前几节课的记忆（知识点树 + 历史笔记），而不是把原始音视频塞进上下文
- 考前综合课堂内容、课件和模拟题等资料，给出"带证据的考点优先级"：每条结论都能追溯到"第几讲 + 时间点 + 原话"、"哪份课件第几页"或"哪份资料第几题"
- 模型层统一接口：Claude、Gemini、GPT 和国产模型（DeepSeek、通义千问、Kimi、GLM 等）都能接，每一步可以分别指定模型

> 当前进度：**M4**。做成了双击就能用的桌面程序（安装包 setup.exe，自带 Python、PyTorch 和本地语音识别）：建课、加讲、处理、导入资料、设置模型和密钥都在界面里完成；新增按课程的连续问答（回答附出处）；后台任务改为独立进程，可以取消；韩语、英语等外语授课的课程用原文理解、用中文总结；分析结果（笔记、课程记忆、总复习、考前报告、问答）一律用中文；考前报告直接列出考点和要点，不写推断过程。M1–M3 的内容见 `docs/`。

## 安装版（推荐）

1. 运行 `LectureAnalyzer-Setup-<版本>.exe`。按当前用户安装，不需要管理员；没有代码签名，Windows 可能提示"已保护你的电脑"，点「更多信息」→「仍要运行」。
2. 打开「课程书架」。第一次启动选择书库文件夹：新建（默认"文档\课程书架"），或选以前用过的书库文件夹（里面有 `config.toml`）。
3. 新建的书库会打开设置页：填写各模型的型号和密钥（走中转站时再填接口地址），点「测试连接」。密钥保存在 Windows 凭据管理器里，只有当前 Windows 账号能读取，页面上不会显示。
4. 回到书架：新建课程（勾选老师讲课用的语言：中文、韩语、英语、日语，或填其他语言代码）→ 添加一讲（选录音录像，一讲分几个文件时按顺序选）→ 处理。第一讲转写完会先分析这门课的**考试方案**（考核方式、题型分值、老师规定的答题要求），停在课程页等你核对、修改、确认；之后的笔记、总复习和考前报告都按它来分析（也可以先填写老师的考试说明，或跳过）。处理在后台进行，左侧导航栏的「任务」和底部状态栏显示进度，每个任务可以暂停、继续、取消，失败或取消的任务可以一键重试（已完成的步骤不重做）；任务页顶部有「全部暂停 / 全部继续 / 全部重试」。
5. 转写方案默认是「自动」：按课程的授课语言用本地模型（只有中文用 Paraformer，韩语、英语等用 Qwen3-ASR）。模型（中文约 2GB、Qwen3-ASR 约 4GB）第一次用到时自动下载，也可以在设置页提前下载。有能听音频的大模型（如 Gemini）时，建议在设置页把转写方案改成大模型转写：更准，也不占显卡。

**界面和主题**：界面是"工作台"布局：最左边一列窄导航栏（书架，进入课程后有课程、复习、提问，还有任务，底部是侧栏开关、主题和设置），接着是侧栏（当前页面的目录：书架首页列出课程，课程页列出讲次、课程资料、考试方案、考前分析、知识点体系，讲的阅读页列出本讲的大纲和各知识点），中间是内容，右边是详情栏（书架首页显示选中课程的概况，课程页显示选中那一讲的处理流程，阅读页是播放器、带考点信号和知识点时段的时间轴、跟随播放的转写），最下面一行状态栏显示正在进行的后台任务。

六种主题：纸墨 · 书房（默认）、云母 · Windows 11、素白 · 荧光笔、书院 · 墨绿金、夜读 · 深色台灯、极光 · 毛玻璃。点导航栏的「主题」或状态栏右下角切换，设置页的「外观」有六张预览卡片；还可以打开"系统深色模式时用「夜读」"（默认开），"毛玻璃效果"只影响极光主题、电脑较慢时可以关掉。选择记在本机，下次打开照样生效。

- 需要 Windows 10/11（64 位）和 Microsoft Edge WebView2 运行时（Windows 11 自带；没有时书架会改用浏览器打开，并提示下载地址）。本地转写需要 NVIDIA 显卡，没有显卡时自动改用 CPU（很慢）。
- 命令行：开始菜单里的「课程书架命令行」，命令与下面的源码版相同（`lec models`、`lec run 课程名`……）。
- 卸载不会删除书库文件夹；重新安装后选同一个文件夹即可。

## 从源码运行：环境要求

- Windows 10/11，Python 由 [uv](https://docs.astral.sh/uv/) 管理（项目固定 Python 3.12）
- 本地转写需要 NVIDIA 显卡（6GB 显存可用）；没有显卡可以改用大模型转写
- 导入 PPTX/DOCX 需要本机安装 Microsoft Office（转 PDF 用）；PDF、图片、文本不需要
- 导入 rar、7z 压缩包需要本机装有 7-Zip 或 WinRAR；zip 不需要
- 不需要单独安装 ffmpeg（使用 imageio-ffmpeg 自带的版本）

## 安装与配置

```bash
uv sync                      # 基础依赖
uv sync --extra asr          # 本地语音识别（PyTorch CUDA 版 + FunASR，约 3GB）
copy config.example.toml config.toml
copy .env.example .env       # 填入要用的模型密钥；.env 和 config.toml 不会被提交
uv run lec models            # 查看模型档案、能力和状态
uv run lec models --ping     # 给已配置的模型各发一个最小请求，检查密钥和端点
uv run lec models --remote gemini   # 列出服务端可用型号，用来填写 config.toml
```

## 使用流程

一门课是一本书，一讲是书里的一章；一讲可以由多节录音录像组成，处理时合并成一讲。

```bash
# 1. 建课程（一本书）：学科、授课语言（ISO 639 代码，任何语言都可以）；可附上课程提示词。笔记和分析一律用中文
uv run lec course add 示例课程 --subject 计算机 --teaching zh
uv run lec course add 示例课程-外语 --subject 语言学 --teaching ko --interpreted-to zh   # 外语授课、现场翻译成中文
uv run lec course add Biology --subject Biology --teaching en,fr                         # 老师混用多种语言
uv run lec course set 示例课程 --instructions-file "D:\资料\课程提示词.txt"

# 2. 课件：分析开始前必须先选择是否提供课件。提供了就导入，处理时自动匹配到各讲；没有就声明不提供
uv run lec material add 示例课程 "D:\课件\课件.zip" --kind slides     # 文件、文件夹、zip/rar/7z 都可以
uv run lec course set 示例课程-无课件 --no-slides

# 3. 加讲：原始音视频不会被复制，只记录路径；一讲有多节就重复 --media
uv run lec lecture add 示例课程 --seq 1 --media "D:\录课\第1讲.m4a"
uv run lec lecture add 示例课程 --seq 2 --media 第2讲-1.mp4 --media 第2讲-2.mp4
uv run lec lecture add-part 示例课程 2 --media 第2讲-3.mp4    # 追加一节，已转写的节不会重新转写

# 4. 处理：抽音频 → 转写 → 匹配课件 → 整理笔记 → 校验原话 → 整合课程记忆 → 上架，中断后再运行会接着做
uv run lec run 示例课程              # 按讲次依次处理所有没完成的讲
uv run lec lecture pages 示例课程 1 --pages "1:1-30"   # 自动匹配不准时手动指定（资料编号:起止页）
uv run lec run 示例课程 2 --force extract --model gemini   # 换个模型重新整理笔记（依赖它的步骤自动重跑）
uv run lec rebuild 示例课程 --from 2  # 从第 2 讲起重新整合课程记忆（前面的讲直接重放已有结果）

# 5. 复习资料：往年真题、模拟题、习题、复习提纲、考试通知，导入后拆成题目并对应到课程知识点
uv run lec material add 示例课程 "D:\资料\期中模拟题.pdf" --kind mock_exam
uv run lec material list 示例课程

# 6. 总复习与考前报告
uv run lec review 示例课程                              # 按章节生成复习讲义，内容没变的章节不会重复生成
uv run lec report 示例课程 --models claude,gemini       # 多个模型分别排名后取共识，列出考点和要点
uv run lec report 示例课程 --lectures 1,2 --materials 1   # 只分析部分讲和部分资料

# 7. 打开书架：桌面窗口（与安装版相同），或在浏览器里打开（没有原生的选文件对话框，手动粘贴完整路径）
uv run lec desktop
uv run lec serve

# 其他
uv run lec lecture list                       # 各讲的处理进度
uv run lec lecture move 课程A 3 --to 课程B     # 把放错课程的一讲移过去
uv run lec cost                               # 按步骤和模型汇总 token 用量与估算费用
```

**课程记忆**：每处理完一讲，模型把它的知识点归并进整门课的知识点体系（按章节分组），并找出与前几讲的联系（例如老师回顾上次的内容）。阅读页会显示"与前几讲的联系"，点击就跳到前一讲对应的时间点。前面某一讲重新处理后，后面的讲会标记为"课程记忆待更新"，`lec rebuild` 或再次 `lec run` 时自动更新。

**总复习**：同一页顶部切换两种模式。**重点知识点**（默认）按章节把各讲的讲解合并成结构清晰、按星级详略的复习要点（★★★ 详细展开机制、条件、数值与课堂举例，★ 只写 1–3 句结论）；老师原话和出处由程序从已核对的考点信号里填入，重要程度（★★★ 提示考试或明确划重点，或出现在往年真题、模拟题、复习提纲里 / ★★ 强调、易错或多次讲到 / ★ 一般 / 不考）由程序计算，不靠模型打分，默认展开 ★★ 及以上。**按题型**按考试方案里的题型（没有方案时按选择题、填空题、名词解释、简答题、论述题、计算题）分组，每种题型下列出适合出成这种题的知识点，按该题型的答题方式整理，并附上方案里的分值和答题要求；每个知识点只归 1–2 种题型，每种题型的主力最多 30 个（★★ 及以上，不足 10 个时从 ★ 里补足），其余候选折叠在题型末尾。两种模式各自生成、互不影响，`--mode points|types|both` 默认 `points`，按题型内容需要在该模式下点「生成按题型复习」才会调用模型。按题型页通过顶部页签一次只看一种题型（方便专攻与单题型打印，下载 Markdown 仍含全部题型）；点生成前会显示调用次数、输入字数和参考费用预估，并支持先点「生成本章」「生成本题型」或「仅自动归类」试看效果后再全量生成。页面把生成 / 重写 / 删除按钮收进折叠的「管理复习讲义」，正文只留内容和温和的状态提示；旧版本生成的讲义材料没变时标为「可用新格式重写」而不是「待更新」，不会被报告偷偷重写，想要新风格时自己点一下重写。老师原话这类依据默认不显示，点顶栏的「显示依据」才出现，导出的 `.md` 与 `.docx` 里一律没有；Word 版与 Markdown 版是同一份正文，公式转成可读文本（`$10^{-3}$` → `10⁻³`、`$\mu\text{m}$` → `μm`），不会露出 `$`。

**课件匹配**：导入的课件和教材先逐页识别（按页缓存，中断后接着做）；处理每一讲时，模型根据全部页面的目录和这一讲的转写找出讲到的页，程序校验页码、补上中间被跳过的几页。课件和授课语言不同也能匹配。之后再导入课件，只重新匹配和整理笔记，不重新转写。

**外语授课的课程**：老师讲韩语、英语等外语时，转写、课件和资料都保留原文，模型直接读原文理解，再用中文总结。笔记、知识点名称、课程记忆、总复习、考前报告和问答一律用中文，不在括号里附外语原词（DNA、PCR 这类通用缩写照常用）；外语原词只在后台作为知识点别名，用来对上外语出的考题。老师的原话先显示中文意思，原文收起，点开可核对；现场翻译只用来帮助理解，以老师的原话为准。

**问答**：在课程页点「提问」，可以连续追问、限定某一讲，也可以随问题拖入图片、PDF、Word、PPT、文本等附件（从微信、QQ、资源管理器直接拖到页面即可；附件只在本地暂存、用于这一次提问）。程序先找出相关的知识点，整理好带编号的证据（笔记要点、转写片段、老师原话、资料题目、课件页、例题，以及学生附件），再由模型用中文回答（用外语提问也一样）；回答里的出处可以点击，原话跳到录音对应的时间点，课件页弹出页面图片。课程内容里没有的，回答会直接说明。回答里的引用编号、出处清单、模型名属于依据，默认不显示（点顶栏「显示依据」才出现）；下载的 Markdown / Word 默认就是干净的版本，不带引用编号与出处清单。

**考前报告**：直接列出判断后的知识点本身。判断在后台进行：程序先按课堂信号、资料题目和讲解时长给每个知识点打参考分（权重可在 `[scoring]` 里调），整理好带编号的证据；每个模型分别排出最可能考的考点，程序用 Borda 计数取共识，并截断到 `[report] top_n` 个。报告按可能考到的程度列出考点，每个只有名称、星级、可能题型和总复习里的完整要点（名称本身就是到课程页的链接）；不写理由、分数和推断过程。生成时还会把要点提炼成 3–4 条考前速记：顶栏最右的「详细｜速记」整页切换（默认看详细要点），速记一两眼就能扫完，不列易错点。老师原话和资料命中只在打开「显示依据」时就地显示，模型名与技术提示收在「关于本报告」里；方案里的题数和分值都没写时不画满是「未提及」的表格，压成一行题型条。报告可以打印成 PDF，Word 与 Markdown 都能下载详细版、速记版或「速记 + 详细」三种（三种内容互不覆盖，公式在 Word 里转成可读文本），也可以删除。

每门课还会导出到 `data/books/<课程>/`：`book.json`（整本书：目录、知识点体系、跨讲联系、总复习、资料、报告）、`课程总览.md`、`总复习.md`、`考前报告-时间.md`（生成过按题型复习时还有 `总复习-按题型.md`），以及每讲一个文件夹（`lecture.json` 和可以直接用 Obsidian 或 Typora 阅读的 `笔记.md`）。

用大模型转写长课时，音频每 10 分钟一片、结果逐片缓存，中断后重跑不会重复请求。某一片被上游拦截（返回空结果）时自动对半切开重试；切到 2.5 分钟仍被拦截的片段，先换用 `[asr] llm_alternates` 里的其他型号，还不行再用本地模型补转（`[asr] fallback`），处理记录会注明补转了哪些区间。之后想让这些区间重新交给大模型，运行 `lec run 课程 讲次 --force transcribe`：已转写好的片段直接复用，只重试缺的部分。

## 密钥

密钥优先从 Windows 凭据管理器读取（在设置页保存），没有时用环境变量或 `.env`；命令行和书架用的是同一份。设置页有「把 .env 里的密钥移到凭据管理器」，点了之后 `.env` 里的明文密钥会被清空。

## 使用中转站

在设置页填写，或在 `.env` 里填写接口地址和各接口的型号，填了的值会覆盖 `config.toml` 和系统环境变量里的同名设置：

```
ANTHROPIC_BASE_URL=https://你的中转站/
GEMINI_BASE_URL=https://你的中转站/v1     # gemini 档案默认走 OpenAI 兼容格式，也要以 /v1 结尾
OPENAI_BASE_URL=https://你的中转站/v1     # OpenAI 兼容接口要以 /v1 结尾
CLAUDE_MODEL=claude-opus-5-5
GEMINI_MODEL=…
GPT_MODEL=…
```

同一个中转地址可以请求所有模型，靠型号区分。`uv run lec models` 会列出每个档案实际使用的型号和地址，`uv run lec models --remote <档案名>` 可以查询中转站提供的型号。

中转站前面有 Cloudflare 时，耗时长的请求可能因为 120 秒内没有响应而失败（524）。OpenAI 兼容接口的档案可以打开流式请求：

```toml
[models.gemini.options]
stream = true
```

## 新增模型

- **同一接入方式下的新模型**（如新的国产模型）：在 `config.toml` 加一段 `[models.<名称>]`，写明 `adapter`、`model`、`base_url`、`api_key_env` 和能力，不用改代码。
- **本地模型（Ollama / LM Studio）**：把接口地址填成 `http://127.0.0.1:11434/v1`（Ollama）或 `http://127.0.0.1:1234/v1`（LM Studio）即可；本机回环地址（`localhost` / `127.0.0.1` / `::1`）不需要密钥。搭配本地语音识别，音视频转写、课件识别和笔记整理可以 100% 不出本机；`config.example.toml` 末尾有可取消注释的 `[models.ollama]` 范例。硬件与质量预期要诚实：**7B–14B 模型（约 6–16 GB 显存）只建议用于 `match`（课件匹配）、`qa_retrieve`（问答检索）和简单问答**；单讲 `extract` 与跨讲 `integrate` 的长上下文复杂结构建议 **32B 及以上模型（≥ 24 GB 显存或统一内存）**。本地多模态模型做 `page_digest` 时，把 `materials.digest_batch` 调小到 1–2。
- **新的接入方式**：继承 `lecture_analyzer.llm.base.LLMProvider` 实现 `_complete`，在 `llm/registry.py` 注册一行。

## 目录

```
src/lecture_analyzer/
  llm/          统一模型接口与 anthropic / gemini / openai_compat 三种适配器
  asr/          语音识别：本地 FunASR / Qwen3-ASR、大模型转写及本地补转
  pipeline/     处理流程：整理笔记、原话校验、跨讲整合、总复习、输入预算、移动讲、
                资料入库、课件匹配、拆题与知识点对应、打分、考前报告
  prompts/      各步骤的提示词
  web/          本地网页书架（页面、写操作、设置、问答、播放器、首次设置页）
  library.py    书库（SQLite），表结构与迁移在 library_schema.py
  course.py     课程设置：学科、授课语言、现场翻译（笔记和分析一律中文）
  knowledge.py  课程记忆（L2）与总复习的存储
  materials.py  课程资料、题目、每讲对应的课件页的存储；reports.py 考前报告的存储
  archive.py    文件、文件夹、压缩包展开（文件名编码识别、防路径穿越）
  jobs.py       后台任务表；job_runner.py 子进程执行与两条队列；job_handlers.py 各类任务；worker.py 子进程入口
  desktop.py    桌面程序（pywebview 窗口、原生对话框、首次设置、单实例、关窗确认）
  config_edit.py 设置页改配置（保留注释）；credentials.py 密钥（凭据管理器）；apphome.py 书库位置
  conversations.py 问答记录的存储；qa_attachments.py 提问附件的暂存与读取
  books.py      导出 book.json / lecture.json / Markdown
  documents.py  课件和资料拆页（PDF / PPTX / DOCX / 图片 / 文本）
  media.py      抽音频、切片、转码
packaging/      打包成 setup.exe（build.ps1、启动程序、Inno Setup 脚本、图标）
experiments/    M0 对比脚本（见 experiments/README.md）
docs/           设计文档、M0 结论与 M2–M4 验收记录
tests/          pytest 测试
```

## 测试

```bash
uv run pytest -m "not office"
```

只装基础依赖（`uv sync`）即可运行非 Office 的全部测试；依赖 `numpy` / `torch` 的本地语音识别测试在未安装 `--extra asr` 时会自动跳过。需要本机 Microsoft Office 的转换测试标记为 `office`，装有 Office 时可运行 `uv run pytest` 全量测试。

## 打包成 setup.exe

需要 [Inno Setup](https://jrsoftware.org/isdl.php) 6.5 以上和 [7-Zip](https://www.7-zip.org/download.html) 的 x64 MSI（只用来解出 7z.exe 随附进安装包，不会安装）：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -InnoSetup <ISCC.exe 路径> -SevenZipMsi <7z*-x64.msi 路径>
```

生成 `dist\LectureAnalyzer-Setup-<版本>.exe`（程序目录约 3.7GB，大部分是 PyTorch 的显卡运行库）。加 `-SkipInstaller` 只生成 `build\LectureAnalyzer`，可以直接双击里面的 `LectureAnalyzer.exe` 试用。Inno Setup 6.x 没有自带简体中文，把它官方仓库里的 `Files\Languages\Unofficial\ChineseSimplified.isl` 放进 Inno Setup 的 `Languages` 文件夹，安装向导就是中文。

## 反馈与支持

- 遇到问题时，先运行 `lec doctor`：它只读检查 Python、ffmpeg、7-Zip、配置、模型档案、磁盘、云同步、本地语音识别依赖和数据库备份，默认不联网。需要把结果发给作者时，用 `lec doctor --bundle 诊断包.zip`，或点设置页底部的「导出诊断包」；诊断包只在本机生成，包内已经去掉了密钥、用户主目录、素材绝对路径和中转站路径，但分享前仍请自己打开检查一遍。
- 问题报告：<https://github.com/2773281213/lecture-analyzer/issues/new/choose>（模板会提示附上 `lec doctor` 输出或诊断包）。使用问题、模型配置和经验交流也可以到 [Issues](https://github.com/2773281213/lecture-analyzer/issues) 搜索或提问。
- 安全问题请按 [SECURITY.md](SECURITY.md) 用 GitHub 的私密漏洞报告，不要在公开 Issue 里贴密钥或课程内容。
- 本项目**不收集遥测**：没有静默埋点、行为上报或崩溃自动上传，所有诊断信息都只写本地文件，是否分享完全由你决定。

## 隐私与合规

录音、转写、课件和资料只用于个人学习，不要公开传播。它们都保存在本地 `data/` 和 `experiments/output/` 目录（已被 git 忽略）；只有调用云端模型时，相关内容才会发给对应的模型服务商。

## 友情链接

- [LINUX DO](https://linux.do/)：新的理想型社区，真诚、友善、团结、专业。
