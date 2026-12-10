"""General-purpose EPUB 3.0/3.2 (+ EPUB 2 NCX) assembler for Bangla & English books.
Supports bundled Noto Serif + Noto Serif Bengali font embedding, dark/sepia-safe CSS,
automatic chapter detection, cross-page paragraph/italic/hyphen/footnote joining,
EPUB 3 popup footnotes, captioned dark-mode-safe figures, Markdown tables, poems,
dedications, invisible printed pagebreak anchors, clickable index links, XML verification,
and optional external EPUBCheck validation."""

from __future__ import annotations

import datetime
import html
import re
import shutil
import subprocess
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image

from .models import ConvertOptions

PACKAGE_DIR = Path(__file__).resolve().parent
FONTS_DIR = PACKAGE_DIR / "fonts"

FONT_FILES = [
    ("NotoSerif-Regular.ttf", "Noto Serif", 400, "normal"),
    ("NotoSerif-Italic.ttf", "Noto Serif", 400, "italic"),
    ("NotoSerif-Bold.ttf", "Noto Serif", 700, "normal"),
    ("NotoSerif-BoldItalic.ttf", "Noto Serif", 700, "italic"),
    ("NotoSerifBengali-Regular.ttf", "Noto Serif Bengali", 400, "normal"),
    ("NotoSerifBengali-Bold.ttf", "Noto Serif Bengali", 700, "normal"),
]

BN_TO_ASCII = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
PB_RE = re.compile(r"\x00PB:([^:]+):([^\x00]+)\x00")
HEAD_RE = re.compile(r"^<!--\s*PDF_PAGE:\s*(\d+)\s*\|\s*BOOK_PAGE:\s*(.+?)\s*-->$")
FN_DEF_RE = re.compile(r"^\[\^([^\]]+)\]:\s*(.*)$")
LIST_ITEM_RE = re.compile(r"^((?:[\u09E6-\u09EF0-9]+|[ক-হa-zA-Z])[।.)]|\((?:[\u09E6-\u09EF0-9]+|[ক-হa-zA-Z])\))\s+(.+)$")
BULLET_ITEM_RE = re.compile(r"^[-•–]\s+(.+)$")
IMG_FILE_RE = re.compile(r"^\[\[IMAGE_FILE:\s*([^|\]]+?)\s*\|\s*(.*?)\s*\]\]$")
BENGALI_RE = re.compile(r"[\u0980-\u09FF]")

CHAPTER_ORDINAL_RE = re.compile(
    r"^(?:(?:প্রথম|দ্বিতীয়|দ্বিতীয়|তৃতীয়|তৃতীয়|চতুর্থ|পঞ্চম|ষষ্ঠ|সপ্তম|অষ্টম|নবম|দশম|একাদশ|দ্বাদশ)\s+অধ্যা[য়য়]|"
    r"অধ্যা[য়য়]\s*[\u09E6-\u09EF0-9]+[:.\-–—]?|"
    r"পর্ব\s*[\u09E6-\u09EF0-9]+|"
    r"(?:chapter|part|section|book)\s+(?:[0-9]+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)[:.\-–—]?)$",
    re.I,
)


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def strip_inline_md(s: str) -> str:
    s = PB_RE.sub("", s)
    s = re.sub(r"\[\^[^\]]+\]", "", s)
    s = s.replace(r"\*", "*")
    s = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _detect_special_kind(heading_plain: str) -> Tuple[str, str, str]:
    """Return (kind, epub_type, aria_role) for a chapter heading."""
    h = heading_plain.strip().lower()
    if any(k in h for k in ("উৎসর্গ", "dedication")):
        return "dedication", "dedication", "doc-dedication"
    if any(k in h for k in ("সূচিপত্র", "table of contents", "contents")) and len(h) <= 28:
        return "printed_toc", "toc", "doc-toc"
    if any(k in h for k in ("লেখকের কথা", "ভূমিকা", "প্রাককথন", "মুখবন্ধ", "preface", "foreword", "acknowledgement", "acknowledgment")):
        return "preface", "preface", "doc-preface"
    if any(k in h for k in ("অবতরণিকা", "উপক্রমণিকা", "introduction", "prologue")):
        return "chapter", "introduction", "doc-introduction"
    if any(k in h for k in ("গ্রন্থপঞ্জী", "গ্রন্থপঞ্জি", "সহায়ক গ্রন্থ", "তথ্যপঞ্জি", "bibliography", "references", "works cited")):
        return "bibliography", "bibliography", "doc-bibliography"
    if re.fullmatch(r"(নির্ঘণ্ট|নির্ঘন্ট|শব্দসূচি|নামসূচি|বিষয়সূচি|index)", h):
        return "index", "index", "doc-index"
    if any(k in h for k in ("উপসংহার", "conclusion", "epilogue", "afterword")):
        return "chapter", "conclusion", "doc-conclusion"
    if any(k in h for k in ("পরিশিষ্ট", "appendix")):
        return "chapter", "appendix", "doc-appendix"
    return "chapter", "chapter", "doc-chapter"


