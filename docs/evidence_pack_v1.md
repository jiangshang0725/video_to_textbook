# evidence_pack v1.0 证据契约

P0-A1 的交付接口是工作区下的 `ai_input_package/evidence_pack.json`。给定一个 `pack_id`，读者能找回生成当时的字幕原句、截图字节、OCR 原行和分段关系。规范按单条媒体时间线、一个选用的有时轴字幕轨设计。多 P 各有独立包，字幕的多种导出格式可以同时登记，选轨后只入库一次。

[产品计划](../PRODUCT_PLAN_CODEX_ASTRA.md) · [机器可读 Schema](../src/videotb/schemas/evidence_pack.v1.json)

## 文件和版本

文件使用 UTF-8 JSON，拒收重复对象键、无穷值、NaN 和孤立的 Unicode 代理码点。Schema 使用 JSON Schema Draft 7，全部引用都在文件内。Python 标准库 `json` 可以直接加载文件。有通用校验器时选择 Draft 7 并启用 `date-time` 检查。发布校验还须执行本文的摘要重算、跨记录和文件系统断言。标准库实现可以按字段断言校验这份固定契约。

1.0 写者输出 `schema_version="1.0"`。同一主版本的后续小版本只能增加可选字段，保持既有必填项、枚举和语义。1.x 读者先分派版本，再检查已知字段，忽略未知可选字段，保留原包供下载。只支持 1.0 写入的程序遇到更新的小版本按只读方式打开，不用 1.0 的 `const` 否决预览，也不降版回写。未知主版本只提供原文件下载和升级提示。

| 位置（相对工作区根） | 用途 |
|---|---|
| `ai_input_package/evidence_pack.json` | 当前已发布证据，文件本身是完整的、满足 Schema 的包。一次原子替换提交当前修订。 |
| `ai_input_package/packs/<pack_id>/evidence_pack.json` | 首次发布该内容时保存的不可变包，历史引用始终按此处的 ID 解析。 |
| `ai_input_package/assets/sha256/<sha256>.<ext>` | 截图及可携带的原字幕等证据文件，以原字节寻址。相同内容和扩展名共用文件。 |
| `ai_input_package/releases/<release_sha256>/` | 需要同时发布多个文件时存该次不可变发布清单及其投影。清单固定包 ID、工件相对路径和各自的字节 SHA-256。 |
| `ai_input_package/materials_index.json`、`materials.md`、`route_result.json`（同目录） | 兼容入口。路由结果由现有路由步骤产生，包构建器不填造结果。 |

## 字段与来源

以下数组即使为空也要给出。除标为可选的字段外，必填性、可空性和枚举以 Schema 的 `required`、`properties` 为准。毫秒均为非负整数。摘要均为 64 位小写十六进制 SHA-256。裸文件摘要直接计算文件字节。

