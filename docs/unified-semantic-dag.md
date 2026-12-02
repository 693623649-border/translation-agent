# 三入口文档语义 DAG

本文定义影印 PDF、EPUB 和带文本层 PDF 的三个入口。提取实现各自独立；文字出版器
只读取章节阅读层，不直接读取 OCR 页、PDF 文本块或 EPUB XHTML。两类 PDF 默认
保留既有页级流程，也可显式启用单元级翻译，与 EPUB 共用翻译单元契约、翻译 runner
和事务回填校验。EPUB 仍使用自己的阅读层与发布报告。

`core.chapters.compile` 在 PDF 页级兼容路径中负责组装章节草稿，不是出版编译；
单元级路径由 `core.reconstruct.semantic` 直接从源页和目录构建草稿与翻译单元。

## 当前可执行依赖图

```mermaid
flowchart LR
    S["影印 PDF：OCR／可选校勘"] --> P["源页和映射目录"]
    T["带文本层 PDF：文本提取"] --> P
    P -->|"默认：逐页兼容"| L["可选逐页翻译 → 章节草稿 → 语义核验"]
    P -->|"显式启用：单元级"| R["跨页重构和去页眉"]
    R --> Q["语义审查"]
    Q --> U["可选单元翻译 → 事务回填"]
    Q -->|"不翻译"| I["原文直通"]
    U --> O["人工审定覆盖"]
    I --> O
    L --> C["阅读层清洗"]
    O --> C
    C --> W["EPUB／DOCX／知识库"]
    O -->|"单元级：采用最终章节标题"| B["保留原页的带目录 PDF"]
    P -. "页级：采用映射目录" .-> B
    W --> V["PDF 发布验收"]
    B --> V
    E["EPUB：ZIP／OPF 与 XHTML 语义提取"] --> EQ["语义审查"]
    EQ --> ET["可选单元翻译和回填／原文直通"]
    ET --> EP["EPUB 阅读层与出版物"] --> EV["EPUB 原生验收"]
```

带文本层 PDF 不运行 OCR。参考 PDF 保留原页面，只为它写入书签，不使用章节
Markdown 重新排版。单元模式先完成翻译和人工审定，再将最终标题同步给书签。

## 进一步统一的目标（未完全实现）

```mermaid
flowchart LR
    subgraph S["入口一：影印 PDF"]
        S1["源文件检查"] --> S2["逐页 OCR 与版面"]
        S2 --> S3["OCR 校勘与目录映射"]
        S3 --> S4["assemble_draft\n语义重建前章节草稿"]
    end

    subgraph E["入口二：EPUB"]
        E1["ZIP/OPF 安全检查"] --> E2["spine/XHTML 提取"]
        E2 --> E3["noteref 与注释定义恢复"]
    end

    subgraph P["入口三：带文本层 PDF"]
        P1["源文件检查"] --> P2["文本层与几何提取"]
        P2 --> P3["阅读顺序、目录与注释恢复"]
    end

    S4 --> R["core.reconstruct.semantic"]
    P3 --> R
    E3 --> R
    R --> DS["document.semantic.source\n块、标题、表格、引用、定义、来源审计"]
    DS --> HR["core.semantic.review\nappend-only 决定 + policy"]
    DS --> T1["core.semantic.translate.prepare"]
    T1 --> T2["core.semantic.translate.run"]
    T2 --> T3["core.semantic.verify"]
    T3 --> C{"结构、术语与定位符通过？"}
    C -->|"否"| Q["audit/review queue\n阻断发布"]
    C -->|"是"| DT["document.semantic.translated"]
    DT --> A["core.semantic.apply\n源 SHA 与单元集合复验"]
    HR --> A
    A --> Z["core.publication.sanitize"]
    Z --> PUB["知识库 / EPUB / DOCX 发布器"]
    PUB --> PKG["包结构门"]
    PKG --> REN["固定环境渲染门"]
    REN --> REP["publication.report"]
```

目标顺序有三个不变量：

