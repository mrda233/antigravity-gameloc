"""Locator for self-contained external CLI binaries bundled under <plugin_root>/bin/."""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
BIN_ROOT = PLUGIN_ROOT / "bin"


@dataclass
class ToolSpec:
    tool_id: str
    family: str  # "adv" | "rpg"
    candidates: List[str]  # Filenames checked under bin/<family>/ and PATH
    purpose: str
    url: str


TOOL_SPECS: Dict[str, ToolSpec] = {
    "msg-tool": ToolSpec(
        tool_id="msg-tool",
        family="adv",
        candidates=["msg-tool.exe", "msg-tool"],
        purpose="Kirikiri / Artemis / CatSystem2 / Escude / Softpal 剧本提取与回封",
        url="https://github.com/lifegpc/msg-tool/releases",
    ),
    "VNTextPatch": ToolSpec(
        tool_id="VNTextPatch",
        family="adv",
        candidates=["VNTextPatch.exe", "VNTextPatch"],
        purpose="RealLive / Siglus / AdvHD 等经典 Galgame 引擎兜底提取与回封",
        url="https://github.com/arcusmaximus/VNTranslationTools/releases",
    ),
    "GARbro": ToolSpec(
        tool_id="GARbro",
        family="adv",
        candidates=["GARbro/GARbro.Console.exe", "GARbro.Console.exe", "ConsoleBrowser.exe"],
        purpose="通用 Galgame 封包解包辅助",
        url="https://github.com/crskycode/GARbro/releases",
    ),
    "KrkrExtract": ToolSpec(
        tool_id="KrkrExtract",
        family="adv",
        candidates=[
            "KrkrExtract/KrkrExtract.exe",
            "KrkrExtract/KrkrExtract.Lite.exe",
            "KrkrExtract.exe",
            "KrkrExtract.Lite.exe",
        ],
        purpose="加密 Kirikiri2 / KrKrZ 游戏前置动态解包（拖入 data.xp3 解包至 KrkrExtract_Output）",
        url="https://github.com/xmoezzz/KrkrExtract/releases",
    ),
    "WolfTL": ToolSpec(
        tool_id="WolfTL",
        family="rpg",
        candidates=["WolfTL.exe", "WolfTL"],
        purpose="Wolf RPG Editor 剧本与数据库提取回封",
        url="https://github.com/Sinflower/WolfTL/releases",
    ),
}


@dataclass
class ToolStatus:
    tool_id: str
    family: str
    installed: bool
    resolved_path: Optional[str]
    expected_dir: str
    purpose: str
    url: str

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def locate_tool(tool_id: str) -> Optional[Path]:
    """Locate a bundled tool under bin/<family>/ first, then fall back to system PATH."""
    spec = TOOL_SPECS.get(tool_id)
    if spec is None:
        return None
    local_dir = BIN_ROOT / spec.family
    for name in spec.candidates:
        cand = local_dir / name
        if cand.is_file():
            return cand.resolve()
    for name in spec.candidates:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return None


def inspect_all_tools() -> List[ToolStatus]:
    """Return installation status of all known optional external CLI binaries."""
    results: List[ToolStatus] = []
    for tool_id, spec in TOOL_SPECS.items():
        found = locate_tool(tool_id)
        results.append(
            ToolStatus(
                tool_id=tool_id,
                family=spec.family,
                installed=found is not None,
                resolved_path=str(found) if found else None,
                expected_dir=str(BIN_ROOT / spec.family),
                purpose=spec.purpose,
                url=spec.url,
            )
        )
    return results
