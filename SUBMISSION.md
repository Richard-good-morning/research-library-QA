# SUBMISSION — 带版本和段落引用的科研知识库问答 Skill

- 挑战：`challenge-80dd5ddc` — A Skill for Source-Linked Question Answering over Research Libraries
- 作品：`weekly-skill` 1.0.0（`SKILL.md` + `scripts/` + `references/` + `examples/`）
- 提交包：纯文本；不包含官方三案例的预制答案、正式测试输出、二进制文档或任何凭证。

## 一、好任务：解决什么真实问题，为什么值得做

科研团队经常面对一个“看起来有资料、实际上不敢用”的知识库：同一份报告有
v1、v2、最终版、副本、快捷方式；目录里混着 PDF、Word、Excel、PPT、Markdown、
CSV 和扫描图片；元数据分散在文件名、嵌入属性、管理表格和管理员版本说明里；
有的文件权限受限，有的扫描件没有文本层。此时让 AI 回答一个数值问题，最容易
犯的错误不是“答不出”，而是**答得很流畅，却引用了已淘汰的版本、重复副本或
根本不适用的段落**；或者知识库里并没有这个数据，却编造了一个数字。

本题的价值在于把“关键论断能落到具体文件、具体版本、具体段落；没有依据时敢说
没有并说明缺什么；别人拿记录能重走一遍”变成可运行、可复核的交付。它直接对应
科研资料管理、多文件检索、证据回链、版本关系和不确定性提示等高频需求；也是
Agent 进入真实科研流程前必须通过的一道可信性关口。

## 二、好作品：方案 / Skill 怎么用，关键流程、输入输出、适用条件

### 输入与调用

运行时输入为 `/input/case.json`、`/input/task.md` 以及题目提供的研究库文件；
在 `/app/work` 工作，最终写入 `/app/output/result.json` 及配套视图。平台可把本
Skill 安装到 `/skills/weekly-skill`，然后直接运行：

```bash
python3 /skills/weekly-skill/scripts/rlq.py run \
  --input /input --work /app/work --output /app/output

# 依据 work/qa_todo.md、work/answers.template.json 写入 work/answers.json

python3 /skills/weekly-skill/scripts/rlq.py validate \
  --work /app/work --output /app/output --answers /app/work/answers.json
python3 /skills/weekly-skill/scripts/rlq.py finalize \
  --work /app/work --output /app/output --answers /app/work/answers.json
```

`run` 不需要联网或 pip 安装，自动完成：盘点输入文件与权限 → 多格式文本抽取
（PDF/PDF-Fallback/OCR、DOCX、XLSX、PPTX、ODF、EPUB、HTML、邮件、CSV/TSV、
RTF、Markdown、LaTeX、图片、归档、快捷方式）→ sha256 去重 → 元数据合并
（嵌入属性、case 声明、CSV/JSON/YAML/BibTeX/RIS 等 sidecar、文件名与保守的
文本派生）→ 别名与版本关系（显式声明/管理笔记、共享标题或基名、文本相似度、
supersedes 边、版本号/日期/状态排序、段落级版本 diff）→ 重建索引
（`index.jsonl` + SQLite/FTS5）→ 非破坏性整理工作副本 → 备份与恢复 →
写出初始 `result.json` 和面向 Agent 的 `qa_todo.md` / `context_pack.md`。

`finalize` 是可信性关口：Agent 必须把答案写成“逐条论断 + 引用”，校验器解析并
核对每条引用的文件、版本标签/状态、段落/行/工作表/幻灯片定位、原文片段和
sha256；无引用的论断、伪造的引文、引用错版本、引用受限文件、sha256 不符、
冲突题缺少双方引用、必要问题未回答等都会成为错误，不会被静默修复。

### 关键设计

1. **版本门控，而不是先到先得**：重复副本按 sha256 独立处理；字节相同的副本
   不会混入版本组。版本组按显式 supersedes / 声明 / 标题或基名 / 文本相似度
   形成，当前版本由显式 current 或版本号/日期/状态决定；显式冲突和弱分组会
   带着置信度和证据记录下来。引用已淘汰版本会被校验器标为警告并保留上下文，
   历史问题因此可以被诚实回答，而不会被误当成当前值。
2. **逐段引用与回链**：所有内容以段落/行/工作表行/幻灯片段落为 chunk，不做
   固定窗口切块；每个 chunk 有稳定 id、定位、文件 sha256、版本标签/状态。
   引用最小粒度是段落，不是“某文件某页大概有”。PDF 定位到页 + 段落；Office
   定位到段落/表行/幻灯片；文本定位到行区间。长段落按句切分并保留 part。
3. **敢说没有**：`insufficient_evidence` 是正式状态；若原文明确说“未测量”，
   可引用该 `absence` 论断并给出 `missing_evidence`（缺什么、为什么、查过
   什么、补什么能解决），不要把“没查到”写成“没有”。`blocked` 留给权限/
   读取失败；`partial` 留给部分有据、部分缺据；`failed` 留给运行失败。
