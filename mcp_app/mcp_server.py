#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zero-dependency stdio MCP Server for antigravity-gameloc (SEP-1865 MCP App).

Design principles:
  - One-way dependency: mcp_app/ calls core/, adapters/, pipeline/; core/adapters never import mcp_app/.
  - Minimal model-visible surface:
      1. open_gameloc_panel  (aux_pane + global side-pane entrypoint)
      2. gameloc_run         (unified single-tool CLI facade for chat agent)
  - All fine-grained UI actions use `_meta.ui.visibility = ["app"]` so they are
    invisible to the model and cause zero standing prompt bloat.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT_DEFAULT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT_DEFAULT))

from adapters.adv.artemis_pfs import patch_artemis_workspace_font  # noqa: E402
from adapters.adv.bgi_native import resolve_bgi_font_name  # noqa: E402
from adapters.registry import create_default_registry  # noqa: E402
from adapters.rpg.rpgmaker_mv_mz import patch_mv_mz_workspace_font  # noqa: E402
from adapters.rpg.rpgmaker_rgss import (  # noqa: E402
    RPG_FONT_PRESETS,
    patch_rgss3_workspace_font,
    resolve_rpg_font_chain,
)
from core.bin_locator import BIN_ROOT, inspect_all_tools, locate_tool  # noqa: E402
from core.deployer import delete_backup, deploy_patch, list_backups, rollback_patch  # noqa: E402
from core.glossary import (  # noqa: E402
    batch_upsert_workspace_glossary,
    export_workspace_glossary,
    load_workspace_glossary,
    split_and_apply_plan_a_glossary,
    update_workspace_glossary_entry,
)
from core.ir_codec import format_anchored_text  # noqa: E402
from core.models import DocumentIR, ExtractOptions, InjectOptions, TextUnit  # noqa: E402
from core.term_graph import build_workspace_term_graph, load_workspace_term_graph  # noqa: E402
from core.validator import validate_document, validate_workspace  # noqa: E402
from core.workspace import CLEAN_MODES, GameWorkspace  # noqa: E402
from pipeline.api_client import make_api_translator, test_api_connection  # noqa: E402
from pipeline.flywheel import (  # noqa: E402
    DEFAULT_CONCURRENCY,
    FlywheelCheckpoint,
    atomic_write_text,
    normalize_concurrency_tier,
)
from pipeline.runner import (  # noqa: E402
    MAX_CONCURRENCY,
    _GUIDE_DB_PRIORITY,
    _load_glossary_pairs,
    _merge_glossary_pairs,
    _translate_single_chunk,
    _write_document_units,
    extract_work_style_guide,
    get_workspace_overview,
    load_pilot_exemplar,
    load_pipeline_state,
    reset_workspace_translation,
    run_mode_b,
    run_proofread,
    save_pilot_exemplar,
    save_pipeline_state,
)
from pipeline.store import (  # noqa: E402
    GameLocStore,
    extract_markdown_glossary_tables,
    normalize_glossary_entries,
    parse_glossary_text,
)

APP_URI = "ui://gameloc/panel.html"
SERVER_INFO = {"name": "antigravity-gameloc", "version": "0.4.0"}
MAX_RECENT_WORKSPACES = 16


def _send(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _tool_result(summary_text: str, structured: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "content": [{"type": "text", "text": summary_text}],
        "structuredContent": structured,
    }
    if is_error:
        res["isError"] = True
    return res


def pick_local_folder(title: str = "选择文件夹", initial_dir: str = "") -> Tuple[str, str]:
    """
    Open a native OS directory picker dialog (topmost on Windows).
    Returns (selected_path, error_message). Empty selected_path means canceled.
    """
    init = initial_dir.strip() if initial_dir and Path(initial_dir).is_dir() else ""

    # 1. Try tkinter first (modern Vista+ IFileDialog on Windows, zero external processes)
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        picked = filedialog.askdirectory(
            title=title or "选择文件夹",
            initialdir=init or None,
            mustexist=False,
        )
        root.destroy()
        if picked:
            return str(Path(picked).resolve()), ""
        return "", ""
    except Exception:
        pass

    # 2. Windows fallback: PowerShell FolderBrowserDialog
    if os.name == "nt":
        try:
            safe_title = (title or "选择文件夹").replace("'", "''")
            safe_init = init.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$f.Description = '{safe_title}'; "
                + (f"$f.SelectedPath = '{safe_init}'; " if safe_init else "")
                + "$top = New-Object System.Windows.Forms.Form; $top.TopMost = $true; "
                + "if ($f.ShowDialog($top) -eq 'OK') { [Console]::Out.Write($f.SelectedPath) }"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=120,
            )
            out = (proc.stdout or "").strip()
            if out:
                return str(Path(out).resolve()), ""
            return "", ""
        except Exception as exc:
            return "", f"打开目录选择器失败：{exc}"

    return "", "当前环境不支持原生目录选择器，请手动输入路径。"


