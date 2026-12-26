"""Abstract base class for all ADV and RPG engine adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, List, Optional

from core.models import (
    DetectionResult,
    DocumentIR,
    EngineFamily,
    ExtractOptions,
    InjectOptions,
)
from core.workspace import GameWorkspace


class GameAdapter(ABC):
    """Unified interface for game engine extraction and injection backends."""

    name: str = ""
    family: EngineFamily = "adv"
    priority: int = 100  # Lower value = higher detection priority

    @abstractmethod
    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        """Inspect game_dir and return a DetectionResult if this adapter applies."""

    def unpack(self, game_dir: Path, workspace: GameWorkspace) -> List[Path]:
        """Optional archive unpacking stage (default no-op for already unpacked inputs)."""
        return []

    @abstractmethod
    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        """Extract translatable documents into workspace and write maps + anchored .txt."""

    @abstractmethod
    def inject(
        self,
        workspace: GameWorkspace,
        translated_docs: Dict[str, Dict[str, str]],
        options: Optional[InjectOptions] = None,
    ) -> List[Path]:
        """Inject validated translations back into native engine files in 05_patch_output/."""

    def pack(self, workspace: GameWorkspace) -> List[Path]:
        """Optional repacking stage (default returns existing files in 05_patch_output/)."""
        return sorted(workspace.patch_output_dir.glob("*"))
