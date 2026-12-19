"""Pure-Python PDF 1.4 Vector Engineering Documentation & Ladder Diagram Engine.

Generates print-ready, multi-page Siemens PLC engineering dossiers with ZERO
third-party dependencies (stdlib + zlib FlateDecode compression only):
  - Cover page with executive KPI cards & SHA-256 project fingerprint
  - Table of Contents + clickable native PDF Outlines (bookmarks)
  - Section 1: Hardware Configuration, Rack Layout, Power Budget & I/O Contract
  - Section 2: Global Symbol Table & Per-Block Local Variable Interfaces
  - Section 3: Data Block (DB) & UDT Memory Layouts with exact S7 byte.bit offsets
  - Section 4: Operand Cross-Reference Matrix (with double-coil alerts) & Call Graph
  - Section 5: True Vector Graphical Ladder Diagrams (LAD/KOP) on A4 Landscape pages
  - Section 6: SCL, S7-GRAPH (SFC) & FBD Logic Summary
  - Section 7: Static Safety Audit, FAT Certificate & IEC 62443 Audit Ledger
  - Appendix A: Complete Verbatim Line-Numbered Source Code with SHA-256 hashes

Also provides a path-confined PDFDocumentStore (`doc_<12hex>`) backing the
binary MCP resource `s7://documents/{doc_id}.pdf` (`application/pdf`).
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .contracts import compute_content_hash
from .iec_languages import compute_s7_struct_layout
from .verification_studio import analyze_static_safety_and_xref

logger = logging.getLogger("simatic_s7_mcp.pdf_docs")

try:
    import lad_converter as _lad
except ImportError:  # pragma: no cover - fallback if invoked outside repo root
    _lad = None  # type: ignore[assignment]


DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{12}$")

# Page sizes in PDF points (1 pt = 1/72 inch)
A4_PORTRAIT: Tuple[float, float] = (595.28, 841.89)
A4_LANDSCAPE: Tuple[float, float] = (841.89, 595.28)

# Technical print color palette (RGB 0..1)
CLR_INK = (0.059, 0.090, 0.165)         # #0F172A Deep Slate
CLR_MUTED = (0.392, 0.455, 0.545)       # #64748B Muted Slate
CLR_TEAL = (0.000, 0.420, 0.463)        # #006B76 Siemens Petrol Teal
CLR_TEAL_LIGHT = (0.910, 0.961, 0.965)  # #E8F5F6 Light Teal tint
CLR_BLUE = (0.114, 0.306, 0.847)        # #1D4ED8 Signal Blue (Symbolic Tags)
CLR_GREEN = (0.082, 0.502, 0.239)       # #15803D Emerald PASS
CLR_GREEN_BG = (0.918, 0.980, 0.937)    # #EAF9EF Soft Green
CLR_AMBER = (0.706, 0.325, 0.035)       # #B45309 Amber Warning
CLR_AMBER_BG = (0.996, 0.953, 0.878)    # #FEF3E0 Soft Amber
CLR_RED = (0.725, 0.110, 0.110)         # #B91C1C Crimson FAIL/BLOCKED
CLR_RED_BG = (0.996, 0.922, 0.922)      # #FEEBEB Soft Red
CLR_ZEBRA = (0.945, 0.961, 0.976)       # #F1F5F9 Cool Zebra Row
CLR_BORDER = (0.796, 0.835, 0.882)      # #CBD5E1 Hairline Divider
CLR_WHITE = (1.0, 1.0, 1.0)
CLR_BOX_BG = (0.973, 0.980, 0.988)      # #F8FAFC Schematic Box Fill

DEFAULT_SECTIONS: Tuple[str, ...] = (
    "cover",
    "toc",
    "hardware",
    "variables",
    "data_blocks",
    "cross_reference",
    "ladder",
    "scl_graph",
    "safety_audit",
    "source_appendix",
)

_UNICODE_TO_ASCII = str.maketrans({
    "\u2014": "--",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2022": "*",
    "\u2026": "...",
    "\u2192": "->",
    "\u2190": "<-",
    "\u2194": "<->",
    "\u2264": "<=",
    "\u2265": ">=",
    "\u2260": "!=",
    "\u00b0": " deg",
    "\u00b5": "u",
    "\u03bc": "u",
    "\u03a9": "Ohm",
    "\u00d7": "x",
    "\u00a0": " ",
})


def _pdf_safe_text(text: Any) -> str:
    """Normalize arbitrary strings to printable ASCII safe for PDF Type 1 Helvetica/Courier."""
    s = str(text if text is not None else "").translate(_UNICODE_TO_ASCII)
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    out_chars: List[str] = []
    for ch in s:
        code = ord(ch)
        if 32 <= code <= 126 or ch == "\n":
            out_chars.append(ch)
        else:
            out_chars.append("?")
    return "".join(out_chars)


def _pdf_escape(text: Any) -> str:
    """Escape a single-line PDF literal string inside parentheses."""
    s = _pdf_safe_text(text).replace("\n", " ")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _approx_text_width(text: str, font_size: float, mono: bool = False) -> float:
    """Estimate PDF string width in points for standard Helvetica / Courier."""
    if not text:
        return 0.0
    if mono:
        return len(text) * font_size * 0.60
    wide = sum(1 for c in text if c in "MWQO@#%&")
    narrow = sum(1 for c in text if c in "ijlI1.,:;!'|()[]{}")
    normal = len(text) - wide - narrow
    return (normal * 0.53 + wide * 0.78 + narrow * 0.28) * font_size


def _wrap_text(text: str, max_width: float, font_size: float, mono: bool = False) -> List[str]:
    """Word-wrap text to fit within `max_width` PDF points."""
    cleaned = _pdf_safe_text(text)
    if not cleaned:
        return [""]
    lines: List[str] = []
    char_cap = max(8, int(max_width / max(font_size * (0.60 if mono else 0.52), 1.0)))
    for para in cleaned.split("\n"):
        if not para:
            lines.append("")
            continue
        if mono:
            # Preserve indentation for source listings while wrapping long lines
            pos = 0
            while pos < len(para):
                lines.append(para[pos : pos + char_cap])
                pos += char_cap
            continue
        words = para.split(" ")
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip() if cur else w
            if _approx_text_width(cand, font_size, mono=False) <= max_width:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                if _approx_text_width(w, font_size, mono=False) > max_width:
                    # Hard-break oversized tokens (hashes, paths, long symbols)
                    chunk = w
                    while chunk:
                        lines.append(chunk[:char_cap])
                        chunk = chunk[char_cap:]
                    cur = ""
                else:
                    cur = w
        if cur:
            lines.append(cur)
    return lines or [""]


def _truncate_text(text: str, max_width: float, font_size: float, mono: bool = False) -> str:
    s = _pdf_safe_text(text).replace("\n", " ").strip()
    if _approx_text_width(s, font_size, mono=mono) <= max_width:
        return s
    while len(s) > 3 and _approx_text_width(s + "...", font_size, mono=mono) > max_width:
        s = s[:-1]
    return (s + "...") if s else ""


# ============================================================================
# 1. PURE-PYTHON PDF 1.4 VECTOR DOCUMENT WRITER
# ============================================================================

@dataclass
class _PDFPage:
    width: float
    height: float
    section_title: str
    is_cover: bool = False
    ops: List[str] = field(default_factory=list)

    def set_fill(self, rgb: Tuple[float, float, float]) -> None:
        self.ops.append(f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg")

    def set_stroke(self, rgb: Tuple[float, float, float]) -> None:
        self.ops.append(f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG")

    def set_line_width(self, w: float) -> None:
        self.ops.append(f"{w:.2f} w")

    def line(self, x1: float, y1: float, x2: float, y2: float, *, color: Tuple[float, float, float] = CLR_INK, width: float = 0.8) -> None:
        self.ops.append(
            f"{width:.2f} w {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S"
        )

    def rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        *,
        fill: Optional[Tuple[float, float, float]] = None,
        stroke: Optional[Tuple[float, float, float]] = None,
        line_width: float = 0.75,
    ) -> None:
        parts: List[str] = []
        if fill is not None:
            parts.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg")
        if stroke is not None:
            parts.append(f"{line_width:.2f} w {stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG")
        op = "B" if (fill is not None and stroke is not None) else ("f" if fill is not None else "S")
        parts.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {op}")
        self.ops.append(" ".join(parts))

    def circle(self, cx: float, cy: float, r: float, *, fill: Tuple[float, float, float] = CLR_INK) -> None:
        # 4-segment cubic Bezier circle approximation (k = 0.55228475)
        k = r * 0.55228475
        self.ops.append(
            f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg "
            f"{cx + r:.2f} {cy:.2f} m "
            f"{cx + r:.2f} {cy + k:.2f} {cx + k:.2f} {cy + r:.2f} {cx:.2f} {cy + r:.2f} c "
            f"{cx - k:.2f} {cy + r:.2f} {cx - r:.2f} {cy + k:.2f} {cx - r:.2f} {cy:.2f} c "
            f"{cx - r:.2f} {cy - k:.2f} {cx - k:.2f} {cy - r:.2f} {cx:.2f} {cy - r:.2f} c "
            f"{cx + k:.2f} {cy - r:.2f} {cx + r:.2f} {cy - k:.2f} {cx + r:.2f} {cy:.2f} c f"
        )

    def bezier_arc(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        x3: float,
        y3: float,
        *,
        color: Tuple[float, float, float] = CLR_INK,
        width: float = 1.2,
    ) -> None:
        self.ops.append(
            f"{width:.2f} w {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG "
            f"{x0:.2f} {y0:.2f} m {x1:.2f} {y1:.2f} {x2:.2f} {y2:.2f} {x3:.2f} {y3:.2f} c S"
        )

    def text(
        self,
        x: float,
        y: float,
        value: Any,
        *,
        font: str = "F1",
        size: float = 9.0,
        color: Tuple[float, float, float] = CLR_INK,
        align: str = "left",
    ) -> None:
        raw = _pdf_safe_text(value).replace("\n", " ")
        if not raw:
            return
        mono = font in ("F3", "F4")
        tx = x
        if align == "center":
            tx = x - _approx_text_width(raw, size, mono=mono) / 2.0
        elif align == "right":
            tx = x - _approx_text_width(raw, size, mono=mono)
        esc = _pdf_escape(raw)
        self.ops.append(
            f"BT {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg /{font} {size:.2f} Tf "
            f"1 0 0 1 {tx:.2f} {y:.2f} Tm ({esc}) Tj ET"
        )


@dataclass
class _Bookmark:
    title: str
    page_index: int
    y: float
    level: int = 0


class PDFDocumentBuilder:
    """High-level multi-page PDF 1.4 layout engine with tables, bookmarks, headers & vector canvas."""

    def __init__(
        self,
        *,
        title: str,
        project_name: str,
        fingerprint: str,
        generated_utc: str,
        author: str = "simatic7-mcp",
    ) -> None:
        self.title = _pdf_safe_text(title)
        self.project_name = _pdf_safe_text(project_name)
        self.fingerprint = _pdf_safe_text(fingerprint)
        self.generated_utc = _pdf_safe_text(generated_utc)
        self.author = _pdf_safe_text(author)
        self.pages: List[_PDFPage] = []
        self.bookmarks: List[_Bookmark] = []
        self.toc_entries: List[Tuple[str, int, int]] = []  # (title, page_index, level)
        self.margin_x = 36.0
        self.margin_top = 48.0
        self.margin_bottom = 38.0
        self.cursor_y = 0.0

    @property
    def page(self) -> _PDFPage:
        return self.pages[-1]

    @property
    def content_width(self) -> float:
        return self.page.width - 2.0 * self.margin_x

    def new_page(
        self,
        *,
        size: Tuple[float, float] = A4_PORTRAIT,
        section_title: str = "",
        is_cover: bool = False,
    ) -> _PDFPage:
        pg = _PDFPage(width=size[0], height=size[1], section_title=section_title, is_cover=is_cover)
        self.pages.append(pg)
        self.cursor_y = pg.height - self.margin_top
        return pg

    def ensure_space(self, needed_pt: float, *, size: Optional[Tuple[float, float]] = None, section_title: Optional[str] = None) -> None:
        if not self.pages or (self.cursor_y - needed_pt < self.margin_bottom):
            target_size = size or ((self.page.width, self.page.height) if self.pages else A4_PORTRAIT)
            sec = section_title if section_title is not None else (self.page.section_title if self.pages else "")
            self.new_page(size=target_size, section_title=sec)

    def add_bookmark(self, title: str, *, level: int = 0, add_to_toc: bool = True) -> None:
        idx = len(self.pages) - 1
        self.bookmarks.append(_Bookmark(title=title, page_index=idx, y=self.cursor_y + 12.0, level=level))
        if add_to_toc:
            self.toc_entries.append((title, idx, level))

    def draw_section_header(
        self,
        title: str,
        subtitle: str = "",
        *,
        new_page: bool = True,
        size: Tuple[float, float] = A4_PORTRAIT,
        bookmark_level: int = 0,
    ) -> None:
        if new_page or not self.pages or (self.page.width, self.page.height) != size:
            self.new_page(size=size, section_title=title)
        else:
            self.ensure_space(64.0, size=size, section_title=title)
            self.page.section_title = title
        self.add_bookmark(title, level=bookmark_level, add_to_toc=True)
        bar_h = 26.0
        self.page.rect(self.margin_x, self.cursor_y - bar_h, self.content_width, bar_h, fill=CLR_TEAL)
        self.page.text(self.margin_x + 10.0, self.cursor_y - 17.5, title, font="F2", size=12.0, color=CLR_WHITE)
        self.cursor_y -= (bar_h + 8.0)
        if subtitle:
            for ln in _wrap_text(subtitle, self.content_width, 8.5):
                self.page.text(self.margin_x, self.cursor_y - 9.0, ln, font="F1", size=8.5, color=CLR_MUTED)
                self.cursor_y -= 11.5
            self.cursor_y -= 4.0

    def draw_subheading(self, title: str, *, bookmark: bool = False) -> None:
        self.ensure_space(34.0)
        if bookmark:
            self.add_bookmark(title, level=1, add_to_toc=True)
        self.page.rect(self.margin_x, self.cursor_y - 18.0, self.content_width, 18.0, fill=CLR_TEAL_LIGHT)
        self.page.line(self.margin_x, self.cursor_y - 18.0, self.margin_x + 3.0, self.cursor_y - 18.0, color=CLR_TEAL, width=3.0)
        self.page.rect(self.margin_x, self.cursor_y - 18.0, 3.0, 18.0, fill=CLR_TEAL)
        self.page.text(self.margin_x + 8.0, self.cursor_y - 12.5, title, font="F2", size=9.5, color=CLR_TEAL)
        self.cursor_y -= 24.0

    def draw_paragraph(self, text: str, *, size: float = 8.5, color: Tuple[float, float, float] = CLR_INK, font: str = "F1") -> None:
        mono = font in ("F3", "F4")
        line_h = size + 3.5
        for ln in _wrap_text(text, self.content_width, size, mono=mono):
            self.ensure_space(line_h + 2.0)
            self.page.text(self.margin_x, self.cursor_y - size, ln, font=font, size=size, color=color)
            self.cursor_y -= line_h
        self.cursor_y -= 3.0

    def draw_kv_grid(self, pairs: Sequence[Tuple[str, str]], cols: int = 2) -> None:
        if not pairs:
            return
        col_w = self.content_width / float(cols)
        row_h = 18.0
        for i in range(0, len(pairs), cols):
            self.ensure_space(row_h + 4.0)
            chunk = pairs[i : i + cols]
            for c_idx, (k, v) in enumerate(chunk):
                x0 = self.margin_x + c_idx * col_w
                self.page.rect(x0, self.cursor_y - row_h, col_w - 4.0, row_h, fill=CLR_ZEBRA, stroke=CLR_BORDER, line_width=0.4)
                self.page.text(x0 + 5.0, self.cursor_y - 12.0, f"{k}:", font="F2", size=8.0, color=CLR_MUTED)
                k_w = min(col_w * 0.44, _approx_text_width(f"{k}: ", 8.0) + 8.0)
                val_txt = _truncate_text(v, col_w - k_w - 10.0, 8.0, mono=True)
                self.page.text(x0 + k_w + 4.0, self.cursor_y - 12.0, val_txt, font="F3", size=7.8, color=CLR_INK)
            self.cursor_y -= (row_h + 3.0)
        self.cursor_y -= 4.0

    def draw_table(
        self,
        headers: Sequence[str],
        rows: Sequence[Sequence[Any]],
        col_ratios: Sequence[float],
        *,
        mono_cols: Sequence[int] = (),
        highlight_col: Optional[int] = None,
        empty_message: str = "No entries recorded.",
        font_size: float = 7.6,
    ) -> None:
        if not rows:
            self.draw_paragraph(empty_message, size=8.2, color=CLR_MUTED)
            return

        total_ratio = sum(col_ratios) or 1.0
        col_widths = [self.content_width * (r / total_ratio) for r in col_ratios]
        header_h = 18.0
        line_h = font_size + 2.6

        def _render_header() -> None:
            self.page.rect(self.margin_x, self.cursor_y - header_h, self.content_width, header_h, fill=CLR_INK)
            cx = self.margin_x
            for h_txt, cw in zip(headers, col_widths):
                self.page.text(cx + 4.0, self.cursor_y - 12.2, _truncate_text(h_txt, cw - 8.0, 7.8), font="F2", size=7.8, color=CLR_WHITE)
                cx += cw
            self.cursor_y -= header_h

        self.ensure_space(header_h + 24.0)
        _render_header()

        for r_idx, row in enumerate(rows):
            wrapped_cells: List[List[str]] = []
            max_lines = 1
            for c_idx, cw in enumerate(col_widths):
                raw_val = row[c_idx] if c_idx < len(row) else ""
                is_mono = c_idx in mono_cols
                wlines = _wrap_text(str(raw_val if raw_val is not None else ""), max(cw - 8.0, 20.0), font_size, mono=is_mono)[:4]
                wrapped_cells.append(wlines)
                max_lines = max(max_lines, len(wlines))

            row_h = max(14.5, max_lines * line_h + 5.0)
            if self.cursor_y - row_h < self.margin_bottom:
                self.new_page(size=(self.page.width, self.page.height), section_title=self.page.section_title)
                _render_header()

            bg = CLR_ZEBRA if (r_idx % 2 == 1) else CLR_WHITE
            if highlight_col is not None and highlight_col < len(row):
                hv = str(row[highlight_col]).upper()
                if "DOUBLE" in hv or "FAIL" in hv or "BLOCK" in hv or "CRIT" in hv:
                    bg = CLR_RED_BG
                elif "WARN" in hv:
                    bg = CLR_AMBER_BG
                elif "PASS" in hv or "VERIFIED" in hv:
                    bg = CLR_GREEN_BG

            self.page.rect(self.margin_x, self.cursor_y - row_h, self.content_width, row_h, fill=bg, stroke=CLR_BORDER, line_width=0.35)
            cx = self.margin_x
            for c_idx, (wlines, cw) in enumerate(zip(wrapped_cells, col_widths)):
                is_mono = c_idx in mono_cols
                fnt = "F3" if is_mono else "F1"
                clr = CLR_INK
                if highlight_col is not None and c_idx == highlight_col:
                    hv = " ".join(wlines).upper()
                    if "DOUBLE" in hv or "FAIL" in hv or "BLOCK" in hv:
                        clr = CLR_RED
                        fnt = "F2"
                    elif "WARN" in hv:
                        clr = CLR_AMBER
                        fnt = "F2"
                    elif "PASS" in hv or "VERIFIED" in hv:
                        clr = CLR_GREEN
                        fnt = "F2"
                ty = self.cursor_y - font_size - 3.0
                for ln in wlines:
                    self.page.text(cx + 4.0, ty, ln, font=fnt, size=font_size, color=clr)
                    ty -= line_h
                cx += cw
            self.cursor_y -= row_h
        self.cursor_y -= 6.0

    def draw_code_block(self, code: str, *, start_line: int = 1, font_size: float = 7.0) -> None:
        raw_lines = _pdf_safe_text(code).split("\n")
        line_h = font_size + 2.4
        gutter_w = 34.0
        code_w = self.content_width - gutter_w - 8.0
        for idx, line_txt in enumerate(raw_lines, start=start_line):
            wrapped = _wrap_text(line_txt, code_w, font_size, mono=True)
            for w_i, seg in enumerate(wrapped):
                self.ensure_space(line_h + 2.0)
                self.page.rect(self.margin_x, self.cursor_y - line_h, self.content_width, line_h, fill=CLR_BOX_BG)
                self.page.line(self.margin_x + gutter_w, self.cursor_y, self.margin_x + gutter_w, self.cursor_y - line_h, color=CLR_BORDER, width=0.4)
                if w_i == 0:
                    self.page.text(self.margin_x + gutter_w - 4.0, self.cursor_y - font_size - 1.0, str(idx), font="F3", size=font_size - 0.5, color=CLR_MUTED, align="right")
                self.page.text(self.margin_x + gutter_w + 5.0, self.cursor_y - font_size - 1.0, seg, font="F3", size=font_size, color=CLR_INK)
                self.cursor_y -= line_h
        self.cursor_y -= 6.0

    def _stamp_headers_and_footers(self) -> None:
        total = len(self.pages)
        for idx, pg in enumerate(self.pages, start=1):
            if pg.is_cover:
                continue
            # Top running header
            hy = pg.height - 22.0
            pg.text(self.margin_x, hy, f"{self.project_name}  |  {pg.section_title}", font="F2", size=7.5, color=CLR_TEAL)
            pg.text(pg.width - self.margin_x, hy, f"FP: {self.fingerprint[:28]}", font="F3", size=7.0, color=CLR_MUTED, align="right")
            pg.line(self.margin_x, hy - 5.0, pg.width - self.margin_x, hy - 5.0, color=CLR_BORDER, width=0.6)
            # Bottom running footer
            fy = 20.0
            pg.line(self.margin_x, fy + 10.0, pg.width - self.margin_x, fy + 10.0, color=CLR_BORDER, width=0.6)
            pg.text(self.margin_x, fy, f"SIMATIC7-MCP Engineering Documentation  |  UTC {self.generated_utc[:19]}", font="F1", size=7.2, color=CLR_MUTED)
            pg.text(pg.width - self.margin_x, fy, f"Page {idx} of {total}", font="F2", size=7.5, color=CLR_INK, align="right")

    def build_bytes(self) -> bytes:
        self._stamp_headers_and_footers()
        objects: List[Optional[bytes]] = [None]  # 1-based indexing

        def alloc_obj() -> int:
            objects.append(b"")
            return len(objects) - 1

        def set_obj(oid: int, body: bytes) -> None:
            objects[oid] = body

        catalog_id = alloc_obj()
        pages_id = alloc_obj()
        f1_id = alloc_obj()
        f2_id = alloc_obj()
        f3_id = alloc_obj()
        f4_id = alloc_obj()
        info_id = alloc_obj()

        set_obj(f1_id, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        set_obj(f2_id, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        set_obj(f3_id, b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")
        set_obj(f4_id, b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold /Encoding /WinAnsiEncoding >>")

        page_ids: List[int] = []
        for pg in self.pages:
            stream_data = "\n".join(pg.ops).encode("latin-1", errors="replace")
            compressed = zlib.compress(stream_data, level=6)
            content_id = alloc_obj()
            set_obj(
                content_id,
                f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                + compressed
                + b"\nendstream",
            )
            page_id = alloc_obj()
            page_dict = (
                f"<< /Type /Page /Parent {pages_id} 0 R "
                f"/MediaBox [0 0 {pg.width:.2f} {pg.height:.2f}] "
                f"/Resources << /Font << /F1 {f1_id} 0 R /F2 {f2_id} 0 R /F3 {f3_id} 0 R /F4 {f4_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            )
            set_obj(page_id, page_dict.encode("ascii"))
            page_ids.append(page_id)

        kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
        set_obj(pages_id, f"<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_ids)} >>".encode("ascii"))

        # Native clickable PDF Outlines (flat top-level + indented labels for universal viewer compatibility)
        outlines_entry = ""
        if self.bookmarks and page_ids:
            outlines_id = alloc_obj()
            bm_ids = [alloc_obj() for _ in self.bookmarks]
            for i, bm in enumerate(self.bookmarks):
                target_pid = page_ids[min(bm.page_index, len(page_ids) - 1)]
                prefix = "  " * bm.level
                title_esc = _pdf_escape(f"{prefix}{bm.title}")
                prev_part = f"/Prev {bm_ids[i - 1]} 0 R " if i > 0 else ""
                next_part = f"/Next {bm_ids[i + 1]} 0 R " if i + 1 < len(bm_ids) else ""
                bm_dict = (
                    f"<< /Title ({title_esc}) /Parent {outlines_id} 0 R "
                    f"{prev_part}{next_part}"
                    f"/Dest [{target_pid} 0 R /XYZ 0 {bm.y:.2f} 0] >>"
                )
                set_obj(bm_ids[i], bm_dict.encode("ascii"))
            set_obj(
                outlines_id,
                f"<< /Type /Outlines /First {bm_ids[0]} 0 R /Last {bm_ids[-1]} 0 R /Count {len(bm_ids)} >>".encode("ascii"),
            )
            outlines_entry = f" /Outlines {outlines_id} 0 R /PageMode /UseOutlines"

        set_obj(catalog_id, f"<< /Type /Catalog /Pages {pages_id} 0 R{outlines_entry} >>".encode("ascii"))

        now_pdf = datetime.datetime.now(datetime.timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
        info_dict = (
            f"<< /Title ({_pdf_escape(self.title)}) "
            f"/Author ({_pdf_escape(self.author)}) "
            f"/Subject ({_pdf_escape('Siemens PLC Engineering Documentation Dossier')}) "
            f"/Creator ({_pdf_escape('simatic7-mcp pure-Python PDF 1.4 vector engine')}) "
            f"/CreationDate ({now_pdf}) >>"
        )
        set_obj(info_id, info_dict.encode("ascii"))

        # Assemble final PDF binary with exact byte-offset xref table
        out = bytearray()
        out.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: List[int] = [0]
        for oid in range(1, len(objects)):
            offsets.append(len(out))
            out.extend(f"{oid} 0 obj\n".encode("ascii"))
            out.extend(objects[oid] or b"<<>>")
            out.extend(b"\nendobj\n")

        xref_offset = len(out)
        out.extend(f"xref\n0 {len(objects)}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for oid in range(1, len(objects)):
            out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))

        trailer = (
            f"trailer\n<< /Size {len(objects)} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        )
        out.extend(trailer.encode("ascii"))
        return bytes(out)


# ============================================================================
# 2. TRUE VECTOR LADDER DIAGRAM (LAD / KOP) PARSER & SCHEMATIC RENDERER
# ============================================================================

@dataclass
class _LADTerminal:
    kind: str  # "COIL" | "SET" | "RESET" | "TIMER" | "COUNTER" | "MOVE" | "MATH" | "CALL" | "SR" | "RS" | "STL_BOX"
    label: str
    operand: str = ""
    pins: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class _LADNetworkModel:
    index: int
    title: str
    comment: str
    condition_ast: Any  # lad_converter.ASTNode or None
    terminals: List[_LADTerminal]
    raw_lines: List[str]
    converted_pure_lad: bool = False


_OP_LINE_RE = re.compile(r"^\s*(?:([A-Za-z_][A-Za-z0-9_]{0,3})\s*:\s*)?([A-Za-z0-9_<>+\-*/=()]+)(?:\s+(.*))?$")


def _clean_operand(op: str) -> str:
    s = op.strip().rstrip(";").strip()
    if "//" in s:
        s = s.split("//", 1)[0].strip()
    return s


def _parse_network_instructions(lines: Sequence[str]) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []
    for raw in lines:
        code = raw.split("//", 1)[0].strip().rstrip(";").strip()
        if not code or code.startswith("(*") or code.upper() in ("BEGIN", "NETWORK", "END_ORGANIZATION_BLOCK", "END_FUNCTION", "END_FUNCTION_BLOCK"):
            continue
        if code.upper().startswith(("TITLE", "VERSION", "AUTHOR", "FAMILY", "NAME")):
            continue
        m = _OP_LINE_RE.match(code)
        if not m:
            continue
        op = m.group(2).strip().upper()
        arg = _clean_operand(m.group(3) or "")
        # Skip Siemens cosmetic BLD/NOP layout markers when parsing vector logic
        if op in ("BLD", "NOP"):
            continue
        out.append((op, arg, raw.strip()))
    return out


def parse_block_for_lad_diagrams(block_name: str, source_code: str) -> List[_LADNetworkModel]:
    """Parse an AWL/LAD/FBD block into graphical vector LAD network models using lad_converter AST."""
    working_src = source_code
    converted_flag = False
    if _lad is not None:
        try:
            rep = _lad.validate_lad_source(source_code)
            if rep.is_lad_compliant:
                converted_flag = True
            else:
                conv_src = _lad.convert_awl_to_pure_lad(source_code)
                if conv_src and "NETWORK" in conv_src.upper():
                    working_src = conv_src
                    converted_flag = True
        except Exception:
            working_src = source_code

    raw_networks: List[Dict[str, Any]] = []
    if _lad is not None:
        try:
            raw_networks = _lad.parse_awl_networks(working_src)
        except Exception:
            raw_networks = []

    if not raw_networks:
        # Fallback lightweight NETWORK splitter
        chunks = re.split(r"(?im)^\s*NETWORK\b", working_src)
        for idx, ch in enumerate(chunks[1:] if len(chunks) > 1 else chunks, start=1):
            lines = [ln for ln in ch.splitlines() if ln.strip()]
            title = ""
            body: List[str] = []
            for ln in lines:
                if ln.strip().upper().startswith("TITLE"):
                    title = ln.split("=", 1)[-1].strip() if "=" in ln else ln.strip()
                else:
                    body.append(ln)
            if body:
                raw_networks.append({"index": idx, "title": title, "instructions": body})

    models: List[_LADNetworkModel] = []
    for idx, net in enumerate(raw_networks, start=1):
        title = str(net.get("title") or f"Network {idx}").strip()
        raw_inst_lines = [str(x) for x in (net.get("instructions") or net.get("lines") or [])]
        comments = [ln.split("//", 1)[1].strip() for ln in raw_inst_lines if "//" in ln and ln.split("//", 1)[1].strip()]
        comment = " | ".join(comments[:2])
        insts = _parse_network_instructions(raw_inst_lines)
        if not insts:
            continue

        cond_insts: List[Tuple[str, str, str]] = []
        terminals: List[_LADTerminal] = []
        last_load: List[str] = []
        i = 0
        while i < len(insts):
            op, arg, raw = insts[i]
            if op in ("A", "AN", "O", "ON", "U", "UN", "A(", "AN(", "O(", "ON(", "U(", "UN(", "X", "XN", "X(", "XN(", ")", "NOT", "FP", "FN"):
                cond_insts.append((op, arg, raw))
            elif op == "L":
                last_load.append(arg)
                # Look ahead for comparator (L a; L b; >=I) -> fold into condition AST
                if len(last_load) >= 2 and i + 1 < len(insts) and insts[i + 1][0] in (
                    "==I", "<>I", ">I", "<I", ">=I", "<=I",
                    "==D", "<>D", ">D", "<D", ">=D", "<=D",
                    "==R", "<>R", ">R", "<R", ">=R", "<=R",
                ):
                    cmp_op = insts[i + 1][0]
                    cond_insts.append(("L", last_load[-2], f"L {last_load[-2]}"))
                    cond_insts.append(("L", last_load[-1], f"L {last_load[-1]}"))
                    cond_insts.append((cmp_op, "", cmp_op))
                    last_load = last_load[:-2]
                    i += 1
            elif op in ("SD", "SE", "SP", "SS", "SF", "SI", "SV", "SA"):
                preset = last_load.pop() if last_load else "S5T#1S"
                t_map = {"SD": "S_ODT", "SE": "S_PULSE", "SP": "S_PEXT", "SS": "S_ODTS", "SF": "S_OFFDT"}
                terminals.append(_LADTerminal(
                    kind="TIMER",
                    label=f"{t_map.get(op, op)} ({op})",
                    operand=arg,
                    pins=[("S", "RLO"), ("TV", preset), ("Q", arg)],
                ))
            elif op in ("CU", "CD", "ZV", "ZR"):
                terminals.append(_LADTerminal(
                    kind="COUNTER",
                    label="S_CU" if op in ("CU", "ZV") else "S_CD",
                    operand=arg,
                    pins=[("CU" if op in ("CU", "ZV") else "CD", "RLO"), ("CV", arg)],
                ))
            elif op in ("+I", "-I", "*I", "/I", "+D", "-D", "*D", "/D", "+R", "-R", "*R", "/R", "AW", "OW", "XW"):
                in2 = last_load.pop() if last_load else "ACCU1"
                in1 = last_load.pop() if last_load else "ACCU2"
                dest = ""
                if i + 1 < len(insts) and insts[i + 1][0] == "T":
                    dest = insts[i + 1][1]
                    i += 1
                terminals.append(_LADTerminal(
                    kind="MATH",
                    label=f"MATH ({op})",
                    operand=dest or op,
                    pins=[("IN1", in1), ("IN2", in2), ("OUT", dest or "ACCU1")],
                ))
            elif op == "T":
                src = last_load.pop() if last_load else "ACCU1"
                terminals.append(_LADTerminal(
                    kind="MOVE",
                    label="MOVE",
                    operand=arg,
                    pins=[("IN", src), ("OUT", arg)],
                ))
            elif op == "=":
                terminals.append(_LADTerminal(kind="COIL", label="", operand=arg))
            elif op == "S":
                terminals.append(_LADTerminal(kind="SET", label="S", operand=arg))
            elif op == "R":
                terminals.append(_LADTerminal(kind="RESET", label="R", operand=arg))
            elif op in ("CALL", "UC", "CC"):
                pins: List[Tuple[str, str]] = []
                # Collect parameter assignments `PIN := VAL` on subsequent lines if present
                j = i + 1
                while j < len(raw_inst_lines) and ":=" in raw_inst_lines[j]:
                    lhs, rhs = raw_inst_lines[j].split(":=", 1)
                    pins.append((lhs.strip(), rhs.strip().rstrip(",);")))
                    j += 1
                terminals.append(_LADTerminal(kind="CALL", label=f"CALL {arg}", operand=arg, pins=pins[:6]))
            elif op in ("JNB", "JC", "JCN", "JU", "SAVE", "SET", "CLR"):
                pass
            i += 1

        # Detect canonical SR / RS flip-flop pair targeting the same operand
        if (
            len(terminals) == 2
            and {terminals[0].kind, terminals[1].kind} == {"SET", "RESET"}
            and terminals[0].operand.upper() == terminals[1].operand.upper()
        ):
            ff_kind = "SR" if terminals[0].kind == "SET" else "RS"
            op_name = terminals[0].operand
            terminals = [_LADTerminal(kind=ff_kind, label=ff_kind, operand=op_name, pins=[("S", "SET"), ("R", "RESET"), ("Q", op_name)])]

        cond_ast = None
        if cond_insts and _lad is not None:
            try:
                cond_ast = _lad.parse_boolean_ast(cond_insts)
            except Exception:
                cond_ast = None

        if not terminals:
            # Render STL-only network cleanly as an annotated STL execution box
            preview = [f"{op} {arg}".strip() for op, arg, _ in insts[:5]]
            terminals = [_LADTerminal(
                kind="STL_BOX",
                label="STL / AWL",
                operand=block_name,
                pins=[(f"L{k + 1}", ln) for k, ln in enumerate(preview)],
            )]

        models.append(_LADNetworkModel(
            index=idx,
            title=title,
            comment=comment,
            condition_ast=cond_ast,
            terminals=terminals,
            raw_lines=raw_inst_lines,
            converted_pure_lad=converted_flag,
        ))

    return models


def _resolve_symbol_label(operand: str, symbol_by_addr: Dict[str, str]) -> Tuple[str, str]:
    """Return (symbolic_tag, absolute_address) pair for dual-line LAD annotation."""
    clean = operand.strip().strip('"')
    up = re.sub(r"\s+", "", clean).upper()
    if up in symbol_by_addr:
        return symbol_by_addr[up], clean
    # Check if operand itself is already symbolic (quoted or non-address identifier)
    if operand.strip().startswith('"') or not re.match(r"^(?:[IQM]|PI|PQ|DB\d+\.DB|T|C|L)\d", up):
        return clean, ""
    return "", clean


class _LADVectorRenderer:
    """Recursive bounding-box layout & vector PDF renderer for Siemens LAD networks."""

    CONTACT_W = 86.0
    CONTACT_H = 38.0
    CMP_W = 104.0
    CMP_H = 48.0
    SERIES_GAP = 14.0
    BRANCH_GAP = 10.0

    def __init__(self, symbol_by_addr: Dict[str, str]) -> None:
        self.symbol_by_addr = symbol_by_addr

    def measure_ast(self, node: Any) -> Tuple[float, float]:
        if node is None or _lad is None:
            return (40.0, self.CONTACT_H)
        if isinstance(node, (_lad.ContactNode, _lad.EdgeNode)):
            return (self.CONTACT_W, self.CONTACT_H)
        if isinstance(node, _lad.ComparisonNode):
            return (self.CMP_W, self.CMP_H)
        if isinstance(node, _lad.AndNode):
            if not node.children:
                return (40.0, self.CONTACT_H)
            widths = []
            heights = []
            for ch in node.children:
                w, h = self.measure_ast(ch)
                widths.append(w)
                heights.append(h)
            return (sum(widths) + self.SERIES_GAP * max(0, len(widths) - 1), max(heights))
        if isinstance(node, _lad.OrNode):
            if not node.branches:
                return (40.0, self.CONTACT_H)
            widths = []
            heights = []
            for br in node.branches:
                w, h = self.measure_ast(br)
                widths.append(w)
                heights.append(h)
            return (max(widths) + 28.0, sum(heights) + self.BRANCH_GAP * max(0, len(heights) - 1))
        return (self.CONTACT_W, self.CONTACT_H)

    def _draw_contact(self, pg: _PDFPage, x: float, cy: float, w: float, operand: str, *, negated: bool = False, edge: str = "") -> None:
        mid = x + w / 2.0
        gap = 7.0
        bar_h = 13.0
        # Horizontal lead-in & lead-out wires
        pg.line(x, cy, mid - gap, cy, color=CLR_INK, width=1.1)
        pg.line(mid + gap, cy, x + w, cy, color=CLR_INK, width=1.1)
        # Contact parallel vertical bars
        pg.line(mid - gap, cy - bar_h / 2.0, mid - gap, cy + bar_h / 2.0, color=CLR_INK, width=1.5)
        pg.line(mid + gap, cy - bar_h / 2.0, mid + gap, cy + bar_h / 2.0, color=CLR_INK, width=1.5)
        if negated:
            pg.line(mid - gap + 1.5, cy - bar_h / 2.0 + 1.0, mid + gap - 1.5, cy + bar_h / 2.0 - 1.0, color=CLR_INK, width=1.2)
        if edge:
            pg.text(mid, cy - 3.0, edge, font="F2", size=8.0, color=CLR_TEAL, align="center")

        sym, addr = _resolve_symbol_label(operand, self.symbol_by_addr)
        if sym:
            pg.text(mid, cy + bar_h / 2.0 + 4.5, _truncate_text(sym, w - 2.0, 6.8), font="F2", size=6.8, color=CLR_BLUE, align="center")
        if addr:
            pg.text(mid, cy - bar_h / 2.0 - 8.5, _truncate_text(addr, w - 2.0, 6.6, mono=True), font="F3", size=6.6, color=CLR_INK, align="center")
        elif sym and not addr:
            pass

    def _draw_comparison(self, pg: _PDFPage, x: float, cy: float, w: float, node: Any) -> None:
        bw = w - 16.0
        bh = 34.0
        bx = x + 8.0
        by = cy - bh / 2.0
        pg.line(x, cy, bx, cy, color=CLR_INK, width=1.1)
        pg.line(bx + bw, cy, x + w, cy, color=CLR_INK, width=1.1)
        pg.rect(bx, by, bw, bh, fill=CLR_BOX_BG, stroke=CLR_TEAL, line_width=1.0)
        pg.rect(bx, by + bh - 11.0, bw, 11.0, fill=CLR_TEAL)
        pg.text(bx + bw / 2.0, by + bh - 8.5, f"CMP {node.cmp_op}", font="F2", size=6.8, color=CLR_WHITE, align="center")
        pg.text(bx + 4.0, by + 13.0, _truncate_text(f"IN1: {node.arg1}", bw - 8.0, 6.3, mono=True), font="F3", size=6.3, color=CLR_INK)
        pg.text(bx + 4.0, by + 4.0, _truncate_text(f"IN2: {node.arg2}", bw - 8.0, 6.3, mono=True), font="F3", size=6.3, color=CLR_INK)

    def draw_ast(self, pg: _PDFPage, node: Any, x: float, cy: float, avail_w: float, scale_x: float = 1.0) -> float:
        """Draw AST rooted at (x, cy) and return final x coordinate."""
        if node is None or _lad is None:
            pg.line(x, cy, x + avail_w, cy, color=CLR_INK, width=1.1)
            return x + avail_w

        if isinstance(node, _lad.ContactNode):
            w = self.CONTACT_W * scale_x
            self._draw_contact(pg, x, cy, w, node.operand, negated=node.negated)
            return x + w

        if isinstance(node, _lad.EdgeNode):
            w = self.CONTACT_W * scale_x
            self._draw_contact(pg, x, cy, w, node.operand, negated=node.negated, edge="P" if node.op == "FP" else "N")
            return x + w

        if isinstance(node, _lad.ComparisonNode):
            w = self.CMP_W * scale_x
            self._draw_comparison(pg, x, cy, w, node)
            return x + w

        if isinstance(node, _lad.AndNode):
            cur_x = x
            gap = self.SERIES_GAP * scale_x
            for idx, ch in enumerate(node.children):
                if idx > 0:
                    pg.line(cur_x, cy, cur_x + gap, cy, color=CLR_INK, width=1.1)
                    cur_x += gap
                cw, _ = self.measure_ast(ch)
                cur_x = self.draw_ast(pg, ch, cur_x, cy, cw * scale_x, scale_x=scale_x)
            return cur_x

        if isinstance(node, _lad.OrNode):
            branch_dims = [self.measure_ast(br) for br in node.branches]
            max_bw = max((d[0] for d in branch_dims), default=self.CONTACT_W) * scale_x
            total_h = sum(d[1] for d in branch_dims) + self.BRANCH_GAP * max(0, len(branch_dims) - 1)
            left_rail_x = x + 10.0 * scale_x
            right_rail_x = left_rail_x + max_bw + 8.0 * scale_x
            # Lead-in to left branch bus
            pg.line(x, cy, left_rail_x, cy, color=CLR_INK, width=1.1)
            branch_cys: List[float] = []
            top_y = cy + total_h / 2.0
            for (bw, bh), br in zip(branch_dims, node.branches):
                b_cy = top_y - bh / 2.0
                branch_cys.append(b_cy)
                pg.line(left_rail_x, b_cy, left_rail_x + 4.0 * scale_x, b_cy, color=CLR_INK, width=1.1)
                end_x = self.draw_ast(pg, br, left_rail_x + 4.0 * scale_x, b_cy, bw * scale_x, scale_x=scale_x)
                pg.line(end_x, b_cy, right_rail_x, b_cy, color=CLR_INK, width=1.1)
                top_y -= (bh + self.BRANCH_GAP)
            if len(branch_cys) >= 2:
                pg.line(left_rail_x, min(branch_cys), left_rail_x, max(branch_cys), color=CLR_INK, width=1.2)
                pg.line(right_rail_x, min(branch_cys), right_rail_x, max(branch_cys), color=CLR_INK, width=1.2)
                pg.circle(left_rail_x, cy, 1.8, fill=CLR_INK)
                pg.circle(right_rail_x, cy, 1.8, fill=CLR_INK)
            end_out = right_rail_x + 10.0 * scale_x
            pg.line(right_rail_x, cy, end_out, cy, color=CLR_INK, width=1.1)
            return end_out

        return x

    def _draw_coil(self, pg: _PDFPage, cx: float, cy: float, term: _LADTerminal, right_rail_x: float) -> float:
        """Draw authentic rounded Bezier coil --( )-- / --(S)-- / --(R)-- and return its left wire x."""
        r_x = 9.0
        r_y = 9.5
        # Left parenthesis arc
        pg.bezier_arc(
            cx - r_x + 2.0, cy + r_y,
            cx - r_x - 3.0, cy + r_y * 0.45,
            cx - r_x - 3.0, cy - r_y * 0.45,
            cx - r_x + 2.0, cy - r_y,
            color=CLR_INK,
            width=1.4,
        )
        # Right parenthesis arc
        pg.bezier_arc(
            cx + r_x - 2.0, cy + r_y,
            cx + r_x + 3.0, cy + r_y * 0.45,
            cx + r_x + 3.0, cy - r_y * 0.45,
            cx + r_x - 2.0, cy - r_y,
            color=CLR_INK,
            width=1.4,
        )
        if term.label:
            pg.text(cx, cy - 3.0, term.label, font="F2", size=8.5, color=CLR_RED if term.kind == "RESET" else CLR_TEAL, align="center")
        pg.line(cx + r_x + 1.0, cy, right_rail_x, cy, color=CLR_INK, width=1.1)

        sym, addr = _resolve_symbol_label(term.operand, self.symbol_by_addr)
        if sym:
            pg.text(cx, cy + r_y + 4.5, _truncate_text(sym, 110.0, 7.0), font="F2", size=7.0, color=CLR_BLUE, align="center")
        if addr:
            pg.text(cx, cy - r_y - 9.0, _truncate_text(addr, 110.0, 6.8, mono=True), font="F3", size=6.8, color=CLR_INK, align="center")
        return cx - r_x - 1.0

    def _draw_function_box(self, pg: _PDFPage, bx: float, cy: float, bw: float, term: _LADTerminal, right_rail_x: float) -> Tuple[float, float]:
        pins = term.pins or [("OUT", term.operand)]
        bh = max(38.0, 18.0 + len(pins) * 11.0)
        by = cy - bh / 2.0
        header_clr = CLR_AMBER if term.kind == "STL_BOX" else CLR_TEAL
        pg.rect(bx, by, bw, bh, fill=CLR_BOX_BG, stroke=header_clr, line_width=1.1)
        pg.rect(bx, by + bh - 13.0, bw, 13.0, fill=header_clr)
        pg.text(bx + bw / 2.0, by + bh - 9.8, _truncate_text(term.label, bw - 8.0, 7.2), font="F2", size=7.2, color=CLR_WHITE, align="center")
        py = by + bh - 23.0
        for p_name, p_val in pins:
            sym, addr = _resolve_symbol_label(p_val, self.symbol_by_addr)
            disp = f"{sym} ({addr})" if (sym and addr) else (sym or addr or p_val)
            pg.text(bx + 5.0, py, _truncate_text(f"{p_name}:", 34.0, 6.6, mono=True), font="F4", size=6.6, color=CLR_TEAL)
            pg.text(bx + 34.0, py, _truncate_text(disp, bw - 40.0, 6.6, mono=True), font="F3", size=6.6, color=CLR_INK)
            py -= 10.8
        # Output wire to right power rail
        pg.line(bx + bw, cy, right_rail_x, cy, color=CLR_INK, width=1.1)
        if term.operand and term.kind not in ("STL_BOX",):
            sym, addr = _resolve_symbol_label(term.operand, self.symbol_by_addr)
            if sym:
                pg.text(bx + bw / 2.0, by + bh + 4.0, _truncate_text(sym, bw, 7.0), font="F2", size=7.0, color=CLR_BLUE, align="center")
        return bx, bh

    def render_network(self, builder: PDFDocumentBuilder, net: _LADNetworkModel) -> None:
        ast_w, ast_h = self.measure_ast(net.condition_ast)
        term_box_h = 0.0
        for t in net.terminals:
            if t.kind in ("COIL", "SET", "RESET"):
                term_box_h += 42.0
            else:
                term_box_h += max(44.0, 22.0 + len(t.pins or [1]) * 11.0)
        rung_h = max(ast_h + 26.0, term_box_h + 18.0, 64.0)
        header_h = 22.0 + (11.0 if net.comment else 0.0)
        total_block_h = header_h + rung_h + 14.0

        builder.ensure_space(total_block_h, size=A4_LANDSCAPE, section_title=builder.page.section_title)
        pg = builder.page
        x_left = builder.margin_x
        w_full = builder.content_width
        top_y = builder.cursor_y

        # Network frame & header band
        pg.rect(x_left, top_y - header_h - rung_h, w_full, header_h + rung_h, fill=CLR_WHITE, stroke=CLR_BORDER, line_width=0.7)
        pg.rect(x_left, top_y - header_h, w_full, header_h, fill=CLR_ZEBRA, stroke=CLR_BORDER, line_width=0.5)
        badge_txt = "PURE LAD" if net.converted_pure_lad else "LAD/STL"
        pg.text(x_left + 8.0, top_y - 14.0, _truncate_text(f"Network {net.index}: {net.title}", w_full - 90.0, 8.8), font="F2", size=8.8, color=CLR_INK)
        pg.text(x_left + w_full - 8.0, top_y - 13.5, badge_txt, font="F2", size=7.0, color=CLR_TEAL, align="right")
        if net.comment:
            pg.text(x_left + 8.0, top_y - 25.0, _truncate_text(f"// {net.comment}", w_full - 16.0, 7.2), font="F1", size=7.2, color=CLR_MUTED)

        # Power Rails (Left & Right vertical buses)
        rail_left = x_left + 14.0
        rail_right = x_left + w_full - 14.0
        rung_top = top_y - header_h - 6.0
        rung_bot = top_y - header_h - rung_h + 6.0
        cy = (rung_top + rung_bot) / 2.0

        pg.line(rail_left, rung_top, rail_left, rung_bot, color=CLR_INK, width=2.2)
        pg.line(rail_right, rung_top, rail_right, rung_bot, color=CLR_INK, width=2.2)

        # Allocate width between Condition AST (left/center) and Terminal(s) (right)
        is_box_term = any(t.kind not in ("COIL", "SET", "RESET") for t in net.terminals)
        term_zone_w = 185.0 if is_box_term else 120.0
        cond_zone_w = max(120.0, (rail_right - rail_left) - term_zone_w - 28.0)
        scale_x = min(1.0, cond_zone_w / max(ast_w, 1.0))

        # Draw left lead wire + Boolean Contact Graph AST
        start_x = rail_left + 12.0
        pg.line(rail_left, cy, start_x, cy, color=CLR_INK, width=1.1)
        if net.condition_ast is not None:
            ast_end_x = self.draw_ast(pg, net.condition_ast, start_x, cy, ast_w * scale_x, scale_x=scale_x)
        else:
            ast_end_x = start_x + 40.0
            pg.line(start_x, cy, ast_end_x, cy, color=CLR_INK, width=1.1)

        # Draw Terminal Output(s) on the right side
        if len(net.terminals) == 1:
            term = net.terminals[0]
            if term.kind in ("COIL", "SET", "RESET"):
                coil_cx = rail_right - 56.0
                coil_left = self._draw_coil(pg, coil_cx, cy, term, rail_right)
                pg.line(ast_end_x, cy, coil_left, cy, color=CLR_INK, width=1.1)
            else:
                bx = rail_right - term_zone_w + 10.0
                bw = term_zone_w - 26.0
                box_left, _ = self._draw_function_box(pg, bx, cy, bw, term, rail_right)
                pg.line(ast_end_x, cy, box_left, cy, color=CLR_INK, width=1.1)
        else:
            # Parallel terminal branch rail on right
            split_x = rail_right - term_zone_w - 10.0
            pg.line(ast_end_x, cy, split_x, cy, color=CLR_INK, width=1.1)
            pg.circle(split_x, cy, 1.8, fill=CLR_INK)
            n_t = len(net.terminals)
            step_y = (rung_top - rung_bot - 14.0) / float(n_t)
            t_cys: List[float] = []
            for idx, term in enumerate(net.terminals):
                t_cy = rung_top - 7.0 - step_y * (idx + 0.5)
                t_cys.append(t_cy)
                if term.kind in ("COIL", "SET", "RESET"):
                    coil_cx = rail_right - 56.0
                    coil_left = self._draw_coil(pg, coil_cx, t_cy, term, rail_right)
                    pg.line(split_x, t_cy, coil_left, t_cy, color=CLR_INK, width=1.1)
                else:
                    bx = rail_right - term_zone_w + 10.0
                    bw = term_zone_w - 26.0
                    box_left, _ = self._draw_function_box(pg, bx, t_cy, bw, term, rail_right)
                    pg.line(split_x, t_cy, box_left, t_cy, color=CLR_INK, width=1.1)
            if len(t_cys) >= 2:
                pg.line(split_x, min(t_cys), split_x, max(t_cys), color=CLR_INK, width=1.2)

        builder.cursor_y = top_y - header_h - rung_h - 10.0


# ============================================================================
# 3. PLC PROGRAM PARSERS (BLOCK INTERFACES, DB/UDT OFFSETS, SYMBOLS, CALL GRAPH)
# ============================================================================

_BLOCK_KIND_RE = re.compile(
    r"(?im)^\s*(ORGANIZATION_BLOCK|FUNCTION_BLOCK|FUNCTION|DATA_BLOCK|TYPE)\s+([A-Za-z0-9_\" ]+?)(?:\s*:\s*([A-Za-z0-9_]+))?\s*$"
)
_VAR_SECTION_RE = re.compile(r"(?im)^\s*(VAR_INPUT|VAR_OUTPUT|VAR_IN_OUT|VAR_TEMP|VAR)\b(.*?)^\s*END_VAR\b", re.DOTALL)
_VAR_DECL_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z0-9_\[\]\.\s]+?)(?:\s*:=\s*([^;]+))?\s*;(?:\s*//\s*(.*))?$"
)
_STRUCT_RE = re.compile(r"(?is)\bSTRUCT\b(.*?)\bEND_STRUCT\b")
_CALL_RE = re.compile(r"(?im)^\s*(?:CALL|UC|CC)\s+([A-Za-z0-9_\"\.]+(?:\s*,\s*[A-Za-z0-9_\"\.]+)?)")
_GRAPH_STEP_RE = re.compile(r"(?im)^\s*(INITIAL_STEP|STEP)\s+([A-Za-z0-9_]+)")
_GRAPH_TRANS_RE = re.compile(r"(?im)^\s*TRANSITION\s+([A-Za-z0-9_]+)?\s*(?:FROM\s+([A-Za-z0-9_]+)\s+TO\s+([A-Za-z0-9_]+))?")


def detect_block_language(block_name: str, source: str) -> str:
    up = source.upper()
    bup = block_name.upper()
    if bup.startswith("DB") or "DATA_BLOCK" in up:
        return "DB"
    if bup.startswith("UDT") or re.search(r"(?im)^\s*TYPE\s+UDT", source):
        return "UDT"
    if "INITIAL_STEP" in up and "END_STEP" in up:
        return "GRAPH"
    if any(tok in up for tok in ("END_IF;", "END_FOR;", "END_WHILE;", "END_CASE;", "ELSIF ")) or (":=" in source and "NETWORK" not in up):
        return "SCL"
    if "BLD 100" in up or "BLD 101" in up or "NETWORK" in up:
        return "LAD/AWL"
    return "STL/AWL"


def extract_block_local_variables(block_name: str, source: str) -> List[Dict[str, str]]:
    """Extract VAR_INPUT / VAR_OUTPUT / VAR_IN_OUT / VAR / VAR_TEMP declarations from any block."""
    rows: List[Dict[str, str]] = []
    for m in _VAR_SECTION_RE.finditer(source):
        scope = m.group(1).upper()
        body = m.group(2)
        for line in body.splitlines():
            dm = _VAR_DECL_RE.match(line)
            if not dm:
                continue
            rows.append({
                "block": block_name,
                "scope": scope,
                "name": dm.group(1).strip(),
                "data_type": re.sub(r"\s+", " ", dm.group(2).strip()).upper(),
                "initial": (dm.group(3) or "").strip(),
                "comment": (dm.group(4) or "").strip(),
            })
    return rows


def extract_db_or_udt_layout(block_name: str, source: str) -> List[Dict[str, Any]]:
    """Parse STRUCT fields in a DB or UDT and compute exact Siemens S7 byte.bit offsets."""
    m = _STRUCT_RE.search(source)
    if not m:
        return []
    body = m.group(1)
    fields_spec: List[Dict[str, Any]] = []
    for line in body.splitlines():
        dm = _VAR_DECL_RE.match(line)
        if not dm:
            continue
        fields_spec.append({
            "name": dm.group(1).strip(),
            "type": re.sub(r"\s+", " ", dm.group(2).strip()).upper(),
            "initial": (dm.group(3) or "").strip(),
            "comment": (dm.group(4) or "").strip(),
        })
    if not fields_spec:
        return []
    try:
        layout = compute_s7_struct_layout(fields_spec)
        items = layout.get("layout") or layout.get("fields") or []
        out: List[Dict[str, Any]] = []
        for item, raw_f in zip(items, fields_spec):
            out.append({
                "block": block_name,
                "offset": item.get("offset") or f"{item.get('byte_offset', 0)}.{item.get('bit_offset', 0)}",
                "name": item.get("name", raw_f["name"]),
                "data_type": item.get("type", raw_f["type"]),
                "size_bytes": item.get("size_bytes", ""),
                "initial": raw_f.get("initial", ""),
                "comment": raw_f.get("comment", ""),
            })
        return out
    except Exception:
        return [
            {
                "block": block_name,
                "offset": "-",
                "name": f["name"],
                "data_type": f["type"],
                "size_bytes": "",
                "initial": f["initial"],
                "comment": f["comment"],
            }
            for f in fields_spec
        ]


def normalize_symbols(raw_symbols: Any) -> List[Dict[str, str]]:
    """Normalize symbol tables from list-of-dicts or mapping into canonical sorted rows."""
    rows: List[Dict[str, str]] = []
    if isinstance(raw_symbols, dict):
        for k, v in raw_symbols.items():
            if isinstance(v, dict):
                rows.append({
                    "symbol": str(v.get("symbol") or v.get("name") or k),
                    "address": str(v.get("address") or ""),
                    "data_type": str(v.get("data_type") or v.get("type") or ""),
                    "comment": str(v.get("comment") or ""),
                })
            else:
                rows.append({"symbol": str(k), "address": str(v), "data_type": "", "comment": ""})
    elif isinstance(raw_symbols, list):
        for item in raw_symbols:
            if not isinstance(item, dict):
                continue
            rows.append({
                "symbol": str(item.get("symbol") or item.get("name") or ""),
                "address": str(item.get("address") or ""),
                "data_type": str(item.get("data_type") or item.get("type") or ""),
                "comment": str(item.get("comment") or ""),
            })
    # Deduplicate by (symbol, address)
    seen = set()
    uniq: List[Dict[str, str]] = []
    for r in rows:
        key = (r["symbol"].upper(), r["address"].upper())
        if key not in seen and (r["symbol"] or r["address"]):
            seen.add(key)
            uniq.append(r)
    uniq.sort(key=lambda r: (r["address"].upper(), r["symbol"].upper()))
    return uniq


def extract_call_graph(blocks: Dict[str, str]) -> List[Dict[str, str]]:
    edges: List[Dict[str, str]] = []
    for bname, src in sorted(blocks.items()):
        for m in _CALL_RE.finditer(src):
            callee = m.group(1).strip()
            edges.append({"caller": bname, "callee": callee})
    return edges


# ============================================================================
# 4. CONFINED PDF DOCUMENT STORE (BACKS s7://documents/{doc_id}.pdf)
# ============================================================================

class PDFDocumentStore:
    """Path-confined disk store for generated engineering documentation PDFs."""

    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _meta_path(self, doc_id: str) -> Path:
        if not DOC_ID_RE.match(doc_id):
            raise ValueError(f"Invalid doc_id '{doc_id}'. Expected format: doc_<12hex>.")
        p = (self.root / f"{doc_id}.meta.json").resolve()
        if p.parent != self.root:
            raise ValueError("Path traversal blocked in PDFDocumentStore.")
        return p

    def _pdf_store_path(self, doc_id: str) -> Path:
        if not DOC_ID_RE.match(doc_id):
            raise ValueError(f"Invalid doc_id '{doc_id}'. Expected format: doc_<12hex>.")
        p = (self.root / f"{doc_id}.pdf").resolve()
        if p.parent != self.root:
            raise ValueError("Path traversal blocked in PDFDocumentStore.")
        return p

    def save_pdf(
        self,
        pdf_bytes: bytes,
        *,
        project_name: str,
        page_count: int,
        sections: Sequence[str],
        output_path: Optional[Path] = None,
        project_fingerprint: str = "",
    ) -> Dict[str, Any]:
        sha = hashlib.sha256(pdf_bytes).hexdigest()
        doc_id = f"doc_{sha[:12]}"
        canonical_pdf = self._pdf_store_path(doc_id)
        canonical_pdf.write_bytes(pdf_bytes)

        saved_path = canonical_pdf
        if output_path is not None:
            target = Path(output_path).expanduser().resolve()
            if target.suffix.lower() != ".pdf":
                safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", project_name).strip("_") or "plc_documentation"
                target.mkdir(parents=True, exist_ok=True)
                target = target / f"{safe}_documentation.pdf"
            else:
                if target.is_dir():
                    raise ValueError(f"Output PDF path '{target}' is an existing directory.")
                target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(pdf_bytes)
            saved_path = target

        meta = {
            "doc_id": doc_id,
            "resource_uri": f"s7://documents/{doc_id}.pdf",
            "mime_type": "application/pdf",
            "project_name": project_name,
            "project_fingerprint": project_fingerprint,
            "pdf_path": str(saved_path),
            "store_pdf_path": str(canonical_pdf),
            "size_bytes": len(pdf_bytes),
            "page_count": page_count,
            "sha256": sha,
            "sections": list(sections),
            "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        self._meta_path(doc_id).write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta

    def read_pdf_bytes(self, doc_id: str) -> bytes:
        clean_id = doc_id[:-4] if doc_id.lower().endswith(".pdf") else doc_id
        p = self._pdf_store_path(clean_id)
        if not p.is_file():
            raise FileNotFoundError(f"PDF document '{clean_id}' not found in confined document store.")
        return p.read_bytes()

    def get_meta(self, doc_id: str) -> Dict[str, Any]:
        clean_id = doc_id[:-4] if doc_id.lower().endswith(".pdf") else doc_id
        mp = self._meta_path(clean_id)
        if not mp.is_file():
            raise FileNotFoundError(f"PDF metadata for '{clean_id}' not found.")
        return json.loads(mp.read_text(encoding="utf-8"))

    def list_documents(self, limit: int = 20) -> List[Dict[str, Any]]:
        metas = sorted(self.root.glob("doc_*.meta.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        out: List[Dict[str, Any]] = []
        for mp in metas[: max(1, min(limit, 100))]:
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                out.append({
                    "doc_id": m.get("doc_id"),
                    "project": m.get("project_name"),
                    "pages": m.get("page_count"),
                    "bytes": m.get("size_bytes"),
                    "uri": m.get("resource_uri"),
                })
            except Exception:
                continue
        return out


# ============================================================================
# 5. FULL PLC ENGINEERING DOSSIER RENDERER
# ============================================================================

def _redact_secrets(obj: Any) -> Any:
    """Recursively strip any accidental private key or HMAC secret values before PDF rendering."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(bad in kl for bad in ("private_key", "signing_key", "hmac_key", "password", "secret", "token")):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = _redact_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_redact_secrets(x) for x in obj]
    return obj


