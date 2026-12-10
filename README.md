# videotb · 把视频课程变成可复习的讲义

[English](#english) · [下载 v0.7.0-rc.2](https://github.com/jiangshang0725/video_to_textbook/releases/tag/v0.7.0-rc.2)

一小时的课，复习时不用再来回拖进度条。**videotb** 把视频或音频转写并整理成按主题展开的讲义，把视频关键画面放在相关知识点旁，方便直接找到定义、推导和例题。

- **一份素材，多种成品。** 按受众预设导出 Markdown、PDF、Jupyter Notebook 或题库。学术讲义可用一次模型请求完成写作和选图。
- **引用可回查。** 讲义引用对应原始字幕片段和截图，方便核对原话与板书。
- **导出前复算。** 支持校验百分数、向量和矩阵等数值等式，帮助发现算例中的错误。

## English

### videotb · Turn video lessons into notes worth revisiting

When you need one worked example from an hour-long lecture, the timeline is a slow index. **videotb** transcribes video or audio, organizes the material into lecture notes by topic, and places key video frames beside the ideas they illustrate.

- **One recording, several ways to use it.** Export Markdown, PDF, Jupyter Notebooks, or question banks, depending on the preset. An academic draft can be written and illustrated in one model request.
- **Follow a point back to the lesson.** References point to the original subtitle segments and screenshots.
- **Check the arithmetic before export.** The tool recalculates supported numerical equations involving percentages, vectors, and matrices.

[Download v0.7.0-rc.2](https://github.com/jiangshang0725/video_to_textbook/releases/tag/v0.7.0-rc.2) · [Read the release documentation](https://github.com/jiangshang0725/video_to_textbook/tree/v0.7.0-rc.2#readme)

---

把一堂教学视频（B 站录屏、课程录像）压成一份**图文教材**：
Whisper 转写 → 关键帧抽取 → 字幕与截图按时间对齐成粗稿 → Markdown 初稿 → **大模型整理成固定格式报告** → Markdown / LaTeX / Notebook 成册。
带一个本地 Web UI，参数、进度、日志、预览、截图画廊都在一个界面上。

> 0.2 版把原来三个单文件脚本重构成 `src/videotb/` 分层包，并新增了本地网页界面。
> 0.3 版接入 OpenAI 兼容 API，把粗稿整理成**结构固定的报告**（`report.md` / `report.json`）。
> 旧脚本原样留在 `legacy/`，旧命令行用法继续可用。

## 它解决什么

| 旧做法 | 现在的做法 |
|---|---|
| 字幕按字数切段、图片按顺序平铺，图文完全对不上 | 按时间窗 / 按幻灯片把「这一段讲的话」和「这一段的截图」放进同一节 |
| 跑起来黑屏十分钟，不知道卡在哪 | 七阶段进度条 + 实时日志流（SSE），Whisper 每译一句就往前走一格 |
| 参数写在 argparse 默认值里，改一次要找代码 | 界面里改，写进 `.videotb/config.json`，CLI 与界面共用 |
| 丢给大模型改写，每次结构都不一样、长视频还截断 | 分段喂 → 只收固定字段的 JSON → 代码确定性渲染，骨架改不了 |
| 只有一条黑框命令 | 工作区列表、Markdown 预览、截图画廊、一键打包 ZIP |

## 快速开始

0.7 预发布支持四类受众预设。工作区可用 `uv run --locked videotb report WS --audience academic` 生成带引用和数字校验的学术讲义。已有证据包可复用来生成其他交付。详见 [受众预设和导出格式](docs/e1_presets.md) 与 [版本记录](CHANGELOG.md)。

用 pip 安装时，如需导出开发预设的 Notebook，请安装 `videotb[notebook]`。自动 PDF 编译仅用于项目从 Markdown 生成的 LaTeX，模型直接生成的 LaTeX 源码需先审阅。

### 从源码安装与运行

先安装 uv，在项目根目录执行以下命令。项目选用 Python 3.12，依赖由 `uv.lock` 锁定。处理视频还需要 FFmpeg，在系统 PATH 或应用设置中指定即可。[安装 uv](https://docs.astral.sh/uv/getting-started/installation/)

```powershell
uv sync --locked --extra notebook
uv run --locked --extra notebook python app.py
```

第二条命令启动本地界面，默认地址为 `http://127.0.0.1:8765`。如果只需要讲义而不导出 Notebook，可以省略 `--extra notebook`。已经配好 PyTorch/CUDA 的用户可以继续用现有环境的 Python 解释器执行 `app.py` 和 `tools/doctor.py`。

新配置默认按内容自动选模板，对齐 `jiangshang0725/video-textbook-agent` 的教材、
Notebook、LaTeX 和工程目录输出。已有配置保留手动选项；要启用对齐行为，
在高级设置将模板选为「自动」，导出选为「跟随模板」。
`lecture_document` 仍可手动选择。CLI 的 `--template auto` 也能覆盖之前保存的模板。
软件操作手册保持 Markdown 输出，不恢复已下线的 DOCX。
完整变更、验证结果和限制见 [输出对齐检查记录](docs/output-alignment.md)。

```powershell
# 自检 ffmpeg、Whisper、OpenCV 和 CUDA
uv run --locked python tools/doctor.py

# 从命令行处理视频
uv run --locked videotb run --video "E:\Video\第26讲.mp4" --out 26_output_textbook --whisper-model small --fixed-interval 15
```

## 界面

**默认只要三步**：选视频 → 填模型（或用预设）→ 点运行。其余参数全部「自动」，
需要干预时展开左下角的「高级」，里面才出现转写 / 抽帧 / 报告 / 画面 / 环境这些开关。

| 卡片 | 内容 | 自动化 |
|---|---|---|
| **① 视频** | **文件选择用 Windows 原生对话框**（也能手填/内置浏览器兜底）、**支持纯音频输入**、视频链接下载、标题、输出目录 | 标题与目录留空即按文件名生成；贴链接点「下载到本地」会自动落到 `downloads/` 并填回路径；探测后直接告诉你「自动会怎么抽帧、约多少页素材」，纯音频则提示「只做转写与讲义，不抽帧」 |
| **② 模型** | 服务预设、API 地址、模型、Key、测试连接 | 协议形状按 base_url 推断；密钥掩码回显 |
| **③ 高级**（折叠） | 转写 / 抽帧 / 报告与导出 / 环境与来源 | 模板、导出格式、生成方式、档位、画面通道、素材页数、并发都可留空走自动 |

自动规则（`config.autotune`，按片长推，显式填了就不覆盖）：

| 项 | 自动规则 |
|---|---|
| 抽帧间隔 | ≤10min→10s，≤30min→15s，≤60min→20s，更长→30s |
| 素材页数 | ≤15min→24 页，≤40min→30 页，更长→40 页 |
| 每段秒数 | 片长 ÷ 页数，夹在 60~600s |
| 并发 | 3（doc 引擎用不到，paged 生效） |
| 画面通道 | 有 OCR 后端→OCR，否则只读字幕 |
| 模板 / 导出 | 路由按视频类型挑（讲解类 → `lecture_document`），导出跟随模板 |
| PDF | 有 TeX 就编译，没有自动跳过并记 warning |

四页签，各自对应一类动作：

| 页签 | 用途 |
|---|---|
| **工作室** | 填参数、选动作、点运行，看七阶段进度和实时日志；结束后直接给产出统计 |
| **预览** | 渲染 `report.md` / `materials.md` / `rough.md` / `rough_slides.md` / `tutorial.md`，左侧目录跳转，图片可点开放大 |
| **截图** | 全部关键帧按时间排序的画廊，支持按时间过滤、灯箱翻页 |
| **文件** | 工作区里所有产物的清单：**点表头按名称/大小/修改时间排序（再点反向，目录永远置顶）**、预览、下载、打包 ZIP、删除工作区 |

深色 / 浅色主题（右上角切换，记在 localStorage），地址栏带 `?view=` `?ws=` 参数，
刷新或收藏都能回到原处。


运行器支持分段执行，跑长视频时不用每次从头来：

- **完整**：音频 → 转写 → 抽帧 → 粗稿 → 初稿 →（报告）
- **转写** / **抽帧**：只补其中一步
- **初稿**：拿已有字幕和截图重生成 `materials.md`（改了参数不必重抽帧）
- **报告**：把已有字幕整理成固定格式报告（换模型/换模板不必重抽帧）

快捷键：`Ctrl / ⌘ + Enter` 运行，`Esc` 依次关灯箱 / 浏览弹窗 / 预览里的稿件，灯箱里 `←/→` 翻页。
预览页右上角的「✕ 关闭」关掉当前稿件并回到进来之前的页签（从文件页点进来就回文件页）。

几个已经踩过的坑，现在都按「不折腾用户」处理：

- **设置随手就存**：改完任意字段都会静默存一次（防抖 700ms），刷新页面不丢；
  API Key 只存在本地 `.videotb/config.json`，前端和浏览器 localStorage 都不保存明文；
  `manifest.json`、作业快照和 ZIP 中的 Key 会脱敏为 `***`。界面永远只显示掩码和
  `oc_s…joCQ` 这样的提示，输入框留空表示「不改」，不会把已存的清空。
- **只跑中间步骤不抢屏**：转写 / 抽帧 / 下载这类动作结束后留在「工作室」，
  只把新工作区选中并提示下一步；只有完整流程、报告才会自动切到预览。
- **报告跑在选中的工作区上**：界面会把左侧选中的工作区一起提交，输出目录字段填错也不会跑歪；
  视频被移走时报告只用已有字幕和截图，不再整件事失败。
- **复用已有字幕只认同名 srt**：先找 `X.srt`，再按词干匹配，都不中才退回目录里第一个并明确提示，
  免得把别的视频的字幕复制进当前工作区（报告内容会串台）。

## 文件怎么选

三个地方都能弹 **Windows 原生对话框**（服务端弹窗，选完把本机真实路径回传；浏览器自带的
`<input type="file">` 只给文件内容、拿不到路径，所以用不了）：

| 按钮 | 对话框 | 说明 |
|---|---|---|
| ① 视频 → **选择文件…** | 打开文件 | 过滤器分「视频 / 音频 / 媒体 / 所有文件」，**视频和音频都能选** |
| 高级 → 转写 → 字幕 → **选择文件…** | 打开文件 | `.srt / .vtt / .txt / .json`，选完自动勾上「复用已有字幕」（跳过 Whisper） |
| ① 视频 → 输出目录 → **浏览…** | 选择文件夹 | 选完写进输出目录；留空仍按视频名自动命名 |

兜底：窗口旁边还有个「内置」按钮，是无桌面会话（远程 / 服务模式）时的文件浏览器；
字幕、音频也会列出来（图标 `♪` / `字`），点一下就填进对应字段。

**纯音频输入**（wav/mp3/m4a…）可以直接跑：转写照常，抽帧阶段会跳过并记一行
「输入是纯音频，跳过抽帧」，讲义按字幕整理。


## 从链接导入

第一张卡里贴链接就能下，下完自动填进「视频文件」，接着点运行即可；也可以只用命令行：

```bash
uv run --locked videotb download "https://www.bilibili.com/video/BVxxxx"   # 只下载
uv run --locked videotb download "https://example.com/lecture.mp4" -o D:\videos
uv run --locked videotb run --url "https://www.bilibili.com/video/BVxxxx" --out demo_output
#                 ↑ 不给 --video、只给 --url 时，会先下载再继续跑（一条龙）
```

下载后端按可用性自动挑，**不装任何东西也能下直链**：

| 链接类型 | 走哪条路 |
|---|---|
| `…/x.mp4`、`…/x.m4s`、`…/x.webm` 直链 | 内置 urllib 下载器（带进度、断线即报错、重名自动加序号） |
| `…/x.m3u8`、`…/x.mpd` | ffmpeg 拉流（`-c copy`，不重编码） |
| B 站 / YouTube 等**页面链接** | yt-dlp：当前环境装了模块就用模块，否则调 PATH 上的 `yt-dlp.exe`；都没有会直接告诉你 `pip install yt-dlp` |

需要登录的站点用 `--cookies-browser chrome|edge|firefox`（读本机浏览器 cookie）；
只要 720p 以内就 `--max-height 720`。落点默认 `<输出根>/downloads`，
可在「高级 → 环境与来源 → 下载目录」改。界面里 `#download-hint` 会显示当前用的是哪个后端。

## 讲义生成：素材包 → 路由 → 生成 → 校验

输出结构与文件格式对齐 `video_textbook_agent`（`ai_input_package` + `target_output` + 模板注册表 + 校验报告）：

```
<工作区>/
├── ai_input_package/            给模型看的、给程序用的、以及路由决策
│   ├── materials.md             课程信息 + 任务说明 + 分页素材（主图/画面文字/讲解）
│   ├── materials_index.json     结构化索引：title/video_path/frame_count/segment_count/
│   │                            segmentation/sample_frames/segments[{segment_id,start,end,
│   │                            image,title_hint,screen_text,text,frames}]
│   ├── route_result.json        video_type / main_topic / recommended_export_type /
│   │                            template_id / need_images / need_code_cells / confidence / reason
└── target_output/
    ├── _raw_generation.txt      模型原始输出（排查问题看这个）
    ├── lesson.md                正文
    ├── lesson.tex               LaTeX（ctexart，由 md 确定性转换）
    ├── lesson.pdf               编译产物（本机装了 TeX Live 才有）
    ├── lesson.ipynb             Notebook（代码类模板）
    ├── generated_project/       可运行工程（项目类模板：README/依赖/.env.example/源码）
    └── validation_report.json   {"passed": bool, "target": "...", "errors": [], "warnings": []}
```

导出形态（和参考项目对齐）：

| 模板 | `export_type` | 产出 |
|---|---|---|
| **`lecture_document`（默认）** | markdown | `lesson.md`（**分章讲解文档**）+ `lesson.tex` + `lesson.pdf` |
| `detailed_lecture_notes` | markdown | 逐页流水账版：`lesson.md` + `lesson.tex` + `lesson.pdf` |
| `markdown_lesson` | markdown | 同上 |
| `math_derivation_notes` | markdown | 同上 |
| `code_ipynb` | ipynb | `lesson.ipynb` + `lesson.md` |
| `project_files` | project | `generated_project/` + `lesson.md` |

`--export` 可以强制换形态；`--no-pdf` 跳过 LaTeX 编译（没装 TeX Live 时会自动跳过并写进 warnings）。

### 默认产物：讲解文档（`lecture_document`）

最终交付物不再是「页1、页2……」的逐页记录，而是一份**按知识模块重排的讲解文档**
（人工基准样例 [`docs/讲解文档样例.md`](docs/讲解文档样例.md)，机器产出样例
`冒烟测试2_output/target_output/lesson.md`；写作契约
[`docs/讲解文档写作规范.md`](docs/讲解文档写作规范.md)）：

```markdown
# 标题：讲解文档
> 整理说明（一句话） + 元信息表（源视频 / 时长 / 板书 / 覆盖范围 / 导出 / 生成）

## 目录                        ← 只列真正写出来的小节，锚点可跳

## 一、学习地图                 ← **你将能够** + 本讲主线 + 贯穿规则
## 二、<知识模块 1>             ← 该模块若干页合并成连贯讲解（含 LaTeX 推导）
                              ← **本章要点**（2~4 条可背结论）
                              ← > 板书：页N · 时间 ｜ ![](../frames/xxx.jpg)
## 三、<知识模块 2>
…
## 关键公式与结论速查           ← 从正文抽取，不新增内容
## 术语表                      ← 术语 / 英文别名 / 含义 / 首见页（无模型时整节省略）
## 术语勘误表                   ← 画面 OCR / 转写错词 → 正确术语 → 判断依据
## 页面对照索引                 ← 页 / 时间 / 要点 / 截图，逐页可回看
## 自测题与答案要点             ← Knowledge Check：题干 / 答案要点 / 解析 / 进阶

### 附：来源与许可              ← 素材出处、生成模型与时间、格式出处、引用提示
```

这套写法**不是拍脑袋定的**：结构蒸馏自六个开源教材项目（d2l-zh、ML-For-Beginners、
generative-ai-for-beginners、pytorch/tutorials、openmlsys、jupyter-book），
每个借鉴点、许可证与「没采用的部分」都记在
[`docs/格式参考来源.md`](docs/格式参考来源.md) 里，方便溯源与合规检查。

装配分四步，**结构由代码保证，内容才交给模型**（`core/lecture_doc.py`）：

1. **逐页初稿**：每页让模型写 2~5 句（并发），只作为中间素材，不进最终文档；
2. **章节计划**：让模型把页号按知识模块分组成章（只输出 JSON），
   失败或没有模型时按页数等分——`_normalise_plan` 保证**页不重不漏**；
3. **逐章成文**：每章把该组页的「画面文字 + 原话 + 初稿」喂给模型，换回 3~8 段连贯正文
   + 「本章要点」；单章失败只影响这一章，用原话兜底并记进 warnings；
4. **固定小节 + 装配**：学习地图（含「你将能够」）/ 公式速查 / 术语表 + 勘误 / 自测题
   各一次调用；目录、编号、章末配图、页面对照索引、来源与许可由代码确定性生成。

图片路径统一写成 `../frames/xxx.jpg`（相对 `target_output/lesson.md`），
浏览器/编辑器里直接打开 md 就能看到板书图；转 tex 时不再重复加 `../` 前缀。

默认模板就是 `lecture_document`：`load_settings()` 会把旧配置里的逐页类模板
（`detailed_lecture_notes` / `math_derivation_notes` / `markdown_lesson` …）一次性迁到
`lecture_document` 并把 `version` 升到 2；显式选过 tex / ipynb 模板的不动。


四步流水线：

1. **素材包**：字幕按**画面翻页**切段（不是按固定时间窗）。分页信号是 OCR 出来的
   「画面文字」——同一页幻灯片停留期间画面上印的字基本不变；感知哈希只做兜底，
   因为人一动哈希就变（实测相邻帧距离中位数 19，用它分页会把整段视频压成一页）。
   每页产出：主图（OCR 文字最多的那一帧）、画面文字、这一页讲的话。
2. **路由**：让模型判断这段视频是什么课，给出 `video_type` 与 `template_id`、导出格式。
   模型不可用时走关键词启发式，`confidence` 会标成 0.35 并记录理由。
3. **生成**：默认模板 `lecture_document` 走**分章装配**——先逐页写初稿，再让模型把页按知识
   模块分组成章，然后逐章写连贯正文，最后由代码给目录 / 编号 / 章末板书图 / 页面对照索引。
   其它模板仍走**分页生成**（逐页写 2~5 句，代码按模板装配小节）；`--mode doc` 保留
   「一次写整篇」，适合 DeepSeek / GPT-4o 这类上下文大、写作强的模型。
4. **校验**：检查文件存在、长度、模板要求的二级标题是否齐全、图片引用是否真实存在、
   有无残留占位符；**配图不足直接判错**（正文没有图 / 少于半数页面配图 →
   error，触发一轮自动修复）。ipynb 校验 JSON 与代码单元，tex 校验 documentclass/amsmath。
   讲解文档是代码装配的，结构本身不会崩，所以**不跑整篇返修**（避免模型重写把结构冲掉）。

> 为什么把结构交给代码：0.6B 这类小模型一次写整篇会漏章节、丢图，成品「相当于只有音频」；
> 但让它「看懂一页、写两句话」「把这几页合成一段」是稳定的。
> 编号、目录、配图、索引这些不能错的东西由程序生成，模型只负责写字——
> 于是每章讲的板书、每页的截图、每条索引就一定对得上。

### 导出格式：选了就按它交付

界面/命令行的「导出格式」不是摆设：

| 选择 | 交付物 | 结果里怎么显示 |
|---|---|---|
| `auto` | 跟模板走 | 模板声明的形态 |
| `markdown` | `lesson.md`（+ tex/pdf，若开了 PDF） | `Markdown（lesson.md）` |
| `tex` | `lesson.tex` + `lesson.pdf`（`lesson.md` 保留为源文件） | `LaTeX/PDF（lesson.md + lesson.tex + lesson.pdf）` |
| `ipynb` | `lesson.ipynb`（`lesson.md` 保留为源文件；讲义按二级标题切成多个 markdown 单元） | `Notebook（lesson.md + lesson.ipynb）` |

`export_type` 会如实写成用户选的 `tex` / `ipynb`（不再是「你选了 PDF/Notebook，它回你 markdown」）；
CLI 打印、界面结果卡片、`manifest.json` 里都是同一套说法，并附上实际文件清单。
选了 Notebook 时 `target` 指向 `lesson.ipynb`，校验也按 notebook 走（讲义全是 markdown 单元，
不再因为「没有代码单元」判错）。

### 空小节：写不出就整节不写

模型漏写模板要求的小节时，代码只补**真有素材**的（课程信息、页概览、要点汇总）；
「预备知识 / 例题讲解 / 易错点 / 课后练习」这类凑不出内容的，**宁可不写**，
绝不会填「（素材里没有对应内容，需要人工补充）」。补齐/生成之后再跑一遍
`strip_empty_sections()`：只剩占位符或空白的二级小节连同标题一起删掉，
并记进 `warnings`（`素材不足、本次未写的小节：…`），校验也认这份白名单，
不会因为你没写空壳小节就判不合格。附录「分页图示」同理——同一张截图只出现一次，
没有真正漏配的页就不生成附录。

### 模板（`templates/`，从 `video_textbook_agent/prompts` 整包迁移）

#### 自定义输出模板

打开 Web 界面的「高级 → 报告与导出 → 管理模板」。新建模板或复制一个内置模板，填写名称、输出格式和输出要求。系统提示词可选，Markdown 可额外校验指定章节。保存后会直接选中该模板，之后可在同一入口修改或删除。

用 `{materials_index}` 指定视频素材的位置，用 `{route_result}` 插入分类结果。若省略 `{materials_index}`，应用会自动附上素材。自定义模板使用配置的模型一次成文，具体篇幅、章节布局和配图由模板提示词给出。

自定义模板保存在项目的 `.videotb/templates/`。CLI 用 `videotb templates` 查看模板 ID，然后用 `videotb report <工作区> --template <ID>` 生成。

本地 HTTP API 提供 `GET /api/templates` 列表、`GET /api/templates/{id}` 详情、`POST /api/templates` 新建、`POST /api/templates/{id}` 修改、`DELETE /api/templates/{id}` 删除。新建和修改接受同样的 JSON 字段，修改和删除仅适用于自定义模板。

```json
{
  "name": "考前讲义",
  "description": "提炼关键知识和易错点",
  "export_type": "markdown",
  "system_prompt": "你是一名课程编辑。",
  "user_prompt": "根据以下素材写讲义，包含知识点和易错点两节。\n\n{materials_index}",
  "required_sections": ["知识点", "易错点"]
}
```

`template_registry.json` 把 `template_id` 映射到 YAML、导出类型、适用视频类型；
每个 YAML 原样保留参考项目的 `system_prompt` / `user_prompt`（含 `{route_result}`
`{materials_index}` `{validation_report}` 占位符），校验用的 `required_sections` 放在
`core/templates.py` 的 `REQUIRED_SECTIONS` 里，模板文件不改。

| 模板 | export_type | 落盘 |
|---|---|---|
| **`lecture_document`（默认）** | markdown | **分章讲解文档**：`lesson.md` + `lesson.tex` + `lesson.pdf` |
| `detailed_lecture_notes` | markdown | 逐页流水账版：`lesson.md` + `lesson.tex` + `lesson.pdf` |
| `markdown_lesson` / `general_markdown` | markdown | 同上 |
| `math_course_markdown` / `math_derivation_notes` / `politics_course_markdown` | markdown | 同上 |
| `math_course_tex` / `math_derivation_tex` / `physics_course_tex` | tex | `lesson.tex` + `lesson.pdf`（模型直写 LaTeX） |
| `code_ipynb` | ipynb | `lesson.ipynb`（模型直出 ipynb JSON，解析失败则用 md 转） |
| `langchain_project` / `langgraph_project` | langchain_project | `generated_project/`（`<file path="...">` 文件块） |
| `software_manual_docx` | markdown | `lesson.md`（软件操作手册：分步骤 + 截图 + 注意事项） |
| `repair` | — | 修复轮用（`{validation_report}` 占位符） |

想加自己的格式：复制一个 YAML，改 prompt 并在 registry 里登记即可，不用改代码。

### 模型档位（小模型适配）

同一个提示词，DeepSeek 能写教材，0.6B 只会漏章节——所以按模型大小换策略（`core/adapt.py`）：

| 档位 | 触发 | 策略 |
|---|---|---|
| `tiny` | ≤1.5B（qwen3:0.6b、phi、nano） | 逐页只写 2~3 句，每页 600 字素材 / 400 token，不额外调用概览，结构全由代码装配 |
| `small` | ≤9B 或 mini/flash/haiku | 逐页 3~5 句，900 字 / 520 token，概览小节写不出来就兜底 |
| `medium` | ≤32B | 页数多才分页，否则整篇 |
| `large` | 云端旗舰（deepseek-chat / claude-sonnet / glm-4.6 / kimi-k2） | 一次成文，素材给全 |

另外对带思考块的模型（qwen3 / koda / r1）自动在系统提示里加 `/no_think`，
否则思考块会把输出预算吃光，句子被腰斩——这是实测踩到的坑。
档位可以用 `--profile tiny|small|medium|large` 强制指定。

### 多服务兼容（协议形状参考 magpie）

一个服务可能有好几种 wire（`core/providers.py`，字段结构与 magpie 的 `providers.json` 对齐）：

```
chat        OpenAI 兼容 /v1/chat/completions
responses   OpenAI Responses API
anthropic   Anthropic Messages API（x-api-key + anthropic-version）
gemini      generateContent
```

内置 20 个 provider：ollama / lmstudio / vllm / deepseek / moonshot / zhipu / dashscope /
siliconflow / openrouter / openai / anthropic / gemini / opencode-go /
minimax / groq / xai / mistral。`--wire` 可强制指定，`auto` 按 base_url 推断；
provider 自带的 `client_shapes`（Originator / User-Agent / anthropic-beta 等）会一起发出去，
这样订阅型 coding plan 才认。

每个预设都把「用户要填的东西」备齐了，界面选一下就铺好：

| 字段 | 用途 |
|---|---|
| `base` / `wire` | 端点 + 协议形状，选预设即写入表单（非 chat 的协议还会自动切好） |
| `model` / `models` | 默认模型 + 候选列表，界面里是带下拉的输入框；「测试连接」拿到的 `/models` 结果会并进候选 |
| `key_env` / `key_env_found` | 该服务常用的环境变量名；已经设了哪个会当场标出来，没设就提示去 `keys_url` 申请 |
| `keys_url` / `website` | 申请 Key 的地址，挂在预设提示的 tooltip 上 |
| `local` | 本地服务（127.0.0.1/LAN），提示「Key 可留空」 |
| `vision` | 按模型名判断能不能看图，提醒 `media_mode=vision` 是否可用 |

Key 按 provider 分开记在浏览器本地（`localStorage`，切换预设时自动存取），
不会因为换了一家服务就把上一家的 Key 覆盖掉；保存进配置的仍是当前这一家的。
另外 `--provider` 在 CLI 里也能直接用。密钥优先使用显式配置，其次读取对应环境变量，再查找本机 `~/.config/magpie/providers.json` 中同名服务的密钥。

```bash
# 自动推断：base_url 里有 anthropic → messages API
uv run --locked videotb report WS --provider anthropic --api-model claude-sonnet-4-5
# OpenAI API
uv run --locked videotb report WS --provider openai --api-model gpt-4.1
# 本地小模型：自动 tiny 档位
uv run --locked videotb report WS --provider ollama --api-model qwen3:0.6b
```

### 为什么不会退化成「只有音频」

课堂讲义的差别就在画面上——但把图丢给模型并不解决问题，模型只会写文字。这里做了四层保障：

1. **素材层**：按画面翻页切段，每页强制带主图 + 画面文字（OCR 原文）+ 这一页的讲解。
   分页用文本相似度而不是哈希（见上），所以一页 PPT 停留两分钟不会被拆开，换页也不会漏。
2. **生成层**：分页生成让模型只负责「这一页在讲什么」，图片由代码按页插入正文，
   不依赖模型记得写 `![]()`；哪怕它忘了，`ensure_figures` 还会按页名匹配标题补回去。
3. **校验层**：正文没图、或少于半数页面配图，直接判 `validation_report.passed=false`，
   触发一轮自动修复；修复更差就回滚。图注里的 `]` 会被清洗（否则会截断 `![alt](src)` 语法）。
4. **补给层**：工作区没有截图时，报告阶段会**自己先把帧抽出来**（视频路径取自 manifest）。
   顺带修掉一个静默 bug：Windows 上 `cv2.imwrite` 遇到中文路径会失败且不报错，
   导致中文名工作区一张图都存不下来——这正是「讲义等于只有音频」的经典成因，
   现在改用 `cv2.imencode` + `write_bytes`。

### 接入任意 OpenAI 兼容服务

```bash
# 本地 Ollama（默认）
uv run --locked videotb report BV16HWa6DEsq_output --online

# 分页生成（默认，弱模型也图文对得上）；换成一次写整篇
uv run --locked videotb report BV16HWa6DEsq_output --online --mode paged
uv run --locked videotb report BV16HWa6DEsq_output --online --mode doc --api-model deepseek-chat

# DeepSeek / Kimi / GLM / OpenAI / vLLM / LM Studio
set VIDEOTB_API_KEY=sk-xxx
uv run --locked videotb report BV16HWa6DEsq_output --online \
    --api-base https://api.deepseek.com/v1 --api-model deepseek-chat \
    --template markdown_lesson --export auto

# 只想先看看素材包长什么样：不调用模型
uv run --locked videotb report BV16HWa6DEsq_output --offline --media ocr
```

界面「报告与大模型」卡片里可以选模板 / 引擎 / 导出格式；`--engine structured` 保留旧的分段 JSON
拼装（结构绝对稳定但段落偏碎），`--mode paged|doc` 决定生成方式。

### 画面通道（OCR / 多模态）

有截图 ≠ 必须上多模态。拆开看，只有「纯图形」那一类真的需要视觉模型：

| 需求 | 需要视觉模型吗 | 怎么解 |
|---|---|---|
| 图配到对应章节 | 不需要 | 截图名带秒级时间戳，章节本身有时间区间 |
| 画面里的**文字**（公式、数字、代码、内嵌字幕） | 不需要 | 本地 OCR 读出原文，比模型转述更准 |
| 「这张图在表达什么」 | 大多不需要 | 文本模型读 OCR 文本就能写图注 |
| 纯图形（箭头走向、曲线趋势、无字截图） | 需要 | 只有这档才值得发图 |

`--media off|ocr|vision` 三档；默认 `auto`，启动时按可用后端落成 `ocr` 或 `off`。
`vision` 目前只在 `--engine structured` 下真正把截图发给多模态模型；默认 `doc`/讲解文档
引擎下请使用 `ocr`。OCR 后端自动探测：Windows 自带
`Windows.Media.Ocr`（经 PowerShell 调用，零依赖）→ `rapidocr` → `tesseract`；
结果缓存在 `frames/_ocr/<帧名>.txt`。灯箱里点「读画面文字」可以单帧验证：

材料里的每一段都带「画面文字」，模板提示词要求模型涉及公式/数字/参数时以它为准；
校验阶段还会检查图片引用是否真实存在、时间戳是否覆盖到片段。

## 目录结构

```
video_to_textbook/
├── app.py                     统一入口（无参数 = 起界面）
├── video_to_textbook.py       旧入口兼容层（参数原样透传）
├── pyproject.toml / uv.lock   依赖、锁文件与打包元数据
├── src/videotb/
│   ├── config.py              默认参数、ffmpeg 探测、API 预设、配置持久化
│   ├── cli.py                 命令行子命令：run / serve / list / rough / report / templates
│   ├── core/                  纯功能层（不依赖 HTTP，可单独 import）
│   │   ├── media.py           视频探测、ffmpeg 抽音频
│   │   ├── download.py        链接下载（yt-dlp / ffmpeg 拉流 / urllib 直链，三级回退）
│   │   ├── transcribe.py      Whisper 封装，流式解析进度
│   │   ├── frames.py          固定间隔 + 场景变化抽帧
│   │   ├── rough.py           srt 解析、时间窗/幻灯片对齐、改写提示词
│   │   ├── markdown.py        materials.md 生成
│   │   ├── llm.py             OpenAI 兼容客户端（urllib、重试、JSON 修补、连通测试、多模态消息）
│   │   ├── materials_package.py  素材包：materials.md + materials_index.json
│   │   ├── templates.py      模板注册表 + YAML 读取（子集解析，不依赖 PyYAML）
│   │   ├── router.py         路由：判断视频类型 / 模板 / 导出格式（LLM + 关键词兜底）
│   │   ├── generation.py     整篇生成 + 导出清洗（md / tex / ipynb）+ 本地降级
│   │   ├── lecture_doc.py    讲解文档装配：分章计划 → 逐章成文 → 速查/勘误/索引/自测
│   │   ├── validate.py       结构校验 → validation_report.json
│   │   ├── report.py         编排：素材包 → 路由 → 生成 → 校验
│   │   ├── report_structured.py  旧引擎：分段 JSON → 模板拼装（--engine structured）
│   │   ├── ocr.py             画面文字提取（Windows 自带 / rapidocr / tesseract，带缓存）
│   │   ├── vision.py          截图压缩成 data URL、dHash 去重、挑代表帧
│   │   ├── win_ocr.ps1        Windows OCR 调用脚本（纯 ASCII，PS 5.1 读文件才不乱码）
│   │   ├── workspace.py       工作区发现、产物列举、路径越界防护、zip
│   │   └── pipeline.py        阶段编排与按动作归一化的进度
│   └── server/                本地 Web 服务（标准库 http.server，无第三方依赖）
│       ├── app.py             路由 + 静态资源 + SSE
│       ├── api.py             REST 接口实现（含 /api/llm/test、/api/templates、/api/media）
│       ├── jobs.py            后台作业、日志缓冲、取消、密钥掩码合并
│       └── static/            index.html / app.css / app.js（原生 JS，无构建）
├── templates/                 报告模板（与参考项目同构：registry.json + 每模板一个 YAML）
├── tools/
│   ├── doctor.py              环境自检
│   ├── mock_llm.py            假的 OpenAI 兼容服务（离线测报告链路）
│   ├── test_lecture_doc.py    讲解文档装配自检（不需要模型和视频）
│   ├── test_download.py       下载功能自检（本地 http.server，不需要外网）
│   ├── test_transcribe_guard.py  Whisper 兜底自检（残片识别/退回模型/报错文案，不跑模型）
│   ├── test_picker.py         原生选择框自检（脚本语法/过滤器/降级，不真弹窗）
│   ├── test_file_sort.js      文件表排序自检（node tools/test_file_sort.js）
│   └── smoke_test.py          端到端冒烟测试（含报告段，自动拉起 mock）
└── legacy/                    0.1.x 单文件脚本存档（见 legacy/README.md）
```

设计上刻意做了四件事：

1. **core 不依赖 server**。`pipeline.run(settings, action)` 既能被 CLI 调，也能被作业线程调，Web 只是外壳。
2. **服务端只用标准库**。本地界面、路由和 SSE 无需安装独立 Web 框架，断网时也能启动。
3. **素材与产物分离**。`ai_input_package/` 是输入（可复用于别的模型/工具），`target_output/` 是输出（含原始返回与校验报告），重跑生成不用重新抽帧和 OCR。
4. **模板与代码解耦**。模板是 YAML 文件，换格式只用改文件；校验按模板的 `required_sections` 走，不写死章节名。

## 产物

一个工作区跑完长这样：

```
26_output_textbook/
├── audio/               16k 单声道 wav
├── transcript/          xxx.txt / .srt / .vtt / .json / .tsv（Whisper 原样输出）
├── frames/              frame_0001_000014s.jpg …（文件名内含秒级时间戳）
│   └── _ocr/            每帧的 OCR 结果缓存（<帧名>.txt），重跑不再计算
├── rough.md             按时间窗对齐：一段逐字稿 + 该段截图
├── rough_slides.md      按幻灯片对齐：一页截图 = 一节
├── materials.md         图文教材初稿（有 srt 时自动图文同节）
├── ai_input_package/    素材包（输入侧）
│   ├── materials.md
│   ├── materials_index.json
│   ├── route_result.json
├── target_output/       讲义（输出侧）
│   ├── _raw_generation.txt
│   ├── lesson.md         默认即「讲解文档」：目录 / 学习地图 / 分章讲解 / 公式速查 /
│   │                     术语勘误 / 页面对照索引 / 自测题（样例：docs/讲解文档样例.md）
│   ├── lesson.md | .tex | .ipynb
│   └── validation_report.json
└── manifest.json        本次参数、时长、用时、阶段、报告摘要（含校验结论）
```

正确姿势：`ai_input_package/materials.md` 是喂给模型的素材（也可以直接丢给网页版大模型），
`target_output/lesson.md` 是成稿；要 PDF 就在「导出」里选 LaTeX/PDF。
想换模板/换模型重来，素材包不用重建。

## 命令行

```bash
uv run --locked videotb serve [--host 127.0.0.1] [--port 8765] [--no-browser]
uv run --locked videotb download <URL> [-o DIR] [--cookies-browser chrome] [--max-height 720]
uv run --locked videotb run   --video V --out DIR [--action download|full|transcribe|frames|rough|materials|report]
uv run --locked videotb run   --url URL --out DIR        # 只给链接：先下载再跑
uv run --locked videotb list
uv run --locked videotb rough <工作区>
uv run --locked videotb report <工作区> [--template <id>] [--engine doc|structured] [--export auto|markdown|ipynb|tex]
uv run --locked videotb templates
uv run --locked python -m videotb ...  # 等价入口
```

`run` 保留旧参数：`--whisper-model --fixed-interval --scene-threshold --min-gap
--scene-check-step --save-width --jpeg-quality --disable-scene-detect --skip-whisper --transcript`，
新增 `--action --device --language --window --limit-seconds --url --ffmpeg`，
以及报告相关：`--template --engine --export --api-base --api-key --api-model
--chunk-sec --max-segments --offline-report --auto-report --media --ocr-engine`。

```bash
uv run --locked videotb templates                     # 列出模板：id / 导出类型 / 名称 / 说明
uv run --locked videotb report <工作区> --online      # 走配置里的模型
uv run --locked videotb report <工作区> --offline --media ocr   # 只建素材包 + 本地规则整理
uv run --locked videotb report <工作区> --engine structured     # 旧的分段拼装
```

## HTTP 接口

界面用的就是这套 JSON API，脚本里也能直接调：

```
GET    /api/health                版本 / ffmpeg / 报告 API / 输出根目录
GET    /api/state                 工作区列表 + 当前配置 + 运行中的作业
GET    /api/templates             模板注册表 + 引擎/导出选项 + API 预设
GET    /api/media                 画面通道：可用 OCR 后端与三档模式
POST   /api/ocr/preview           {ws, frame} 对单帧跑 OCR
POST   /api/llm/test              {settings} 测连通性：列模型 + 一次最小对话
POST   /api/jobs                  {action, settings} 起作业（action 含 report）
GET    /api/jobs/{id}/events      SSE：进度 + 日志（?since=序号 取增量）
POST   /api/jobs/{id}/cancel
GET    /api/ws/{name}/info|frames|md     md 支持子路径，如 target_output/lesson.md
GET    /api/ws/{name}/file/{path}        取图/取文件（含越界防护）
GET    /api/ws/{name}/download/{path}    附件下载
GET    /api/ws/{name}/zip                打包（不含音频）
POST   /api/browse  /api/probe           目录浏览、视频探测
```

## 配置

界面上的改动会落到 `.videotb/config.json`（已 gitignore），CLI 读同一份。
ffmpeg 按 **配置 → PATH → Windows 常见安装位置** 三级探测，不再写死绝对路径。

API 密钥来源，优先级从高到低：配置文件里的 `api_key` → 当前 provider 对应的
环境变量（如 `DEEPSEEK_API_KEY` / `OPENAI_API_KEY`）→ `VIDEOTB_API_KEY`。
不会把某个厂商的 Key 自动发给另一个厂商；切换地址/服务时旧 Key 会被清空。
接口只回 `abcd…wxyz` 形式的提示；前端提交 `***` 或空值时后端保留原密钥。

## 开发

```powershell
uv run --locked python tools/doctor.py
uv run --locked python -m compileall src              # 语法检查
uv run --locked videotb serve --no-browser  # 起服务，在另一个终端运行测试
uv run --locked python tools/mock_llm.py --port 8899  # 可选：单独起 mock 大模型
uv run --locked --extra notebook python tools/smoke_test.py            # 端到端：起作业→SSE→产物→报告→接口→越权
uv run --locked python tools/functional_test.py       # 离线功能测试：14 个模块 130+ 断言（不用 GPU、不联网）
uv run --locked python tools/api_test.py              # 接口测试：临时端口起真服务，逐个打接口（不占 8765）
uv run --locked python tools/test_regressions.py      # 安全/一致性：脱敏、路径、CORS、截断下载、VTT、旧 PDF
uv run --locked python tools/test_fixes.py            # 纯离线回归：tex 落盘 / 错误信息 / 档位 / 工作区过滤
```

`tools/functional_test.py` 覆盖 config / media / frames / rough / markdown / templates /
router / package / generate / validate / pipeline / workspace / jobs / cli / docx 下线，
可以用 `uv run --locked python tools/functional_test.py media frames` 只跑某几个模块；
`tools/api_test.py` 会另起 `127.0.0.1:0` 的服务实例，配置与工作区都落在 `.videotb/dbg/` 下。

`tools/smoke_test.py` 会真实跑一次流水线（复用已有字幕跳过 Whisper），
然后拉起内置的 `mock_llm.py`（假的 OpenAI 兼容服务）跑一遍完整报告链路，
断言素材包三件套、`materials_index` 字段、`route_result` 字段、讲义小节、截图引用、
`validation_report.passed`、模板切换、Notebook 导出与降级行为，最后清理 `_smoke_output/`。

其余 `tools/test_*.py` 都是**离线**自检（不联网、不用 GPU），改完随手跑一遍。
它们会在项目根下建 `_xxx_check_<随机>` 临时目录并在结束时删掉；
这类 `_` 开头的目录也不会出现在界面左侧的工作区列表里（`discover()` 会跳过），
免得测试残渣把「刚跑完」选中的工作区顶掉。

## 已知边界

- 转写质量取决于 Whisper 模型和音质；`small` 在 CPU 上可用，GPU 建议 `medium`。
- **Whisper 权重默认放项目里**（`models/whisper/`，可用「高级 → 转写 → 模型目录」或 `--whisper-model-dir` 改），
  不再往 `~/.cache/whisper` 写——受限账号 / 只读目录下那一步会直接 `PermissionError [Errno 13]`。
  权重只需下一份：换目录时会**硬链接/复制**本机已有的模型，不会重新下载；下载失败会自动退回
  本机已有的最好模型并说明原因，中断留下的半截文件（体积明显偏小的 `*.pt`）会被当成残片清掉。
- 场景变化抽帧对「整页 PPT 慢切换」的视频效果好，画面几乎不动的口播视频会退化成固定间隔抽帧。
- **OCR 认不出公式**：Windows OCR 对 LaTeX 级公式只能给出残缺符号（`〈 傅里叶变换 + 0 0`），
  它能证明「这一页在讲什么」，但不能替代人工核对公式；讲义里的公式仍建议对着截图校对。
- **生成质量取决于模型**：0.6B 能按页写出「在讲什么」，但深层解释会偏薄，偶尔有页交白卷
  （会用原话兜底并记进 warnings）。要教材级文字就换 DeepSeek / GPT-4o 这类模型（`--mode doc` 更连贯）。
- **分章质量同样取决于模型**：章节划分失败时按页数等分（4 页一章），此时章标题只能写成
  「第 a–b 页：<首句>」——离线模式就是这样；有模型时标题会是知识点短语。
- **长视频会截断**：素材页数受 `report_max_segments` 限制（默认 30，下限 6），超出的页会先合并；
  1 小时视频建议 24~40 页。
- 页面合并会保留主图，但被并入的页可能在正文里只剩 `other_frames` 列表，需要人工确认。
- 单次生成受输出 token 限制（讲解文档每章 600~1600 token，逐页模式每页 420 token）。
- Windows OCR 走 `win_ocr.ps1`（子进程 + 管道读 stdout）：在限制管道/沙箱的环境里会静默返回空文本，
  表现为「画面文字一栏全空、讲义只剩音频」——换个普通终端跑即可。
- 界面是单用户本地工具，默认只允许 loopback；跨站 API 请求会被拒绝。
  非本机 `--host` 默认拒绝启动，确需局域网访问须显式设置 `VIDEOTB_ALLOW_REMOTE=1`
  并自行加反向代理认证；不要把端口直接暴露到公网。
- **DOCX 导出已下线**：产物只有 Markdown / LaTeX+PDF / Notebook / 工程树四类
  （界面、`/api/ws/{name}/docx`、`--action docx`、`md2docx` 子命令都已移除）。
  历史工作区里已有的 `.docx` 不会被删，仍可在「文件」页下载。
