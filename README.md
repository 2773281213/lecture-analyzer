# 课程书架（lecture-analyzer）

把上课的录音、课件和复习资料整理成能拿来考前复习的东西。Windows 桌面软件，个人在自己电脑上用。什么课都行，老师用什么语言讲都行，整理出来一律是中文。

- **听写和笔记**：录音录像转成带时间的文字，自动找到对应的课件页，每一讲整理成一份笔记。
- **看重点**：同一个考点在几讲里讲到的合在一起，标出老师说会考的和划过重点的。一次看一个，看完翻下一个，下次接着看。可以按章节看，也可以按考试题型看，每条都能点回老师的原话和录音。
- **让 AI 整理一份**：把整门课交给你电脑上的 Claude Code 或 Antigravity，写成一份考前资料。每一条都要有出处，核对通过才存进来。
- **问问题和考前报告**：就这门课随便问，回答附出处；考前列出最可能考的内容。
- **模型自己选**：Claude、Gemini、GPT，国产模型（DeepSeek、通义千问、Kimi、GLM 等）和本地模型都能接，每件事可以分别指定。

![书架：一门课是一本书，先考的摆在前面，点「接着看」回到上次那一个](docs/images/home.png)

| 看重点 | 目录，按考试题型看（夜读） |
|---|---|
| ![左边是考点和老师的原话，右边是要背的内容](docs/images/review.png) | ![每种题型考几道、备了几个，老师说会考的涂成黄色](docs/images/review-types.png) |

![一节课：左边是这一讲讲了什么，右边是笔记和老师的原话，下面能听录音](docs/images/lecture.png)

图里的课程和内容都是为了演示现编的。每一版改了什么见 [docs/releases](docs/releases)，设计说明见 [docs/DESIGN.md](docs/DESIGN.md)。

## 安装版（推荐）

1. 运行 `LectureAnalyzer-Setup-<版本>.exe`。按当前用户安装，不需要管理员；没有代码签名，Windows 可能提示"已保护你的电脑"，点「更多信息」→「仍要运行」。
2. 打开「课程书架」。第一次启动选择书库文件夹：新建（默认"文档\课程书架"），或选以前用过的书库文件夹（里面有 `config.toml`）。
3. 新建的书库会打开设置页：填模型的型号和密钥（走中转站时再填接口地址），点「测一下能不能用」。电脑上装好的 Claude Code、Codex、Antigravity 可以直接用，不用密钥。密钥保存在 Windows 凭据管理器里，只有当前 Windows 账号能读取，页面上不会显示。
4. 点书架上的「开第一门课」，写课名，勾选老师讲课用的语言；有课件就先加上，再点「加录音」：可以一次选很多个，按文件名自动认出是第几讲，一讲分成几个文件的会接成一讲。第一讲听写完，会先找出这门课**怎么考**（题型、分值、老师规定的答题要求），停下来等你核对、修改、确认，之后都按它整理；也可以自己填，或者跳过。整理在后台进行，正在做什么写在书脊下面，点开就是处理记录，可以停一下、接着做、不做了；没做成的写明原因，接着做时已经做好的不重来。
5. 听写方式默认是「自动」：按课程的授课语言用本地模型（只有中文用 Paraformer，韩语、英语等用 Qwen3-ASR）。模型（中文约 2GB、Qwen3-ASR 约 4GB）第一次用到时自动下载，也可以在「设置 → 换一种办法把录音变成文字」里提前下载。有能听录音的大模型（如 Gemini）时，建议在那里改成用大模型：更准，也不占显卡。

**界面**：首页是书架，一门课一本书，先考的摆成大书，写着还有几天考试、上次看到哪一个。翻开以后左边是书脊：「看重点｜每节课｜问问题｜更多」。考试日期和题型、课件、这门课的设置、处理记录，还有可做可不做的事，都在「更多」里；点书脊上的课名换一本。每本书有自己的封面，在「这门课的设置」里换。

**外观**（书架右上角，或者书脊最下面）：

- 六种颜色：白天用素白（默认）、纸墨、云母，晚上用夜读（默认）、书院、极光。默认跟着 Windows 变深变浅，可以关掉。书的颜色不变。
- 字体：微软雅黑、等线、宋体、楷体，或者电脑上装的任何一种；老师原话可以单独选一种，默认宋体。选的字体里没有韩文时，韩文自动用系统的韩文字体。
- 字号六档。
- 字体和字号只设一次，界面、打印和下载的 Word 都跟着变；下载 Word 时还可以另选字号。

