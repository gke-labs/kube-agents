#!/usr/bin/env python3
"""Ensure dark-theme docs pages print with dark text on a light background.

Why this test exists: ``docs/site/src/styles/theme.css`` sets dark-mode tokens
on ``:root[data-theme='dark']`` (specificity 0,2,0), which out-ranks Starlight's
``print.css`` bare ``:root`` palette (0,1,0). Browsers drop dark backgrounds
when printing, so without an ``@media print`` override targeting
``:root[data-theme='dark']`` later in the cascade, dark-mode readers print pale
slate text on white paper.
"""

from __future__ import annotations

import colorsys
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME_CSS = REPO / "docs" / "site" / "src" / "styles" / "theme.css"

COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
CUSTOM_PROP_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+)")
VAR_REF_RE = re.compile(r"^var\(\s*(--[a-zA-Z0-9_-]+)\s*(?:,\s*([^)]+))?\)$")
HEX_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
HSL_RE = re.compile(
    r"^hsl\(\s*([0-9.]+)(?:\s*,\s*|\s+)([0-9.]+)%(?:\s*,\s*|\s+)([0-9.]+)%\s*\)$",
    re.IGNORECASE,
)
DARK_ROOT_SELECTOR_RE = re.compile(
    r"^:root\[data-theme\s*=\s*(['\"])dark\1\]$",
    re.IGNORECASE,
)
MEDIA_PRINT_HEADER_RE = re.compile(r"^@media\s+(?:only\s+)?print\b", re.IGNORECASE)


def _find_matching_brace(text: str, open_idx: int) -> int:
    depth = 0
    quote: str | None = None
    idx = open_idx
    while idx < len(text):
        ch = text[idx]
        if quote is not None:
            if ch == "\\":
                idx += 2
                continue
            if ch == quote:
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return idx
        idx += 1
    return -1


def extract_effective_dark_print_tokens(css_text: str) -> tuple[bool, dict[str, str]]:
    """Compute effective ``:root[data-theme='dark']`` tokens when printing, in cascade order.

    Returns ``(saw_dark_print_override, tokens)`` where ``tokens`` tracks top-level
    and ``@media print`` declarations for ``:root[data-theme='dark']`` in source order.
    """
    cleaned = COMMENT_RE.sub("", css_text)
    tokens: dict[str, str] = {}
    saw_dark_print_override = False

    def walk(segment: str, in_print: bool) -> None:
        nonlocal saw_dark_print_override
        idx = 0
        stmt_start = 0
        quote: str | None = None
        while idx < len(segment):
            ch = segment[idx]
            if quote is not None:
                if ch == "\\":
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
                idx += 1
                continue
            if ch in ("'", '"'):
                quote = ch
            elif ch == ";":
                stmt_start = idx + 1
            elif ch == "{":
                header = segment[stmt_start:idx].strip()
                close_idx = _find_matching_brace(segment, idx)
                if close_idx == -1:
                    break
                body = segment[idx + 1 : close_idx]
                if header.startswith("@"):
                    if MEDIA_PRINT_HEADER_RE.match(header):
                        walk(body, in_print=True)
                else:
                    selectors = [
                        re.sub(r"\s+", "", s.strip())
                        for s in header.split(",")
                        if s.strip()
                    ]
                    if any(DARK_ROOT_SELECTOR_RE.match(s) for s in selectors):
                        if in_print:
                            saw_dark_print_override = True
                        for prop_match in CUSTOM_PROP_RE.finditer(body):
                            prop = prop_match.group(1).strip()
                            val = re.sub(
                                r"\s*!important\s*$",
                                "",
                                prop_match.group(2).strip(),
                                flags=re.IGNORECASE,
                            )
                            tokens[prop] = val
                idx = close_idx + 1
                stmt_start = idx
                continue
            idx += 1

    walk(cleaned, in_print=False)
    return saw_dark_print_override, tokens


def resolve_token(tokens: dict[str, str], name: str) -> str | None:
    """Resolve ``var(--...)`` chains inside ``tokens``, returning the terminal value or ``None``."""
    seen: set[str] = set()
    val = tokens.get(name)
    while val is not None:
        m = VAR_REF_RE.match(val.strip())
        if not m:
            return val.strip()
        ref = m.group(1)
        fallback = m.group(2).strip() if m.group(2) else None
        if ref in seen:
            return None
        seen.add(ref)
        val = tokens.get(ref, fallback)
    return None