1. 页或 XHTML 只能作为文字出版器的来源证据，不能成为 EPUB/DOCX/KB 的隐式
   输入；明确标注的 `reference PDF` 视觉旁路除外；
2. 统一 Provider 完成后，
   `assemble_draft → reconstruct.semantic → translate → sanitize → publish` 的顺序
   不得由 Recipe 改写；当前 PDF 兼容边的页级翻译仍位于 `assemble_draft` 之前；
3. 任一不确定引用落点进入 `audit/review queue`，不得由模型静默猜测后继续发布。

## 三个入口的边界

下表描述目标契约。当前 Graph 入口已经完成显式选择、全页文字覆盖、来源绑定与
共同下游；几何栏序证明和 PDF 上标—脚注关系恢复目前仅由独立
`translation_agent/sources/born_digital_pdf_import.py` 提供，尚未成为 Graph `core.pages.text_extract` 的
发布能力。

| 入口 | 适用判定 | 入口专属工作 | 收敛产物 |
| --- | --- | --- | --- |
| 影印 PDF | 无可信文本层，或抽样文本层质量未过门 | OCR、版面、页码映射、跨页拼接、语义重建前章节草稿 | `document.semantic.source` |
| EPUB | ZIP/OPF/spine 可解析且无 DRM 阻断 | XHTML 结构、内部链接、`noteref`/定义闭环 | `document.semantic.source` |
| 带文本层 PDF | 抽样覆盖率、字符质量、阅读顺序均过门 | 文本与几何提取、栏序恢复、脚注候选匹配 | `document.semantic.source` |

当前 Graph 不进行自动识别；正式运行必须选择 `scanned-pdf` 或 `text-pdf`，
并把源文件 SHA-256 和所选 adapter 写进来源身份。同一输出目录不得在没有显式
迁移的情况下切换 adapter。
当前 text-PDF Graph 会对整本逐页验收，不使用抽样：内部正文页缺少文字层即
阻断，纯空白首尾页以显式检查点保留。更高阶的字符质量、栏序和脚注语义门由
独立 importer 提供；它们接入统一 Provider 后也必须明确阻断或要求用户选择
OCR，不能静默降级并复用另一入口的缓存。

DOCX 语义迁移属于审定稿导入/回归工具，不计入这三个源书入口。它若进入同一
发布链，也必须先生成等价的 `document.semantic.source`，不能把已有 Word 当作
已通过语义验收的证据。

## CLI 命名

当前兼容入口继续有效：

```bash
# 影印 PDF
python translation_agent/cli/graph_pipeline.py book.pdf -o outputs/book --phase all --plan

# 带文本层 PDF
python translation_agent/cli/graph_pipeline.py book.pdf -o outputs/book --phase all \
  --source-mode text-pdf --translate-non-chinese \
  --recipe recipes/text-pdf-full-publication.toml

# 直接生成标准语义层（适用于独立翻译单元工作流）
python translation_agent/sources/born_digital_pdf_import.py import book.pdf -o outputs/book-semantic

# EPUB
python translation_agent/sources/epub_semantic_import.py import book.epub -o outputs/book

# EPUB 与独立 PDF 语义导入器共享的单元级准备与翻译
python translation_agent/semantic/semantic_translation_runner.py prepare \
  outputs/book/semantic/translation-units.jsonl \
  -o outputs/book/semantic/prepared.jsonl
python translation_agent/semantic/semantic_translation_runner.py run \
  outputs/book/semantic/translation-units.jsonl \
  -o outputs/book/semantic/translations.jsonl
```

`translation_agent/sources/born_digital_pdf_import.py` 是语义抽取与翻译单元工具，不是完整 Graph
publication recipe：它不会伪造 `pages/page_XXXX.json`。需要正式
`publication.report` 时应使用上面的 `--source-mode text-pdf` Graph 入口；若
抽取器检测到不能闭合为定义的可见上标，则以
`pdf_visible_superscript_unresolved` 阻断，待人工恢复脚注关系后才可回填译文。

