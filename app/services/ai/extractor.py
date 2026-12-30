import asyncio
import os
import logging
from pypdf import PdfReader
from docx import Document
from docx.oxml.ns import qn

logger = logging.getLogger("extractor")

_FALLBACK_COPY = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def _docx_lines(root) -> list:
    """Every paragraph in reading order, including those in tables and text boxes."""
    lines = []
    for paragraph in root.iter(qn("w:p")):
        # Word stores a text box twice; the fallback copy would repeat it.
        if any(ancestor.tag == _FALLBACK_COPY for ancestor in paragraph.iterancestors()):
            continue
        parts = []
        for node in paragraph.iter(qn("w:t"), qn("w:tab"), qn("w:br")):
            owner = next(ancestor for ancestor in node.iterancestors() if ancestor.tag == qn("w:p"))
            if owner is paragraph:
                parts.append(node.text or "" if node.tag == qn("w:t") else ("\n" if node.tag == qn("w:br") else " "))
        text = "".join(parts).strip()
        if text:
            lines.append(text)
    return lines


def _docx_text(document) -> str:
    lines = []
    for section in document.sections:
        for part in (section.header, section.first_page_header):
            if not part.is_linked_to_previous:
                lines.extend(_docx_lines(part._element))
    lines.extend(_docx_lines(document.element.body))
    for section in document.sections:
        if not section.footer.is_linked_to_previous:
            lines.extend(_docx_lines(section.footer._element))
    return "\n".join(lines)


def extract_text_from_file(file_path: str) -> str:
    if not os.path.exists(file_path):
        return ""
    
    ext = os.path.splitext(file_path)[1].lower()
    try:
        if ext == ".pdf":
            reader = PdfReader(file_path)
            text_parts = []
            for page in reader.pages:
                extracted = page.extract_text()
                if extracted:
                    text_parts.append(extracted)
            return "\n".join(text_parts)
        elif ext in (".docx", ".doc"):
            return _docx_text(Document(file_path))
        else:
            file_size = os.path.getsize(file_path)
            if file_size < 100000:
                with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read()
            return ""
    except Exception as err:
        logger.error(f"File text extraction failed for {file_path}: {err}")
        return ""


async def extract_text(file_path: str) -> str:
    """Parsing a document is CPU and disk work, so it runs in a worker thread."""
    return (await asyncio.to_thread(extract_text_from_file, file_path)).strip()
