# P1-4 工作区发布契约

本文规定下一版写者、读者和 ZIP 导出的共同验收条件。P1-3 已将证据提交与报告提交拆开。P1-4 沿用这两个提交点，给 release 清单单独增加版本号。证据包继续使用 `schema_version="1.0"` 和原有 `pack_id` 算法。[证据包 v1.0](evidence_pack_v1.md)

E0 的线性代数和 Python IDE 样本各有 9 帧，分别有 110 和 372 条 cue，两份离线报告均曾通过校验。学术样本随后改导出 Notebook 时，因无代码单元校验失败，证据已成功发布。该基线没有验证 ZIP 解压后重提。现有 `export_zip` 会漏掉旧清单列出的 WAV，还会随 `.videotb/` 漏掉报告指针与报告快照。仅检查解压后的 Markdown 可读，无法检出这两种缺失。

## 两个提交点

下表的路径均以工作区为根。`E` 表示某次 evidence release 的清单摘要，`R` 表示某次 report release 的清单摘要。

| | Evidence release | Report release |
|---|---|---|
| 当前指针 | `ai_input_package/evidence_pack.json`，完整包内含 `pack_id,release_sha256,publication_revision` | `.videotb/report_release.json`，含生成时的 `pack_id`、报告的 `release_sha256` 和独立的 `publication_revision` |
| 冻结位置 | `ai_input_package/releases/<E>/manifest.json` 及该清单的工件 | `.videotb/report_releases/<R>/manifest.json` 及该清单的工件 |
| 负责的数据 | 原件由 `ai_input_package/packs/<pack_id>/evidence_pack.json` 和 `ai_input_package/assets/sha256/` 保存。E 固定此次使用的材料索引、材料正文及输入别名 | R 固定引擎、主交付、验证结果、图引用以及实际使用的 `pack_id,evidence_release_sha256`。同一包采用不同合页预算时，仍可找回该报告读过的投影 |
| 发布条件 | `build_package` 完成，包及资产校验通过，投影齐全，即可提交 | `generate_report` 针对已提交的 E 运行。doc 必须通过目标格式校验。structured 必须能解析生成的 JSON，且正文、章节配图与清单一致。二者都须通过文件和引用校验 |

证据成功后即使报告校验失败、取消或模型报错，新证据仍可打开。已有报告继续由原指针提供，首次失败时没有报告指针。失败详情写任务状态，不能把失败草稿或上一次的 validation 作为本次成功结果。根目录 `manifest.json` 是状态与展示摘要。每次读取都以两个发布指针核对摘要。

## 清单和文件的必备性

新清单使用 `manifest_version: 2`。两种清单均含 `kind`（`evidence` 或 `report`）、`pack_id`、`files`、`optional`。后两项都是按 path 排序的 `[{path,sha256}]` 数组，可选表无成员时写 `[]`。evidence 另含 `aliases`。report 另含 `engine,evidence_release_sha256,primary,figures`。其中 `primary` 是工作区相对路径，指向主交付文件或有逐文件清单的工程目录。

两表的 path 同时给出 release 内文件位置和工作区内的镜像目标。表间路径互斥。清单自身单独必备，目录名必须等于其规范 JSON 字节的 SHA-256，使用 `evidence.canonical` 计算。修订号、时间、机器路径、镜像状态和前次删除记录均留在清单外。同包同清单重提复用原目录和当前修订号。

| 对象 | `files` 或等效的必备依赖 | 可以缺失的内容 |
|---|---|---|
| Evidence | `ai_input_package/materials_index.json` 和 `ai_input_package/materials.md`。当前指针、按 ID 归档的包、包内所有非空 `asset_relpath` 和每笔 alias 的来源可从工作区根定位，均须验真。它们由引用闭包提供，各 release 无需再存一份 | 本次产生的根 `materials.md,rough.md,rough_slides.md` 可列入 `optional`。无图的包允许零帧，只有 TXT 的包允许零 cue。已存在的帧记录或字幕原件依然逐项必备 |
| Report / doc | `ai_input_package/route_result.json`、`target_output/validation_report.json`（`passed=true`）、主交付，以及本次成功返回的每份 deliverable。MD、原生 TeX 各按实际入口列文件。从 MD 派生 TeX 或 Notebook 时同时列阅读稿和派生文件。PDF 成功返回才列入。工程按 `target_output/generated_project/` 下本次生成的常规文件逐个列入 | 可将 `target_output/_raw_generation.txt` 列入 `optional`。未请求或未成功产出的附加 PDF 无清单项，不能在导出结果里承诺该 PDF |
| Report / structured | 根 `report.md`、`report.json` 及两者实际引用的资产。报告清单的 `primary` 为 `report.md` | 无 doc 路由、doc 校验文件的要求。空图列表有效 |

