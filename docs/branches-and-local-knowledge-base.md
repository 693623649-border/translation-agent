# 分支分工与 macOS 知识库维护

## 维护选择

本机日常开发和运行使用独立的 `macos` 分支，工作目录是
`/Users/dddkazusa/translation-agent`。原生 CPU OCR、新书生产、DOCX 处理、
单书/合辑 RAG 和跨书 SQLite/FTS5 索引都在这条本地主线上维护。

`macos` 从当前本机版本 `4ff0d287ffef56b58aed36dc25b4f92b94e9e520` 分出，
保留已有的 macOS 代码与共同历史。该基线过去已经合入 macOS OCR/RAG；
本次分支拆分不重写历史，从此独立发展。

`macos` 未设置 upstream。`git fetch origin` 只刷新远端引用，可以用于比较；
不从 `origin/master` 或 `origin/deploy/*` 执行 pull、merge、rebase，也不把
macOS 改动自动合回 Windows/服务器分支。通用修复需要跨平台共享时，先由用户
明确指定修复及目标分支，再单独移植、检查。发布本分支也需要用户明确要求；
未来若设置跟踪关系，应对应专用的远端 macOS 分支。

## 各分支用途

| 分支 | 用途 | 维护建议 |
| --- | --- | --- |
| `macos` | 本机 CPU OCR、PDF/EPUB/DOCX 生产、统一 DAG、发布门、RAG、跨书索引 | 本机独立开发主线 |
| `master` / `origin/master` | 拆分时的共同历史与远端默认分支 | 保留供比较；macOS 日常开发不在此进行 |
| `origin/deploy/paddleocr-rtx5090` / `origin/deploy/vllm-translation-rtx5090` | 远端 Windows/服务器部署线 | 独立维护，不整体合入 macOS |
| `codex/macos-kb-integration` | 原有合并基线 worktree | 保留作历史参照 |
| `codex/native-paddleocr-macos` | 早期 macOS 产线及前端 worktree | 保留历史和未提交前端工作，不自动合入 |
| `codex/global-knowledge-base` | 早期知识库原型 | 保留作历史参照 |
| `codex/debug-latest` | 过时调试快照 | 不继续开发 |

独立分支保存已提交的代码历史；未提交改动属于对应 worktree，不能仅靠
保留分支名备份。书籍、索引、模型和本地配置仍按下文单独维护。

## 从 PDF 添加新书

首次为 macOS 分支环境安装依赖；本机已有模型无需重新下载：

```bash
cd /Users/dddkazusa/translation-agent
.venv/bin/python -m pip install -e '.[web,legacy,paddle]'
.venv/bin/translation-agent-paddle status --variant mobile
# 仅在 status 提示缺少模型时运行：
# .venv/bin/translation-agent-paddle setup --variant mobile
```

先用本机 CPU 做 OCR，不请求翻译或目录模型：

```bash
.venv/bin/translation-agent run /absolute/path/new-book.pdf \
  -o /Users/dddkazusa/translation-agent/outputs/new-book \
  --source-mode scanned-pdf --phase ocr --target pages.raw \
  --ocr-backend paddleocr-native --paddle-native-variant mobile \
  --no-translate --no-verify --no-rag-embed
```

这里的 `--no-verify` 仅用于原始 OCR 检查点，不能把它视为已验收知识库。
随后完成目录/章节组织、必要的翻译与校对，再运行完整生产流程：

```bash
.venv/bin/translation-agent run /absolute/path/new-book.pdf \
  -o /Users/dddkazusa/translation-agent/outputs/new-book \
  --source-mode scanned-pdf --ocr-backend paddleocr-native \
  --paddle-native-variant mobile --config pipeline.toml \
  --target publication.report --no-rag-embed
```

目录、校勘和翻译阶段仍使用所选 Profile 的文本模型；本机 OCR 不等于整条流程离线。
原文无需翻译时加 `--no-translate`。有文字层的 PDF 使用 `--source-mode text-pdf`。
如已有人工目录，可用 `translation_agent/pipeline/book_pipeline.py --phase toc --toc-json ... --page-offset ...`
导入，避免模型识别目录。完整报告保留 OCR 页码与存疑标记检查、语义评审、Word 渲染等门槛；
按报告修复后重跑，不能把 `--no-verify` 作为正式发布的替代。

人工 OCR 抽样层已移除；发布和知识库入库不依赖人工样本、金标准录入或 CER 阈值。

### 竖排日文快速入库（固定节点）

只入知识库、不做发布验收时，按以下顺序执行，不再试跑视觉模型 OCR：

1. OCR：`--ocr-backend paddleocr-native --paddle-native-variant server --ocr-reading-direction vertical`
   （本机 CPU 约 5 秒/页；视觉模型 OCR 实测 55–205 秒/页，不作首选）。
   若只剩空白页报 `detected no text on a nonblank page`，目视确认后按空白页记录，不换后端重跑。
2. 目录：由一个子代理读目录页图像，直接产出 `--toc-json`，章界以章扉页为准，并核对章扉与首节页。
   不依赖模型从 OCR 文本识别目录。
3. 翻译：一个快速文本 Profile（`--translation-profile`），并发 16。
4. 编译：`--phase compile --granularity chapter --no-verify --no-epub --no-docx --no-bookmarked-pdf`。
5. 同步：跨书 `sync` 后 `verify`。