当前产品 facade 已使用“动作 + 来源类型”，不再让 WebUI 直接拼 legacy CLI。
CLI 与 Web worker 都由 `RunExecutionService` 编译同一份 RunSpec；PDF 与 EPUB 的
完整 `run` 都编译为真实 Graph target closure：

```text
translation-agent plan      SOURCE -o OUTPUT [--source-mode scanned-pdf|text-pdf|epub]
translation-agent run       SOURCE -o OUTPUT [--source-mode scanned-pdf|text-pdf|epub]
translation-agent ingest    SOURCE -o OUTPUT [--source-mode scanned-pdf|text-pdf|epub]
translation-agent translate        -o OUTPUT [--prepare-only]
translation-agent apply            -o OUTPUT [--translations FILE]
translation-agent review           -o OUTPUT
translation-agent publish          -o OUTPUT [--format epub|docx]
translation-agent status           -o OUTPUT
```

`run` 是完整产品动作；其余命令是可审查、可恢复的兼容细粒度动作。PDF 与 EPUB
计划中的 `executor` 都是 `graph`。单独 `publish` 仍是兼容草稿工具，不等价于
执行包含发布验收的完整 `run`。

### PDF 单元级翻译

```bash
# 保留现有默认：逐页翻译。新任务可先只看单元级计划。
translation-agent plan book.pdf -o outputs/book-unit --source-mode text-pdf \
  --translation-granularity unit --toc-source outline

# 正式翻译与发布（两类 PDF 均可使用此 recipe，章节目录来源可另选）
translation-agent run book.pdf -o outputs/book-unit --source-mode text-pdf \
  --recipe recipes/pdf-unit-publication.toml --toc-source outline --config pipeline.toml

# 已是目标语言的原文发布；允许纯图像封面、封底，不接受缺少文字层的中间页
translation-agent run book.pdf -o outputs/book-original --source-mode text-pdf \
  --translation-granularity unit --toc-source outline --allow-boundary-image-pages \
  --no-translate --no-rag-embed
```

`--translation-granularity unit` 适用于两类 PDF 的 `all`／`compile`，不是单独
`--phase translate` 的逐页节点。兼容默认仍是 `page`，已有书不自动迁移；试运行用
新的输出目录。扫描件沿用本地 OCR 配置；需要翻译时，macOS 的文本模型由已配置的
`group/general` 提供。已有 PDF 书签或手工目录不需要目录模型。确定性重构、审查门、
回填、阅读层清洗及发布验收不增加模型调用；人工审定稿不被模型改写。

单元模式保留源页覆盖验收和独立源审计，译文验收从逐页覆写切换到单元级证据。译文
缓存按翻译语义身份与源单元复用。回填与人工审定的最终标题同步到 PDF 书签；源目录
仍单独留存。简体中文同语种直通不会调用翻译模型。

`translate` 的模型结果仍必须经过共享 `semantic_apply` 复验后才能写入章节。正式
Word 的 PDF Graph 目标仍是 `publication.word_report`，不能以裸
`publication.docx` 作为成功条件。EPUB 的正式目标是
`publication.epub_report`；默认 `verify=true` 且 targets 为空时自动选择它，报告
写入 `audit/epub-release-report.json`。`--no-verify` 时空 targets 才规范化为
`publication.epub` 与 `publication.docx` 两个草稿。

EPUB target 集合还包括 `source.epub`、`chapters.semantic`、
`semantic.translation_units`、`semantic.translations` 和 `chapters.reader`，便于
缩窄目标做检查或恢复。EPUB 不支持知识库、参考 PDF、`publication.report` 或
`publication.word_report`；Graph Recipe 也尚未接入 EPUB Graph，传入 `--recipe`
会在计划阶段明确失败，而不是静默忽略。EPUB native report 只覆盖 EPUB；同一任务
额外生成的 Word 仍为草稿。所有语义路径统一使用 `.translation-cache/`。

