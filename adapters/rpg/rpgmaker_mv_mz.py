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
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from adapters.base import GameAdapter
from adapters.rpg.rpgmaker_rgss import resolve_rpg_font_chain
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

# Whitelisted database <NoteTag: ...> tags carrying player-visible descriptions.
DATABASE_NOTE_TAGS: Dict[str, List[str]] = {
    "Items.json": ["拡張説明"],
    "Skills.json": ["拡張説明"],
    "Weapons.json": ["拡張説明"],
    "Armors.json": ["拡張説明"],
    "States.json": ["説明"],
}

# Whitelisted MZ plugin commands (code 357) carrying player-visible text.
# Internal lookup keys (e.g. TRP_SkitMZ 'name', seName, filterId, shopName) are strictly excluded.
PLUGIN_CMD_STRING_ARGS: Dict[Tuple[str, str], List[Tuple[str, str]]] = {
    ("TRP_SkitMZ", "name"): [("dispName", "speaker")],
    ("LL_InfoPopupWIndow", "showMessage"): [("messageText", "popup")],
}

# Whitelisted MZ plugin commands (code 357) with @type note (JSON-quoted string) arguments.
PLUGIN_CMD_NOTE_ARGS: Dict[Tuple[str, str], List[Tuple[str, str]]] = {
    ("BookReader", "showBook"): [("textData", "book")],
}

PLUGIN_CMD_JSON_LIST_ARGS: Dict[Tuple[str, str], List[Tuple[str, str]]] = {
    ("NanairoCustomChoice", "ShowCustomChoice"): [("choices", "choice")],
}

# Whitelisted plugins.js parameters carrying player-visible UI labels.
PLUGINS_JS_STRING_KEYS: Dict[str, List[str]] = {
    "ItemCombinationMZ": ["commandName", "requiredItemText", "combineText", "failureText"],
    "MNKR_SupponShopStockMZ": ["Label of stock Number", "Label of sold out"],
    "SimpleVoice": ["optionName"],
    "TA_AdventureNoteMZ": ["AdvNoteMenuCommandName", "MainEventHeaderText", "SubEventHeaderText", "SubEventDetailHeaderText"],
    "QuestSystem": ["MenuQuestText", "QuestOrderText", "QuestCancelText", "QuestReportText"],
    "SceneSoundTest": ["commandName"],
    "YKP_ItemComposition": ["menuListName", "compositionHelpSubText", "upgradeHelpSubText"],
    "MNKR_Vitsuno_DifficultyMZ": ["Option Name", "1 : Name", "2 : Name", "3 : Name", "4 : Name", "5 : Name"],
    "SkillTree": ["MenuSkillTreeText", "NeedSpText", "OpenedNodeText", "NodeOpenConfirmationText", "NodeOpenYesText", "NodeOpenNoText"],
    "AlchemySystem": ["MenuAlchemyText", "NeedMaterialText", "NeedPriceText", "TargetItemText", "AlchemyYesText", "AlchemyNoText"],
    "DarkPlasma_TextLog": ["choiceFormat", "choiceCancelText"],
    "SealActorCommand": ["disableSign"],
    "TinyGetInfoWndMZ": ["textGainItem", "textLoseItem"],
    "LL_ShutdownAlert": ["dialogMsg"],
    "NRP_MessageSpeed": ["OptionName"],
    "FilterControllerMZ": ["enabledAll-Text"],
    "Mano_StateWindowOnBattle": ["commandName"],
    "MPP_SmoothBattleLog": ["Log Command"],
    "ChangeEquipOnBattleMZ": ["commandName"],
}

PLUGINS_JS_NESTED_LIST_KEYS: Dict[str, List[Tuple[str, str]]] = {
    "ExtraWindow": [("WindowList", "Text")],
}