| 记录 | 字段与含义 |
|---|---|
| 包头 | `schema_version,pack_id,source_id,producer_version` 为字符串。`created_at` 为 UTC RFC 3339 字符串，结尾为 `Z`。`publication_revision` 为从 1 开始的当前证据发布序号。可选 `release_sha256` 定位一整组发布文件。`preprocess_fingerprint` 描述实际预处理配方。`completeness` 取 `native` 或 `legacy_partial`，后者表示使用了有损旧材料。 |
| 时间线 | `time_base="media_start_ms"`。`media_duration_ms` 为主媒体探测时长，未知为 null。`evidence_coverage` 描述可判定的区间、字幕覆盖终点及空档。 |
| `sources[]` | 每项有 `source_id,kind,media_type,sha256,asset_relpath`。`kind` 为 `video/audio/subtitle/text/frame_set/legacy_index` 之一。`media_type` 为 MIME 类型。可选 `bvid`、从 1 开始的 `part`、`license_id` 仅记录已知、可披露的来源标识。原视频/音轨可只留摘要，外部文件的 `asset_relpath=null`。实际本机位置留在服务器本地登记。`subtitle/text` 必须有不可变文件可读。原字幕摘要覆盖 BOM、换行和所有原始字节。 |
| `cues[]` | 每条有 `cue_id,transcript_source_id,ordinal,occurrence,start_ms,end_ms,precision_ms,asr_raw,origin,suspected_noise,confidence`。`ordinal` 是选用字幕中从 0 起的原记录序号。`origin` 按输入来源取 `provided_subtitle`、`whisper` 或 `unknown`。用户提供的人工字幕须标为 `provided_subtitle`。`confidence` 无值为 null，有值则逐字段保留识别器的数值，例如 `avg_logprob`、`no_speech_prob`、`compression_ratio`，各字段沿用原量纲。 |
| `frames[]` | 必填 `frame_id,at_ms,precision_ms,time_source,occurrence,capture_reason,asset_relpath,sha256`，以及下表的五个 `ocr_*` 字段。可选 `compat_name` 记录可核的旧 JPEG basename。`capture_reason` 保留 `FrameInfo.reason`（可含 `scene_0.321`），旧帧无法溯源时填 `unknown`。同一秒内的截图各有记录，同一图像的不同采集时刻也各有记录。 |
| `segments[]` | 每项有 `segment_id,segmentation_method,segmentation_version,start_end_time,cue_ids,frame_ids,primary_frame_id,alternate_frame_ids,keyframe_path,asr_raw,ocr_raw`。方法取 `page/time/legacy`。`start_end_time` 含 `start_ms,end_ms`。三个 ID 列表内部去重，主图和备用图规则见下节。旧段可增加 `legacy_excerpt`。 |
| `processing[]` | 各实际阶段的输入配置、处理器、结果状态与输出摘要，字段及可复用条件见「缓存」。空的原始通道、关闭的 OCR 与旧数据缺失分别记录。仅有原字幕的导入可以省去未调用的抽音轨和 ASR 阶段。 |

主来源由本轮实际输入确定。原始视频优先，其次是明确作为输入的音频、选用的字幕或 TXT、导入帧集，最后是仅有的旧索引。工作目录下残留的 WAV 或另一轮的源登记不能自动充当主媒体。包头 `source_id` 必须命中 `sources` 中一个唯一记录。选择同源的 Whisper 导出时优先带分段元数据的原始 JSON，显式选择的外部字幕优先于自动选择。其余已登记文件可以用于回查。严禁把 SRT、VTT 和其 JSON 副本叠加成多套 cue。读旧 `parse_srt` 的优先级和返回类型仍供旧调用者使用。

每个 `transcript_source_id` 指向 `sources` 中被选用的 `kind=subtitle` 记录，所有 cue 使用同一轨。每个 `(transcript_source_id,ordinal)` 唯一。有时轴字幕用源记录顺序存放。SRT/VTT 取时间行之后的内容，各行间用 LF，保留正文空格、标点和标签。JSON 保留 `segments[i].text` 解码后的原字符串。解码或时间解析失败要报告源记录位置并中止该候选包，禁止静默忽略字节、钳位或丢行。`suspected_noise` 是现行 `is_suspicious` 判定的布尔标记，读者可决定是否展示。TXT 全文以 `kind=text` 的原件保存，缺时轴时 `cues=[]`。仅在 legacy 索引里出现的文字按摘录处理。

### OCR 的空值语义

| `ocr_status` | `ocr_lines` / `ocr_raw` | `ocr_backend` / `ocr_error` |
|---|---|---|
| `ok` | 有字的后端原行对象数组。`ocr_raw` 为所有 `line.text` 按顺序以 LF 连接。 | 实际后端对象 / null |
| `empty` | `[]` / `""`，识别成功且没有文字。 | 实际后端对象 / null |
| `disabled` | null / null | null / null |
| `failed` | null / null | 最后尝试的后端（未知可 null）/ 非空、可搬移的错误码 |
| `unavailable` | null / null | null / 非空原因码，如 `backend_missing` |
| `legacy_partial` | null / null | null / null。可选字符串 `legacy_ocr_excerpt` 单独保存旧缓存摘录 |

后端对象必含 `name,version,language`，后两项实在未知显式填 null。`name` 是识别引擎名，例如 `windows`，语言标签单独存储。标准输出返回码和后端结果都要检查，尤其要区分 Tesseract 失败与空白图。行对象必有 `text`，可选 `polygon` 为相对原图左上角的像素坐标 `[[x,y],…]`，`score` 为后端实际给出的 [0,1] 分数。逐行保留全角字符、空格和重复行，空白行随有字结果保留。只有整次成功结果全为空白时才编码为 `empty`。去空格、拼接展示、长度预算和纠错作用于派生副本。

