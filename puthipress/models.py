"""Data models and configuration defaults for PuthiPress."""

from __future__ import annotations

import re
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

ConversionMode = Literal["auto", "text", "gemini", "tesseract"]
LanguageOption = Literal["auto", "bn", "en", "bn+en"]
TextAlign = Literal["justify", "left"]

DEFAULT_GEMINI_MODELS = [
    {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash", "note_en": "Fast, high accuracy (recommended)", "note_bn": "দ্রুত ও নির্ভুল (প্রস্তাবিত)"},
    {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro", "note_en": "Best for complex academic layouts & old scans", "note_bn": "জটিল একাডেমিক ও পুরোনো স্ক্যানের জন্য সেরা"},
    {"id": "gemini-2.0-flash", "label": "Gemini 2.0 Flash", "note_en": "Lightweight & economical", "note_bn": "হালকা ও সাশ্রয়ী"},
]


class ConvertOptions(BaseModel):
    title: str = Field(default="Untitled Book", max_length=300)
    author: str = Field(default="", max_length=250)
    publisher: str = Field(default="", max_length=250)
    date: str = Field(default="", max_length=40)
    isbn: str = Field(default="", max_length=40)
    description: str = Field(default="", max_length=2000)
    language: LanguageOption = "auto"

    mode: ConversionMode = "auto"
    gemini_api_key: str = Field(default="", max_length=256)
    gemini_model: str = Field(default="gemini-2.5-flash", max_length=100)
    concurrency: int = Field(default=3, ge=1, le=6)
    render_dpi: int = Field(default=180, ge=110, le=300)
    verbatim: bool = True
    crosscheck_tesseract: bool = False

    page_range: str = Field(default="", max_length=120)
    include_cover: bool = True
    auto_crop_cover: bool = True
    include_title_page: bool = True
    include_inline_toc: bool = True
    embed_fonts: bool = True
    strip_headers_footers: bool = True
    auto_chapters: bool = True
    extract_figures: bool = True
    link_footnotes: bool = True
    include_page_anchors: bool = True
    link_index_pages: bool = True
    line_height: float = Field(default=1.7, ge=1.35, le=2.1)
    text_align: TextAlign = "justify"

    def sanitized_dict(self) -> Dict:
        """Return a dict safe to persist to disk (never storing the user's API key)."""
        data = self.model_dump()
        data["gemini_api_key"] = ""
        return data


class PageUpdateRequest(BaseModel):
    markdown: str


class RebuildRequest(BaseModel):
    options: Optional[ConvertOptions] = None


def parse_page_range(spec: str, total_pages: int) -> List[int]:
    """Parse 1-based inclusive range specs like '1-10, 15, 20-25' into sorted unique page ints.
    Empty spec returns all pages [1..total_pages]."""
    cleaned = (spec or "").strip()
    if not cleaned:
        return list(range(1, total_pages + 1))

    # Convert Bengali digits if user enters e.g. '১-২০'
    cleaned = cleaned.translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789"))
    pages = set()
    for part in cleaned.split(","):
        token = part.strip()
        if not token:
            continue
        m = re.fullmatch(r"(\d+)\s*[-–—:]\s*(\d+)", token)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if start > end:
                start, end = end, start
            start = max(1, start)
            end = min(total_pages, end)
            if start <= end:
                pages.update(range(start, end + 1))
        elif token.isdigit():
            p = int(token)
            if 1 <= p <= total_pages:
                pages.add(p)
        else:
            raise ValueError(f"Invalid page range token: '{token}'")

    if not pages:
        raise ValueError(f"No valid pages in range '{spec}' (PDF has {total_pages} pages).")
    return sorted(pages)