# Whitelisted deep nested paths inside plugins.js (supports multi-level JSON-stringified structs/arrays and @type note leaves).
PLUGINS_JS_DEEP_PATHS: Dict[str, List[str]] = {
    "TA_AdventureNoteMZ": [
        "MainEvents[].MainEventTitle",
        "MainEvents[].MainEventNote",
        "SubEvents[].SubEventTitle",
        "SubEvents[].SubEventStartNote",
        "SubEvents[].SubEventClearNote",
        "SubEvents[].SubEventProgress[].SubEventProgressNote",
    ],
    "QuestSystem": [
        "QuestDatas[].Title",
        "QuestDatas[].Place",
        "QuestDatas[].DetailNote",
        "QuestDatas[].Requester",
        "Text.MenuQuestSystemText",
        "Text.QuestOrderText",
        "Text.QuestOrderYesText",
        "Text.QuestOrderNoText",
        "Text.QuestCancelText",
        "Text.QuestCancelYesText",
        "Text.QuestCancelNoText",
        "Text.QuestReportText",
        "Text.QuestReportYesText",
        "Text.QuestReportNoText",
        "Text.NothingQuestText",
        "Text.GetRewardText",
        "Text.ReachedLimitText",
        "Text.HiddenTitleText",
        "Text.AllCommandText",
        "Text.QuestOrderCommandText",
        "Text.OrderingQuestCommandText",
        "Text.QuestCancelCommandText",
        "Text.QuestReportCommandText",
        "Text.ReportedQuestCommandText",
        "Text.FailedQuestCommandText",
        "Text.ExpiredQuestCommandText",
        "Text.HiddenQuestCommandText",
        "Text.NotOrderedStateText",
        "Text.OrderingStateText",
        "Text.ReportableStateText",
        "Text.ReportedStateText",
        "Text.FailedStateText",
        "Text.ExpiredStateText",
        "Text.RequesterText",
        "Text.RewardText",
        "Text.DifficultyText",
        "Text.PlaceText",
        "Text.TimeLimitText",
        "Text.OrderingCountText",
    ],
    "SceneSoundTest": [
        "categoryList[].name",
        "categoryList[].audioList[].name",
    ],
    "YKP_ItemComposition": [
        "compositionCategory[].categoryName",
        "upgradeParamData[].name",
    ],
    "Mano_InputConfig": [
        "gamepadConfigCommandText.jp",
        "keyConfigCommandText.jp",
        "saveCommand.jp",
        "saveDescription.jp",
        "resetCommand.jp",
        "resetDescription.jp",
        "WASDhelp.jp",
        "changeKeyLayoutCommand.jp",
        "exitCommand.jp",
        "exitHelp.jp",
        "mapperDelete.jp",
        "GamepadIsNotConnectedText.jp",
        "needButtonDetouchText.jp",
        "basicOk.name.jp",
        "basicOk.helpText.jp",
        "basicCancel.name.jp",
        "basicCancel.helpText.jp",
        "basicShift.name.jp",
        "basicShift.helpText.jp",
        "basicMenu.name.jp",
        "basicMenu.helpText.jp",
        "basicEscape.name.jp",
        "basicEscape.helpText.jp",
        "basicPageup.name.jp",
        "basicPageup.helpText.jp",
        "basicPagedown.name.jp",
        "basicPagedown.helpText.jp",
        "extendsMapper[].name.jp",
        "extendsMapper[].helpText.jp",
    ],
    "NRP_MessageSpeed": [
        "MessageSpeedList[].Name",
    ],
}