## 毫秒时间与分段关系

- 时间原点是主媒体开头。SRT/VTT 直接解析十进制小数位，百分秒 `.24` 对应 240 ms。Whisper 秒数按原十进制标记读取。秒乘 1000，以最近整数毫秒取整，中点向上。精度 `precision_ms` 取来源可分辨的最小步长，至少为 1。SRT/VTT 取两端较粗的单位。Whisper 优先用已知识别器步长（例如 20 ms），否则用输入时间标记的分辨率。时间分辨率与词句对齐误差各有含义。
- 帧优先取解码 PTS（`time_source=pts`）。当前 OpenCV 管线按原始解码帧号和 FPS 计算（`frame_rate`），以帧周期向上取整为精度。历史带精度采集记录用 `recorded`。只有整秒文件名时取 `at_ms=文件名秒数×1000`、`time_source=filename,precision_ms=1000`，代表该秒桶的左端。保留按秒命名的兼容图片。不要用 `FrameInfo.to_dict` 的一位小数、`hhmmss` 或按秒排序的文件枚举恢复一个更精确的时刻。
- cue、段、覆盖区间统一为 `[start_ms,end_ms)` 且 `start_ms < end_ms`。拒绝负值、倒序、零长、无法取整或与已确认主媒体时长冲突的原始记录。错误指明来源，由调用方纠正输入。已知媒体时长 `D` 时，`end_ms≤D`、`at_ms<D`。探测失败保留 null。取证域 `[0,domain_end_ms)`，已知时取 `D`，未知时取 `max(0,所有 cue 终点,所有 at_ms+1,已知扫描终点,有效旧段终点)`。末帧加 1 仅使点落在半开域内。
- `subtitle_end_ms` 为所有 cue 的最大终点，无 cue 时为 null。`cue_ranges` 是所有 cue 区间排序后合并相交和相接所得。`subtitle_gaps` 是其在取证域内的补集。`frame_scan_ranges` 记录实际走完的解码扫描区间（包括限时停止），`frame_scan_gaps` 是其补集。未运行的扫描为 `[]`。历史有图但无扫描日志时两项均为 null。单张采样帧只证明该点，不能据首末两张图推断连续扫描。空域的补集为 `[]`。遗留摘录不计入 cue 覆盖。
- 段按起点严格递增，互不重叠。原始分页采用版本化的页分组/时间窗参数。页边界取组首帧时刻，相同时合并边界再分配帧。首帧前有 cue 时保留首段。末页以取证域终点封口。时间窗没有证据可省略。分段必须覆盖每个原始 cue 的全部跨度和每张帧。无定时证据时 `segments=[]`，有可定位的 legacy 摘录时可保留对应旧段。无字幕且有帧时照常按画面或时间窗分段。
- 段 `S` 的 `cue_ids` 精确等于满足 `cue.start_ms < S.end_ms && S.start_ms < cue.end_ms` 的 cue，按原字幕顺序排列。跨页时两段引用同一条原句。`frame_ids` 精确等于满足 `S.start_ms ≤ frame.at_ms < S.end_ms` 的帧，以 `(at_ms,occurrence)` 排列。不把邻段最近的一帧冒充本段证据。
- 有帧时在本段内选主图，按 `(len(ocr_raw.strip()),at_ms,occurrence)` 最大者取，空 OCR 记 0。`alternate_frame_ids` 为原顺序扣除主图的全部帧。`keyframe_path` 严格等于主图的 `asset_relpath`。无帧时主图 ID、路径、段 OCR 均为 null，两个帧列表为空。段 `ocr_raw` 等于主图的 `ocr_raw`，包括 null 和空字符串。其他帧可逐 ID 查询。段 `asr_raw` 等于所引 cue 原文以 LF 连接，没有 cue 为 null。分段摘要、模型和人工改写都不能回写这两类原件。
- 例如，cue C 为 `[12400,15100)`，14 秒翻页。`[0,14000)` 和 `[14000,20000)` 均引用 C。`[10000,14000)` 的另一条 cue 只属前页。`at_ms=14000` 和 `14960` 的两帧均属后页。第一张板书若在 `13960` 则属前页。即使三张图在 UI 只显示整秒，仍可用各自 ID 定位原图。

