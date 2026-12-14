"""Post-sanitizer for stripping invisible and steganographic Unicode characters."""

import re

# Matches:
# - U+E0000..U+E007F : Unicode Tags (primary LLM prompt smuggling vector)
# - U+E0100..U+E01EF : Variation Selectors Supplement (smuggling vector)
# - U+200B..U+200F   : Zero-width space/non-joiner/joiner & LRM/RLM
# - U+202A..U+202E   : BiDi embedding/override controls
# - U+2060..U+2069   : Word joiner, invisible operators, BiDi isolates
# - U+FEFF           : Zero-width no-break space / BOM
# - U+00AD           : Soft hyphen
# - U+034F           : Combining grapheme joiner
# - U+061C           : Arabic letter mark
# - U+180E           : Mongolian vowel separator
_INVISIBLE_UNICODE_RE = re.compile(
    "["
    "\U000E0000-\U000E007F"
    "\U000E0100-\U000E01EF"
    "\u200B-\u200F"
    "\u202A-\u202E"
    "\u2060-\u2069"
    "\uFEFF"
    "\u00AD"
    "\u034F"
    "\u061C"
    "\u180E"
    "]"
)


def strip_invisible_unicode(text: str) -> tuple[str, int]:
    """Remove invisible/smuggling Unicode code points and return (clean_text, removed_count)."""
    if not text:
        return text, 0
    cleaned, count = _INVISIBLE_UNICODE_RE.subn("", text)
    return cleaned, count