_PLUGINS_JS_RE = re.compile(r"^(.*?\$plugins\s*=\s*)(\[.*\])(\s*;?\s*)$", re.S)
_BOOK_TITLE_RE = re.compile(r"<TITLE:([^>\r\n]+)>")
_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_NAMEPOP_RE = re.compile(r"<namePop:([^>,\r\n]+)")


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
        note_val = item.get("note")
        if isinstance(note_val, str) and note_val:
            for tag_name in DATABASE_NOTE_TAGS.get(filename, ()):
                tag_re = re.compile(rf"<{re.escape(tag_name)}:([^>]+)>")
                for m_idx, tm in enumerate(tag_re.finditer(note_val)):
                    inner = tm.group(1)
                    if not _is_nonempty(inner):
                        continue
                    seq += 1
                    units.append(
                        TextUnit(
                            uid=f"{seq:04d}",
                            source=inner,
                            field_name=f"note_{tag_name}",
                            context=f"{stem}#{item_id:04d}" if isinstance(item_id, int) else f"{stem}#{idx}",
                            tokens=extract_critical_tokens(inner, profile="rpg"),
                            meta={
                                "json_file": filename,
                                "op": "array_note_tag",
                                "index": idx,
                                "tag": tag_name,
                                "match_index": m_idx,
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

        # 357 (MZ Plugin Command): extract only whitelisted player-visible arguments
        if code == 357 and isinstance(params, list) and len(params) >= 4 and isinstance(params[3], dict):
            p_key = (str(params[0]), str(params[1]))
            args_dict = params[3]
            for arg_key, fname in PLUGIN_CMD_STRING_ARGS.get(p_key, ()):
                val = args_dict.get(arg_key)
                if _is_nonempty(val):
                    uid = _next_uid()
                    meta = dict(container_meta)
                    meta.update(
                        {
                            "json_file": filename,
                            "op": "cmd_357_arg",
                            "cmd_index": i,
                            "arg_key": arg_key,
                        }
                    )
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=val,
                            field_name=fname,
                            tokens=extract_critical_tokens(val, profile="rpg"),
                            meta=meta,
                        )
                    )
            for arg_key, fname in PLUGIN_CMD_NOTE_ARGS.get(p_key, ()):
                raw_val = args_dict.get(arg_key)
                if not isinstance(raw_val, str) or not raw_val.strip():
                    continue
                text_val, was_json_str = _unwrap_mz_note_str(raw_val)
                if p_key[0] == "BookReader":
                    tm = _BOOK_TITLE_RE.search(text_val)
                    if tm is not None:
                        title_val = tm.group(1)
                        body_val = text_val[: tm.start()] + text_val[tm.end() :]
                        if _is_nonempty(title_val):
                            uid = _next_uid()
                            meta = dict(container_meta)
                            meta.update(
                                {
                                    "json_file": filename,
                                    "op": "cmd_357_note_title",
                                    "cmd_index": i,
                                    "arg_key": arg_key,
                                    "was_json_str": was_json_str,
                                }
                            )
                            units.append(
                                TextUnit(
                                    uid=uid,
                                    source=title_val,
                                    field_name=f"{fname}_title",
                                    tokens=extract_critical_tokens(title_val, profile="rpg"),
                                    meta=meta,
                                )
                            )
                        if _is_nonempty(body_val):
                            uid = _next_uid()
                            meta = dict(container_meta)
                            meta.update(
                                {
                                    "json_file": filename,
                                    "op": "cmd_357_note_body",
                                    "cmd_index": i,
                                    "arg_key": arg_key,
                                    "was_json_str": was_json_str,
                                }
                            )
                            units.append(
                                TextUnit(
                                    uid=uid,
                                    source=body_val,
                                    field_name=fname,
                                    tokens=extract_critical_tokens(body_val, profile="rpg"),
                                    meta=meta,
                                )
                            )
                        continue
                if _is_nonempty(text_val):
                    uid = _next_uid()
                    meta = dict(container_meta)
                    meta.update(
                        {
                            "json_file": filename,
                            "op": "cmd_357_note_arg",
                            "cmd_index": i,
                            "arg_key": arg_key,
                            "was_json_str": was_json_str,
                        }
                    )
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=text_val,
                            field_name=fname,
                            tokens=extract_critical_tokens(text_val, profile="rpg"),
                            meta=meta,
                        )
                    )
            for arg_key, fprefix in PLUGIN_CMD_JSON_LIST_ARGS.get(p_key, ()):
                raw_list = args_dict.get(arg_key)
                parsed_list: Optional[List[Any]] = None
                if isinstance(raw_list, str):
                    try:
                        tmp = json.loads(raw_list)
                        if isinstance(tmp, list):
                            parsed_list = tmp
                    except json.JSONDecodeError:
                        parsed_list = None
                elif isinstance(raw_list, list):
                    parsed_list = raw_list
                if parsed_list:
                    for item_idx, item_val in enumerate(parsed_list):
                        if _is_nonempty(item_val):
                            uid = _next_uid()
                            meta = dict(container_meta)
                            meta.update(
                                {
                                    "json_file": filename,
                                    "op": "cmd_357_json_list",
                                    "cmd_index": i,
                                    "arg_key": arg_key,
                                    "item_index": item_idx,
                                }
                            )
                            units.append(
                                TextUnit(
                                    uid=uid,
                                    source=item_val,
                                    field_name=f"{fprefix}_{item_idx + 1}",
                                    tokens=extract_critical_tokens(item_val, profile="rpg"),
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


def _extract_map_namepops(map_entries: List[Tuple[str, Any]]) -> Optional[DocumentIR]:
    """Extract deduplicated <namePop:...> event note labels across all Map*.json files."""
    dedup_order: List[str] = []
    targets_by_text: Dict[str, List[Dict[str, Any]]] = {}

    for filename, data in map_entries:
        if not isinstance(data, dict):
            continue
        events = data.get("events")
        if not isinstance(events, list):
            continue
        for ev_idx, ev in enumerate(events):
            if not isinstance(ev, dict):
                continue
            note = ev.get("note")
            if not isinstance(note, str) or not note:
                continue
            for m in _NAMEPOP_RE.finditer(note):
                label = m.group(1)
                if not _is_nonempty(label) or not _JP_CHAR_RE.search(label):
                    continue
                if label not in targets_by_text:
                    dedup_order.append(label)
                    targets_by_text[label] = []
                targets_by_text[label].append(
                    {
                        "json_file": filename,
                        "event_index": ev_idx,
                        "match_start": m.start(1),
                        "match_end": m.end(1),
                    }
                )

    if not dedup_order:
        return None

    units: List[TextUnit] = []
    for seq, label in enumerate(dedup_order, start=1):
        tgts = targets_by_text[label]
        first = tgts[0]
        ctx = f"{Path(first['json_file']).stem}#ev{first['event_index']}"
        if len(tgts) > 1:
            ctx += f" (+{len(tgts) - 1})"
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=label,
                field_name="namePop",
                context=ctx,
                tokens=extract_critical_tokens(label, profile="rpg"),
                meta={
                    "op": "map_event_namepop",
                    "targets": tgts,
                },
            )
        )

    return DocumentIR(
        doc_id="db_MapNamePops",
        doc_kind="database",
        rel_txt_path="database/MapNamePops.txt",
        source_file="Map*.json",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"file_kind": "map_namepops"},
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


def _unwrap_mz_note_str(raw_val: str) -> Tuple[str, bool]:
    """Unwrap an MZ @type note JSON-quoted string (e.g. '"line1\\nline2"') if applicable."""
    s = raw_val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded, True
        except json.JSONDecodeError:
            pass
    return raw_val, False