4. **冲突不擅自选边**：来源互相矛盾时状态为 `conflict`，同时引用双方原文，
   并写出 `conflicts[]` 和未解决原因；元数据字段冲突（例如目录年份与嵌入
   PDF 属性不一致）也保留 alternatives，不隐藏。
5. **权限与恢复**：按有效 uid/gid 与 mode bits 判断可读性，无读位的文件即使
   进程是 root 也不读取、不索引；受限目录不遍历。对 OCR 缺失、旧格式、空文件、
   不支持格式、损坏文件、声明但缺失的文件，分别记录 failure category 和恢复
   建议。若存在**单独可读**的重复文件/别名/旧版本，可做恢复，但恢复文本是
   带来源和警告的 derived artifact；跨版本恢复明确标为
   `partial_recovery_from_version`，不冒充原文件。
6. **可复核的目录、元数据、权限与版本六维覆盖**：结果中显式覆盖文件类型、
   元数据字段、目录层级、重复文件、版本差异、权限与来源；提供 `manifest.json`、
   `inventory.csv`、`metadata.csv`、`versions.json`、`duplicates.json`、
   `aliases.csv`、`permissions.json`、`provenance.json`、`index.jsonl`、
   `search_index.sqlite`、`ANSWERS.md`、`CHANGE_LOG.md` 与
   `verification.json`。每个备份、副本、恢复、替换、重建索引操作都有哈希和
   状态；原始 `/input` 运行前后重新哈希核对，绝不被本 Skill 修改。
7. **契约优先但不编造**：`case.json` 中的 `output_contract` 被解析；已知字段
   映射到已验证分区，未知字段保留为 null 并列入
   `contract_conformance.unknown_fields`，可由 Agent 通过
   `answers.json -> result_fields` 补齐；必需文件能生成的就生成，不能安全生成
   的如实标缺失；保留区不被覆盖。
8. **异常路径可操作**：若环境提供了本 Skill 未直接调用的 OCR/Office 工具，
   Agent 可以把真实工具输出保存为 `<file_id>.txt`，用
   `--text-overrides` 重跑；结果把该方法记为 `text_override` 并保留原抽取
   状态。这样既不绕过权限，也不虚构“OCR 已完成”。

### 适用条件与边界

适用于由平台提供、以本地文件为事实依据的科研知识库/资料管理任务：文件盘点、
去重、别名/版本管理、元数据整理、多文件检索、带来源引用的问答、证据回链、
缺证与冲突提示、索引重建/恢复记录。不适用于联网事实核查、没有输入资料的通识
问答、要修改或删除原始文件的整理，或需要语义真值判断而无文本依据的任务。
PDF 的定位是页 + 段落而非 bbox；Office/文本使用段落/行/幻灯片定位；OCR 和
旧格式转换依赖运行时工具，工具不可得时只记录缺口。没有官方三案例的可用输入
时，本 Skill 不会编造三案例结果、白板或分数。

### 文件与复用

- `SKILL.md`：触发条件、调用方式、输入输出、状态策略、引用/版本/失败处理和
  自查步骤。
- `scripts/`：无第三方 Python 依赖的抽取/盘点/版本/索引/校验/整理实现。
- `references/`：`answer-schema.md`、`citation-rules.md`、
  `versions-aliases-metadata.md`、`failure-and-recovery.md`、
  `output-contract.md`、`example-walkthrough.md`。
- `examples/sample_case/`：自包含的最小“两版本 + 精确副本 + 别名 + 冲突笔记”
  示例（**示例，不是官方案例**）；`examples/example_answers.json` 与
  `examples/EXAMPLE_OUTPUT.md` 明确标注 EXAMPLE ONLY。
- `README.md`：安装、命令、选项、输出、依赖、自测、维护与边界。

## 三、好效果：本地自测与可复核性（不冒充官方对照）

**官方三案例与白板由平台统一运行、比较和评分；本提交没有访问它们，因此不提供
也不声称任何官方分数或官方对照结果。** 以下只是作者本地合成数据的自测，用来
证明流程实际运行、校验器会拒绝错误，而不是用来替代平台评估。

### 本地合成库自测（synthetic library，17 个文件）

覆盖格式：PDF（v1/v2/副本）、DOCX、XLSX、PPTX、PNG、Markdown、CSV、JSON、
URL 快捷方式、TXT、空文件、未知二进制。运行结果：

- 17 个输入文件，54 个段落/行/表行/幻灯片 chunk，SQLite/FTS5 可用；
- 7 个版本组（其中 1 个是 v1→v2 的真实多版本组，含段落级 diff）；1 个精确
  重复组（v2 与 copy）；2 个别名（副本与 .url 快捷方式）；元数据覆盖与冲突
  （例如 sidecar year 与 PDF 内嵌 year 不一致）均保留；