CLI 示例：

```bash
# 只计划；会读取并安全检查源 EPUB，但不调用模型
translation-agent plan book.epub -o outputs/book \
  --source-mode epub --target publication.epub_report

# 默认：翻译并运行 EPUB-native 正式发布门
translation-agent run book.epub -o outputs/book \
  --source-mode epub --config pipeline.toml \
  --translation-profile deepseek_flash

# 原语言正式 EPUB（不调用翻译模型，语言目标需与内容一致）
translation-agent run book.epub -o outputs/book \
  --source-mode epub --no-translate --target-language en

# 明确生成未验收草稿
translation-agent run book.epub -o outputs/book \
  --source-mode epub --no-verify
```

WebUI 使用同一规则：EPUB 默认开启质量门；启用时必须选择 EPUB，目标为 native
report。关闭质量门后才能创建裸 EPUB/Word 草稿任务。产物页只有在 report、Graph
state 和 EPUB 文件哈希匹配时才把 EPUB 标为正式。

## Canonical TranslationUnit 契约

EPUB 与独立 born-digital PDF importer 的当前 writer 都写同一种 JSONL 行：

```json
{
  "schema_version": 1,
  "id": "chapter-0001-u0001-...",
  "chapter_id": "chapter-0001",
  "sequence": 1,
  "kind": "paragraph",
  "source_markdown": "...",
  "source_sha256": "...",
  "locators": [
    {
      "adapter": "epub",
      "source": "OEBPS/chapter.xhtml",
      "page": null,
      "href": "OEBPS/chapter.xhtml",
      "anchor": null,
      "block_index": 0
    }
  ]
}
```

八个顶层字段固定；`source_sha256` 必须等于 `source_markdown` 的 SHA-256，
`sequence` 从 1 连续递增，`block_index` 从 0 计数。`kind` 使用 canonical
`heading`、`paragraph`、`list_item`、`table`、`footnote_definition` 等枚举。
EPUB locator 保存源 spine `href`；文字 PDF locator 使用 `adapter=text-pdf` 并保存
页或页范围证据。locator 只存在审计层，发布清洗不得把源坐标泄漏到读者产物。

`TranslationUnit.from_dict()` 是 strict reader，只接收以上 canonical 形状。为保持
既有检查点可恢复，runner 与 apply 的输入边界使用兼容 normalizer：schema-v1 旧
EPUB 行的 `source_href` 会转换成 locator，旧文字 PDF 的 `source_pages` 亦然，
`kind=list` 转为 `list_item`。兼容读取拒绝新旧 locator 字段混写；所有当前 writer
只写 canonical 形状，旧字段不会继续传播到新产物。

## 发布硬阻断

以下门必须 fail closed。`--force` 可以重算缓存，不能绕过这些门。

| 门 | 最低阻断标准 |
| --- | --- |
| `SOURCE_IDENTITY` | 源路径/哈希、adapter 或输出目录绑定不一致 |
| `SOURCE_SAFETY` | EPUB 路径穿越、加密/DRM、外部资源未封存；PDF 解析失败 |
| `SEMANTIC_ORDER` | 章节、块或翻译单元集合缺失、重复、乱序，或源 SHA 不匹配 |
| `REFERENCE_CLOSURE` | 引用与定义非一一对应、ID 重复、孤儿定义/续段、低置信度落点 |
| `TRANSLATION_STRUCTURE` | 保护标记少传/多传/重排，标题或表格结构改变，模型前言/围栏混入 |
| `TRANSLATION_LANGUAGE` | 长正文无中文、异常长度比、显著未译普通英语、目标文字系统错误 |
| `TERMINOLOGY` | 书名、章名或强制术语表违反项目策略；同一标题出现多个译名 |
| `INDEX_LOCATORS` | 数字范围、`n.` 注释定位符、参见/另见目标丢失或不可识别 |
| `REVIEW_STATUS` | 任一 `needs_review` 未消解，或 audit 与当前语义摘要不一致 |
| `PUBLICATION_SANITIZE` | 来源文件坐标、原页锚点、内部 token 泄漏；清洗非幂等 |
| `PACKAGE_VERIFY` | EPUB manifest/spine/nav 断裂；DOCX OOXML 关系、脚注类型或 ID 错误 |
| `RENDER_VERIFY` | 异常空白、溢出、超密页、意外分页、缺字或字体环境漂移 |