def _apply_units_to_json(root: Any, pairs: List[Tuple[TextUnit, str]]) -> None:
    cmd_blocks: List[Tuple[List[Dict[str, Any]], int, int, int, str]] = []
    cmd_357_lists: Dict[Tuple[int, int, str], Tuple[List[Dict[str, Any]], List[Tuple[int, str]]]] = {}
    cmd_357_note_parts: Dict[Tuple[int, int, str], Tuple[List[Dict[str, Any]], bool, Dict[str, str]]] = {}
    note_tag_edits: Dict[Tuple[int, str], Dict[int, str]] = {}
    namepop_edits: Dict[int, List[Tuple[int, int, str]]] = {}

    for unit, new_text in pairs:
        m = unit.meta
        op = m["op"]
        if op == "array_field":
            root[int(m["index"])][m["field"]] = new_text
        elif op == "array_note_tag":
            note_tag_edits.setdefault((int(m["index"]), str(m["tag"])), {})[int(m["match_index"])] = new_text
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
        elif op == "cmd_357_arg":
            cmd_list = _resolve_cmd_list(root, m)
            cmd_list[int(m["cmd_index"])]["parameters"][3][str(m["arg_key"])] = new_text
        elif op == "cmd_357_note_arg":
            cmd_list = _resolve_cmd_list(root, m)
            encoded = json.dumps(new_text, ensure_ascii=False) if m.get("was_json_str") else new_text
            cmd_list[int(m["cmd_index"])]["parameters"][3][str(m["arg_key"])] = encoded
        elif op in ("cmd_357_note_title", "cmd_357_note_body"):
            cmd_list = _resolve_cmd_list(root, m)
            key = (id(cmd_list), int(m["cmd_index"]), str(m["arg_key"]))
            entry = cmd_357_note_parts.setdefault(key, (cmd_list, bool(m.get("was_json_str")), {}))
            part_key = "title" if op == "cmd_357_note_title" else "body"
            entry[2][part_key] = new_text
        elif op == "cmd_357_json_list":
            cmd_list = _resolve_cmd_list(root, m)
            key = (id(cmd_list), int(m["cmd_index"]), str(m["arg_key"]))
            entry = cmd_357_lists.setdefault(key, (cmd_list, []))
            entry[1].append((int(m["item_index"]), new_text))
        elif op == "cmd_text_block":
            cmd_list = _resolve_cmd_list(root, m)
            cmd_blocks.append(
                (cmd_list, int(m["cmd_start"]), int(m["cmd_end"]), int(m["cmd_code"]), new_text)
            )
        elif op == "map_event_namepop_target":
            namepop_edits.setdefault(int(m["event_index"]), []).append(
                (int(m["match_start"]), int(m["match_end"]), new_text)
            )
        else:
            raise ValueError(f"未知回封操作：{op}")

    for ev_idx, spans in namepop_edits.items():
        ev = root["events"][ev_idx]
        note_str = ev.get("note") or ""
        for start_pos, end_pos, repl_text in sorted(spans, key=lambda x: x[0], reverse=True):
            safe_label = (
                repl_text.replace("\r\n", "")
                .replace("\n", "")
                .replace("\r", "")
                .replace(">", "＞")
                .replace(",", "，")
            )
            note_str = note_str[:start_pos] + safe_label + note_str[end_pos:]
        ev["note"] = note_str

    for (item_idx, tag_name), repl_by_m_idx in note_tag_edits.items():
        note_str = root[item_idx].get("note") or ""
        tag_re = re.compile(rf"<{re.escape(tag_name)}:([^>]+)>")
        counter = [0]

        def _repl(match: re.Match[str]) -> str:
            cur = counter[0]
            counter[0] += 1
            if cur in repl_by_m_idx:
                safe_inner = repl_by_m_idx[cur].replace(">", "＞")
                return f"<{tag_name}:{safe_inner}>"
            return match.group(0)

        root[item_idx]["note"] = tag_re.sub(_repl, note_str)

    for (_list_id, cmd_idx, arg_key), (cmd_list, was_json_str, parts) in cmd_357_note_parts.items():
        args_dict = cmd_list[cmd_idx]["parameters"][3]
        raw_val = args_dict.get(arg_key, "")
        orig_text, orig_was_json = _unwrap_mz_note_str(raw_val) if isinstance(raw_val, str) else ("", False)
        tm = _BOOK_TITLE_RE.search(orig_text)
        orig_title = tm.group(1) if tm is not None else ""
        orig_body = (orig_text[: tm.start()] + orig_text[tm.end() :]) if tm is not None else orig_text
        final_title = parts["title"].replace(">", "＞") if "title" in parts else orig_title
        final_body = parts["body"] if "body" in parts else orig_body
        combined = f"<TITLE:{final_title}>{final_body}"
        use_json = was_json_str or orig_was_json
        args_dict[arg_key] = json.dumps(combined, ensure_ascii=False) if use_json else combined

    for (_list_id, cmd_idx, arg_key), (cmd_list, edits) in cmd_357_lists.items():
        args_dict = cmd_list[cmd_idx]["parameters"][3]
        raw_val = args_dict[arg_key]
        was_str = isinstance(raw_val, str)
        arr = json.loads(raw_val) if was_str else list(raw_val)
        for item_idx, new_text in edits:
            arr[item_idx] = new_text
        args_dict[arg_key] = json.dumps(arr, ensure_ascii=False, separators=(",", ":")) if was_str else arr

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


def _parse_plugins_js(raw_text: str) -> Optional[Tuple[str, List[Dict[str, Any]], str]]:
    m = _PLUGINS_JS_RE.match(raw_text)
    if not m:
        return None
    try:
        arr = json.loads(m.group(2))
    except json.JSONDecodeError:
        return None
    if not isinstance(arr, list):
        return None
    return m.group(1), arr, m.group(3)