安装、复用已存在的 release、恢复和 ZIP 写出共用同一校验器。必备文件或依赖缺失、任一已存在条目哈希不符，都要报出类型、release 摘要和相对路径。仅 `optional` 中的缺件可跳过，相应镜像和下载链接也应撤下。未生成的文件直接省略条目。禁止把已承诺的交付、报告配图或有原件的字幕降为可选。先验证完整闭包再写镜像，避免校验到一半才发现坏件。

## 音频、字幕与配图

* **音频。** 两种 release 和默认 ZIP 均不装入音视频字节。以音频为主输入时记录 `sources[kind=audio].sha256` 和 `asset_relpath=null`。由视频提取音轨时保留视频主来源，成功的 `processing[stage=audio].output_sha256` 为 WAV 原字节摘要，ASR 的 `scope` 和音频输入摘要指向该值。本地 `audio/*.wav` 或缓存可以保留供重转写使用。新抽取的 WAV 在清理暂存前按摘要校验并安装到本地音频入口。恢复或导出 release 均不需要该 WAV。显式重转写时才查找字节并验摘要，缺失则要求提供匹配媒体。
* **兼容入口。** `aliases[]` 采用 `{path,asset_relpath,sha256}`，按 path 排序。只允许从该 pack 中已校验的帧或 `subtitle/text` 资产，生成 `frames/<compat_name>` 或 `transcript/<安全文件名>`。缺少帧别名时按证据规范生成唯一 basename。保留选轨和相关格式的字幕文件名，使 `first_transcript()` 及原有索引仍可用。原始 JPEG、SRT、VTT、Whisper JSON 和 TXT 在冻结存储中按摘要保存一次。OCR 缓存、未入包的 TSV 等本地工作文件不参与 release 差集删除。兼容镜像用独立副本或写时复制，修改镜像不能改到不可变原件。
* **报告生成。** 在补图与模型修复结束后、最终校验及派生 TeX/PDF/Notebook 前，将每一处证据图定位到报告所取包中的帧。`figures[]` 按 `(artifact,frame_id)` 排序，每笔含 `artifact,frame_id,asset_relpath,sha256`，与清单顶层的 `pack_id` 共同构成引用。同一幅图在同一文件内重复使用可只记一笔。读取归档包时须同时匹配帧 ID、路径与字节摘要。时间、页号和兼容文件名仅供在该版投影内查找。无法确定对应帧时，撤下未采用的候选图并记录诊断。发布正文中仍有悬空图则拒收报告。
* **打开报告。** 例如根 `report.md` 的图片链接为 `ai_input_package/assets/sha256/<sha>.jpg`，`target_output/lesson.md` 的链接为 `../ai_input_package/assets/sha256/<sha>.jpg`。普通图片链接、指向图的文字链接、TeX 引图、Notebook Markdown 单元和 structured JSON 的图字段均需固定。JSON 可保留旧 `frame` 字段用于显示，并补稳定引用。PDF 等嵌入图的工件由已固定的输入生成并校验最终文件摘要。读取历史 R 时，预览器以工件在工作区的**逻辑路径**解析链接，并从 R 指定的包取资产。直接打开历史交付时先按相同目录结构物化到独立目录。即使当前 `frames/frame_0001_000014s.jpg` 已更换，旧报告仍取旧 SHA 的字节。

## 提交、镜像和状态

