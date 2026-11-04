# HANDOFF

跨会话交接。执行新任务前先读本文件；只记录可复核的工程事实、踩过的坑和复现方式，不抄录书籍正文。

## 2026-11-04 · 全仓屎山清理（分支 cleanup/workflow-legacy，基线 c3c5e88）

### 结果

| 项 | 值 |
| --- | --- |
| 提交 | `002c519` 归档 12 个零引用逐书脚本；`66bcef6` 删死代码 -2963 行；`30feb5d` 防御性清理 |
| 规模 | 52 文件，+328/−3065；全量测试与基线同口径 exit 0，零回归 |
| 方法 | 7 维度并行审计（死代码/新旧路径重复/一次性脚本/防御性冗余）→ 每维度独立对抗验证 → 分批执行 |
| 附带修复 | `_detect_language` 编译/验证两侧阈值漂移（同文本判不同语言）→ 共享 `publication/language_detection.py` |

### 经验教训（按可复用性排序）

1. **“停用不删除”是屎山主因**。`ce62899`/`ce5e762` 移除云 OCR 时只删配置与构造分支（127 行），约 1000 行 provider 类（CodingPlanVisionOCR/McpStdioClient）、GlmClient 的 5 个 OCR 方法、跨进程限流器和 12 个专用测试留存 5 周，且 `skills/pdf-translation-pipeline/SKILL.md` 仍在指示用 GLM/Coding Plan OCR（与 AGENTS.md 冲突）。**移除 provider 时必须同步删实现+测试+grep 文档/skill 的操作指引**。
2. **死代码判定三个易错点**：外部零引用 ≠ 死（TesseractOCR 外部零引用但有内部诊断构造点；GlmClient 看似旧 OCR 客户端，实为 DeepSeekClient/LocalClient 的活跃 HTTP 基类）；仅测试引用 = 死代码 + 死测试一起删；**文档承诺优先于引用计数**（`restore_translated_chunks` 零生产调用，但 `docs/product-architecture.md` 承诺“备份可整体还原”，驳回删除）。
3. **重复实现里藏着真 bug，但清理时不能顺手统一**。本次发现 `_detect_language` 阈值两侧漂移、kb_ingest argv/stdin 分发缺省值语义分叉（limit=0 被改成 6）、编译侧审定稿规范化会误删正文数字、发布侧脚注检查接受非法关系类型——除第 1 项（纯收敛、探针验证输出一致）随批修复外，其余统一都会改变行为，需独立任务先修规则再收敛。
4. **README 登记的模板不按零调用删**。`tools/books/` 的 10 个 README 登记脚本保留；12 个未登记且零引用的才归档到 `archive/books/`。
5. **测试对比必须同口径**。`test_book_pipeline` 的 2 个用例（`test_translation_rejects_missing_numbered_definition`、`test_translation_rejects_invented_ascii_ellipses`）单独跑模块失败、`unittest discover` 全量跑通过——基线 c3c5e88 同样如此（用 `git worktree add <tmp> c3c5e88` 复现）。这是既有的测试顺序依赖/状态污染，未在本次处理；排查测试结果先确认跑法口径。
6. **多 agent 并发改同一 worktree 时，中途跑的测试会撞半成品**（一个 agent 的测试曾读到另一 agent 删除到一半的函数）。验收测试必须在全部 agent 结束后的稳定状态跑。

### 遗留（已核实、待独立任务，勿在清理时顺手做）

- 重复实现收敛清单：`_strip_reviewed_publication_metadata`（先修编译侧误删正文数字）、`_check_docx_note_contract`/`inspect_docx_footnotes`（先修发布侧接受非法关系类型）、`_load_kb`/`_apparatus_weights`（全局格式兼容是有意行为）、kb_ingest/kb_qa 的 argv 分发统一（先修缺省值语义）、`load_env_file`×3、`_atomic_write_text`×4、EPUB 工具函数×2、`_ranges`×3、五个插件 index.js 的进程桥接、`build_translation_client`/`resolve_translation_identity` 优先级解析、`_status_handler` profile 选择、`verify_publication` 参数构造、chinese_semantic_screen 报告构造。
- `ingestion/pdf_text_agent.py`（1489 行）：skill:105/README:475/pyproject legacy 依赖仍有兼容承诺，明确退役后再归档。
- `translation/regenerate_reviewed_chapters.py`：保留（跨页章级重建能力 + 7 个测试；当前绑定 DeepSeek），接入正式入口或明确停用后再处置。

