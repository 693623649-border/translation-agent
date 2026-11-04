# 归档脚本

这里的文件仅供追溯历史运行方式，不是当前影印书编译框架的入口，也不保证适用于新的检查点格式。

- `karatani/` 下的三个脚本硬编码了《柄谷行人文学论集》的路径、章节标题和文本清洗规则。对应输出已经不在仓库中，请勿把它们当作通用排版或修复工具。
- `states_of_injury/` 下的两个脚本（`translate_epub.py`、`build_docx.py`）硬编码了《States of Injury》的绝对路径、章节顺序、标题译名与 calibre CSS 类，并直接读取 `DEEPSEEK_API_KEY`、绕过 profile/凭证体系。其 EPUB 解析、翻译、DOCX 排版功能已由 `ingestion/epub_semantic_import.py` + `translation/semantic_translation_runner.py` + `ingestion.book_pipeline.build_docx` 的通用流程取代，请勿当作通用 EPUB 翻译入口。最终产物保留在 `book/States of Injury 中文版.docx`，术语表见 `work/states_of_injury_glossary.json`（可喂给正规流程的 `--glossary`）。
- `legacy/monitor.py` 面向旧版 `ingestion/pdf_text_agent.py` 的 Windows 运行流程，依赖 Windows 进程探测命令和旧 `_checkpoints` 目录。在 Linux 和当前 `pages/page_XXXX.json` 流程中不能可靠判断任务是否存活。

当前阶段式入口是 `ingestion/book_pipeline.py`。新格式检查点的人工辅助任务使用 `tools/books/patch_translations.py` 和 `ingestion/extract_textbook_layer.py`。

## 单书归档（books/）

- `books/` 下的 12 个脚本是已完成书籍的逐书源级修复（尾注转换、目录映射、书眉清理、知识库旁路导出等），硬编码工作区路径与该书专属规则，仅为历史交付保留可追溯实现；新书一律走 `tools/kb_ingest_plugin/kb_ingest.py` 正式入库与 `pipeline_graph/` 通用目录路径。视差之见相关的 4 个脚本（`endnote_transform_parallax_view` / `toc_parallax_view` / `fix_parallax_angle_tokens` / `build_parallax_view_kb`）为同书修复组。