## ID 和规范化字节

令 `C(x)` 为规范 JSON 的 UTF-8 字节，`H(tag,…)=sha256(C([tag,…])).hexdigest()`。`C` 使用紧凑数组/对象，键按 Unicode 码点升序。字符串用 `json.dumps(s, ensure_ascii=False)` 的转义方式，无 Unicode 正规化。数字解析为精确十进制，写为无指数的最短等值十进制，去掉多余的小数尾零及小数点，所有零写为 `0`。布尔与 null 使用 JSON 小写字面量。例如 `{"金":1.20,"a":-0.0}` 的规范文本是 `{"a":0,"金":1.2}`。不改变有意义的数组顺序。作为测试向量，`H("source","video","0" 重复 64 次)` 为 `5518ede48244cc5b8f8a09073ea0cb6b5c083c6d6cd82e6c402b01265f832519`。

| 身份 | 生成式 |
|---|---|
| `source_id` | `"src_" + H("source",kind,sha256)`。媒体、字幕和 TXT 用原字节摘要。`frame_set` 用按帧排序的 `[[at_ms,occurrence,sha256],…]` 的 `C` 字节摘要。`legacy_index` 的摘要取下节定义的规范摘录清单。 |
| `cue_id` | `"cue_" + H("cue",source_id,transcript_source_id,start_ms,end_ms,occurrence)`。同字幕同起止的重复记录按原记录序分配 `occurrence=0,1,…`，即使文字相同也分别保留。 |
| `frame_id` | `"frm_" + H("frame",source_id,at_ms,occurrence)`。同一 `at_ms` 内按原解码/采集顺序从 0 消歧。旧帧按文件名中的数值保存序号、再按完整 basename 码点顺序确定顺序。歧义未消除则中止导入。禁止按目录遍历先后分配。 |
| `segment_id` | `"seg_" + H("segment",source_id,segmentation_method,segmentation_version,start_ms,end_ms,members,primary_frame_id,legacy_ordinal)`。`members=H("members",[[cue_id,asr_raw],…],[[frame_id,sha256,ocr_status,ocr_raw],…])`，使用本段引用顺序。`legacy_ordinal` 为旧摘录的 ordinal，否则 null。 |
| `pack_id` | `"pack_" + H("pack",body)`。`body` 是完整包移除顶层 `pack_id,created_at,publication_revision,release_sha256` 后的对象。其余内容含 `schema_version,producer_version` 等全部参与。资产路径本身只依赖字节摘要和标准扩展名。 |

数组规范顺序为 `sources` 按 `source_id`、`cues` 按 `ordinal`、`frames` 按 `(at_ms,occurrence)`、`segments` 按起点、`processing` 按 `(stage,scope)`、`legacy_unplaced` 按 `ordinal` 升序。各表 ID 唯一，`(stage,scope)` 唯一。相同主来源与字幕仅重切段时，cue/帧 ID 保持。重新排版、裁字、改模型提示和更换预设均不参与包身份。任何下游引用均使用 `(pack_id,对象 ID)`。

### 可复算的最小包

此例只导入 TXT 原件，文件字节为十六进制 `e5 8e 9f e6 96 87 0a`（“原文”加 LF）。一次字节导入即可完成取证，未执行预处理阶段，因此 `processing=[]`。把这些字节写到例中给出的相对位置，即可验证源、路径、阶段指纹和包 ID。

```json
{
  "schema_version": "1.0",
  "pack_id": "pack_feba481a099a0173ab1bd850d9700962d2428b23243712422d7a644fb0f21099",
  "created_at": "2026-12-08T00:00:00Z",
  "publication_revision": 1,
  "producer_version": "contract-example/1",
  "source_id": "src_67f71603d2003032cdcc98766804e7d2a9cac643b5e0f5222fbdad34d8d70ece",
  "completeness": "native",
  "time_base": "media_start_ms",
  "media_duration_ms": null,
  "evidence_coverage": {
    "domain_end_ms": 0,
    "subtitle_end_ms": null,
    "cue_ranges": [],
    "subtitle_gaps": [],
    "frame_scan_ranges": [],
    "frame_scan_gaps": []
  },
  "preprocess_fingerprint": "0088b948130e9a7203785b3ddc4bd9213ba2925419e989934047f34015018750",
  "sources": [
    {
      "kind": "text",
      "source_id": "src_67f71603d2003032cdcc98766804e7d2a9cac643b5e0f5222fbdad34d8d70ece",
      "sha256": "761ce752cf375511172498568a999cada0b8ce8211f60b7700d0b7b8f263445e",
      "media_type": "text/plain",
      "asset_relpath": "ai_input_package/assets/sha256/761ce752cf375511172498568a999cada0b8ce8211f60b7700d0b7b8f263445e.txt"
    }
  ],
  "cues": [],
  "frames": [],
  "segments": [],
  "processing": []
}
```

