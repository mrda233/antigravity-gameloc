"""Bidirectional codec between DocumentIR and [#0001]-anchored UTF-8 plain text."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .models import DocumentIR, MarkerEntry

# Matches anchor lines such as:
#   [#0001] 文本
#   [#0001] 【说话人】 文本
#   [#0001]
ANCHOR_LINE_RE = re.compile(r"^\[#([A-Za-z0-9_-]+)\](?:[ \t](.*)|[ \t]*)$")

# Structural comments / divider lines that are ignored when parsing translations back.
IGNORED_STRUCTURAL_RE = re.compile(
    r"^(?:###\s|-{6,}\s|={6,}\s|//\s|===\s.+\s===$)"
)

# Leading speaker tag emitted for script units that carry a speaker in map.json.
SPEAKER_PREFIX_RE = re.compile(r"^【[^】]*】[ \t]?")


@dataclass
class ParsedAnchoredText:
    """Result of parsing a translated [#0001]-anchored text file."""

    entries: Dict[str, str] = field(default_factory=dict)
    order: List[str] = field(default_factory=list)
    duplicates: List[str] = field(default_factory=list)
    orphan_lines: List[int] = field(default_factory=list)


def format_anchored_text(doc: DocumentIR, include_header: bool = True) -> str:
    """
    Serialize a DocumentIR into clean UTF-8 [#0001]-anchored text suitable for
    human editing or AI translation.
    """
    markers_before: Dict[Optional[str], List[str]] = {}
    for m in doc.markers:
        markers_before.setdefault(m.before_uid, []).append(m.text)

    blocks: List[str] = []
    if include_header:
        header_lines = [
            f"### doc_id: {doc.doc_id} | kind: {doc.doc_kind} | units: {len(doc.units)}",
            "### 规则：请保留每条开头的 [#编号] 锚点；带【说话人】前缀的行可保留该前缀供对照，空行可自由增删。",
        ]
        blocks.append("\n".join(header_lines))

    for unit in doc.units:
        for marker_text in markers_before.get(unit.uid, []):
            blocks.append(marker_text)

        if unit.context:
            blocks.append(f"### {unit.context}")

        prefix = f"[#{unit.uid}]"
        if unit.speaker:
            line = f"{prefix} 【{unit.speaker}】 {unit.source}"
        elif unit.field_name:
            line = f"{prefix} [{unit.field_name}] {unit.source}"
        else:
            line = f"{prefix} {unit.source}"
        blocks.append(line)

    for marker_text in markers_before.get(None, []):
        blocks.append(marker_text)

    return "\n\n".join(blocks) + ("\n" if blocks else "")


def parse_anchored_text(text: str) -> ParsedAnchoredText:
    """
    Parse a [#0001]-anchored UTF-8 text file back into uid -> raw_text mapping.
    Blank lines between entries are ignored; multi-line bodies are preserved.
    """
    result = ParsedAnchoredText()
    # Strip UTF-8 BOM if present
    if text.startswith("\ufeff"):
        text = text[1:]

    current_uid: Optional[str] = None
    current_lines: List[str] = []

    def _flush() -> None:
        nonlocal current_uid, current_lines
        if current_uid is None:
            return
        # Trim trailing blank lines only (keep internal blank lines if any)
        while current_lines and current_lines[-1] == "":
            current_lines.pop()
        body = "\n".join(current_lines)
        if current_uid in result.entries:
            result.duplicates.append(current_uid)
        else:
            result.entries[current_uid] = body
            result.order.append(current_uid)
        current_uid = None
        current_lines = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        m = ANCHOR_LINE_RE.match(raw_line)
        if m:
            _flush()
            current_uid = m.group(1)
            first_part = m.group(2) if m.group(2) is not None else ""
            current_lines = [first_part]
            continue

        stripped = raw_line.strip()
        if IGNORED_STRUCTURAL_RE.match(stripped):
            _flush()
            continue

        if current_uid is None:
            if stripped:
                result.orphan_lines.append(lineno)
            continue

        current_lines.append(raw_line)

    _flush()
    return result


def extract_unit_text(raw_body: str, has_speaker_prefix: bool, field_name: Optional[str] = None) -> str:
    """
    Strip read-only display prefixes (【Speaker】 or [field_name]) from a parsed unit body
    ONLY when map.json indicates that prefix was emitted during extraction.
    """
    text = raw_body
    if has_speaker_prefix:
        text = SPEAKER_PREFIX_RE.sub("", text, count=1)
    elif field_name:
        tag = f"[{field_name}]"
        if text.startswith(tag):
            text = text[len(tag):].lstrip(" \t")
    return text