OCR 与目录子代理可并行；配置文件只保留一个 OCR Profile 和一个文本 Profile。

自动检查的范围见[发布质量门](../skills/pdf-translation-pipeline/references/release-gate.md)。
正文修改后重建书籍产物，确认验收状态，再运行下文的跨书 `sync`。

需要网页界面时，使用同一环境的 `.venv/bin/translation-agent-web`，
在“扫描 PDF”中选择“本机 PaddleOCR（CPU）”。网页任务使用独立任务目录；
跨书索引默认扫描 `outputs/`，需将选定成品工作区复制至该目录后同步，
或显式用 `sync --outputs` 指定实际成品父目录。

## 代码与书籍数据分开维护

本机核对到的路径：

- 当前 macOS 代码（`macos` 分支）：`/Users/dddkazusa/translation-agent`。
- 历史 macOS 前端工作（`codex/native-paddleocr-macos`）：`/Users/dddkazusa/translation-agent-debug`（独立 worktree）。
- 现有书籍数据：`/Users/dddkazusa/translation-agent/outputs`。
- 跨书派生索引：`/Users/dddkazusa/translation-agent/global_knowledge_base.sqlite3`。

在 `macos` 工作目录运行生产与检索即可。历史 macOS 前端 worktree 有尚未提交的
开发内容，继续原样保留；本次分支拆分没有移植这些改动。同一本书避免多个任务同时写入。
各 worktree 保留独立虚拟环境，避免 editable install 的命令指向另一条分支。

Git 提交只保存代码、测试和文档。`outputs/`、SQLite、原书和本地配置已被忽略，
不会随 `git push` 备份；书籍数据需要单独备份。更新书籍内容不要求 Git 提交。

## 更新与调用跨书知识库

在 `macos` 分支根目录、已安装项目依赖的环境中执行：

```bash
cd /Users/dddkazusa/translation-agent
.venv/bin/python translation_agent/knowledge/global_knowledge_base.py \
  --db /Users/dddkazusa/translation-agent/global_knowledge_base.sqlite3 \
  sync --outputs /Users/dddkazusa/translation-agent/outputs
.venv/bin/python translation_agent/knowledge/global_knowledge_base.py status
.venv/bin/python translation_agent/knowledge/global_knowledge_base.py verify
.venv/bin/python translation_agent/knowledge/global_knowledge_base.py search '自然主义' --limit 5
.venv/bin/python translation_agent/knowledge/global_knowledge_base.py search '私小説' \
  --workspace 私小説論 --scope pages
```

每次新增书籍、修订正文或更新 apparatus 侧表后重跑 `sync`；它全量构建派生索引，
成功后原子替换数据库，不修改书籍内容。旧 schema v1 也通过 `sync` 升级。
已有 `knowledge_base.jsonl` 是主要检索语料；缺失时按 `chapters.json` 导入 Markdown。
单独放入 PDF/DOCX 不会自动 OCR、翻译或产生正文索引，应先用相应产线处理。

从任意工作目录调用已安装的入口时，显式指定数据库：

```bash
/Users/dddkazusa/translation-agent/.venv/bin/translation-agent-global-kb \
  --db /Users/dddkazusa/translation-agent/global_knowledge_base.sqlite3 \
  search '自然主义' --limit 5
```

在加载本仓库模块的 Python 环境里调用：

```python
from translation_agent.knowledge.global_knowledge_base import search, sync_outputs

db = "/Users/dddkazusa/translation-agent/global_knowledge_base.sqlite3"
sync_outputs("/Users/dddkazusa/translation-agent/outputs", db)
hits = search("自然主义", db_path=db, limit=5)
```

此入口返回命中文段与来源，属于本地词法检索，不会自动调用大模型生成答案。
向量 embedding、混合检索和重排也使用 macOS 分支环境的 `translation-agent-kb`。
可将命中的 `content` 和来源元数据交给需要调用知识库的应用。

## 验收与独立维护

`verify` 检查已登记语料、资产及新文件是否与索引一致，不代表 OCR/译文已校对。
`--verified-only` 按索引保存的发布状态过滤；发布报告变化后也应重跑 `sync`。
工作区状态同时承认 `audit/release-report.json`（PDF/full profile 规范名）与
`audit/epub-release-report.json`（EPUB-native 门），规范名优先；两种报告都要求
`status=passed`，且报告之后任何 reader 语料、`toc.json`、复核决策、EPUB/DOCX/
带目录 PDF 产物被改动都会判定为 `stale`。

```bash
.venv/bin/python translation_agent/knowledge/global_knowledge_base.py evaluate \
  --cases tests/fixtures/global_kb_retrieval_cases.json
```

该题集绑定 20 个工作区及 35 道检索题，是语料快照验收，不是任意用户
目录都应通过的通用测试。增删书籍后需人工复核并更新题集，不能为过门而
降低阈值。日常先运行单元测试，再做自己语料的检索验收。

后续本机 OCR、RAG 与知识库改动从 `macos` 开发并提交到 `macos`。Windows/服务器
版本继续在其远端分支独立发展；双方不自动合并或回流。历史分支及 worktree
不自动删除，以保留未完成工作。
