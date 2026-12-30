"""Standalone single-game adapter for Avarice Dungeon (RPG Maker MV + rr_cs.js .x tables)."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from adapters.base import GameAdapter
from core.ir_codec import format_anchored_text
from core.models import (
    DetectionResult,
    DocumentIR,
    ExtractOptions,
    InjectOptions,
    ProjectManifest,
    TextUnit,
)
from core.token_guard import extract_critical_tokens
from core.workspace import GameWorkspace

_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_SEPARATOR_ONLY_RE = re.compile(r"^[\s△▲▽▼■□◆◇●○★☆＿_\-=*~〜・…\|/\\]+$")
_D_TEXT_SIZE_RE = re.compile(r"^(.*?)(?:\s+(\d+))?$")
_FONT_PATCH_START = "/* GameLoc Chinese Font Patch Start */"
_FONT_PATCH_END = "/* GameLoc Chinese Font Patch End */"
_FONT_PATCH_BLOCK_RE = re.compile(
    re.escape(_FONT_PATCH_START) + r".*?" + re.escape(_FONT_PATCH_END) + r"\s*",
    re.S,
)

_CARD_FILES: Tuple[str, ...] = ("c01.x", "c02.x", "c03.x", "c04.x", "c09.x", "c0x.x")
_CARD_COLS: Tuple[int, ...] = (8, 9, 10, 11, 12)
_SKILL_COLS: Tuple[int, ...] = (6, 7, 8, 9, 10, 11)
_KEYWORD_COLS: Tuple[int, ...] = (1, 2)
_CARD_DEBUFF_COLS: Tuple[int, ...] = (1, 3, 4, 5, 6)
_SET_DE_COLS: Tuple[int, ...] = (1, 2, 3, 4, 5)
_ACT_COLS: Tuple[int, ...] = (6, 14)
_DTB_COLS: Tuple[int, ...] = (1, 8)
_OP_COLS: Tuple[int, ...] = (1, 2, 3, 4, 5)
_SYOUHAI_COLS: Tuple[int, ...] = (1,)
_SENTAKU_COLS: Tuple[int, ...] = (8, 9, 10, 11, 12)
_EV_SET_ALLOWED_HEN1 = frozenset({"title", "com", "comadd", "sel1", "sel2", "sel3", "sel4"})
_DEFEAT_GROUP_SIZE = 8


def _is_translatable_ja(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    s = text.strip()
    if not s or s == "0":
        return False
    if _SEPARATOR_ONLY_RE.match(s):
        return False
    return _JP_CHAR_RE.search(s) is not None


def _sanitize_x_cell(text: str) -> str:
    """Sanitize a cell value for rr_cs.js raw split(',') parsing."""
    s = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace(",", "，")
    return s


def _read_x_lines(path: Path) -> Tuple[List[str], str, bool]:
    """Read a .x file preserving raw line endings and BOM flag."""
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing_nl = text.endswith(newline)
    lines = text.split(newline)
    if trailing_nl and lines and lines[-1] == "":
        lines = lines[:-1]
    return lines, newline, has_bom


def _write_x_lines(path: Path, lines: Sequence[str], newline: str, has_bom: bool, had_trailing_nl: bool) -> None:
    content = newline.join(lines)
    if had_trailing_nl:
        content += newline
    enc = "utf-8-sig" if has_bom else "utf-8"
    path.write_bytes(content.encode(enc))


def _copy_if_exists(src: Path, dst: Path) -> bool:
    if not src.is_file():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def _parse_d_text(param: str) -> Optional[Tuple[str, str]]:
    """Parse 'D_TEXT <body text> [optional trailing font size]'."""
    if not param.startswith("D_TEXT "):
        return None
    rest = param[7:]
    m = _D_TEXT_SIZE_RE.match(rest)
    if not m:
        return None
    body = m.group(1)
    size_str = m.group(2) or ""
    return body, size_str


def _patch_gamefont_css(raw_css: str) -> str:
    """Idempotently append GameLoc Chinese font fallback block for GameFont."""
    cleaned = _FONT_PATCH_BLOCK_RE.sub("", raw_css).rstrip()
    block = (
        f"{_FONT_PATCH_START}\n"
        "@font-face {\n"
        "    font-family: GameFont;\n"
        '    src: local("Microsoft YaHei"), local("Microsoft YaHei UI"), '
        'local("SimHei"), local("Noto Sans CJK SC");\n'
        "    unicode-range: U+4E00-9FFF, U+3000-303F, U+FF00-FFEF;\n"
        "}\n"
        f"{_FONT_PATCH_END}\n"
    )
    return (cleaned + "\n\n" + block) if cleaned else block


class AvariceDungeonAdapter(GameAdapter):
    """Standalone adapter for Avarice Dungeon (RPG Maker MV + rr_cs.js comma tables)."""

    name: str = "avarice_dungeon"
    family = "rpg"
    priority: int = 19

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        required = (
            game_dir / "www" / "js" / "plugins" / "rr_cs.js",
            game_dir / "data" / "yuu.x",
            game_dir / "data" / "set_card.x",
            game_dir / "data" / "ser.x",
        )
        if not all(p.is_file() for p in required):
            return None
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label="Avarice Dungeon (RPG Maker MV + rr_cs)",
            confidence=0.98,
            encoding="utf-8-sig",
            details={
                "has_rr_cs": True,
                "data_dir": str(game_dir / "data"),
            },
        )

    def _snapshot_source_files(self, game_dir: Path, unpacked_dir: Path) -> List[str]:
        data_dir = game_dir / "data"
        copied: List[str] = []
        if data_dir.is_dir():
            for p in sorted(data_dir.glob("*.x")):
                name_l = p.name.lower()
                if name_l.endswith("_e.x") or name_l.endswith("_en.x") or name_l == "evck.x":
                    continue
                rel = f"data/{p.name}"
                if _copy_if_exists(p, unpacked_dir / rel):
                    copied.append(rel)

        for rel in (
            "www/data/System.json",
            "www/data/CommonEvents.json",
            "www/fonts/gamefont.css",
        ):
            if _copy_if_exists(game_dir / rel, unpacked_dir / rel):
                copied.append(rel)
        return copied

    def _extract_x_columns(
        self,
        unpacked_dir: Path,
        rel_file: str,
        target_cols: Sequence[int],
        units: List[TextUnit],
        seq_ref: List[int],
        *,
        skip_header: bool = True,
        row_filter: Optional[Any] = None,
    ) -> None:
        fp = unpacked_dir / rel_file
        if not fp.is_file():
            return
        lines, _newline, _has_bom = _read_x_lines(fp)
        start_idx = 1 if skip_header else 0
        for row_idx in range(start_idx, len(lines)):
            line = lines[row_idx]
            if not line:
                continue
            cols = line.split(",")
            if row_filter is not None and not row_filter(cols):
                continue
            for col_idx in target_cols:
                if col_idx >= len(cols):
                    continue
                cell = cols[col_idx]
                if not _is_translatable_ja(cell):
                    continue
                seq_ref[0] += 1
                units.append(
                    TextUnit(
                        uid=f"{seq_ref[0]:04d}",
                        source=cell,
                        field_name=f"col_{col_idx}",
                        context=f"{Path(rel_file).name}:L{row_idx + 1}:C{col_idx}",
                        tokens=extract_critical_tokens(cell, profile="rpg"),
                        meta={
                            "op": "x_cell",
                            "rel_file": rel_file,
                            "row_index": row_idx,
                            "col_index": col_idx,
                            "expected_cols": len(cols),
                        },
                    )
                )

    def _build_doc(
        self,
        doc_id: str,
        doc_kind: str,
        rel_txt_path: str,
        source_file: str,
        units: List[TextUnit],
    ) -> Optional[DocumentIR]:
        if not units:
            return None
        return DocumentIR(
            doc_id=doc_id,
            doc_kind=doc_kind,
            rel_txt_path=rel_txt_path,
            source_file=source_file,
            token_profile="rpg",
            encoding="utf-8-sig",
            units=units,
        )

    def _extract_mv_ui_doc(self, unpacked_dir: Path) -> Optional[DocumentIR]:
        units: List[TextUnit] = []
        seq = 0

        def _add(text: str, field_name: str, context: str, meta: Dict[str, Any]) -> None:
            nonlocal seq
            seq += 1
            units.append(
                TextUnit(
                    uid=f"{seq:04d}",
                    source=text,
                    field_name=field_name,
                    context=context,
                    tokens=extract_critical_tokens(text, profile="rpg"),
                    meta=meta,
                )
            )

        sys_rel = "www/data/System.json"
        sys_fp = unpacked_dir / sys_rel
        if sys_fp.is_file():
            sys_data = json.loads(sys_fp.read_text(encoding="utf-8-sig"))
            title = sys_data.get("gameTitle")
            if _is_translatable_ja(title):
                _add(
                    title,
                    "gameTitle",
                    "System.gameTitle",
                    {"op": "mv_sys_field", "rel_file": sys_rel, "field": "gameTitle"},
                )
            terms = sys_data.get("terms")
            if isinstance(terms, dict):
                for tkey in ("basic", "commands", "params"):
                    arr = terms.get(tkey)
                    if not isinstance(arr, list):
                        continue
                    for idx, val in enumerate(arr):
                        if _is_translatable_ja(val):
                            _add(
                                val,
                                f"terms.{tkey}",
                                f"System.terms.{tkey}[{idx}]",
                                {
                                    "op": "mv_sys_terms_list",
                                    "rel_file": sys_rel,
                                    "field": tkey,
                                    "index": idx,
                                },
                            )
                msgs = terms.get("messages")
                if isinstance(msgs, dict):
                    for mkey, val in msgs.items():
                        if _is_translatable_ja(val):
                            _add(
                                val,
                                f"terms.messages.{mkey}",
                                f"System.terms.messages.{mkey}",
                                {
                                    "op": "mv_sys_terms_msg",
                                    "rel_file": sys_rel,
                                    "field": mkey,
                                },
                            )

        ce_rel = "www/data/CommonEvents.json"
        ce_fp = unpacked_dir / ce_rel
        if ce_fp.is_file():
            ce_data = json.loads(ce_fp.read_text(encoding="utf-8-sig"))
            if isinstance(ce_data, list):
                for ev_idx, ev in enumerate(ce_data):
                    if not isinstance(ev, dict):
                        continue
                    cmd_list = ev.get("list")
                    if not isinstance(cmd_list, list):
                        continue
                    for cmd_idx, cmd in enumerate(cmd_list):
                        if not isinstance(cmd, dict):
                            continue
                        code = cmd.get("code")
                        params = cmd.get("parameters")
                        if not isinstance(params, list):
                            continue
                        if code == 356 and params and isinstance(params[0], str):
                            parsed = _parse_d_text(params[0])
                            if parsed is not None:
                                body, size_str = parsed
                                if _is_translatable_ja(body):
                                    _add(
                                        body,
                                        "d_text",
                                        f"CE#{ev_idx}.cmd[{cmd_idx}].D_TEXT",
                                        {
                                            "op": "mv_ce_dtext",
                                            "rel_file": ce_rel,
                                            "ev_index": ev_idx,
                                            "cmd_index": cmd_idx,
                                            "size_str": size_str,
                                        },
                                    )
                        elif code == 102 and params and isinstance(params[0], list):
                            for ch_idx, ch_text in enumerate(params[0]):
                                if _is_translatable_ja(ch_text):
                                    _add(
                                        ch_text,
                                        "choice",
                                        f"CE#{ev_idx}.cmd[{cmd_idx}].choice[{ch_idx}]",
                                        {
                                            "op": "mv_ce_choice",
                                            "rel_file": ce_rel,
                                            "ev_index": ev_idx,
                                            "cmd_index": cmd_idx,
                                            "choice_index": ch_idx,
                                        },
                                    )
                        elif code == 401 and params and isinstance(params[0], str):
                            if _is_translatable_ja(params[0]):
                                _add(
                                    params[0],
                                    "dialogue",
                                    f"CE#{ev_idx}.cmd[{cmd_idx}].401",
                                    {
                                        "op": "mv_ce_401",
                                        "rel_file": ce_rel,
                                        "ev_index": ev_idx,
                                        "cmd_index": cmd_idx,
                                    },
                                )

        return self._build_doc(
            "db_mv_ui",
            "database",
            "database/db_mv_ui.txt",
            "www/data/System.json+CommonEvents.json",
            units,
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        self._snapshot_source_files(game_dir, workspace.unpacked_dir)

        docs: List[DocumentIR] = []

        # --- Database documents ---
        def _extract_group(
            doc_id: str,
            doc_kind: str,
            rel_txt: str,
            specs: Sequence[Tuple[str, Sequence[int], Optional[Any]]],
        ) -> None:
            units: List[TextUnit] = []
            seq_ref = [0]
            for rel_file, cols, flt in specs:
                self._extract_x_columns(
                    workspace.unpacked_dir,
                    rel_file,
                    cols,
                    units,
                    seq_ref,
                    skip_header=True,
                    row_filter=flt,
                )
            src_label = "+".join(Path(s[0]).name for s in specs)
            doc = self._build_doc(doc_id, doc_kind, rel_txt, src_label, units)
            if doc is not None:
                docs.append(doc)

        _extract_group(
            "db_cards",
            "database",
            "database/db_cards.txt",
            [(f"data/{fn}", _CARD_COLS, None) for fn in _CARD_FILES],
        )
        _extract_group(
            "db_skills",
            "database",
            "database/db_skills.txt",
            [("data/s01.x", _SKILL_COLS, None)],
        )
        _extract_group(
            "db_keywords",
            "database",
            "database/db_keywords.txt",
            [("data/set_card.x", _KEYWORD_COLS, None)],
        )
        _extract_group(
            "db_debuffs",
            "database",
            "database/db_debuffs.txt",
            [
                ("data/set_card_debuff.x", _CARD_DEBUFF_COLS, None),
                ("data/set_de.x", _SET_DE_COLS, None),
            ],
        )
        _extract_group(
            "db_enemy_actions",
            "database",
            "database/db_enemy_actions.txt",
            [("data/act0.x", _ACT_COLS, None)],
        )
        _extract_group(
            "db_system_x",
            "database",
            "database/db_system_x.txt",
            [
                ("data/dtb.x", _DTB_COLS, None),
                ("data/op.x", _OP_COLS, None),
                ("data/syouhai.x", _SYOUHAI_COLS, None),
                ("data/sentaku.x", _SENTAKU_COLS, None),
            ],
        )

        mv_ui_doc = self._extract_mv_ui_doc(workspace.unpacked_dir)
        if mv_ui_doc is not None:
            docs.append(mv_ui_doc)

        # --- Script documents ---
        def _is_com_s(cols: Sequence[str]) -> bool:
            return len(cols) > 4 and cols[2] == "s"

        def _is_ev_set_visible(cols: Sequence[str]) -> bool:
            return len(cols) > 4 and cols[2] == "ev_set" and cols[3] in _EV_SET_ALLOWED_HEN1

        _extract_group("sc_st", "script", "scripts/sc_st.txt", [("data/st.x", (4,), _is_com_s)])
        _extract_group("sc_yuu", "script", "scripts/sc_yuu.txt", [("data/yuu.x", (4,), _is_com_s)])
        _extract_group("sc_ev_000", "script", "scripts/sc_ev_000.txt", [("data/ev_000.x", (4,), _is_ev_set_visible)])
        _extract_group("sc_ser", "script", "scripts/sc_ser.txt", [("data/ser.x", (4,), None)])
        _extract_group("sc_serhan", "script", "scripts/sc_serhan.txt", [("data/serhan.x", (4,), None)])

        # Group defeat scenario files o*.x (8 per document)
        o_files = sorted(
            p.name
            for p in (workspace.unpacked_dir / "data").glob("o*.x")
            if re.match(r"^o\d+\.x$", p.name.lower())
        )
        for g_idx in range(0, len(o_files), _DEFEAT_GROUP_SIZE):
            chunk = o_files[g_idx : g_idx + _DEFEAT_GROUP_SIZE]
            num = g_idx // _DEFEAT_GROUP_SIZE + 1
            doc_id = f"sc_defeat_o_{num:02d}"
            _extract_group(
                doc_id,
                "script",
                f"scripts/{doc_id}.txt",
                [(f"data/{fn}", (4,), _is_com_s) for fn in chunk],
            )

        # Persist anchored .txt & document maps
        for doc in docs:
            out_txt = workspace.to_translate_path(doc)
            out_txt.parent.mkdir(parents=True, exist_ok=True)
            out_txt.write_text(format_anchored_text(doc), encoding="utf-8")
            workspace.save_document_map(doc)

        project_name = game_dir.name
        manifest = ProjectManifest(
            project_name=project_name,
            game_dir=str(game_dir),
            adapter_name=self.name,
            engine_family=self.family,
            engine_label="Avarice Dungeon (RPG Maker MV + rr_cs)",
            encoding="utf-8-sig",
            state="extracted",
            documents=[
                {
                    "doc_id": d.doc_id,
                    "doc_kind": d.doc_kind,
                    "rel_txt_path": d.rel_txt_path,
                    "source_file": d.source_file,
                    "unit_count": len(d.units),
                    "token_profile": d.token_profile,
                    "encoding": d.encoding,
                }
                for d in docs
            ],
        )
        workspace.save_manifest(manifest)
        return docs

    def inject(
        self,
        workspace: GameWorkspace,
        translated_docs: Dict[str, Dict[str, str]],
        options: Optional[InjectOptions] = None,
    ) -> List[Path]:
        workspace.assert_adapter_locked(self.name)
        partial = bool((options.extra if options and options.extra else {}).get("partial", False))

        docs = workspace.load_all_document_maps()
        x_edits: Dict[str, List[Tuple[TextUnit, str]]] = {}
        json_edits: Dict[str, List[Tuple[TextUnit, str]]] = {}

        for doc in docs:
            if doc.doc_id not in translated_docs:
                if partial:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                op = str(unit.meta.get("op", ""))
                rel_file = str(unit.meta["rel_file"])
                if op == "x_cell":
                    x_edits.setdefault(rel_file, []).append((unit, uid_map[unit.uid]))
                elif op.startswith("mv_"):
                    json_edits.setdefault(rel_file, []).append((unit, uid_map[unit.uid]))
                else:
                    raise ValueError(f"未知回封操作：{op}")

        outputs: List[Path] = []

        # Write patched .x files with strict column count guard
        for rel_file, pairs in sorted(x_edits.items()):
            src_fp = workspace.unpacked_dir / rel_file
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始只读备份：{src_fp}")
            raw_text = src_fp.read_bytes().decode("utf-8-sig")
            lines, newline, has_bom = _read_x_lines(src_fp)
            had_trailing_nl = raw_text.endswith(newline)

            orig_col_counts = [len(ln.split(",")) for ln in lines]
            for unit, new_text in pairs:
                r_idx = int(unit.meta["row_index"])
                c_idx = int(unit.meta["col_index"])
                expected = int(unit.meta["expected_cols"])
                cols = lines[r_idx].split(",")
                if len(cols) != expected:
                    raise ValueError(
                        f"{rel_file} 第 {r_idx + 1} 行列数异常：当前 {len(cols)} != 预期 {expected}"
                    )
                cols[c_idx] = _sanitize_x_cell(new_text)
                lines[r_idx] = ",".join(cols)

            # Strict per-row column verification
            for r_idx, ln in enumerate(lines):
                new_cnt = len(ln.split(","))
                if new_cnt != orig_col_counts[r_idx]:
                    raise ValueError(
                        f"{rel_file} 回写后第 {r_idx + 1} 行列数发生变化："
                        f"{new_cnt} != 原始 {orig_col_counts[r_idx]}"
                    )

            out_fp = workspace.patch_output_dir / rel_file
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            _write_x_lines(out_fp, lines, newline, has_bom, had_trailing_nl)
            outputs.append(out_fp)

        # Write patched MV JSON files
        for rel_file, pairs in sorted(json_edits.items()):
            src_fp = workspace.unpacked_dir / rel_file
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始只读备份：{src_fp}")
            data = json.loads(src_fp.read_text(encoding="utf-8-sig"))
            for unit, new_text in pairs:
                m = unit.meta
                op = m["op"]
                if op == "mv_sys_field":
                    data[m["field"]] = new_text
                elif op == "mv_sys_terms_list":
                    data["terms"][m["field"]][int(m["index"])] = new_text
                elif op == "mv_sys_terms_msg":
                    data["terms"]["messages"][m["field"]] = new_text
                elif op == "mv_ce_dtext":
                    safe_body = new_text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
                    safe_body = safe_body.replace(" ", "\u3000")
                    size_str = str(m.get("size_str") or "")
                    cmd_str = f"D_TEXT {safe_body} {size_str}" if size_str else f"D_TEXT {safe_body}"
                    data[int(m["ev_index"])]["list"][int(m["cmd_index"])]["parameters"][0] = cmd_str
                elif op == "mv_ce_choice":
                    data[int(m["ev_index"])]["list"][int(m["cmd_index"])]["parameters"][0][
                        int(m["choice_index"])
                    ] = new_text
                elif op == "mv_ce_401":
                    data[int(m["ev_index"])]["list"][int(m["cmd_index"])]["parameters"][0] = new_text
                else:
                    raise ValueError(f"未知 MV 回封操作：{op}")

            rendered = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            json.loads(rendered)  # Self-verify JSON validity
            out_fp = workspace.patch_output_dir / rel_file
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_text(rendered, encoding="utf-8")
            outputs.append(out_fp)

        # Idempotent Chinese font fallback in gamefont.css
        css_rel = "www/fonts/gamefont.css"
        css_src = workspace.unpacked_dir / css_rel
        if css_src.is_file():
            raw_css = css_src.read_text(encoding="utf-8-sig")
            patched_css = _patch_gamefont_css(raw_css)
            css_out = workspace.patch_output_dir / css_rel
            css_out.parent.mkdir(parents=True, exist_ok=True)
            css_out.write_text(patched_css, encoding="utf-8")
            outputs.append(css_out)

        return outputs
