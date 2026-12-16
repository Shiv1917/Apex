"""Turns a message into what the model reads: text where there is a text layer, images otherwise."""

from __future__ import annotations

import base64
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pdfplumber
import pypdfium2
from PIL import Image

from apex.models import InboundMessage

MAX_PAGES = 20
MAX_IMAGE_BYTES = 3_500_000
IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif", "image/tiff")


@dataclass
class Documents:
    source: Literal["pdf_text", "vision", "email_body"]
    texts: list[tuple[str, str]] = field(default_factory=list)  # (file name, text)
    images: list[tuple[str, str, str]] = field(default_factory=list)  # (name, media type, base64)
    problems: list[str] = field(default_factory=list)


def usable_text(text: str) -> bool:
    """False for an empty or garbled text layer, e.g. `(cid:12)` runs from broken fonts."""
    dense = re.sub(r"\s", "", text)
    if len(dense) < 40 or "(cid:" in text and text.count("(cid:") > 5:
        return False
    return sum(c.isalnum() for c in dense) / len(dense) > 0.5


def _image(name: str, picture: Image.Image) -> tuple[str, str, str]:
    picture = picture.convert("RGB")
    picture.thumbnail((2000, 2000))
    for quality in (90, 70, 50):
        out = io.BytesIO()
        picture.save(out, "JPEG", quality=quality)
        if out.tell() <= MAX_IMAGE_BYTES:
            break
    return name, "image/jpeg", base64.standard_b64encode(out.getvalue()).decode()


def read_documents(message: InboundMessage) -> Documents:
    docs = Documents("email_body")
    for item in message.attachments:
        try:
            data = Path(item.path).read_bytes()
            if item.content_type == "application/pdf" or item.filename.lower().endswith(".pdf"):
                with pdfplumber.open(io.BytesIO(data)) as pdf:
                    if len(pdf.pages) > MAX_PAGES:
                        docs.problems.append(f"{item.filename}: more than {MAX_PAGES} pages")
                        continue
                    text = "\n".join(page.extract_text() or "" for page in pdf.pages)
                if usable_text(text):
                    docs.texts.append((item.filename, text))
                else:
                    pdf = pypdfium2.PdfDocument(data)
                    for i, page in enumerate(pdf, 1):
                        picture = page.render(scale=150 / 72).to_pil()
                        docs.images.append(_image(f"{item.filename} page {i}", picture))
                    pdf.close()
            elif item.content_type in IMAGE_TYPES:
                docs.images.append(_image(item.filename, Image.open(io.BytesIO(data))))
            else:
                docs.problems.append(f"{item.filename}: unsupported type {item.content_type}")
        except Exception as exc:  # a corrupt attachment must not crash the run
            docs.problems.append(f"{item.filename}: unreadable ({type(exc).__name__})")
    if docs.images:
        docs.source = "vision"
    elif docs.texts:
        docs.source = "pdf_text"
    return docs