def _extract_plugins_js(rel_file: str, raw_text: str) -> Optional[DocumentIR]:
    parsed = _parse_plugins_js(raw_text)
    if parsed is None:
        return None
    _, plugins_list, _ = parsed
    units: List[TextUnit] = []
    seq = 0

    for p_idx, plug in enumerate(plugins_list):
        if not isinstance(plug, dict) or not plug.get("status"):
            continue
        pname = str(plug.get("name") or "")
        params = plug.get("parameters")
        if not isinstance(params, dict):
            continue

        for key in PLUGINS_JS_STRING_KEYS.get(pname, ()):
            val = params.get(key)
            if _is_nonempty(val):
                seq += 1
                units.append(
                    TextUnit(
                        uid=f"{seq:04d}",
                        source=val,
                        field_name=key,
                        context=f"{pname}.{key}",
                        tokens=extract_critical_tokens(val, profile="rpg"),
                        meta={
                            "op": "plugins_js_param",
                            "rel_file": rel_file,
                            "plugin_index": p_idx,
                            "plugin_name": pname,
                            "param_key": key,
                        },
                    )
                )

        for list_key, field_key in PLUGINS_JS_NESTED_LIST_KEYS.get(pname, ()):
            raw_list = params.get(list_key)
            if not isinstance(raw_list, str) or not raw_list.strip():
                continue
            try:
                outer = json.loads(raw_list)
            except json.JSONDecodeError:
                continue
            if not isinstance(outer, list):
                continue
            for item_idx, item in enumerate(outer):
                if isinstance(item, str):
                    try:
                        obj = json.loads(item)
                    except json.JSONDecodeError:
                        continue
                elif isinstance(item, dict):
                    obj = item
                else:
                    continue
                if not isinstance(obj, dict):
                    continue
                val = obj.get(field_key)
                if _is_nonempty(val):
                    seq += 1
                    units.append(
                        TextUnit(
                            uid=f"{seq:04d}",
                            source=val,
                            field_name=field_key,
                            context=f"{pname}.{list_key}[{item_idx}].{field_key}",
                            tokens=extract_critical_tokens(val, profile="rpg"),
                            meta={
                                "op": "plugins_js_nested_list",
                                "rel_file": rel_file,
                                "plugin_index": p_idx,
                                "plugin_name": pname,
                                "param_key": list_key,
                                "item_index": item_idx,
                                "field_key": field_key,
                            },
                        )
                    )

        for path_expr in PLUGINS_JS_DEEP_PATHS.get(pname, ()):
            tokens = path_expr.split(".")
            for concrete_steps, raw_leaf in _walk_plugins_deep(params, tokens, []):
                if not isinstance(raw_leaf, str) or not raw_leaf.strip():
                    continue
                text_val, was_json_str = _unwrap_mz_note_str(raw_leaf)
                if not _is_nonempty(text_val):
                    continue
                if pname == "Mano_InputConfig" and not _JP_CHAR_RE.search(text_val):
                    continue
                seq += 1
                leaf_key = str(concrete_steps[-1])
                ctx_path = ".".join(f"[{s}]" if isinstance(s, int) else str(s) for s in concrete_steps).replace(".[", "[")
                units.append(
                    TextUnit(
                        uid=f"{seq:04d}",
                        source=text_val,
                        field_name=leaf_key,
                        context=f"{pname}.{ctx_path}",
                        tokens=extract_critical_tokens(text_val, profile="rpg"),
                        meta={
                            "op": "plugins_js_deep",
                            "rel_file": rel_file,
                            "plugin_index": p_idx,
                            "plugin_name": pname,
                            "param_key": str(concrete_steps[0]),
                            "steps": concrete_steps,
                            "was_json_str": was_json_str,
                        },
                    )
                )

    if not units:
        return None
    return DocumentIR(
        doc_id="db_PluginsUI",
        doc_kind="database",
        rel_txt_path="database/PluginsUI.txt",
        source_file=rel_file,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"file_kind": "plugins_js", "rel_file": rel_file},
    )


def _walk_plugins_deep(
    node: Any,
    tokens: List[str],
    prefix: List[Any],
) -> List[Tuple[List[Any], Any]]:
    """Walk an MZ plugin parameters tree where intermediate dicts/lists may be JSON-encoded strings."""
    if not tokens:
        return [(prefix, node)]
    cur = node
    if isinstance(cur, str):
        s = cur.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                cur = json.loads(s)
            except json.JSONDecodeError:
                return []
        else:
            return []
    tok = tokens[0]
    rest = tokens[1:]
    if tok.endswith("[]"):
        key = tok[:-2]
        if not isinstance(cur, dict) or key not in cur:
            return []
        arr = cur[key]
        if isinstance(arr, str):
            try:
                arr = json.loads(arr)
            except json.JSONDecodeError:
                return []
        if not isinstance(arr, list):
            return []
        out: List[Tuple[List[Any], Any]] = []
        for idx, elem in enumerate(arr):
            out.extend(_walk_plugins_deep(elem, rest, prefix + [key, idx]))
        return out
    if not isinstance(cur, dict) or tok not in cur:
        return []
    return _walk_plugins_deep(cur[tok], rest, prefix + [tok])


def _set_plugins_deep_value(node: Any, steps: List[Any], new_leaf: str) -> Any:
    """Immutably update a nested value at ``steps``, preserving JSON-stringified wrappers at every level."""
    if not steps:
        return new_leaf
    was_str = isinstance(node, str)
    cur = json.loads(node) if was_str else (list(node) if isinstance(node, list) else dict(node))
    head, tail = steps[0], steps[1:]
    cur[head] = _set_plugins_deep_value(cur[head], tail, new_leaf)
    if was_str:
        return json.dumps(cur, ensure_ascii=False, separators=(",", ":"))
    return cur


