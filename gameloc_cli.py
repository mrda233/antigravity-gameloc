#!/usr/bin/env python3
"""
antigravity-gameloc unified CLI entrypoint.

Subcommands:
  detect   <game_dir>
  extract  <game_dir> --workspace <ws_dir> [--adapter ...] [--bsi ...] [--merge-h]
  validate --workspace <ws_dir>
  inject   --workspace <ws_dir> [--output-name ...]
  status   --workspace <ws_dir>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from adapters.registry import create_default_registry  # noqa: E402
from core.bin_locator import inspect_all_tools  # noqa: E402
from core.deployer import deploy_patch, list_backups, rollback_patch  # noqa: E402
from core.glossary import export_workspace_glossary  # noqa: E402
from core.models import ExtractOptions, InjectOptions  # noqa: E402
from core.validator import validate_workspace  # noqa: E402
from core.workspace import GameWorkspace  # noqa: E402
from pipeline.api_client import load_api_config  # noqa: E402
from pipeline.runner import run_mode_b  # noqa: E402


def _emit(payload: Dict[str, Any], as_json: bool, human_lines: List[str]) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in human_lines:
            print(line)


def cmd_detect(args: argparse.Namespace) -> int:
    game_dir = Path(args.game_dir).resolve()
    if not game_dir.exists():
        _emit(
            {"ok": False, "error": f"路径不存在：{game_dir}"},
            args.json,
            [f"[错误] 路径不存在：{game_dir}"],
        )
        return 1

    registry = create_default_registry()
    matches = registry.detect_all(game_dir)
    if not matches:
        _emit(
            {"ok": False, "game_dir": str(game_dir), "matches": []},
            args.json,
            [f"[未识别] 未在 {game_dir} 中匹配到已支持的引擎特征。"],
        )
        return 1

    payload = {
        "ok": True,
        "game_dir": str(game_dir),
        "best": matches[0][1].to_dict(),
        "matches": [m[1].to_dict() for m in matches],
    }
    lines = [f"[探测成功] {game_dir}"]
    for idx, (_, res) in enumerate(matches, start=1):
        lines.append(
            f"  {idx}. {res.adapter_name} ({res.engine_family}) — {res.engine_label} "
            f"[置信度 {res.confidence:.2f}, 编码 {res.encoding}]"
        )
    _emit(payload, args.json, lines)
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    game_dir = Path(args.game_dir).resolve()
    ws = GameWorkspace(args.workspace)
    registry = create_default_registry()

    if args.adapter:
        adapter = registry.get(args.adapter)
    else:
        best = registry.detect_best(game_dir)
        if best is None:
            _emit(
                {"ok": False, "error": f"未能自动识别引擎：{game_dir}"},
                args.json,
                [f"[错误] 未能自动识别引擎：{game_dir}（可用 --adapter 手动指定）"],
            )
            return 1
        adapter = best[0]

    opts = ExtractOptions(
        bsi_path=args.bsi,
        merge_h_scenes=args.merge_h,
        include_markers=not args.no_markers,
        clean_ruby=args.clean_ruby,
    )
    docs = adapter.extract(game_dir, ws, options=opts)
    manifest = ws.load_manifest()

    glossary_count = 0
    if manifest.stats.get("database_documents", 0) > 0:
        _, _, glossary_count = export_workspace_glossary(ws)

    payload = {
        "ok": True,
        "workspace": str(ws.root),
        "adapter": adapter.name,
        "state": manifest.state,
        "stats": manifest.stats,
        "glossary_terms": glossary_count,
        "documents": manifest.documents,
    }
    lines = [
        f"[提取完成] 适配器：{adapter.name} | 工作区：{ws.root}",
        f"  文档数：{len(docs)}（database: {manifest.stats.get('database_documents', 0)}, "
        f"scripts: {manifest.stats.get('script_documents', 0)}）",
        f"  总条目：{manifest.stats.get('total_units', 0)} 条",
        f"  待译目录：{ws.to_translate_dir}",
    ]
    if glossary_count > 0:
        lines.append(f"  术语索引：已自动导出 {glossary_count} 条至 {ws.extracted_dir / 'glossary.txt'}")
    _emit(payload, args.json, lines)
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    manifest = ws.load_manifest()
    report, _ = validate_workspace(ws, allow_empty=args.allow_empty)

    if report.ok:
        ws.save_manifest(manifest, new_state="validated")

    payload = {
        "ok": report.ok,
        "workspace": str(ws.root),
        "state": ws.load_manifest().state,
        "report": report.to_dict(),
    }
    lines = [
        f"[校验{'通过' if report.ok else '失败'}] 文件：{report.checked_files} | "
        f"条目：{report.checked_units} | 错误：{len(report.errors)} | 警告：{len(report.warnings)}"
    ]
    for issue in report.issues[:20]:
        loc = f"{issue.rel_path}" + (f" [#{issue.uid}]" if issue.uid else "")
        lines.append(f"  - [{issue.severity.upper()}:{issue.code}] {loc}: {issue.message}")
    if len(report.issues) > 20:
        lines.append(f"  ... 其余 {len(report.issues) - 20} 条问题已省略（使用 --json 查看完整列表）")
    _emit(payload, args.json, lines)
    return 0 if report.ok else 1


def cmd_inject(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    manifest = ws.load_manifest()
    registry = create_default_registry()
    adapter = registry.get(manifest.adapter_name)

    report, translated_docs = validate_workspace(ws, allow_empty=args.allow_empty)
    if not report.ok and not args.skip_validate:
        payload = {
            "ok": False,
            "error": "回封前校验未通过，已触发熔断拦截。",
            "report": report.to_dict(),
        }
        lines = [
            f"[熔断拦截] 回封前校验发现 {len(report.errors)} 处错误，已中止回封："
        ]
        for issue in report.errors[:15]:
            loc = f"{issue.rel_path}" + (f" [#{issue.uid}]" if issue.uid else "")
            lines.append(f"  - [{issue.code}] {loc}: {issue.message}")
        _emit(payload, args.json, lines)
        return 1

    opts = InjectOptions(
        skip_validate=args.skip_validate,
        output_filename=args.output_name,
    )
    out_files = adapter.inject(ws, translated_docs, options=opts)

    payload = {
        "ok": True,
        "workspace": str(ws.root),
        "adapter": adapter.name,
        "state": ws.load_manifest().state,
        "outputs": [str(p) for p in out_files],
    }
    lines = [
        f"[回封完成] 适配器：{adapter.name} | 产出 {len(out_files)} 个文件："
    ]
    for p in out_files:
        lines.append(f"  -> {p}")
    _emit(payload, args.json, lines)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    manifest = ws.load_manifest()
    payload = {"ok": True, "workspace": str(ws.root), "manifest": manifest.to_dict()}
    lines = [
        f"[工作区状态] {ws.root}",
        f"  项目名：{manifest.project_name}",
        f"  引擎族：{manifest.engine_family} | 适配器：{manifest.adapter_name} ({manifest.engine_label})",
        f"  当前阶段：{manifest.state} | 编码：{manifest.encoding}",
        f"  文档数：{manifest.stats.get('total_documents', len(manifest.documents))} | "
        f"总条目：{manifest.stats.get('total_units', 0)}",
    ]
    _emit(payload, args.json, lines)
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    registry = create_default_registry()
    tools = inspect_all_tools()
    adapters = [
        {"name": a.name, "family": a.family, "priority": a.priority}
        for a in registry.list_adapters()
    ]
    payload = {
        "ok": True,
        "adapters": adapters,
        "external_tools": [t.to_dict() for t in tools],
    }
    lines = [f"[已注册适配器] 共 {len(adapters)} 个："]
    for a in adapters:
        lines.append(f"  - {a['name']:<16} ({a['family']}, priority={a['priority']})")
    lines.append("[可选外置工具（bin/ 自包含）]：")
    for t in tools:
        mark = "已就绪" if t.installed else "未放置"
        loc = t.resolved_path if t.installed else t.expected_dir
        lines.append(f"  - {t.tool_id:<14} [{mark}] {loc}")
    _emit(payload, args.json, lines)
    return 0


def cmd_glossary(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    json_path, txt_path, count = export_workspace_glossary(ws)
    payload = {
        "ok": True,
        "count": count,
        "glossary_json": str(json_path),
        "glossary_txt": str(txt_path),
    }
    lines = [
        f"[术语导出完成] 共 {count} 条术语：",
        f"  -> {txt_path}",
        f"  -> {json_path}",
    ]
    _emit(payload, args.json, lines)
    return 0


def cmd_deploy(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    res = deploy_patch(ws, target_game_dir=args.target, dry_run=args.dry_run)
    payload = res.to_dict()
    tag = "预演(dry-run)" if args.dry_run else "部署完成"
    lines = [
        f"[{tag}] 备份 ID：{res.backup_id} -> 目标：{res.target_game_dir}",
        f"  部署文件：{len(res.deployed_files)} 个（已备份覆盖 {len(res.backed_up_files)} 个，新增 {len(res.added_files)} 个）",
    ]
    if not args.dry_run:
        lines.append(f"  备份目录：{res.backup_dir}")
    _emit(payload, args.json, lines)
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    if args.list:
        backups = list_backups(ws)
        payload = {"ok": True, "backups": backups}
        lines = [f"[部署备份列表] 共 {len(backups)} 条："]
        for b in backups:
            status = "已回滚" if b.get("rolled_back") else "生效中"
            lines.append(
                f"  - {b.get('backup_id')} [{status}] {b.get('created_at')} -> {b.get('target_game_dir')}"
            )
        _emit(payload, args.json, lines)
        return 0
    res = rollback_patch(ws, backup_id=args.backup_id)
    lines = [
        f"[回滚完成] 备份 ID：{res['backup_id']} -> {res['target_game_dir']}",
        f"  已恢复原文件：{len(res['restored_files'])} 个 | 已移除新增文件：{len(res['removed_files'])} 个",
    ]
    _emit(res, args.json, lines)
    return 0


def cmd_pipeline(args: argparse.Namespace) -> int:
    ws = GameWorkspace(args.workspace)
    cfg_path = Path(args.api_config).resolve() if args.api_config else None
    cfg = load_api_config(cfg_path)
    res = run_mode_b(
        ws,
        game_dir=args.game_dir,
        adapter_name=args.adapter,
        api_config=cfg,
        target_lang=args.target_lang,
        style_hint=args.style_hint or "",
        chunk_chars=args.chunk_chars,
        auto_inject=not args.no_inject,
        resume=not args.no_resume,
    )
    payload = res.to_dict()
    lines = [
        f"[模式 B {'完成' if res.ok else '熔断'}] {res.message}",
        f"  翻译文档：{res.translated_docs} | 跳过：{res.skipped_docs} | 异常块：{len(res.abnormal_chunks)} | 校验错误：{res.validation_errors}",
    ]
    for p in res.outputs:
        lines.append(f"  -> {p}")
    _emit(payload, args.json, lines)
    return 0 if res.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gameloc_cli",
        description="antigravity-gameloc —— 游戏本地化工程统一命令行工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_det = sub.add_parser("detect", help="自动探测游戏目录所属引擎与适配器")
    p_det.add_argument("game_dir", help="游戏根目录或解包文件目录")
    p_det.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_det.set_defaults(func=cmd_detect)

    p_ext = sub.add_parser("extract", help="提取游戏文本到标准工作区（带 [#0001] 锚点 + map.json）")
    p_ext.add_argument("game_dir", help="游戏根目录或解包文件目录")
    p_ext.add_argument("-w", "--workspace", required=True, help="目标本地化工作区目录")
    p_ext.add_argument("--adapter", default=None, help="手动指定适配器名称（默认自动探测）")
    p_ext.add_argument("--bsi", default=None, help="[bgi_bsi] 手动指定 ._bsi 文件路径")
    p_ext.add_argument("--merge-h", action="store_true", help="[bgi_bsi] 将 H 子脚本按跳转点内联回主线视图")
    p_ext.add_argument("--clean-ruby", action="store_true", help="[bgi_bsi] 提取时清理 <r...> 注音标签")
    p_ext.add_argument("--no-markers", action="store_true", help="不输出场景/选项/ED 提示标记")
    p_ext.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_ext.set_defaults(func=cmd_extract)

    p_val = sub.add_parser("validate", help="校验 04_translated/ 译文完整性与控制符")
    p_val.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_val.add_argument("--allow-empty", action="store_true", help="允许非空原文对应空译文")
    p_val.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_val.set_defaults(func=cmd_validate)

    p_inj = sub.add_parser("inject", help="将已校验的译文回封注入为游戏补丁")
    p_inj.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_inj.add_argument("--output-name", default=None, help="自定义输出补丁文件名")
    p_inj.add_argument("--allow-empty", action="store_true", help="允许非空原文对应空译文")
    p_inj.add_argument("--skip-validate", action="store_true", help="跳过校验熔断（不推荐）")
    p_inj.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_inj.set_defaults(func=cmd_inject)

    p_st = sub.add_parser("status", help="查看工作区当前阶段与统计信息")
    p_st.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_st.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_st.set_defaults(func=cmd_status)

    p_tools = sub.add_parser("tools", help="查看所有已注册适配器及 bin/ 外置工具就绪状态")
    p_tools.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_tools.set_defaults(func=cmd_tools)

    p_gl = sub.add_parser("glossary", help="从工作区 database 文档自动导出术语表")
    p_gl.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_gl.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_gl.set_defaults(func=cmd_glossary)

    p_dep = sub.add_parser("deploy", help="将 05_patch_output/ 部署到游戏目录并自动备份到 06_game_backup/")
    p_dep.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_dep.add_argument("--target", default=None, help="目标游戏目录（默认使用 manifest 中的 game_dir）")
    p_dep.add_argument("--dry-run", action="store_true", help="仅预演将覆盖与新增的文件，不实际写入")
    p_dep.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_dep.set_defaults(func=cmd_deploy)

    p_rb = sub.add_parser("rollback", help="从 06_game_backup/ 一键回滚最近或指定部署")
    p_rb.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_rb.add_argument("--backup-id", default=None, help="指定要回滚的备份 ID（默认最近一次）")
    p_rb.add_argument("--list", action="store_true", help="列出全部可用备份")
    p_rb.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_rb.set_defaults(func=cmd_rollback)

    p_pipe = sub.add_parser("pipeline", help="运行模式 B 全自动流水线（提取 -> 批翻 -> 校验熔断 -> 回封）")
    p_pipe.add_argument("-w", "--workspace", required=True, help="本地化工作区目录")
    p_pipe.add_argument("--game-dir", default=None, help="游戏目录（若工作区尚未提取则必填）")
    p_pipe.add_argument("--adapter", default=None, help="手动指定适配器")
    p_pipe.add_argument("--api-config", default=None, help="自定义 API 配置文件路径")
    p_pipe.add_argument("--target-lang", default="简体中文", help="目标语言（默认简体中文）")
    p_pipe.add_argument("--style-hint", default="", help="附加翻译风格说明")
    p_pipe.add_argument("--chunk-chars", type=int, default=2600, help="单块最大字符数")
    p_pipe.add_argument("--no-inject", action="store_true", help="翻译校验后暂不自动回封")
    p_pipe.add_argument("--no-resume", action="store_true", help="不跳过已校验通过的译文文档")
    p_pipe.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    p_pipe.set_defaults(func=cmd_pipeline)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