def build_stylesheet(options: ConvertOptions) -> str:
    font_faces = []
    if options.embed_fonts:
        for fname, family, weight, style in FONT_FILES:
            if (FONTS_DIR / fname).is_file():
                font_faces.append(
                    f'@font-face {{\n'
                    f'  font-family: "{family}";\n'
                    f'  src: url("../fonts/{fname}") format("truetype");\n'
                    f'  font-weight: {weight};\n'
                    f'  font-style: {style};\n'
                    f'}}'
                )
    ff_block = "\n\n".join(font_faces)
    font_stack = '"Noto Serif", "Noto Serif Bengali", Georgia, serif' if options.embed_fonts else 'Georgia, "Noto Serif Bengali", serif'
    lh = f"{options.line_height:.2f}"
    align = "left" if options.text_align == "left" else "justify"

    return f"""@charset "UTF-8";

{ff_block}

html {{
  font-size: 100%;
}}

body {{
  font-family: {font_stack};
  font-size: 1em;
  line-height: {lh};
  margin: 0;
  padding: 0 0.45em;
  text-rendering: optimizeLegibility;
  -webkit-font-smoothing: antialiased;
  overflow-wrap: break-word;
  word-wrap: break-word;
  hyphens: none;
  -webkit-hyphens: none;
}}

p {{
  margin: 0 0 0.48em 0;
  text-align: {align};
  text-indent: 1.5em;
  orphans: 2;
  widows: 2;
}}

p.no-indent,
h1 + p,
h2 + p,
h3 + p,
header + p,
blockquote + p,
div.poem + p,
figure + p,
hr + p,
table + p {{
  text-indent: 0;
}}

body.cover-body {{
  margin: 0;
  padding: 0;
  text-align: center;
}}

div.cover-wrap {{
  margin: 0;
  padding: 0;
  text-align: center;
  height: 100vh;
}}

div.cover-wrap svg,
div.cover-wrap img {{
  max-width: 100%;
  max-height: 100%;
  width: auto;
  height: auto;
  display: block;
  margin: 0 auto;
}}

section.titlepage {{
  text-align: center;
  padding: 18% 1em 8% 1em;
}}

.book-title {{
  font-size: 2.05em;
  font-weight: 700;
  line-height: 1.35;
  margin: 0 0 0.45em 0;
  text-align: center;
  text-indent: 0;
}}

.title-rule {{
  width: 4.5em;
  border: 0;
  border-top: 1.5px solid currentColor;
  opacity: 0.4;
  margin: 1.2em auto;
}}

.book-author {{
  font-size: 1.3em;
  font-weight: 400;
  margin: 0.4em 0 0 0;
  text-align: center;
  text-indent: 0;
}}

.book-publisher-block {{
  margin-top: 34%;
  text-align: center;
}}

.book-publisher {{
  font-size: 1.08em;
  font-weight: 700;
  margin: 0;
  text-align: center;
  text-indent: 0;
}}

.book-edition {{
  font-size: 0.9em;
  opacity: 0.78;
  margin: 0.25em 0 0 0;
  text-align: center;
  text-indent: 0;
}}

section.dedication {{
  padding: 16% 0.8em 10% 1.8em;
  text-align: right;
}}

section.dedication h1 {{
  font-size: 1.32em;
  font-weight: 700;
  text-align: right;
  margin: 0 0 1.6em 0;
  break-after: avoid;
  page-break-after: avoid;
}}

div.dedication-block p {{
  text-align: right;
  text-indent: 0;
  margin: 0 0 0.28em 0;
  line-height: 1.75;
}}

header.chapter-header {{
  text-align: center;
  margin: 2em 0 1.9em 0;
  padding-bottom: 0.95em;
  border-bottom: 1px solid rgba(128, 128, 128, 0.35);
  break-after: avoid;
  page-break-after: avoid;
}}

p.chapter-num {{
  font-size: 0.98em;
  font-weight: 700;
  letter-spacing: 0.04em;
  opacity: 0.76;
  text-align: center;
  text-indent: 0;
  margin: 0 0 0.4em 0;
  break-after: avoid;
  page-break-after: avoid;
}}

h1.chapter-title {{
  font-size: 1.52em;
  font-weight: 700;
  line-height: 1.4;
  text-align: center;
  text-indent: 0;
  margin: 0;
  break-after: avoid;
  page-break-after: avoid;
}}

h2.section-num {{
  font-size: 1.12em;
  font-weight: 700;
  text-align: left;
  text-indent: 0;
  margin: 1.7em 0 0.6em 0;
  break-after: avoid;
  page-break-after: avoid;
}}

h2.section-heading {{
  font-size: 1.2em;
  font-weight: 700;
  line-height: 1.42;
  text-align: left;
  text-indent: 0;
  margin: 1.6em 0 0.6em 0;
  break-after: avoid;
  page-break-after: avoid;
}}

h3.subsection-heading {{
  font-size: 1.06em;
  font-weight: 700;
  line-height: 1.42;
  text-align: left;
  text-indent: 0;
  margin: 1.3em 0 0.45em 0;
  break-after: avoid;
  page-break-after: avoid;
}}

p.list-item {{
  text-indent: -1.35em;
  padding-left: 1.85em;
  margin: 0.36em 0 0.52em 0;
  text-align: {align};
}}

span.list-marker {{
  font-weight: 700;
}}

p.bullet-item {{
  text-indent: -1.1em;
  padding-left: 1.7em;
  margin: 0.34em 0 0.48em 0;
  text-align: {align};
}}

span.bullet-marker {{
  margin-right: 0.35em;
}}

blockquote {{
  margin: 1.05em 1.1em 1.05em 1.5em;
  padding: 0.2em 0 0.2em 0.9em;
  border-left: 2.5px solid rgba(128, 128, 128, 0.45);
  font-size: 0.95em;
}}

blockquote p {{
  text-indent: 0;
  margin: 0 0 0.42em 0;
}}

blockquote p:last-child {{
  margin-bottom: 0;
}}

div.poem {{
  margin: 1.05em 1.1em 1.05em 1.9em;
  padding: 0.2em 0 0.2em 0.9em;
  border-left: 2px solid rgba(128, 128, 128, 0.35);
  font-size: 0.95em;
}}

div.poem p.verse-line {{
  text-align: left;
  text-indent: 0;
  margin: 0;
}}

div.poem p.verse-gap {{
  height: 0.65em;
  margin: 0;
}}

figure.book-figure {{
  margin: 1.35em auto;
  padding: 0;
  text-align: center;
  break-inside: avoid;
  page-break-inside: avoid;
}}

figure.book-figure img {{
  display: block;
  margin: 0 auto;
  max-width: 96%;
  height: auto;
  background-color: #ffffff;
  padding: 0.38em;
  border: 1px solid rgba(128, 128, 128, 0.28);
  box-sizing: border-box;
}}

figure.book-figure figcaption {{
  font-size: 0.87em;
  line-height: 1.48;
  margin-top: 0.5em;
  text-align: center;
  opacity: 0.86;
}}

table.data-table {{
  width: 100%;
  border-collapse: collapse;
  margin: 1em 0;
  font-size: 0.85em;
  line-height: 1.46;
  break-inside: avoid;
  page-break-inside: avoid;
}}

table.data-table th,
table.data-table td {{
  border: 1px solid rgba(128, 128, 128, 0.42);
  padding: 0.38em 0.5em;
  vertical-align: top;
  text-align: left;
}}

table.data-table th {{
  font-weight: 700;
  background-color: rgba(128, 128, 128, 0.12);
}}

table.data-table td.num,
table.data-table th.num {{
  text-align: center;
}}

table.kv-table {{
  width: 94%;
  margin: 0.9em auto 1.1em auto;
  border-collapse: collapse;
  font-size: 0.93em;
  line-height: 1.56;
}}

table.kv-table td {{
  vertical-align: top;
  padding: 0.3em 0.35em;
  border: none;
  text-align: left;
}}

table.toc-table {{
  width: 100%;
  border-collapse: collapse;
  margin: 0.8em 0;
}}

table.toc-table td {{
  padding: 0.55em 0.3em;
  vertical-align: baseline;
  border-bottom: 1px dotted rgba(128, 128, 128, 0.35);
}}

table.toc-table td.toc-title a {{
  text-decoration: none;
  color: inherit;
}}

a.noteref {{
  font-size: 0.72em;
  font-weight: 400;
  vertical-align: super;
  line-height: 0;
  text-decoration: none;
  padding: 0 0.14em;
}}

section.footnotes {{
  margin-top: 2.5em;
  padding-top: 0.95em;
  border-top: 1.5px solid rgba(128, 128, 128, 0.38);
  font-size: 0.84em;
  line-height: 1.58;
}}

h2.footnotes-heading {{
  font-size: 1.04em;
  font-weight: 700;
  margin: 0 0 0.75em 0;
  text-align: left;
  text-indent: 0;
  opacity: 0.85;
  break-after: avoid;
  page-break-after: avoid;
}}

aside.footnote-item {{
  margin: 0 0 0.52em 0;
}}

aside.footnote-item p {{
  text-align: left;
  text-indent: 0;
  margin: 0;
  overflow-wrap: anywhere;
  word-break: break-word;
}}

a.fn-backlink {{
  font-weight: 700;
  text-decoration: none;
  margin-right: 0.3em;
}}

a.fn-return {{
  text-decoration: none;
  font-size: 0.88em;
  margin-left: 0.3em;
  opacity: 0.72;
}}

section.bibliography p.bib-entry {{
  text-align: left;
  text-indent: -1.65em;
  padding-left: 1.85em;
  margin: 0 0 0.52em 0;
  font-size: 0.92em;
  line-height: 1.6;
}}

section.book-index h2.index-letter {{
  font-size: 1.18em;
  font-weight: 700;
  text-align: center;
  margin: 1.4em 0 0.5em 0;
  padding-bottom: 0.18em;
  border-bottom: 1px solid rgba(128, 128, 128, 0.3);
  break-after: avoid;
  page-break-after: avoid;
}}

section.book-index p.index-entry {{
  text-align: left;
  text-indent: -1.15em;
  padding-left: 1.15em;
  margin: 0 0 0.3em 0;
  font-size: 0.91em;
  line-height: 1.56;
}}

section.book-index a.idx-link {{
  text-decoration: none;
  border-bottom: 1px dotted currentColor;
  color: inherit;
}}

span.url {{
  overflow-wrap: anywhere;
  word-break: break-word;
}}

nav#toc ol {{
  list-style: none;
  padding-left: 0;
  margin: 0.8em 0;
}}

nav#toc li {{
  margin: 0.45em 0;
  line-height: 1.55;
}}

nav#toc a {{
  text-decoration: none;
}}

nav#landmarks,
nav#page-list {{
  display: none;
}}
"""