### 复现

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q   # 全量，基线与清理后均 exit 0
# 顺序依赖用例（基线同样失败，非回归）：
.\.venv\Scripts\python.exe -m unittest tests.test_book_pipeline -q
```

## 2026-10-22 · 《四个四重奏：艾略特诗选》入库

### 结果

| 项 | 值 |
| --- | --- |
| 书名 | 《四个四重奏：艾略特诗选》 |
| 作者 | T.S. 艾略特 |
| 版本 | 译林出版社，2017；前言署裘小龙（译者信息未写入 `author` 字段） |
| 源文件 | `.lody/attachments/` 下 EPUB；SHA-256 `de0314c66d0e7399bbebb53a0c0918c208b7f3d84caaad684b6db8597b3e3ed7` |
| 工作区 | `outputs/四个四重奏-艾略特诗选/` |
| 正文 | 17 章、33 块、98,100 字符（章正文 98,132；差 32 为空白/分段） |
| 向量 | 33 块，智谱 `embedding-3`，2048 维，`status=ready` |
| 元数据 | `knowledge_base.meta.jsonl` 覆盖率 1.0 |
| Word | `四个四重奏-艾略特诗选.docx`；逐字门 0 缺字 / 0 多字 / similarity 1.0 |
| 语言门 | 33 块全部判为中文，`allowed_foreign=false`；未使用 `--allow-foreign` |
| 检索 | 单书 `--mode hybrid`，`semantic_used=true`；两问均命中对应章节 |

检索实测：

- `荒原 四月 最残忍的月份` → 《荒原（1922）》章节，`channels=lexical+semantic`。
- `时间 现在 过去 将来 玫瑰园` → 《四个四重奏》章节，首条正文以“燃毁的诺顿”开篇。

未做：没有执行全局 `translation-agent-global-kb sync`；EPUB-native 发布门尚未接入，Word 仍是草稿，不能宣称 `release_ready`。

### 本次修复：EPUB 前导标题被吞

- 位置：`tools/kb_ingest_plugin/kb_ingest.py` 的 `parse_epub_chapters`。
- 旧行为：把文档开头连续的**所有** heading 都当作章节名从正文移除。诗歌集常见 `<h1>诗（1920）</h1><h3>小老头</h3>`，结果首首诗题/节题（“小老头”“燃毁的诺顿”“一、死者葬仪”）被静默删除；而 Word 逐字门仍然通过，因为门只比较 Word 与已经截断的 `chapters`。
- 现行为：只消费第一个 heading（`headings[:1]`）作为章节名，后续前导 heading 保留在正文。
- 回归测试：`tests/test_kb_ingest.py::SourceAdapterTests::test_epub_leading_poem_title_is_preserved`。
- 额外校验：`kb_ingest.read_source(epub)` 的章正文与最终 `knowledge_base.jsonl` 去空白后完全相等（89,610 字符，`ratio=1.0`），证明切块没有丢正文。

### 踩坑与约束

1. **`translation-agent run --source-mode epub` 不生成知识库。**
   它只做 semantic import + EPUB/DOCX 发布；`publish_spec` 不接受 `publication.knowledge_base`。
   入库要走 `tools/kb_ingest_plugin/kb_ingest.py`（即 `kb_ingest_source` 的 CLI 等价入口），再执行 `translation-agent-kb register`。

2. **Windows 受限模式写不进 `outputs/`。**
   `outputs/` 是 Medium integrity，受限进程是 Low；`New-Item` 和 Python 写都会 `WinError 5`。本次最终切到完全访问后才写入。不要在受限模式下反复重试，也不要通过改 `outputs` 的 ACL/完整性标签来绕过。

3. **受限模式下 `tempfile.mkdtemp` 创建的子目录不可写。**
   跑 `tests.test_kb_ingest` 时若遇到 `PermissionError`，可把临时目录放到工作区并用普通 `Path.mkdir` 替代 `mkdtemp`（本次用了一个临时 shim 跑通 57 个用例），或直接切完全访问。`tests.test_kb_ingest` 本身不依赖网络。

4. **章节标题带脚注标记。**
   EPUB 的 `h1` 内含 `[1]` 之类的脚注标记，`chapter_titles` 会保留成“荒原（1922）[1]”“空心人（1925）[1]”。这是源文标记，**不要盲目删除**；正文中的 `[n]` 与末尾《注释》章对应。引用时如需干净书名/章名，可在展示层省略 `[n]`，不要改语料。

5. **“来源页码痕迹”警告可能是假阳性。**
   本书报告 21 处 `standalone_numbers`，其中包含《四个四重奏》的乐章编号“1”“2”等，不是 PDF 页码。实际 Word 保留了这些编号，逐字门 0 缺字；不要按警告全局删除独立数字。

6. **诗歌行不需要 `--allow-line-breaks`。**
   本书每行是独立 `<p>`，入库后 `line_break_count=0`，`paragraphs_with_line_breaks=0`。逐字门 0 缺字。只有源文用 `<br/>` 造成段内换行且确认是诗歌/列表时，才使用该开关，并把 warning 写进交付。

### 复现命令

在仓库根目录、已激活 `.venv` 的 PowerShell 中执行。

入库（中文标题/路径走 stdin，避免 Windows argv 代码页破坏）：

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$request = @'
{"command":"ingest","args":{
  "source":"<绝对路径>/四个四重奏.epub",
  "output_dir":"E:\\Deeplearning\\translation-agent\\outputs\\四个四重奏-艾略特诗选",
  "title":"四个四重奏：艾略特诗选",
  "author":"T.S. 艾略特",
  "language":"zh"
}}
'@
$request | .\.venv\Scripts\python.exe tools\kb_ingest_plugin\kb_ingest.py --stdin-json
```