1. `stage_workspace` 短暂持跨进程写锁，取得当前指针、修订和恢复记录。暂存、计算大文件摘要、复制工件及压缩都在锁外执行。常规 report/materials 从固定的包、投影与资产准备候选。只在确实需要抽音轨、转写或处理本地编辑输入时读取对应大文件。可变输入在冻结时核对字节，发生变化则放弃本候选。
2. 在同卷临时目录校验并预备文件。提交锁内重读期望修订，检查取消，通过原子 rename 安装已准备好的不可变对象，再原子切换一个指针。证据写者比较证据基础修订。报告写者同时比较所用 E（含修订）和报告基础修订，冲突返回重试。相同内容的重复提交须先验证必备闭包。指针切换前失败仍读旧版，切换后失败记为 `committed_pending_sync` 并保留已提交版本。
3. 镜像只复制或删除本类清单拥有的路径。解析时拒绝绝对路径、反斜杠、点分量、Windows 大小写或规范化冲突、符号链接及 junction 越界。report 的写入和删除采用同一组白名单，含两个固定根报告文件、路由文件、已知目标工件及清单明确拥有的工程文件。evidence 只能写表中列出的材料文件和受管 alias。普通清单条目不能写工作区状态、指针、锁、缓存、资产仓或其他 release。
4. 每种镜像有单独的完成标记（现有 `MIRROR/REPORT_MIRROR`）。切换指针前，持久记录本次 `from,to` 与上一清单拥有、本次实际镜像不再拥有的路径。指针仍为 from 的未提交记录可丢弃。指向 to 时，用冻结文件逐项原子替换，删除经核准的差集，最后才写完成标记。下一写者先完成该类型的待回放记录。崩溃时重复复制、重复删除均幂等。读取列表、预览或下载优先按不可变指针解析，锁忙或镜像待恢复时仍可读取上次完整版本。写入口和显式恢复负责补镜像。
5. doc → structured 的成功切换撤下上一版拥有的 `target_output/lesson.*`、验证/原始输出、工程树工件和路由。structured → doc 撤下根 `report.md,report.json`。同一引擎去掉 PDF、Notebook 或更换工程时也计算同一差集。只清空受管的空目录，保留目录内用户另加的文件。引擎切换失败只记录尝试信息。两代冻结目录按保留策略回放。

`Workspace.info()`、工作区 API、根 manifest 与 ZIP 的展示摘要使用以下值。读取时先固定一对指针（读后再比修订，遇到变化重读）。每次提交后刷新展示摘要，包括只重做 materials/rough 的情形。

| 可见状态 | `report_pack_id` | `report_stale` |
|---|---|---|
| 有报告指针，且指向当前包 | 报告指针的 `pack_id` | `false` |
| 报告生成于 A，当前证据已切到 B | A | `true` |
| 从未发布报告，也无旧稿 | `null` | `false` |
| 只有无法证实来源的旧稿 | `null` | `null`（来源未知） |

只改标题或材料预算、包 ID 相同，`report_stale` 保持 false，原投影仍由报告清单定位。报告指针、包或清单损坏时单独显示读取错误，无法完成比对时返回 `report_stale=null`。任务 `status/error/report_skipped` 描述最近尝试。已发布报告摘要始终来自最后成功的 R。

## ZIP 的可搬移闭包

1. `workspace.export_zip` 固定当前 E 和可空的 R，并在导出期间保护它们的依赖。默认导出当前工作区快照。若 R 使用另一 E，必须连同那份 E、两份包、相应投影与资源一并导出。历史包存档中的首次发布信封只记录当时的摘要，不能据此替换报告明确指定的 E。
2. 精确收录当前证据指针、所有选中 E/R 的清单与所列必备文件、按 ID 的包与所有引用资产。有报告时还收录 `.videotb/report_release.json` 和选中的 `.videotb/report_releases/<R>/`。可选工件有且校验正确时收录。资产路径在 ZIP 中唯一。兼容入口按所选清单物化（含当前帧/字幕别名和当前报告）。根 `manifest.json` 脱敏，工件定位使用工作区相对路径，清除宿主机媒体/暂存绝对路径。冻结内容在提交前就采用可搬移路径，导出时不重写其散列字节。
3. 不携带音视频原件、缓存、锁、临时文件、清理记录或两个镜像完成标记。解压后的写入口可从冻结内容重建标记及镜像。不得用“路径中出现 audio”或排除整个 `.videotb` 的规则决定成员。先生成临时 ZIP，逐项核对归档成员、内容摘要与两个指针，再原子替换目标 ZIP。必备成员缺失时返回出错路径，保留原目标。
4. 在全新目录移走原媒体、禁用缓存/模型后，解压即可打开证据、材料和最近成功的报告。同版本原样重提须复用原清单（含允许缺件的 optional 条目）、指针与修订。原样使用已冻结投影的字节，目录改名也不能把新目录名或生成时间写回旧索引。用户改变标题/预算时，`materials_package.py` 才依据原包及资产重建投影。另出一稿也可直接使用已冻结证据。以上操作均沿用原主来源及处理记录。缺 WAV/视频时若用字幕重新推导主来源、重算 OCR 或丢弃 ASR 处理记录，会意外改变包身份。重新抽帧和重新转写是需要用户提供媒体的独立动作。