def _apply_units_to_plugins_js(raw_text: str, pairs: List[Tuple[TextUnit, str]]) -> str:
    parsed = _parse_plugins_js(raw_text)
    if parsed is None:
        raise ValueError("无法解析 plugins.js 中的 $plugins JSON 数组")
    prefix, plugins_list, suffix = parsed
    nested_groups: Dict[Tuple[int, str], List[Tuple[int, str, str]]] = {}
    deep_edits: List[Tuple[int, List[Any], str]] = []

    for unit, new_text in pairs:
        m = unit.meta
        op = m["op"]
        p_idx = int(m["plugin_index"])
        param_key = str(m["param_key"])
        if op == "plugins_js_param":
            plugins_list[p_idx]["parameters"][param_key] = new_text
        elif op == "plugins_js_nested_list":
            nested_groups.setdefault((p_idx, param_key), []).append(
                (int(m["item_index"]), str(m["field_key"]), new_text)
            )
        elif op == "plugins_js_deep":
            encoded = json.dumps(new_text, ensure_ascii=False) if m.get("was_json_str") else new_text
            deep_edits.append((p_idx, list(m["steps"]), encoded))
        else:
            raise ValueError(f"未知 plugins.js 回封操作：{op}")

    for (p_idx, param_key), edits in nested_groups.items():
        raw_list = plugins_list[p_idx]["parameters"][param_key]
        outer = json.loads(raw_list)
        by_item: Dict[int, List[Tuple[str, str]]] = {}
        for item_idx, field_key, new_text in edits:
            by_item.setdefault(item_idx, []).append((field_key, new_text))
        for item_idx, field_edits in by_item.items():
            elem = outer[item_idx]
            was_str = isinstance(elem, str)
            obj = json.loads(elem) if was_str else dict(elem)
            for field_key, new_text in field_edits:
                obj[field_key] = new_text
            outer[item_idx] = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) if was_str else obj
        plugins_list[p_idx]["parameters"][param_key] = json.dumps(
            outer, ensure_ascii=False, separators=(",", ":")
        )

    for p_idx, steps, encoded_leaf in deep_edits:
        plugins_list[p_idx]["parameters"] = _set_plugins_deep_value(
            plugins_list[p_idx]["parameters"], steps, encoded_leaf
        )

    rendered = prefix + json.dumps(plugins_list, ensure_ascii=False, indent=2) + suffix
    if _parse_plugins_js(rendered) is None:
        raise ValueError("回封后的 plugins.js 自校验失败")
    return rendered


def _extract_plugin_talk_files(
    talk_files: List[Tuple[str, Path]],
) -> Optional[DocumentIR]:
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq = 0

    for rel_file, fp in talk_files:
        raw_text = fp.read_bytes().decode("utf-8-sig", errors="replace")
        lines = raw_text.splitlines(keepends=True)
        emitted_header = False
        header = f"---------- 【AutoTalk: {fp.name}】 ----------"
        for line_idx, raw_line in enumerate(lines):
            core = raw_line.rstrip("\r\n")
            if not core.strip() or "\t" not in core:
                continue
            prefix, body = core.split("\t", 1)
            if not _is_nonempty(body):
                continue
            seq += 1
            uid = f"{seq:04d}"
            if not emitted_header:
                markers.append(MarkerEntry(before_uid=uid, text=header))
                emitted_header = True
            units.append(
                TextUnit(
                    uid=uid,
                    source=body,
                    speaker=prefix.strip() or None,
                    tokens=extract_critical_tokens(body, profile="rpg"),
                    meta={
                        "op": "talk_line",
                        "rel_file": rel_file,
                        "line_index": line_idx,
                        "prefix": prefix,
                    },
                )
            )

    if not units:
        return None
    return DocumentIR(
        doc_id="script_PluginTalk",
        doc_kind="script",
        rel_txt_path="scripts/PluginTalk.txt",
        source_file="plugins/data/*.talk",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"file_kind": "plugin_talk"},
    )