def generate_plc_documentation_pdf(
    *,
    project_name: str,
    blocks: Optional[Dict[str, str]] = None,
    symbols: Any = None,
    plc_family: str = "S7-300",
    author: str = "SIMATIC7-MCP Engineering Agent",
    revision: str = "Rev 1.0",
    hw_validation: Optional[Dict[str, Any]] = None,
    io_contract: Optional[Dict[str, Any]] = None,
    build_report: Optional[Dict[str, Any]] = None,
    static_audit: Optional[Dict[str, Any]] = None,
    fat_certificate: Optional[Dict[str, Any]] = None,
    safety_summary: Optional[Dict[str, Any]] = None,
    audit_chain: Optional[Dict[str, Any]] = None,
    transactions: Optional[List[Dict[str, Any]]] = None,
    sections: Optional[Sequence[str]] = None,
    document_store: Optional[PDFDocumentStore] = None,
    output_path: Optional[Path] = None,
    include_base64: bool = False,
    max_base64_bytes: int = 262144,
) -> Dict[str, Any]:
    """Compile a full Siemens PLC engineering dossier into a vector PDF 1.4 document."""
    active_sections = [s.strip().lower() for s in (sections or DEFAULT_SECTIONS) if s and s.strip()]
    eff_blocks: Dict[str, str] = {str(k): str(v) for k, v in (blocks or {}).items() if v is not None}
    norm_symbols = normalize_symbols(symbols)
    symbol_by_addr: Dict[str, str] = {}
    for srow in norm_symbols:
        addr_key = re.sub(r"\s+", "", srow["address"]).upper()
        if addr_key and srow["symbol"]:
            symbol_by_addr[addr_key] = srow["symbol"]

    # Classify blocks & extract interfaces, DB/UDT layouts, call graph, and cross-references
    block_meta: List[Dict[str, Any]] = []
    local_vars: List[Dict[str, str]] = []
    db_layouts: Dict[str, List[Dict[str, Any]]] = {}
    lad_blocks: List[Tuple[str, List[_LADNetworkModel]]] = []
    scl_graph_blocks: List[Tuple[str, str, str]] = []
    audited_networks = 0
    pure_lad_networks = 0
    stl_fallback_networks = 0
    stl_fallback_blocks: List[Dict[str, Any]] = []

    for bname, src in sorted(eff_blocks.items()):
        lang = detect_block_language(bname, src)
        bhash = compute_content_hash(lang.lower(), src)
        block_meta.append({
            "block": bname,
            "language": lang,
            "lines": len(src.splitlines()),
            "sha256": bhash[:16],
        })
        lvars = extract_block_local_variables(bname, src)
        local_vars.extend(lvars)
        if lang in ("DB", "UDT"):
            fields_list = extract_db_or_udt_layout(bname, src)
            db_layouts[bname] = fields_list
        elif lang in ("SCL", "GRAPH"):
            scl_graph_blocks.append((bname, lang, src))
        else:
            if _lad is not None and hasattr(_lad, "audit_lad_renderability"):
                try:
                    blk_audit = _lad.audit_lad_renderability(src, block_name=bname)
                    audited_networks += int(blk_audit.get("total_networks", 0))
                    pure_lad_networks += int(blk_audit.get("pure_lad_networks", 0))
                    fb_cnt = int(blk_audit.get("stl_fallback_networks", 0))
                    stl_fallback_networks += fb_cnt
                    if fb_cnt > 0:
                        rules_hit = sorted({
                            r
                            for d in (blk_audit.get("fallback_details") or [])
                            for r in (d.get("rules") or [])
                        })
                        stl_fallback_blocks.append({
                            "block": bname,
                            "stl_fallback_networks": fb_cnt,
                            "lad_render_ratio_pct": float(blk_audit.get("lad_render_ratio_pct", 0.0)),
                            "rules": rules_hit,
                        })
                except Exception as exc:
                    logger.warning("LAD renderability audit failed for %s: %s", bname, exc)
            nets = parse_block_for_lad_diagrams(bname, src)
            if nets:
                lad_blocks.append((bname, nets))
            else:
                scl_graph_blocks.append((bname, lang, src))

    total_lad_networks = sum(len(nets) for _, nets in lad_blocks)
    lad_render_ratio_pct = 100.0 if audited_networks == 0 else round((pure_lad_networks / audited_networks) * 100.0, 1)
    call_edges = extract_call_graph(eff_blocks)

    # Run static safety & cross-reference analysis automatically if not supplied
    eff_static = _redact_secrets(static_audit) if static_audit else None
    xref_map: Dict[str, Any] = {}
    if eff_static is None and eff_blocks:
        try:
            blks_spec = [
                {
                    "name": bname,
                    "language": (
                        "AWL"
                        if detect_block_language(bname, src) in ("LAD/AWL", "STL/AWL")
                        else detect_block_language(bname, src)
                    ),
                    "source": src,
                }
                for bname, src in sorted(eff_blocks.items())
            ]
            sym_tuples = {
                srow["symbol"]: (srow["address"], srow.get("data_type") or None)
                for srow in norm_symbols
                if srow.get("symbol") and srow.get("address")
            }
            audit_rep, computed_xref = analyze_static_safety_and_xref(blks_spec, sym_tuples, cpu_family=plc_family)
            eff_static = {
                **audit_rep,
                "hazards": audit_rep.get("findings") or [],
                "cross_reference": computed_xref,
            }
            xref_map = computed_xref if isinstance(computed_xref, dict) else {}
        except Exception:
            eff_static = {"ok": True, "hazards": [], "findings": [], "cross_reference": {}}
            xref_map = {}
    elif isinstance(eff_static, dict):
        if "hazards" not in eff_static and "findings" in eff_static:
            eff_static["hazards"] = eff_static["findings"]
        raw_xref = eff_static.get("cross_reference")
        if isinstance(raw_xref, dict):
            xref_map = raw_xref

    # Compute deterministic project fingerprint
    fp = (build_report or {}).get("project_fingerprint") or ""
    if not fp:
        h = hashlib.sha256()
        for bname, src in sorted(eff_blocks.items()):
            h.update(bname.encode("utf-8"))
            h.update(b"\x00")
            h.update(src.encode("utf-8"))
        fp = f"s7proj:sha256:{h.hexdigest()[:24]}"

    generated_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    safe_hw = _redact_secrets(hw_validation) if hw_validation else None
    safe_io = _redact_secrets(io_contract) if io_contract else None
    safe_fat = _redact_secrets(fat_certificate) if fat_certificate else None
    safe_safety = _redact_secrets(safety_summary) if safety_summary else None
    safe_audit = _redact_secrets(audit_chain) if audit_chain else None
    safe_txs = _redact_secrets(transactions or [])

    builder = PDFDocumentBuilder(
        title=f"{project_name} - Siemens PLC Engineering Documentation",
        project_name=project_name,
        fingerprint=fp,
        generated_utc=generated_utc,
        author=author,
    )

    # ------------------------------------------------------------------
    # COVER PAGE
    # ------------------------------------------------------------------
    if "cover" in active_sections:
        pg = builder.new_page(size=A4_PORTRAIT, section_title="Cover", is_cover=True)
        # Top industrial Petrol Teal banner
        pg.rect(0.0, pg.height - 150.0, pg.width, 150.0, fill=CLR_TEAL)
        pg.rect(0.0, pg.height - 156.0, pg.width, 6.0, fill=CLR_INK)
        pg.text(42.0, pg.height - 54.0, "SIEMENS SIMATIC PLC ENGINEERING DOCUMENTATION", font="F2", size=10.5, color=CLR_TEAL_LIGHT)
        pg.text(42.0, pg.height - 92.0, _truncate_text(project_name, pg.width - 84.0, 24.0), font="F2", size=24.0, color=CLR_WHITE)
        pg.text(42.0, pg.height - 122.0, f"Target Controller: {plc_family}   |   {revision}   |   Generated by {author}", font="F1", size=10.0, color=CLR_TEAL_LIGHT)

        # KPI Summary Cards
        card_y = pg.height - 245.0
        card_h = 62.0
        kpis = [
            ("PLC BLOCKS", str(len(eff_blocks)), CLR_TEAL),
            ("LAD NETWORKS", str(total_lad_networks), CLR_BLUE),
            ("SYMBOLS & VARS", str(len(norm_symbols) + len(local_vars)), CLR_INK),
            ("DATA BLOCKS", str(len(db_layouts)), CLR_TEAL),
        ]
        card_gap = 10.0
        card_w = (pg.width - 84.0 - card_gap * 3) / 4.0
        for idx, (lbl, val, clr) in enumerate(kpis):
            cx = 42.0 + idx * (card_w + card_gap)
            pg.rect(cx, card_y, card_w, card_h, fill=CLR_ZEBRA, stroke=CLR_BORDER, line_width=0.7)
            pg.rect(cx, card_y + card_h - 4.0, card_w, 4.0, fill=clr)
            pg.text(cx + 10.0, card_y + 42.0, lbl, font="F2", size=7.2, color=CLR_MUTED)
            pg.text(cx + 10.0, card_y + 16.0, val, font="F2", size=20.0, color=clr)

        # Metadata & Governance Block
        builder.cursor_y = card_y - 24.0
        builder.margin_x = 42.0
        fat_status = str((safe_fat or {}).get("gate_status") or "NOT_RUN")
        hazards_cnt = len((eff_static or {}).get("hazards") or [])
        audit_ok = "VERIFIED" if (safe_audit or {}).get("valid") else ("NOT_RUN" if safe_audit is None else "TAMPERED")
        builder.draw_kv_grid([
            ("Project Name", project_name),
            ("PLC Family", plc_family),
            ("Fingerprint", fp),
            ("Generated (UTC)", generated_utc[:19] + "Z"),
            ("FAT Gate", fat_status),
            ("Static Hazards", str(hazards_cnt)),
            ("Audit Chain", audit_ok),
            ("Revision", revision),
        ], cols=2)

        # Block Inventory Summary on Cover
        builder.cursor_y -= 8.0
        builder.draw_subheading("Program Block Inventory")
        inv_rows = [[m["block"], m["language"], m["lines"], m["sha256"]] for m in block_meta[:18]]
        builder.draw_table(
            ["Block", "Language", "Lines", "SHA-256 (Prefix)"],
            inv_rows,
            [0.28, 0.22, 0.16, 0.34],
            mono_cols=(0, 2, 3),
            empty_message="No PLC source blocks supplied in this snapshot.",
        )
        builder.margin_x = 36.0

    # Reserve TOC page placeholder (filled in once all section page numbers are known!)
    toc_page_idx: Optional[int] = None
    if "toc" in active_sections:
        builder.new_page(size=A4_PORTRAIT, section_title="Table of Contents")
        toc_page_idx = len(builder.pages) - 1

    # ------------------------------------------------------------------
    # SECTION 1: HARDWARE CONFIGURATION & I/O MAP
    # ------------------------------------------------------------------
    if "hardware" in active_sections:
        builder.draw_section_header(
            "1. Hardware Configuration & I/O Address Map",
            "Siemens rack topology, MLFB module order numbers, CPU properties, backplane power budget, and I/O contract verification.",
        )
        if safe_hw:
            cpu_props = safe_hw.get("cpu_properties") or {}
            pwr = safe_hw.get("power_summary") or {}
            hw_modules = safe_hw.get("io_address_map") or safe_hw.get("modules") or []
            if not pwr and "total_backplane_ma" in safe_hw:
                pwr = {
                    "backplane_ma": safe_hw.get("total_backplane_ma"),
                    "supply_ma": safe_hw.get("supply_capacity_ma"),
                }
            builder.draw_kv_grid([
                ("Station Name", str(safe_hw.get("station_name") or project_name)),
                ("PLC Family", str(safe_hw.get("plc_family") or plc_family)),
                ("HW Validation", "PASS" if safe_hw.get("valid") else "ISSUES_FOUND"),
                ("Modules", str(safe_hw.get("module_count", len(hw_modules)))),
                ("Power Budget", json.dumps(pwr) if pwr else "N/A"),
                ("CPU Properties", json.dumps(cpu_props) if cpu_props else "N/A"),
            ], cols=2)
            io_rows = [
                [
                    r.get("location") or f"R{r.get('rack', 0)}S{r.get('slot', 0)}",
                    r.get("module") or r.get("short_name") or "",
                    r.get("mlfb") or "",
                    r.get("input_range") or "-",
                    r.get("output_range") or "-",
                ]
                for r in hw_modules
            ]
            builder.draw_subheading("Rack & Distributed I/O Modules")
            builder.draw_table(
                ["Location", "Module", "MLFB Order Number", "Input Range", "Output Range"],
                io_rows,
                [0.14, 0.24, 0.28, 0.17, 0.17],
                mono_cols=(0, 2, 3, 4),
                empty_message="No rack modules enumerated in hardware validation report.",
            )
        else:
            builder.draw_paragraph(
                f"Offline/logic-only documentation snapshot for target family '{plc_family}'. "
                "No STEP 7 hardware station (.cfg) was loaded in memory during export.",
                color=CLR_MUTED,
            )

        if safe_io:
            builder.draw_subheading("Hardware-to-Software I/O Contract Audit")
            builder.draw_kv_grid([
                ("Contract Verdict", "PASS" if safe_io.get("valid") else "FAIL"),
                ("Checked Operands", str(safe_io.get("checked_operand_count", 0))),
                ("Errors", str(len(safe_io.get("errors") or []))),
                ("Warnings", str(len(safe_io.get("warnings") or []))),
            ], cols=2)

    # ------------------------------------------------------------------
    # SECTION 2: GLOBAL SYMBOL TABLE & LOCAL BLOCK VARIABLES
    # ------------------------------------------------------------------
    if "variables" in active_sections:
        builder.draw_section_header(
            "2. Global Symbol Table & Local Block Variables",
            "Complete directory of all global S7 symbols (I/Q/M/PI/PQ/T/C/DB) and per-block VAR_INPUT / VAR_OUTPUT / VAR_IN_OUT / VAR / VAR_TEMP declarations.",
        )
        builder.draw_subheading(f"2.1 Global Symbol Table ({len(norm_symbols)} entries)", bookmark=True)
        sym_rows = [[s["symbol"], s["address"], s["data_type"], s["comment"]] for s in norm_symbols]
        builder.draw_table(
            ["Symbolic Tag Name", "S7 Address", "Data Type", "Engineering Comment"],
            sym_rows,
            [0.27, 0.16, 0.14, 0.43],
            mono_cols=(1, 2),
            empty_message="No global symbols were supplied or discovered in workspace.",
        )

        builder.draw_subheading(f"2.2 Block Local Variable Interfaces ({len(local_vars)} declarations)", bookmark=True)
        lv_rows = [[v["block"], v["scope"], v["name"], v["data_type"], v["initial"], v["comment"]] for v in local_vars]
        builder.draw_table(
            ["Block", "Scope", "Variable", "Type", "Initial", "Comment"],
            lv_rows,
            [0.12, 0.15, 0.21, 0.14, 0.12, 0.26],
            mono_cols=(0, 3, 4),
            empty_message="No VAR_INPUT/VAR_OUTPUT/VAR/VAR_TEMP sections found in program blocks.",
        )

    # ------------------------------------------------------------------
    # SECTION 3: DATA BLOCKS (DB) & UDT MEMORY LAYOUTS
    # ------------------------------------------------------------------
    if "data_blocks" in active_sections:
        builder.draw_section_header(
            "3. Data Blocks (DB) & User-Defined Types (UDT)",
            "Exact Siemens S7 memory layout with byte.bit offsets, IEC 61131-3 types, initial values, and comments.",
        )
        if not db_layouts:
            builder.draw_paragraph("No DATA_BLOCK or UDT definitions present in this project snapshot.", color=CLR_MUTED)
        else:
            for bname, fields_list in sorted(db_layouts.items()):
                builder.draw_subheading(f"{bname} ({len(fields_list)} fields)", bookmark=True)
                f_rows = [
                    [f["offset"], f["name"], f["data_type"], f["size_bytes"], f["initial"], f["comment"]]
                    for f in fields_list
                ]
                builder.draw_table(
                    ["Offset", "Field Name", "Data Type", "Bytes", "Initial", "Comment"],
                    f_rows,
                    [0.11, 0.24, 0.15, 0.08, 0.14, 0.28],
                    mono_cols=(0, 2, 3, 4),
                    empty_message=f"No STRUCT fields parsed inside {bname}.",
                )

    # ------------------------------------------------------------------
    # SECTION 4: CROSS-REFERENCE & CALL GRAPH
    # ------------------------------------------------------------------
    if "cross_reference" in active_sections:
        builder.draw_section_header(
            "4. Operand Cross-Reference Matrix & Block Call Graph",
            "Read/write provenance across all blocks and networks with automatic double-coil detection.",
        )
        xref_rows: List[List[Any]] = []
        for operand, info in sorted(xref_map.items()):
            if not isinstance(info, dict):
                continue
            reads = info.get("reads") or info.get("read_locations") or []
            writes = info.get("writes") or info.get("write_locations") or []
            sym_lbl = symbol_by_addr.get(re.sub(r"\s+", "", str(operand)).upper(), "")
            status = "DOUBLE COIL" if len(writes) > 1 else ("WRITE" if writes else "READ")
            xref_rows.append([
                str(operand),
                sym_lbl,
                f"{len(reads)} ({', '.join(str(x) for x in reads[:3])})" if reads else "0",
                f"{len(writes)} ({', '.join(str(x) for x in writes[:3])})" if writes else "0",
                status,
            ])
        builder.draw_subheading(f"4.1 Operand Cross-Reference ({len(xref_rows)} operands)", bookmark=True)
        builder.draw_table(
            ["Operand", "Symbol", "Reads", "Writes", "Status"],
            xref_rows,
            [0.14, 0.20, 0.27, 0.27, 0.12],
            mono_cols=(0,),
            highlight_col=4,
            empty_message="No cross-referenced operands detected.",
        )

        builder.draw_subheading(f"4.2 Block Call Hierarchy ({len(call_edges)} calls)", bookmark=True)
        cg_rows = [[e["caller"], "->", e["callee"]] for e in call_edges]
        builder.draw_table(
            ["Caller Block", "", "Called Block / Instance DB"],
            cg_rows,
            [0.36, 0.08, 0.56],
            mono_cols=(0, 1, 2),
            empty_message="No inter-block CALL / UC / CC instructions found.",
        )

    # ------------------------------------------------------------------
    # SECTION 5: GRAPHICAL VECTOR LADDER DIAGRAMS (A4 LANDSCAPE!)
    # ------------------------------------------------------------------
    if "ladder" in active_sections:
        builder.draw_section_header(
            "5. Graphical Ladder Diagrams (LAD / KOP)",
            "True vector IEC 61131-3 / Siemens STEP 7 ladder rungs rendered on wide A4 Landscape schematic sheets with dual symbolic & absolute S7 annotations.",
            new_page=True,
            size=A4_LANDSCAPE,
        )
        if not lad_blocks:
            builder.draw_paragraph("No LAD/STL/AWL logic networks were present in this project snapshot.", color=CLR_MUTED)
        else:
            renderer = _LADVectorRenderer(symbol_by_addr)
            for bname, nets in lad_blocks:
                builder.draw_subheading(f"Block {bname} — {len(nets)} Ladder Network(s)", bookmark=True)
                for net in nets:
                    renderer.render_network(builder, net)

    # ------------------------------------------------------------------
    # SECTION 6: SCL / S7-GRAPH / FBD STRUCTURED LOGIC
    # ------------------------------------------------------------------
    if "scl_graph" in active_sections and scl_graph_blocks:
        builder.draw_section_header(
            "6. SCL, S7-GRAPH (SFC) & FBD Blocks",
            "Structured Control Language routines and Sequential Function Chart step/transition tables.",
            new_page=True,
            size=A4_PORTRAIT,
        )
        for bname, lang, src in scl_graph_blocks:
            builder.draw_subheading(f"{bname} ({lang})", bookmark=True)
            if lang == "GRAPH":
                steps_found = [[m.group(1), m.group(2)] for m in _GRAPH_STEP_RE.finditer(src)]
                trans_found = [[m.group(1) or "-", m.group(2) or "-", m.group(3) or "-"] for m in _GRAPH_TRANS_RE.finditer(src)]
                if steps_found:
                    builder.draw_table(["Step Type", "Step Name"], steps_found, [0.35, 0.65], mono_cols=(1,))
                if trans_found:
                    builder.draw_table(["Transition", "From Step", "To Step"], trans_found, [0.34, 0.33, 0.33], mono_cols=(0, 1, 2))
            builder.draw_code_block(src, font_size=7.0)

    # ------------------------------------------------------------------
    # SECTION 7: SAFETY AUDIT, FAT CERTIFICATE & IEC 62443 AUDIT LEDGER
    # ------------------------------------------------------------------
    if "safety_audit" in active_sections:
        builder.draw_section_header(
            "7. Static Safety Audit, FAT Certificate & IEC 62443 Audit Ledger",
            "Lowered-IR hazard analysis, Factory Acceptance Test verification gate, deployment rollback ledger, and SHA-256 hash-chained audit verification.",
            new_page=True,
            size=A4_PORTRAIT,
        )
        hazards = (eff_static or {}).get("hazards") or (eff_static or {}).get("findings") or []
        builder.draw_subheading(f"7.1 Static Safety Hazards ({len(hazards)} findings)", bookmark=True)
        hz_rows = [
            [
                str(h.get("severity") or "WARN").upper(),
                str(h.get("category") or h.get("rule") or h.get("type") or h.get("id") or "HAZARD"),
                str(
                    h.get("block")
                    or h.get("location")
                    or (", ".join(str(x) for x in (h.get("locations") or [])[:3]) if h.get("locations") else h.get("address"))
                    or "-"
                ),
                str(h.get("message") or h.get("detail") or h),
            ]
            if isinstance(h, dict)
            else ["WARN", "HAZARD", "-", str(h)]
            for h in hazards
        ]
        builder.draw_table(
            ["Severity", "Category", "Location", "Detail"],
            hz_rows,
            [0.12, 0.22, 0.16, 0.50],
            highlight_col=0,
            empty_message="PASS: Zero static safety hazards detected.",
        )

        builder.draw_subheading("7.2 Factory Acceptance Test (FAT) & OT Safety Posture", bookmark=True)
        fat_pairs: List[Tuple[str, str]] = [
            ("FAT Certificate ID", str((safe_fat or {}).get("certificate_id") or "NOT_CERTIFIED")),
            ("FAT Gate Status", str((safe_fat or {}).get("gate_status") or "NOT_RUN")),
            ("Scenarios Passed", f"{(safe_fat or {}).get('passed_scenarios', 0)} / {(safe_fat or {}).get('total_scenarios', 0)}"),
            ("Network Coverage", f"{(safe_fat or {}).get('coverage_pct', 0)}%"),
        ]
        if safe_safety:
            fat_pairs.append(("Safety Policy", str(safe_safety.get("plant_name") or safe_safety.get("policy_loaded") or "ACTIVE")))
            fat_pairs.append(("Ed25519 Mode", str(safe_safety.get("ed25519_verification_mode") or "CONFIGURED")))
        if safe_audit:
            fat_pairs.append(("Audit Chain Valid", "VERIFIED" if safe_audit.get("valid") else "TAMPERED"))
            fat_pairs.append(("Audit Entries", str(safe_audit.get("entries_checked", 0))))
        builder.draw_kv_grid(fat_pairs, cols=2)

        if safe_txs:
            builder.draw_subheading(f"7.3 Recent Commissioning & Rollback Transactions ({len(safe_txs)})", bookmark=True)
            tx_rows = [
                [
                    str(tx.get("transaction_id") or "-"),
                    str(tx.get("host") or "-"),
                    str(tx.get("status") or "-"),
                    ", ".join(str(b) for b in (tx.get("backed_up_blocks") or [])[:5]) or "-",
                ]
                for tx in safe_txs[:15]
            ]
            builder.draw_table(
                ["Transaction ID", "Target Host", "Status", "Backed Up Blocks"],
                tx_rows,
                [0.24, 0.20, 0.20, 0.36],
                mono_cols=(0, 1),
                highlight_col=2,
            )

    # ------------------------------------------------------------------
    # APPENDIX A: COMPLETE VERBATIM SOURCE CODE LISTING
    # ------------------------------------------------------------------
    if "source_appendix" in active_sections and eff_blocks:
        builder.draw_section_header(
            "Appendix A. Complete Source Code Listing",
            "Line-numbered verbatim archival source of every PLC block with SHA-256 content hashes.",
            new_page=True,
            size=A4_PORTRAIT,
        )
        for bname, src in sorted(eff_blocks.items()):
            lang = detect_block_language(bname, src)
            bhash = compute_content_hash(lang.lower(), src)
            builder.draw_subheading(f"{bname}  [{lang}]  SHA-256: {bhash[:24]}", bookmark=True)
            builder.draw_code_block(src, start_line=1, font_size=6.8)

    # ------------------------------------------------------------------
    # POPULATE TABLE OF CONTENTS PAGE WITH EXACT FINAL PAGE NUMBERS
    # ------------------------------------------------------------------
    if toc_page_idx is not None:
        toc_pg = builder.pages[toc_page_idx]
        ty = toc_pg.height - builder.margin_top
        toc_pg.rect(builder.margin_x, ty - 26.0, toc_pg.width - 2.0 * builder.margin_x, 26.0, fill=CLR_TEAL)
        toc_pg.text(builder.margin_x + 10.0, ty - 17.5, "Table of Contents", font="F2", size=12.0, color=CLR_WHITE)
        ty -= 40.0
        for entry_title, pg_idx, lvl in builder.toc_entries[:38]:
            if ty < builder.margin_bottom + 14.0:
                break
            indent = lvl * 14.0
            fnt = "F2" if lvl == 0 else "F1"
            sz = 9.0 if lvl == 0 else 8.0
            clr = CLR_INK if lvl == 0 else CLR_MUTED
            left_x = builder.margin_x + indent
            right_x = toc_pg.width - builder.margin_x
            label = _truncate_text(entry_title, right_x - left_x - 45.0, sz)
            toc_pg.text(left_x, ty, label, font=fnt, size=sz, color=clr)
            toc_pg.text(right_x, ty, str(pg_idx + 1), font="F3", size=sz, color=CLR_TEAL, align="right")
            toc_pg.line(left_x, ty - 3.5, right_x, ty - 3.5, color=CLR_BORDER, width=0.3)
            ty -= (16.5 if lvl == 0 else 13.5)

    pdf_bytes = builder.build_bytes()
    page_count = len(builder.pages)
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    double_coil_alerts = sum(
        1
        for info in xref_map.values()
        if isinstance(info, dict) and len(info.get("writes") or info.get("write_locations") or []) > 1
    )
    static_hazards_count = len((eff_static or {}).get("hazards") or [])
    verification_summary: Dict[str, Any] = {
        "text_verification_passed": (stl_fallback_networks == 0 and double_coil_alerts == 0),
        "lad_render_ratio_pct": lad_render_ratio_pct,
        "pure_lad_networks": pure_lad_networks,
        "stl_fallback_networks": stl_fallback_networks,
        "stl_fallback_blocks": stl_fallback_blocks,
        "blocks_documented": sorted(eff_blocks.keys()),
        "variables_count": len(norm_symbols) + len(local_vars),
        "global_symbols_count": len(norm_symbols),
        "local_variables_count": len(local_vars),
        "data_blocks_count": len(db_layouts),
        "double_coil_alerts": double_coil_alerts,
        "static_hazards_count": static_hazards_count,
    }

    result: Dict[str, Any] = {
        "ok": True,
        "success": True,
        "project_name": project_name,
        "plc_family": plc_family,
        "project_fingerprint": fp,
        "page_count": page_count,
        "size_bytes": len(pdf_bytes),
        "sha256": sha256,
        "mime_type": "application/pdf",
        "sections_included": active_sections,
        "stats": {
            "blocks": len(eff_blocks),
            "lad_networks": total_lad_networks,
            "global_symbols": len(norm_symbols),
            "local_variables": len(local_vars),
            "data_blocks": len(db_layouts),
            "cross_references": len(xref_map),
            "call_edges": len(call_edges),
            "static_hazards": static_hazards_count,
        },
        "verification_summary": verification_summary,
    }

    if document_store is not None:
        meta = document_store.save_pdf(
            pdf_bytes,
            project_name=project_name,
            page_count=page_count,
            sections=active_sections,
            output_path=output_path,
            project_fingerprint=fp,
        )
        result["doc_id"] = meta["doc_id"]
        result["resource_uri"] = meta["resource_uri"]
        result["pdf_path"] = meta["pdf_path"]
        result["store_pdf_path"] = meta["store_pdf_path"]
    elif output_path is not None:
        target = Path(output_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pdf_bytes)
        result["pdf_path"] = str(target)

    if include_base64:
        if len(pdf_bytes) <= max_base64_bytes:
            result["pdf_base64"] = base64.b64encode(pdf_bytes).decode("ascii")
        else:
            result["base64_omitted"] = True
            result["base64_hint"] = (
                f"PDF size ({len(pdf_bytes)} bytes) exceeds max_base64_bytes ({max_base64_bytes}). "
                f"Download via MCP binary resource '{result.get('resource_uri')}' or read '{result.get('pdf_path')}', "
                "or pass a larger max_base64_bytes."
            )

    return result


__all__ = [
    "A4_LANDSCAPE",
    "A4_PORTRAIT",
    "DEFAULT_SECTIONS",
    "DOC_ID_RE",
    "PDFDocumentBuilder",
    "PDFDocumentStore",
    "detect_block_language",
    "extract_block_local_variables",
    "extract_call_graph",
    "extract_db_or_udt_layout",
    "generate_plc_documentation_pdf",
    "normalize_symbols",
    "parse_block_for_lad_diagrams",
]
