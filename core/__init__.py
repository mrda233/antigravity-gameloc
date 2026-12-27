"""Core engine-agnostic modules for antigravity-gameloc."""

from .models import (
    DetectionResult,
    DocumentIR,
    ExtractOptions,
    InjectOptions,
    ProjectManifest,
    TextUnit,
    ValidationIssue,
    ValidationReport,
)

__all__ = [
    "DetectionResult",
    "DocumentIR",
    "ExtractOptions",
    "InjectOptions",
    "ProjectManifest",
    "TextUnit",
    "ValidationIssue",
    "ValidationReport",
]