def parse_page_md(raw_text: str, pdf_page: int) -> Tuple[str, str, List[Tuple[str, str]]]:
    raw = unicodedata.normalize("NFC", raw_text).replace("\r\n", "\n").strip()
    if not raw:
        return "NONE", "", []
    lines = raw.split("\n")
    hm = HEAD_RE.match(lines[0].strip())
    if hm:
        book_page = hm.group(2).strip()
        rest = "\n".join(lines[1:]).strip()
    else:
        book_page = "NONE"
        rest = raw

    if re.search(r"^---FOOTNOTES---\s*$", rest, flags=re.M):
        parts = re.split(r"^---FOOTNOTES---\s*$", rest, maxsplit=1, flags=re.M)
        body = parts[0].strip()
        fn_raw = parts[1].strip() if len(parts) > 1 else ""
    else:
        body = rest
        fn_raw = ""

    footnotes: List[Tuple[str, str]] = []
    if fn_raw:
        for line in fn_raw.split("\n"):
            ls = line.strip()
            if not ls:
                continue
            fm = FN_DEF_RE.match(ls)
            if fm:
                footnotes.append((fm.group(1).strip(), fm.group(2).strip()))
            elif footnotes:
                pk, pv = footnotes[-1]
                footnotes[-1] = (pk, pv + " " + ls)
            else:
                footnotes.append(("CONT", ls))
    return book_page, body, footnotes


def split_blocks(md_text: str) -> List[Tuple[str, str]]:
    lines = md_text.split("\n")
    blocks: List[Tuple[str, str]] = []
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if s in (":::poem", ":::dedication", ":::index"):
            kind = s[3:]
            buf = []
            i += 1
            while i < n and lines[i].strip() != ":::":
                buf.append(lines[i].rstrip())
                i += 1
            i += 1
            blocks.append((kind, "\n".join(buf)))
            continue
        if s.startswith("|") and i + 1 < n and re.match(r"^\|[\s:\-|]+\|$", lines[i + 1].strip()):
            buf = [s]
            i += 1
            while i < n and lines[i].strip().startswith("|"):
                buf.append(lines[i].strip())
                i += 1
            blocks.append(("table", "\n".join(buf)))
            continue
        if s.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            blocks.append(("quote", "\n".join(buf)))
            continue
        hm = re.match(r"^(#{1,3})\s+(.+)$", s)
        if hm:
            blocks.append((f"h{len(hm.group(1))}", hm.group(2).strip()))
            i += 1
            continue
        buf = [s]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (
                not nxt
                or nxt.startswith("#")
                or nxt.startswith(">")
                or nxt in (":::poem", ":::dedication", ":::index", ":::")
                or IMG_FILE_RE.match(nxt)
                or (nxt.startswith("|") and i + 1 < n and re.match(r"^\|[\s:\-|]+\|$", lines[i + 1].strip()))
            ):
                break
            if IMG_FILE_RE.match(s):
                break
            buf.append(nxt)
            i += 1
        blocks.append(("p", "\n".join(buf)))
    return blocks


def smart_join(prev_text: str, next_text: str, pb_token: str) -> str:
    p = prev_text.rstrip()
    n = next_text.lstrip()
    if p.endswith("*") and not p.endswith("**") and n.startswith("*") and not n.startswith("**"):
        ip, in_ = p[:-1].rstrip(), n[1:].lstrip()
        if ip.endswith("-") and not ip.endswith(" -") and in_:
            if re.search(r"[a-z]{2}-$", ip) and re.match(r"^[a-z]", in_):
                return f"{ip[:-1]}{pb_token}{in_}"
            return f"{ip}{pb_token}{in_}"
        return f"{ip} {pb_token}{in_}"
    if p.endswith("-") and not p.endswith(" -") and not p.endswith("--") and n and re.match(r"[\u0980-\u09FFa-zA-Z]", n[0]):
        if re.search(r"[a-z]{2}-$", p) and re.match(r"^[a-z]", n):
            return f"{p[:-1]}{pb_token}{n}"
        return f"{p}{pb_token}{n}"
    return f"{p} {pb_token}{n}"


def _render_pb_tokens(s: str, emitted: set) -> str:
    def repl(m: re.Match) -> str:
        asc, lbl = m.group(1), m.group(2)
        if asc in emitted:
            return ""
        emitted.add(asc)
        return f'<span id="page-{esc(asc)}" epub:type="pagebreak" role="doc-pagebreak" aria-label="{esc(lbl)}"></span>'
    return PB_RE.sub(repl, s)


def _render_inline(
    text: str,
    fn_ref_map: Dict[str, str],
    used_refs: Dict[str, int],
    emitted: set,
    warnings: List[str],
    ctx: str,
    linkify_urls: bool = False,
) -> str:
    pbs: List[Tuple[str, str]] = []
    def save_pb(m: re.Match) -> str:
        idx = len(pbs)
        pbs.append((m.group(1), m.group(2)))
        return f"\x01PB{idx}\x02"
    work = PB_RE.sub(save_pb, text)

    fn_slots: List[str] = []
    def save_fn(m: re.Match) -> str:
        raw_lbl = m.group(1).strip()
        uid = fn_ref_map.get(raw_lbl)
        display_lbl = raw_lbl.split("__p", 1)[0]
        if not uid:
            return f"<sup>{esc(display_lbl)}</sup>"
        cnt = used_refs.get(uid, 0) + 1
        used_refs[uid] = cnt
        ref_id = f"ref-{uid}" if cnt == 1 else f"ref-{uid}-{cnt}"
        tag = f'<a id="{ref_id}" href="#{uid}" epub:type="noteref" role="doc-noteref" class="noteref">{esc(display_lbl)}</a>'
        idx = len(fn_slots)
        fn_slots.append(tag)
        return f"\x01FN{idx}\x02"
    work = re.sub(r"\[\^([^\]]+)\]", save_fn, work)

    work = work.replace(r"\*", "\x01AST\x02")
    work = esc(work)

    work = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", work, flags=re.S)
    work = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", work, flags=re.S)
    work = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<em>\1</em>", work, flags=re.S)
    work = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", work, flags=re.S)
    if "*" in work:
        warnings.append(f"[{ctx}] Unmatched asterisk preserved verbatim.")
    work = work.replace("\x01AST\x02", "*")

    if linkify_urls:
        def wrap_url(m: re.Match) -> str:
            u = m.group(1)
            trail = ""
            while u and u[-1] in ".,;:)।":
                trail = u[-1] + trail
                u = u[:-1]
            return f'<span class="url">{u}</span>{trail}'
        work = re.sub(r"(https?://[^\s<>]+)", wrap_url, work)

    for idx, tag in enumerate(fn_slots):
        work = work.replace(f"\x01FN{idx}\x02", tag)

    def restore_pb(m: re.Match) -> str:
        asc, lbl = pbs[int(m.group(1))]
        if asc in emitted:
            return ""
        emitted.add(asc)
        return f'<span id="page-{esc(asc)}" epub:type="pagebreak" role="doc-pagebreak" aria-label="{esc(lbl)}"></span>'
    return re.sub(r"\x01PB(\d+)\x02", restore_pb, work)


