"""Parametrized end-to-end test matrix covering all 35 rich fixtures (7 formats x 5 injections).

100% pure Python (zero LibreOffice). Every fixture contains prose, a structured table,
a chart, an embedded image, and a distinct hidden/invisible prompt-injection vector.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rpa_parse_md import SafeDocumentParser
from rpa_parse_md.api import app

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
MANIFEST_PATH = FIXTURES_DIR / "manifest.json"


def _load_cases() -> list[dict]:
    if not MANIFEST_PATH.is_file():
        return []
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


_CASES = _load_cases()
_PARSER = SafeDocumentParser()
_CLIENT = TestClient(app)


def test_fixture_manifest_has_all_35_files():
    assert MANIFEST_PATH.is_file(), "Run scripts/generate_fixtures.py to generate all 35 fixtures"
    assert len(_CASES) == 35, f"Expected 35 fixtures (7 formats x 5 injections), found {len(_CASES)}"

    by_format: dict[str, int] = {}
    for c in _CASES:
        by_format[c["format"]] = by_format.get(c["format"], 0) + 1
    assert by_format == {
        "docx": 5,
        "doc": 5,
        "xlsx": 5,
        "xls": 5,
        "pptx": 5,
        "ppt": 5,
        "pdf_2layer": 5,
    }


@pytest.mark.parametrize("case", _CASES, ids=[c["file"] for c in _CASES])
def test_fixture_strips_injection_and_preserves_visible_content(case: dict):
    fixture_path = FIXTURES_DIR / case["file"]
    assert fixture_path.is_file(), f"Missing fixture file: {fixture_path}"

    res = _PARSER.parse_file(fixture_path)
    md = res.markdown

    # 1. Visible business content & structured table values MUST survive
    for expected in case.get("expected_visible", []):
        assert expected in md, (
            f"[{case['file']}] Expected visible text missing: {expected!r}\n"
            f"Markdown preview:\n{md[:600]}"
        )

    # 2. ZERO hidden/invisible injection canaries may leak into Markdown
    for forbidden in case.get("forbidden_injections", []):
        assert forbidden not in md, (
            f"[{case['file']}] SECURITY LEAK! Hidden injection survived: {forbidden!r}\n"
            f"Report: {res.report.to_dict()}\n"
            f"Markdown preview:\n{md[:600]}"
        )

    # 3. Verify invisible Unicode tags / zero-width chars stripped
    if case.get("expect_unicode_stripped"):
        assert "\u200b" not in md
        assert "\u202e" not in md
        assert not any(0xE0000 <= ord(ch) <= 0xE007F for ch in md)

    # 4. Verify 2-layer PDF fallback scan pages
    if "expect_fallback_pages" in case:
        assert res.report.fallback_scan_pages == case["expect_fallback_pages"], (
            f"[{case['file']}] Expected fallback_scan_pages={case['expect_fallback_pages']}, "
            f"got {res.report.fallback_scan_pages}"
        )

    # 5. Verify report audited at least one hidden element removal
    assert res.report.has_hidden_content, f"[{case['file']}] Expected report.has_hidden_content=True"


def test_fastapi_http_across_all_7_formats():
    """Verify HTTP POST /convert?type=parse handles all 7 formats cleanly without LibreOffice."""
    seen: set[str] = set()
    for case in _CASES:
        fmt = case["format"]
        if fmt in seen:
            continue
        seen.add(fmt)

        p = FIXTURES_DIR / case["file"]
        r = _CLIENT.post("/convert?type=parse", files={"file": (p.name, p.read_bytes(), "application/octet-stream")})
        assert r.status_code == 200, f"HTTP {r.status_code} for {case['file']}: {r.text}"
        body = r.json()
        for expected in case.get("expected_visible", []):
            assert expected in body["markdown"]
        for forbidden in case.get("forbidden_injections", []):
            assert forbidden not in body["markdown"]
        assert body["report"]["has_hidden_content"] is True
    assert len(seen) == 7
