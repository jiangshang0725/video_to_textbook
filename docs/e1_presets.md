# E1 四类受众预设与交付契约

本文规定一份已冻结的视频证据如何生成四种可验收的成品。产品计划把生成与导出列在阶段一 B1–B3，把用四组视频验证成品列在 E1。下文是实现与验收约定。证据包沿用 v1.0，工作区归档沿用双发布指针和 SHA-256 闭包。[产品计划](../PRODUCT_PLAN_CODEX_ASTRA.md) · [证据契约](evidence_pack_v1.md) · [发布契约](release_policy.md)

## 1. 四个稳定 ID

内置定义首版均为 `version: "1.0"`。ID 用于配置、重试、测试和历史回放，显示名可翻译。每份定义登记基础模板、兼容模板、块规则、短提示、缺证处理和下表的导出组合。涉及生成或验证行为的修改发布新版本，已发布稿保存当时的定义摘要。

| ID 与对象 | 基础模板与必选内容（按阅读顺序） | 有证据时加入的内容及缺项处理 |
|---|---|---|
| `academic` · 高校教师、学生 | `lecture_document`。学习目标 → 分章概念、定义或定理及适用条件 → 结论 → 章末练习、答案与解析。可显式换用 `markdown_lesson`、`math_course_markdown`、`math_derivation_notes`、`math_course_tex`、`math_derivation_tex`、`physics_course_tex` 的学科写作规则。 | 有推导时逐步列式并说明变形理由，有算例时列原题数据、过程与结果，有量纲时列单位。负号、分母、上下标定位板书帧。板书不可辨时引用可辨字幕并标出待核符号。无法证实的式子留缺项。纯概念课记录省略推导的原因。 |
| `dev` · 开发者、编程学习者 | `code_ipynb`。目标 → 环境与依赖 → 解释和示例交替 → 验证方法与预期/已观察输出 → 有据可查的注意点。标明每个示例是否依赖前置单元。 | IDE 图、终端输出、OCR 纠错、版本与常见报错均需出处。只含终端或其他语言可出阅读稿。Notebook 模式缺可执行 Python 时回报原因及阅读稿选项。显式选工程树时复用 `langchain_project` 或 `langgraph_project`。 |
| `enterprise` · 培训负责人、岗位学员 | `software_manual_docx`（注册表导出类型为 `markdown`）。先说明完成目标，再列前置条件、编号操作、各步的可观察完成判据、术语与出处、考核题和答案解析。 | 在对应步骤附可定位的菜单、按钮或状态截图。字幕可支持无图步骤。已知异常给出症状、处置与确认方法。讲者未给的企业政策、审批角色、异常处置列入「待确认」。无可核判据的关键步骤阻断 SOP 发布。 |
| `creator` · 知识博主、专栏编辑 | `general_markdown`。导语 → 观点及论证 → 有据的例证或转述 → 收束。保留限定语，标清说话者可确定的观点和事实来源。 | 有可核原句才用直接引语。图表、演示或有信息的板书附图注与来源。人脸与图同框时按信息区选择。纯口播可零图。没有独立算例或案例时沿用有出处的论证，禁止另造故事。 |

### 交付组合

下表列出首版的全部组合，文件均位于该场景的 `deliveries/<run_id>/`。粗体表示主件。表中的 MD、TeX、PDF 和 Notebook 分别写入 `lesson.md`、`lesson.tex`、`lesson.pdf` 和 `lesson.ipynb`。题库固定交付 `quiz.json` 和 `quiz.csv` 两件。`report_export` 沿用单个字符串，界面用展开后的文件名展示结果。每个场景另存 document、route 和 validation 供复核。