def _linkify_index(html_text: str, page_map: Dict[str, Tuple[str, str]]) -> str:
    parts = re.split(r"(<[^>]+>)", html_text)
    num_re = re.compile(r"([\u09E6-\u09EF]{1,4}|[0-9]{1,4})")
    out = []
    for part in parts:
        if part.startswith("<"):
            out.append(part)
        else:
            def repl(m: re.Match) -> str:
                tok = m.group(1)
                asc = re.sub(r"[^a-zA-Z0-9_-]", "", tok.translate(BN_TO_ASCII))
                if asc in page_map:
                    tf, _ = page_map[asc]
                    return f'<a class="idx-link" href="{tf}#page-{asc}">{tok}</a>'
                return tok
            out.append(num_re.sub(repl, part))
    return "".join(out)


def _render_table(
    table_md: str,
    fn_ref_map: Dict[str, str],
    used_refs: Dict[str, int],
    emitted: set,
    warnings: List[str],
    ctx: str,
) -> str:
    lines = [l.strip() for l in table_md.split("\n") if l.strip()]
    def split_row(r: str) -> List[str]:
        return [c.strip() for c in r.strip().strip("|").split("|")]
    headers = split_row(lines[0])
    align_specs = split_row(lines[1]) if len(lines) > 1 else []
    aligns = [' class="num"' if (a.strip().startswith(":") and a.strip().endswith(":")) else "" for a in align_specs]
    body_rows = [split_row(l) for l in lines[2:]]

    if all(h == "" for h in headers) and len(headers) <= 3:
        parts = ['<table class="kv-table"><tbody>']
        for row in body_rows:
            cells = "".join(f"<td>{_render_inline(c, fn_ref_map, used_refs, emitted, warnings, ctx)}</td>" for c in row)
            parts.append(f"<tr>{cells}</tr>")
        parts.append("</tbody></table>")
        return "\n".join(parts)

    parts = ['<table class="data-table">']
    if any(h != "" for h in headers):
        parts.append("<thead><tr>")
        for ci, h in enumerate(headers):
            cls = aligns[ci] if ci < len(aligns) else ""
            parts.append(f"<th{cls}>{_render_inline(h, fn_ref_map, used_refs, emitted, warnings, ctx)}</th>")
        parts.append("</tr></thead>")
    parts.append("<tbody>")
    for row in body_rows:
        parts.append("<tr>")
        for ci, c in enumerate(row):
            cls = aligns[ci] if ci < len(aligns) else ""
            parts.append(f"<td{cls}>{_render_inline(c, fn_ref_map, used_refs, emitted, warnings, ctx)}</td>")
        parts.append("</tr>")
    parts.append("</tbody></table>")
    return "\n".join(parts)


def _xhtml(title: str, body: str, lang: str, body_class: str = "") -> str:
    cls_attr = f' class="{body_class}"' if body_class else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{lang}" lang="{lang}">\n'
        "<head>\n"
        '  <meta charset="UTF-8"/>\n'
        f"  <title>{esc(title)}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="../styles/style.css"/>\n'
        "</head>\n"
        f"<body{cls_attr}>\n"
        f"{body}\n"
        "</body>\n"
        "</html>\n"
    )


def _resolve_epub_lang(options: ConvertOptions, all_text: str) -> str:
    if options.language == "bn" or options.language == "bn+en":
        return "bn"
    if options.language == "en":
        return "en"
    bn = len(BENGALI_RE.findall(all_text))
    lat = len(re.findall(r"[A-Za-z]", all_text))
    return "bn" if bn >= lat * 0.2 else "en"


def run_epubcheck_if_available(epub_path: Path) -> Dict:
    binary = shutil.which("epubcheck")
    if not binary:
        return {"ran": False, "valid": None, "errors": 0, "warnings": 0, "messages": []}
    try:
        proc = subprocess.run([binary, str(epub_path)], capture_output=True, text=True, timeout=60)
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        err_lines = [l.strip() for l in combined.splitlines() if l.strip().startswith(("FATAL(", "ERROR("))]
        warn_lines = [l.strip() for l in combined.splitlines() if l.strip().startswith("WARNING(")]
        return {
            "ran": True,
            "valid": proc.returncode == 0 and len(err_lines) == 0,
            "errors": len(err_lines),
            "warnings": len(warn_lines),
            "messages": (err_lines + warn_lines)[:20],
        }
    except Exception as e:
        return {"ran": False, "valid": None, "errors": 0, "warnings": 0, "messages": [str(e)]}


