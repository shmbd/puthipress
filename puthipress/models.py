"""Data models and configuration defaults for PuthiPress."""

from __future__ import annotations

import re
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

ConversionMode = Literal["auto", "text", "gemini", "tesseract"]
LanguageOption = Literal["auto", "bn", "en", "bn+en"]
TextAlign = Literal["justify", "left"]
ThinkingLevel = Literal["minimal", "low", "medium"]

DEFAULT_GEMINI_MODELS = [
    {
        "id": "gemini-3.5-flash-lite",
        "label": "Gemini 3.5 Flash-Lite",
        "note_en": "Fastest, lowest cost, built for document OCR (recommended)",
        "note_bn": "সবচেয়ে দ্রুত ও সাশ্রয়ী, ডকুমেন্ট OCR-এর জন্য সেরা (প্রস্তাবিত)",
    },
    {
        "id": "gemini-3.6-flash",
        "label": "Gemini 3.6 Flash",
        "note_en": "Balanced multimodal Flash (replaces 3.5 Flash)",
        "note_bn": "ভারসাম্যপূর্ণ মাল্টিমোডাল Flash (3.5 Flash-এর উত্তরসূরি)",
    },
    {
        "id": "gemini-3.8-flash",
        "label": "Gemini 3.8 Flash",
        "note_en": "Strongest Flash for complex footnotes, tables & old scans",
        "note_bn": "জটিল ফুটনোট, টেবিল ও পুরোনো স্ক্যানের জন্য সবচেয়ে শক্তিশালী Flash",
    },
    {
        "id": "gemini-3.1-flash-lite",
        "label": "Gemini 3.1 Flash-Lite",
        "note_en": "Lightweight high-throughput fallback",
        "note_bn": "হালকা ও দ্রুত বিকল্প মডেল",
    },
    {
        "id": "gemini-4-hydrogen",
        "label": "Gemini 4 Hydrogen",
        "note_en": "Gemini 4 fast frontier model",
        "note_bn": "Gemini 4 দ্রুত ফ্রন্টিয়ার মডেল",
    },
    {
        "id": "gemini-4-carbon",
        "label": "Gemini 4 Carbon",
        "note_en": "Gemini 4 flagship reasoning & multimodal accuracy",
        "note_bn": "Gemini 4 সর্বোচ্চ মানের ফ্ল্যাগশিপ মডেল",
    },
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
    gemini_model: str = Field(default="gemini-3.5-flash-lite", max_length=120)
    thinking_level: ThinkingLevel = "minimal"
    batch_size: int = Field(default=3, ge=1, le=5)
    concurrency: int = Field(default=3, ge=1, le=6)
    render_dpi: int = Field(default=200, ge=110, le=300)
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
    output_dir: str = Field(default="", max_length=500)
    auto_cleanup_source: bool = False

    def sanitized_dict(self) -> Dict:
        """Return a dict safe to persist to disk (never storing the user's API key)."""
        data = self.model_dump()
        data["gemini_api_key"] = ""
        return data


class GeminiModelsRequest(BaseModel):
    api_key: str = Field(min_length=5, max_length=256)


class StorageLocationRequest(BaseModel):
    data_dir: Optional[str] = Field(default=None, max_length=500)
    output_dir: Optional[str] = Field(default=None, max_length=500)
    migrate_existing: bool = True


class StorageCleanupRequest(BaseModel):
    scope: Literal["cache", "completed_sources"] = "cache"


class BrowseRequest(BaseModel):
    initial_dir: Optional[str] = Field(default=None, max_length=500)
    title: str = Field(default="Select Folder", max_length=120)


class SaveAsRequest(BaseModel):
    target_path: Optional[str] = Field(default=None, max_length=600)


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