class GameLocMcpServer:
    def __init__(self, plugin_root: Path, data_dir: Path) -> None:
        self.plugin_root = Path(plugin_root).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.prefs_path = self.data_dir / "panel_prefs.json"
        self.store = GameLocStore(self.data_dir)
        self._bg_lock = threading.Lock()
        self._bg_jobs: Dict[str, Dict[str, Any]] = {}
        self._bg_pause_events: Dict[str, threading.Event] = {}
        self._inject_jobs: Dict[str, Dict[str, Any]] = {}
        self._guide_jobs: Dict[str, Dict[str, Any]] = {}

    def _get_html_path(self) -> Path:
        override = os.environ.get("GAMELOC_APP_HTML", "").strip()
        if override:
            p = Path(override)
            if p.is_file():
                return p
        return self.plugin_root / "mcp_app" / "panel.html"

    # ------------------------------------------------------------------
    # Preferences & Recent Workspaces
    # ------------------------------------------------------------------

    def _load_prefs(self) -> Dict[str, Any]:
        default: Dict[str, Any] = {
            "last_workspace": "",
            "recent_workspaces": [],
            "ui_prefs": {"global_guide_ids": [], "concurrency": 1, "by_workspace": {}},
        }
        if not self.prefs_path.is_file():
            return default
        try:
            raw = json.loads(self.prefs_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return default
            recent = [str(x) for x in (raw.get("recent_workspaces") or []) if isinstance(x, str) and x.strip()]
            raw_ui = raw.get("ui_prefs") if isinstance(raw.get("ui_prefs"), dict) else {}
            ui_prefs = {
                "global_guide_ids": [str(x) for x in (raw_ui.get("global_guide_ids") or []) if isinstance(x, str) and x.strip()],
                "concurrency": int(raw_ui.get("concurrency") or 1),
                "stage_models": dict(raw_ui.get("stage_models") or {}) if isinstance(raw_ui.get("stage_models"), dict) else {},
                "default_workspace_root": str(raw_ui.get("default_workspace_root") or "").strip(),
                "by_workspace": dict(raw_ui.get("by_workspace") or {}) if isinstance(raw_ui.get("by_workspace"), dict) else {},
            }
            return {
                "last_workspace": str(raw.get("last_workspace") or "").strip(),
                "recent_workspaces": recent[:MAX_RECENT_WORKSPACES],
                "ui_prefs": ui_prefs,
            }
        except Exception:
            return default

    def _save_prefs(self, prefs: Dict[str, Any]) -> None:
        atomic_write_text(self.prefs_path, json.dumps(prefs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _update_ui_prefs(
        self,
        *,
        workspace: Optional[str] = None,
        global_guide_ids: Optional[List[str]] = None,
        work_guide_id: Optional[str] = None,
        concurrency: Optional[int] = None,
        stage_models: Optional[Dict[str, Any]] = None,
        selected_doc_ids: Optional[List[str]] = None,
        game_dir: Optional[str] = None,
        game_title: Optional[str] = None,
        default_workspace_root: Optional[str] = None,
    ) -> Dict[str, Any]:
        prefs = self._load_prefs()
        ui = prefs.setdefault("ui_prefs", {"global_guide_ids": [], "concurrency": DEFAULT_CONCURRENCY, "stage_models": {}, "default_workspace_root": "", "by_workspace": {}})
        by_ws = ui.setdefault("by_workspace", {})
        ws_key = os.path.normcase(str(Path(workspace).resolve())) if (workspace and str(workspace).strip()) else ""
        ws_entry = dict(by_ws.get(ws_key) or {}) if ws_key else {}

        if global_guide_ids is not None:
            clean_ids = [str(x).strip() for x in global_guide_ids if str(x).strip()]
            ui["global_guide_ids"] = clean_ids
            if ws_key:
                ws_entry["global_guide_ids"] = clean_ids
        if concurrency is not None:
            eff_c = normalize_concurrency_tier(concurrency)
            ui["concurrency"] = eff_c
            if ws_key:
                ws_entry["concurrency"] = eff_c
        if isinstance(stage_models, dict):
            allowed_keys = ("lead_api_id", "db_api_id", "pilot_api_id", "main_api_id", "critique_api_id", "review_api_id")
            cur_sm = dict(ui.get("stage_models") or {}) if isinstance(ui.get("stage_models"), dict) else {}
            ws_sm = dict(ws_entry.get("stage_models") or {}) if isinstance(ws_entry.get("stage_models"), dict) else {}
            for k in allowed_keys:
                if k in stage_models:
                    val = str(stage_models.get(k) or "").strip()
                    cur_sm[k] = val
                    ws_sm[k] = val
            ui["stage_models"] = cur_sm
            if ws_key:
                ws_entry["stage_models"] = ws_sm
        if work_guide_id is not None and ws_key:
            ws_entry["work_guide_id"] = str(work_guide_id).strip()
        if selected_doc_ids is not None and ws_key:
            ws_entry["selected_doc_ids"] = [str(x).strip() for x in selected_doc_ids if str(x).strip()]
        if game_dir is not None and ws_key:
            ws_entry["game_dir"] = str(game_dir).strip()
        if game_title is not None and ws_key:
            ws_entry["game_title"] = str(game_title).strip()
        if default_workspace_root is not None:
            ui["default_workspace_root"] = str(default_workspace_root).strip()
        if ws_key:
            by_ws[ws_key] = ws_entry
        self._save_prefs(prefs)
        return self._resolve_ui_prefs(prefs, workspace)

    def _resolve_ui_prefs(self, prefs: Dict[str, Any], workspace: Optional[str]) -> Dict[str, Any]:
        ui = prefs.get("ui_prefs") if isinstance(prefs.get("ui_prefs"), dict) else {}
        by_ws = ui.get("by_workspace") if isinstance(ui.get("by_workspace"), dict) else {}
        ws_key = os.path.normcase(str(Path(workspace).resolve())) if (workspace and str(workspace).strip()) else ""
        ws_entry = by_ws.get(ws_key) if (ws_key and isinstance(by_ws.get(ws_key), dict)) else {}
        g_ids = ws_entry.get("global_guide_ids")
        if not isinstance(g_ids, list):
            g_ids = ui.get("global_guide_ids") if isinstance(ui.get("global_guide_ids"), list) else []
        raw_conc = ws_entry.get("concurrency")
        if raw_conc is None:
            raw_conc = ui.get("concurrency")
        conc = normalize_concurrency_tier(raw_conc) if raw_conc is not None else DEFAULT_CONCURRENCY
        base_sm = dict(ui.get("stage_models") or {}) if isinstance(ui.get("stage_models"), dict) else {}
        ws_sm = dict(ws_entry.get("stage_models") or {}) if isinstance(ws_entry.get("stage_models"), dict) else {}
        merged_sm = {**base_sm, **ws_sm}
        raw_sel_docs = ws_entry.get("selected_doc_ids")
        sel_docs = [str(x) for x in raw_sel_docs if str(x).strip()] if isinstance(raw_sel_docs, list) else None
        return {
            "global_guide_ids": [str(x) for x in g_ids if str(x).strip()],
            "work_guide_id": str(ws_entry.get("work_guide_id") or "").strip(),
            "concurrency": max(1, min(MAX_CONCURRENCY, conc)),
            "stage_models": merged_sm,
            "selected_doc_ids": sel_docs,
            "game_dir": str(ws_entry.get("game_dir") or "").strip(),
            "game_title": str(ws_entry.get("game_title") or "").strip(),
            "default_workspace_root": str(ui.get("default_workspace_root") or "").strip(),
        }

    def _record_workspace(self, ws_path: Path) -> None:
        ws_str = str(ws_path.resolve())
        prefs = self._load_prefs()
        recent = [p for p in prefs["recent_workspaces"] if os.path.normcase(p) != os.path.normcase(ws_str)]
        recent.insert(0, ws_str)
        prefs["last_workspace"] = ws_str
        prefs["recent_workspaces"] = recent[:MAX_RECENT_WORKSPACES]
        self._save_prefs(prefs)

    def _resolve_workspace_str(self, requested: Optional[str] = None) -> str:
        if requested and str(requested).strip():
            return str(Path(str(requested).strip()).resolve())
        prefs = self._load_prefs()
        return prefs.get("last_workspace", "")

    def _detect_game_title(self, game_dir: Path, adapter_name: str = "") -> Tuple[str, str]:
        """Detect real game title from engine metadata files, falling back to folder name.

        Returns (title, source) where source is 'metadata' or 'folder'.
        """
        # 1. RPG Maker MV / MZ: System.json -> gameTitle
        for rel in ("www/data/System.json", "data/System.json"):
            sys_json = game_dir / rel
            if sys_json.is_file():
                try:
                    obj = json.loads(sys_json.read_text(encoding="utf-8-sig"))
                    if isinstance(obj, dict):
                        t = str(obj.get("gameTitle") or "").strip()
                        if t:
                            return t, "metadata"
                except Exception:
                    pass

        # 2. Unity: *_Data/app.info (line 1 = company, line 2 = product name)
        try:
            for sub in game_dir.iterdir():
                if sub.is_dir() and sub.name.lower().endswith("_data"):
                    app_info = sub / "app.info"
                    if app_info.is_file():
                        lines = [ln.strip() for ln in app_info.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
                        if len(lines) >= 2 and lines[1]:
                            return lines[1], "metadata"
                        if lines and lines[0]:
                            return lines[0], "metadata"
        except OSError:
            pass

        # 3. Game.ini (RPG Maker RGSS3/VX/XP and several ADV engines): Title=...
        for ini_name in ("Game.ini", "game.ini"):
            ini_path = game_dir / ini_name
            if ini_path.is_file():
                for enc in ("utf-8-sig", "cp932", "gb18030"):
                    try:
                        txt = ini_path.read_text(encoding=enc)
                        m = re.search(r"^\s*Title\s*=\s*(.+?)\s*$", txt, flags=re.IGNORECASE | re.MULTILINE)
                        if m and m.group(1).strip():
                            return m.group(1).strip(), "metadata"
                        break
                    except UnicodeDecodeError:
                        continue
                    except OSError:
                        break

        # Fallback: game directory name
        return (game_dir.name or str(game_dir)).strip(), "folder"

    def _resolve_workspace_labels(
        self,
        recent_workspaces: List[str],
        active_ws: str,
        work_guides: List[Dict[str, Any]],
        by_ws_prefs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Resolve display labels (game original title > folder fallback) for known workspaces.

        Keys remain the raw workspace paths (deduplicated internally by normalized path),
        while duplicate game titles among recent/active workspaces are disambiguated
        by appending the folder name.
        """
        def _norm(p: str) -> str:
            return os.path.normcase(os.path.normpath(p))

        # Collect all raw paths and group by normalized path
        norm_to_raws: Dict[str, List[str]] = {}
        recent_norms: List[str] = []
        recent_norm_set = set()

        def _register(raw_p: Any, is_recent: bool = False) -> None:
            s = str(raw_p or "").strip()
            if not s:
                return
            nk = _norm(s)
            raws = norm_to_raws.setdefault(nk, [])
            if s not in raws:
                raws.append(s)
            if is_recent and nk not in recent_norm_set:
                recent_norm_set.add(nk)
                recent_norms.append(nk)

        for p in recent_workspaces or []:
            _register(p, is_recent=True)
        if active_ws:
            _register(active_ws, is_recent=True)
        for g in work_guides or []:
            if isinstance(g, dict):
                _register(g.get("workspace"), is_recent=False)

        # Read manifest.json (and ui_prefs.by_workspace override) per unique normalized path
        by_ws_map = by_ws_prefs if isinstance(by_ws_prefs, dict) else {}
        resolved_by_norm: Dict[str, Dict[str, Any]] = {}
        for nk, raws in norm_to_raws.items():
            rep_raw = raws[0]
            p_obj = Path(rep_raw)
            folder_name = p_obj.name or rep_raw
            game_name = ""
            has_game_name = False
            pref_entry = by_ws_map.get(nk)
            if not isinstance(pref_entry, dict):
                # Also try resolved path normcase key (matches _update_ui_prefs)
                try:
                    pref_entry = by_ws_map.get(os.path.normcase(str(p_obj.resolve())))
                except OSError:
                    pref_entry = None
            pref_title = str(pref_entry.get("game_title") or "").strip() if isinstance(pref_entry, dict) else ""

            mf_candidates: List[Any] = []
            try:
                mf_path = p_obj / "manifest.json"
                if mf_path.is_file():
                    mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
                    if isinstance(mf_data, dict):
                        meta = mf_data.get("adapter_meta")
                        mf_candidates = [
                            meta.get("game_title") if isinstance(meta, dict) else "",
                            pref_title,
                            mf_data.get("game_title"),
                            mf_data.get("project_name"),
                        ]
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                pass
            if not mf_candidates and pref_title:
                mf_candidates = [pref_title]

            for cand in mf_candidates:
                val = str(cand or "").strip()
                if val:
                    cleaned = re.sub(r"_gameloc_ws$", "", val, flags=re.IGNORECASE).strip()
                    if cleaned:
                        game_name = cleaned
                        has_game_name = True
                        break

            base_label = game_name if has_game_name else folder_name
            resolved_by_norm[nk] = {
                "display_name": base_label,
                "game_name": game_name,
                "folder_name": folder_name,
                "has_game_name": has_game_name,
                "_parent_name": p_obj.parent.name if p_obj.parent else "",
            }

        # Disambiguate duplicate base labels across recent + active workspaces
        label_counts: Dict[str, int] = {}
        for nk in recent_norms:
            key = resolved_by_norm[nk]["display_name"].lower()
            label_counts[key] = label_counts.get(key, 0) + 1

        for nk, info in resolved_by_norm.items():
            base = info["display_name"]
            if label_counts.get(base.lower(), 0) > 1:
                folder = info["folder_name"]
                if folder.lower() != base.lower():
                    info["display_name"] = f"{base} ({folder})"
                elif info["_parent_name"]:
                    info["display_name"] = f"{base} ({info['_parent_name']}/{folder})"

        # Emit clean dict keyed by each encountered raw path
        result: Dict[str, Dict[str, Any]] = {}
        for nk, raws in norm_to_raws.items():
            info = resolved_by_norm[nk]
            entry = {
                "display_name": info["display_name"],
                "game_name": info["game_name"],
                "folder_name": info["folder_name"],
                "has_game_name": info["has_game_name"],
            }
            for raw_p in raws:
                result[raw_p] = entry
        return result

    # ------------------------------------------------------------------
    # Dashboard Snapshot Builder
    # ------------------------------------------------------------------

    def _build_dashboard(self, requested_ws: Optional[str] = None) -> Dict[str, Any]:
        prefs = self._load_prefs()
        ws_str = self._resolve_workspace_str(requested_ws)
        registry = create_default_registry()
        adapters = [
            {"name": a.name, "family": a.family, "priority": a.priority}
            for a in registry.list_adapters()
        ]
        tools = [t.to_dict() for t in inspect_all_tools()]
        api_bundle = self.store.list_api_profiles(include_secrets=False)
        guides_bundle = self.store.list_guides()
        th_import_info = self.store.inspect_translate_helper_sources()
        ui_root = prefs.get("ui_prefs") if isinstance(prefs.get("ui_prefs"), dict) else {}
        workspace_labels = self._resolve_workspace_labels(
            prefs["recent_workspaces"],
            ws_str,
            guides_bundle.get("work_guides", []) if isinstance(guides_bundle, dict) else [],
            by_ws_prefs=ui_root.get("by_workspace") if isinstance(ui_root, dict) else None,
        )

        ws_info: Optional[Dict[str, Any]] = None
        backups: List[Dict[str, Any]] = []
        bg_job: Optional[Dict[str, Any]] = None
        matrix_counts: Optional[Dict[str, int]] = None
        ws_load_error: Optional[str] = None

        if ws_str:
            ws = GameWorkspace(ws_str)
            if ws.exists():
                try:
                    ws_info = get_workspace_overview(ws)
                    backups = list_backups(ws)
                    matrix_counts = self._summarize_matrix_counts(ws)
                except Exception as exc:
                    ws_info = None
                    matrix_counts = None
                    ws_load_error = str(exc)
                    try:
                        backups = list_backups(ws)
                    except Exception:
                        backups = []
                with self._bg_lock:
                    bg_job = self._bg_jobs.get(os.path.normcase(str(ws.root)))
                if bg_job is None and isinstance(ws_info, dict) and isinstance(ws_info.get("pipeline_state"), dict):
                    ps = dict(ws_info["pipeline_state"])
                    raw_st = str(ps.get("state") or ps.get("status") or ps.get("phase") or "")
                    if raw_st in (
                        "running",
                        "starting",
                        "pilot_database",
                        "pilot_exemplar",
                        "translating_database",
                        "translating",
                        "proofread",
                        "proofread_critique",
                        "proofread_review",
                    ):
                        ps["status"] = "interrupted"
                        ps["state"] = "interrupted"
                        ps["message"] = (
                            f"上次任务已因重启/断线中断（停在：{ps.get('detail') or raw_st}）。"
                            "已完成切片已保存在断点中，点击 Step 3「从断点继续全量翻译」即可无损续翻。"
                        )
                        ws_info["pipeline_state"] = ps

        return {
            "ok": True,
            "active_workspace": ws_str,
            "recent_workspaces": prefs["recent_workspaces"],
            "workspace_labels": workspace_labels,
            "ui_prefs": self._resolve_ui_prefs(prefs, ws_str),
            "has_workspace": ws_info is not None,
            "workspace_info": ws_info,
            "workspace_load_error": ws_load_error,
            "backups": backups,
            "bg_job": bg_job,
            "matrix_counts": matrix_counts,
            "adapters": adapters,
            "external_tools": tools,
            "api_profiles": api_bundle,
            "style_guides": guides_bundle,
            "translate_helper_import": th_import_info,
        }

    # ------------------------------------------------------------------
    # Model-Visible Tools (only 2 tools)
    # ------------------------------------------------------------------

    def tool_open_gameloc_panel(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_req = args.get("workspace")
        if ws_req:
            ws_p = Path(str(ws_req)).resolve()
            if (ws_p / "manifest.json").is_file():
                self._record_workspace(ws_p)
        dash = self._build_dashboard(ws_req)
        summary = (
            f"GameLoc 面板已打开（当前工作区：{dash['active_workspace']}）"
            if dash["has_workspace"]
            else "GameLoc 面板已打开（尚未选择或提取工作区）"
        )
        return _tool_result(summary, dash)

    def tool_gameloc_run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        if action == "detect":
            return self.tool_app_detect_game(args)
        if action == "extract":
            return self.tool_app_extract_game(args)
        if action == "validate":
            return self.tool_app_validate_workspace(args)
        if action == "inject":
            return self.tool_app_inject_patch(args)
        if action == "status":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            if not ws_str:
                return _tool_result("未指定 workspace。", {"ok": False, "error": "缺少 workspace 参数"}, is_error=True)
            ws = GameWorkspace(ws_str)
            overview = get_workspace_overview(ws)
            mf = overview["manifest"]
            prog = overview["progress"]
            txt = (
                f"[status] {mf['project_name']} | {mf['adapter_name']} ({mf['engine_family']}) | "
                f"state={mf['state']} | docs={prog['ready_docs']}/{prog['total_docs']} | "
                f"units={prog['translated_units']}/{prog['total_units']}"
            )
            return _tool_result(txt, {"ok": True, **overview})
        if action == "tools":
            dash = self._build_dashboard(args.get("workspace"))
            txt = f"[tools] 已注册 {len(dash['adapters'])} 个适配器，外置工具 {len(dash['external_tools'])} 项。"
            return _tool_result(txt, {"ok": True, "adapters": dash["adapters"], "external_tools": dash["external_tools"]})
        if action == "glossary":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            if not ws_str:
                return _tool_result("缺少 workspace 参数。", {"ok": False, "error": "缺少 workspace 参数"}, is_error=True)
            ws = GameWorkspace(ws_str)
            j_path, t_path, count = export_workspace_glossary(ws)
            payload = {"ok": True, "count": count, "glossary_json": str(j_path), "glossary_txt": str(t_path)}
            return _tool_result(f"[glossary] 已导出 {count} 条术语至 {t_path}", payload)
        if action == "deploy":
            return self.tool_app_deploy_patch(args)
        if action == "rollback":
            return self.tool_app_rollback_patch(args)
        if action == "pipeline_b":
            return self.tool_app_run_pipeline_b({**args, "background": False})
        if action == "proofread":
            return self.tool_app_run_proofread({**args, "background": False})
        if action == "launch_krkrextract":
            return self.tool_gameloc_launch_krkrextract(args)
        return _tool_result(
            f"未知 action：{action}。支持：detect/extract/validate/inject/status/tools/glossary/pipeline_b/proofread/deploy/rollback",
            {"ok": False, "error": f"Unknown action: {action}"},
            is_error=True,
        )

    # ------------------------------------------------------------------
    # App-Only Tools (visibility = ["app"])
    # ------------------------------------------------------------------

    def tool_app_get_dashboard(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return _tool_result("dashboard", self._build_dashboard(args.get("workspace")))

    def tool_app_pick_folder(self, args: Dict[str, Any]) -> Dict[str, Any]:
        title = str(args.get("title") or "选择文件夹")
        initial_dir = str(args.get("initial_dir") or "").strip()
        picked, err = pick_local_folder(title=title, initial_dir=initial_dir)
        if err:
            return _tool_result(err, {"ok": False, "canceled": True, "error": err}, is_error=True)
        if not picked:
            return _tool_result("已取消选择", {"ok": True, "canceled": True, "path": ""})
        return _tool_result(f"已选择目录：{picked}", {"ok": True, "canceled": False, "path": picked})

    def tool_app_select_workspace(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_req = str(args.get("workspace") or "").strip()
        if not ws_req:
            return _tool_result("缺少 workspace 路径", {"ok": False, "error": "缺少 workspace 路径"}, is_error=True)
        ws_p = Path(ws_req).resolve()
        if bool(args.get("create_dir", False)):
            ws_p.mkdir(parents=True, exist_ok=True)
        self._record_workspace(ws_p)
        game_dir_raw = str(args.get("game_dir") or "").strip()
        has_title_arg = "game_title" in args and args.get("game_title") is not None
        game_title_raw = str(args.get("game_title") or "").strip() if has_title_arg else None
        if game_dir_raw or has_title_arg:
            self._update_ui_prefs(
                workspace=str(ws_p),
                game_dir=game_dir_raw or None,
                game_title=game_title_raw,
            )
        if has_title_arg and (ws_p / "manifest.json").is_file():
            try:
                ws_obj = GameWorkspace(ws_p)
                mf = ws_obj.load_manifest()
                if game_title_raw:
                    mf.adapter_meta["game_title"] = game_title_raw
                else:
                    mf.adapter_meta.pop("game_title", None)
                ws_obj.save_manifest(mf)
            except Exception:
                pass
        dash = self._build_dashboard(str(ws_p))
        return _tool_result(f"已切换工作区：{ws_p}", dash)

    def tool_app_detect_game(self, args: Dict[str, Any]) -> Dict[str, Any]:
        game_dir_raw = str(args.get("game_dir") or "").strip()
        if not game_dir_raw:
            return _tool_result("缺少 game_dir 参数", {"ok": False, "error": "缺少 game_dir 参数"}, is_error=True)
        game_dir = Path(game_dir_raw).resolve()
        if not game_dir.exists():
            return _tool_result(f"路径不存在：{game_dir}", {"ok": False, "error": f"路径不存在：{game_dir}"}, is_error=True)
        registry = create_default_registry()
        matches = registry.detect_all(game_dir)
        best_adapter = matches[0][1].adapter_name if matches else ""
        det_title, det_source = self._detect_game_title(game_dir, best_adapter)
        if not matches:
            return _tool_result(
                f"未识别引擎：{game_dir}",
                {
                    "ok": False,
                    "game_dir": str(game_dir),
                    "matches": [],
                    "detected_game_title": det_title,
                    "game_title_source": det_source,
                    "error": "未匹配到已支持的引擎特征",
                },
            )
        best = matches[0][1]
        payload = {
            "ok": True,
            "game_dir": str(game_dir),
            "best": best.to_dict(),
            "matches": [m[1].to_dict() for m in matches],
            "detected_game_title": det_title,
            "game_title_source": det_source,
        }
        summary = (
            f"[detect] {det_title} | {best.adapter_name} ({best.engine_family}) — {best.engine_label} "
            f"[confidence={best.confidence:.2f}, encoding={best.encoding}]"
        )
        return _tool_result(summary, payload)

    def tool_app_extract_game(self, args: Dict[str, Any]) -> Dict[str, Any]:
        game_dir_raw = str(args.get("game_dir") or "").strip()
        ws_raw = str(args.get("workspace") or "").strip()
        if not game_dir_raw or not ws_raw:
            return _tool_result("缺少 game_dir 或 workspace 参数", {"ok": False, "error": "缺少 game_dir 或 workspace"}, is_error=True)

        clean_mode = str(args.get("clean_mode") or "extract_only").strip().lower()
        if clean_mode not in CLEAN_MODES:
            err = f"不支持的 clean_mode：{clean_mode}（可选：{', '.join(CLEAN_MODES)}）"
            return _tool_result(err, {"ok": False, "error": err}, is_error=True)
        force = bool(args.get("force", False))

        game_dir = Path(game_dir_raw).resolve()
        if not game_dir.exists():
            err = f"游戏目录不存在：{game_dir}"
            return _tool_result(err, {"ok": False, "error": err}, is_error=True)

        ws = GameWorkspace(ws_raw)
        ws_key = os.path.normcase(str(ws.root))

        # Guard 1: Running background translation/proofread/inject job mutex
        with self._bg_lock:
            bg_job = self._bg_jobs.get(ws_key)
            inj_job = self._inject_jobs.get(ws_key)
            bg_running = isinstance(bg_job, dict) and str(bg_job.get("status") or "") == "running"
            inj_running = isinstance(inj_job, dict) and str(inj_job.get("status") or "") == "running"
        if bg_running or inj_running:
            err = "当前工作区有正在运行的翻译/校对或回封后台任务，请先暂停或等待任务完成后再重提。"
            return _tool_result(
                err,
                {"ok": False, "error": err, "blocked_reason": "job_running"},
                is_error=True,
            )

        # Guard 2: Deployed state hard block (unless force=True)
        if clean_mode in ("extract_only", "full_reset") and not force:
            is_deployed, deploy_reason = ws.has_active_deployment()
            if is_deployed:
                err = "当前游戏目录已部署补丁，请先点击「还原原版」后再重提，避免把已部署的中文当原文提取"
                return _tool_result(
                    err,
                    {
                        "ok": False,
                        "error": err,
                        "blocked_reason": "deployed",
                        "deploy_reason": deploy_reason,
                    },
                    is_error=True,
                )

        # Resolve adapter BEFORE cleaning so detection errors never wipe existing files
        registry = create_default_registry()
        adapter_name = str(args.get("adapter") or "").strip() or None
        if adapter_name:
            adapter = registry.get(adapter_name)
        else:
            best = registry.detect_best(game_dir)
            if best is None:
                return _tool_result(f"未能自动识别引擎：{game_dir}", {"ok": False, "error": f"未能自动识别引擎：{game_dir}"}, is_error=True)
            adapter = best[0]

        opts = ExtractOptions(
            bsi_path=args.get("bsi") or None,
            merge_h_scenes=bool(args.get("merge_h", False)),
            include_markers=not bool(args.get("no_markers", False)),
            clean_ruby=bool(args.get("clean_ruby", False)),
        )

        clean_ctx = ws.prepare_reextract(clean_mode=clean_mode)
        try:
            docs = adapter.extract(game_dir, ws, options=opts)
        except Exception:
            # If extract failed after extract_only/full_reset already wiped 02_extracted/maps/,
            # remove the stale manifest.json so future dashboard refreshes never crash on missing maps.
            if clean_mode in ("extract_only", "full_reset") and ws.manifest_path.is_file():
                try:
                    has_maps = ws.maps_dir.is_dir() and any(ws.maps_dir.glob("*.map.json"))
                    if not has_maps:
                        ws.manifest_path.unlink()
                except OSError:
                    pass
            raise
        cleanup_summary = ws.reconcile_reextract(clean_ctx)

        if clean_mode == "full_reset" or cleanup_summary.get("adapter_changed"):
            with self._bg_lock:
                self._bg_jobs.pop(ws_key, None)

        manifest = ws.load_manifest()
        explicit_title = str(args.get("game_title") or "").strip()
        if not explicit_title:
            prev_ui = self._resolve_ui_prefs(self._load_prefs(), str(ws.root))
            explicit_title = str(prev_ui.get("game_title") or "").strip()
        if explicit_title:
            manifest.adapter_meta["game_title"] = explicit_title
            ws.save_manifest(manifest)
        elif not str(manifest.adapter_meta.get("game_title") or "").strip():
            det_title, det_src = self._detect_game_title(game_dir, adapter.name)
            if det_src == "metadata" and det_title:
                manifest.adapter_meta["game_title"] = det_title
                ws.save_manifest(manifest)
        glossary_count = 0
        if manifest.stats.get("database_documents", 0) > 0:
            _, _, glossary_count = export_workspace_glossary(ws)

        self._record_workspace(ws.root)
        self._update_ui_prefs(workspace=str(ws.root), game_dir=str(game_dir), game_title=explicit_title or None)
        dash = self._build_dashboard(str(ws.root))
        payload = {
            "ok": True,
            "workspace": str(ws.root),
            "adapter": adapter.name,
            "state": manifest.state,
            "stats": manifest.stats,
            "glossary_terms": glossary_count,
            "clean_mode": clean_mode,
            "cleanup_summary": cleanup_summary,
            "dashboard": dash,
        }
        inv_cnt = len(cleanup_summary.get("invalidated_docs") or [])
        extra_note = f" | invalidated={inv_cnt}" if inv_cnt > 0 else ""
        summary = (
            f"[extract] adapter={adapter.name} | mode={clean_mode} | docs={len(docs)} | "
            f"units={manifest.stats.get('total_units', 0)}{extra_note} | workspace={ws.root}"
        )
        return _tool_result(summary, payload)

    def tool_app_validate_workspace(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        manifest = ws.load_manifest()
        allow_empty = bool(args.get("allow_empty", False))
        report, _ = validate_workspace(ws, allow_empty=allow_empty)
        if report.ok:
            ws.save_manifest(manifest, new_state="validated")
        dash = self._build_dashboard(str(ws.root))
        payload = {"ok": report.ok, "workspace": str(ws.root), "report": report.to_dict(), "dashboard": dash}
        summary = (
            f"[validate] {'PASS' if report.ok else 'FAIL'} | files={report.checked_files} | "
            f"units={report.checked_units} | errors={len(report.errors)} | warnings={len(report.warnings)}"
        )
        return _tool_result(summary, payload)

    def tool_app_inject_patch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        key = os.path.normcase(str(ws.root))

        if str(args.get("action") or "").strip().lower() == "status":
            with self._bg_lock:
                ij = dict(self._inject_jobs.get(key) or {})
            return _tool_result("inject status", {"ok": True, "inject_job": ij or None})

        manifest = ws.load_manifest()
        action = str(args.get("action") or "").strip().lower()

        if action == "font_only":
            font_supported_adapters = {"rpgmaker_rgss3", "rpgmaker_mv_mz", "artemis_pfs"}
            if manifest.adapter_name not in font_supported_adapters:
                return _tool_result(
                    f"当前引擎（{manifest.adapter_name}）暂未适配字体注入功能",
                    {"ok": False, "error": f"当前引擎（{manifest.adapter_name}）暂未适配字体注入功能（目前已适配：RPG Maker RGSS3 / MV / MZ、Artemis Engine）"},
                    is_error=True,
                )
            font_enable = bool(args.get("rpg_font_enable", True))
            body_preset = str(args.get("rpg_body_font_preset") or "source_han_serif").strip()
            body_custom = str(args.get("rpg_body_font_custom") or "").strip()
            ui_preset = str(args.get("rpg_ui_font_preset") or args.get("rpg_font_preset") or "source_han_sans").strip()
            ui_custom = str(args.get("rpg_ui_font_custom") or args.get("rpg_font_custom") or "").strip()
            font_preset = str(args.get("rpg_font_preset") or ui_preset).strip()
            font_custom = str(args.get("rpg_font_custom") or ui_custom).strip()
            if manifest.adapter_name == "artemis_pfs":
                if ui_preset == "none" and body_preset == "none":
                    font_enable = False
            elif font_preset == "none":
                font_enable = False
            font_chain = resolve_rpg_font_chain(font_preset, font_custom)
            font_meta_obj = {
                "enabled": font_enable,
                "preset": font_preset,
                "custom": font_custom,
                "body_preset": body_preset,
                "body_custom": body_custom,
                "ui_preset": ui_preset,
                "ui_custom": ui_custom,
                "font_chain": font_chain,
            }

            if manifest.adapter_name == "rpgmaker_rgss3":
                res = patch_rgss3_workspace_font(
                    ws,
                    enabled=font_enable,
                    font_preset=font_preset,
                    custom_font=font_custom,
                )
                out_p = Path(str(res.get("output_path") or ""))
                font_outs: List[str] = []
                if font_enable and out_p.is_file():
                    try:
                        font_outs.append(out_p.relative_to(ws.patch_output_dir).as_posix())
                    except ValueError:
                        pass
                font_meta_obj["output_files"] = font_outs
                manifest.adapter_meta["rpg_font"] = font_meta_obj
                ws.save_manifest(manifest)
                dash = self._build_dashboard(str(ws.root))
                label = (font_custom if font_preset == "custom" and font_custom else (RPG_FONT_PRESETS.get(font_preset, {}).get("label") or font_preset))
                msg = (
                    f"已注入字体补丁（{label}）-> {res['output_path']}"
                    if font_enable
                    else f"已移除字体补丁 -> {res['output_path']}"
                )
                return _tool_result(msg, {**res, "label": label, "dashboard": dash})

            if manifest.adapter_name == "rpgmaker_mv_mz":
                res = patch_mv_mz_workspace_font(
                    ws,
                    enabled=font_enable,
                    font_preset=font_preset,
                    custom_font=font_custom,
                )
                if not res.get("ok"):
                    return _tool_result(
                        str(res.get("error") or "未在游戏目录找到 gamefont.css / game.css"),
                        {"ok": False, "error": str(res.get("error") or "未找到 MV/MZ 字体样式文件")},
                        is_error=True,
                    )
                font_meta_obj["output_files"] = list(res.get("output_files") or [])
                manifest.adapter_meta["rpg_font"] = font_meta_obj
                ws.save_manifest(manifest)
                dash = self._build_dashboard(str(ws.root))
                label = (font_custom if font_preset == "custom" and font_custom else (RPG_FONT_PRESETS.get(font_preset, {}).get("label") or font_preset))
                out_files_str = ", ".join(font_meta_obj["output_files"]) if font_meta_obj["output_files"] else str(res.get("output_path") or "")
                msg = (
                    f"已注入 MV/MZ 字体补丁（{label}）-> {out_files_str}"
                    if font_enable
                    else f"已移除 MV/MZ 字体补丁 -> {res.get('output_path', '')}"
                )
                return _tool_result(
                    msg,
                    {
                        "ok": True,
                        "enabled": font_enable,
                        "is_mz": bool(res.get("is_mz")),
                        "font_preset": font_preset,
                        "custom_font": font_custom,
                        "body_preset": body_preset,
                        "ui_preset": ui_preset,
                        "font_chain": font_chain,
                        "output_path": str(res.get("output_path") or ""),
                        "output_files": font_meta_obj["output_files"],
                        "label": label,
                        "dashboard": dash,
                    },
                )

            if manifest.adapter_name == "artemis_pfs":
                res = patch_artemis_workspace_font(
                    ws,
                    enabled=font_enable,
                    font_preset=ui_preset,
                    custom_font=ui_custom,
                    body_font_preset=body_preset,
                    body_custom_font=body_custom,
                )
                if not res.get("ok"):
                    return _tool_result(
                        str(res.get("error") or "Artemis 字体补丁注入失败"),
                        {"ok": False, "error": str(res.get("error") or "Artemis 字体补丁注入失败")},
                        is_error=True,
                    )
                font_meta_obj["output_files"] = list(res.get("output_files") or [])
                manifest.adapter_meta["rpg_font"] = font_meta_obj
                ws.save_manifest(manifest)
                dash = self._build_dashboard(str(ws.root))
                ui_label = "不注入" if ui_preset == "none" else (ui_custom if ui_preset == "custom" and ui_custom else (RPG_FONT_PRESETS.get(ui_preset, {}).get("label") or ui_preset))
                body_label = "不注入" if body_preset == "none" else (body_custom if body_preset == "custom" and body_custom else (RPG_FONT_PRESETS.get(body_preset, {}).get("label") or body_preset))
                if ui_preset == "none" and body_preset == "none":
                    label = "不注入"
                elif ui_preset == "none":
                    label = f"仅正文:{body_label}"
                elif body_preset == "none":
                    label = f"仅UI:{ui_label}"
                else:
                    label = f"UI:{ui_label} / 正文:{body_label}" if ui_label != body_label else ui_label
                out_files_str = ", ".join(font_meta_obj["output_files"]) if font_meta_obj["output_files"] else str(res.get("output_path") or "")
                msg = (
                    f"已注入 Artemis 字体补丁（{label}）-> {out_files_str}"
                    if font_enable
                    else f"已移除 Artemis 字体补丁 -> {res.get('output_path', '')}"
                )
                return _tool_result(
                    msg,
                    {
                        "ok": True,
                        "enabled": font_enable,
                        "font_preset": ui_preset,
                        "custom_font": ui_custom,
                        "ui_preset": ui_preset,
                        "body_preset": body_preset,
                        "font_file": str(res.get("font_file") or ""),
                        "output_path": str(res.get("output_path") or ""),
                        "output_files": font_meta_obj["output_files"],
                        "label": label,
                        "dashboard": dash,
                    },
                )

        allow_empty = bool(args.get("allow_empty", False))
        skip_validate = bool(args.get("skip_validate", False))
        partial = bool(args.get("partial", False))
        background = bool(args.get("background", False))
        output_name = args.get("output_name") or None
        inject_extra: Dict[str, Any] = {"partial": partial}
        bgi_font_meta: Optional[Dict[str, Any]] = None
        if args.get("font_name"):
            inject_extra["font_name"] = str(args.get("font_name")).strip()
        if manifest.adapter_name == "bgi_native":
            bgi_preset = str(args.get("rpg_font_preset") or args.get("rpg_ui_font_preset") or "").strip()
            bgi_custom = str(args.get("rpg_font_custom") or args.get("rpg_ui_font_custom") or "").strip()
            saved_rf = (
                manifest.adapter_meta.get("rpg_font")
                if isinstance(manifest.adapter_meta, dict) and isinstance(manifest.adapter_meta.get("rpg_font"), dict)
                else {}
            )
            if not bgi_preset and not args.get("font_name") and saved_rf:
                bgi_preset = str(saved_rf.get("preset") or saved_rf.get("ui_preset") or "").strip()
                bgi_custom = str(saved_rf.get("custom") or saved_rf.get("ui_custom") or "").strip()
            resolved_bgi_font = resolve_bgi_font_name(
                font_name=args.get("font_name"),
                font_preset=bgi_preset,
                font_custom=bgi_custom,
            )
            inject_extra["font_name"] = resolved_bgi_font
            if bgi_preset:
                inject_extra["rpg_font_preset"] = bgi_preset
            if bgi_custom:
                inject_extra["rpg_font_custom"] = bgi_custom
            if bgi_preset or args.get("font_name"):
                bgi_font_meta = {
                    "enabled": True,
                    "preset": bgi_preset or "ms_yahei",
                    "custom": bgi_custom,
                    "ui_preset": bgi_preset or "ms_yahei",
                    "ui_custom": bgi_custom,
                    "font_name": resolved_bgi_font,
                }
        if manifest.adapter_name in ("rpgmaker_rgss3", "rpgmaker_mv_mz", "artemis_pfs"):
            if "rpg_font_enable" in args:
                inject_extra["rpg_font_enable"] = bool(args.get("rpg_font_enable"))
            if args.get("rpg_font_preset") or args.get("rpg_ui_font_preset"):
                inject_extra["rpg_font_preset"] = str(args.get("rpg_font_preset") or args.get("rpg_ui_font_preset")).strip()
            if "rpg_font_custom" in args or "rpg_ui_font_custom" in args:
                inject_extra["rpg_font_custom"] = str(args.get("rpg_font_custom") or args.get("rpg_ui_font_custom") or "").strip()
            if args.get("rpg_body_font_preset"):
                inject_extra["rpg_body_font_preset"] = str(args.get("rpg_body_font_preset")).strip()
            if "rpg_body_font_custom" in args:
                inject_extra["rpg_body_font_custom"] = str(args.get("rpg_body_font_custom") or "").strip()

        def _run_inject_core() -> Dict[str, Any]:
            with self._bg_lock:
                self._inject_jobs[key] = {
                    "status": "running",
                    "phase": "validating",
                    "done": 0,
                    "total": 0,
                    "current_file": "",
                    "detail": "正在校验已译文档（预览补丁模式）..." if partial else "正在校验译文完整性（全量补丁模式）...",
                }
            report, translated_docs = validate_workspace(ws, allow_empty=allow_empty, partial=partial)
            if not report.ok and not skip_validate:
                dash = self._build_dashboard(str(ws.root))
                payload = {
                    "ok": False,
                    "circuit_broken": True,
                    "error": f"回封前校验发现 {len(report.errors)} 处错误，已触发熔断拦截。",
                    "report": report.to_dict(),
                    "dashboard": dash,
                }
                with self._bg_lock:
                    self._inject_jobs[key] = {
                        "status": "failed",
                        "phase": "failed",
                        "done": 0,
                        "total": 0,
                        "error": payload["error"],
                        "report": payload["report"],
                    }
                return payload

            registry = create_default_registry()
            adapter = registry.get(manifest.adapter_name)
            total_est = len(translated_docs)

            def _on_prog(done: int, total: int, fname: str) -> None:
                with self._bg_lock:
                    self._inject_jobs[key] = {
                        "status": "running",
                        "phase": "injecting",
                        "done": int(done),
                        "total": int(total),
                        "current_file": str(fname or ""),
                        "detail": f"回封进度：{done} / {total}",
                    }

            with self._bg_lock:
                self._inject_jobs[key] = {
                    "status": "running",
                    "phase": "injecting",
                    "done": 0,
                    "total": total_est,
                    "current_file": "",
                    "detail": f"回封进度：0 / {total_est}",
                }

            opts = InjectOptions(
                skip_validate=skip_validate,
                output_filename=output_name,
                progress_cb=_on_prog,
                extra=inject_extra,
            )
            out_files = adapter.inject(ws, translated_docs, options=opts)
            try:
                mf_after = ws.load_manifest()
                mf_after.stats["last_patch_mode"] = "preview" if partial else "full"
                mf_after.stats["last_patch_docs_count"] = len(translated_docs)
                if bgi_font_meta is not None:
                    mf_after.adapter_meta["rpg_font"] = bgi_font_meta
                ws.save_manifest(mf_after)
            except Exception:
                pass
            dash = self._build_dashboard(str(ws.root))
            payload = {
                "ok": True,
                "workspace": str(ws.root),
                "adapter": adapter.name,
                "partial": partial,
                "patch_mode": "preview" if partial else "full",
                "translated_docs_count": len(translated_docs),
                "outputs": [str(p) for p in out_files],
                "dashboard": dash,
            }
            with self._bg_lock:
                self._inject_jobs[key] = {
                    "status": "done",
                    "phase": "done",
                    "partial": partial,
                    "patch_mode": "preview" if partial else "full",
                    "translated_docs_count": len(translated_docs),
                    "done": len(out_files),
                    "total": len(out_files),
                    "outputs_count": len(out_files),
                    "detail": (
                        f"已生成预览补丁（{len(translated_docs)} 份已译文档，产出 {len(out_files)} 个文件）"
                        if partial
                        else f"已生成全量补丁（{len(translated_docs)} 份文档，产出 {len(out_files)} 个文件）"
                    ),
                }
            return payload

        if not background:
            payload = _run_inject_core()
            if not payload.get("ok"):
                return _tool_result(str(payload.get("error") or "回封失败"), payload)
            return _tool_result(
                f"[inject] adapter={payload['adapter']} | outputs={len(payload['outputs'])} -> {ws.patch_output_dir}",
                payload,
            )

        with self._bg_lock:
            existing = self._inject_jobs.get(key)
            if existing and existing.get("status") == "running":
                return _tool_result("回封任务正在运行中", {"ok": True, "started": True, "inject_job": existing})
            self._inject_jobs[key] = {
                "status": "running",
                "phase": "validating",
                "done": 0,
                "total": 0,
                "detail": "正在启动回封...",
            }

        def _bg_worker() -> None:
            try:
                _run_inject_core()
            except Exception as exc:
                with self._bg_lock:
                    self._inject_jobs[key] = {
                        "status": "error",
                        "phase": "error",
                        "done": 0,
                        "total": 0,
                        "error": str(exc),
                    }

        threading.Thread(target=_bg_worker, daemon=True).start()
        return _tool_result("已在后台启动回封任务", {"ok": True, "started": True, "inject_job": self._inject_jobs[key]})

    def tool_app_deploy_patch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        manifest = ws.load_manifest()
        target = str(args.get("target") or "").strip() or None
        dry_run = bool(args.get("dry_run", False))
        deploy_font_applied: Optional[bool] = None

        if "deploy_font" in args and manifest.adapter_name in ("rpgmaker_rgss3", "rpgmaker_mv_mz", "artemis_pfs"):
            font_enable = bool(args.get("deploy_font"))
            saved_font = dict(manifest.adapter_meta.get("rpg_font") or {})
            font_preset = str(
                args.get("rpg_font_preset")
                or args.get("rpg_ui_font_preset")
                or saved_font.get("preset")
                or "source_han_sans"
            ).strip()
            font_custom = str(
                args.get("rpg_font_custom")
                if "rpg_font_custom" in args
                else (args.get("rpg_ui_font_custom") if "rpg_ui_font_custom" in args else saved_font.get("custom", ""))
            ).strip()
            body_preset = str(
                args.get("rpg_body_font_preset")
                or saved_font.get("body_preset")
                or "source_han_serif"
            ).strip()
            body_custom = str(
                args.get("rpg_body_font_custom")
                if "rpg_body_font_custom" in args
                else saved_font.get("body_custom", "")
            ).strip()
            if manifest.adapter_name == "artemis_pfs":
                if font_preset == "none" and body_preset == "none":
                    font_enable = False
            elif font_preset == "none":
                font_enable = False
            if not dry_run:
                if manifest.adapter_name == "rpgmaker_mv_mz":
                    font_res = patch_mv_mz_workspace_font(
                        ws,
                        enabled=font_enable,
                        font_preset=font_preset,
                        custom_font=font_custom,
                    )
                    font_outs = list(font_res.get("output_files") or []) if font_res.get("ok") else []
                elif manifest.adapter_name == "artemis_pfs":
                    font_res = patch_artemis_workspace_font(
                        ws,
                        enabled=font_enable,
                        font_preset=font_preset,
                        custom_font=font_custom,
                        body_font_preset=body_preset,
                        body_custom_font=body_custom,
                    )
                    font_outs = list(font_res.get("output_files") or []) if font_res.get("ok") else []
                else:
                    font_res = patch_rgss3_workspace_font(
                        ws,
                        enabled=font_enable,
                        font_preset=font_preset,
                        custom_font=font_custom,
                    )
                    out_p = Path(str(font_res.get("output_path") or ""))
                    font_outs = []
                    if font_enable and out_p.is_file():
                        try:
                            font_outs.append(out_p.relative_to(ws.patch_output_dir).as_posix())
                        except ValueError:
                            pass
                saved_font.update({
                    "enabled": font_enable,
                    "preset": font_preset,
                    "custom": font_custom,
                    "ui_preset": font_preset,
                    "ui_custom": font_custom,
                    "body_preset": body_preset,
                    "body_custom": body_custom,
                    "font_chain": resolve_rpg_font_chain(font_preset, font_custom),
                    "output_files": font_outs,
                })
                manifest.adapter_meta["rpg_font"] = saved_font
                ws.save_manifest(manifest)
            deploy_font_applied = font_enable

        res = deploy_patch(ws, target_game_dir=target, dry_run=dry_run)
        dash = self._build_dashboard(str(ws.root))
        payload = {**res.to_dict(), "dashboard": dash}
        if deploy_font_applied is not None:
            payload["deploy_font"] = deploy_font_applied
        return _tool_result(f"[deploy] backup={res.backup_id}", payload)

    def tool_app_rollback_patch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        backup_id = str(args.get("backup_id") or "").strip() or None
        to_initial = bool(args.get("to_initial", False))
        res = rollback_patch(ws, backup_id=backup_id, to_initial=to_initial)
        dash = self._build_dashboard(str(ws.root))
        return _tool_result(f"[rollback] backup={res['backup_id']}", {**res, "dashboard": dash})

    def tool_app_delete_backup(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        backup_id = str(args.get("backup_id") or "").strip()
        res = delete_backup(ws, backup_id=backup_id)
        dash = self._build_dashboard(str(ws.root))
        return _tool_result(f"[delete_backup] backup={res['deleted_backup_id']}", {**res, "dashboard": dash})

    # ------------------------------------------------------------------
    # Multi-API Profiles, Style Guides & Translate-Helper Importer
    # ------------------------------------------------------------------

    def tool_app_api_profiles(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        if action == "list":
            return _tool_result("api profiles", {"ok": True, "api_profiles": self.store.list_api_profiles()})
        if action == "upsert":
            saved = self.store.upsert_api_profile(args.get("profile") or args)
            return _tool_result(
                f"已保存 API 配置：{saved['name']}",
                {"ok": True, "profile": saved, "api_profiles": self.store.list_api_profiles()},
            )
        if action == "delete":
            pid = str(args.get("id") or "").strip()
            updated = self.store.delete_api_profile(pid)
            return _tool_result("已删除 API 配置", {"ok": True, "api_profiles": updated})
        if action == "toggle":
            pid = str(args.get("id") or "").strip()
            en = args.get("enabled") if "enabled" in args else None
            try:
                res = self.store.toggle_api_profile(pid, enabled=en)
            except KeyError as exc:
                return _tool_result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)
            return _tool_result(
                f"API 节点已{'启用' if res['enabled'] else '停用'}",
                {"ok": True, **res},
            )
        if action == "clone":
            pid = str(args.get("id") or "").strip()
            try:
                res = self.store.clone_api_profile(pid)
            except KeyError as exc:
                return _tool_result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)
            return _tool_result(
                f"已克隆 API 节点：{res['profile']['name']}",
                {"ok": True, **res},
            )
        if action == "reorder":
            ids = args.get("ids") if isinstance(args.get("ids"), list) else []
            updated = self.store.reorder_api_profiles([str(x) for x in ids])
            return _tool_result("已更新 API 节点排序", {"ok": True, "api_profiles": updated})
        if action == "set_defaults":
            updated = self.store.set_default_roles(
                main_id=args.get("default_main_id"),
                lead_id=args.get("default_lead_id"),
                critique_id=args.get("default_critique_id"),
                review_id=args.get("default_review_id"),
            )
            return _tool_result("已更新默认领航/主力/挑刺/审核模型", {"ok": True, "api_profiles": updated})
        if action == "test":
            pid = str(args.get("id") or "").strip()
            cfg = self.store.get_api_profile(pid)
            if cfg is None:
                return _tool_result("未找到指定 API 配置", {"ok": False, "error": "未找到指定 API 配置"}, is_error=True)
            ok, msg, ms = test_api_connection(cfg, timeout_sec=15.0)
            return _tool_result(msg, {"ok": ok, "message": msg, "latency_ms": ms, "id": cfg.profile_id})
        if action == "save_ui_prefs":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            g_ids = args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None
            w_id = str(args.get("work_guide_id")) if args.get("work_guide_id") is not None else None
            conc = int(args.get("concurrency")) if args.get("concurrency") is not None else None
            sm = args.get("stage_models") if isinstance(args.get("stage_models"), dict) else None
            sel_docs = args.get("selected_doc_ids") if isinstance(args.get("selected_doc_ids"), list) else None
            gd_val = str(args.get("game_dir")) if args.get("game_dir") is not None else None
            dwr_val = str(args.get("default_workspace_root")) if args.get("default_workspace_root") is not None else None
            saved_ui = self._update_ui_prefs(
                workspace=ws_str,
                global_guide_ids=g_ids,
                work_guide_id=w_id,
                concurrency=conc,
                stage_models=sm,
                selected_doc_ids=sel_docs,
                game_dir=gd_val,
                default_workspace_root=dwr_val,
            )
            return _tool_result("界面偏好已保存", {"ok": True, "ui_prefs": saved_ui})

        return _tool_result(f"未知操作：{action}", {"ok": False, "error": f"Unknown action: {action}"}, is_error=True)

    def tool_app_style_guides(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        if action == "list":
            return _tool_result("style guides", {"ok": True, "style_guides": self.store.list_guides()})
        if action == "upsert":
            saved = self.store.upsert_guide(args.get("guide") or args)
            return _tool_result(
                f"已保存翻译规范：{saved['name']}",
                {"ok": True, "guide": saved, "style_guides": self.store.list_guides()},
            )
        if action == "bind_workspace":
            gid = str(args.get("id") or "").strip()
            ws_target = str(args.get("workspace") or "").strip()
            if not gid:
                return _tool_result("缺少规范 id", {"ok": False, "error": "缺少规范 id"}, is_error=True)
            bound = self.store.bind_guide_workspace(gid, ws_target)
            if bound is None:
                return _tool_result("未找到指定作品规范", {"ok": False, "error": "未找到指定作品规范"}, is_error=True)
            if ws_target:
                self._update_ui_prefs(workspace=ws_target, work_guide_id=gid)
            return _tool_result(
                f"已绑定工作区：{bound['name']}",
                {"ok": True, "guide": bound, "style_guides": self.store.list_guides()},
            )
        if action == "delete":
            gid = str(args.get("id") or "").strip()
            scope = str(args.get("scope") or "global").strip()
            updated = self.store.delete_guide(gid, scope=scope)
            return _tool_result("已删除翻译规范", {"ok": True, "style_guides": updated})
        if action == "reorder":
            scope = str(args.get("scope") or "global").strip()
            ids = args.get("ids") if isinstance(args.get("ids"), list) else []
            updated = self.store.reorder_guides(scope=scope, ordered_ids=[str(x) for x in ids])
            return _tool_result("已更新翻译规范排序", {"ok": True, "style_guides": updated})
        if action == "parse_glossary":
            raw_text = str(args.get("raw_text") or "")
            fmt = str(args.get("format") or "auto")
            entries = parse_glossary_text(raw_text, fmt=fmt)
            return _tool_result(
                f"解析完成：共 {len(entries)} 条",
                {"ok": True, "entries": entries, "count": len(entries)},
            )
        if action == "read_raw_archive":
            gid = str(args.get("id") or "").strip()
            scope = str(args.get("scope") or "work").strip()
            guides_doc = self.store.list_guides()
            pool = guides_doc.get("work_guides" if scope == "work" else "global_guides", [])
            target_g = next((g for g in pool if str(g.get("id")) == gid), None)
            if not target_g:
                return _tool_result("未找到指定规范", {"ok": False, "error": "未找到指定规范"}, is_error=True)
            raw_path_str = str(target_g.get("raw_archive_path") or "").strip()
            raw_p: Optional[Path] = Path(raw_path_str) if raw_path_str else None
            ws_str = self._resolve_workspace_str(args.get("workspace") or target_g.get("workspace"))
            if (raw_p is None or not raw_p.is_file()) and ws_str:
                fallback_p = GameWorkspace(ws_str).extracted_dir / "lead_guide_raw.md"
                if fallback_p.is_file():
                    raw_p = fallback_p
                    # Auto-heal stale raw_archive_path after workspace relocation
                    if str(raw_p) != raw_path_str:
                        try:
                            self.store.upsert_guide(
                                scope=scope,
                                payload={**target_g, "raw_archive_path": str(raw_p)},
                            )
                        except Exception:
                            pass
            if raw_p is None:
                return _tool_result("该规范暂无领航原始返回留档", {"ok": False, "error": "该规范暂无领航原始返回留档"}, is_error=True)
            if not raw_p.is_file():
                return _tool_result(f"原始留档文件不存在：{raw_p}", {"ok": False, "error": f"文件不存在：{raw_p}", "path": str(raw_p)}, is_error=True)
            text = raw_p.read_text(encoding="utf-8", errors="replace")
            return _tool_result(
                f"已读取原始留档：{raw_p}",
                {"ok": True, "path": str(raw_p), "content": text, "chars": len(text)},
            )
        if action == "reimport_raw_archive":
            gid = str(args.get("id") or "").strip()
            scope = str(args.get("scope") or "work").strip()
            raw_text = str(args.get("raw_text") or "").strip()
            overwrite_db = bool(args.get("overwrite_db", True))
            if not gid or not raw_text:
                return _tool_result("规范 ID 或内容不能为空", {"ok": False, "error": "缺少规范 ID 或内容"}, is_error=True)

            guides_doc = self.store.list_guides()
            pool = guides_doc.get("work_guides" if scope == "work" else "global_guides", [])
            target_g = next((g for g in pool if str(g.get("id")) == gid), None)
            if not target_g:
                return _tool_result("未找到指定规范", {"ok": False, "error": "未找到指定规范"}, is_error=True)

            ws_str = self._resolve_workspace_str(args.get("workspace") or target_g.get("workspace"))
            raw_path_str = str(target_g.get("raw_archive_path") or "").strip()
            raw_p: Optional[Path] = Path(raw_path_str) if raw_path_str else None
            ws: Optional[GameWorkspace] = GameWorkspace(ws_str) if ws_str else None

            if (raw_p is None or not raw_p.parent.exists()) and ws is not None:
                ws.extracted_dir.mkdir(parents=True, exist_ok=True)
                raw_p = ws.extracted_dir / "lead_guide_raw.md"
            if raw_p is not None:
                raw_p.parent.mkdir(parents=True, exist_ok=True)
                raw_p.write_text(raw_text + "\n", encoding="utf-8")

            clean_content, parsed_terms = extract_markdown_glossary_tables(raw_text)
            split_res: Dict[str, Any] = {
                "db_updated": 0,
                "db_kept_existing": 0,
                "filtered_out": 0,
                "guide_entries": parsed_terms,
                "guide_count": len(parsed_terms),
            }
            if ws is not None and ws.exists():
                split_res = split_and_apply_plan_a_glossary(ws, parsed_terms, overwrite_existing=overwrite_db)
                build_workspace_term_graph(ws)

            saved = self.store.upsert_guide(
                {
                    **target_g,
                    "content": clean_content,
                    "glossary": normalize_glossary_entries(split_res["guide_entries"]),
                    "raw_archive_path": str(raw_p) if raw_p is not None else raw_path_str,
                }
            )
            msg = (
                f"已导入并覆盖：{saved['name']}（同步数据库词表 {split_res['db_updated']} 条，"
                f"写入作品词库 {split_res['guide_count']} 条，过滤低价值词 {split_res.get('filtered_out', 0)} 条）"
            )
            return _tool_result(
                msg,
                {
                    "ok": True,
                    "guide": saved,
                    "db_updated": split_res["db_updated"],
                    "db_kept_existing": split_res.get("db_kept_existing", 0),
                    "filtered_out": split_res.get("filtered_out", 0),
                    "guide_count": split_res["guide_count"],
                    "raw_archive_path": str(raw_p) if raw_p is not None else raw_path_str,
                },
            )
        if action in ("auto_extract", "auto_extract_start"):
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            if not ws_str:
                return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
            ws = GameWorkspace(ws_str)
            lead_id = str(args.get("lead_api_id") or "").strip() or None
            disabled_err = self._find_disabled_api_error([("领航模型", lead_id)])
            if disabled_err:
                return _tool_result(disabled_err, {"ok": False, "error": disabled_err}, is_error=True)
            lead_cfg = self.store.get_api_profile(lead_id)
            if lead_cfg is None or not lead_cfg.is_ready:
                err_msg = self._format_api_not_ready_error("领航模型", lead_cfg)
                return _tool_result(err_msg, {"ok": False, "error": err_msg}, is_error=True)
            global_ids = args.get("global_guide_ids")
            global_text = self.store.compose_style_guide(global_guide_ids=global_ids, work_guide_id=None)
            target_lang = str(args.get("target_lang") or "简体中文")

            def _execute_extract() -> Tuple[str, Dict[str, Any]]:
                draft = extract_work_style_guide(
                    ws,
                    make_api_translator(lead_cfg),
                    global_guide_text=global_text,
                    target_lang=target_lang,
                )
                mf = ws.load_manifest()

                # 1. Archive untouched Lead raw response to workspace 02_extracted/lead_guide_raw.md
                ws.extracted_dir.mkdir(parents=True, exist_ok=True)
                raw_archive = ws.extracted_dir / "lead_guide_raw.md"
                raw_archive.write_text(draft.strip() + "\n", encoding="utf-8")

                # 2. Extract bilingual Markdown tables & apply Plan A precision split
                clean_content, parsed_terms = extract_markdown_glossary_tables(draft)
                split_res = split_and_apply_plan_a_glossary(ws, parsed_terms)

                proj_label = (
                    str(mf.project_name or "").strip()
                    or str((mf.adapter_meta or {}).get("game_title") or "").strip()
                    or (Path(mf.game_dir).name if mf.game_dir else "")
                    or ws.root.name
                )
                gid = f"work_{proj_label}"
                existing_w = next(
                    (w for w in self.store.list_guides().get("work_guides", []) if str(w.get("id")) == gid),
                    None,
                )
                existing_gl = normalize_glossary_entries((existing_w or {}).get("glossary") or [])
                merged_gl = normalize_glossary_entries(existing_gl + split_res["guide_entries"])

                saved = self.store.upsert_guide(
                    {
                        "id": gid,
                        "name": f"{proj_label}（领航自动提炼）",
                        "scope": "work",
                        "workspace": str(ws.root),
                        "content": clean_content,
                        "glossary": merged_gl,
                        "raw_archive_path": str(raw_archive),
                    }
                )
                msg = (
                    f"领航提炼完成：{saved['name']}（方案 A 分流：回填数据库 {split_res['db_updated']} 条，"
                    f"保留既有库译 {split_res.get('db_kept_existing', 0)} 条，"
                    f"过滤低价值词 {split_res.get('filtered_out', 0)} 条，"
                    f"写入角色表 {split_res['guide_count']} 条；原始返回已留档至 {raw_archive.name}）"
                )
                payload = {
                    "ok": True,
                    "guide": saved,
                    "style_guides": self.store.list_guides(),
                    "split_summary": {
                        "parsed_total": len(parsed_terms),
                        "db_updated": split_res["db_updated"],
                        "db_kept_existing": split_res.get("db_kept_existing", 0),
                        "filtered_out": split_res.get("filtered_out", 0),
                        "guide_count": split_res["guide_count"],
                        "raw_archive_path": str(raw_archive),
                    },
                }
                return msg, payload

            if action == "auto_extract" and not bool(args.get("async_mode", False)):
                msg, payload = _execute_extract()
                return _tool_result(msg, payload)

            ws_key = os.path.normcase(str(ws.root))
            with self._bg_lock:
                cur = self._guide_jobs.get(ws_key)
                if cur and cur.get("status") == "running":
                    elapsed = round(time.time() - float(cur.get("started_at") or time.time()), 1)
                    snap = dict(cur, elapsed_sec=elapsed)
                    return _tool_result(
                        f"领航提炼正在后台运行中（已耗时 {elapsed}s）",
                        {"ok": True, "status": "running", "job": snap},
                    )
                model_label = str(lead_cfg.name or lead_cfg.model or lead_cfg.profile_id)
                job: Dict[str, Any] = {
                    "status": "running",
                    "started_at": time.time(),
                    "elapsed_sec": 0.0,
                    "model": model_label,
                    "timeout_sec": float(lead_cfg.timeout_sec or 120.0),
                    "message": f"正在调用 {model_label} 提炼作品规范…",
                    "result": None,
                    "error": None,
                }
                self._guide_jobs[ws_key] = job

            def _worker() -> None:
                try:
                    msg, payload = _execute_extract()
                    with self._bg_lock:
                        j = self._guide_jobs.get(ws_key)
                        if j is not None:
                            j["status"] = "done"
                            j["elapsed_sec"] = round(time.time() - float(j.get("started_at") or time.time()), 1)
                            j["message"] = msg
                            j["result"] = payload
                except Exception as exc:
                    with self._bg_lock:
                        j = self._guide_jobs.get(ws_key)
                        if j is not None:
                            j["status"] = "error"
                            j["elapsed_sec"] = round(time.time() - float(j.get("started_at") or time.time()), 1)
                            j["error"] = str(exc)
                            j["message"] = f"提炼失败：{exc}"

            threading.Thread(target=_worker, name=f"gameloc-guide-{ws.root.name}", daemon=True).start()
            return _tool_result(
                f"已启动后台领航提炼任务（模型：{job['model']}，超时上限：{int(job['timeout_sec'])}s）",
                {"ok": True, "status": "running", "job": dict(job)},
            )
        if action == "auto_extract_status":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            if not ws_str:
                return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
            ws_key = os.path.normcase(str(GameWorkspace(ws_str).root))
            with self._bg_lock:
                cur = self._guide_jobs.get(ws_key)
                if not cur:
                    return _tool_result("当前无提炼任务", {"ok": True, "status": "idle", "job": None})
                snap = dict(cur)
                if snap.get("status") == "running":
                    snap["elapsed_sec"] = round(time.time() - float(snap.get("started_at") or time.time()), 1)
            status = str(snap.get("status") or "idle")
            if status == "done" and isinstance(snap.get("result"), dict):
                out = dict(snap["result"])
                out["status"] = "done"
                out["elapsed_sec"] = snap.get("elapsed_sec", 0.0)
                return _tool_result(str(snap.get("message") or "领航提炼完成"), out)
            if status == "error":
                err = str(snap.get("error") or "未知错误")
                return _tool_result(
                    f"提炼失败：{err}",
                    {"ok": False, "status": "error", "error": err, "elapsed_sec": snap.get("elapsed_sec", 0.0)},
                )
            return _tool_result(
                str(snap.get("message") or "正在提炼作品规范…"),
                {"ok": True, "status": "running", "job": snap},
            )
        if action == "save_ui_prefs":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            g_ids = args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None
            w_id = str(args.get("work_guide_id")) if args.get("work_guide_id") is not None else None
            conc = int(args.get("concurrency")) if args.get("concurrency") is not None else None
            sm = args.get("stage_models") if isinstance(args.get("stage_models"), dict) else None
            sel_docs = args.get("selected_doc_ids") if isinstance(args.get("selected_doc_ids"), list) else None
            gd_val = str(args.get("game_dir")) if args.get("game_dir") is not None else None
            dwr_val = str(args.get("default_workspace_root")) if args.get("default_workspace_root") is not None else None
            saved_ui = self._update_ui_prefs(
                workspace=ws_str,
                global_guide_ids=g_ids,
                work_guide_id=w_id,
                concurrency=conc,
                stage_models=sm,
                selected_doc_ids=sel_docs,
                game_dir=gd_val,
                default_workspace_root=dwr_val,
            )
            return _tool_result("界面偏好已保存", {"ok": True, "ui_prefs": saved_ui})

        return _tool_result(f"未知操作：{action}", {"ok": False, "error": f"Unknown action: {action}"}, is_error=True)

    def tool_app_workspace_glossary(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)

        if action == "list":
            entries = load_workspace_glossary(ws)
            query = str(args.get("query") or "").strip().lower()
            category = str(args.get("category") or "").strip()
            only_untranslated = bool(args.get("only_untranslated", False))

            categories = sorted({e.get("category") or "Custom" for e in entries})
            filtered = entries
            if category and category != "ALL":
                filtered = [e for e in filtered if (e.get("category") or "Custom") == category]
            if only_untranslated:
                filtered = [e for e in filtered if not (e.get("target") or "").strip()]
            if query:
                filtered = [
                    e
                    for e in filtered
                    if query in (e.get("source") or "").lower()
                    or query in (e.get("target") or "").lower()
                    or query in (e.get("context") or "").lower()
                ]

            page_size = int(args.get("page_size") or 50)
            if page_size not in (50, 100, 200):
                page_size = 50
            total_filtered = len(filtered)
            total_pages = max(1, (total_filtered + page_size - 1) // page_size)
            page = max(1, min(total_pages, int(args.get("page") or 1)))
            start = (page - 1) * page_size
            items = filtered[start : start + page_size]

            return _tool_result(
                f"workspace glossary page {page}/{total_pages}",
                {
                    "ok": True,
                    "workspace": str(ws.root),
                    "total": len(entries),
                    "filtered_total": total_filtered,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "categories": categories,
                    "items": items,
                },
            )

        if action == "update_entry":
            res = update_workspace_glossary_entry(
                ws,
                source=str(args.get("source") or ""),
                target=str(args.get("target") or ""),
                context=args.get("context") if "context" in args else None,
                category=str(args.get("category") or "").strip() or None,
            )
            return _tool_result(f"已更新词条：{res['entry']['source']} => {res['entry']['target']}", res)

        if action == "batch_import":
            raw_text = str(args.get("raw_text") or "")
            fmt = str(args.get("format") or "auto")
            parsed = parse_glossary_text(raw_text, fmt=fmt)
            if not parsed:
                return _tool_result("未解析到任何有效词条", {"ok": False, "error": "未解析到任何有效词条"}, is_error=True)
            res = batch_upsert_workspace_glossary(ws, parsed)
            msg = f"批量导入完成：覆盖 {res['overwritten']} 条，新增 {res['added']} 条（共 {res['total']} 条）"
            return _tool_result(msg, {**res, "message": msg})

        if action == "export":
            entries = load_workspace_glossary(ws)
            out_tsv = ws.extracted_dir / "glossary_export.tsv"
            out_tsv.parent.mkdir(parents=True, exist_ok=True)
            lines = ["# 原文\t译文\t分类\t上下文"]
            for e in entries:
                src = str(e.get("source") or "").replace("\t", " ").replace("\n", " ")
                tgt = str(e.get("target") or "").replace("\t", " ").replace("\n", " ")
                cat = str(e.get("category") or "").replace("\t", " ")
                ctx = str(e.get("context") or "").replace("\t", " ").replace("\n", " ")
                lines.append(f"{src}\t{tgt}\t{cat}\t{ctx}")
            out_tsv.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
            msg = f"已导出 {len(entries)} 条数据库词条至 {out_tsv.name}"
            return _tool_result(msg, {"ok": True, "path": str(out_tsv), "count": len(entries), "message": msg})

        if action == "save_ui_prefs":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            g_ids = args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None
            w_id = str(args.get("work_guide_id")) if args.get("work_guide_id") is not None else None
            conc = int(args.get("concurrency")) if args.get("concurrency") is not None else None
            sm = args.get("stage_models") if isinstance(args.get("stage_models"), dict) else None
            sel_docs = args.get("selected_doc_ids") if isinstance(args.get("selected_doc_ids"), list) else None
            gd_val = str(args.get("game_dir")) if args.get("game_dir") is not None else None
            dwr_val = str(args.get("default_workspace_root")) if args.get("default_workspace_root") is not None else None
            saved_ui = self._update_ui_prefs(
                workspace=ws_str,
                global_guide_ids=g_ids,
                work_guide_id=w_id,
                concurrency=conc,
                stage_models=sm,
                selected_doc_ids=sel_docs,
                game_dir=gd_val,
                default_workspace_root=dwr_val,
            )
            return _tool_result("界面偏好已保存", {"ok": True, "ui_prefs": saved_ui})

        return _tool_result(f"未知操作：{action}", {"ok": False, "error": f"Unknown action: {action}"}, is_error=True)

    def tool_app_import_translate_helper(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "inspect").strip().lower()
        if action == "inspect":
            info = self.store.inspect_translate_helper_sources()
            return _tool_result("inspect translate-helper", {"ok": True, "info": info})
        if action == "import":
            import_guides = bool(args.get("import_guides", True))
            import_apis = bool(args.get("import_apis", False))
            res = self.store.import_from_translate_helper(
                import_guides=import_guides,
                import_apis=import_apis,
            )
            dash = self._build_dashboard(args.get("workspace"))
            summary = (
                f"已从翻译助手导入：全局规范 {res['imported_global_guides']} 份，"
                f"作品规范 {res['imported_work_guides']} 份，API 配置 {res['imported_apis']} 项。"
            )
            return _tool_result(summary, {**res, "dashboard": dash})
        if action == "save_ui_prefs":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            g_ids = args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None
            w_id = str(args.get("work_guide_id")) if args.get("work_guide_id") is not None else None
            conc = int(args.get("concurrency")) if args.get("concurrency") is not None else None
            sm = args.get("stage_models") if isinstance(args.get("stage_models"), dict) else None
            sel_docs = args.get("selected_doc_ids") if isinstance(args.get("selected_doc_ids"), list) else None
            gd_val = str(args.get("game_dir")) if args.get("game_dir") is not None else None
            dwr_val = str(args.get("default_workspace_root")) if args.get("default_workspace_root") is not None else None
            saved_ui = self._update_ui_prefs(
                workspace=ws_str,
                global_guide_ids=g_ids,
                work_guide_id=w_id,
                concurrency=conc,
                stage_models=sm,
                selected_doc_ids=sel_docs,
                game_dir=gd_val,
                default_workspace_root=dwr_val,
            )
            return _tool_result("界面偏好已保存", {"ok": True, "ui_prefs": saved_ui})

        return _tool_result(f"未知操作：{action}", {"ok": False, "error": f"Unknown action: {action}"}, is_error=True)

    # ------------------------------------------------------------------
    # Mode B Pipeline & Proofread Execution
    # ------------------------------------------------------------------

    def _format_api_not_ready_error(self, role_label: str, cfg: Optional[Any]) -> str:
        if cfg is None:
            return f"请先在「API 与工具」中配置并选择{role_label} API。"
        missing: List[str] = []
        if not str(getattr(cfg, "api_key", "") or "").strip():
            missing.append("API Key")
        if not str(getattr(cfg, "base_url", "") or "").strip():
            missing.append("Base URL")
        if not str(getattr(cfg, "model", "") or "").strip():
            missing.append("模型名称")
        label = str(getattr(cfg, "name", "") or getattr(cfg, "model", "") or getattr(cfg, "profile_id", "") or role_label)
        if missing:
            return f"{role_label}「{label}」缺少 {' / '.join(missing)}，请前往「API 与工具」补填后重试（或切换其他已配置节点）。"
        return f"请先在「API 与工具」中配置并选择{role_label} API。"

    def _find_disabled_api_error(self, checks: List[Tuple[str, Optional[str]]]) -> Optional[str]:
        disabled_items: List[str] = []
        seen = set()
        for role_label, pid in checks:
            if not pid:
                continue
            key = (role_label, pid)
            if key in seen:
                continue
            seen.add(key)
            enabled, display_name = self.store.get_api_profile_status(pid)
            if not enabled:
                disabled_items.append(f"{role_label}：{display_name or pid}")
        if disabled_items:
            return f"模型已禁用（{'、'.join(disabled_items)}），请重新选择或启用。"
        return None

    def tool_app_run_pipeline_b(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)

        main_id = str(args.get("main_api_id") or "").strip() or None
        lead_id = str(args.get("lead_api_id") or "").strip() or None
        db_id = str(args.get("db_api_id") or "").strip() or None
        pilot_id = str(args.get("pilot_api_id") or "").strip() or None
        critique_id = str(args.get("critique_api_id") or "").strip() or None
        review_id = str(args.get("review_api_id") or "").strip() or None
        model_checks: List[Tuple[str, Optional[str]]] = [
            ("主力模型", main_id),
            ("领航模型", lead_id),
        ]
        if bool(args.get("enable_proofread", False)) or bool(args.get("proofread_database", False)):
            model_checks.extend([("校对挑刺", critique_id), ("校对审核", review_id)])
        disabled_err = self._find_disabled_api_error(model_checks)
        if disabled_err:
            return _tool_result(disabled_err, {"ok": False, "error": disabled_err}, is_error=True)
        main_cfg = self.store.get_api_profile(main_id)
        if main_cfg is None or not main_cfg.is_ready:
            err_msg = self._format_api_not_ready_error("主力模型", main_cfg)
            return _tool_result(
                err_msg,
                {"ok": False, "error": err_msg},
                is_error=True,
            )
        lead_cfg = self.store.get_api_profile(lead_id) if lead_id else None
        db_cfg = self.store.get_api_profile(db_id) if db_id else None
        pilot_cfg = self.store.get_api_profile(pilot_id) if pilot_id else None
        critique_cfg = self.store.get_api_profile(critique_id) if critique_id else None
        review_cfg = self.store.get_api_profile(review_id) if review_id else None

        global_ids = args.get("global_guide_ids")
        work_guide_id = str(args.get("work_guide_id") or "").strip() or None
        supplementary = str(args.get("supplementary_guide") or args.get("style_hint") or "").strip()
        composed_guide = self.store.compose_style_guide(
            global_guide_ids=global_ids if isinstance(global_ids, list) else None,
            work_guide_id=work_guide_id,
            supplementary=supplementary,
        )
        work_glossary_pairs, global_glossary_pairs = self.store.compose_glossary_pairs(
            global_guide_ids=global_ids if isinstance(global_ids, list) else None,
            work_guide_id=work_guide_id,
        )

        selected_doc_ids = args.get("selected_doc_ids")
        if isinstance(selected_doc_ids, list):
            selected_doc_ids = [str(x) for x in selected_doc_ids if str(x).strip()]
        else:
            selected_doc_ids = None

        concurrency = max(1, min(MAX_CONCURRENCY, int(args.get("concurrency") or DEFAULT_CONCURRENCY)))
        self._update_ui_prefs(
            workspace=str(ws.root),
            global_guide_ids=global_ids if isinstance(global_ids, list) else None,
            work_guide_id=work_guide_id or "",
            concurrency=concurrency,
        )
        direct_through = bool(args.get("direct_through", False))
        pilot_approved = bool(args.get("pilot_approved", False))
        enable_proofread = bool(args.get("enable_proofread", False))
        proofread_database = bool(args.get("proofread_database", False))
        auto_inject = bool(args.get("auto_inject", True))
        resume = bool(args.get("resume", True))
        game_dir = str(args.get("game_dir") or "").strip() or None
        target_lang = str(args.get("target_lang") or "简体中文").strip()
        background = bool(args.get("background", True))
        key = os.path.normcase(str(ws.root))

        if not background:
            res = run_mode_b(
                ws,
                game_dir=game_dir,
                api_config=main_cfg,
                lead_api_config=lead_cfg,
                db_api_config=db_cfg,
                pilot_api_config=pilot_cfg,
                critique_api_config=critique_cfg,
                review_api_config=review_cfg,
                target_lang=target_lang,
                style_guide_text=composed_guide,
                extra_glossary_work=work_glossary_pairs,
                extra_glossary_global=global_glossary_pairs,
                concurrency=concurrency,
                selected_doc_ids=selected_doc_ids,
                direct_through=direct_through,
                pilot_approved=pilot_approved,
                enable_proofread=enable_proofread,
                proofread_database=proofread_database,
                auto_inject=auto_inject,
                resume=resume,
            )
            self._record_workspace(ws.root)
            dash = self._build_dashboard(str(ws.root))
            return _tool_result(res.message, {**res.to_dict(), "dashboard": dash})

        pause_ev = threading.Event()
        with self._bg_lock:
            existing = self._bg_jobs.get(key)
            if existing and existing.get("status") == "running":
                return _tool_result("该工作区已有翻译任务正在运行。", {"ok": True, "bg_job": existing})
            self._bg_pause_events[key] = pause_ev
            self._bg_jobs[key] = {
                "status": "running",
                "phase": "starting",
                "detail": f"正在启动飞轮任务（并发={concurrency}，直通={direct_through}）...",
            }

        def _worker() -> None:
            def _on_progress(st: Dict[str, Any]) -> None:
                with self._bg_lock:
                    self._bg_jobs[key] = {"status": "running", **st}

            try:
                res = run_mode_b(
                    ws,
                    game_dir=game_dir,
                    api_config=main_cfg,
                    lead_api_config=lead_cfg,
                    db_api_config=db_cfg,
                    pilot_api_config=pilot_cfg,
                    critique_api_config=critique_cfg,
                    review_api_config=review_cfg,
                    target_lang=target_lang,
                    style_guide_text=composed_guide,
                    extra_glossary_work=work_glossary_pairs,
                    extra_glossary_global=global_glossary_pairs,
                    concurrency=concurrency,
                    selected_doc_ids=selected_doc_ids,
                    direct_through=direct_through,
                    pilot_approved=pilot_approved,
                    enable_proofread=enable_proofread,
                    proofread_database=proofread_database,
                    auto_inject=auto_inject,
                    resume=resume,
                    pause_event=pause_ev,
                    progress_cb=_on_progress,
                )
                self._record_workspace(ws.root)
                if res.state == "paused":
                    final_status = "paused"
                elif res.awaiting_pilot_approval:
                    final_status = "awaiting_pilot_approval"
                else:
                    final_status = "done" if res.ok else "circuit_broken"
                with self._bg_lock:
                    self._bg_jobs[key] = {"status": final_status, **res.to_dict()}
            except Exception as exc:
                with self._bg_lock:
                    self._bg_jobs[key] = {"status": "error", "ok": False, "message": str(exc)}

        threading.Thread(target=_worker, daemon=True).start()
        return _tool_result(
            "已在后台启动模式 B 自动流水线。",
            {"ok": True, "started": True, "bg_job": self._bg_jobs[key]},
        )

    def tool_app_run_proofread(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        critique_id = str(args.get("critique_api_id") or args.get("main_api_id") or "").strip() or None
        review_id = str(args.get("review_api_id") or args.get("lead_api_id") or "").strip() or None
        disabled_err = self._find_disabled_api_error([("校对挑刺", critique_id), ("校对审核", review_id)])
        if disabled_err:
            return _tool_result(disabled_err, {"ok": False, "error": disabled_err}, is_error=True)
        main_cfg = self.store.get_api_profile(critique_id)
        if main_cfg is None or not main_cfg.is_ready:
            return _tool_result("校对挑刺模型 API 未配置", {"ok": False, "error": "校对挑刺模型 API 未配置"}, is_error=True)
        lead_cfg = self.store.get_api_profile(review_id) if review_id else main_cfg
        if lead_cfg is None or not lead_cfg.is_ready:
            lead_cfg = main_cfg

        composed_guide = self.store.compose_style_guide(
            global_guide_ids=args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None,
            work_guide_id=str(args.get("work_guide_id") or "").strip() or None,
            supplementary=str(args.get("supplementary_guide") or "").strip(),
        )
        selected_doc_ids = args.get("selected_doc_ids") if isinstance(args.get("selected_doc_ids"), list) else None
        concurrency = max(1, min(MAX_CONCURRENCY, int(args.get("concurrency") or DEFAULT_CONCURRENCY)))
        include_database = bool(args.get("include_database", False))
        pr_scope = str(args.get("scope") or "").strip().lower() or None
        scope_label = "数据库校对" if pr_scope == "database" else ("正文校对" if pr_scope == "script" else "双模型校对")
        resume = bool(args.get("resume", True))
        key = os.path.normcase(str(ws.root))
        background = bool(args.get("background", True))

        if not background:
            rep = run_proofread(
                ws,
                main_translator_fn=make_api_translator(main_cfg),
                lead_translator_fn=make_api_translator(lead_cfg),
                selected_doc_ids=selected_doc_ids,
                style_guide_text=composed_guide,
                target_lang=str(args.get("target_lang") or "简体中文"),
                concurrency=concurrency,
                include_database=include_database,
                scope=pr_scope,
                resume=resume,
            )
            dash = self._build_dashboard(str(ws.root))
            msg = f"{scope_label}完成：挑刺 {rep['total_flagged']} 条，领航复核采纳 {rep['total_applied']} 条，驳回 {rep['total_rejected']} 条。"
            return _tool_result(msg, {**rep, "message": msg, "dashboard": dash})

        pause_ev = threading.Event()
        with self._bg_lock:
            existing = self._bg_jobs.get(key)
            if existing and existing.get("status") == "running":
                return _tool_result("该工作区已有后台任务正在运行。", {"ok": True, "bg_job": existing})
            self._bg_pause_events[key] = pause_ev
            self._bg_jobs[key] = {
                "status": "running",
                "phase": "proofread",
                "detail": f"正在启动{scope_label}（并发×{concurrency}，挑刺 → 领航复核）...",
            }

        def _worker() -> None:
            def _on_progress(st: Dict[str, Any]) -> None:
                with self._bg_lock:
                    self._bg_jobs[key] = {"status": "running", **st}

            try:
                rep = run_proofread(
                    ws,
                    main_translator_fn=make_api_translator(main_cfg),
                    lead_translator_fn=make_api_translator(lead_cfg),
                    selected_doc_ids=selected_doc_ids,
                    style_guide_text=composed_guide,
                    target_lang=str(args.get("target_lang") or "简体中文"),
                    concurrency=concurrency,
                    include_database=include_database,
                    scope=pr_scope,
                    resume=resume,
                    pause_event=pause_ev,
                    progress_cb=_on_progress,
                )
                if rep.get("paused"):
                    msg = f"{scope_label}已平滑暂停（已校 {rep.get('checked_chunks', 0)}/{rep.get('total_chunks', 0)} 块，修正 {rep['total_applied']} 条）。再次点击即可断点续跑。"
                    with self._bg_lock:
                        self._bg_jobs[key] = {"status": "paused", "ok": True, "message": msg, "proofread_summary": rep}
                else:
                    msg = f"{scope_label}完成：挑刺 {rep['total_flagged']} 条，领航复核采纳 {rep['total_applied']} 条，驳回 {rep['total_rejected']} 条。"
                    with self._bg_lock:
                        self._bg_jobs[key] = {"status": "done", "ok": True, "message": msg, "proofread_summary": rep}
            except Exception as exc:
                with self._bg_lock:
                    self._bg_jobs[key] = {"status": "error", "ok": False, "message": str(exc)}

        threading.Thread(target=_worker, daemon=True).start()
        return _tool_result("已在后台启动双模型校对。", {"ok": True, "started": True, "bg_job": self._bg_jobs[key]})

    def tool_app_get_pipeline_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"})
        ws = GameWorkspace(ws_str)
        key = os.path.normcase(str(ws.root))
        with self._bg_lock:
            bg = self._bg_jobs.get(key)
        disk_state = load_pipeline_state(ws) if ws.root.is_dir() else None
        matrix_counts = self._summarize_matrix_counts(ws) if ws.root.is_dir() else None
        return _tool_result(
            "pipeline status",
            {"ok": True, "bg_job": bg, "pipeline_state": disk_state, "matrix_counts": matrix_counts},
        )

    def _summarize_matrix_counts(self, ws: GameWorkspace) -> Dict[str, int]:
        cp = FlywheelCheckpoint.load(ws)
        counts = {"pending": 0, "running": 0, "done": 0, "pilot": 0, "abnormal": 0, "total": 0}
        for entry in cp.data.get("chunks", {}).values():
            if not isinstance(entry, dict):
                continue
            st = str(entry.get("status") or "pending")
            if st not in counts:
                st = "pending"
            counts[st] += 1
            counts["total"] += 1
        return counts

    def tool_app_flywheel_matrix(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "get_matrix").strip().lower()
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        ws = GameWorkspace(ws_str)
        key = os.path.normcase(str(ws.root))

        if action == "pause":
            with self._bg_lock:
                ev = self._bg_pause_events.get(key)
                job = self._bg_jobs.get(key)
                if ev is not None:
                    ev.set()
                    if isinstance(job, dict) and job.get("status") == "running":
                        job["detail"] = "正在平滑暂停：等待当前请求块落盘后安全退出..."
                    return _tool_result("已发送平滑暂停信号，等待当前块完成并落盘。", {"ok": True, "pausing": True})
            return _tool_result("当前没有正在运行的后台任务。", {"ok": True, "pausing": False})

        if action == "get_matrix":
            cp = FlywheelCheckpoint.load(ws)
            pilot_data = load_pilot_exemplar(ws)
            pilot_key = str(cp.data.get("pilot_chunk_key") or (pilot_data.get("pilot_chunk_key") if pilot_data else "") or "")
            raw_chunks = [v for v in cp.data.get("chunks", {}).values() if isinstance(v, dict)]

            def _compact_chunk(c: Dict[str, Any]) -> Dict[str, Any]:
                st = str(c.get("status") or "pending")
                if st not in ("done", "pilot", "running", "abnormal", "pending"):
                    st = "pending"
                ck = str(c.get("chunk_key") or "")
                dk = str(c.get("doc_kind") or "script")
                c_total = int(c.get("chunk_total") or 0)
                c_chars = int(c.get("char_count") or 0)
                raw_pool = str(c.get("pool") or "").strip().lower()
                if dk == "database":
                    eff_pool = "database"
                elif raw_pool in ("large", "small"):
                    eff_pool = raw_pool
                else:
                    eff_pool = "small" if (c_total == 1 and c_chars < 1000) else "large"
                pr_st = str(c.get("proofread_status") or "").strip().lower()
                if pr_st not in ("checking", "flagged", "reviewing", "passed", "fixed", "failed"):
                    pr_st = ""
                mo = c.get("manual_overrides")
                m_fixes = len(mo) if isinstance(mo, dict) else int(c.get("manual_fixes") or 0)
                return {
                    "chunk_key": ck,
                    "doc_id": str(c.get("doc_id") or ""),
                    "doc_kind": dk,
                    "pool": eff_pool,
                    "stage": "core" if "__core#" in ck else ("bulk" if dk == "database" else "script"),
                    "chunk_index": int(c.get("chunk_index") or 0),
                    "chunk_total": c_total,
                    "status": st,
                    "proofread_status": pr_st,
                    "proofread_fixes": int(c.get("proofread_fixes") or 0),
                    "proofread_error": str(c.get("proofread_error") or ""),
                    "manual_fixes": m_fixes,
                    "lane_id": int(c.get("lane_id") or 0),
                    "epoch_id": int(c.get("epoch_id") or 0),
                    "char_count": c_chars,
                    "unit_count": len(c.get("uids") or []),
                    "model": str(c.get("model") or ""),
                    "error": str(c.get("error") or ""),
                    "updated_at": str(c.get("updated_at") or ""),
                }

            def _count_chunks(lst: List[Dict[str, Any]]) -> Dict[str, int]:
                cnt = {
                    "pending": 0,
                    "running": 0,
                    "done": 0,
                    "pilot": 0,
                    "abnormal": 0,
                    "manual": 0,
                    "pr_checking": 0,
                    "pr_flagged": 0,
                    "pr_reviewing": 0,
                    "pr_passed": 0,
                    "pr_fixed": 0,
                    "pr_failed": 0,
                    "total": 0,
                }
                for item in lst:
                    cnt[item["status"]] += 1
                    if int(item.get("manual_fixes") or 0) > 0:
                        cnt["manual"] += 1
                    pr_st = item.get("proofread_status") or ""
                    if pr_st == "checking":
                        cnt["pr_checking"] += 1
                    elif pr_st == "flagged":
                        cnt["pr_flagged"] += 1
                    elif pr_st == "reviewing":
                        cnt["pr_reviewing"] += 1
                    elif pr_st == "passed":
                        cnt["pr_passed"] += 1
                    elif pr_st == "fixed":
                        cnt["pr_fixed"] += 1
                    elif pr_st == "failed":
                        cnt["pr_failed"] += 1
                    cnt["total"] += 1
                return cnt

            def _filter_pool_items(items: List[Dict[str, Any]], only_abn: bool, only_man: bool) -> List[Dict[str, Any]]:
                if only_man:
                    return [x for x in items if int(x.get("manual_fixes") or 0) > 0]
                if only_abn:
                    return [x for x in items if x["status"] == "abnormal" or x["proofread_status"] == "failed"]
                return items

            # 1) Database unified matrix (all DB chunks in one flat list, sorted by canonical DB priority)
            db_raw = [_compact_chunk(c) for c in raw_chunks if str(c.get("doc_kind") or "") == "database"]
            db_raw.sort(
                key=lambda x: (
                    0 if x["stage"] == "core" else 1,
                    _GUIDE_DB_PRIORITY.get(x["doc_id"].removeprefix("db_").lower(), 50),
                    x["doc_id"],
                    x["chunk_index"],
                )
            )
            db_counts = _count_chunks(db_raw)
            db_only_abnormal = bool(args.get("db_only_abnormal", False))
            db_only_manual = bool(args.get("db_only_manual", False))
            db_items = _filter_pool_items(db_raw, db_only_abnormal, db_only_manual)

            # 2) Scripts dual-pool matrices: Large Story Pool & Small Fragment Pool
            sc_raw = [_compact_chunk(c) for c in raw_chunks if str(c.get("doc_kind") or "") != "database"]
            sc_large_raw = [x for x in sc_raw if x["pool"] != "small"]
            sc_small_raw = [x for x in sc_raw if x["pool"] == "small"]
            sc_small_raw.sort(key=lambda x: (x["doc_id"], x["chunk_index"]))

            def _summarize_docs(items: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
                by_doc: Dict[str, Dict[str, Any]] = {}
                for x in items:
                    did = x["doc_id"]
                    if not did:
                        continue
                    bucket = by_doc.setdefault(
                        did,
                        {
                            "doc_id": did,
                            "doc_kind": x["doc_kind"],
                            "total": 0,
                            "done": 0,
                            "pilot": 0,
                            "running": 0,
                            "abnormal": 0,
                            "pending": 0,
                        },
                    )
                    bucket[x["status"]] += 1
                    bucket["total"] += 1
                summary = sorted(
                    by_doc.values(),
                    key=lambda x: (0 if x["abnormal"] > 0 else 1, 0 if x["running"] > 0 else 1, x["doc_id"]),
                )
                return by_doc, summary

            sc_by_doc, sc_docs_summary = _summarize_docs(sc_raw)
            large_by_doc, large_docs_summary = _summarize_docs(sc_large_raw)
            small_by_doc, small_docs_summary = _summarize_docs(sc_small_raw)

            show_all = bool(args.get("show_all", False))
            only_abnormal = bool(args.get("only_abnormal", False))
            only_manual = bool(args.get("only_manual", False))
            small_show_all = bool(args.get("small_show_all", True))
            small_only_abnormal = bool(args.get("small_only_abnormal", False))
            small_only_manual = bool(args.get("small_only_manual", False))
            req_doc_id = str(args.get("doc_id") or "").strip()
            selected_doc_id = ""
            if not show_all:
                if req_doc_id and req_doc_id in large_by_doc:
                    selected_doc_id = req_doc_id
                elif large_docs_summary:
                    selected_doc_id = large_docs_summary[0]["doc_id"]
                elif req_doc_id and req_doc_id in sc_by_doc:
                    selected_doc_id = req_doc_id
                elif sc_docs_summary:
                    selected_doc_id = sc_docs_summary[0]["doc_id"]

            req_small_doc_id = str(args.get("small_doc_id") or "").strip()
            small_selected_doc_id = ""
            if not small_show_all:
                if req_small_doc_id and req_small_doc_id in small_by_doc:
                    small_selected_doc_id = req_small_doc_id
                elif small_docs_summary:
                    small_selected_doc_id = small_docs_summary[0]["doc_id"]

            sc_filtered = sc_raw if show_all else [x for x in sc_raw if x["doc_id"] == selected_doc_id]
            sc_filtered.sort(key=lambda x: (x["doc_id"], x["chunk_index"]))
            sc_counts = _count_chunks(sc_filtered)
            sc_items = _filter_pool_items(sc_filtered, only_abnormal, only_manual)

            large_filtered = sc_large_raw if show_all else [x for x in sc_large_raw if x["doc_id"] == selected_doc_id]
            large_filtered.sort(key=lambda x: (x["doc_id"], x["chunk_index"]))
            large_counts = _count_chunks(large_filtered)
            large_all_counts = _count_chunks(sc_large_raw)
            large_items = _filter_pool_items(large_filtered, only_abnormal, only_manual)

            small_all_counts = _count_chunks(sc_small_raw)
            small_filtered = (
                sc_small_raw
                if small_show_all
                else [x for x in sc_small_raw if x["doc_id"] == small_selected_doc_id]
            )
            small_filtered.sort(key=lambda x: (x["doc_id"], x["chunk_index"]))
            small_counts = _count_chunks(small_filtered)
            small_items = _filter_pool_items(small_filtered, small_only_abnormal, small_only_manual)

            # 2b) Large Story Pool Split View (Left: primary long doc like CommonEvents; Right: all other large maps flattened)
            large_split: Dict[str, Any] = {"enabled": False}
            if len(large_by_doc) >= 2:
                by_size = sorted(large_by_doc.values(), key=lambda x: (-x["total"], x["doc_id"]))
                primary_id = ""
                if "script_CommonEvents" in large_by_doc:
                    primary_id = "script_CommonEvents"
                elif by_size[0]["total"] >= 20 and by_size[0]["total"] >= max(1, by_size[1]["total"]) * 3:
                    primary_id = by_size[0]["doc_id"]
                if primary_id:
                    primary_raw = [x for x in sc_large_raw if x["doc_id"] == primary_id]
                    primary_raw.sort(key=lambda x: x["chunk_index"])
                    primary_counts = _count_chunks(primary_raw)
                    primary_items = _filter_pool_items(primary_raw, only_abnormal, only_manual)

                    maps_raw = [x for x in sc_large_raw if x["doc_id"] != primary_id]
                    maps_raw.sort(key=lambda x: (x["doc_id"], x["chunk_index"]))
                    maps_by_doc, maps_docs_summary = _summarize_docs(maps_raw)
                    req_maps_doc = str(args.get("maps_doc_id") or "").strip()
                    maps_selected_doc = req_maps_doc if req_maps_doc in maps_by_doc else ""
                    maps_only_abn = bool(args.get("maps_only_abnormal", False))
                    maps_only_man = bool(args.get("maps_only_manual", False))
                    maps_filtered = [x for x in maps_raw if (not maps_selected_doc or x["doc_id"] == maps_selected_doc)]
                    maps_counts = _count_chunks(maps_filtered)
                    maps_items = _filter_pool_items(maps_filtered, maps_only_abn, maps_only_man)
                    large_split = {
                        "enabled": True,
                        "primary_doc_id": primary_id,
                        "primary_counts": primary_counts,
                        "primary_chunks": primary_items,
                        "maps_docs": maps_docs_summary,
                        "maps_selected_doc_id": maps_selected_doc,
                        "maps_counts": maps_counts,
                        "maps_chunks": maps_items,
                    }

            # Live proofread summary (combines checkpoint live state + latest proofread_report.json)
            pr_live = {
                "passed_chunks": 0,
                "fixed_chunks": 0,
                "flagged_chunks": 0,
                "reviewing_chunks": 0,
                "checking_chunks": 0,
                "failed_chunks": 0,
                "total_fixes": 0,
                "remaining_flags": 0,
            }
            for raw_c in raw_chunks:
                pst = str(raw_c.get("proofread_status") or "").strip().lower()
                if pst == "passed":
                    pr_live["passed_chunks"] += 1
                elif pst == "fixed":
                    pr_live["fixed_chunks"] += 1
                    pr_live["total_fixes"] += int(raw_c.get("proofread_fixes") or 0)
                elif pst == "flagged":
                    pr_live["flagged_chunks"] += 1
                    pr_live["remaining_flags"] += len(raw_c.get("proofread_flags") or [])
                elif pst == "reviewing":
                    pr_live["reviewing_chunks"] += 1
                    pr_live["remaining_flags"] += len(raw_c.get("proofread_flags") or [])
                elif pst == "checking":
                    pr_live["checking_chunks"] += 1
                elif pst == "failed":
                    pr_live["failed_chunks"] += 1

            pr_report_disk = None
            pr_report_path = ws.root / "proofread_report.json"
            if pr_report_path.is_file():
                try:
                    pr_report_disk = json.loads(pr_report_path.read_text(encoding="utf-8"))
                except Exception:
                    pr_report_disk = None

            pr_live["has_activity"] = any(
                pr_live[k] > 0
                for k in ("passed_chunks", "fixed_chunks", "flagged_chunks", "reviewing_chunks", "checking_chunks", "failed_chunks")
            )
            if isinstance(pr_report_disk, dict):
                pr_live["report_updated_at"] = str(pr_report_disk.get("updated_at") or "")
                pr_live["report_flagged"] = int(pr_report_disk.get("total_flagged") or 0)
                pr_live["report_applied"] = int(pr_report_disk.get("total_applied") or 0)
                pr_live["report_rejected"] = int(pr_report_disk.get("total_rejected") or 0)

            overall_counts = self._summarize_matrix_counts(ws)
            pilot_summary = None
            if isinstance(pilot_data, dict):
                pilot_summary = {
                    "doc_id": pilot_data.get("doc_id") or "",
                    "chunk_index": pilot_data.get("chunk_index") or 1,
                    "pilot_chunk_key": pilot_key,
                    "approved": bool(pilot_data.get("approved")),
                    "pilot_source_block": pilot_data.get("pilot_source_block") or "",
                    "pilot_target_block": pilot_data.get("pilot_target_block") or "",
                    "exemplar_text": pilot_data.get("exemplar_text") or "",
                }

            return _tool_result(
                f"matrix db={db_counts['done']}/{db_counts['total']} large={large_all_counts['done'] + large_all_counts['pilot']}/{large_all_counts['total']} small={small_counts['done'] + small_counts['pilot']}/{small_counts['total']}",
                {
                    "ok": True,
                    "pilot_chunk_key": pilot_key,
                    "pilot_exemplar": pilot_summary,
                    "cache_stats": dict(cp.data.get("cache_stats") or {}),
                    "proofread_summary": pr_live,
                    "db_matrix": {
                        "counts": db_counts,
                        "chunks": db_items,
                    },
                    "script_matrix": {
                        "docs": sc_docs_summary,
                        "large_docs": large_docs_summary,
                        "selected_doc_id": selected_doc_id,
                        "show_all": show_all,
                        "counts": sc_counts,
                        "chunks": sc_items,
                        "large_counts": large_counts,
                        "large_all_counts": large_all_counts,
                        "large_chunks": large_items,
                        "large_split": large_split,
                        "small_docs": small_docs_summary,
                        "small_selected_doc_id": small_selected_doc_id,
                        "small_all_counts": small_all_counts,
                        "small_counts": small_counts,
                        "small_chunks": small_items,
                    },
                    # Backward-compatible aliases
                    "docs": sc_docs_summary,
                    "selected_doc_id": selected_doc_id,
                    "show_all": show_all,
                    "counts": sc_counts if sc_counts["total"] > 0 else overall_counts,
                    "overall_counts": overall_counts,
                    "chunks": sc_items if sc_items else db_items,
                },
            )

        def _flush_doc_translations_if_ready(cp_obj: FlywheelCheckpoint, doc_obj: Optional[DocumentIR], extra_tr: Optional[Dict[str, str]] = None) -> bool:
            if doc_obj is None:
                return False
            merged = cp_obj.get_doc_translations(doc_obj.doc_id)
            if extra_tr:
                merged.update(extra_tr)
            if len(merged) >= len(doc_obj.units):
                _write_document_units(ws, doc_obj, merged)
                return True
            t_path = ws.translated_path(doc_obj)
            if t_path.is_file() and merged:
                from core.ir_codec import extract_unit_text as _eut, parse_anchored_text as _pat
                parsed = _pat(t_path.read_text(encoding="utf-8"))
                disk_map: Dict[str, str] = {}
                for u in doc_obj.units:
                    raw_b = parsed.entries.get(u.uid)
                    disk_map[u.uid] = (
                        _eut(raw_b, bool(u.speaker), u.field_name)
                        if raw_b is not None
                        else u.source
                    )
                disk_map.update(merged)
                _write_document_units(ws, doc_obj, disk_map)
                return True
            return False

        if action == "get_chunk":
            chunk_key = str(args.get("chunk_key") or "").strip()
            cp = FlywheelCheckpoint.load(ws)
            entry = cp.data.get("chunks", {}).get(chunk_key)
            if not isinstance(entry, dict):
                return _tool_result(f"未找到切片：{chunk_key}", {"ok": False, "error": f"未找到切片：{chunk_key}"}, is_error=True)
            doc_id = str(entry.get("doc_id") or "")
            uids = list(entry.get("uids") or [])
            translations = entry.get("translations") if isinstance(entry.get("translations"), dict) else {}
            manual_overrides = entry.get("manual_overrides") if isinstance(entry.get("manual_overrides"), dict) else {}
            doc = next((d for d in ws.load_all_document_maps() if d.doc_id == doc_id), None)
            unit_by_id = {u.uid: u for u in doc.units} if doc else {}

            manual_changes: List[Dict[str, Any]] = []
            seen_mo: set = set()
            for uid in uids:
                rec = manual_overrides.get(uid)
                if isinstance(rec, dict):
                    seen_mo.add(uid)
                    manual_changes.append(
                        {
                            "uid": uid,
                            "before": str(rec.get("before") or ""),
                            "after": str(rec.get("after") or ""),
                            "source": str(rec.get("source") or "inline"),
                            "locked": bool(rec.get("locked", True)),
                            "updated_at": str(rec.get("updated_at") or ""),
                        }
                    )
            for uid, rec in manual_overrides.items():
                if uid not in seen_mo and isinstance(rec, dict):
                    manual_changes.append(
                        {
                            "uid": str(uid),
                            "before": str(rec.get("before") or ""),
                            "after": str(rec.get("after") or ""),
                            "source": str(rec.get("source") or "inline"),
                            "locked": bool(rec.get("locked", True)),
                            "updated_at": str(rec.get("updated_at") or ""),
                        }
                    )

            pairs: List[Dict[str, Any]] = []
            export_lines: List[str] = []
            for uid in uids:
                u = unit_by_id.get(uid)
                src_txt = u.source if u else ""
                tgt_txt = str(translations.get(uid) or "")
                spk = (u.speaker or "") if u else ""
                fld = (u.field_name or "") if u else ""
                mo_rec = manual_overrides.get(uid)
                is_manual = isinstance(mo_rec, dict)
                pairs.append(
                    {
                        "uid": uid,
                        "speaker": spk,
                        "field_name": fld,
                        "source": src_txt,
                        "target": tgt_txt,
                        "manual_edited": is_manual,
                        "manual_before": str(mo_rec.get("before") or "") if is_manual else "",
                    }
                )
                spk_tag = f"【{spk}】" if spk else (f"[{fld}] " if fld else "")
                export_lines.append(f"原文：[#{uid}] {spk_tag}{src_txt}\n译文：[#{uid}] {spk_tag}{tgt_txt}")

            return _tool_result(
                f"chunk {chunk_key}",
                {
                    "ok": True,
                    "chunk": {
                        "chunk_key": chunk_key,
                        "doc_id": doc_id,
                        "doc_kind": str(entry.get("doc_kind") or "script"),
                        "chunk_index": int(entry.get("chunk_index") or 0),
                        "chunk_total": int(entry.get("chunk_total") or 0),
                        "status": str(entry.get("status") or "pending"),
                        "proofread_status": str(entry.get("proofread_status") or ""),
                        "proofread_fixes": int(entry.get("proofread_fixes") or 0),
                        "proofread_error": str(entry.get("proofread_error") or ""),
                        "proofread_changes": list(entry.get("proofread_changes") or []),
                        "manual_fixes": len(manual_changes),
                        "manual_changes": manual_changes,
                        "export_paired_text": "\n\n".join(export_lines),
                        "lane_id": int(entry.get("lane_id") or 0),
                        "epoch_id": int(entry.get("epoch_id") or 0),
                        "model": str(entry.get("model") or ""),
                        "error": str(entry.get("error") or ""),
                        "updated_at": str(entry.get("updated_at") or ""),
                    },
                    "pairs": pairs,
                },
            )

        if action == "save_manual_edit":
            chunk_key = str(args.get("chunk_key") or "").strip()
            cp = FlywheelCheckpoint.load(ws)
            entry = cp.data.get("chunks", {}).get(chunk_key)
            if not isinstance(entry, dict):
                return _tool_result(f"未找到切片：{chunk_key}", {"ok": False, "error": f"未找到切片：{chunk_key}"}, is_error=True)

            edits_map: Dict[str, str] = {}
            raw_edits = args.get("edits")
            if isinstance(raw_edits, dict) and raw_edits:
                for k, v in raw_edits.items():
                    edits_map[str(k)] = str(v if v is not None else "")
            elif args.get("uid") is not None:
                uid_val = str(args.get("uid") or "").strip()
                if uid_val:
                    edits_map[uid_val] = str(args.get("target") if args.get("target") is not None else "")
            if not edits_map:
                return _tool_result("未提供待保存的修改内容", {"ok": False, "error": "未提供待保存的修改内容"}, is_error=True)

            valid_uids = {str(u) for u in (entry.get("uids") or [])}
            edits_map = {k: v for k, v in edits_map.items() if k in valid_uids}
            if not edits_map:
                return _tool_result("待保存的 UID 不属于当前切片", {"ok": False, "error": "待保存的 UID 不属于当前切片"}, is_error=True)

            src_tag = str(args.get("source") or "inline").strip() or "inline"
            res = cp.apply_manual_edits(chunk_key, edits_map, source=src_tag)
            doc_id = str(entry.get("doc_id") or "")
            doc = next((d for d in ws.load_all_document_maps() if d.doc_id == doc_id), None)
            flushed = _flush_doc_translations_if_ready(cp, doc, cp.get_chunk_translations(chunk_key))
            return _tool_result(
                f"已保存手工修改：{chunk_key}（应用 {len(res['applied'])} 条，还原 {len(res['reverted'])} 条）",
                {"ok": True, **res, "flushed_translated": flushed},
            )

        if action == "revert_manual_edit":
            chunk_key = str(args.get("chunk_key") or "").strip()
            cp = FlywheelCheckpoint.load(ws)
            entry = cp.data.get("chunks", {}).get(chunk_key)
            if not isinstance(entry, dict):
                return _tool_result(f"未找到切片：{chunk_key}", {"ok": False, "error": f"未找到切片：{chunk_key}"}, is_error=True)
            uid_raw = args.get("uid")
            uid_arg = str(uid_raw).strip() if uid_raw is not None and str(uid_raw).strip() else None
            res = cp.revert_manual_edit(chunk_key, uid=uid_arg)
            doc_id = str(entry.get("doc_id") or "")
            doc = next((d for d in ws.load_all_document_maps() if d.doc_id == doc_id), None)
            flushed = _flush_doc_translations_if_ready(cp, doc, cp.get_chunk_translations(chunk_key))
            return _tool_result(
                f"已还原手工修改：{chunk_key}（还原 {len(res['reverted'])} 条）",
                {"ok": True, **res, "flushed_translated": flushed},
            )

        if action == "import_chunk_text":
            chunk_key = str(args.get("chunk_key") or "").strip()
            raw_text = str(args.get("raw_text") or "").strip()
            dry_run = bool(args.get("dry_run", True))
            cp = FlywheelCheckpoint.load(ws)
            entry = cp.data.get("chunks", {}).get(chunk_key)
            if not isinstance(entry, dict):
                return _tool_result(f"未找到切片：{chunk_key}", {"ok": False, "error": f"未找到切片：{chunk_key}"}, is_error=True)
            if not raw_text:
                return _tool_result("导入文本不能为空", {"ok": False, "error": "导入文本不能为空"}, is_error=True)

            # Reuse update_pilot dual-format parsing: paired `原文：[#uid]...\n译文：[#uid]...` OR pure `[#uid] ...`
            if re.search(r"(?m)^\s*译文[：:]\s*\[#", raw_text):
                extracted_tgt_lines: List[str] = []
                copy_mode: Optional[str] = None
                for ln in raw_text.splitlines():
                    if re.match(r"^\s*原文[：:]\s*\[#", ln):
                        copy_mode = "src"
                        continue
                    m_tgt = re.match(r"^\s*译文[：:]\s*(\[#.*)$", ln)
                    if m_tgt:
                        copy_mode = "tgt"
                        extracted_tgt_lines.append(m_tgt.group(1))
                        continue
                    if copy_mode == "tgt":
                        extracted_tgt_lines.append(ln)
                normalized_text = "\n".join(extracted_tgt_lines).strip()
            else:
                normalized_text = raw_text

            from core.ir_codec import extract_unit_text as _eut, parse_anchored_text as _pat
            from core.token_guard import diff_tokens as _diff_tokens

            parsed = _pat(normalized_text)
            uids = list(entry.get("uids") or [])
            uid_set = set(uids)
            doc_id = str(entry.get("doc_id") or "")
            doc = next((d for d in ws.load_all_document_maps() if d.doc_id == doc_id), None)
            unit_by_id = {u.uid: u for u in doc.units} if doc else {}
            token_profile = (doc.token_profile if doc else "adv") or "adv"
            translations = entry.get("translations") if isinstance(entry.get("translations"), dict) else {}

            missing_uids = [u_id for u_id in uids if u_id not in parsed.entries]
            extra_uids = [u_id for u_id in parsed.order if u_id not in uid_set]

            diffs: List[Dict[str, Any]] = []
            edits_to_apply: Dict[str, str] = {}
            bracket_tag_re = re.compile(r"\[[a-zA-Z][a-zA-Z0-9_=-]*\]")

            for uid in uids:
                if uid not in parsed.entries:
                    continue
                u = unit_by_id.get(uid)
                raw_body = parsed.entries[uid]
                new_text = _eut(raw_body, bool(u and u.speaker), (u.field_name if u else None))
                cur_text = str(translations.get(uid) or "")
                if new_text == cur_text:
                    continue
                tag_warnings: List[str] = []
                if u is not None:
                    td = _diff_tokens(u.source, new_text, profile=token_profile)
                    if td.missing_critical:
                        tag_warnings.append("缺少控制符: " + ", ".join(td.missing_critical))
                    if td.extra_critical:
                        tag_warnings.append("多余控制符: " + ", ".join(td.extra_critical))
                    src_brackets = bracket_tag_re.findall(u.source)
                    if src_brackets:
                        dst_brackets = bracket_tag_re.findall(new_text)
                        from collections import Counter as _Counter
                        miss_br = list((_Counter(src_brackets) - _Counter(dst_brackets)).elements())
                        if miss_br:
                            tag_warnings.append("缺少内联标签: " + ", ".join(miss_br))
                diffs.append(
                    {
                        "uid": uid,
                        "before": cur_text,
                        "after": new_text,
                        "tag_warnings": tag_warnings,
                    }
                )
                edits_to_apply[uid] = new_text

            report = {
                "ok": True,
                "chunk_key": chunk_key,
                "dry_run": dry_run,
                "parsed_count": len(parsed.entries),
                "changed_count": len(diffs),
                "diffs": diffs,
                "missing_uids": missing_uids,
                "extra_uids": extra_uids,
                "duplicates": list(parsed.duplicates),
                "warning_count": sum(1 for d in diffs if d["tag_warnings"]),
            }
            if dry_run:
                return _tool_result(
                    f"导入预览：{chunk_key} 变动 {len(diffs)} 条（缺 {len(missing_uids)} / 多余 {len(extra_uids)}）",
                    report,
                )

            apply_res = cp.apply_manual_edits(chunk_key, edits_to_apply, source="external_import")
            flushed = _flush_doc_translations_if_ready(cp, doc, cp.get_chunk_translations(chunk_key))
            report["applied"] = apply_res["applied"]
            report["reverted"] = apply_res["reverted"]
            report["manual_fixes"] = apply_res["manual_fixes"]
            report["proofread_status"] = apply_res["proofread_status"]
            report["flushed_translated"] = flushed
            return _tool_result(
                f"外部导入完成：{chunk_key}（应用 {len(apply_res['applied'])} 条，还原 {len(apply_res['reverted'])} 条）",
                report,
            )

        if action == "retranslate_chunk":
            chunk_key = str(args.get("chunk_key") or "").strip()
            cp = FlywheelCheckpoint.load(ws)
            entry = cp.data.get("chunks", {}).get(chunk_key)
            if not isinstance(entry, dict):
                return _tool_result(f"未找到切片：{chunk_key}", {"ok": False, "error": f"未找到切片：{chunk_key}"}, is_error=True)

            doc_id = str(entry.get("doc_id") or "")
            doc = next((d for d in ws.load_all_document_maps() if d.doc_id == doc_id), None)
            if doc is None:
                return _tool_result(f"未找到文档：{doc_id}", {"ok": False, "error": f"未找到文档：{doc_id}"}, is_error=True)
            uid_set = set(entry.get("uids") or [])
            chunk_units = [u for u in doc.units if u.uid in uid_set]
            if not chunk_units:
                return _tool_result("该切片不包含有效条目", {"ok": False, "error": "该切片不包含有效条目"}, is_error=True)

            use_lead = bool(args.get("use_lead", False))
            main_id = str(args.get("main_api_id") or "").strip() or None
            lead_id = str(args.get("lead_api_id") or "").strip() or None
            disabled_err = self._find_disabled_api_error(
                [("领航模型", lead_id)] if use_lead else [("主力模型", main_id)]
            )
            if disabled_err:
                return _tool_result(disabled_err, {"ok": False, "error": disabled_err}, is_error=True)
            main_cfg = self.store.get_api_profile(main_id)
            lead_cfg = self.store.get_api_profile(lead_id)
            primary_cfg = lead_cfg if (use_lead and lead_cfg and lead_cfg.is_ready) else main_cfg
            fallback_cfg = main_cfg if use_lead else lead_cfg
            if primary_cfg is None or not primary_cfg.is_ready:
                return _tool_result("未配置可用的 API 节点", {"ok": False, "error": "未配置可用的 API 节点"}, is_error=True)

            global_ids = args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None
            work_guide_id = str(args.get("work_guide_id") or "").strip() or None
            supplementary = str(args.get("supplementary_guide") or "").strip()
            composed_guide = self.store.compose_style_guide(
                global_guide_ids=global_ids, work_guide_id=work_guide_id, supplementary=supplementary
            )
            w_pairs, g_pairs = self.store.compose_glossary_pairs(
                global_guide_ids=global_ids, work_guide_id=work_guide_id
            )
            glossary_pairs = _merge_glossary_pairs(w_pairs, _load_glossary_pairs(ws), g_pairs)
            term_graph = load_workspace_term_graph(ws)
            pilot_data = load_pilot_exemplar(ws)
            exemplar_text = str(pilot_data.get("exemplar_text") or "") if (pilot_data and doc.doc_kind != "database") else ""
            manifest = ws.load_manifest()

            cp.mark_running(chunk_key, lane_id=int(entry.get("lane_id") or 1), epoch_id=int(entry.get("epoch_id") or 1))
            ok_c, cleaned_map, err_msg = _translate_single_chunk(
                doc,
                chunk_units,
                primary_fn=make_api_translator(primary_cfg),
                fallback_fn=make_api_translator(fallback_cfg) if (fallback_cfg and fallback_cfg.is_ready and fallback_cfg.profile_id != primary_cfg.profile_id) else None,
                target_lang=str(args.get("target_lang") or "简体中文").strip(),
                glossary_pairs=glossary_pairs,
                style_guide_text=composed_guide,
                exemplar_text=exemplar_text,
                target_encoding=doc.encoding or manifest.encoding,
                term_graph=term_graph,
            )
            if ok_c:
                manual_policy = str(args.get("manual_policy") or "preserve").strip().lower()
                preserve_manual = (manual_policy != "overwrite")
                cp.mark_done(
                    chunk_key,
                    cleaned_map,
                    lane_id=int(entry.get("lane_id") or 1),
                    epoch_id=int(entry.get("epoch_id") or 1),
                    model=primary_cfg.model,
                    preserve_manual=preserve_manual,
                )
                # Flush updated doc file if all units of this doc are now available
                _flush_doc_translations_if_ready(cp, doc)
                return _tool_result(
                    f"单块重翻成功：{chunk_key}（{len(cleaned_map)} 条）",
                    {
                        "ok": True,
                        "chunk_key": chunk_key,
                        "model": primary_cfg.model,
                        "translated_count": len(cleaned_map),
                        "manual_policy": "preserve" if preserve_manual else "overwrite",
                    },
                )
            cp.mark_abnormal(
                chunk_key, err_msg, lane_id=int(entry.get("lane_id") or 1), epoch_id=int(entry.get("epoch_id") or 1)
            )
            return _tool_result(
                f"单块重翻失败：{err_msg}",
                {"ok": False, "chunk_key": chunk_key, "error": err_msg},
                is_error=True,
            )

        if action == "update_pilot":
            raw_target = str(args.get("pilot_target_block") or "").strip()
            pilot_data = load_pilot_exemplar(ws)
            if not isinstance(pilot_data, dict):
                return _tool_result("当前工作区尚无领航标杆", {"ok": False, "error": "尚无领航标杆"}, is_error=True)
            if not raw_target:
                return _tool_result("标杆译文不能为空", {"ok": False, "error": "标杆译文不能为空"}, is_error=True)

            # Accept BOTH pure `[#uid]` target blocks AND copied `原文：[#uid]...\n译文：[#uid]...` paired format
            if re.search(r"(?m)^\s*译文[：:]\s*\[#", raw_target):
                extracted_tgt_lines: List[str] = []
                copy_mode: Optional[str] = None
                for ln in raw_target.splitlines():
                    if re.match(r"^\s*原文[：:]\s*\[#", ln):
                        copy_mode = "src"
                        continue
                    m_tgt = re.match(r"^\s*译文[：:]\s*(\[#.*)$", ln)
                    if m_tgt:
                        copy_mode = "tgt"
                        extracted_tgt_lines.append(m_tgt.group(1))
                        continue
                    if copy_mode == "tgt":
                        extracted_tgt_lines.append(ln)
                new_target = "\n".join(extracted_tgt_lines).strip()
            else:
                new_target = raw_target

            # Validate anchors & tokens against original pilot pairs
            orig_pairs = pilot_data.get("pairs") or []
            if orig_pairs:
                doc_id = str(pilot_data.get("doc_id") or "pilot")
                doc_match = next((d for d in (ws.load_all_document_maps() if ws.exists() else []) if d.doc_id == doc_id), None)
                uid_map = {u.uid: u for u in doc_match.units} if doc_match else {}
                p_units: List[TextUnit] = []
                for p in orig_pairs:
                    uid = str(p.get("uid") or "")
                    if uid in uid_map:
                        p_units.append(uid_map[uid])
                    else:
                        p_units.append(TextUnit(uid=uid, source=str(p.get("source") or ""), speaker=str(p.get("speaker") or "") or None))
                p_doc = DocumentIR(
                    doc_id=doc_id,
                    doc_kind="script",
                    rel_txt_path=str(pilot_data.get("rel_txt_path") or ""),
                    source_file="",
                    encoding=(doc_match.encoding if doc_match else "utf-8"),
                    token_profile=(doc_match.token_profile if doc_match else "rpg"),
                    units=p_units,
                )
                issues, cleaned_map = validate_document(p_doc, new_target, target_encoding=p_doc.encoding)
                errs = [i for i in issues if i.severity == "error"]
                if errs:
                    err_txt = "; ".join(f"[#{e.uid or '?'}] {e.message}" for e in errs[:5])
                    return _tool_result(f"标杆校验未通过：{err_txt}", {"ok": False, "error": err_txt}, is_error=True)

                from core.ir_codec import parse_anchored_text as _parse_anchored_text
                from pipeline.runner import _load_glossary_pairs as _load_ws_glossary_pairs

                raw_parsed = _parse_anchored_text(new_target)
                ws_spk_map: Dict[str, str] = {}
                for _g in _load_ws_glossary_pairs(ws):
                    if isinstance(_g, (list, tuple)) and len(_g) >= 2:
                        _gs, _gd = str(_g[0] or "").strip(), str(_g[1] or "").strip()
                        if _gs and _gd and _gs not in ws_spk_map:
                            ws_spk_map[_gs] = _gd

                updated_pairs: List[Dict[str, str]] = []
                ex_lines: List[str] = []
                tgt_units: List[TextUnit] = []
                for u in p_units:
                    src_spk = f"【{u.speaker}】" if u.speaker else ""
                    tr_spk_name: Optional[str] = None
                    if u.speaker:
                        raw_line = raw_parsed.entries.get(u.uid, "")
                        m_spk = re.match(r"^【([^】]+)】", raw_line)
                        if m_spk:
                            tr_spk_name = m_spk.group(1).strip()
                        else:
                            tr_spk_name = ws_spk_map.get(u.speaker, u.speaker)
                    tr_spk = f"【{tr_spk_name}】" if tr_spk_name else ""
                    tr = cleaned_map.get(u.uid, u.source)
                    updated_pairs.append(
                        {
                            "uid": u.uid,
                            "speaker": u.speaker or "",
                            "target_speaker": tr_spk_name or "",
                            "source": u.source,
                            "target": tr,
                        }
                    )
                    ex_lines.append(f"原文：[#{u.uid}] {src_spk}{u.source}\n译文：[#{u.uid}] {tr_spk}{tr}")
                    tgt_units.append(
                        TextUnit(uid=u.uid, source=tr, speaker=tr_spk_name, field_name=u.field_name, context=u.context, tokens=list(u.tokens), meta=dict(u.meta))
                    )
                tgt_doc = DocumentIR(
                    doc_id=doc_id,
                    doc_kind="script",
                    rel_txt_path=p_doc.rel_txt_path,
                    source_file="",
                    encoding=p_doc.encoding,
                    token_profile=p_doc.token_profile,
                    units=tgt_units,
                )
                pilot_data["pairs"] = updated_pairs
                pilot_data["exemplar_text"] = "\n\n".join(ex_lines)
                pilot_data["pilot_target_block"] = format_anchored_text(tgt_doc, include_header=False)
            else:
                pilot_data["pilot_target_block"] = new_target
                pilot_data["exemplar_text"] = new_target

            save_pilot_exemplar(ws, pilot_data)
            ps = load_pipeline_state(ws)
            if isinstance(ps, dict) and isinstance(ps.get("pilot_preview"), dict):
                ps["pilot_preview"] = pilot_data
                save_pipeline_state(ws, ps)
            return _tool_result("标杆译文已保存并校验通过。", {"ok": True, "pilot_exemplar": pilot_data})

        if action == "reset":
            scope = str(args.get("scope") or "").strip().lower()
            with self._bg_lock:
                job = self._bg_jobs.get(key)
                if isinstance(job, dict) and job.get("status") == "running":
                    return _tool_result(
                        "当前有后台翻译任务正在运行，请先点击「平滑暂停」待任务停止后再执行重置。",
                        {"ok": False, "error": "Background job is running"},
                        is_error=True,
                    )
            try:
                res = reset_workspace_translation(ws, scope)
            except ValueError as exc:
                return _tool_result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)
            with self._bg_lock:
                self._bg_jobs.pop(key, None)
            scope_labels = {
                "pilot": "标杆译文",
                "database": "核心数据库、术语表与标杆",
                "scripts": "剧情批翻进度",
                "proofread": "校对进度",
                "all_translation": "全部翻译进度",
            }
            label = scope_labels.get(scope, scope)
            rev_note = f"，撤销校对修改 {res['reverted_edits']} 条" if res.get("reverted_edits") else ""
            msg = f"已清除{label}（清理文件 {res['removed_files']} 个，切片记录 {res['removed_chunks']} 条{rev_note}）。"
            return _tool_result(msg, res)

        if action == "save_ui_prefs":
            ws_str = self._resolve_workspace_str(args.get("workspace"))
            g_ids = args.get("global_guide_ids") if isinstance(args.get("global_guide_ids"), list) else None
            w_id = str(args.get("work_guide_id")) if args.get("work_guide_id") is not None else None
            conc = int(args.get("concurrency")) if args.get("concurrency") is not None else None
            sm = args.get("stage_models") if isinstance(args.get("stage_models"), dict) else None
            sel_docs = args.get("selected_doc_ids") if isinstance(args.get("selected_doc_ids"), list) else None
            gd_val = str(args.get("game_dir")) if args.get("game_dir") is not None else None
            dwr_val = str(args.get("default_workspace_root")) if args.get("default_workspace_root") is not None else None
            saved_ui = self._update_ui_prefs(
                workspace=ws_str,
                global_guide_ids=g_ids,
                work_guide_id=w_id,
                concurrency=conc,
                stage_models=sm,
                selected_doc_ids=sel_docs,
                game_dir=gd_val,
                default_workspace_root=dwr_val,
            )
            return _tool_result("界面偏好已保存", {"ok": True, "ui_prefs": saved_ui})

        return _tool_result(f"未知操作：{action}", {"ok": False, "error": f"Unknown action: {action}"}, is_error=True)

    def tool_app_open_folder(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws_str = self._resolve_workspace_str(args.get("workspace"))
        sub = str(args.get("subdir") or "").strip()
        if not ws_str:
            return _tool_result("未指定工作区", {"ok": False, "error": "未指定工作区"}, is_error=True)
        target = Path(ws_str) / sub if sub else Path(ws_str)
        if not target.exists():
            return _tool_result(f"目录不存在：{target}", {"ok": False, "error": f"目录不存在：{target}"}, is_error=True)
        try:
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return _tool_result(f"已打开目录：{target}", {"ok": True, "path": str(target)})
        except Exception as exc:
            return _tool_result(f"打开目录失败：{exc}", {"ok": False, "error": str(exc)}, is_error=True)

    @staticmethod
    def _detect_steam_app_id(game_dir: Optional[Path]) -> Optional[str]:
        """Detect Steam AppID from steam_appid.txt or parent steamapps/appmanifest_*.acf (read-only)."""
        if game_dir is None or not game_dir.is_dir():
            return None
        appid_txt = game_dir / "steam_appid.txt"
        if appid_txt.is_file():
            try:
                val = appid_txt.read_text(encoding="utf-8", errors="ignore").strip()
                if val.isdigit():
                    return val
            except OSError:
                pass
        if game_dir.parent.name.lower() == "common":
            steamapps = game_dir.parent.parent
            if steamapps.is_dir():
                target_dir = game_dir.name.lower()
                pat_install = re.compile(r'"installdir"\s+"([^"]+)"', re.IGNORECASE)
                pat_appid = re.compile(r'"appid"\s+"(\d+)"', re.IGNORECASE)
                try:
                    for acf in steamapps.glob("appmanifest_*.acf"):
                        try:
                            text = acf.read_text(encoding="utf-8", errors="ignore")
                        except OSError:
                            continue
                        m_dir = pat_install.search(text)
                        if m_dir and m_dir.group(1).strip().lower() == target_dir:
                            m_id = pat_appid.search(text)
                            if m_id:
                                return m_id.group(1)
                except OSError:
                    pass
        return None

    def tool_gameloc_launch_krkrextract(self, args: Dict[str, Any]) -> Dict[str, Any]:
        krkr_exe = locate_tool("KrkrExtract")
        expected_path = BIN_ROOT / "adv" / "KrkrExtract" / "KrkrExtract.Lite.exe"
        if krkr_exe is None or not krkr_exe.is_file():
            err = (
                f"未检测到 KrkrExtract.Lite.exe / KrkrExtract.exe。请下载后放置到："
                f"bin/adv/KrkrExtract/（完整路径：{expected_path}）"
            )
            return _tool_result(
                err,
                {
                    "ok": False,
                    "installed": False,
                    "expected_path": str(expected_path),
                    "error": err,
                },
                is_error=True,
            )

        game_dir_raw = str(args.get("game_dir") or "").strip()
        ws_raw = str(args.get("workspace") or "").strip()
        if not game_dir_raw and ws_raw:
            try:
                ws_obj = GameWorkspace(ws_raw)
                if ws_obj.exists():
                    game_dir_raw = ws_obj.load_manifest().game_dir
            except Exception:
                pass

        game_dir = Path(game_dir_raw).resolve() if game_dir_raw else None
        if game_dir is not None and not game_dir.is_dir():
            err = f"游戏目录不存在：{game_dir}"
            return _tool_result(err, {"ok": False, "error": err}, is_error=True)

        game_exe_raw = str(args.get("game_exe") or "").strip()
        game_exe: Optional[Path] = Path(game_exe_raw).resolve() if game_exe_raw else None
        if (game_exe is None or not game_exe.is_file()) and game_dir is not None:
            from adapters.adv.kirikiri_xp3 import _find_game_exe
            game_exe = _find_game_exe(game_dir)

        cmd = [str(krkr_exe)]
        if game_exe is not None and game_exe.is_file():
            cmd.append(str(game_exe))
        # Keep cwd as game_dir so the game finds data.xp3 / steam_api.dll,
        # and prepend KrkrExtract dir to PATH so LoadLibraryW finds KrkrExtract DLLs.
        cwd = str(game_dir) if game_dir is not None else str(krkr_exe.parent)

        env = os.environ.copy()
        krkr_dir = str(krkr_exe.parent)
        env["PATH"] = f"{krkr_dir}{os.pathsep}{env.get('PATH', '')}" if env.get("PATH") else krkr_dir
        steam_app_id = self._detect_steam_app_id(game_dir)
        if steam_app_id:
            env["SteamAppId"] = steam_app_id
            env["SteamGameId"] = steam_app_id

        # MCP stdio servers run hidden (SW_HIDE) and own the JSON-RPC stdio pipes;
        # force SW_SHOWNORMAL and detach stdio so the KrkrExtract GUI window is
        # visible and never inherits or blocks the MCP transport pipes.
        popen_kwargs: Dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1  # SW_SHOWNORMAL
            popen_kwargs["startupinfo"] = si
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception as exc:
            err = f"拉起 KrkrExtract 失败：{exc}"
            return _tool_result(err, {"ok": False, "error": err}, is_error=True)

        steam_note = f"，已自动注入 SteamAppId={steam_app_id}" if steam_app_id else ""
        msg = (
            f"已拉起 KrkrExtract（PID {proc.pid}{steam_note}），请拖入 data.xp3 解包至 "
            "KrkrExtract_Output/ 后再点击「一键提取」。"
        )
        return _tool_result(
            msg,
            {
                "ok": True,
                "installed": True,
                "mode": "cold_launch",
                "pid": proc.pid,
                "krkrextract_path": str(krkr_exe),
                "game_dir": str(game_dir) if game_dir else "",
                "game_exe": str(game_exe) if game_exe else "",
                "steam_app_id": steam_app_id or "",
            },
        )

    # ------------------------------------------------------------------
    # MCP Protocol Registration & Dispatch
    # ------------------------------------------------------------------

    def list_tools_payload(self) -> List[Dict[str, Any]]:
        pane_meta = {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "GameLoc 游戏本地化", "hideFloatingComposer": True},
                    {"type": "global", "title": "GameLoc 游戏本地化"},
                ]
            },
        }
        app_only = {"ui": {"visibility": ["app"]}}

        return [
            {
                "name": "open_gameloc_panel",
                "title": "GameLoc 游戏本地化",
                "description": "Open the antigravity-gameloc interactive side pane for game engine detection, text extraction, validation, patch injection, dual-model Mode B translation, proofread, and backup rollback.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"workspace": {"type": "string"}},
                },
                "_meta": pane_meta,
            },
            {
                "name": "gameloc_run",
                "title": "Run GameLoc Action",
                "description": "Single-entry CLI facade for antigravity-gameloc. Actions: detect, extract, validate, inject, status, tools, glossary, pipeline_b, proofread, deploy, rollback.",
                "inputSchema": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "detect",
                                "extract",
                                "validate",
                                "inject",
                                "status",
                                "tools",
                                "glossary",
                                "pipeline_b",
                                "proofread",
                                "deploy",
                                "rollback",
                            ],
                        },
                        "game_dir": {"type": "string"},
                        "workspace": {"type": "string"},
                        "adapter": {"type": "string"},
                        "bsi": {"type": "string"},
                        "merge_h": {"type": "boolean"},
                        "clean_ruby": {"type": "boolean"},
                        "clean_mode": {"type": "string", "enum": ["none", "extract_only", "full_reset"]},
                        "force": {"type": "boolean"},
                        "allow_empty": {"type": "boolean"},
                        "output_name": {"type": "string"},
                        "target": {"type": "string"},
                        "dry_run": {"type": "boolean"},
                        "backup_id": {"type": "string"},
                        "main_api_id": {"type": "string"},
                        "lead_api_id": {"type": "string"},
                        "concurrency": {"type": "integer"},
                        "direct_through": {"type": "boolean"},
                        "pilot_approved": {"type": "boolean"},
                        "enable_proofread": {"type": "boolean"},
                        "selected_doc_ids": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
            # --- App-only internal tools (invisible to model) ---
            {"name": "app_get_dashboard", "title": "Get Dashboard", "description": "App-only dashboard loader.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_pick_folder", "title": "Pick Folder", "description": "App-only native OS folder picker.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "initial_dir": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_select_workspace", "title": "Select Workspace", "description": "App-only workspace switcher.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "game_dir": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_detect_game", "title": "Detect Game", "description": "App-only engine detector.", "inputSchema": {"type": "object", "properties": {"game_dir": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_extract_game", "title": "Extract Game", "description": "App-only text extractor with smart clean_mode (extract_only / full_reset / none) and deployment/job guards.", "inputSchema": {"type": "object", "properties": {"game_dir": {"type": "string"}, "workspace": {"type": "string"}, "adapter": {"type": "string"}, "merge_h": {"type": "boolean"}, "clean_ruby": {"type": "boolean"}, "game_title": {"type": "string"}, "clean_mode": {"type": "string", "enum": ["none", "extract_only", "full_reset"]}, "force": {"type": "boolean"}}}, "_meta": app_only},
            {"name": "app_validate_workspace", "title": "Validate Workspace", "description": "App-only validator.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "allow_empty": {"type": "boolean"}}}, "_meta": app_only},
            {"name": "app_inject_patch", "title": "Inject Patch", "description": "App-only patch injector.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "workspace": {"type": "string"}, "output_name": {"type": "string"}, "allow_empty": {"type": "boolean"}, "partial": {"type": "boolean"}, "background": {"type": "boolean"}, "font_name": {"type": "string"}, "rpg_font_enable": {"type": "boolean"}, "rpg_font_preset": {"type": "string"}, "rpg_font_custom": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_deploy_patch", "title": "Deploy Patch", "description": "App-only patch deployer.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "target": {"type": "string"}, "dry_run": {"type": "boolean"}}}, "_meta": app_only},
            {"name": "app_rollback_patch", "title": "Rollback Patch", "description": "App-only backup rollback (latest, specific backup_id, or initial original game state).", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "backup_id": {"type": "string"}, "to_initial": {"type": "boolean"}}}, "_meta": app_only},
            {"name": "app_delete_backup", "title": "Delete Backup", "description": "App-only historical backup deletion (protects initial and latest backups).", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "backup_id": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_api_profiles", "title": "Manage API Profiles", "description": "App-only multi-API CRUD, toggle, clone, and connectivity test.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "id": {"type": "string"}, "enabled": {"type": "boolean"}, "profile": {"type": "object"}, "default_main_id": {"type": "string"}, "default_lead_id": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_style_guides", "title": "Manage Style Guides", "description": "App-only Global & Work style guides CRUD, glossary parser, Lead auto-extraction, Raw Archive re-import, and UI prefs persistence.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "id": {"type": "string"}, "scope": {"type": "string"}, "guide": {"type": "object"}, "workspace": {"type": "string"}, "game_dir": {"type": "string"}, "lead_api_id": {"type": "string"}, "global_guide_ids": {"type": "array", "items": {"type": "string"}}, "work_guide_id": {"type": "string"}, "concurrency": {"type": "integer"}, "stage_models": {"type": "object"}, "selected_doc_ids": {"type": "array", "items": {"type": "string"}}, "raw_text": {"type": "string"}, "overwrite_db": {"type": "boolean"}, "format": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_workspace_glossary", "title": "Manage Workspace Glossary", "description": "App-only paginated search, inline update, and batch import for workspace RPG database glossary.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "workspace": {"type": "string"}, "query": {"type": "string"}, "category": {"type": "string"}, "only_untranslated": {"type": "boolean"}, "page": {"type": "integer"}, "page_size": {"type": "integer"}, "source": {"type": "string"}, "target": {"type": "string"}, "context": {"type": "string"}, "raw_text": {"type": "string"}, "format": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_import_translate_helper", "title": "Import from Translate Helper", "description": "App-only selective read-only import from antigravity-translate-helper.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "import_guides": {"type": "boolean"}, "import_apis": {"type": "boolean"}, "workspace": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_run_pipeline_b", "title": "Run Mode B Pipeline", "description": "App-only Mode B launcher.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "game_dir": {"type": "string"}, "main_api_id": {"type": "string"}, "lead_api_id": {"type": "string"}, "db_api_id": {"type": "string"}, "pilot_api_id": {"type": "string"}, "critique_api_id": {"type": "string"}, "review_api_id": {"type": "string"}, "global_guide_ids": {"type": "array", "items": {"type": "string"}}, "work_guide_id": {"type": "string"}, "supplementary_guide": {"type": "string"}, "selected_doc_ids": {"type": "array", "items": {"type": "string"}}, "concurrency": {"type": "integer"}, "direct_through": {"type": "boolean"}, "pilot_approved": {"type": "boolean"}, "enable_proofread": {"type": "boolean"}, "auto_inject": {"type": "boolean"}, "resume": {"type": "boolean"}, "background": {"type": "boolean"}}}, "_meta": app_only},
            {"name": "app_run_proofread", "title": "Run Dual-Model Proofread", "description": "App-only standalone proofread launcher.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "main_api_id": {"type": "string"}, "lead_api_id": {"type": "string"}, "critique_api_id": {"type": "string"}, "review_api_id": {"type": "string"}, "global_guide_ids": {"type": "array", "items": {"type": "string"}}, "work_guide_id": {"type": "string"}, "supplementary_guide": {"type": "string"}, "selected_doc_ids": {"type": "array", "items": {"type": "string"}}, "concurrency": {"type": "integer"}, "background": {"type": "boolean"}}}, "_meta": app_only},
            {"name": "app_get_pipeline_status", "title": "Get Pipeline Status", "description": "App-only pipeline status poller.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}}}, "_meta": app_only},
            {"name": "app_flywheel_matrix", "title": "Flywheel Chunk Matrix & Controls", "description": "App-only chunk matrix inspector, cooperative pause, single-chunk retranslate, manual inline edit & external import, pilot exemplar editor, and granular translation reset.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}, "workspace": {"type": "string"}, "scope": {"type": "string"}, "doc_id": {"type": "string"}, "show_all": {"type": "boolean"}, "only_abnormal": {"type": "boolean"}, "only_manual": {"type": "boolean"}, "db_only_abnormal": {"type": "boolean"}, "db_only_manual": {"type": "boolean"}, "small_doc_id": {"type": "string"}, "small_show_all": {"type": "boolean"}, "small_only_abnormal": {"type": "boolean"}, "small_only_manual": {"type": "boolean"}, "maps_doc_id": {"type": "string"}, "maps_only_abnormal": {"type": "boolean"}, "maps_only_manual": {"type": "boolean"}, "chunk_key": {"type": "string"}, "uid": {"type": "string"}, "target": {"type": "string"}, "edits": {"type": "object"}, "source": {"type": "string"}, "raw_text": {"type": "string"}, "dry_run": {"type": "boolean"}, "manual_policy": {"type": "string"}, "use_lead": {"type": "boolean"}, "main_api_id": {"type": "string"}, "lead_api_id": {"type": "string"}, "global_guide_ids": {"type": "array", "items": {"type": "string"}}, "work_guide_id": {"type": "string"}, "supplementary_guide": {"type": "string"}, "target_lang": {"type": "string"}, "pilot_target_block": {"type": "string"}, "concurrency": {"type": "integer"}, "stage_models": {"type": "object"}}}, "_meta": app_only},
            {"name": "app_open_folder", "title": "Open Folder", "description": "App-only OS file explorer opener.", "inputSchema": {"type": "object", "properties": {"workspace": {"type": "string"}, "subdir": {"type": "string"}}}, "_meta": app_only},
            {"name": "gameloc_launch_krkrextract", "title": "Launch KrkrExtract", "description": "App-only launcher for KrkrExtract.exe to unpack encrypted Kirikiri2/KrKrZ XP3 archives.", "inputSchema": {"type": "object", "properties": {"game_dir": {"type": "string"}, "workspace": {"type": "string"}, "game_exe": {"type": "string"}}}, "_meta": app_only},
        ]

    def process_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            return None

        if method == "initialize":
            proto = params.get("protocolVersion") or "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "GameLoc 游戏本地化面板",
                            "description": "Side-pane workbench for game engine detection, extraction, validation, patch injection, dual-model Mode B translation & proofread.",
                            "mimeType": "text/html;profile=mcp-app",
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "resources/read":
            uri = params.get("uri")
            if uri != APP_URI:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"}}
            html_path = self._get_html_path()
            if not html_path.is_file():
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"UI HTML not found: {html_path}"}}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": html_path.read_text(encoding="utf-8"),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools_payload()}}

        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            dispatch = {
                "open_gameloc_panel": self.tool_open_gameloc_panel,
                "gameloc_run": self.tool_gameloc_run,
                "app_get_dashboard": self.tool_app_get_dashboard,
                "app_pick_folder": self.tool_app_pick_folder,
                "app_select_workspace": self.tool_app_select_workspace,
                "app_detect_game": self.tool_app_detect_game,
                "app_extract_game": self.tool_app_extract_game,
                "app_validate_workspace": self.tool_app_validate_workspace,
                "app_inject_patch": self.tool_app_inject_patch,
                "app_deploy_patch": self.tool_app_deploy_patch,
                "app_rollback_patch": self.tool_app_rollback_patch,
                "app_delete_backup": self.tool_app_delete_backup,
                "app_api_profiles": self.tool_app_api_profiles,
                "app_style_guides": self.tool_app_style_guides,
                "app_workspace_glossary": self.tool_app_workspace_glossary,
                "app_import_translate_helper": self.tool_app_import_translate_helper,
                "app_run_pipeline_b": self.tool_app_run_pipeline_b,
                "app_run_proofread": self.tool_app_run_proofread,
                "app_get_pipeline_status": self.tool_app_get_pipeline_status,
                "app_flywheel_matrix": self.tool_app_flywheel_matrix,
                "app_open_folder": self.tool_app_open_folder,
                "gameloc_launch_krkrextract": self.tool_gameloc_launch_krkrextract,
            }
            handler = dispatch.get(name)
            if not handler:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
            try:
                res = handler(args)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"Tool error: {exc}"}],
                        "structuredContent": {"ok": False, "error": str(exc)},
                    },
                }

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> None:
    parser = argparse.ArgumentParser(description="antigravity-gameloc MCP App Server")
    parser.add_argument("--plugin-root", default=str(PLUGIN_ROOT_DEFAULT))
    parser.add_argument("--data-dir", default=None)
    args, _ = parser.parse_known_args()

    plugin_root = Path(args.plugin_root).resolve()
    data_dir = (
        Path(args.data_dir).resolve()
        if args.data_dir
        else Path.home() / ".gemini" / "antigravity" / "plugin_data" / "antigravity-gameloc"
    )
    server = GameLocMcpServer(plugin_root, data_dir)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        resp = server.process_message(msg)
        if resp is not None:
            _send(resp)


if __name__ == "__main__":
    main()