## 缓存

每条 `processing` 包含 `stage,scope,processor,processor_version,params,inputs,input_sha256,fingerprint,status,output_sha256`。`scope` 对 audio、frames、segmentation 取主来源裸摘要，对 asr 取音轨裸摘要，对 subtitle 取字幕裸摘要，对 ocr 取图像裸摘要，对 legacy_import 取摘录清单裸摘要。相同图像共享一次识别，在各次采集处仍有独立帧记录。`processor` 是处理器名称，`processor_version` 为实际可核版本（未知为 null）。`params` 保存生效参数及默认值，可选 `requested` 保存请求配置，如 `model`、`device` 或 `engine=auto`。只存版本号、资源摘要和可公开配置值。工作区名、绝对路径、运行耗时、临时错误消息、密钥和命中缓存与否均不入包。

每行的 `input_sha256=H("inputs",inputs)`，`inputs` 按下表顺序。`fingerprint=H("stage",stage,scope,processor,processor_version,params,input_sha256)`。`status=ok` 必有 `output_sha256`。`failed/disabled/unavailable` 的输出摘要为 null。成功输出为文件时摘要取文件字节。为记录集时取 `C` 字节。整体 `preprocess_fingerprint=H("preprocess",[[stage,scope,fingerprint],…])`，顺序同 `processing`。失败状态及实际输出仍进入 `pack_id`。读缓存时同时验证键、成功状态、文件/记录摘要、处理器与模型可核版本。有任何缺项当作未命中。

| stage | `inputs` 中的值 | `params` 最少记录的生效值。成功输出 |
|---|---|---|
| `audio` | 原媒体 SHA | 音轨选择、采样率、声道及编码。导出音轨字节。 |
| `asr` | 实际音轨 SHA | `requested.model` 记录请求模型。`params` 必含 `model,weights_id,language,device,precision,decode,hotwords_id`。记录回退后的模型、实际权重 SHA 或不可变修订、解码参数对象及热词版本/摘要，无热词为 null。缺权重标识填 null 并禁用该键复用。成功输出为完整识别结果。 |
| `subtitle` | 选用原字幕 SHA | 格式、编码和时基解释。有序原始 cue 行（含信心字段）。 |
| `frames` | 原媒体 SHA 或导入帧集 SHA | 固定间隔、场景开关/阈值/检查步长、最短间隔、宽度、JPEG 质量、限时范围及时基策略。输出帧采集字段和字节摘要，排除 OCR 字段。 |
| `ocr` | 图像 SHA | 实际后端、模型/语言包版本、识别语言和识别选项。输出 `ocr_status,ocr_backend,ocr_lines,ocr_raw,ocr_error` 对象。成功无字可复用。仅改显示字数不失效。 |
| `segmentation` | `H("timeline",domain_end_ms,[[cue_id,start_ms,end_ms,asr_raw],…],[[frame_id,at_ms,sha256,ocr_status,ocr_raw],…])` | 方法、算法版本、窗口、页相似度阈值、去重和主图选择规则。输出完整 `segments`。按预算合并的 `max_segments` 留给投影。 |
| `legacy_import` | 规范摘录清单 SHA | 导入策略版本。输出清单中的可定位段摘录与未定位摘录。 |

`inputs` 是有序摘要数组。表中给单个摘要的阶段也使用单元素数组。生成 legacy 段时，向 segmentation 的 `inputs` 追加旧索引规范清单摘要。副本名相同、文件长度和 mtime 相同都不足以命中。换 OCR 语言或替换单张图片只使相应 OCR 和依赖它的分段/投影失效。换预设、模板、导出类型或模型输入预算只重做投影及其下游。真实缓存命中、跨入口调度和调用计数属于 A2 的集成验收。

