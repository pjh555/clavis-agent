"""Local document formats shared by attachment, preview and office operations."""
from __future__ import annotations

import html
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

PYPDF_VENDOR_DIR = Path(os.environ.get(
    "CLAVIS_AGENT_PYPDF", str(Path.home() / ".local/share/clavis-agent/vendor/pypdf")))
REPORTLAB_VENDOR_DIR = Path(os.environ.get(
    "CLAVIS_AGENT_REPORTLAB", str(Path.home() / ".local/share/clavis-agent/vendor/reportlab")))
DOCUMENT_SUFFIXES = {".pdf", ".docx", ".pptx", ".xlsx", ".xls"}
CLOUD_DOCUMENT_SUFFIXES = DOCUMENT_SUFFIXES | {".doc", ".ppt"}
PANDOC_ROOT = Path(os.environ.get(
    "CLAVIS_PANDOC_ROOT", str(Path.home() / ".local/clavis-voice/pandoc")))
PANDOC_BIN = Path(os.environ.get(
    "CLAVIS_PANDOC_BIN", str(PANDOC_ROOT / "usr/bin/pandoc")))
_PANDOC_ARCH = platform.machine() or "aarch64"
PANDOC_LIB_DIRS = [str(PANDOC_ROOT / "usr/lib" / f"{_PANDOC_ARCH}-linux-gnu"),
                   str(PANDOC_ROOT / "lib" / f"{_PANDOC_ARCH}-linux-gnu")]
PDF_FONT_CANDIDATES = [
    ("/usr/share/fonts/truetype/winfonts/NotoSansSC-VF.ttf", "NotoSC"),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "NotoCJK"),
]


def document_output_path(raw: str, fmt: str) -> Path:
    name = str(raw or "").strip()
    if not name:
        name = "clavis-" + time.strftime("%Y%m%d-%H%M%S") + "." + fmt
    path = Path(name).expanduser()
    if not path.is_absolute():
        path = Path.home() / "Documents" / path
    if path.suffix.lower() != "." + fmt:
        path = path.with_suffix("." + fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def pandoc_document(fmt: str, out_path: Path, title: str, content: str, timeout: int) -> str | None:
    pandoc = PANDOC_BIN if PANDOC_BIN.exists() else Path(shutil.which("pandoc") or "")
    if not pandoc.is_file():
        return "pandoc 未安装，无法生成 Word/PPT 文档"
    text = content
    if title and not re.match(r"^#\s", text.lstrip()):
        text = f"# {title}\n\n{text}"
    if fmt == "pptx" and not re.search(r"^#\s", text, re.M):
        text = "# 演示文稿\n\n" + text
    try:
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            filter(None, [*PANDOC_LIB_DIRS, env.get("LD_LIBRARY_PATH")]))
        args = [str(pandoc), "-f", "markdown", "-t", "html5" if fmt == "html" else fmt]
        if fmt == "html":
            args.append("--standalone")
            if title:
                args.extend(["--metadata", "title=" + title])
        args.extend(["-o", str(out_path)])
        completed = subprocess.run(args, input=text, capture_output=True, text=True,
                                   encoding="utf-8", timeout=timeout, env=env)
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or f"退出码 {completed.returncode}")[:500]
            return f"pandoc 转换失败：{detail}"
    except subprocess.TimeoutExpired:
        return f"pandoc 转换超时（{timeout} 秒）"
    except Exception as error:
        return str(error)
    return None