## 历史保留与回放

* 每个工作区默认 **N=3**。证据与报告各按自己的 `publication_revision` 保留最近三个成功提交的不同 release（含当前），同 SHA 重试不占新名额。每份保留报告再固定其证据 E，即使 E 已超出窗口。活动候选、正在读取的历史交付、正在导出的快照、镜像待回放的 from/to 和显式保留的历史交付也都是根。按 ID 归档的已发布证据包及其引用资产长期保留，履行既有证据引用契约。窗口限制的是旧投影与成稿的代数。
* 本地提交记录保存类型、修订、清单 SHA 与包 ID，用于选取最近版本。提交意向先落盘，只有指针切换成功才计入历史。故障恢复先对照指针补齐记录，再允许下一次切换。便携 ZIP 解压后的首次写入以导入的指针为本地保留记录的起点。遇到未完成的回放、无法验证的根、记录缺口或未知旧清单时，暂停破坏性清理。
* 最近一次报告失败另存 `pack_id,E,engine,template,export`、有效生成参数及校验错误的脱敏记录，并固定该 E，直到该次重试成功或被更新的失败记录替换。重试可从该 E 在独立工作区回放。若要覆盖当前报告，仍须通过报告提交的修订比较。失败不占成功名额，也不触发淘汰。
* 仅在成功提交且镜像完成后的维护点、或显式维护时运行 GC。先标记可达清单、工件、包与资产，锁内重读修订/活动引用，集合变动则重算。只将已确认无引用的受管 release、孤立候选和无任何保留包引用的临时资产原子移入本地隔离区，再锁外删除。清理中断、磁盘满或 Windows 文件占用时，下次先对照指针和未完清理记录恢复仍可达的隔离对象，再回放镜像，最后重试清理不可达对象。缓存与用户文件另行管理。

## 已有工作区

* 首次浏览无指针的旧库走 `read_pack(..., legacy=True)` 内存适配，可预览旧索引与旧稿。显式升级/发布才落盘。优先从实存字幕、帧与可核 OCR 重建。只有旧索引或有损文字时标记 `completeness="legacy_partial"`。只存摘录及其 ordinal，重叠或未知端点进 `legacy_unplaced`，未知原文用 null，缺图处保留空数组。仅凭页号、整秒、旧 basename 或工作区当前图片，不能为旧报告补出版本引用。
* 无 `manifest_version` 的旧清单按 v1 读取，其 `files` 默认全部必备。升级在新目录构造 v2 并切新指针，旧清单原字节留存。兼容已流出的缺音频 ZIP 时，显式迁移器可仅对白名单 `audio/<name>.wav` 使用旧清单中已记录的 SHA 作为外部音频标识。若有音频处理记录须核对摘要。其余缺件须从同摘要资产/冻结工件找回并验真，找不回则列出路径，原件保持可读范围。不得靠更改 v1 清单或伪造镜像标记绕过校验。导出旧工作区可在临时副本执行同一迁移，原目录保持只读。
* 旧报告带可核的报告指针时按其包复核旧别名，产出 v2 图引用。若同包曾发布多份 E，仅在有依据时登记具体 E。旧混合 release 或早期 ZIP 可能只剩根/目标报告。无法核实绑定时保留为来源未知的旧稿，并在兼容导出中保留该稿和确实可核的附件，不能宣称已验证的 report release。旧稿与新交付占用同一路径时先保存旧稿的独立只读副本，再安装新镜像。新证据和已知来源的新报告可独立提交。遇未来小版本按证据规范只读。未知主版本保留下载。未知清单版本也禁止覆盖与 GC。

## 实施位置与验收

