r"""
RPG Maker MV / MZ (www/data/*.json or data/*.json) pure-Python bidirectional adapter.

Zero third-party dependencies (Python 3 stdlib only).
- Automatically detects both RPG Maker MV (www/data/System.json) and MZ (data/System.json)
- Extracts database channel (Actors, Classes, Skills, Items, Weapons, Armors, Enemies,
  States, System, MapInfos) into 03_to_translate/database/
- Extracts scripts channel (CommonEvents, Troops, MapNNN) into 03_to_translate/scripts/
  with consecutive Show Text (401) / Scrolling Text (405) blocks merged, MZ speaker tags
  (code 101 parameters[4]), Show Choices (102), and Actor Name changes (320/324)
- Protects RPG Maker control codes (\V[n], \N[n], \C[n], \I[n], \P[n], <NoteTag>)
- Injects directly into 05_patch_output/www/data/*.json (MV) or 05_patch_output/data/*.json (MZ)
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from adapters.base import GameAdapter
from core.ir_codec import format_anchored_text
from core.models import (
    DetectionResult,
    DocumentIR,
    ExtractOptions,
    InjectOptions,
    MarkerEntry,
    ProjectManifest,
    TextUnit,
)
from core.token_guard import extract_critical_tokens
from core.workspace import GameWorkspace

DATABASE_SPECS: Dict[str, List[str]] = {
    "Actors.json": ["name", "nickname", "profile"],
    "Classes.json": ["name"],
    "Skills.json": ["name", "description", "message1", "message2"],
    "Items.json": ["name", "description"],
    "Weapons.json": ["name", "description"],
    "Armors.json": ["name", "description"],
    "Enemies.json": ["name"],
    "States.json": ["name", "message1", "message2", "message3", "message4"],
}


def _is_nonempty(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _extract_database_json(filename: str, data: Any, fields: List[str]) -> Optional[DocumentIR]:
    if not isinstance(data, list):
        return None
    stem = Path(filename).stem
    units: List[TextUnit] = []
    seq = 0

    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        item_id = item.get("id", idx)
        for field in fields:
            val = item.get(field)
            if not _is_nonempty(val):
                continue
            seq += 1
            units.append(
                TextUnit(
                    uid=f"{seq:04d}",
                    source=val,
                    field_name=field,
                    context=f"{stem}#{item_id:04d}" if isinstance(item_id, int) else f"{stem}#{idx}",
                    tokens=extract_critical_tokens(val, profile="rpg"),
                    meta={
                        "json_file": filename,
                        "op": "array_field",
                        "index": idx,
                        "field": field,
                    },
                )
            )

    if not units:
        return None

    return DocumentIR(
        doc_id=f"db_{stem}",
        doc_kind="database",
        rel_txt_path=f"database/{stem}.txt",
        source_file=filename,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"json_file": filename},
    )


def _extract_system_json(filename: str, data: Any) -> Optional[DocumentIR]:
    if not isinstance(data, dict):
        return None
    units: List[TextUnit] = []
    seq = 0

    def _add(txt: str, field_name: str, context: str, meta: Dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=txt,
                field_name=field_name,
                context=context,
                tokens=extract_critical_tokens(txt, profile="rpg"),
                meta=meta,
            )
        )

    for key in ("gameTitle", "currencyUnit"):
        if _is_nonempty(data.get(key)):
            _add(
                data[key],
                key,
                f"System.{key}",
                {"json_file": filename, "op": "root_field", "field": key},
            )

    for list_key in ("elements", "skillTypes", "weaponTypes", "armorTypes", "equipTypes"):
        arr = data.get(list_key)
        if not isinstance(arr, list):
            continue
        for idx, val in enumerate(arr):
            if _is_nonempty(val):
                _add(
                    val,
                    list_key,
                    f"System.{list_key}[{idx}]",
                    {"json_file": filename, "op": "root_list_item", "field": list_key, "index": idx},
                )

    terms = data.get("terms")
    if isinstance(terms, dict):
        for tkey in ("basic", "params", "commands"):
            arr = terms.get(tkey)
            if not isinstance(arr, list):
                continue
            for idx, val in enumerate(arr):
                if _is_nonempty(val):
                    _add(
                        val,
                        f"terms.{tkey}",
                        f"System.terms.{tkey}[{idx}]",
                        {"json_file": filename, "op": "terms_list_item", "field": tkey, "index": idx},
                    )
        msgs = terms.get("messages")
        if isinstance(msgs, dict):
            for mkey, val in msgs.items():
                if _is_nonempty(val):
                    _add(
                        val,
                        f"terms.messages.{mkey}",
                        f"System.terms.messages.{mkey}",
                        {"json_file": filename, "op": "terms_msg_item", "field": mkey},
                    )

    if not units:
        return None

    return DocumentIR(
        doc_id="db_System",
        doc_kind="database",
        rel_txt_path="database/System.txt",
        source_file=filename,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"json_file": filename},
    )


def _extract_mapinfos_json(filename: str, data: Any) -> Optional[DocumentIR]:
    if not isinstance(data, list):
        return None
    units: List[TextUnit] = []
    seq = 0
    for idx, info in enumerate(data):
        if not isinstance(info, dict):
            continue
        val = info.get("name")
        if not _is_nonempty(val):
            continue
        seq += 1
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=val,
                field_name="name",
                context=f"MapInfo#{info.get('id', idx)}",
                tokens=extract_critical_tokens(val, profile="rpg"),
                meta={
                    "json_file": filename,
                    "op": "array_field",
                    "index": idx,
                    "field": "name",
                },
            )
        )
    if not units:
        return None
    return DocumentIR(
        doc_id="db_MapInfos",
        doc_kind="database",
        rel_txt_path="database/MapInfos.txt",
        source_file=filename,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"json_file": filename},
    )


def _extract_command_list(
    filename: str,
    cmd_list: Any,
    container_meta: Dict[str, Any],
    units: List[TextUnit],
    markers: List[MarkerEntry],
    section_header: Optional[str],
    seq_ref: List[int],
) -> None:
    if not isinstance(cmd_list, list):
        return

    emitted_header = False
    pending_speaker: Optional[str] = None

    def _next_uid() -> str:
        nonlocal emitted_header
        seq_ref[0] += 1
        uid = f"{seq_ref[0]:04d}"
        if section_header and not emitted_header:
            markers.append(MarkerEntry(before_uid=uid, text=section_header))
            emitted_header = True
        return uid

    i = 0
    n = len(cmd_list)
    while i < n:
        cmd = cmd_list[i]
        if not isinstance(cmd, dict):
            i += 1
            continue
        code = cmd.get("code")
        params = cmd.get("parameters")

        # 101 (Show Text header): in RPG Maker MZ, params[4] is the speaker name
        if code == 101 and isinstance(params, list) and len(params) >= 5 and _is_nonempty(params[4]):
            pending_speaker = params[4]
            uid = _next_uid()
            meta = dict(container_meta)
            meta.update(
                {
                    "json_file": filename,
                    "op": "cmd_param",
                    "cmd_index": i,
                    "param_index": 4,
                }
            )
            units.append(
                TextUnit(
                    uid=uid,
                    source=params[4],
                    field_name="speaker",
                    tokens=extract_critical_tokens(params[4], profile="rpg"),
                    meta=meta,
                )
            )
            i += 1
            continue

        # 401 (Show Text body) & 405 (Scrolling Text body): merge consecutive lines
        if code in (401, 405) and isinstance(params, list) and params and isinstance(params[0], str):
            start_i = i
            lines: List[str] = []
            while i < n:
                c2 = cmd_list[i]
                if not isinstance(c2, dict) or c2.get("code") != code:
                    break
                p2 = c2.get("parameters")
                if not isinstance(p2, list) or not p2 or not isinstance(p2[0], str):
                    break
                lines.append(p2[0])
                i += 1
            joined = "\n".join(lines)
            spk = pending_speaker
            pending_speaker = None
            if _is_nonempty(joined):
                uid = _next_uid()
                meta = dict(container_meta)
                meta.update(
                    {
                        "json_file": filename,
                        "op": "cmd_text_block",
                        "cmd_code": code,
                        "cmd_start": start_i,
                        "cmd_end": i,
                    }
                )
                units.append(
                    TextUnit(
                        uid=uid,
                        source=joined,
                        speaker=spk,
                        tokens=extract_critical_tokens(joined, profile="rpg"),
                        meta=meta,
                    )
                )
            continue

        pending_speaker = None

        # 102 (Show Choices)
        if code == 102 and isinstance(params, list) and params and isinstance(params[0], list):
            for c_idx, c_val in enumerate(params[0]):
                if _is_nonempty(c_val):
                    uid = _next_uid()
                    meta = dict(container_meta)
                    meta.update(
                        {
                            "json_file": filename,
                            "op": "cmd_choice",
                            "cmd_index": i,
                            "choice_index": c_idx,
                        }
                    )
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=c_val,
                            field_name=f"choice_{c_idx + 1}",
                            tokens=extract_critical_tokens(c_val, profile="rpg"),
                            meta=meta,
                        )
                    )
            i += 1
            continue

        # 320 / 324 (Change Actor Name / Nickname)
        if code in (320, 324) and isinstance(params, list) and len(params) >= 2 and _is_nonempty(params[1]):
            uid = _next_uid()
            meta = dict(container_meta)
            meta.update(
                {
                    "json_file": filename,
                    "op": "cmd_param",
                    "cmd_index": i,
                    "param_index": 1,
                }
            )
            units.append(
                TextUnit(
                    uid=uid,
                    source=params[1],
                    field_name="actor_name" if code == 320 else "actor_nickname",
                    tokens=extract_critical_tokens(params[1], profile="rpg"),
                    meta=meta,
                )
            )
            i += 1
            continue

        i += 1


def _extract_common_events_json(filename: str, data: Any) -> Optional[DocumentIR]:
    if not isinstance(data, list):
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq_ref = [0]

    for ce_idx, ce in enumerate(data):
        if not isinstance(ce, dict):
            continue
        ce_id = ce.get("id", ce_idx)
        ce_name = ce.get("name", "")
        header = f"---------- 【公共事件 #{ce_id:04d}: {ce_name}】 ----------" if isinstance(ce_id, int) else None
        _extract_command_list(
            filename=filename,
            cmd_list=ce.get("list"),
            container_meta={"container": "common_event", "ce_index": ce_idx},
            units=units,
            markers=markers,
            section_header=header,
            seq_ref=seq_ref,
        )

    if not units:
        return None
    return DocumentIR(
        doc_id="script_CommonEvents",
        doc_kind="script",
        rel_txt_path="scripts/CommonEvents.txt",
        source_file=filename,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"json_file": filename},
    )


def _extract_troops_json(filename: str, data: Any) -> Optional[DocumentIR]:
    if not isinstance(data, list):
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq_ref = [0]

    for t_idx, troop in enumerate(data):
        if not isinstance(troop, dict):
            continue
        pages = troop.get("pages")
        if not isinstance(pages, list):
            continue
        t_id = troop.get("id", t_idx)
        t_name = troop.get("name", "")
        for p_idx, page in enumerate(pages):
            if not isinstance(page, dict):
                continue
            header = f"---------- 【敌群事件 #{t_id} ({t_name}) Page {p_idx + 1}】 ----------"
            _extract_command_list(
                filename=filename,
                cmd_list=page.get("list"),
                container_meta={
                    "container": "troop_page",
                    "troop_index": t_idx,
                    "page_index": p_idx,
                },
                units=units,
                markers=markers,
                section_header=header,
                seq_ref=seq_ref,
            )

    if not units:
        return None
    return DocumentIR(
        doc_id="script_Troops",
        doc_kind="script",
        rel_txt_path="scripts/Troops.txt",
        source_file=filename,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"json_file": filename},
    )


def _extract_map_json(filename: str, data: Any) -> Optional[DocumentIR]:
    if not isinstance(data, dict):
        return None
    stem = Path(filename).stem
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq_ref = [0]

    if _is_nonempty(data.get("displayName")):
        seq_ref[0] += 1
        units.append(
            TextUnit(
                uid=f"{seq_ref[0]:04d}",
                source=data["displayName"],
                field_name="displayName",
                context=f"{stem}.displayName",
                tokens=extract_critical_tokens(data["displayName"], profile="rpg"),
                meta={"json_file": filename, "op": "root_field", "field": "displayName"},
            )
        )

    events = data.get("events")
    if isinstance(events, list):
        for ev_idx, ev in enumerate(events):
            if not isinstance(ev, dict):
                continue
            pages = ev.get("pages")
            if not isinstance(pages, list):
                continue
            ev_id = ev.get("id", ev_idx)
            ev_name = ev.get("name", "")
            for p_idx, page in enumerate(pages):
                if not isinstance(page, dict):
                    continue
                header = f"---------- 【{stem} 事件 #{ev_id} ({ev_name}) Page {p_idx + 1}】 ----------"
                _extract_command_list(
                    filename=filename,
                    cmd_list=page.get("list"),
                    container_meta={
                        "container": "map_event_page",
                        "ev_index": ev_idx,
                        "page_index": p_idx,
                    },
                    units=units,
                    markers=markers,
                    section_header=header,
                    seq_ref=seq_ref,
                )

    if not units:
        return None
    return DocumentIR(
        doc_id=f"script_{stem}",
        doc_kind="script",
        rel_txt_path=f"scripts/{stem}.txt",
        source_file=filename,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"json_file": filename},
    )


def _resolve_cmd_list(root: Any, meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    container = meta["container"]
    if container == "common_event":
        return root[int(meta["ce_index"])]["list"]
    if container == "troop_page":
        return root[int(meta["troop_index"])]["pages"][int(meta["page_index"])]["list"]
    if container == "map_event_page":
        return root["events"][int(meta["ev_index"])]["pages"][int(meta["page_index"])]["list"]
    raise ValueError(f"未知命令容器类型：{container}")


def _apply_units_to_json(root: Any, pairs: List[Tuple[TextUnit, str]]) -> None:
    cmd_blocks: List[Tuple[List[Dict[str, Any]], int, int, int, str]] = []

    for unit, new_text in pairs:
        m = unit.meta
        op = m["op"]
        if op == "array_field":
            root[int(m["index"])][m["field"]] = new_text
        elif op == "root_field":
            root[m["field"]] = new_text
        elif op == "root_list_item":
            root[m["field"]][int(m["index"])] = new_text
        elif op == "terms_list_item":
            root["terms"][m["field"]][int(m["index"])] = new_text
        elif op == "terms_msg_item":
            root["terms"]["messages"][m["field"]] = new_text
        elif op == "cmd_choice":
            cmd_list = _resolve_cmd_list(root, m)
            cmd_list[int(m["cmd_index"])]["parameters"][0][int(m["choice_index"])] = new_text
        elif op == "cmd_param":
            cmd_list = _resolve_cmd_list(root, m)
            cmd_list[int(m["cmd_index"])]["parameters"][int(m["param_index"])] = new_text
        elif op == "cmd_text_block":
            cmd_list = _resolve_cmd_list(root, m)
            cmd_blocks.append(
                (cmd_list, int(m["cmd_start"]), int(m["cmd_end"]), int(m["cmd_code"]), new_text)
            )
        else:
            raise ValueError(f"未知回封操作：{op}")

    cmd_blocks.sort(key=lambda item: (id(item[0]), item[1]), reverse=True)
    for cmd_list, start_i, end_i, code, new_text in cmd_blocks:
        new_lines = new_text.split("\n")
        orig_slice = cmd_list[start_i:end_i]
        if len(new_lines) == len(orig_slice):
            for cmd, line in zip(orig_slice, new_lines):
                cmd["parameters"][0] = line
        else:
            indent = orig_slice[0].get("indent", 0) if orig_slice else 0
            cmd_list[start_i:end_i] = [
                {"code": code, "indent": indent, "parameters": [line]}
                for line in new_lines
            ]


class RpgMakerMvMzAdapter(GameAdapter):
    """Pure-Python bidirectional adapter for RPG Maker MV (www/data) and MZ (data)."""

    name = "rpgmaker_mv_mz"
    family = "rpg"
    priority = 20

    def _locate_data_dir(self, game_dir: Path) -> Optional[Tuple[Path, str]]:
        mv_data = game_dir / "www" / "data"
        if (mv_data / "System.json").is_file():
            return mv_data, "MV"
        mz_data = game_dir / "data"
        if (mz_data / "System.json").is_file():
            return mz_data, "MZ"
        return None

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        found = self._locate_data_dir(game_dir)
        if found is None:
            return None
        data_dir, variant = found
        json_cnt = len(list(data_dir.glob("*.json")))
        return DetectionResult(
            adapter_name=self.name,
            engine_family="rpg",
            engine_label=f"RPG Maker {variant} (JSON)",
            confidence=0.96,
            encoding="utf-8",
            details={
                "data_dir": str(data_dir),
                "variant": variant,
                "json_count": json_cnt,
            },
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        found = self._locate_data_dir(game_dir)
        if found is None:
            raise FileNotFoundError(f"在 {game_dir} 中未找到 RPG Maker MV/MZ 的 System.json")
        src_data_dir, variant = found
        rel_data_sub = "www/data" if variant == "MV" else "data"

        unpacked_data_dir = workspace.unpacked_dir / Path(rel_data_sub)
        unpacked_data_dir.mkdir(parents=True, exist_ok=True)
        for fp in sorted(src_data_dir.glob("*.json")):
            shutil.copy2(fp, unpacked_data_dir / fp.name)

        docs: List[DocumentIR] = []

        # 1. Database channel
        for db_file, fields in DATABASE_SPECS.items():
            fp = unpacked_data_dir / db_file
            if fp.is_file():
                doc = _extract_database_json(db_file, json.loads(fp.read_text(encoding="utf-8-sig")), fields)
                if doc:
                    docs.append(doc)

        sys_fp = unpacked_data_dir / "System.json"
        if sys_fp.is_file():
            doc = _extract_system_json("System.json", json.loads(sys_fp.read_text(encoding="utf-8-sig")))
            if doc:
                docs.append(doc)

        mi_fp = unpacked_data_dir / "MapInfos.json"
        if mi_fp.is_file():
            doc = _extract_mapinfos_json("MapInfos.json", json.loads(mi_fp.read_text(encoding="utf-8-sig")))
            if doc:
                docs.append(doc)

        # 2. Scripts channel
        ce_fp = unpacked_data_dir / "CommonEvents.json"
        if ce_fp.is_file():
            doc = _extract_common_events_json("CommonEvents.json", json.loads(ce_fp.read_text(encoding="utf-8-sig")))
            if doc:
                docs.append(doc)

        tr_fp = unpacked_data_dir / "Troops.json"
        if tr_fp.is_file():
            doc = _extract_troops_json("Troops.json", json.loads(tr_fp.read_text(encoding="utf-8-sig")))
            if doc:
                docs.append(doc)

        for map_fp in sorted(unpacked_data_dir.glob("Map[0-9][0-9][0-9].json")):
            doc = _extract_map_json(map_fp.name, json.loads(map_fp.read_text(encoding="utf-8-sig")))
            if doc:
                docs.append(doc)

        # 3. Write maps + anchored .txt
        manifest_docs: List[Dict[str, Any]] = []
        total_units = 0
        for doc in docs:
            workspace.save_document_map(doc)
            out_txt = workspace.to_translate_path(doc)
            out_txt.parent.mkdir(parents=True, exist_ok=True)
            out_txt.write_text(format_anchored_text(doc), encoding="utf-8")
            total_units += len(doc.units)
            manifest_docs.append(
                {
                    "doc_id": doc.doc_id,
                    "doc_kind": doc.doc_kind,
                    "rel_txt_path": doc.rel_txt_path,
                    "unit_count": len(doc.units),
                }
            )

        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            engine_family="rpg",
            adapter_name=self.name,
            engine_label=f"RPG Maker {variant} (JSON)",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "variant": variant,
                "rel_data_sub": rel_data_sub,
            },
            stats={
                "total_documents": len(docs),
                "database_documents": sum(1 for d in docs if d.doc_kind == "database"),
                "script_documents": sum(1 for d in docs if d.doc_kind == "script"),
                "total_units": total_units,
            },
        )
        workspace.save_manifest(manifest, new_state="extracted")
        return docs

    def inject(
        self,
        workspace: GameWorkspace,
        translated_docs: Dict[str, Dict[str, str]],
        options: Optional[InjectOptions] = None,
    ) -> List[Path]:
        manifest = workspace.assert_adapter_locked(self.name)
        rel_data_sub = str(manifest.adapter_meta.get("rel_data_sub", "data"))
        unpacked_data_dir = workspace.unpacked_dir / Path(rel_data_sub)
        out_data_dir = workspace.patch_output_dir / Path(rel_data_sub)
        out_data_dir.mkdir(parents=True, exist_ok=True)

        docs = workspace.load_all_document_maps()
        by_file: Dict[str, List[Tuple[TextUnit, str]]] = {}

        for doc in docs:
            if doc.doc_id not in translated_docs:
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                jfile = str(unit.meta["json_file"])
                by_file.setdefault(jfile, []).append((unit, uid_map[unit.uid]))

        outputs: List[Path] = []
        updated_units = 0
        for jfile, pairs in sorted(by_file.items()):
            src_fp = unpacked_data_dir / jfile
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始只读备份：{src_fp}")
            root = json.loads(src_fp.read_text(encoding="utf-8-sig"))
            _apply_units_to_json(root, pairs)
            rendered = json.dumps(root, ensure_ascii=False, separators=(",", ":"))
            # Self-verify JSON validity
            json.loads(rendered)
            out_fp = out_data_dir / jfile
            out_fp.write_text(rendered, encoding="utf-8")
            outputs.append(out_fp)
            updated_units += len(pairs)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["last_output_dir"] = str(out_data_dir)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
