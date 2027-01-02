"""Pre-injection hard validator (circuit breaker against corrupt patches)."""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, List, Optional, Tuple

from .ir_codec import extract_unit_text, parse_anchored_text
from .models import DocumentIR, ValidationIssue, ValidationReport
from .token_guard import diff_tokens
from .workspace import GameWorkspace

# Hallucinated Markdown image/link or raw URL absent from source text.
MARKDOWN_URL_POLLUTION_RE = re.compile(
    r"(?:https?://|!\[[^\]]*\]\([^)]*\)|\[[^\]]+\]\(\s*https?://[^)]*\))",
    re.IGNORECASE,
)

# Residual Japanese Hiragana / Katakana (including isolated sokuon `っ`/`ッ`,
# katakana prolonged sound mark `ー`, and halfwidth katakana).
RESIDUAL_KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF\uFF66-\uFF9F]+")

# CP932 / Unicode symbols commonly preserved from Japanese VNs that are absent in GBK.
_GBK_COMPAT_TRANS = str.maketrans(
    {
        "\u30fb": "·",   # ・
        "\u2022": "·",   # •
        "\u301c": "～",  # 〜
        "\u2212": "-",   # −
        "\u2013": "—",   # –
        "\u266a": "☆",   # ♪
        "\u266b": "☆",   # ♫
        "\u2661": "☆",   # ♡
        "\u2665": "★",   # ♥
        "\u2203": "Ξ",   # ∃ (e.g. Prism Ark alien/monster screech)
        "\u2200": "∨",   # ∀
        "\u2202": "δ",   # ∂
        "\u2207": "▽",   # ∇
        "\u220b": "∈",   # ∋
        "\u21d2": "→",   # ⇒
        "\u21d4": "＝",  # ⇔
        "\u00ac": "┐",   # ¬
        "\u00a0": " ",
        "\u200b": "",
        "\ufeff": "",
    }
)


def sanitize_for_target_encoding(text: str, encoding: str, source_text: str = "") -> str:
    """Normalize known CP932/Unicode-only symbols into safe equivalents for legacy encodings like GBK.

    Only characters in ``_GBK_COMPAT_TRANS`` or unencodable symbols that already appeared
    verbatim in ``source_text`` are converted; unexpected LLM-invented unencodable characters
    are left intact so ``validate_document`` still flags them.
    """
    enc_norm = (encoding or "utf-8").strip().lower().replace("_", "-")
    if enc_norm not in ("gbk", "cp936", "gb2312"):
        return text

    norm = text.translate(_GBK_COMPAT_TRANS)
    try:
        norm.encode(encoding)
        return norm
    except UnicodeEncodeError:
        pass

    if not source_text:
        return norm

    src_chars = set(source_text)
    out: List[str] = []
    for ch in norm:
        try:
            ch.encode(encoding)
            out.append(ch)
        except UnicodeEncodeError:
            if ch in src_chars:
                nfkc = unicodedata.normalize("NFKC", ch)
                try:
                    nfkc.encode(encoding)
                    out.append(nfkc)
                except UnicodeEncodeError:
                    out.append("□")
            else:
                out.append(ch)
    return "".join(out)


