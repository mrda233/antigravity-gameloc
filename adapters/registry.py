"""Adapter registry with priority-based automatic engine detection."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.models import DetectionResult
from .base import GameAdapter


class AdapterRegistry:
    """Registers ADV and RPG adapters and resolves them by detection or name."""

    def __init__(self) -> None:
        self._adapters: Dict[str, GameAdapter] = {}

    def register(self, adapter: GameAdapter) -> None:
        if not adapter.name:
            raise ValueError(f"适配器缺少 name：{adapter!r}")
        self._adapters[adapter.name] = adapter

    def get(self, name: str) -> GameAdapter:
        if name not in self._adapters:
            avail = ", ".join(sorted(self._adapters.keys()))
            raise KeyError(f"未注册的适配器 '{name}'（可用：{avail}）")
        return self._adapters[name]

    def list_adapters(self) -> List[GameAdapter]:
        return sorted(self._adapters.values(), key=lambda a: (a.priority, a.name))

    def detect_all(self, game_dir: Path) -> List[Tuple[GameAdapter, DetectionResult]]:
        """Run all registered adapters in priority order and return all matches."""
        matches: List[Tuple[GameAdapter, DetectionResult]] = []
        for adapter in self.list_adapters():
            res = adapter.detect(game_dir)
            if res is not None:
                matches.append((adapter, res))
        matches.sort(key=lambda item: (-item[1].confidence, item[0].priority))
        return matches

    def detect_best(self, game_dir: Path) -> Optional[Tuple[GameAdapter, DetectionResult]]:
        matches = self.detect_all(game_dir)
        return matches[0] if matches else None


def create_default_registry() -> AdapterRegistry:
    """Create registry pre-populated with Phase 1 active adapters and Phase 2 slots."""
    from .adv.artemis_pfs import ArtemisPfsAdapter
    from .adv.bgi_bsi import BgiBsiAdapter
    from .adv.bgi_native import BgiNativeAdapter
    from .adv.eushully_sys4 import EushullySys4Adapter
    from .adv.kirikiri_xp3 import KirikiriXp3Adapter
    from .adv.lucifen_lpk import LucifenLpkAdapter
    from .adv.miris_daf import MirisDafAdapter
    from .adv.msgtool import MsgToolAdapter
    from .adv.pjadv import PjadvAdapter
    from .adv.teatime_lovedeath import TeatimeLoveDeathAdapter
    from .adv.tyrano_asar import TyranoAsarAdapter
    from .adv.vntextpatch import VNTextPatchAdapter
    from .rpg.avarice_dungeon import AvariceDungeonAdapter
    from .rpg.rpgmaker_mv_mz import RpgMakerMvMzAdapter
    from .rpg.rpgmaker_rgss import RpgMakerRgss3Adapter
    from .rpg.unity_assets import UnityAssetsAdapter
    from .rpg.unity_text import UnityXUnityAdapter

    reg = AdapterRegistry()
    reg.register(BgiBsiAdapter())
    reg.register(BgiNativeAdapter())
    reg.register(RpgMakerRgss3Adapter())
    reg.register(MirisDafAdapter())
    reg.register(EushullySys4Adapter())
    reg.register(LucifenLpkAdapter())
    reg.register(ArtemisPfsAdapter())
    reg.register(TeatimeLoveDeathAdapter())
    reg.register(PjadvAdapter())
    reg.register(KirikiriXp3Adapter())
    reg.register(TyranoAsarAdapter())
    reg.register(AvariceDungeonAdapter())
    reg.register(RpgMakerMvMzAdapter())
    reg.register(UnityAssetsAdapter())
    reg.register(UnityXUnityAdapter())
    reg.register(MsgToolAdapter())
    reg.register(VNTextPatchAdapter())
    return reg
