"""
Lightweight 1-hop chained terminology graph for RPG/ADV localization.

Builds `02_extracted/term_graph.json` from database documents + `glossary.json`:
  - Nodes: canonical database terms (`Actors`, `Items`, `Weapons`, `Armors`, `Skills`,
    `States`, `Classes`, `Enemies`, `MapInfos` names) with length >= 2 and not in stopwords.
  - Directed edges `A -> B`: entity A's explanatory fields (`description`, `message1..4`,
    `note`, `nickname`, `profile`) reference canonical term B.
  - Guardrails (strictly enforced at both build & query time):
      1. Strict 1-hop (`max_hops = 1`, zero transitive recursion A -> B -> C).
      2. Length >= 2 & generic stopword filter to prevent noisy triggers.
      3. Per-chunk hard quota cap: `max_direct = 40` + `max_chained = 20` (<= 60 total).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .glossary import GLOSSARY_FIELD_NAMES, export_workspace_glossary
from .models import DocumentIR, TextUnit
from .workspace import GameWorkspace

TERM_GRAPH_FILENAME = "term_graph.json"
MAX_HOPS = 1
MIN_TERM_LEN = 2
DEFAULT_MAX_DIRECT = 40
DEFAULT_MAX_CHAINED = 20

# Generic UI / stat / noisy terms that must never act as chaining triggers or chained targets
GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "HP", "MP", "SP", "TP", "LV", "Lv", "EXP", "Exp",
        "ATK", "DEF", "MAT", "MDF", "AGI", "LUK", "STR", "INT", "DEX", "VIT",
        "ON", "OFF", "OK", "NO", "YES", "TEST", "test", "None", "null",
        "攻撃", "防御", "回復", "逃げる", "戦う", "アイテム", "スキル", "装備",
        "状態", "能力", "主人公", "なし", "無し", "通常", "特殊", "魔法", "物理",
        "味方", "敵", "全体", "単体", "自分", "最大HP", "最大MP", "レベル",
        "経験値", "お金", "はい", "いいえ", "基本", "設定", "終了", "戻る",
        "決定", "キャンセル", "セーブ", "ロード", "タイトル", "ゲーム終了",
    }
)

_PURE_NOISE_RE = re.compile(r"^[\s0-9A-Za-z_\-=+*/\\.,:;!?()\[\]{}【】「」『』<>~^@#$%&|]+$")
_PURE_KATAKANA_RE = re.compile(r"^[\u30A1-\u30FA\u30FC]+$")
_KATAKANA_CHAR_RE = re.compile(r"[\u30A1-\u30FA\u30FC]")
_TERM_PREFIX_RE = re.compile(r"^(?:Lv[\d?？]+\s+|✖\s*)")
_TERM_TRAILING_DIGITS_RE = re.compile(r"[0-9０-９]+$")
_CONTROL_CODE_RE = re.compile(r"\\[A-Za-z]+\[[^\]]*\]|%\d+|\{\d+\}")
_EXPLANATORY_FIELDS = {
    "description",
    "profile",
    "note",
    "nickname",
    "message",
    "message1",
    "message2",
    "message3",
    "message4",
}


def is_valid_graph_term(term: str) -> bool:
    """Return True if term is eligible for term-graph edges and 1-hop chaining."""
    s = term.strip()
    if len(s) < MIN_TERM_LEN:
        return False
    if s in GENERIC_STOPWORDS or s.upper() in GENERIC_STOPWORDS:
        return False
    # Exclude pure ASCII/number/symbol tokens unless >= 4 chars with letters (e.g. "Setaria")
    if _PURE_NOISE_RE.match(s):
        if len(s) >= 4 and any(ch.isalpha() for ch in s):
            return True
        return False
    return True


def _build_prefix_index(terms: List[str]) -> Dict[str, List[str]]:
    """Index terms by their 2-char prefix (sorted longest-first per bucket) for O(text_len) scanning."""
    index: Dict[str, List[str]] = {}
    for t in sorted(set(terms), key=len, reverse=True):
        if len(t) < 2:
            continue
        pref = t[:2]
        index.setdefault(pref, []).append(t)
    return index


def _term_root_key(src: str) -> str:
    """Normalize a term to its root key by stripping leading `LvXX ` / `✖` and trailing 1-digit variant index."""
    s = (src or "").strip()
    s = _TERM_PREFIX_RE.sub("", s).strip()
    m = _TERM_TRAILING_DIGITS_RE.search(s)
    if m and len(m.group(0)) == 1:
        candidate = s[: m.start()].strip()
        if len(candidate) >= 4:
            s = candidate
    return s or (src or "").strip()


def _scan_terms_in_text(text: str, prefix_index: Dict[str, List[str]]) -> List[str]:
    """Find all indexed terms occurring as substrings in `text`, returned longest-first without duplicates.

    Short pure-katakana terms (len <= 4, e.g. `マスター`) enforce katakana word boundaries so they
    do not falsely trigger inside longer katakana compounds (e.g. `ギルドマスター`), while longer
    proper-noun katakana stems (len >= 5, e.g. `ミノタウロス`, `グリュプス`, `ファントム`,
    `オウドラゴン`) remain matchable inside compound names like `ミノタウロスパワー`.
    """
    if not text or not prefix_index:
        return []
    found: Set[str] = set()
    n = len(text)
    for i in range(n - 1):
        bucket = prefix_index.get(text[i : i + 2])
        if not bucket:
            continue
        for term in bucket:
            if term in found:
                continue
            if text.startswith(term, i):
                if _PURE_KATAKANA_RE.match(term) and len(term) <= 4:
                    prev_ch = text[i - 1] if i > 0 else ""
                    next_idx = i + len(term)
                    next_ch = text[next_idx] if next_idx < n else ""
                    if (prev_ch and _KATAKANA_CHAR_RE.match(prev_ch)) or (
                        next_ch and _KATAKANA_CHAR_RE.match(next_ch)
                    ):
                        continue
                found.add(term)
    return sorted(found, key=len, reverse=True)


def _group_database_entities(doc: DocumentIR) -> List[Tuple[List[str], str]]:
    """
    Group units of a database DocumentIR by entity (`context` or `meta.index`).
    Returns list of `(entity_names, combined_explanatory_text)`.
    """
    groups: Dict[str, List[TextUnit]] = {}
    order: List[str] = []

    for idx, u in enumerate(doc.units):
        key = (u.context or "").strip()
        if not key and isinstance(u.meta, dict) and "index" in u.meta:
            key = f"{doc.doc_id}#{u.meta['index']}"
        if not key:
            key = f"{doc.doc_id}#u{idx}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(u)

    entities: List[Tuple[List[str], str]] = []
    for key in order:
        units = groups[key]
        names: List[str] = []
        explanations: List[str] = []
        for u in units:
            fname = (u.field_name or "").strip()
            src = u.source.strip()
            if not src:
                continue
            if fname in ("name", "displayName", "display_name"):
                names.append(src)
            elif fname in _EXPLANATORY_FIELDS or (fname and fname not in GLOSSARY_FIELD_NAMES):
                explanations.append(src)
        if names and explanations:
            entities.append((names, "\n".join(explanations)))
    return entities


def build_workspace_term_graph(workspace: GameWorkspace) -> Tuple[Path, Dict[str, Any]]:
    """
    Build `02_extracted/term_graph.json` from workspace database documents and `glossary.json`.
    """
    glossary_path = workspace.extracted_dir / "glossary.json"
    if not glossary_path.is_file():
        export_workspace_glossary(workspace)

    raw_glossary = json.loads(glossary_path.read_text(encoding="utf-8"))
    entries = raw_glossary if isinstance(raw_glossary, list) else raw_glossary.get("entries", [])

    valid_nodes: Set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        src = str(item.get("source") or "").strip()
        if is_valid_graph_term(src):
            valid_nodes.add(src)

    prefix_index = _build_prefix_index(list(valid_nodes))
    edges_map: Dict[str, List[str]] = {}
    edge_sets: Dict[str, Set[str]] = {}

    docs = workspace.load_all_document_maps()
    for doc in docs:
        if doc.doc_kind != "database":
            continue
        for names, explanation in _group_database_entities(doc):
            cleaned_exp = _CONTROL_CODE_RE.sub(" ", explanation)
            referenced = _scan_terms_in_text(cleaned_exp, prefix_index)
            if not referenced:
                continue
            for name in names:
                if name not in valid_nodes:
                    continue
                bucket = edge_sets.setdefault(name, set())
                for ref in referenced:
                    if ref == name:
                        continue
                    # Skip trivial substring of the entity's own name (already matched directly if name appears)
                    if ref in name:
                        continue
                    bucket.add(ref)

    edge_count = 0
    for src, targets in sorted(edge_sets.items()):
        if not targets:
            continue
        ordered_targets = sorted(targets, key=lambda x: (-len(x), x))
        edges_map[src] = ordered_targets
        edge_count += len(ordered_targets)

    graph = {
        "schema_version": "1.0",
        "max_hops": MAX_HOPS,
        "node_count": len(valid_nodes),
        "edge_count": edge_count,
        "edges": edges_map,
    }

    out_path = workspace.extracted_dir / TERM_GRAPH_FILENAME
    workspace.extracted_dir.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path, graph


def load_workspace_term_graph(workspace: GameWorkspace) -> Optional[Dict[str, Any]]:
    """Load `02_extracted/term_graph.json` if present, else return None."""
    path = workspace.extracted_dir / TERM_GRAPH_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def match_terms_with_chain(
    text: str,
    glossary_pairs: List[Tuple[str, str]],
    graph: Optional[Dict[str, Any]] = None,
    *,
    max_direct: int = DEFAULT_MAX_DIRECT,
    max_chained: int = DEFAULT_MAX_CHAINED,
) -> List[Dict[str, str]]:
    """
    Dynamically scan `text` against `glossary_pairs` and expand directly matched terms
    by strictly 1 hop via `graph["edges"]`.

    Returns list of dicts:
      {"source": src, "target": dst, "kind": "direct"|"chained", "via": ""|trigger_src}
    Total length is strictly bounded by `max_direct + max_chained` (default 40 + 20 = 60).
    """
    if not text or not glossary_pairs:
        return []

    glossary_map: Dict[str, str] = {}
    for src, dst in glossary_pairs:
        s = (src or "").strip()
        d = (dst or "").strip()
        if s and d and s not in glossary_map:
            glossary_map[s] = d

    if not glossary_map:
        return []

    # Direct matching: longest terms first, using 2-char prefix index for >=2-char terms
    terms_ge2 = [s for s in glossary_map.keys() if len(s) >= 2]
    terms_len1 = [s for s in glossary_map.keys() if len(s) == 1 and s not in GENERIC_STOPWORDS]

    direct_hits = _scan_terms_in_text(text, _build_prefix_index(terms_ge2))
    for s in terms_len1:
        if s in text:
            direct_hits.append(s)

    # Prioritize non-identical translations (src != dst) before identical kanji (src == dst),
    # and prefer bare terms (without `LvXX ` / `✖` prefix) before prefixed variants so each
    # normalized root occupies at most 1 slot under the max_direct cap.
    direct_hits_ordered = sorted(
        direct_hits,
        key=lambda s: (
            0 if glossary_map.get(s, "") != s else 1,
            1 if _TERM_PREFIX_RE.match(s) else 0,
            -len(s),
        ),
    )

    direct_items: List[Dict[str, str]] = []
    direct_set: Set[str] = set()
    direct_roots: Set[str] = set()
    for src in direct_hits_ordered:
        if len(direct_items) >= max_direct:
            break
        if src in direct_set:
            continue
        root = _term_root_key(src)
        if root in direct_roots:
            continue
        direct_roots.add(root)
        direct_set.add(src)
        direct_items.append(
            {
                "source": src,
                "target": glossary_map[src],
                "kind": "direct",
                "via": "",
            }
        )

    # Strict 1-hop chained expansion (no recursion: only neighbors of direct_items)
    chained_items: List[Dict[str, str]] = []
    chained_set: Set[str] = set()
    edges = (graph or {}).get("edges") if isinstance(graph, dict) else None

    if isinstance(edges, dict) and max_chained > 0:
        for item in direct_items:
            if len(chained_items) >= max_chained:
                break
            trigger = item["source"]
            if not is_valid_graph_term(trigger):
                continue
            neighbors = edges.get(trigger)
            if not isinstance(neighbors, list):
                continue
            for nbr in neighbors:
                if len(chained_items) >= max_chained:
                    break
                if not isinstance(nbr, str):
                    continue
                if nbr in direct_set or nbr in chained_set:
                    continue
                if not is_valid_graph_term(nbr):
                    continue
                dst = glossary_map.get(nbr)
                if not dst:
                    continue
                chained_set.add(nbr)
                chained_items.append(
                    {
                        "source": nbr,
                        "target": dst,
                        "kind": "chained",
                        "via": trigger,
                    }
                )

    return direct_items + chained_items


def format_matched_terms(items: List[Dict[str, str]]) -> List[str]:
    """Format matched terms for prompt injection, annotating 1-hop chained origins."""
    lines: List[str] = []
    for item in items:
        if item.get("kind") == "chained" and item.get("via"):
            lines.append(f"- {item['source']} => {item['target']}（连锁自：{item['via']}）")
        else:
            lines.append(f"- {item['source']} => {item['target']}")
    return lines