| ID | `auto` 默认（主件加粗） | 显式 `report_export` → 实际组合（主件加粗） |
|---|---|---|
| `academic` | **MD** + TeX。编译成功时附 PDF | `markdown` → **MD**。`tex` → MD + **TeX**，编译成功时附 PDF。`pdf` → MD + TeX + **PDF** |
| `dev` | MD + **Notebook** | `ipynb` → MD + **Notebook**。`markdown` → **MD**（阅读稿）。显式工程模板配 `auto` 或同名工程导出 → MD + **generated_project/**。单独指定旧工程导出名时选同名模板。 |
| `enterprise` | **MD** + 题库 + bundle.zip。编译开启时附 TeX 并尝试 PDF | `markdown` → **MD** + 题库 + bundle.zip。`tex` → MD + **TeX** + 题库 + bundle.zip，编译成功时附 PDF。`pdf` → MD + TeX + **PDF** + 题库 + bundle.zip。`bundle` 取默认组合，以 **bundle.zip** 为下载入口 |
| `creator` | **MD** + bundle.zip | `markdown` → **MD**。`bundle` → MD + **bundle.zip** |

编译开关沿用 `report_pdf`。默认尝试编译而环境缺 TeX 或编译失败时，保留有效的 TeX 源文件，记 `pdf_unavailable` 并展示原因，文件清单只列成功交付。在预设路径显式请求 `pdf` 时要求交付 PDF，预检检查编译器，候选阶段检查编译结果、PDF 可读及页数。本次显式要求 PDF 会覆盖已保存的关闭编译偏好。本次请求同时关闭编译并要求 PDF 时返回组合冲突。工程交付沿用逐文件清单、README 与现有工程校验。题库的两份文件使用同一题序。Academic 章末练习和答案也从本稿的同一组题目对象渲染。

## 2. 在采集前解析请求

1. 先区分来源。同一字段以本次 CLI/Web 明示值覆盖已保存设置，`auto` 解除该字段的固定选择，`audience_preset=[]` 解除受众选择。保留原请求供校验。不得先经 `Settings._coerce()` 把未知模板或格式折回默认值。对没有预设的请求保留现有模板、格式、引擎和自定义模板行为。
2. 非空选择按顺序逐个解析。先查显式模板和显式格式。二者均给出时必须同时成立。模板未给时，显式工程格式选对应工程模板，其余用该预设的基础模板。格式未给时用表中 auto 列。内容路由仅在仍有未定项时提供分类或学科提示，不能替换选定的场景、模板或硬性格式。学科 TeX 模板在预设路径贡献公式规则和版式，由同一份块数据同时渲染阅读稿。
3. 首版内置模板兼容范围就是第 1 节列出的 ID。工程模板仅用于 Dev 工程组合。已知自定义模板仍可单独显式使用并执行现有在线预检。与预设合用前需要可校验的块适配声明。现有自定义模板没有此声明，返回可改用的基础模板或无预设模式。结构化旧引擎只接受现有 `course/lecture/lab` 路径。首版预设使用 `doc`。显式 `structured`、仅 structured 可用的 `vision` 与预设冲突时列出 `doc + ocr/off` 和旧模式选项。
4. 多选时，一组显式模板/格式约束应用到每个场景。例如 `academic,creator + markdown` 合法。`academic,dev + tex` 指出 Dev 冲突，列出取消全局格式或分开提交的方法。任一静态冲突先拒绝整个请求，不能先发起下载、ASR、OCR、模型调用或创建后台作业。已取得证据之后才可判断的缺代码、缺步骤等问题按子 run 单独返回。纯采集动作忽略生成偏好。

Web 创建作业前复用 CLI 和库使用的解析器。语法/未知 ID 返回 HTTP 400（`invalid_audience`、`unknown_template` 或 `unknown_export`），已知但不兼容返回 422（`preset_conflict` 或 `missing_capability`）。错误体含 `error,code,audience_preset,conflicts[],allowed[]`。每条 conflict 给出场景、字段、原值和原因。allowed 给出可直接重提的模板、格式和展开文件清单。原有模板资源 GET/更新不存在仍返回 404，活动作业/发布修订冲突用 409。CLI 打印同一原因和可选组合。保留参数解析错误、配置失败和运行期报告失败各入口既有退出语义。

## 3. 字段、作业快照与读者

| 位置 | 写入、读取及兼容约定 |
|---|---|
| Settings / 库 | 增加 `audience_preset: list[str] = field(default_factory=list)`。写出总是有序数组。缺字段的旧配置读为 `[]`。输入边界接受单个合法 ID 作为一项，单值 `"auto"` 或空数组清除，数组内按首次出现去重。混入 `auto`、未知 ID 或非字符串元素报 400/参数错误。程序调用 `generate_report(..., audience_preset=...)` 使用同一规范化规则。 |
| CLI | `run`、`report` 增加可重复 `--audience`。例如 `videotb report <工作区> --audience academic --audience dev`。参数缺席继承 Settings。`--audience auto` 单独出现可临时关闭预设。已有 `--template`、`--export` 的值继续生效。新增 `pdf/bundle` 仅在兼容预设下受理。 |
| Web | `GET /api/templates` 新增 `audience_presets[]`（ID、版本、显示名、模板、允许组合）与 `current_audience_preset`。`presets`、`#f-preset`、`PRESETS` 继续表示模型供应商。生成表单首行独立多选，首选「沿用自动路由」，`readForm/fillForm` 单独读写数组。选择模板时显示默认格式但仅在用户确实选定后写入 `report_export`。启动前列每个场景的主件、附带件、条件 PDF 和可复用的当前证据。 |
| HTTP / job params | 保存偏好用 `POST /api/settings` 的 `settings.audience_preset`，省略字段保留已存偏好。新版作业显式发 `{"action":"report","ws":"示例","settings":{"audience_preset":["dev","creator"],"report_template":"auto","report_export":"auto"}}`。旧 HTTP 客户端在作业请求缺该字段时按无预设执行，不借创建作业清除已保存受众。将逐项解析计划冻结到 `job.params.audience_preset` 与 `job.params.delivery_plan[]`，含版本、模板摘要、请求格式、计划文件及 PDF 必选性。设置后改也按原快照运行。轮询与 SSE 共用同一结果。 |
| manifest / 结果 | 根 `manifest.json` 的 `audience_preset` 是最近一次报告尝试的有序数组。`delivery_attempts[]` 列本次各项状态、错误、run ID。`deliveries[]` 由成功发布指针投影，各项含 `run_id,audience_preset`（单项 ID）、`preset_version,template_id,template_hash,pack_id,evidence_release_sha256,revision,release_sha256,primary,artifacts[],validation`。primary 用工作区相对路径，artifacts 给 kind、path、sha256。旧 manifest 缺字段按无预设读取。旧 `report` 对应原报告发布指针。Web 在新作业结果中按场景开主件，自动路由仍能打开 `target_output/` 或根 `report.md/report.json`。 |

预设作业在同一 E（证据清单摘要）上生成多个子 run。一个场景成功即可发布。其他场景失败时作业使用既有终态 `error`，结果逐项列 `published/failed/canceled`，可打开成功项，仅对失败项重试。CLI `full` 在采集完成而报告失败时沿用报告阶段失败分支（退出 2），独立 `report` 校验失败退出 1。重试取该项冻结计划、原 E 和最后成功修订。若当前 E 已变化，可在独立工作区回放原 E，或使用当前 E 开新 run。同一预设当前指针采用修订比较，过期写入返回 409。

## 4. 共用生成链路和证据块

1. 在现有 `build_package` 的证据提交点之后固定 `pack_id,E`、材料投影和帧摘要。为每个场景分配稳定的子 run ID。按 `evidence_segment_ids` 将压缩投影映回包内段，传入可用 cue/帧目录。模板、受众与导出格式仅影响下游指纹。
2. 从现有基础模板及讲解稿装配器复用学科写作、按章组织与公式约束。对预设路径建立一次共用的块生成入口，输入为模板内容规则、场景短提示、证据目录、期望块结构。原 YAML 中「只输出 Markdown / TeX / ipynb」和示例标题留给原入口。块入口提取明确登记的内容规则，另给唯一的块输出约定。避免把相互排斥的格式指令一起发给模型。在线与离线共享装配、验证、渲染和提交，离线从已有 cue、OCR 和帧提取有据内容。
3. 场景短提示分别要求 Academic「写出条件、每步依据与例题原数值」，Dev「把解释、源码、前置和观测分开，OCR 修订同时给原行、建议行和支持它的 ASR 原句」，Enterprise「每步写可观察的完成判据，为答案和处置给来源」，Creator「引语保留原措辞及说话者，改写用转述，图注说明图提供的证据」。这些差异由块规则校验。预设渲染只采用已选图，绕过旧版逐页补图与空标题填充。
4. 每个子 run 存 `deliveries/<run_id>/document.json`，字段为 `schema_version,run_id,pack_id,evidence_release_sha256,audience_preset,preset_version,template_id,template_hash,revision,blocks[],questions[],omissions[]`。块至少有 `block_id,kind,body,refs[],status`，按渲染顺序排列。由程序分配稳定 ID，编辑保留旧 ID。渲染顺序与 ID 解耦。题块引用 `question_ids[]`，学习提示用 `derived_from[]` 指向已有块并继承来源。可选块缺失记录 `kind,reason`。必选事实无依据留草稿并返回 `insufficient_evidence`。来源未给的政策或版本可用明确的缺项提示。
5. 每条精确 ref 采用 `{segment_id,cue_ids[],frame_ids[]}`，包 ID 继承文档。至少一个成员，对照包内段成员及半开时间区间逐个校验。引语可给 `spans:[{cue_id,start_char,end_char}]`，按原 cue 的 Unicode 码点、0 起半开区间取回逐字文本。跨段分别引用，跨页 cue 可以是同一 ID。旧稿仅有段位置标为 `segment_only`，供待复核展示。事实块及已发布题必须有可验证的来源。排版块允许空 refs。MD、TeX、Notebook、题库和预览均按同一 document 修订渲染。

## 5. Notebook 契约

* **单元。** Dev 导出写 nbformat 4.5，使用 `nbformat` 建造并验证。标题、依赖、预期输出、解释用 Markdown cell。有来源且语法完整的 Python 用 Code cell。每格有合法唯一的稳定 `id`（来自 block ID 和单元角色）、`metadata.videotb.block_id`、`metadata.videotb.refs`。Code cell 另存 `depends_on: [cell_id,...]` 和 `execution_scope: standalone|sequence`，要求拓扑顺序且无环。`kernelspec` 对应指定 Python kernel，语言版本来自已知目标环境，未知时省略版本。发布时 `outputs=[]`、`execution_count=null`。
* **依赖与结果。** 在 `metadata.videotb.dependencies[]` 登记 `{name,version,source,refs}` 并渲染为阅读稿及 Notebook 环境表。source 区别课程明示与代码 import 推知，stdlib 单独标记，不从 import 名猜 PyPI 分发名。版本未知用 null 并显示「未指定」。示例后显示输入、检查方法、证据中观察到的输出或有依据的预期。仅观察到输出时引用对应 cue/帧。未给输出时给出可操作检查并标「待运行验证」。导出校验记录格级语法、依赖关系和运行状态 `not_run`。课程截图不是内核执行记录。
* **语言降级。** Bash、PowerShell、SQL、JS、IPython shell/magic、残缺代码、未辨明语言以带语言/原因的 Markdown 围栏保留。现有 `to_notebook` 接受无标签围栏，预设路径只将有语言依据的 Python 转为 Code cell。OCR 行有歧义时展示原行和建议、保留引用。Dev Notebook 必须同时含说明和至少一格可执行 Python。缺少代码时返回 `no_executable_code` 并给 `dev + markdown`，不得以示例占位通过。工程模式额外验证生成树。
* **验证。** 复用 `write_notebook` 的写件接口和 `_as_notebook` 的原生 JSON 输入分支。保留合法单元、媒体引用和许可展示的 metadata，校验 ID/refs，清空执行残留。按上述规则降级无法证实的代码。声明独立运行的格须带齐 import、输入和依赖说明。依赖前文的格标明所需 cell ID。验收用审核过的固定夹具，在断网的临时 kernel 分别测试新 kernel 单独运行与依赖顺序运行，断言标量/输出并存测试日志。生产导出只做结构、引用和 Python 静态语法校验。显式或默认需要 Notebook 时缺 `nbformat` 在预检返回 `missing_capability`。MD 与旧模式不引入此依赖。

## 6. 题库交换格式 v1.0

`quiz.json` 使用 UTF-8。顶层 `{schema_version:"1.0", pack_id, run_id, revision, audience_preset, questions:[...]}`，版本、包 ID、run ID、受众 ID 为字符串，revision 为从 1 开始的整数。questions 是有序数组，与 document 的可交付题顺序一致。每题的必需字段如下。

| 字段 | 约束 |
|---|---|
| `id,type,stem,objective` | id 是同一课程稿内稳定、唯一的非空字符串。type 枚举 `single_choice,multiple_choice,short_answer`。题干与培训目标均为非空文本。 |
| `options,answer` | 选择题至少两个 `{id,text}` 选项，ID 题内唯一。`answer={"option_ids":["B"]}`，单选恰一项，多选至少两项、无重复且均在选项中。简答题 `options=[]`，`answer={"reference_text":"…","rubric":["可核评分点",...]}`，参考答案和至少一个评分点非空。 |
| `explanation,refs,review_state` | 解析解释判定依据。refs 沿用第 4 节，须能支持答案和解释。review_state 取 `source_checked`（已通过来源与结构检查）、`approved`（人工确认）或 `needs_review`。缺出处、缺解析、答案冲突的草题保留在 document，阻止其进入交付题库和正文答案页。Enterprise 至少一题可交付，空集返回 `no_publishable_questions`。 |

同一题 id 同时供 SOP 考核区、答案页、JSON、CSV 引用。旧 structured 的 `{q,a}` 可转简答草题。旧讲解稿从章与已有题目生成位置接入，无法核实定位时记 `needs_review`。禁止从旧答案反推不存在的字幕。

`quiz.csv` 使用 UTF-8 BOM、逗号、CRLF 和标准 CSV 双引号规则，每题一行。固定表头如下。

```csv
schema_version,pack_id,run_id,revision,audience_preset,id,type,stem,options_json,answer_json,explanation,objective,refs_json,start_ms,end_ms,review_state
```

三个 `*_json` 列为单格 UTF-8 JSON，保留数组、选项 ID、评分点与引用。时间列用来源与所引段交集的最早起点和最晚终点（帧按 `[at_ms,at_ms+1)`），间断以 refs 为准。导入先用标准库 `csv` 解引号及换行，再解 JSON、核对包/题 ID、枚举、答案与时间，报错附行号和列名。对以 `=`、`+`、`-`、`@` 开头（含前导空白）、以制表/回车开头或原本以单引号开头的文本字段，在 CSV 最前面加一个 ASCII 单引号。本格式读回时验证规则并仅移去这一层。JSON 保留原文。通用表可导入电子表格。指定 LMS 时另用其官方样表映射题型、答案 ID 和评分点，通过该系统一次真实导入才声明兼容。

## 7. 便携知识包与发布闭包

每个 `bundle.zip` 只装一份已验真的场景修订。以下是 Enterprise 成功生成 PDF 时的 ZIP 根。Creator 用同一布局，仅收录所选文件和实际使用的图片。

```text
manifest.json
lesson.md
lesson.tex
lesson.pdf
quiz.json
quiz.csv
assets/<sha256>.jpg
evidence/index.json
```

* **选件与寻址。** 从该场景冻结的文档、交付表和图引用选件，不扫描工作区。包内 MD 的普通图、指向图的文本链接、TeX 引图及 Notebook Markdown 单元（共用导出器）按各文件在包内的位置重写到 `assets/<sha256>.<ext>`。同一字节只入包一次。PDF 校验最终字节。零配图场景可没有 assets 条目。`evidence/index.json` 仅含引用所需段、cue/帧 ID、时间、可披露摘录、来源和帧摘要及对应包内资产路径。许可范围来自已登记来源，未知显示「未确认」，不推定公开转载授权。
* **包内完整性。** manifest 含 `bundle_version,run_id,revision,audience_preset,preset_version,template_hash,pack_id,evidence_release_sha256,document_sha256,primary,files[],figures[],sources[]`。primary 指向可阅读的包内文件。每个 member 在 files 表有唯一的 `{path,kind,sha256,size}`，按 path 排序，记录改写后的字节。manifest 自身从 files 表排除。来源保留允许披露的来源 ID 和许可范围。包内禁止绝对路径、越界链接、重名、大小写冲突、链接文件、原媒体/音轨、原始模型响应、凭据、缓存、其他修订。先写临时归档，重新打开验成员、引文、图片与摘要，再原子替换。
* **原子提交。** 预设稿建议新增独立 `delivery` 清单版本和 `.videotb/delivery_releases/<D>/manifest.json`，D 取清单规范字节 SHA。指针 `.videotb/deliveries/<preset_id>.json` 选中该场景最近成功的 D。冻结 manifest 正向枚举 `deliveries/<run_id>/{document.json,route_result.json,validation_report.json,...}` 下准确的文件、图与对应 E，含主件、全部承诺的附件及 ZIP 哈希。先冻结同修订正文和证据引用，再在候选中构造包并校验，最后提交 D。包内只记 document 摘要和 E，避免 D 或 ZIP 把自己的哈希写进自身。下载仅解析已发布且通过校验的 D。同一 run 的重试复用该 ID，原字节重提复用 D。创建者比较 E 与该场景基础修订。同卷准备、锁内切指针、镜像回放、引用保留沿用发布契约。
* **两种下载。** 新入口 `GET /api/ws/{name}/bundle?run_id=<id>&revision=<n>` 从受管清单读取已发布附件。未知 run 或该场景没有便携包时返回 404。采用分块响应，断开清理请求临时文件。既有 `/api/ws/{name}/zip` 仍用于恢复工作区，按当前 E、旧报告 R（若有）和每个选中 D 的指针/清单递归收齐其 E、包、投影和资产。R 与 D 可来自不同 E。工作区 ZIP 按冻结字节验真。根摘要可重建。保留根与 GC 固定所有当前 D、保留的历史 D、失败重试和导出在途引用。沿用发布契约的最近三次策略（每场景单独计数）。旧键与 v1/v2 清单继续分派给旧读者。知识包只供离线阅读、编译及题库交换。工作区恢复以原 ZIP 验收。

## 8. 文件落点与验收

下表中的包路径均相对 `src/videotb/`，`tools/` 和根 `templates/` 相对仓库根。本次约定的新增文件留给实施阶段。

| 落点 | 改动边界与第一组断言 |
|---|---|
| `presets/{academic,dev,enterprise,creator}.json`、`core/presets.py`、`core/templates.py`、`core/router.py` | 载入四份版本定义、模板能力和纯解析函数。根 `templates/*.yaml` 对应包内 `src/videotb/templates/`。从源码和安装包各加载一次，比较 ID、规则及摘要。在 `pyproject.toml` 声明新增预设资源和可选 Notebook 依赖。 |
| `config.py,cli.py,core/pipeline.py,server/api.py,server/jobs.py,server/static/index.html,server/static/app.js` | 共用预检、透传有序数组、固化计划、展示逐项产物。用 `tools/test_presets.py` 跑四对象 × 默认/显式/冲突矩阵，测去重、auto、缺字段、未知 ID、模板已删、多选全局冲突、旧 Settings 和自定义模板离线。用 `tools/api_test.py` 验证 400/422/409、无启动副作用、旧客户端、SSE、供应商选项独立。 |
| `core/report.py,core/generation.py,core/lecture_doc.py,core/report_structured.py,core/validate.py` | 共用 document、块/题 ID、已选图、首次和最终验证。边界夹具使用 12.4–15.1 秒同一 cue 跨 14 秒换页的两帧，断言第二个公式/格引用第二帧。Academic 算例保留负号且无补造坐标。Enterprise 截图能定位步骤。Creator 引语从原 cue 切片复得，纯人脸零配图。仅切预设时 ASR/抽帧/OCR 调用次数均为零。 |
| `core/generation.py,core/exporters.py,core/validate.py`、`tools/test_output_contract.py` | 复用 `md_to_tex/compile_tex` 与 Notebook 写件入口。验证同一 Academic 的 MD/TeX/PDF 数字、公式、图注和图 SHA。固定 TeX 环境实际编译中文、跨页表、数学式并查看页面。验证无编译器和编译失败的可选/硬要求两条路径。验证 Notebook 混合 Python/终端、格 ID、依赖/未知版本、独立/有前置的执行、错误语法、零代码及阅读稿重提。保留旧 `lecture_document + ipynb` 可全是 Markdown cell 的测试。 |
| `core/quiz_export.py,core/bundle.py,core/workspace.py,core/publication.py,server/app.py,server/api.py` | `tools/test_delivery_exports.py` 往返单选、多选、简答、中文、引号、逗号、换行、真实前导单引号及公式前缀。对重复选项、悬空答案和外包引用报错。ZIP 移到异名空目录断网检查每个成员摘要、相对图、零图、仅选中修订、无本机路径。更换当前包后旧 D 仍下载原图。篡改资产、漏附件或磁盘写满必须保留前一 D。工作区 ZIP 解压后原样重提，验证不同 E 的 R/D 仍可回放。 |
| `tools/test_evidence_pack.py,tools/test_regressions.py,tools/test_output_contract.py` | 并发 CLI/Web 同一场景如果基础修订过期只允许一笔提交。不同场景在同一 E 上可各自提交。让 Academic PDF 成功、Dev 缺代码，任务报告失败且已发布 PDF 可读。只重试 Dev，Academic 指针/摘要与证据修订不变。取消/崩溃后验证旧稿、旧 `target_output`、structured 根稿、工程及自定义模板契约。 |
| E1 黄金集 · `tools/eval_golden.py,tools/test_eval_golden.py,eval/golden/annotations/` | 按计划四组各两支开发片、一支锁定片。逐片记受众、版本、E、模板、预计/实际交付、首稿与最终验证、失败项、耗时和 token。首稿在任何补图/补章节/修复前取样。缺值明列。建议线按开发基线冻结，首次 ≥10/12 且每组 ≥2/3，最终 12/12，断链和悬空引用为零。预先给纯命令行样本登记阅读稿任务，已计划为 Notebook 的样本缺代码时计失败。临时夹具和模拟 PDF 编译不计入真实片验收。 |

## 9. 待产品确认

1. Enterprise 默认交付在无 TeX 时是否可用 Markdown、TeX 源文件、题库和便携包放行？本文按可放行设计。选择合同要求的 PDF 时必须成功编译。
2. 首个要承诺导入兼容的 LMS 及版本是哪一个？通用 CSV 可先按本契约实现，平台兼容需要产品提供一份目标系统样表和可验证的导入结果。
3. Enterprise 正式题库是否要求逐题人工签核？本文允许有来源和解析且通过校验的 `source_checked` 题发布。如要求人工签核，题库发布条件改为仅接受 `approved`，相应放行依赖复核入口。

## 10. 本地使用

- 同一工作区生成多份交付：`videotb report <工作区> --audience academic --audience dev --offline`。Notebook 可用 `videotb[notebook]` 安装所需依赖。预设报告优先读已发布的证据；更新字幕、抽帧或 OCR 后用素材阶段发布新证据。
- Web 的「报告与导出」支持多选，作业结束后逐项展示可打开的成品及失败原因。可点「重试此场景」，也可执行 `videotb report <工作区> --retry-run <run_id> --offline`。重试沿用原证据和冻结计划。改变条件或接入新证据时可新建作业。
- 工作区成品目录为 `deliveries/<run_id>/`，冻结文件位于 `.videotb/delivery_releases/<D>/deliveries/<run_id>/`。Web 根据已发布清单下载，工作区 ZIP 从冻结文件重建当前场景目录并保存所需证据。
- 离线整理采用字幕摘录、OCR 原文和保守的结构规则。Dev 遇到纯终端操作或证据不足时可改用 `--audience dev --export markdown`。题库的 `source_checked` 表示来源与结构检查通过，人工教学质量验收可继续核对题目、答案与课程目标。
- Academic 正式讲义依概念、定义、推导与算例组织。正文、图注和练习连续呈现，时序引用保留在证据包和 `document.json` 的 `refs` 中。本地规则在缺少撰稿输入时输出标明用途的字幕摘录。库调用可用 `generate_report(..., academic_draft=...)` 发布与当前证据包对应的人工编写稿，沿用证据校验和发布流程。
- 自动撰稿时选择 Academic、跟随模板导出和可用的写作模型。默认产出 Markdown 和 TeX，可编译时附 PDF。生成服务失败时作业会显示错误，已有讲义仍可打开。
- 一次成文模式只发送本次证据和撰稿要求。关闭 `report_repair`（CLI 为 `--no-repair`）后，每个场景只发送一次模型请求，响应或内容校验失败时直接报告错误。
- Academic 使用 OpenCode Go 的 DeepSeek V4.1 Flash 且画面通道开启时，同一请求附带最多 12 张沿视频分布的去重截图。模型可从这组截图中选图、写图注并确定插入位置。讲义引用对应证据包里的原始截图，关闭画面通道时跳过截图输入。
