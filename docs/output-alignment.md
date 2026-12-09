# 输出对齐与缺陷修复记录

同视频、同模型的后续实测与修复见 [真实视频质量对照](real-video-comparison.md)。

日期：2026-12-04。
参考仓库：https://github.com/jiangshang0725/video-textbook-agent
对照提交：`02edc219feabfc046a9779235263c832c6e5d1a1`。

## 对齐范围

逐文件比较参考 `prompts/*.yaml`：13 份模板与本项目完全一致；
`software_manual_docx.yaml` 的差异为本项目已取消 DOCX、改交付 Markdown。
保留原有本地 Web UI、共享 UV/PyTorch 环境及可选 `lecture_document` 装配器。

| 内容或选项 | 默认模板 / 交付 |
| --- | --- |
| 理论、论文讲解 | markdown_lesson / lesson.md |
| 数学课程、数学推导、物理 | 对应专用模板 / lesson.tex（PDF 按配置编译） |
| 政治课 | politics_course_markdown / lesson.md |
| 完整课堂笔记 | detailed_lecture_notes / lesson.md |
| 编程 | code_ipynb / lesson.ipynb |
| 显式 LangChain / LangGraph | 对应工程模板 / generated_project |
| 软件操作 | software_manual_docx / lesson.md |

新配置模板为 auto；旧配置保留用户明确选项，选择「自动」即可切换。
模型提供的合法模板在 auto 下会被保留；显式指定导出格式时自动路由选择匹配模板。
手动模板优先，保留将 lecture_document 派生为 Notebook / LaTeX 的能力。
无模型时依赖关键词路由，复杂学科分类应手动选模板或接入模型。

继续交付 `ai_input_package/materials.md`、`materials_index.json`、
`route_result.json` 及 `target_output/` 下的原稿、正文和 `validation_report.json`。
本次对齐的是输出契约、模板与路由规则，不是逐字复现参考模型的生成结果。

## 修复的问题

- 分页生成全部失败时调用不存在的函数，掩盖真实 API 错误。
- 取消概览生成被吞掉；现在保留取消信号。
- 空视频路径被当成当前目录，导致仅字幕报告也尝试抽帧。
- clean_markdown 删除正文最后一个代码围栏；Shell 围栏错误生成 Python 单元。
- 新安装测试依赖作者私有字幕；改用固定合成字幕、图像、音频测试素材。
- 空工作区的 list 命令错误返回失败。
- 自动模板覆盖模型选择；用户指定格式未出现在路由提示中；CLI auto 无法覆盖保存配置。
- 旧配置迁移擅自替换有效模板；工程导出设置被参数校验改回 auto。
- 章节校验硬编码与模板不一致；现在从模板读取标题，并检查真实标题而非正文提及。
- frames 相对路径不能从最终教材打开，校验却错误通过；落盘归一化并严格校验。
- 混用 frames 与 ../frames 时派生 LaTeX 路径错误。
- 修稿失败缺少回滚，Markdown 修订后派生文件可能不一致；最终内容变更时统一重新派生。
- Notebook 修稿将合法 JSON 当成 Markdown；现在保留原生 Notebook 结构。
- 离线重跑遗留旧原稿；LaTeX / 工程交付的 target 字段指向错误文件。

## 验证与复现

在仓库根目录使用项目 Python 环境（`python -X utf8`）运行：

- `tools/functional_test.py`：133 项通过，0 失败，0 跳过。
- `tools/api_test.py`：68 项通过，0 失败，0 跳过。
- `tools/test_regressions.py -v`：密钥脱敏、路径穿越、CORS、截断下载、VTT、旧 PDF 回归。
- `tools/test_output_contract.py -v`：输出契约回归测试。
- `tools/test_fixes.py`、`tools/test_lecture_doc.py`：已有回归通过。
- `-m compileall -q src tools`，以及 `node --check src/videotb/server/static/app.js`。

合成素材只用于测试，不是真实转写或生成质量证据。
没有调用收费模型、下载 Whisper 权重或运行真实课程对比；语义质量、公式正确性、
长视频覆盖及真实模型的完整端到端效果仍需用同一视频、同一模型比较。
PDF 编译依赖 TeX 环境，此次测试使用 pdf=False，没有宣称 PDF 视觉验收通过。
原有材料裁剪与弱模型分页策略仍然保留，因此不是参考项目所有行为的完全复刻。