def _apply_units_to_talk_file(raw_bytes: bytes, pairs: List[Tuple[TextUnit, str]]) -> bytes:
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    raw_text = raw_bytes.decode("utf-8-sig")
    lines = raw_text.splitlines(keepends=True)
    for unit, new_text in pairs:
        m = unit.meta
        line_idx = int(m["line_index"])
        prefix = str(m["prefix"])
        orig = lines[line_idx]
        if orig.endswith("\r\n"):
            eol = "\r\n"
        elif orig.endswith("\n"):
            eol = "\n"
        else:
            eol = ""
        # Keep single-line integrity for tab-delimited .talk rows
        clean_line = new_text.replace("\r\n", " ").replace("\n", " ")
        lines[line_idx] = f"{prefix}\t{clean_line}{eol}"
    out_text = "".join(lines)
    return (b"\xef\xbb\xbf" if has_bom else b"") + out_text.encode("utf-8")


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

        map_entries: List[Tuple[str, Any]] = []
        for map_fp in sorted(unpacked_data_dir.glob("Map*.json")):
            if map_fp.name == "MapInfos.json" or not re.match(r"^Map\d+\.json$", map_fp.name):
                continue
            map_data = json.loads(map_fp.read_text(encoding="utf-8-sig"))
            map_entries.append((map_fp.name, map_data))
            doc = _extract_map_json(map_fp.name, map_data)
            if doc:
                docs.append(doc)

        namepop_doc = _extract_map_namepops(map_entries)
        if namepop_doc:
            docs.append(namepop_doc)

        # 2B. Optional whitelisted plugins.js UI labels & plugin .talk scripts
        rel_js_sub = "www/js" if variant == "MV" else "js"
        src_js_dir = game_dir / Path(rel_js_sub)
        src_plugins_js = src_js_dir / "plugins.js"
        if src_plugins_js.is_file():
            rel_pjs = f"{rel_js_sub}/plugins.js"
            pjs_raw = src_plugins_js.read_text(encoding="utf-8-sig", errors="replace")
            pjs_doc = _extract_plugins_js(rel_pjs, pjs_raw)
            if pjs_doc:
                dst_pjs = workspace.unpacked_dir / Path(rel_pjs)
                dst_pjs.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_plugins_js, dst_pjs)
                docs.append(pjs_doc)

        src_talk_dir = src_js_dir / "plugins" / "data"
        if src_talk_dir.is_dir():
            talk_pairs: List[Tuple[str, Path]] = []
            for tf in sorted(src_talk_dir.glob("*.talk")):
                rel_tf = f"{rel_js_sub}/plugins/data/{tf.name}"
                dst_tf = workspace.unpacked_dir / Path(rel_tf)
                dst_tf.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tf, dst_tf)
                talk_pairs.append((rel_tf, dst_tf))
            if talk_pairs:
                talk_doc = _extract_plugin_talk_files(talk_pairs)
                if talk_doc:
                    docs.append(talk_doc)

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

        partial = bool((options.extra if options and options.extra else {}).get("partial", False))
        docs = workspace.load_all_document_maps()
        by_file: Dict[str, List[Tuple[TextUnit, str]]] = {}
        by_plugins_js: Dict[str, List[Tuple[TextUnit, str]]] = {}
        by_talk_file: Dict[str, List[Tuple[TextUnit, str]]] = {}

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
                if op in ("plugins_js_param", "plugins_js_nested_list", "plugins_js_deep"):
                    rel_f = str(unit.meta["rel_file"])
                    by_plugins_js.setdefault(rel_f, []).append((unit, uid_map[unit.uid]))
                elif op == "talk_line":
                    rel_f = str(unit.meta["rel_file"])
                    by_talk_file.setdefault(rel_f, []).append((unit, uid_map[unit.uid]))
                elif op == "map_event_namepop":
                    trans_val = uid_map[unit.uid]
                    for tgt in unit.meta.get("targets") or []:
                        jfile = str(tgt["json_file"])
                        by_file.setdefault(jfile, []).append(
                            (
                                TextUnit(
                                    uid=unit.uid,
                                    source=unit.source,
                                    meta={
                                        "json_file": jfile,
                                        "op": "map_event_namepop_target",
                                        "event_index": int(tgt["event_index"]),
                                        "match_start": int(tgt["match_start"]),
                                        "match_end": int(tgt["match_end"]),
                                    },
                                ),
                                trans_val,
                            )
                        )
                else:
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

        for rel_f, pairs in sorted(by_plugins_js.items()):
            src_fp = workspace.unpacked_dir / Path(rel_f)
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始只读备份：{src_fp}")
            raw_text = src_fp.read_text(encoding="utf-8-sig")
            rendered = _apply_units_to_plugins_js(raw_text, pairs)
            out_fp = workspace.patch_output_dir / Path(rel_f)
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_text(rendered, encoding="utf-8")
            outputs.append(out_fp)
            updated_units += len(pairs)

        for rel_f, pairs in sorted(by_talk_file.items()):
            src_fp = workspace.unpacked_dir / Path(rel_f)
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始只读备份：{src_fp}")
            new_bytes = _apply_units_to_talk_file(src_fp.read_bytes(), pairs)
            out_fp = workspace.patch_output_dir / Path(rel_f)
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_bytes(new_bytes)
            outputs.append(out_fp)
            updated_units += len(pairs)

        extra = (options.extra if options and options.extra else {}) or {}
        saved_font = manifest.adapter_meta.get("rpg_font") or {}
        font_enable = bool(extra["rpg_font_enable"]) if "rpg_font_enable" in extra else bool(saved_font.get("enabled", False))
        if font_enable:
            font_preset = str(extra.get("rpg_font_preset") or saved_font.get("preset") or "source_han_sans").strip()
            font_custom = str(extra.get("rpg_font_custom") or saved_font.get("custom") or "").strip()
            font_res = patch_mv_mz_workspace_font(
                workspace,
                enabled=True,
                font_preset=font_preset,
                custom_font=font_custom,
            )
            if font_res.get("ok"):
                for rel_out in font_res.get("output_files") or []:
                    fp = workspace.patch_output_dir / Path(rel_out)
                    if fp.is_file() and fp not in outputs:
                        outputs.append(fp)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["last_output_dir"] = str(out_data_dir)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs


def patch_mv_mz_workspace_font(
    workspace: GameWorkspace,
    *,
    enabled: bool = True,
    font_preset: Optional[str] = None,
    custom_font: Optional[str] = None,
) -> Dict[str, Any]:
    """Inject or remove Chinese font patch for RPG Maker MV (GameFont CSS) and MZ (rmmz-mainfont CSS + System.json advanced)."""
    manifest = workspace.load_manifest()
    game_root = Path(manifest.game_dir) if manifest.game_dir else None
    rel_data_sub = str(manifest.adapter_meta.get("rel_data_sub", "data"))
    font_chain = resolve_rpg_font_chain(font_preset, custom_font)

    rel_css_candidates = [Path("fonts/gamefont.css"), Path("css/game.css"), Path("www/fonts/gamefont.css")]
    src_css: Optional[Path] = None
    rel_css: Optional[Path] = None
    if game_root and game_root.is_dir():
        for cand in rel_css_candidates:
            p = game_root / cand
            if p.is_file():
                src_css = p
                rel_css = cand
                break
    if src_css is None or rel_css is None:
        return {
            "ok": False,
            "error": "未找到 MV/MZ 字体样式文件（fonts/gamefont.css 或 css/game.css）",
            "font_chain": font_chain,
        }

    # Detect MZ by System.json advanced font fields or css/game.css
    unpacked_sys = workspace.unpacked_dir / Path(rel_data_sub) / "System.json"
    game_sys = (game_root / Path(rel_data_sub) / "System.json") if (game_root and game_root.is_dir()) else None
    orig_sys_src = unpacked_sys if unpacked_sys.is_file() else (game_sys if (game_sys and game_sys.is_file()) else None)
    out_sys = workspace.patch_output_dir / Path(rel_data_sub) / "System.json"

    is_mz = rel_css.as_posix().endswith("css/game.css")
    orig_sys_data: Optional[Dict[str, Any]] = None
    if orig_sys_src is not None:
        try:
            orig_sys_data = json.loads(orig_sys_src.read_text(encoding="utf-8-sig"))
            if isinstance(orig_sys_data, dict) and isinstance(orig_sys_data.get("advanced"), dict):
                adv = orig_sys_data["advanced"]
                if "mainFontFilename" in adv or "fallbackFonts" in adv:
                    is_mz = True
        except Exception:
            orig_sys_data = None

    out_css = workspace.patch_output_dir / rel_css
    out_css.parent.mkdir(parents=True, exist_ok=True)
    orig_text = src_css.read_text(encoding="utf-8-sig", errors="replace")
    marker_start = "/* GameLoc Chinese Font Patch Start */"
    marker_end = "/* GameLoc Chinese Font Patch End */"
    if marker_start in orig_text and marker_end in orig_text:
        pre = orig_text.split(marker_start, 1)[0].rstrip()
        post = orig_text.split(marker_end, 1)[1].lstrip()
        orig_text = (pre + "\n" + post).strip() + "\n"

    output_files: List[str] = []
    if enabled:
        # Guard against unclosed selector blocks in game CSS (e.g. missing '}' on #_111_submit{)
        css_no_comments = re.sub(r"/\*.*?\*/", "", orig_text, flags=re.S)
        unclosed_braces = css_no_comments.count("{") - css_no_comments.count("}")
        safe_orig = orig_text
        if unclosed_braces > 0:
            safe_orig = orig_text.rstrip() + "\n" + ("}\n" * unclosed_braces)
        local_srcs = ", ".join(f'local("{fn}")' for fn in font_chain[:6])
        if is_mz:
            css_patch = (
                f"\n{marker_start}\n"
                f"@font-face {{\n  font-family: rmmz-mainfont;\n  src: {local_srcs};\n}}\n"
                f"@font-face {{\n  font-family: rmmz-numberfont;\n  src: {local_srcs};\n}}\n"
                f"@font-face {{\n  font-family: GameFont;\n  src: {local_srcs};\n}}\n"
                f"{marker_end}\n"
            )
        else:
            css_patch = (
                f"\n{marker_start}\n"
                f"@font-face {{\n  font-family: GameFont;\n  src: {local_srcs};\n}}\n"
                f"{marker_end}\n"
            )
        out_css.write_text(safe_orig + css_patch, encoding="utf-8")
        output_files.append(rel_css.as_posix())
    else:
        out_css.write_text(orig_text, encoding="utf-8")

    # For RPG Maker MZ, FontManager.load("rmmz-mainfont", mainFontFilename) loads the original
    # Japanese .woff via document.fonts.add() and shadows CSS @font-face. Clearing mainFontFilename
    # and setting fallbackFonts guarantees complete Chinese glyph rendering.
    if is_mz:
        sys_target_src = out_sys if out_sys.is_file() else orig_sys_src
        if sys_target_src is not None:
            try:
                sys_obj = json.loads(sys_target_src.read_text(encoding="utf-8-sig"))
            except Exception:
                sys_obj = None
            if isinstance(sys_obj, dict) and isinstance(sys_obj.get("advanced"), dict):
                adv = sys_obj["advanced"]
                if enabled:
                    adv["mainFontFilename"] = ""
                    adv["numberFontFilename"] = ""
                    fb_chain = ", ".join(f'"{fn}"' for fn in font_chain[:6])
                    adv["fallbackFonts"] = f"{fb_chain}, Verdana, sans-serif"
                    out_sys.parent.mkdir(parents=True, exist_ok=True)
                    out_sys.write_text(json.dumps(sys_obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                    rel_sys = (Path(rel_data_sub) / "System.json").as_posix()
                    if rel_sys not in output_files:
                        output_files.append(rel_sys)
                elif out_sys.is_file() and isinstance(orig_sys_data, dict) and isinstance(orig_sys_data.get("advanced"), dict):
                    orig_adv = orig_sys_data["advanced"]
                    for k in ("mainFontFilename", "numberFontFilename", "fallbackFonts"):
                        if k in orig_adv:
                            adv[k] = orig_adv[k]
                    out_sys.write_text(json.dumps(sys_obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    return {
        "ok": True,
        "enabled": enabled,
        "is_mz": is_mz,
        "font_chain": font_chain,
        "output_path": str(out_css),
        "output_files": output_files,
    }