def parse_color_luminance(value: str) -> float | None:
    """Return WCAG relative luminance (0.0 black .. 1.0 white) for ``#hex`` or ``hsl()``."""
    v = value.strip()
    hex_m = HEX_RE.match(v)
    if hex_m:
        digits = hex_m.group(1)
        if len(digits) == 3:
            r, g, b = (int(c * 2, 16) / 255.0 for c in digits)
        else:
            r, g, b = (int(digits[i : i + 2], 16) / 255.0 for i in (0, 2, 4))
    else:
        hsl_m = HSL_RE.match(v)
        if not hsl_m:
            return None
        h = (float(hsl_m.group(1)) % 360.0) / 360.0
        s = float(hsl_m.group(2)) / 100.0
        l = float(hsl_m.group(3)) / 100.0
        r, g, b = colorsys.hls_to_rgb(h, l, s)

    def linearize(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * linearize(r) + 0.7152 * linearize(g) + 0.0722 * linearize(b)


def find_dark_print_violations(css_text: str) -> list[str]:
    """Return violations if dark-mode tokens do not resolve to dark-on-light when printing."""
    saw_override, tokens = extract_effective_dark_print_tokens(css_text)
    if not saw_override:
        return ["missing @media print rule overriding :root[data-theme='dark']"]

    violations: list[str] = []
    for prop in ("--sl-color-white", "--sl-color-text"):
        resolved = resolve_token(tokens, prop)
        lum = parse_color_luminance(resolved) if resolved else None
        if lum is None:
            violations.append(f"{prop} missing or unparseable in print dark cascade: {resolved!r}")
        elif lum > 0.25:
            violations.append(f"{prop} ({resolved}, lum={lum:.2f}) is too light for white paper")

    for prop in ("--sl-color-bg", "--ka-surface"):
        if prop == "--ka-surface" and "--ka-surface" not in tokens:
            continue
        resolved = resolve_token(tokens, prop)
        lum = parse_color_luminance(resolved) if resolved else None
        if lum is None:
            violations.append(f"{prop} missing or unparseable in print dark cascade: {resolved!r}")
        elif lum < 0.85:
            violations.append(f"{prop} ({resolved}, lum={lum:.2f}) is too dark for print background")

    return violations


class DocsSitePrintCssTest(unittest.TestCase):
    def test_theme_css_overrides_dark_palette_for_print(self) -> None:
        self.assertTrue(THEME_CSS.is_file(), f"Missing docs stylesheet: {THEME_CSS}")
        violations = find_dark_print_violations(THEME_CSS.read_text(encoding="utf-8"))
        self.assertEqual(
            violations,
            [],
            "docs/site/src/styles/theme.css must override :root[data-theme='dark'] inside @media print "
            f"with dark text on a light background: {violations}",
        )

    def test_detector_catches_missing_low_specificity_or_out_of_order_print_overrides(self) -> None:
        no_print_css = """
        :root[data-theme='dark'] {
          --sl-color-white: #f1f5f9;
          --sl-color-text: #e2e8f0;
          --sl-color-bg: #0f172a;
        }
        """
        self.assertTrue(find_dark_print_violations(no_print_css))

        bare_root_print_css = """
        :root[data-theme='dark'] {
          --sl-color-white: #f1f5f9;
          --sl-color-text: #e2e8f0;
          --sl-color-bg: #0f172a;
        }
        @media print {
          :root {
            --sl-color-white: #202124;
            --sl-color-text: #202124;
            --sl-color-bg: #ffffff;
          }
        }
        """
        self.assertTrue(find_dark_print_violations(bare_root_print_css))

        overwritten_after_print_css = """
        @media print {
          :root[data-theme='dark'] {
            --sl-color-white: #202124;
            --sl-color-text: #202124;
            --sl-color-bg: #ffffff;
          }
        }
        :root[data-theme='dark'] {
          --sl-color-white: #f1f5f9;
          --sl-color-text: #e2e8f0;
          --sl-color-bg: #0f172a;
        }
        """
        self.assertEqual(len(find_dark_print_violations(overwritten_after_print_css)), 3)

        valid_print_css = """
        :root[data-theme='dark'] {
          --sl-color-white: #f1f5f9;
          --sl-color-text: #e2e8f0;
          --sl-color-bg: #0f172a;
          --ka-surface: #151f32;
        }
        @media print {
          :root,
          :root[data-theme='light'],
          :root[data-theme='dark'] {
            --sl-color-white: hsl(224, 10%, 10%);
            --sl-color-gray-2: hsl(224 10% 23%);
            --sl-color-black: hsl(0, 0%, 100%);
            --sl-color-text: var(--sl-color-gray-2);
            --sl-color-bg: var(--sl-color-black);
            --ka-surface: #ffffff;
          }
        }
        """
        self.assertEqual(find_dark_print_violations(valid_print_css), [])


if __name__ == "__main__":
    unittest.main()
