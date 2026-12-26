"""Engine adapter package for antigravity-gameloc."""

from .base import GameAdapter
from .registry import AdapterRegistry, create_default_registry

__all__ = ["GameAdapter", "AdapterRegistry", "create_default_registry"]