## 兼容索引和旧工作区

完整原始包先于模型投影生成。`build_package` 继续返回 `{dir,materials_md,index_path,index}`，路径仍指向既有位置。`materials_index.json` 现有键与类型由适配器生成。

| 旧接口 | 从包生成的值 |
|---|---|
| 根元数据 | 保留 `title,video_path,video_url,transcript_path,workspace,duration_sec,duration_text,frame_count,segment_count,segmentation,media_mode,ocr_engine,generated_at,sample_frames,segments`。旧显示用的整秒字符串、秒数、标题与本机路径按既有调用约定投影。外部源的真实路径只可从本机登记显式提供给本机调用方，持久化/分享的索引以相对路径或空串代替外部绝对路径。原始包不读取这些显示值。`frame_count` 是原帧数，`segment_count` 是投影页数。 |
| `segments[]` | `segment_id` 仍为从 1 起的整数页号。`start,end` 为秒，`start_text,end_text,image_time` 为展示时间。`image` 为可在旧 `frames/` 下解析的 basename，无图为空串。保留 `title_hint,screen_text,text,frames`。可增 `evidence_segment_ids` 记录所涵盖原段的字符串 ID。合页在投影上进行，跨页重复的 cue 在同一合页内只输出一次。 |
| `frames[]` / `sample_frames[]` | 沿用原有 `index,time_sec,time_text,path,reason`。段内帧另有 `name,screen_text`。保留旧截图别名、样帧至多 8 张、段内采样、OCR 600/1200 字显示上限及 Markdown 自身的展示预算。`max_chars_per_segment` 等文本预算按目标投影生效。原始 `frames`、`ocr_lines` 和成员 ID 始终完整。 |
| 模型、路由、旧报告 | 从带预算的索引/材料 Markdown 取输入。新引用可随投影附原 ID。旧报告仅有页号或时间范围时标为段级。匹配不确定则引用缺失，等待人工补证。调用方仍能按旧路由和输出入口打开文稿。 |

适配器对照帧摘要恢复 `frames/<basename>`。优先用本次采集或遗留截图的安全 `compat_name`，否则按帧序从 1 起使用旧格式 `frame_<四位序号>_<六位整秒>s.jpg`。校验同一投影中名字唯一且其字节与引用的原图一致。历史交付回放走内容寻址的原件。

首次打开旧库只读预览，显式升级才写入。优先重读原字幕、实存截图和带版本的采集/OCR 记录。只有旧 `frames/_ocr/<stem>.txt` 时无法证明全文和参数，可从原图重新识别。选择保留旧文字则置 `ocr_status=legacy_partial` 并另存摘录。原始记录足够重新建包可标 `native`，即使只有字幕或 OCR 已关闭。使用了旧有损字段则整包标 `legacy_partial`。

只有旧索引时，`cues=[]`，缺少图片字节时 `frames=[]`。逐页保存 `legacy_excerpt={completeness:"partial",ordinal,asr_excerpt,ocr_excerpt}`，ordinal 为旧数组原顺序从 0 编号。只读取确实存在的 `text,screen_text`，缺值用 null。`frame_count`、抽样列表和图片 basename 都不能补造截图或帧时间。旧页起止秒可用时按同一取整规则转毫秒。按原页序接受正长度且与前一已接受区间不重叠的段。时间未知、倒置或重叠的摘录放在顶层 `legacy_unplaced[]`。只含摘录的段 `cue_ids=[],frame_ids=[],asr_raw=null,ocr_raw=null`。混合升级有真实 cue/帧时仍只由真实成员派生 raw，旧摘录保留在独立字段。

旧索引主来源的规范清单是按旧数组顺序排列的 `[[ordinal,start_ms_or_null,end_ms_or_null,asr_excerpt,ocr_excerpt],…]`。无法解析的端点分别填 null。丢弃旧绝对路径、时间戳字符串、生成日期与标题。其 `C` 字节可保存为内容寻址的 `.json`，其摘要写入 `kind=legacy_index`。含旧帧名的绝对路径仅可与工作区内真实帧核对。最终资产从验证过的本地字节复制。缺失或越界的文件绝不成为有效证据引用。

