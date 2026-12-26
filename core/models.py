"""Unified engine-agnostic data models for antigravity-gameloc."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Literal, Optional

EngineFamily = Literal["adv", "rpg"]
DocKind = Literal["script", "database"]
WorkspaceState = Literal[
    "initialized",
    "unpacked",
    "extracted",
    "validated",
    "injected",
]
IssueSeverity = Literal["error", "warning"]


@dataclass
class TextUnit:
    """Single translatable unit tracked across extraction, editing, and injection."""

    uid: str
    source: str
    speaker: Optional[str] = None
    field_name: Optional[str] = None
    context: Optional[str] = None
    tokens: List[str] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TextUnit":
        return cls(
            uid=str(data["uid"]),
            source=str(data["source"]),
            speaker=data.get("speaker"),
            field_name=data.get("field_name"),
            context=data.get("context"),
            tokens=list(data.get("tokens", [])),
            meta=dict(data.get("meta", {})),
        )


@dataclass
class MarkerEntry:
    """Non-translatable structural marker (scene jump, ED, choice header) emitted before a unit."""

    before_uid: Optional[str]  # None means trailing marker at end of document
    text: str

    def to_dict(self) -> Dict[str, Any]:
        return {"before_uid": self.before_uid, "text": self.text}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MarkerEntry":
        return cls(
            before_uid=data.get("before_uid"),
            text=str(data["text"]),
        )


@dataclass
class DocumentIR:
    """Engine-agnostic document representation (either a linear script or a database table)."""

    doc_id: str
    doc_kind: DocKind
    rel_txt_path: str  # Relative to 03_to_translate/ and 04_translated/
    source_file: str = ""
    token_profile: str = "adv"
    encoding: str = "utf-8"
    units: List[TextUnit] = field(default_factory=list)
    markers: List[MarkerEntry] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_map_dict(self) -> Dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "doc_kind": self.doc_kind,
            "rel_txt_path": self.rel_txt_path,
            "source_file": self.source_file,
            "token_profile": self.token_profile,
            "encoding": self.encoding,
            "meta": self.meta,
            "markers": [m.to_dict() for m in self.markers],
            "units": [u.to_dict() for u in self.units],
        }

    @classmethod
    def from_map_dict(cls, data: Dict[str, Any]) -> "DocumentIR":
        return cls(
            doc_id=str(data["doc_id"]),
            doc_kind=data["doc_kind"],
            rel_txt_path=str(data["rel_txt_path"]),
            source_file=str(data.get("source_file", "")),
            token_profile=str(data.get("token_profile", "adv")),
            encoding=str(data.get("encoding", "utf-8")),
            units=[TextUnit.from_dict(u) for u in data.get("units", [])],
            markers=[MarkerEntry.from_dict(m) for m in data.get("markers", [])],
            meta=dict(data.get("meta", {})),
        )


@dataclass
class DetectionResult:
    """Adapter detection match result."""

    adapter_name: str
    engine_family: EngineFamily
    engine_label: str
    confidence: float  # 0.0 - 1.0
    encoding: str = "utf-8"
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ProjectManifest:
    """Persistent state machine metadata stored in <workspace>/manifest.json."""

    schema_version: str = "1.0"
    project_name: str = ""
    game_dir: str = ""
    engine_family: EngineFamily = "adv"
    adapter_name: str = ""
    engine_label: str = ""
    encoding: str = "utf-8"
    state: WorkspaceState = "initialized"
    created_at: str = ""
    updated_at: str = ""
    documents: List[Dict[str, Any]] = field(default_factory=list)
    adapter_meta: Dict[str, Any] = field(default_factory=dict)
    stats: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectManifest":
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            project_name=str(data.get("project_name", "")),
            game_dir=str(data.get("game_dir", "")),
            engine_family=data.get("engine_family", "adv"),
            adapter_name=str(data.get("adapter_name", "")),
            engine_label=str(data.get("engine_label", "")),
            encoding=str(data.get("encoding", "utf-8")),
            state=data.get("state", "initialized"),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            documents=list(data.get("documents", [])),
            adapter_meta=dict(data.get("adapter_meta", {})),
            stats=dict(data.get("stats", {})),
        )


@dataclass
class ExtractOptions:
    """Options passed to adapter.extract()."""

    bsi_path: Optional[str] = None
    merge_h_scenes: bool = False
    include_markers: bool = True
    clean_ruby: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class InjectOptions:
    """Options passed to adapter.inject()."""

    skip_validate: bool = False
    output_filename: Optional[str] = None
    progress_cb: Optional[Any] = None
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationIssue:
    """Single validation error or warning."""

    severity: IssueSeverity
    code: str
    doc_id: str
    rel_path: str
    uid: Optional[str]
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    """Aggregated pre-injection validation report."""

    ok: bool
    checked_files: int = 0
    checked_units: int = 0
    issues: List[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_files": self.checked_files,
            "checked_units": self.checked_units,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "issues": [i.to_dict() for i in self.issues],
        }