def render_pdf(out_path: Path, title: str, content: str) -> str | None:
    try:
        if str(REPORTLAB_VENDOR_DIR) not in sys.path:
            sys.path.insert(0, str(REPORTLAB_VENDOR_DIR))
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer
    except Exception as error:
        return f"PDF 渲染库不可用：{error}"
    font_name = "Helvetica"
    for font_path, name in PDF_FONT_CANDIDATES:
        try:
            if font_path.endswith(".ttc"):
                pdfmetrics.registerFont(TTFont(name, font_path, subfontIndex=0))
            else:
                pdfmetrics.registerFont(TTFont(name, font_path))
            font_name = name
            break
        except Exception:
            continue

    def inline(text: str) -> str:
        text = html.escape(text, quote=False)
        text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
        text = re.sub(r"(?<!\*)\*([^*\s][^*]*)\*(?!\*)", r"<i>\1</i>", text)
        return text

    body = ParagraphStyle("body", fontName=font_name, fontSize=11.5, leading=18, spaceAfter=6)
    headings = [ParagraphStyle(f"h{level}", parent=body, fontSize=size, leading=size + 7,
                               spaceBefore=10, spaceAfter=6)
                for level, size in ((1, 20), (2, 16), (3, 13.5), (4, 12))]
    quote_style = ParagraphStyle("quote", parent=body, leftIndent=14,
                                 textColor=colors.HexColor("#555555"))
    bullet_style = ParagraphStyle("bullet", parent=body, leftIndent=16, bulletIndent=4,
                                  bulletFontName=font_name)

    text = content
    if title and not re.match(r"^#\s", text.lstrip()):
        text = f"# {title}\n\n{text}"
    lines = text.replace("\r\n", "\n").split("\n")
    flowables: list = []
    paragraph: list[str] = []
    number = 0

    def flush():
        nonlocal paragraph, number
        if paragraph:
            flowables.append(Paragraph(inline(" ".join(paragraph)), body))
            paragraph = []
        number = 0

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        match = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if match:
            flush()
            flowables.append(Paragraph(inline(match.group(2)), headings[len(match.group(1)) - 1]))
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            flush()
            flowables.append(Spacer(1, 4))
            flowables.append(HRFlowable(width="100%", thickness=0.7,
                                        color=colors.HexColor("#999999")))
            flowables.append(Spacer(1, 6))
            continue
        match = re.match(r"^[-*+]\s+(.*)$", stripped)
        if match:
            flush()
            flowables.append(Paragraph(inline(match.group(1)), bullet_style, bulletText="•"))
            continue
        match = re.match(r"^(\d+)[.)]\s+(.*)$", stripped)
        if match:
            flush()
            try:
                number = int(match.group(1))
            except ValueError:
                number += 1
            flowables.append(Paragraph(inline(match.group(2)), bullet_style,
                                       bulletText=f"{number}."))
            continue
        match = re.match(r"^>\s?(.*)$", stripped)
        if match:
            flush()
            flowables.append(Paragraph(inline(match.group(1)), quote_style))
            continue
        paragraph.append(stripped)
    flush()

    try:
        document = SimpleDocTemplate(str(out_path), pagesize=A4,
                                     leftMargin=20 * mm, rightMargin=20 * mm,
                                     topMargin=18 * mm, bottomMargin=18 * mm,
                                     title=title or out_path.stem, author="Clavis Agent")
        document.build(flowables)
    except Exception as error:
        return f"PDF 生成失败：{error}"
    return None


def _xml_text_nodes(data: bytes, limit: int) -> str:
    text = data.decode("utf-8", "replace")
    chunks = re.split(r"</w:p>|</a:p>|<w:br[^>]*/>", text)
    lines = []
    total = 0
    for chunk in chunks:
        pieces = re.findall(r"<(?:w:t|a:t)[^>]*>([^<]*)</(?:w:t|a:t)>", chunk)
        if not pieces:
            continue
        line = html.unescape("".join(pieces)).strip()
        if line:
            lines.append(line)
            total += len(line)
            if total >= limit:
                break
    if lines:
        return "\n".join(lines)[:limit]
    stripped = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t\x0c]+", " ", stripped)[:limit]


def _extract_pdf(path: Path, limit: int) -> str | None:
    if str(PYPDF_VENDOR_DIR) not in sys.path:
        sys.path.insert(0, str(PYPDF_VENDOR_DIR))
    try:
        import pypdf
        reader = pypdf.PdfReader(str(path))
        pages = []
        total = 0
        for page in reader.pages:
            text = (page.extract_text() or "").strip()
            if text:
                pages.append(text)
                total += len(text)
            if total >= limit:
                break
        return "\n\n".join(pages)[:limit] if pages else None
    except Exception:
        return None


def _extract_xls(path: Path, limit: int) -> str | None:
    """Legacy .xls workbook extraction (xlrd is bundled in the local venv)."""
    try:
        import xlrd
        book = xlrd.open_workbook(str(path), on_demand=True)
        parts = []
        for sheet in book.sheets():
            rows = []
            for row_index in range(sheet.nrows):
                values = []
                for cell in sheet.row(row_index):
                    value = cell.value
                    if isinstance(value, float) and value.is_integer():
                        value = int(value)
                    text = str(value).strip()
                    if text:
                        values.append(text)
                if values:
                    rows.append("\t".join(values))
            if rows:
                parts.append(f"[Sheet: {sheet.name}]\n" + "\n".join(rows))
            if sum(len(part) for part in parts) >= limit:
                break
        return "\n\n".join(parts)[:limit] or None
    except Exception:
        return None


def extract_document_text(path: Path, limit: int) -> str | None:
    suffix = path.suffix.lower()
    if limit <= 0 or suffix not in DOCUMENT_SUFFIXES:
        return None
    if suffix == ".xls":
        return _extract_xls(path, limit)
    try:
        if suffix == ".pdf":
            return _extract_pdf(path, limit)
        with zipfile.ZipFile(path) as archive:
            if suffix == ".docx":
                return _xml_text_nodes(archive.read("word/document.xml"), limit) or None
            if suffix == ".pptx":
                slides = sorted(
                    (name for name in archive.namelist()
                     if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
                    key=lambda name: int(Path(name).stem[5:]))
                parts = []
                for index, slide in enumerate(slides, 1):
                    text = _xml_text_nodes(archive.read(slide), limit // max(1, len(slides)))
                    if text.strip():
                        parts.append(f"[Slide {index}] {text.strip()}")
                return "\n".join(parts)[:limit] if parts else None
            if suffix == ".xlsx":
                return _xml_text_nodes(archive.read("xl/sharedStrings.xml"), limit) or None
    except Exception:
        return None
    return None