## 原子发布与恢复

1. 读取当前 `publication_revision`（首次视为 0）。在工作区同卷的唯一临时目录构建候选包、原件和兼容投影。原始输入只读。新图写入临时区，避免在抽帧中途覆盖前一发布使用的同名图片。任何阶段取消或失败都可丢弃本次临时区。
2. 写完并关闭/刷新文件。校验 Schema、规范摘要、ID 与唯一性、外键、区间/覆盖、图文派生、路径及文件字节。每个非空 `asset_relpath` 和 `keyframe_path` 都必须是从工作区根起的 POSIX 相对路径。拒绝反斜杠、绝对/盘符/UNC/URI、控制字符、空分量与 `.`/`..`。再用 `safe_join` 解引用并验证仍在受管资产目录内、为常规文件，重算字节 SHA 与路径中的摘要一致。外部媒体登记不参与路径拼接。
3. 取得同工作区跨进程写锁，重读当前修订并比较。过期写者返回修订冲突。锁内再查取消。把已校验的对象安装进不可变位置（同内容已存在先验证后复用）。`pack_id` 相同允许 `created_at`、发布信封字段不同，内容体必须逐规范字节一致。首次存档保留首次信封。同包同发布内容重试直接返回当前修订。
4. 含兼容或交付文件时，先冻结版本目录。该目录的 `manifest.json` 取形如 `{"pack_id":"pack_…","files":[{"path":"materials.md","sha256":"…"}]}` 的规范字节，`files` 以 path 排序，`release_sha256` 为这些字节的 SHA-256。文件表只列清单以外的工件，其路径以发布目录为基准。证据经 `pack_id` 定位。最后写新的完整包到同目录临时文件，赋 `publication_revision=base+1`，以单次 `os.replace` 替换 `ai_input_package/evidence_pack.json`。此文件既是读取入口，也是含包 ID/发布清单摘要的唯一当前指针。快照内的发布信封只作当时的记录。切换失败保留旧指针。Windows 文件占用时有限重试，绝不先删旧指针或覆盖已打开的非空目录。
5. 读者只读一次当前指针，再按该指针或交付物持有的 `pack_id` 读取不可变文件。兼容固定文件名按这份清单以逐文件原子写刷新。旧工具直接跨文件读取时没有整组事务保证。提交后中断由下次打开/重试从已提交清单完成镜像同步，再上报兼容出口就绪。提交前中断仍读到前一整套。诊断与活动状态独立于已发布内容，清理只回收已确认未被任何已发布版本引用的暂存对象。A2 将 CLI、Web 和流水线统一接到该提交点。

## 实施落点与验收

| 顺序 | 下一步文件及职责 |
|---|---|
| 1 | 新增 `tools/test_evidence_pack.py`，在 `TemporaryDirectory` 中调用 `tools/sample_fixture.py:create_sample` 后按案例替换字幕/帧元数据。保留原夹具默认的 24 条 cue、6 张帧及旧测试契约。夹具的 6 秒 WAV 是占位文件，不可用来给 120 秒字幕授予媒体时长。 |
| 2 | 新增 `src/videotb/core/evidence.py`，集中实现规范序列化/散列、主来源选择、构建、语义校验、旧索引只读适配与显式升级。用 `src/videotb/schemas/evidence_pack.v1.json` 验证输出结构。 |
| 3 | `core/rough.py` 增加保真 cue 读取，保留旧 `parse_srt` 返回的秒数/三键对象。`core/frames.py` 透传采集时钟、保存顺序及实际扫描终点。`core/ocr.py` 在规范化和裁剪前返回后端原行/状态，旧字符串接口包装新结果。 |
| 4 | `core/materials_package.py` 从原包生成既有索引和模型材料，分页、时间窗及合页使用上述边界。`core/workspace.py` 提供安全资源解析、精度明确的历史帧枚举及只读发现。`pyproject.toml` 将 `schemas/*.json` 声明为 `videotb` 包资源，从安装后的 wheel 读取同一文件。 |
| 5 | A2 在 `core/pipeline.py,media.py,transcribe.py,report.py,workspace.py,generation.py` 接入阶段缓存/不可变发布，CLI 和作业层共用同一修订比较。继续运行 `tools/test_regressions.py`、`tools/test_output_contract.py` 和现有功能/API 测试。 |

