from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

try:
    from lxml import etree as _ET
    _HAS_LXML = True
except ImportError:
    import xml.etree.ElementTree as _ET
    _HAS_LXML = False

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_W_P = f"{_W_NS}p"
_W_T = f"{_W_NS}t"
_W_TAB = f"{_W_NS}tab"
_W_BR = f"{_W_NS}br"
_W_PPR = f"{_W_NS}pPr"
_W_PSTYLE = f"{_W_NS}pStyle"
_W_VAL = f"{_W_NS}val"
_W_STYLE = f"{_W_NS}style"
_W_STYLE_ID = f"{_W_NS}styleId"
_W_NAME = f"{_W_NS}name"

def _read_style_map(zf: zipfile.ZipFile) -> dict[str, str]:
    if "word/styles.xml" not in zf.namelist(): return {}
    raw = zf.read("word/styles.xml")
    root = _ET.fromstring(raw)
    mapping: dict[str, str] = {}
    for st in root.iter(_W_STYLE):
        sid = st.attrib.get(_W_STYLE_ID)
        if not sid: continue
        name_el = st.find(_W_NAME)
        mapping[sid] = (name_el.attrib.get(_W_VAL) if name_el is not None else None) or sid
    return mapping

def inspect_docx_package(docx_path: Path | str) -> dict[str, Any]:
    path = Path(docx_path)
    paragraphs: list[str] = []
    headings: list[tuple[str, str]] = []
    with zipfile.ZipFile(path, "r") as zf:
        styles = _read_style_map(zf)
        doc_xml = zf.read("word/document.xml")
        root = _ET.fromstring(doc_xml)
        for p in root.iter(_W_P):
            parts: list[str] = []
            for el in p.iter():
                tag = el.tag
                if tag == _W_T and el.text: parts.append(el.text)
                elif tag == _W_TAB: parts.append("\t")
                elif tag == _W_BR: parts.append("\n")
            text = "".join(parts).strip()
            if not text: continue
            paragraphs.append(text)
            ppr = p.find(_W_PPR)
            if ppr is not None:
                pst = ppr.find(_W_PSTYLE)
                if pst is not None:
                    sid = pst.attrib.get(_W_VAL) or ""
                    sname = styles.get(sid, sid)
                    if sname.lower().startswith("heading"): headings.append((sname, text))
    return {"path": str(path), "paragraph_count": len(paragraphs), "char_count": sum(len(t) for t in paragraphs),
        "paragraphs": paragraphs, "headings": headings, "parser": "lxml" if _HAS_LXML else "etree",}
