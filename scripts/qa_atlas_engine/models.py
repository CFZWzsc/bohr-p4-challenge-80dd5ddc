"""Domain schemas, enums, and constants for Source-Linked Library QA Atlas."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any

MAX_RESULT_UTF8_BYTES = 19500
MAX_STDOUT_BYTES = 2000

FORBIDDEN_URI_PATTERN = re.compile(r"(?:zotero://[^\s\"']+|file:///(?:Users|home)/[^\s\"']+)", re.IGNORECASE)
DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
ORCID_PATTERN = re.compile(r"\b(\d{4}-\d{4}-\d{4}-\d{3}[0-9X])\b")
TRUSTY_URI_PATTERN = re.compile(r"\b(RA[A-Za-z0-9_-]{43})\b")

DIAGNOSTIC_PROSE_MARKERS: tuple[str, ...] = (
    "corrupt_file",
    "empty_zero_byte",
    "scanned_no_text_layer",
    "encrypted_locked",
    "quarantine_recovery",
    "unverified_missing",
    "missing %pdf header",
    "manual ocr required",
    "no_evidence_in_corpus",
    "source_mutation",
)

QUARANTINE_RECOVERY_PLAYBOOK: dict[str, str] = {
    "corrupt_file": "Retain raw bytes in quarantine_recovery; request re-export or uncorrupted archive copy from originating author before citing.",
    "empty_zero_byte": "Retain zero-byte placeholder in quarantine_recovery; verify transfer logs and obtain complete source file from custodian.",
    "encrypted_locked": "Retain encrypted bytes in quarantine_recovery; request authorized plaintext copy or decryption credential from data owner.",
    "scanned_no_text_layer": "Retain image-only PDF in quarantine_recovery; run offline verified OCR pipeline and human-audit output before indexing claims.",
    "binary_unsupported": "Retain original binary in quarantine_recovery; convert via sanctioned offline export tool into UTF-8 text before indexing.",
    "parse_error": "Retain original file in quarantine_recovery; repair malformed syntax on a working copy while keeping /input untouched.",
}


class DocHealth(str, Enum):
    HEALTHY = "healthy"
    CORRUPT = "corrupt_file"
    EMPTY = "empty_zero_byte"
    ENCRYPTED = "encrypted_locked"
    SCANNED_NO_TEXT = "scanned_no_text_layer"
    BINARY_UNSUPPORTED = "binary_unsupported"
    PARSE_ERROR = "parse_error"

    @property
    def is_readable(self) -> bool:
        return self is DocHealth.HEALTHY


class VersionRole(str, Enum):
    AUTHORITATIVE = "authoritative"
    SUPERSEDED = "superseded"
    ALIAS_DUPLICATE = "alias_duplicate"
    STANDALONE = "standalone"
    QUARANTINED = "quarantined"
    CYCLE_CONFLICT = "cycle_conflict"


class EpistemicState(str, Enum):
    REPORTED = "reported"
    NOT_REPORTED = "not_reported"
    NOT_APPLICABLE = "not_applicable"


class BucketName(str, Enum):
    AUTHORITATIVE = "authoritative_active"
    SUPERSEDED = "superseded_archive"
    REFERENCE_DATA = "reference_and_metadata"
    QUARANTINE = "quarantine_recovery"


@dataclass(frozen=True, slots=True)
class ProvenanceField:
    value: str | None
    source: str
    confidence: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "source": self.source,
            "confidence": self.confidence,
        }

    @classmethod
    def missing(cls) -> ProvenanceField:
        return cls(value=None, source="unverified_missing", confidence="none")


@dataclass(frozen=True, slots=True)
class IdentifierCheck:
    kind: str
    raw: str
    valid: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "raw": self.raw,
            "valid": self.valid,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class TextSpan:
    locator: str
    section: str
    line_no: int | None
    page_no: int | None
    text: str


@dataclass(frozen=True, slots=True)
class DocMetadata:
    title: ProvenanceField
    authors: ProvenanceField
    year: ProvenanceField
    doi: ProvenanceField
    version_label: ProvenanceField
    access_level: ProvenanceField
    supersedes_targets: tuple[str, ...] = ()
    identifiers: tuple[IdentifierCheck, ...] = ()

    def summary_source(self) -> tuple[str, str]:
        populated = [
            f for f in (self.title, self.authors, self.year, self.doi) if f.value
        ]
        if not populated:
            return ("unverified_missing", "none")
        rank = {"high": 3, "medium": 2, "low": 1, "none": 0}
        best = max(populated, key=lambda item: rank.get(item.confidence, 0))
        sources = sorted({item.source for item in populated})
        return ("+".join(sources), best.confidence)

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title.as_dict(),
            "authors": self.authors.as_dict(),
            "year": self.year.as_dict(),
            "doi": self.doi.as_dict(),
            "version_label": self.version_label.as_dict(),
            "access_level": self.access_level.as_dict(),
            "supersedes_targets": list(self.supersedes_targets),
            "identifiers": [chk.as_dict() for chk in self.identifiers],
        }


@dataclass(frozen=True, slots=True)
class CorpusDocument:
    doc_id: str
    rel_path: str
    file_type: str
    size_bytes: int
    sha256: str
    posix_mode: str
    health: DocHealth
    health_detail: str
    metadata: DocMetadata
    spans: tuple[TextSpan, ...]
    full_text: str
    is_sidecar: bool = False
    sidecar_parent: str | None = None

    @property
    def sha256_prefix(self) -> str:
        return self.sha256[:12]


@dataclass(frozen=True, slots=True)
class LineageEdge:
    predecessor: str
    successor: str
    relation: str
    provenance: str
    note: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "predecessor": self.predecessor,
            "successor": self.successor,
            "relation": self.relation,
            "provenance": self.provenance,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class MetricDelta:
    metric_unit: str
    context_hint: str
    superseded_doc: str
    superseded_value: str
    authoritative_doc: str
    authoritative_value: str
    superseded_quote: str
    authoritative_quote: str

    def as_dict(self) -> dict[str, str]:
        return {
            "metric_unit": self.metric_unit,
            "context_hint": self.context_hint,
            "superseded_doc": self.superseded_doc,
            "superseded_value": self.superseded_value,
            "authoritative_doc": self.authoritative_doc,
            "authoritative_value": self.authoritative_value,
            "superseded_quote": self.superseded_quote,
            "authoritative_quote": self.authoritative_quote,
        }


@dataclass(frozen=True, slots=True)
class DuplicateCluster:
    cluster_id: str
    sha256: str
    canonical_rel: str
    members: tuple[str, ...]
    relation_kind: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "sha256_prefix": self.sha256[:12],
            "canonical_rel": self.canonical_rel,
            "members": list(self.members),
            "relation_kind": self.relation_kind,
        }


@dataclass(frozen=True, slots=True)
class LineageReport:
    dag_acyclic: bool
    dfs_cycles: tuple[tuple[str, ...], ...]
    kahn_order: tuple[str, ...]
    kahn_blocked: tuple[str, ...]
    edges: tuple[LineageEdge, ...]
    roles_by_path: dict[str, VersionRole]
    authoritative_targets: dict[str, str]
    duplicate_clusters: tuple[DuplicateCluster, ...]
    alias_map: dict[str, str]
    metric_deltas: tuple[MetricDelta, ...]


@dataclass(frozen=True, slots=True)
class QuoteEntry:
    quote_id: str
    doc_id: str
    rel_path: str
    version_id: str
    version_role: str
    sha256_prefix: str
    locator: str
    section: str
    text: str
    norm_key: str

    def as_citation(self) -> dict[str, str]:
        return {
            "source_id": self.doc_id,
            "file_path": self.rel_path,
            "version_id": self.version_id,
            "version_role": self.version_role,
            "sha256_prefix": self.sha256_prefix,
            "locator": self.locator,
            "verbatim_quote": self.text,
        }


@dataclass(frozen=True, slots=True)
class QuerySpec:
    query_id: str
    question: str
    answerable_hint: bool | None = None


@dataclass(frozen=True, slots=True)
class ScoredHit:
    entry: QuoteEntry
    score: float


@dataclass(frozen=True, slots=True)
class QueryAssessment:
    query_id: str
    question: str
    epistemic_state: EpistemicState
    epistemic_status: str
    authoritative_hits: tuple[ScoredHit, ...]
    superseded_disclosures: tuple[ScoredHit, ...]
    relevant_deltas: tuple[MetricDelta, ...]
    missing_reason: str
    draft_answer: str


@dataclass(slots=True)
class HarvestBundle:
    case_id: str
    input_root: str
    case_payload: dict[str, Any]
    task_markdown: str
    output_contract: dict[str, Any]
    documents: list[CorpusDocument]
    lineage: LineageReport
    quotes: list[QuoteEntry]
    assessments: list[QueryAssessment]
    preserved_copies: dict[str, dict[str, Any]]
    input_snapshot: dict[str, dict[str, Any]]
    corpus_dois: set[str] = field(default_factory=set)