- 5 个问题：3 个 answered、1 个 insufficient_evidence（化合物 Z 沸点；引用
  原文“未测量”并列出缺证）、1 个 conflict（当前稿件/工作簿 78% 与实验记录
  72% 的冲突，引用双方）；
- 12 条 claims、21 条引用，引用校验 **0 errors**；4–5 条预期内的提示性
  warning（历史版本引用、仅空白/排版归一化匹配、显式 absence 提示等）；
- `verification.overall_ok=true`；`status=partial`，原因是 PNG 需要 OCR、空
  文件和未知二进制这 3 个**真实的文本缺口**被如实记录，而不是被写成完成；
- 原始文件运行前后重新哈希一致；17 个副本操作成功，17 个备份校验通过。

**负向测试**：把某条引文改成“催化剂 X 产率 99%”，校验器报
`quote_not_in_cited_chunk`，`qa.verification.ok=false`；把 78% 的引文挂到
v1 的 chunk 上，也报 `quote_not_in_cited_chunk`。伪引文和错版本引用不会被
静默接受。

**权限逻辑**：用模拟 POSIX 身份/模式做单元测试：root 读取 mode 000 文件被拒；
root 读取 mode 600、属主非 root 的文件被拒；普通用户读取他人 mode 700 目录被
拒；755/644 等正常权限被允许。受限制内容不进入索引。

**最小示例**：8 个文件的 `examples/sample_case` 在 `example_answers.json` 上
运行 `finalize` 得到 `status=completed`、5 个答案、9 条 claims、13 条引用、
0 errors、4 条提示性 warning；`EXAMPLE_OUTPUT.md` 中明确写有 EXAMPLE ONLY。

### 相对基础 Agent 的可验证增益

平台会用相同输入、工具权限和知识库范围运行基础 Agent 与加载本 Skill 的 Agent，
并以白板作对照；本提交不伪造该对照。本 Skill 把可验证的增益落在以下机制上：

1. **版本感知**：当前值/历史值由版本组与状态明确区分，重复副本不污染版本序列；
   历史引用被标记但允许，当前结论不会误用旧版本。
2. **引用可核验**：不是“生成看起来合理的引用”，而是每条 claim 的引文、文件、
   版本、定位与 sha256 都必须通过确定性校验；伪引文/错版本被拒绝。
3. **缺证纪律**：`insufficient_evidence`/`absence`/`missing_evidence` 与
   `searched_scope` 是结构化字段，而不是一段“我找不到”的文字；面对确实没有
   依据的问题敢说没有并说明缺什么。
4. **过程可复核**：盘点、哈希、版本关系、索引、备份、副本、恢复、变更日志、
   契约符合性都在 `result.json` 中可逐项回查；换一个人可以按记录重跑。
5. **可靠体验**：无第三方 Python 依赖；可选外部工具缺失时如实降级；权限、
   OCR、旧格式、空文件、缺失声明文件、未链接元数据都有专门处理路径；结果
   校验与契约检查内置。
6. **生态可复用**：结构化的 schema、规则、边界、示例、CLI 和参考文档可直接
   被其他 Agent/人复用；示例与正式结果有明确区分。

### 诚实限制

- 固定三案例、其材料与官方基线/白板不在本提交包内，也未被本 Skill 获取；
  官方三案例的实际得分以平台为准。
- 本地自测中的 3 个文本缺口在本机无法用 OCR/转换消除；官方环境若有对应工具，
  Agent 可通过 `--text-overrides` 使用真实工具输出，但必须如实记录来源。
- 版本/别名推断基于证据（显式说明优先），弱关系会标为低置信；如果任务给出
  了与本 Skill 推断不同的人为规则，应在答案中说明并引用该规则，不应掩盖。
- 没有 GitHub 公开链接时不伪造链接；如提供，应放在根目录 `GITHUB_URL.txt`
  第一行（可含相对作品路径）。

## 附：提交包检查清单

- [x] `SKILL.md` 有合法 YAML frontmatter（`name`/`description`），用途、触发条件、
  调用方式、输入输出、状态与异常处理清楚。
- [x] 实际用到的全部脚本/规则/模板/参考文档随包。
- [x] 使用与方法说明 `README.md`，含依赖、路径、选项、输出、边界、维护。
- [x] 最小调用示例 `examples/sample_case` + `example_answers.json` +
  `EXAMPLE_OUTPUT.md`，且明确标注 EXAMPLE ONLY。
- [x] 纯文本、无凭证、无二进制文档、无官方预制答案/正式测试输出。
- [x] 未声称官方分数或官方对照；本地自测数据与结论可复跑。
- [ ] GitHub 公开链接：若提供，见 `GITHUB_URL.txt`；未提供则不伪造。
