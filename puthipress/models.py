"""Data models and configuration defaults for PuthiPress."""

from __future__ import annotations

import re
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

ConversionMode = Literal["auto", "text", "gemini", "tesseract"]
LanguageOption = Literal["auto", "bn", "en", "bn+en"]
TextAlign = Literal["justify", "left"]
ThinkingLevel = Literal["minimal", "low", "medium"]
MediaResolution = Literal["low", "medium", "high"]

DEFAULT_GEMINI_MODELS = [
    {
        "id": "gemini-3.5-flash-lite",
        "label": "Gemini 3.5 Flash-Lite (Free Tier · Fastest)",
        "note_en": "Fastest & lowest token burn ($0.30/$2.50 paid, Free tier available; supports minimal thinking)",
        "note_bn": "সবচেয়ে দ্রুত ও টোকেন-সাশ্রয়ী (Free tier আছে · minimal থিংকিং সাপোর্ট করে)",
    },
    {
        "id": "gemini-4-hydrogen",
        "label": "Gemini 4 Hydrogen (Free Tier · Best Bangla OCR)",
        "note_en": "Best Bangla scan accuracy (Free tier available; uses Low thinking for fastest OCR)",
        "note_bn": "পুরোনো বাংলা স্ক্যান, যুক্তাক্ষর ও ফুটনোটে সেরা (Free tier আছে · স্বয়ংক্রিয়ভাবে Low থিংকিং চলে)",
    },
    {
        "id": "gemini-4-neon",
        "label": "Gemini 4 Neon (Paid · Frontier OCR)",
        "note_en": "Frontier accuracy for hard historical scans ($3/$15 per 1M tokens, Paid tier only)",
        "note_bn": "অত্যন্ত জটিল ও পুরোনো স্ক্যানের জন্য ফ্রন্টিয়ার মান (শুধু Paid tier)",
    },
    {
        "id": "gemini-3.8-flash",
        "label": "Gemini 3.8 Flash",
        "note_en": "Strong Flash multimodal model for complex tables & footnotes",
        "note_bn": "জটিল টেবিল ও ফুটনোটের জন্য শক্তিশালী Flash মডেল",
    },
    {
        "id": "gemini-3.6-flash",
        "label": "Gemini 3.6 Flash",
        "note_en": "Balanced multimodal Flash fallback",
        "note_bn": "ভারসাম্যপূর্ণ মাল্টিমোডাল Flash বিকল্প",
    },
    {
        "id": "gemini-4-carbon",
        "label": "Gemini 4 Carbon (Paid · Deepest)",
        "note_en": "Slowest/heaviest reasoning model ($4/$20, Paid tier only — overkill for routine OCR)",
        "note_bn": "সর্বোচ্চ রিজনিং মডেল (শুধু Paid tier — সাধারণ OCR-এ ধীর ও ব্যয়বহুল)",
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
    media_resolution: MediaResolution = "medium"
    batch_size: int = Field(default=5, ge=1, le=10)
    max_rpm: int = Field(default=0, ge=0, le=60)
    fallback_model: str = Field(default="gemini-3.5-flash-lite", max_length=120)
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
