"""Adapted from Hermes Agent Importers, MIT; license below."""

# MIT License
#
# Copyright (c) 2026 Nous Research
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import re

def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()



def extract_markdown_entries(text: str, *, include_headings: bool = True) -> list[str]:
    """Split markdown into memory entries: headings become context prefixes; bullets and
    paragraphs become entries; code blocks and tables are skipped."""
    entries: list[str] = []
    headings: list[str] = []
    paragraph_lines: list[str] = []

    def add_entry(content: str) -> None:
        prefix = " > ".join(
            h for h in headings
            if h and not re.search(r"\b(MEMORY|USER|SOUL|AGENTS|TOOLS|IDENTITY|CLAUDE)\.md\b",
                                   h, re.IGNORECASE))
        entries.append(f"{prefix}: {content}" if prefix and include_headings else content)

    def flush_paragraph() -> None:
        block = " ".join(line.strip() for line in paragraph_lines).strip()
        paragraph_lines.clear()
        if block:
            add_entry(block)

    in_code_block = False
    for raw_line in (text or "").splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            flush_paragraph()
            continue
        if in_code_block:
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.*\S)\s*$", stripped)
        if heading_match:
            flush_paragraph()
            # Drop deeper (and same-level) headings, then push this one.
            headings[len(heading_match.group(1)) - 1:] = [heading_match.group(2).strip()]
            continue
        bullet_match = re.match(r"^\s*(?:[-*]|\d+\.)\s+(.*\S)\s*$", line)
        if bullet_match:
            flush_paragraph()
            add_entry(bullet_match.group(1).strip())
            continue
        if not stripped or (stripped.startswith("|") and stripped.endswith("|")):
            flush_paragraph()  # blank line or table row ends the paragraph
            continue
        paragraph_lines.append(stripped)

    flush_paragraph()
    deduped: list[str] = []
    seen = set()
    for entry in entries:
        normalized = normalize_text(entry)
        if normalized and normalized not in seen:
            seen.add(normalized)
            deduped.append(entry.strip())
    return deduped