注册向量与单书检索：

```powershell
.\.venv\Scripts\translation-agent-kb.exe register "outputs\四个四重奏-艾略特诗选" --model embedding-3
.\.venv\Scripts\translation-agent-kb.exe status "outputs\四个四重奏-艾略特诗选"
.\.venv\Scripts\translation-agent-kb.exe retrieve "outputs\四个四重奏-艾略特诗选" "荒原 四月 最残忍的月份" --mode hybrid --top-k 5
```

回归测试：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_kb_ingest -q
```

保真自检（解析源 EPUB 与最终语料去空白比较）：

```powershell
.\.venv\Scripts\python.exe -c "import json,re,sys; from pathlib import Path; sys.path.insert(0,'tools/kb_ingest_plugin'); import kb_ingest; ws=Path('outputs/四个四重奏-艾略特诗选'); rows=[json.loads(l) for l in (ws/'knowledge_base.jsonl').read_text(encoding='utf-8').splitlines()]; chapters,_=kb_ingest.read_source(next(Path('.lody/attachments').glob('*四个四重奏*.epub'))); norm=lambda s: re.sub(r'\s+','',s); print(norm(''.join(c['body'] for c in chapters)) == norm(''.join(r['content'] for r in rows)))"
```

### 交付边界

- 本次只做单书注册，不自动全库同步。
- `knowledge_base.jsonl` 是规范正文；向量、评分、装置注释都在侧车文件里，不写回正文。
- 章节标题保留 `[n]`，正文保留 `[n]` 脚注标记；《注释》章独立成块。
- 如需“纯净版”Word/源文，应先清理源文中的独立页码与标题脚注标记，再重新入库和重建向量；不要直接改 `knowledge_base.jsonl` 或放宽逐字门。
