#!/usr/bin/env python3
"""Ensure every dark-theme docs token prints cleanly on a light background.

Why this test exists: ``docs/site/src/styles/theme.css`` sets dark-mode tokens
on ``:root[data-theme='dark']`` (specificity 0,2,0), which out-ranks Starlight's
``print.css`` bare ``:root`` palette (0,1,0). Browsers drop dark backgrounds
when printing, so every token declared on ``:root[data-theme='dark']`` outside
``@media print`` must be overridden inside ``@media print`` later in the
cascade, with pale dark-mode foregrounds flipped to dark print ink and dark
backgrounds/surfaces flipped to light paper tones.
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
HSL_VAR_HUE_RE = re.compile(
    r"^hsl\(\s*var\(--[a-zA-Z0-9_-]+\)(?:\s*,\s*|\s+)([0-9.]+)%(?:\s*,\s*|\s+)([0-9.]+)%\s*\)$",
    re.IGNORECASE,
)
DARK_ROOT_SELECTOR_RE = re.compile(
    r"^:root\[data-theme\s*=\s*(['\"])dark\1\]$",
    re.IGNORECASE,
)
MEDIA_PRINT_HEADER_RE = re.compile(r"^@media\s+(?:only\s+)?print\b", re.IGNORECASE)
SURFACE_TOKEN_RE = re.compile(r"(?:^--ka-surface|^--sl-color-bg(?:$|-)|^--sl-color-black$)")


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


def extract_dark_cascade_tokens(
    css_text: str,
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """Walk ``:root[data-theme='dark']`` declarations in CSS cascade order.

    Returns ``(screen_tokens, effective_print_tokens, print_won_tokens)`` where:
    - ``screen_tokens`` holds every custom property declared outside ``@media print``.
    - ``effective_print_tokens`` holds the final value in print-media cascade order.
    - ``print_won_tokens`` lists tokens whose final declaration came from ``@media print``.
    """
    cleaned = COMMENT_RE.sub("", css_text)
    screen_tokens: dict[str, str] = {}
    effective_print_tokens: dict[str, str] = {}
    print_won_tokens: set[str] = set()

    def walk(segment: str, in_print: bool) -> None:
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
                        for prop_match in CUSTOM_PROP_RE.finditer(body):
                            prop = prop_match.group(1).strip()
                            val = re.sub(
                                r"\s*!important\s*$",
                                "",
                                prop_match.group(2).strip(),
                                flags=re.IGNORECASE,
                            )
                            effective_print_tokens[prop] = val
                            if in_print:
                                print_won_tokens.add(prop)
                            else:
                                screen_tokens[prop] = val
                                print_won_tokens.discard(prop)
                idx = close_idx + 1
                stmt_start = idx
                continue
            idx += 1

    walk(cleaned, in_print=False)
    return screen_tokens, effective_print_tokens, print_won_tokens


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


def parse_var_hue_lightness(value: str) -> float | None:
    """Return the lightness percentage (0..100) for ``hsl(var(--sl-hue-*), S%, L%)``."""
    m = HSL_VAR_HUE_RE.match(value.strip())
    return float(m.group(2)) if m else None


def find_dark_print_violations(css_text: str) -> list[str]:
    """Return violations if any ``:root[data-theme='dark']`` token fails dark-on-light print checks."""
    screen_tokens, effective_print, print_won = extract_dark_cascade_tokens(css_text)
    if not screen_tokens:
        return ["missing :root[data-theme='dark'] token block"]
    if not print_won:
        return ["missing @media print rule overriding :root[data-theme='dark']"]

    violations: list[str] = []
    for prop in sorted(screen_tokens):
        if prop not in print_won:
            violations.append(
                f"{prop} is declared on :root[data-theme='dark'] but not overridden in @media print"
            )
            continue

        dark_resolved = resolve_token(screen_tokens, prop)
        dark_lum = parse_color_luminance(dark_resolved) if dark_resolved else None
        if dark_lum is None:
            continue

        print_resolved = resolve_token(effective_print, prop)
        if not print_resolved:
            violations.append(f"{prop} resolves to empty/cyclic value in @media print")
            continue

        print_lum = parse_color_luminance(print_resolved)
        var_hue_l = parse_var_hue_lightness(print_resolved) if print_lum is None else None

        # Pale dark-mode foreground/accent tokens must flip to dark ink for white paper.
        if dark_lum >= 0.30:
            if print_lum is not None:
                if print_lum > 0.25:
                    violations.append(
                        f"{prop} ({print_resolved}, lum={print_lum:.2f}) is too light for white paper"
                    )
            elif var_hue_l is not None:
                if var_hue_l > 65.0:
                    violations.append(
                        f"{prop} ({print_resolved}, L={var_hue_l:.0f}%) is too light for white paper"
                    )
            else:
                violations.append(
                    f"{prop} resolved to unparseable print colour: {print_resolved!r}"
                )
        # Dark backgrounds, surfaces, borders, and low tints must flip to light values on paper.
        elif dark_lum <= 0.06:
            min_lum = 0.85 if SURFACE_TOKEN_RE.match(prop) else 0.50
            if print_lum is not None:
                if print_lum < min_lum:
                    violations.append(
                        f"{prop} ({print_resolved}, lum={print_lum:.2f}) is too dark for print"
                    )
            elif var_hue_l is not None:
                if var_hue_l < 75.0:
                    violations.append(
                        f"{prop} ({print_resolved}, L={var_hue_l:.0f}%) is too dark for print"
                    )
            else:
                violations.append(
                    f"{prop} resolved to unparseable print colour: {print_resolved!r}"
                )

    return violations


class DocsSitePrintCssTest(unittest.TestCase):
    def test_theme_css_overrides_every_dark_token_for_print(self) -> None:
        self.assertTrue(THEME_CSS.is_file(), f"Missing docs stylesheet: {THEME_CSS}")
        violations = find_dark_print_violations(THEME_CSS.read_text(encoding="utf-8"))
        self.assertEqual(
            violations,
            [],
            "docs/site/src/styles/theme.css must override every :root[data-theme='dark'] token "
            f"inside @media print with dark-on-light print polarity: {violations}",
        )

    def test_detector_catches_dropped_gray_and_surface_alt_tokens(self) -> None:
        theme_text = THEME_CSS.read_text(encoding="utf-8")
        print_idx = theme_text.index("@media print")
        head, print_block = theme_text[:print_idx], theme_text[print_idx:]

        for token in ("--sl-color-gray-1", "--sl-color-gray-3", "--ka-surface-alt"):
            with self.subTest(dropped_token=token):
                mutated_print = re.sub(
                    rf"^\s*{re.escape(token)}\s*:[^\n]+\n",
                    "",
                    print_block,
                    flags=re.MULTILINE,
                )
                self.assertNotEqual(mutated_print, print_block)
                violations = find_dark_print_violations(head + mutated_print)
                self.assertTrue(
                    any(token in v for v in violations),
                    f"Dropping {token} from @media print must be caught, got: {violations}",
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
        self.assertTrue(find_dark_print_violations(overwritten_after_print_css))

        pale_gray3_print_css = """
        :root[data-theme='dark'] {
          --sl-color-gray-3: #94a3b8;
          --ka-surface-alt: #1e293b;
        }
        @media print {
          :root[data-theme='dark'] {
            --sl-color-gray-3: #94a3b8;
            --ka-surface-alt: #1e293b;
          }
        }
        """
        self.assertEqual(len(find_dark_print_violations(pale_gray3_print_css)), 2)

        valid_print_css = """
        :root[data-theme='dark'] {
          --sl-color-white: #f1f5f9;
          --sl-color-gray-1: #e2e8f0;
          --sl-color-gray-2: #cbd5e1;
          --sl-color-gray-3: #94a3b8;
          --sl-color-black: #0f172a;
          --sl-color-text: #e2e8f0;
          --sl-color-bg: #0f172a;
          --ka-surface: #151f32;
          --ka-surface-alt: #1e293b;
        }
        @media print {
          :root,
          :root[data-theme='light'],
          :root[data-theme='dark'] {
            --sl-color-white: hsl(224, 10%, 10%);
            --sl-color-gray-1: hsl(224, 14%, 16%);
            --sl-color-gray-2: hsl(224 10% 23%);
            --sl-color-gray-3: hsl(224, 7%, 36%);
            --sl-color-black: hsl(0, 0%, 100%);
            --sl-color-text: var(--sl-color-gray-2);
            --sl-color-bg: var(--sl-color-black);
            --ka-surface: #ffffff;
            --ka-surface-alt: #f8f9fa;
          }
        }
        """
        self.assertEqual(find_dark_print_violations(valid_print_css), [])


if __name__ == "__main__":
    unittest.main()