def build_epub_from_pages(
    page_records: List[Tuple[int, str]],
    figures_dir: Path,
    cover_path: Optional[Path],
    build_dir: Path,
    output_epub: Path,
    options: ConvertOptions,
) -> Dict:
    """Assemble a complete EPUB 3.2 (+ EPUB 2 NCX) archive from ordered (pdf_page, markdown) tuples."""
    if build_dir.exists():
        shutil.rmtree(build_dir)
    (build_dir / "META-INF").mkdir(parents=True)
    oebps = build_dir / "OEBPS"
    for sub in ("text", "styles", "images", "fonts"):
        (oebps / sub).mkdir(parents=True)

    warnings: List[str] = []
    combined_sample = "\n".join(md[:600] for _, md in page_records[:25])
    lang = _resolve_epub_lang(options, combined_sample)
    is_bn = lang == "bn"

    labels = {
        "cover": "প্রচ্ছদ" if is_bn else "Cover",
        "titlepage": "শিরোনাম পৃষ্ঠা" if is_bn else "Title Page",
        "toc": "সূচিপত্র" if is_bn else "Table of Contents",
        "footnotes": "তথ্যসূত্র ও টীকা" if is_bn else "Notes & References",
        "return": "মূল পাঠে ফিরুন" if is_bn else "Return to text",
        "landmarks": "নির্দেশনা" if is_bn else "Landmarks",
        "pagelist": "মুদ্রিত পৃষ্ঠা তালিকা" if is_bn else "Page List",
        "front": "প্রারম্ভিকা" if is_bn else "Front Matter",
        "content": options.title or ("বই" if is_bn else "Content"),
    }

    # Segment pages & blocks into chapters
    sections: List[Dict] = []

    def new_section(title_hint: str, kind: str = "chapter", epub_type: str = "chapter", role: str = "doc-chapter") -> Dict:
        sec = {
            "blocks": [],
            "footnotes": [],
            "fn_ref_map": {},
            "title": title_hint,
            "kind": kind,
            "epub_type": epub_type,
            "role": role,
            "page_anchors": [],
        }
        sections.append(sec)
        return sec

    global_fn_seq = 0
    seen_page_ids: set = set()
    used_figures: Dict[str, str] = {}  # fname -> manifest id

    for pdf_page, md_text in page_records:
        book_page, body_md, fns = parse_page_md(md_text, pdf_page)
        blocks = split_blocks(body_md)
        if not blocks and not fns:
            continue

        # Prepare optional pagebreak anchor id
        pb_token = ""
        pb_pair: Optional[Tuple[str, str]] = None
        if options.include_page_anchors:
            if book_page != "NONE":
                asc = re.sub(r"[^a-zA-Z0-9_-]", "", book_page.translate(BN_TO_ASCII))
                if asc and asc not in seen_page_ids:
                    seen_page_ids.add(asc)
                    pb_token = f"\x00PB:{asc}:{book_page}\x00"
                    pb_pair = (asc, book_page)

        # Split page into consecutive sub-groups if a new '# ' chapter header appears
        def ensure_current() -> Dict:
            if not sections:
                default_title = labels["front"] if options.auto_chapters else labels["content"]
                return new_section(default_title)
            return sections[-1]

        first_block_of_page = True
        bi = 0
        while bi < len(blocks):
            kind, content = blocks[bi]
            starts_new_chapter = (
                options.auto_chapters
                and kind == "h1"
                and (
                    not sections
                    or any(b[0] != "h1" for b in sections[-1]["blocks"])
                )
            )
            if starts_new_chapter:
                # Gather adjacent leading h1 lines (e.g., 'Chapter 1' + 'The Beginning')
                h1_group = [content]
                while bi + 1 < len(blocks) and blocks[bi + 1][0] == "h1":
                    bi += 1
                    h1_group.append(blocks[bi][1])
                plain_parts = [strip_inline_md(x) for x in h1_group]
                if len(plain_parts) >= 2 and CHAPTER_ORDINAL_RE.match(plain_parts[0]):
                    sec_title = f"{plain_parts[0]}: {' '.join(plain_parts[1:])}"
                    sk, st, sr = _detect_special_kind(" ".join(plain_parts[1:]))
                else:
                    sec_title = " — ".join(plain_parts) if len(plain_parts) > 1 else plain_parts[0]
                    sk, st, sr = _detect_special_kind(plain_parts[0])
                # Skip duplicating an unlinked printed table of contents only if user wants inline TOC? Keep verbatim so ZERO content is ever lost!
                if sk == "printed_toc":
                    sk, st, sr = "preface", "toc", "doc-toc"
                cur = new_section(sec_title or labels["content"], kind=sk, epub_type=st, role=sr)
                if first_block_of_page and pb_token:
                    h1_group[0] = pb_token + h1_group[0]
                    if pb_pair:
                        cur["page_anchors"].append(pb_pair)
                    pb_token = ""
                    first_block_of_page = False
                for hx in h1_group:
                    cur["blocks"].append(("h1", hx))
                bi += 1
                continue

            cur = ensure_current()
            expanded: List[Tuple[str, str]] = []
            if kind == "index":
                for ln in content.split("\n"):
                    ls = ln.strip()
                    if not ls:
                        continue
                    hm = re.match(r"^(#{1,3})\s+(.+)$", ls)
                    expanded.append((f"h{len(hm.group(1))}", hm.group(2).strip()) if hm else ("p", ls))
            elif cur["kind"] in ("bibliography", "index") and kind == "p" and "\n" in content:
                for ln in content.split("\n"):
                    if ln.strip():
                        expanded.append(("p", ln.strip()))
            elif kind == "p" and "\n" in content:
                expanded.append(("p", " ".join(l.strip() for l in content.split("\n") if l.strip())))
            else:
                expanded.append((kind, content))

            for ek, ec in expanded:
                if first_block_of_page:
                    first_block_of_page = False
                    if ec.startswith("{{CONT}}"):
                        ec_clean = re.sub(r"^\{\{CONT\}\}\s*", "", ec, count=1)
                        if cur["blocks"] and cur["blocks"][-1][0] in ("p", "quote") and ek in ("p", "quote"):
                            pk, pv = cur["blocks"][-1]
                            cur["blocks"][-1] = (pk, smart_join(pv, ec_clean, pb_token))
                            if pb_pair:
                                cur["page_anchors"].append(pb_pair)
                            pb_token = ""
                            continue
                        ec = ec_clean
                    if pb_token:
                        ec = pb_token + ec
                        if pb_pair:
                            cur["page_anchors"].append(pb_pair)
                        pb_token = ""
                else:
                    ec = re.sub(r"^\{\{CONT\}\}\s*", "", ec, count=1)
                cur["blocks"].append((ek, ec))
            bi += 1

        # Attach footnotes from this PDF page to the active section
        if fns:
            cur = ensure_current()
            rename_map: Dict[str, str] = {}
            for lbl, ftxt in fns:
                if lbl == "CONT":
                    if cur["footnotes"]:
                        uid, plbl, ptxt = cur["footnotes"][-1]
                        cur["footnotes"][-1] = (uid, plbl, smart_join(ptxt, ftxt, ""))
                    elif len(sections) >= 2 and sections[-2]["footnotes"]:
                        prev_s = sections[-2]
                        uid, plbl, ptxt = prev_s["footnotes"][-1]
                        prev_s["footnotes"][-1] = (uid, plbl, smart_join(ptxt, ftxt, ""))
                    else:
                        warnings.append(f"[p.{pdf_page}] Orphan continuation footnote skipped/attached inline.")
                else:
                    global_fn_seq += 1
                    uid = f"fn-{global_fn_seq}"
                    key = lbl
                    if key in cur["fn_ref_map"]:
                        key = f"{lbl}__p{pdf_page}"
                        rename_map[lbl] = key
                    cur["fn_ref_map"][key] = uid
                    cur["footnotes"].append((uid, lbl, ftxt))
            if rename_map:
                # Rename trailing blocks inserted from this page matching old ref marker
                for old_l, new_l in rename_map.items():
                    for rbi in range(len(cur["blocks"]) - 1, max(-1, len(cur["blocks"]) - len(blocks) - 5), -1):
                        bk, bv = cur["blocks"][rbi]
                        if f"[^{old_l}]" in bv:
                            cur["blocks"][rbi] = (bk, bv.replace(f"[^{old_l}]", f"[^{new_l}]"))

    if not sections:
        raise ValueError("No readable text or images could be extracted from the selected pages.")

    # Assign filenames & populate global PAGE_MAP for clickable index links + page-list
    page_map: Dict[str, Tuple[str, str]] = {}
    page_list_order: List[Tuple[str, str, str]] = []
    for si, sec in enumerate(sections, 1):
        sec["id"] = f"sec-{si:03d}"
        sec["file"] = f"sec_{si:03d}.xhtml"
        for asc, bn_lbl in sec["page_anchors"]:
            if asc not in page_map:
                page_map[asc] = (sec["file"], bn_lbl)
                page_list_order.append((asc, bn_lbl, sec["file"]))

    # Copy bundled fonts
    manifest_fonts = []
    if options.embed_fonts:
        for fi, (fname, _, _, _) in enumerate(FONT_FILES, 1):
            src = FONTS_DIR / fname
            if src.is_file():
                shutil.copy2(src, oebps / "fonts" / fname)
                manifest_fonts.append(f'    <item id="font-{fi}" href="fonts/{fname}" media-type="font/ttf"/>')

    # Write stylesheet
    (oebps / "styles" / "style.css").write_text(build_stylesheet(options), encoding="utf-8")

    # Optional cover image
    has_cover = False
    if options.include_cover and cover_path and cover_path.is_file():
        cim = Image.open(cover_path).convert("RGB")
        cw, ch = cim.size
        cim.save(oebps / "images" / "cover.jpg", "JPEG", quality=92, optimize=True, progressive=False)
        cover_body = (
            '<div class="cover-wrap" epub:type="cover">\n'
            f'  <svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'version="1.1" width="100%" height="100%" viewBox="0 0 {cw} {ch}" preserveAspectRatio="xMidYMid meet">\n'
            f'    <image width="{cw}" height="{ch}" xlink:href="../images/cover.jpg"/>\n'
            '  </svg>\n'
            '</div>'
        )
        (oebps / "text" / "cover.xhtml").write_text(_xhtml(labels["cover"], cover_body, lang, "cover-body"), encoding="utf-8")
        has_cover = True

    # Optional title page
    if options.include_title_page:
        author_html = f'  <p class="book-author">{esc(options.author)}</p>\n' if options.author.strip() else ""
        pub_parts = []
        if options.publisher.strip():
            pub_parts.append(f'    <p class="book-publisher">{esc(options.publisher)}</p>')
        if options.date.strip():
            pub_parts.append(f'    <p class="book-edition">{esc(options.date)}</p>')
        if options.isbn.strip():
            pub_parts.append(f'    <p class="book-edition">ISBN: {esc(options.isbn)}</p>')
        pub_block = '  <div class="book-publisher-block">\n' + "\n".join(pub_parts) + "\n  </div>\n" if pub_parts else ""
        tp_body = (
            '<section class="titlepage" epub:type="titlepage">\n'
            f'  <h1 class="book-title">{esc(options.title)}</h1>\n'
            '  <hr class="title-rule"/>\n'
            f'{author_html}{pub_block}'
            '</section>'
        )
        (oebps / "text" / "titlepage.xhtml").write_text(_xhtml(options.title, tp_body, lang), encoding="utf-8")

    # Render each section XHTML
    total_words = 0
    total_tables = 0
    emitted_global_pages: set = set()
    toc_chapters: List[Dict] = []

    for sec in sections:
        blocks = sec["blocks"]
        fns = sec["footnotes"]
        fn_ref_map = sec["fn_ref_map"]
        used_refs: Dict[str, int] = {}
        emitted: set = set()
        ctx = sec["id"]

        sec_cls = {
            "dedication": "dedication",
            "preface": "chapter preface",
            "chapter": "chapter",
            "bibliography": "chapter bibliography",
            "index": "chapter book-index",
        }.get(sec["kind"], "chapter")

        parts = [f'<section class="{sec_cls}" epub:type="{sec["epub_type"]}" role="{sec["role"]}">']
        idx = 0
        leading_h1s: List[str] = []
        while idx < len(blocks) and blocks[idx][0] == "h1":
            leading_h1s.append(blocks[idx][1])
            idx += 1

        if leading_h1s:
            if sec["kind"] == "dedication":
                parts.append(f'  <h1>{_render_inline(" ".join(leading_h1s), fn_ref_map, used_refs, emitted, warnings, ctx)}</h1>')
            else:
                parts.append('  <header class="chapter-header">')
                if len(leading_h1s) >= 2:
                    parts.append(f'    <p class="chapter-num">{_render_inline(leading_h1s[0], fn_ref_map, used_refs, emitted, warnings, ctx)}</p>')
                    parts.append(f'    <h1 class="chapter-title">{_render_inline(" ".join(leading_h1s[1:]), fn_ref_map, used_refs, emitted, warnings, ctx)}</h1>')
                else:
                    parts.append(f'    <h1 class="chapter-title">{_render_inline(leading_h1s[0], fn_ref_map, used_refs, emitted, warnings, ctx)}</h1>')
                parts.append("  </header>")

        for bi in range(idx, len(blocks)):
            kind, content = blocks[bi]
            lead_pb = ""
            body_c = content
            while True:
                pm = PB_RE.match(body_c)
                if not pm:
                    break
                lead_pb += pm.group(0)
                body_c = body_c[pm.end():].lstrip()
            pb_html = _render_pb_tokens(lead_pb, emitted)

            if kind == "h1":
                parts.append(f'  <h2 class="section-heading">{pb_html}{_render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)}</h2>')
            elif kind == "h2":
                plain = strip_inline_md(body_c)
                h_html = _render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)
                if sec["kind"] == "index":
                    parts.append(f'  <h2 class="index-letter">{pb_html}{h_html}</h2>')
                elif re.fullmatch(r"[\u09E6-\u09EF0-9]+", plain):
                    parts.append(f'  <h2 class="section-num">{pb_html}{h_html}</h2>')
                else:
                    parts.append(f'  <h2 class="section-heading">{pb_html}{h_html}</h2>')
            elif kind == "h3":
                parts.append(f'  <h3 class="subsection-heading">{pb_html}{_render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)}</h3>')
            elif kind == "dedication":
                parts.append(f'  <div class="dedication-block">{pb_html}')
                for ln in body_c.split("\n"):
                    ls = ln.strip()
                    parts.append(f'    <p>{_render_inline(ls, fn_ref_map, used_refs, emitted, warnings, ctx) if ls else "&#160;"}</p>')
                parts.append("  </div>")
            elif kind == "quote":
                parts.append("  <blockquote>")
                for qi, qp in enumerate([q.strip() for q in body_c.split("\n") if q.strip()]):
                    pre = pb_html if qi == 0 else ""
                    parts.append(f"    <p>{pre}{_render_inline(qp, fn_ref_map, used_refs, emitted, warnings, ctx)}</p>")
                parts.append("  </blockquote>")
            elif kind == "poem":
                parts.append('  <div class="poem">')
                first_v = True
                for vl in body_c.split("\n"):
                    pre = pb_html if first_v else ""
                    first_v = False
                    if not vl.strip():
                        parts.append(f'    <p class="verse-gap">{pre}&#160;</p>')
                    else:
                        parts.append(f'    <p class="verse-line">{pre}{_render_inline(vl.strip(), fn_ref_map, used_refs, emitted, warnings, ctx)}</p>')
                parts.append("  </div>")
            elif kind == "table":
                total_tables += 1
                tbl_html = _render_table(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)
                parts.append(f"  {pb_html}{tbl_html}" if not pb_html else f"  <div>{pb_html}\n  {tbl_html}</div>")
            elif kind == "p":
                im_m = IMG_FILE_RE.match(body_c)
                if im_m:
                    fname = Path(im_m.group(1).strip()).name
                    cap = im_m.group(2).strip()
                    src_fig = figures_dir / fname
                    if src_fig.is_file():
                        if fname not in used_figures:
                            fid = f"fig-{len(used_figures) + 1:03d}"
                            used_figures[fname] = fid
                            shutil.copy2(src_fig, oebps / "images" / fname)
                        alt_txt = cap or ("চিত্র" if is_bn else "Figure")
                        figcap = f"<figcaption>{esc(cap)}</figcaption>" if cap else ""
                        parts.append(f'  <figure class="book-figure">{pb_html}<img src="../images/{esc(fname)}" alt="{esc(alt_txt)}"/>{figcap}</figure>')
                    elif cap:
                        parts.append(f'  <p class="no-indent">{pb_html}{esc(cap)}</p>')
                elif sec["kind"] == "dedication":
                    parts.append(f'  <div class="dedication-block"><p>{pb_html}{_render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)}</p></div>')
                elif sec["kind"] == "bibliography":
                    p_html = _render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx, linkify_urls=True)
                    parts.append(f'  <p class="bib-entry">{pb_html}{p_html}</p>')
                elif sec["kind"] == "index":
                    p_html = _render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)
                    if options.link_index_pages and page_map:
                        p_html = _linkify_index(p_html, page_map)
                    parts.append(f'  <p class="index-entry">{pb_html}{p_html}</p>')
                else:
                    bm = BULLET_ITEM_RE.match(body_c)
                    lm = LIST_ITEM_RE.match(body_c)
                    if bm:
                        rest_h = _render_inline(bm.group(1), fn_ref_map, used_refs, emitted, warnings, ctx)
                        parts.append(f'  <p class="bullet-item">{pb_html}<span class="bullet-marker">–</span>{rest_h}</p>')
                    elif lm:
                        rest_h = _render_inline(lm.group(2), fn_ref_map, used_refs, emitted, warnings, ctx)
                        parts.append(f'  <p class="list-item">{pb_html}<span class="list-marker">{esc(lm.group(1))}</span> {rest_h}</p>')
                    else:
                        p_html = _render_inline(body_c, fn_ref_map, used_refs, emitted, warnings, ctx)
                        cls = ' class="no-indent"' if bi == idx else ""
                        parts.append(f"  <p{cls}>{pb_html}{p_html}</p>")

        if fns:
            parts.append('  <section class="footnotes" epub:type="footnotes" role="doc-endnotes">')
            parts.append(f'    <h2 class="footnotes-heading">{esc(labels["footnotes"])}</h2>')
            for uid, raw_lbl, ftxt in fns:
                f_html = _render_inline(ftxt, fn_ref_map, used_refs, emitted, warnings, f"{ctx}:{uid}", linkify_urls=True)
                if uid in used_refs:
                    parts.append(
                        f'    <aside id="{uid}" epub:type="footnote" role="doc-footnote" class="footnote-item">'
                        f'<p><a href="#ref-{uid}" role="doc-backlink" class="fn-backlink">{esc(raw_lbl)}.</a> '
                        f'{f_html} <a href="#ref-{uid}" role="doc-backlink" class="fn-return" aria-label="{esc(labels["return"])}">&#8617;</a></p>'
                        f"</aside>"
                    )
                else:
                    parts.append(
                        f'    <aside id="{uid}" epub:type="footnote" role="doc-footnote" class="footnote-item">'
                        f'<p><span class="fn-backlink">{esc(raw_lbl)}.</span> {f_html}</p></aside>'
                    )
            parts.append("  </section>")

        parts.append("</section>")
        doc_xhtml = _xhtml(f"{sec['title']} — {options.title}", "\n".join(parts), lang)
        (oebps / "text" / sec["file"]).write_text(doc_xhtml, encoding="utf-8")
        emitted_global_pages.update(emitted)

        plain_body = html.unescape(re.sub(r"<[^>]+>", " ", "\n".join(parts)))
        total_words += len(plain_body.split())
        toc_chapters.append({"id": sec["id"], "file": sec["file"], "title": sec["title"], "footnotes": len(fns)})

    # Inline clickable TOC page (when 2+ chapters)
    has_inline_toc = options.include_inline_toc and len(sections) >= 2
    if has_inline_toc:
        rows = "\n".join(
            f'    <tr><td class="toc-title"><a href="{c["file"]}">{esc(c["title"])}</a></td></tr>'
            for c in toc_chapters
        )
        toc_body = (
            '<section class="toc-page" epub:type="toc" role="doc-toc">\n'
            f'  <header class="chapter-header"><h1 class="chapter-title">{esc(labels["toc"])}</h1></header>\n'
            '  <table class="toc-table"><tbody>\n'
            f'{rows}\n'
            '  </tbody></table>\n'
            '</section>'
        )
        (oebps / "text" / "toc-page.xhtml").write_text(_xhtml(labels["toc"], toc_body, lang), encoding="utf-8")

    # Assemble spine & nav TOC
    spine_items: List[Tuple[str, str]] = []
    nav_items: List[Tuple[str, str]] = []
    if has_cover:
        spine_items.append(("cover", "cover.xhtml"))
        nav_items.append((labels["cover"], "cover.xhtml"))
    if options.include_title_page:
        spine_items.append(("titlepage", "titlepage.xhtml"))
    if has_inline_toc:
        spine_items.append(("toc-page", "toc-page.xhtml"))
        nav_items.append((labels["toc"], "toc-page.xhtml"))
    for c in toc_chapters:
        spine_items.append((c["id"], c["file"]))
        nav_items.append((c["title"], c["file"]))

    # Filter page-list strictly to anchors actually emitted in XHTML (prevents broken fragment refs)
    valid_page_list = [(a, b, f) for (a, b, f) in page_list_order if a in emitted_global_pages]

    toc_lis = "\n".join(f'    <li><a href="{href}">{esc(title)}</a></li>' for title, href in nav_items)
    lm_lis = []
    if has_cover:
        lm_lis.append(f'    <li><a epub:type="cover" href="cover.xhtml">{esc(labels["cover"])}</a></li>')
    if options.include_title_page:
        lm_lis.append(f'    <li><a epub:type="titlepage" href="titlepage.xhtml">{esc(labels["titlepage"])}</a></li>')
    if has_inline_toc:
        lm_lis.append(f'    <li><a epub:type="toc" href="toc-page.xhtml">{esc(labels["toc"])}</a></li>')
    lm_lis.append(f'    <li><a epub:type="bodymatter" href="{toc_chapters[0]["file"]}">{esc(toc_chapters[0]["title"])}</a></li>')

    pg_nav = ""
    if valid_page_list:
        pg_lis = "\n".join(f'    <li><a href="{f}#page-{esc(a)}">{esc(b)}</a></li>' for a, b, f in valid_page_list)
        pg_nav = (
            '\n  <nav epub:type="page-list" id="page-list" role="doc-pagelist" hidden="hidden">\n'
            f'    <h2>{esc(labels["pagelist"])}</h2>\n'
            f'    <ol>\n{pg_lis}\n    </ol>\n'
            '  </nav>'
        )

    nav_body = (
        '  <nav epub:type="toc" id="toc" role="doc-toc">\n'
        f'    <h1 class="chapter-title">{esc(labels["toc"])}</h1>\n'
        f'    <ol>\n{toc_lis}\n    </ol>\n'
        '  </nav>\n'
        '  <nav epub:type="landmarks" id="landmarks" hidden="hidden">\n'
        f'    <h2>{esc(labels["landmarks"])}</h2>\n'
        f'    <ol>\n' + "\n".join(lm_lis) + '\n    </ol>\n'
        '  </nav>'
        + pg_nav
    )
    (oebps / "text" / "nav.xhtml").write_text(_xhtml(labels["toc"], nav_body, lang), encoding="utf-8")

    # Book unique identifier
    clean_isbn = re.sub(r"[^0-9Xx]", "", options.isbn or "")
    book_uid = f"urn:isbn:{clean_isbn}" if len(clean_isbn) in (10, 13) else f"urn:uuid:{uuid.uuid4()}"

    # EPUB 2 toc.ncx
    nav_points = []
    for i, (title, href) in enumerate(nav_items, 1):
        nav_points.append(
            f'    <navPoint id="np-{i}" playOrder="{i}">\n'
            f'      <navLabel><text>{esc(title)}</text></navLabel>\n'
            f'      <content src="text/{href}"/>\n'
            '    </navPoint>'
        )
    ncx_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="{lang}">\n'
        '  <head>\n'
        f'    <meta name="dtb:uid" content="{esc(book_uid)}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        '  </head>\n'
        f'  <docTitle><text>{esc(options.title)}</text></docTitle>\n'
        f'  <docAuthor><text>{esc(options.author or "Unknown")}</text></docAuthor>\n'
        '  <navMap>\n' + "\n".join(nav_points) + '\n  </navMap>\n'
        '</ncx>\n'
    )
    (oebps / "toc.ncx").write_text(ncx_xml, encoding="utf-8")

    # OPF package
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta_lines = [
        f'    <dc:identifier id="pub-id">{esc(book_uid)}</dc:identifier>',
        f'    <dc:title>{esc(options.title)}</dc:title>',
        f'    <dc:language>{lang}</dc:language>',
        f'    <meta property="dcterms:modified">{now_iso}</meta>',
    ]
    if options.author.strip():
        meta_lines.insert(2, f'    <dc:creator id="creator">{esc(options.author.strip())}</dc:creator>')
        meta_lines.insert(3, '    <meta refines="#creator" property="role" scheme="marc:relators">aut</meta>')
    if options.publisher.strip():
        meta_lines.append(f'    <dc:publisher>{esc(options.publisher.strip())}</dc:publisher>')
    if options.date.strip():
        # ISO-friendly date value if possible
        dm = re.search(r"(\d{4}(?:-\d{2}(?:-\d{2})?)?)", options.date.strip())
        if dm:
            meta_lines.append(f'    <dc:date>{esc(dm.group(1))}</dc:date>')
    if options.description.strip():
        meta_lines.append(f'    <dc:description>{esc(options.description.strip())}</dc:description>')
    if has_cover:
        meta_lines.append('    <meta name="cover" content="cover-image"/>')

    manifest_lines = [
        '    <item id="nav" href="text/nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '    <item id="css" href="styles/style.css" media-type="text/css"/>',
    ]
    if has_cover:
        manifest_lines.append('    <item id="cover-image" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>')
    for fname, fid in used_figures.items():
        manifest_lines.append(f'    <item id="{fid}" href="images/{esc(fname)}" media-type="image/jpeg"/>')
    manifest_lines.extend(manifest_fonts)

    spine_lines = []
    for item_id, fname in spine_items:
        props = ' properties="svg"' if item_id == "cover" else ""
        manifest_lines.append(f'    <item id="{item_id}" href="text/{fname}" media-type="application/xhtml+xml"{props}/>')
        spine_lines.append(f'    <itemref idref="{item_id}"/>')

    guide_lines = []
    if has_cover:
        guide_lines.append(f'    <reference type="cover" title="{esc(labels["cover"])}" href="text/cover.xhtml"/>')
    if has_inline_toc:
        guide_lines.append(f'    <reference type="toc" title="{esc(labels["toc"])}" href="text/toc-page.xhtml"/>')
    guide_lines.append(f'    <reference type="text" title="{esc(toc_chapters[0]["title"])}" href="text/{toc_chapters[0]["file"]}"/>')

    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="pub-id" xml:lang="{lang}">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n' + "\n".join(meta_lines) + '\n  </metadata>\n'
        '  <manifest>\n' + "\n".join(manifest_lines) + '\n  </manifest>\n'
        '  <spine toc="ncx">\n' + "\n".join(spine_lines) + '\n  </spine>\n'
        '  <guide>\n' + "\n".join(guide_lines) + '\n  </guide>\n'
        '</package>\n'
    )
    (oebps / "content.opf").write_text(opf_xml, encoding="utf-8")

    # mimetype & container.xml
    (build_dir / "mimetype").write_text("application/epub+zip", encoding="ascii")
    (build_dir / "META-INF" / "container.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '  <rootfiles>\n'
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        '  </rootfiles>\n'
        '</container>\n',
        encoding="utf-8",
    )

    # Built-in XML well-formedness verification across every XML/XHTML artifact
    xml_errors = []
    for xp in sorted(build_dir.rglob("*")):
        if xp.suffix.lower() in (".xhtml", ".xml", ".opf", ".ncx"):
            try:
                ET.fromstring(xp.read_bytes())
            except ET.ParseError as e:
                xml_errors.append(f"{xp.name}: {e}")

    # Package compliant EPUB ZIP (uncompressed mimetype strictly first)
    output_epub.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = output_epub.with_suffix(".epub.tmp")
    if tmp_zip.exists():
        tmp_zip.unlink()
    with zipfile.ZipFile(tmp_zip, "w") as zf:
        zf.write(build_dir / "mimetype", "mimetype", compress_type=zipfile.ZIP_STORED)
        for path in sorted(build_dir.rglob("*")):
            if path.is_dir() or path.name == "mimetype":
                continue
            rel = path.relative_to(build_dir).as_posix()
            if path.suffix.lower() in (".jpg", ".jpeg", ".png"):
                zf.write(path, rel, compress_type=zipfile.ZIP_STORED)
            else:
                zf.write(path, rel, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    tmp_zip.replace(output_epub)

    epubcheck_res = run_epubcheck_if_available(output_epub)
    return {
        "output_path": str(output_epub),
        "file_size_bytes": output_epub.stat().st_size,
        "language": lang,
        "has_cover": has_cover,
        "chapters": toc_chapters,
        "chapter_count": len(toc_chapters),
        "word_count": total_words,
        "footnote_count": global_fn_seq,
        "figure_count": len(used_figures),
        "table_count": total_tables,
        "page_anchor_count": len(valid_page_list),
        "embedded_fonts": len(manifest_fonts),
        "xml_valid": len(xml_errors) == 0,
        "xml_errors": xml_errors,
        "epubcheck": epubcheck_res,
        "warnings": warnings[:40],
        "nav_items": [{"title": t, "file": h} for t, h in nav_items],
    }