**其他**：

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
copy .env.example .env       # 填入要用的模型密钥；接口地址和型号等可选项取消注释后才生效；.env 和 config.toml 不会被提交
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

# 7. 把整门课交给 AI 整理（在它自己的窗口里做，做完核对通过才入库）
uv run lec handoff start 示例课程 --to claude-code --types "论述题 2 道，简答题 10 道"
uv run lec handoff list

# 8. 打开书架：桌面窗口（与安装版相同），或在浏览器里打开（没有原生的选文件对话框，手动粘贴完整路径）
uv run lec desktop
uv run lec serve

# 其他
uv run lec lecture list                       # 各讲的处理进度
uv run lec lecture move 课程A 3 --to 课程B     # 把放错课程的一讲移过去
uv run lec cost                               # 按步骤和模型汇总 token 用量与估算费用
```

**把几讲连起来**：每处理完一讲，模型把它的知识点归进整门课的章节里，并找出与前几讲的联系（例如老师回顾上次的内容）。这一步在命令行和配置文件里叫「课程记忆」。联系写在一讲笔记里对应知识点的末尾，点一下就到前一讲说到它的时间。前面某一讲重新处理以后，后面的讲会标出来要更新，在课程页点「更新」，或者运行 `lec rebuild`、`lec run` 就行。

**看重点**：翻开一门课，左边是考点名称和老师的原话（点时间就地看前后几句、听那段录音），右边是要背的内容，一次看一个，看完点「看完了，下一个」，下次点「接着看」回到原处。可以只看重点、只看没看过的、先遮住答案、切成一长页，键盘 J 下一个、K 上一个、X 看过了、O 听原话。点左上角「目录」可切换三种看法：

- **按章节**：各讲讲到同一处的合并成一条，越重要写得越详细。重要程度由程序根据老师说过的话算出来，不是模型打的分：「说会考」是老师明确说会考，「划重点」是提示考试或明确划重点、出现在真题模拟题和复习提纲里，「强调过」是强调、说易错或者讲到两讲以上。老师说不考的收成一行。
- **按题型**：先通读全课，判断每个知识点适合出什么题，再按那种题的答法写答案。能写满一道大题的才放论述题，几个拆碎的知识点可以合成一道，并写明理由；备几个按「考试日期和题型」里填的题数来定。觉得放得不对，当场「改放到」别的题型。
- **AI 整理**：交给 Claude Code 或 Antigravity 写的那一份，见下面。

软件自带的讲义在看重点的「更多 › 可做可不做 › 软件自己写的讲义」里写、更新、重写、删除，不写也能看，显示的是各讲笔记的原文。点按钮之前会说大约要多久、花多少钱（填了单价才有）。「打印」可以选只印老师说会考的、重点、没看过的或某一章，并同步支持下载 Word 或 Markdown；书库文件夹里的 `总复习.md`、`总复习-按题型.md` 始终是全部内容。

**让 AI 整理一份**：在「更多 › 让 AI 整理一份」里选交给谁、填题型和要求，它就在自己的窗口里读完课件和听写、写出一份考前资料。你可以看着它做、随时提意见，满意后说一声「入库」。内容只能来自课件和老师讲课，入库前逐条核对：没有依据的、和原文不符的、老师说会考却没写到的，都要改好；你也可以坚持入库，没通过的地方会标红。每次入库留一个版本，可以下载不带出处的复习版 Word，或者带出处和课内原话的核对版。用的是你自己的账号和额度。核对能查到什么、查不到什么，见 [docs/HANDOFF.md](docs/HANDOFF.md)。

**按章节分配分值**：在「更多 › 考试日期和题型」里可以写明各组章节占多少分（例如前六章 50%、其余章节 50%，每一章属于哪组由你选）、同一个知识点只出一种题、每章至少考一个。保存并确认后才生效；改了没确认时，会先停下来等你确认。生效后，按题型复习和考前报告都按比例挑知识点，做不到的地方写明原因。比例按知识点的个数算，不等于真实试卷的分数；教材的章号和课程里的分章可能对不上，请逐章核对。

**课件匹配**：导入的课件和教材先逐页识别（按页缓存，中断后接着做）；处理每一讲时，模型根据全部页面的目录和这一讲的转写找出讲到的页，程序校验页码、补上中间被跳过的几页。课件和授课语言不同也能匹配。之后再导入课件，只重新匹配和整理笔记，不重新转写。

**外语授课的课程**：老师讲韩语、英语等外语时，转写、课件和资料都保留原文，模型直接读原文理解，再用中文总结。笔记、知识点名称、课程记忆、总复习、考前报告和问答一律用中文，不在括号里附外语原词（DNA、PCR 这类通用缩写照常用）；外语原词只在后台作为知识点别名，用来对上外语出的考题。老师的原话先显示中文意思，原文收起，点开可核对；现场翻译只用来帮助理解，以老师的原话为准。

**提问**：可以连续追问、只问某一讲，也可以把图片、PDF、Word、PPT、文本拖进来或者截图粘贴（附件存在本机的书库里，删掉对话时一起删）。程序先找出相关的知识点、听写、老师原话、资料题目和课件页，再由模型用中文回答，用外语提问也一样。课程里没讲到的会直接说明；也可以勾选只用课程内容。点「显示出处」能看到每句的依据，点出处跳到录音对应的时间或课件那一页。下载的 Markdown 和 Word 默认不带出处。

**考前报告**：列出最可能考的知识点，每个写明重要程度、可能的题型和要点，另有三四条考前速记，上面可以在「详细」和「速记」之间切换。程序先按老师说过的话、资料里的题目和讲解时长打参考分（权重可在 `[scoring]` 里调），再由一个或几个模型分别排名、合出共同的结果，最多列 `[report] top_n` 个。报告里不写理由、分数和推断过程；老师原话点「显示出处」才出现，用了哪些模型写在「关于本报告」里。可以打印，也可以下载详细版、速记版或两份都要的 Word 和 Markdown。

每门课还会导出到 `data/books/<课程>/`：`book.json`（整本书：目录、知识点体系、跨讲联系、总复习、资料、报告）、`课程总览.md`、`总复习.md`、`考前报告-时间.md`（生成过按题型复习时还有 `总复习-按题型.md`），以及每讲一个文件夹（`lecture.json` 和可以直接用 Obsidian 或 Typora 阅读的 `笔记.md`）。

用大模型转写长课时，音频每 10 分钟一片、结果逐片缓存，中断后重跑不会重复请求。某一片被上游拦截（返回空结果）时自动对半切开重试；切到 2.5 分钟仍被拦截的片段，先换用 `[asr] llm_alternates` 里的其他型号，还不行再用本地模型补转（`[asr] fallback`），处理记录会注明补转了哪些区间。之后想让这些区间重新交给大模型，运行 `lec run 课程 讲次 --force transcribe`：已转写好的片段直接复用，只重试缺的部分。

## 密钥

密钥优先从 Windows 凭据管理器读取（在设置页保存），没有时用环境变量或 `.env`；命令行和书架用的是同一份。「设置 → 账号和工具」里有「挪到 Windows 凭据管理器」，点了之后 `.env` 里的明文密钥会被清空。

## 使用中转站

在设置页填写，或在 `.env` 里填写接口地址和各接口的型号。中转地址写在 `.env` 或 config.toml 的 `base_url` 都可以；`.env` 里留空或注释等同未设置，依次沿用系统环境变量和 config.toml。填了的值会覆盖 `config.toml` 和系统环境变量里的同名设置：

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
  handoff/      交给 AI 整理：导出、拉起工具、逐条核对、入库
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

- 遇到问题时，先运行 `lec doctor`：它只读检查 Python、ffmpeg、7-Zip、配置、模型档案、磁盘、云同步、本地语音识别依赖和数据库备份，默认不联网。需要把结果发给作者时，用 `lec doctor --bundle 诊断包.zip`，或点「设置 → 备份和求助」里的「打包出错记录」；诊断包只在本机生成，包内已经去掉了密钥、用户主目录、素材绝对路径和中转站路径，但分享前仍请自己打开检查一遍。
- 问题报告：<https://github.com/2773281213/lecture-analyzer/issues/new/choose>（模板会提示附上 `lec doctor` 输出或诊断包）。使用问题、模型配置和经验交流也可以到 [Issues](https://github.com/2773281213/lecture-analyzer/issues) 搜索或提问。
- 安全问题请按 [SECURITY.md](SECURITY.md) 用 GitHub 的私密漏洞报告，不要在公开 Issue 里贴密钥或课程内容。
- 本项目**不收集遥测**：没有静默埋点、行为上报或崩溃自动上传，所有诊断信息都只写本地文件，是否分享完全由你决定。

## 隐私与合规

录音、转写、课件和资料只用于个人学习，不要公开传播。它们都保存在本地 `data/` 和 `experiments/output/` 目录（已被 git 忽略）；只有调用云端模型时，相关内容才会发给对应的模型服务商。

## 友情链接

- [LINUX DO](https://linux.do/)：新的理想型社区，真诚、友善、团结、专业。