| 文件 | 需要实现的边界 |
|---|---|
| `src/videotb/core/publication.py` | `stage_workspace,Publication.__init__` 缩短持锁范围。`commit,commit_report` 分别构建两类正向清单、比较修订。`_release,_sync,recover` 共享版本分派、依赖校验、差集与可重放记录。同模块维护保留根和 GC |
| `src/videotb/core/evidence.py`、`src/videotb/core/materials_package.py` | 沿用 `read_pack,asset_path,validate_pack` 解析历史包、验证资产。给 `build_package` 增加从冻结证据重新投影的路径，生成证据别名。迁移保持包 ID 语义 |
| `src/videotb/core/report.py`、同目录的 `report_structured.py` 和 `generation.py` | `generate_report` 记录所用 E，固定两个引擎的图与逻辑路径，再生成最终派生件并校验。返回值和已有 CLI 入口保留原交付位置 |
| `src/videotb/core/workspace.py`、`src/videotb/server/api.py` | `Workspace.info,md_path,export_zip` 和预览/下载从同一对指针取状态与入口。按闭包导出，可读旧库并隔离单工作区错误 |
| `src/videotb/core/pipeline.py`、同目录的 `preprocess.py` 和 `ocr.py` | `run/_run,_write_manifest,mark_status` 分清本次尝试与最后成功的报告，按动作决定是否必须有媒体。P0 复审 P2-3 的缓存指纹独立于 release。audio/ASR/frames/OCR 的新运算写入本项目算法版本及生效参数，ASR 记录实际解码设置。缺版本的旧计算缓存视为未命中。回放已发布包仍沿用原记录 |

在临时工作区通过公共入口执行以下用例。模型、抽帧、OCR 及锁占用可使用可控夹具。除 E0 复核外无需真实媒体或 GPU。

| 测试落点 | 操作及通过条件 |
|---|---|
| `tools/test_evidence_pack.py` · ZIP 重提 | 用 `build_package` 及 `run/generate_report` 发布带 WAV 的证据和报告，导出、移走原工作区，在异名目录解压。枚举清单逐项验 SHA。ZIP 有报告指针和冻结报告、无 WAV/缓存/标记。读两指针、强制恢复、原样提交两次，必备件齐全、修订不变，无 `corrupt release file`。再换投影、离线出稿并二次导出，包 ID 不变、重采集计数为零 |
| `tools/test_evidence_pack.py` · 必备/可选、旧库 | 分别移除必备投影、帧、已声明 PDF，篡改可选 raw，均应拒收。仅移除可选 raw 可恢复、导出及重提。旧 ZIP 只缺 WAV 能显式迁移，缺非音频必备且无同摘要字节则精确报错。补测只读打开、旧混合 release、缺报告指针及仅索引的 partial 摘录 |
| `tools/test_evidence_pack.py` · 历史与 GC | A、B 同一截图名而字节不同。A 出报告，B 发布新证据后报告故意失败，再连发超过 N 个 E。A 的 R/E、包与图片仍可回放，ZIP 内保留 A 和当前证据。另建超过 N 份成功 R，确认只淘汰无根的旧 release。注入 GC 中断和文件占用，重启幂等。保留共享资产、在途导出和未受管文件 |
| `tools/test_evidence_pack.py` · 锁与恢复 | 两写者从同一修订竞争。慢拷 WAV 时列表/预览仍可用。注入指针切换前后、镜像中途及删除之后崩溃，分别读到旧版或可回放的新版。构造清单跨类写入、路径逃逸及指向仓外的 junction，拒收且无部分镜像。更换预处理算法版本触发对应计算，已冻结证据仍可回放 |
| `tools/test_output_contract.py` | 从 doc（含派生件/工程）切到 structured，再切回 doc。比较 manifest、磁盘和默认预览，验证双向差集。目录中另放用户文件应保留。中途让报告失败，上一版逐字节一致。分别解析 MD、TeX、Notebook 和 structured JSON 引用，解压、换帧及打开历史 R 后仍指向 A 的哈希 |
| `tools/test_regressions.py`、`tools/api_test.py` | 首次失败无报告、同包重做材料、换包沿用旧稿、成功更新、来源未知五种状态，核对 CLI 返回/作业退出语义、`Workspace.info()` 与工作区 API 的 `report_pack_id,report_stale`。ZIP 摘要与指针一致，根 manifest 的旧报告路径不会覆盖当前入口 |
| E0 工作区副本 | 对 academic_01、dev_01 分别导出、搬移、离线重提，记录前后包 ID、帧/字幕数量、报告主交付与图片 SHA。学术样本以 Notebook 校验失败重放一次，检查旧报告及配图仍可开。本项需在实现后实测 |