EPUB-native gate 当前覆盖 package、资源清单、canonical 可见文本、脚注计数、导航
顺序及所有输出 XHTML 的 `href`/`src` 目标与 fragment；外部超链接只允许
`http`、`https`、`mailto`，外部图片/媒体一律阻断。它不是视觉渲染门，也不验证
阅读器兼容矩阵、图片像素或 alt 文本质量。当前 text-first publisher 已用两遍
manifest 映射重写普通跨-spine XHTML 链接并保留目标 fragment，但尚未完整复制
源 EPUB 图片或重写非 spine 资源；此类书
可能在 native gate 明确失败，应先补资产/链接重写能力，不能关闭检查后宣称正式。

索引中的目标页码不能用普通“译文长度”门替代。翻译前应解析为独立 locator
token，翻译后逐 token 对账；例如 `158n.5` 不得被不一致地改成 `158注5`，
`180–84` 也不能被当作普通数字短语重写。

## QA 测试设计

### 单元契约

- canonical unit writer（EPUB 与独立文字 PDF importer）均产出相同八字段形状、
  稳定 unit ID、源 SHA、locators 和严格顺序；PDF Graph 切换单元级翻译后必须复用
  同一断言；
- `assemble_draft` 必须拓扑先于 `reconstruct.semantic`，所有 publisher 必须依赖
  `semantic.reviewed` 和 `publication.sanitized`；
- 翻译响应分别注入：缺 token、重复 token、错序 token、模型前言、代码围栏、
  全英文、极短译文、英文普通词残留，逐项断言不落盘；
- 注释 fixture 覆盖真脚注、章末注、匿名续段、孤儿续段、重复 ID 和低置信度落点；
- 索引 fixture 精确覆盖 `12-14`、`86n.18`、`158n`、交叉参见和内部链接清洗；
- 术语 fixture 固定书名、章名和同形多义词，并把术语表摘要纳入缓存身份；
- sanitize 连续运行两次摘要相同，且不删除可见语义内容。

### 端到端最小样本

| fixture | 必须验证的回归 |
| --- | --- |
| `pdf_ocr_two_pages` | 跨页断句后才建语义块；无页眉页码泄漏 |
| `pdf_text_two_columns` | 文本层覆盖率合格、双栏阅读顺序稳定、脚注落点确定 |
| `epub_spine_notes` | spine 顺序、noteref/definition 闭环、匿名续段归并 |
| `translation_mixed_index` | 中文覆盖、未译英语、标题/术语一致、locator 原样闭环 |
| `docx_true_footnotes` | separator、continuationSeparator、关系文件和渲染空白回归 |

每个 fixture 都应运行三类断言：语义 JSON/JSONL 的结构断言、发布包的结构断言、
固定字体环境下的页面外观断言。任何一步失败都不得生成或更新
`publication.report`；失败报告须列出精确 chapter/unit/footnote ID 和可重跑命令。

## 迁移约束

带文本层 PDF 继续使用显式 `--source-mode text-pdf`；该入口不自动切换到 OCR。
先对新输出目录做单元级验收，不用覆盖既有书来试验。显式使用 `page` 与启用单元
翻译的 recipe 冲突时，计划阶段报错，不静默改用另一条路径。

影印 PDF、带文本层 PDF 的单元模式与 EPUB 已共用标准翻译单元、翻译 runner 和
回填事务。源语义重构和发布报告仍由各自的入口负责；不能把共享翻译能力当作
几何双栏排序或 PDF 上标—脚注恢复已在完整 Graph 中实现。
