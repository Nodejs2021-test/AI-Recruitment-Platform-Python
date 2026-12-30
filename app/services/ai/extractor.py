import asyncio
import os
import logging
from pypdf import PdfReader
from docx import Document

logger = logging.getLogger("extractor")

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
            doc = Document(file_path)
            paragraphs = [p.text for p in doc.paragraphs if p.text]
            return "\n".join(paragraphs)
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