以下断言可离线运行。OCR、采集时钟、探测、阶段调用及失败点用可控假件。

| 用例 | 必须断言 |
|---|---|
| 基线与重放 | 夹具生成 24 个 cue、6 个帧，`subtitle_end_ms=120000`，未探测原视频则 `media_duration_ms=null`。重跑、调整 JSON 空白/键序、搬移工作区、改变 `created_at` 均得同一 `pack_id` 和资源摘要。检查规范散列测试向量。 |
| 边界 cue | `[12400,15100)` 横跨 14000 的两段，共用唯一 cue ID。恰止于边界的 cue 只在左，恰始于边界的 cue 只在右。重复同起止 cue 的 `occurrence` 为 0、1。疑似静音、双空格、换行和 Whisper 信心字段可逐一回读。 |
| 同秒多帧 | 新采集 14000/14960 ms 得不同 ID。另造两个文件名均为 `000014s` 的历史帧，无采集记录时均 `at_ms=14000,precision_ms=1000`，occurrence 分别为 0、1。逆序枚举得同一 ID 序列。同刻分页只产生一个边界。两图像字节可分别取回。 |
| 原始与投影 | 伪 OCR 返回超过 1200 字、含原空格/负号的多行。当前图、段主图和 `ocr_lines` 全量匹配，旧索引和模型投影尊重预算。改合页数、裁字、人工修字、切换 preset 后原件及 `pack_id` 相同。确实更改原始切段算法后段 ID 可变，原 cue/帧 ID 相等。 |
| 无图、无字幕、无时轴 | 仅字幕的段无主图且存在 cue。仅帧时 `cues=[]`，每图恰属一段且 `asr_raw=null`。纯 TXT 或只有音频且没有任何定时证据时保留来源，`cues=[],segments=[]`。字幕全是疑似噪声仍保留 raw。 |
| 无覆盖与 OCR 空值 | 探测 30000 ms、末 cue 止于 15100、实际只扫描 `[0,14000)`，明确有尾部字幕空档和 `frame_scan_gaps=[{start_ms:14000,end_ms:30000}]`。另一历史仅存帧的案例验证扫描范围为 null。分别模拟 `disabled/empty/ok/failed/unavailable`，检查原文、后端、错误码和成功空结果可复用。 |
| 旧库升级与旧调用 | 打开旧库前后文件摘要及目录清单相同。仅索引升级生成 `legacy_partial`、可定位段摘录、未知位置摘录和 null 原文，无虚构 cue/帧。旧 OCR 文本被标 partial。现存原 SRT 和图优先回读。新投影按旧页号、`frames/<basename>`、原返回键渲染。老 `parse_srt` 的 VTT/JSON 回归仍按原断言通过。 |
| 校验拒收 | 分别制造重复 ID、摘要/成员顺序错误、悬空外键、段外主图、主图与路径不符、越界图像、伪造 OCR 成功、零长段、修改图片字节和 symlink/junction 出界。逐项拒绝发布并保留前一包。1.x 未知可选字段可预览，未知主版本只可下载。 |
| 安装和集成 | wheel 安装后用 `importlib.resources.files("videotb")` 加载 Schema，使用标准库解析 JSON，常见 Draft 7 校验器检查合法正例和非法反例。同一基线从包装层读取可渲染的 `materials_index.json`、`materials.md` 和已运行路由的结果。 |
| A2 缓存与并发 | 同源 CLI/Web 连续导出两稿，ASR/抽帧/逐图 OCR 计数不增加。等长同名同 mtime 替换视频应重新抽音轨/帧。即便音轨碰巧相同也须先校验其字节，实际音轨变化使 ASR 失效。单图 OCR 参数变化只重做对应图及下游。 |
| A2 崩溃与回放 | 在写第 N 张图、写满磁盘、校验、提交前取消、Windows 指针替换失败处注入错误，前一指针、包及其图片摘要一致。两写者从同一基础修订发布不同内容只成功一项。提交后未刷新旧入口时终止进程，重开按清单修复。按前一交付的 `pack_id` 仍能找回原负号所在的那张图。 |