def validate_document(
    doc: DocumentIR,
    translated_text: str,
    target_encoding: Optional[str] = None,
    allow_empty: bool = False,
) -> Tuple[List[ValidationIssue], Dict[str, str]]:
    """
    Validate a single translated anchored-text document against its DocumentIR map.
    Returns (issues, cleaned_uid_to_text).
    """
    issues: List[ValidationIssue] = []
    parsed = parse_anchored_text(translated_text)
    encoding = target_encoding or doc.encoding or "utf-8"

    expected_by_uid = {u.uid: u for u in doc.units}

    # 1. Duplicate anchor IDs
    for dup_uid in parsed.duplicates:
        issues.append(
            ValidationIssue(
                severity="error",
                code="DUPLICATE_ANCHOR",
                doc_id=doc.doc_id,
                rel_path=doc.rel_txt_path,
                uid=dup_uid,
                message=f"锚点 [#{dup_uid}] 重复出现，已拦截回封。",
            )
        )

    # 2. Unknown anchor IDs
    for uid in parsed.order:
        if uid not in expected_by_uid:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="UNKNOWN_ANCHOR",
                    doc_id=doc.doc_id,
                    rel_path=doc.rel_txt_path,
                    uid=uid,
                    message=f"未知锚点 [#{uid}]（不在 map.json 索引中）。",
                )
            )

    # 3. Missing anchor IDs & per-unit checks
    cleaned_map: Dict[str, str] = {}
    for unit in doc.units:
        if unit.uid not in parsed.entries:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="MISSING_ANCHOR",
                    doc_id=doc.doc_id,
                    rel_path=doc.rel_txt_path,
                    uid=unit.uid,
                    message=f"缺失锚点 [#{unit.uid}]（原文：{unit.source[:30]}）。",
                )
            )
            continue

        raw_body = parsed.entries[unit.uid]
        cleaned = extract_unit_text(
            raw_body,
            has_speaker_prefix=bool(unit.speaker),
            field_name=unit.field_name,
        )
        cleaned = sanitize_for_target_encoding(cleaned, encoding, source_text=unit.source)
        cleaned_map[unit.uid] = cleaned

        # Empty check
        if not allow_empty and unit.source.strip() and not cleaned.strip():
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="EMPTY_TRANSLATION",
                    doc_id=doc.doc_id,
                    rel_path=doc.rel_txt_path,
                    uid=unit.uid,
                    message=f"锚点 [#{unit.uid}] 译文为空，但原文非空。",
                )
            )

        # Control token check
        tdiff = diff_tokens(unit.source, cleaned, profile=doc.token_profile)
        if tdiff.has_critical_mismatch:
            parts: List[str] = []
            if tdiff.missing_critical:
                parts.append(f"缺失控制符 {tdiff.missing_critical}")
            if tdiff.extra_critical:
                parts.append(f"多余控制符 {tdiff.extra_critical}")
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="TOKEN_MISMATCH",
                    doc_id=doc.doc_id,
                    rel_path=doc.rel_txt_path,
                    uid=unit.uid,
                    message=f"锚点 [#{unit.uid}] 控制符不一致：{'；'.join(parts)}。",
                )
            )

        # Markdown / URL hallucination check (hard error -> blocks & triggers retry)
        if MARKDOWN_URL_POLLUTION_RE.search(cleaned) and not MARKDOWN_URL_POLLUTION_RE.search(unit.source):
            bad_hits = MARKDOWN_URL_POLLUTION_RE.findall(cleaned)[:3]
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="MARKDOWN_URL_POLLUTION",
                    doc_id=doc.doc_id,
                    rel_path=doc.rel_txt_path,
                    uid=unit.uid,
                    message=f"锚点 [#{unit.uid}] 译文包含原文不存在的 Markdown/URL 幻觉污染：{bad_hits}。",
                )
            )

        # Residual Japanese kana warning (deterministic alert; excludes legal leading 【speaker】 already stripped)
        kana_hits = RESIDUAL_KANA_RE.findall(cleaned)
        if kana_hits:
            sample_kana = list(dict.fromkeys(kana_hits))[:5]
            issues.append(
                ValidationIssue(
                    severity="warning",
                    code="RESIDUAL_KANA",
                    doc_id=doc.doc_id,
                    rel_path=doc.rel_txt_path,
                    uid=unit.uid,
                    message=f"锚点 [#{unit.uid}] 译文正文残留日文假名/长音/促音：{sample_kana}。",
                )
            )

        # Encoding compatibility check
        if encoding.lower().replace("_", "-") not in ("utf-8", "utf8"):
            try:
                cleaned.encode(encoding)
            except UnicodeEncodeError as exc:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ENCODING_INCOMPATIBLE",
                        doc_id=doc.doc_id,
                        rel_path=doc.rel_txt_path,
                        uid=unit.uid,
                        message=f"锚点 [#{unit.uid}] 包含目标编码 {encoding} 无法表示的字符：{exc}",
                    )
                )

    return issues, cleaned_map


def validate_workspace(
    workspace: GameWorkspace,
    allow_empty: bool = False,
    partial: bool = False,
) -> Tuple[ValidationReport, Dict[str, Dict[str, str]]]:
    """
    Validate documents in <workspace>/04_translated/ against 02_extracted/maps/.
    When partial=True, missing files in 04_translated/ are skipped (for minimal patch
    verification), while all existing translated files still undergo full hard validation.
    Returns (ValidationReport, {doc_id: {uid: cleaned_text}}).
    """
    manifest = workspace.load_manifest()
    docs = workspace.load_all_document_maps()

    all_issues: List[ValidationIssue] = []
    translated_docs: Dict[str, Dict[str, str]] = {}
    checked_files = 0
    checked_units = 0

    for doc in docs:
        t_path = workspace.translated_path(doc)
        if not t_path.is_file():
            if not partial:
                all_issues.append(
                    ValidationIssue(
                        severity="error",
                        code="MISSING_FILE",
                        doc_id=doc.doc_id,
                        rel_path=doc.rel_txt_path,
                        uid=None,
                        message=f"缺少译文文件：{t_path}",
                    )
                )
            continue

        checked_files += 1
        checked_units += len(doc.units)
        content = t_path.read_text(encoding="utf-8")
        doc_issues, cleaned = validate_document(
            doc,
            content,
            target_encoding=doc.encoding or manifest.encoding,
            allow_empty=allow_empty,
        )
        all_issues.extend(doc_issues)
        translated_docs[doc.doc_id] = cleaned

    if partial and checked_files == 0:
        all_issues.append(
            ValidationIssue(
                severity="error",
                code="NO_TRANSLATED_FILES",
                doc_id="",
                rel_path="04_translated",
                uid=None,
                message="尚未在 04_translated/ 找到任何已译文档，无法生成最小补丁。",
            )
        )

    has_errors = any(i.severity == "error" for i in all_issues)
    report = ValidationReport(
        ok=not has_errors,
        checked_files=checked_files,
        checked_units=checked_units,
        issues=all_issues,
    )
    return report, translated_docs
