"""Shared configuration, audit report, and color-contrast helpers for pre-sanitizers."""

from dataclasses import asdict, dataclass, field
from typing import Optional, Tuple

RGB = Tuple[int, int, int]
WHITE: RGB = (255, 255, 255)


@dataclass
class ParseOptions:
    min_font_pt: float = 4.5
    min_contrast_ratio: float = 1.25
    pdf_pixel_check: bool = True
    pdf_pixel_delta_threshold: int = 18
    pdf_strict_fallback: bool = False
    strip_unicode: bool = True


@dataclass
class PageDetail:
    page: int
    status: str  # "digital_clean" | "digital_sanitized" | "needs_ocr_scan"
    hidden_spans: int = 0
    visible_chars: int = 0


@dataclass
class SanitizeReport:
    hidden_runs: int = 0
    hidden_sheets: int = 0
    hidden_rows: int = 0
    hidden_cols: int = 0
    hidden_slides: int = 0
    hidden_notes: int = 0
    hidden_comments: int = 0
    hidden_cells: int = 0
    off_page_elements: int = 0
    tiny_font_elements: int = 0
    low_contrast_elements: int = 0
    invisible_pdf_spans: int = 0
    pixel_occluded_spans: int = 0
    stripped_unicode_chars: int = 0
    fallback_scan_pages: list[int] = field(default_factory=list)
    pages: list[PageDetail] = field(default_factory=list)

    @property
    def total_hidden_removed(self) -> int:
        return (
            self.hidden_runs
            + self.hidden_sheets
            + self.hidden_rows
            + self.hidden_cols
            + self.hidden_slides
            + self.hidden_notes
            + self.hidden_comments
            + self.hidden_cells
            + self.off_page_elements
            + self.tiny_font_elements
            + self.low_contrast_elements
            + self.invisible_pdf_spans
            + self.pixel_occluded_spans
            + self.stripped_unicode_chars
        )

    @property
    def has_hidden_content(self) -> bool:
        return self.total_hidden_removed > 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["total_hidden_removed"] = self.total_hidden_removed
        d["has_hidden_content"] = self.has_hidden_content
        return d


def hex_to_rgb(value: Optional[str]) -> Optional[RGB]:
    """Parse 6-char RRGGBB or 8-char AARRGGBB hex strings into an (R, G, B) tuple."""
    if not value:
        return None
    s = value.strip().lstrip("#")
    if len(s) == 8:
        # Office ARGB format: ignore transparent alpha=00 separately if needed
        s = s[2:]
    if len(s) != 6:
        return None
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return None


def _rel_luminance(rgb: RGB) -> float:
    def ch(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast_ratio(fg: RGB, bg: RGB) -> float:
    """Compute WCAG 2.1 contrast ratio in [1.0, 21.0]."""
    l1 = _rel_luminance(fg)
    l2 = _rel_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def is_low_contrast(fg: Optional[RGB], bg: RGB = WHITE, min_ratio: float = 1.25) -> bool:
    if fg is None:
        return False
    return contrast_ratio(fg, bg) < min_ratio
