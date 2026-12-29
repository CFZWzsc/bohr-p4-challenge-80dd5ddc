"""Read-only multi-format corpus harvester, identifier auditor, and lossless copier."""
from __future__ import annotations

import csv
import hashlib
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Iterator
import xml.etree.ElementTree as ET
import zipfile

from .models import (
    BucketName,
    CorpusDocument,
    DOI_PATTERN,
    DocHealth,
    DocMetadata,
    IdentifierCheck,
    ORCID_PATTERN,
    ProvenanceField,
    TRUSTY_URI_PATTERN,
    TextSpan,
    VersionRole,
)

HEADER_KV_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _-]{1,30})\s*:\s*(.+?)\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
BIB_ENTRY_RE = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,(.*?)\n\}", re.DOTALL)
BIB_FIELD_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:\{((?:[^{}]|\{[^{}]*\})*)\}|\"([^\"]*)\"|(\d+))")
VERSION_STEM_RE = re.compile(r"(?:^|[_\-.])(v\d+(?:\.\d+)?|rev\d+|r\d+)(?:$|[_\-.])", re.IGNORECASE)
YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
PDF_TEXT_OP_RE = re.compile(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*Tj")


class _PlainHtmlCollector(HTMLParser):
    """Minimal stdlib HTML-to-span extractor preserving block boundaries."""

    _BREAK_TAGS = frozenset({"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article"})
    _SKIP_TAGS = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._active_heading = "document"
        self._in_heading = False
        self._buf: list[str] = []
        self.blocks: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if low in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._flush()
            self._in_heading = True
        elif low in self._BREAK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if low in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            heading_txt = "".join(self._buf).strip()
            if heading_txt:
                self._active_heading = heading_txt
            self._flush()
            self._in_heading = False
        elif low in self._BREAK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._buf.append(data)

    def _flush(self) -> None:
        chunk = " ".join("".join(self._buf).split())
        self._buf.clear()
        if chunk:
            self.blocks.append((self._active_heading, chunk))

    def finalize(self) -> list[tuple[str, str]]:
        self._flush()
        return self.blocks


class IdentifierAuditor:
    """Validates persistent scholarly identifiers (ORCID ISO 7064 mod 11-2, DOI, Trusty URI)."""

    @staticmethod
    def verify_orcid(raw_orcid: str) -> IdentifierCheck:
        digits = raw_orcid.replace("-", "").strip().upper()
        if len(digits) != 16 or not digits[:15].isdigit():
            return IdentifierCheck("orcid", raw_orcid, False, "malformed_16_char_structure")
        acc = 0
        for ch in digits[:15]:
            acc = (acc + int(ch)) * 2
        remainder = acc % 11
        expected_val = (12 - remainder) % 11
        expected_char = "X" if expected_val == 10 else str(expected_val)
        ok = digits[15] == expected_char
        detail = "iso7064_mod11_2_valid" if ok else f"checksum_mismatch_expected_{expected_char}"
        return IdentifierCheck("orcid", raw_orcid, ok, detail)

    @staticmethod
    def verify_doi(raw_doi: str) -> IdentifierCheck:
        cleaned = raw_doi.strip().rstrip(".,;)")
        if not DOI_PATTERN.fullmatch(cleaned):
            return IdentifierCheck("doi", cleaned, False, "invalid_doi_syntax")
        if cleaned.lower().startswith(("10.0000/", "10.9999/", "10.1234/example")):
            return IdentifierCheck("doi", cleaned, False, "placeholder_prefix_detected")
        return IdentifierCheck("doi", cleaned, True, "valid_doi_syntax")

    @staticmethod
    def verify_trusty_uri(artifact: str) -> IdentifierCheck:
        ok = bool(TRUSTY_URI_PATTERN.fullmatch(artifact.strip()))
        return IdentifierCheck("trusty_uri", artifact.strip(), ok, "valid_ra_43_base64url" if ok else "invalid_trusty_code")

    @classmethod
    def audit_text(cls, text: str) -> tuple[IdentifierCheck, ...]:
        seen: set[tuple[str, str]] = set()
        checks: list[IdentifierCheck] = []
        for match in DOI_PATTERN.finditer(text):
            val = match.group(1).rstrip(".,;)")
            key = ("doi", val.lower())
            if key not in seen:
                seen.add(key)
                checks.append(cls.verify_doi(val))
        for match in ORCID_PATTERN.finditer(text):
            val = match.group(1)
            key = ("orcid", val)
            if key not in seen:
                seen.add(key)
                checks.append(cls.verify_orcid(val))
        for match in TRUSTY_URI_PATTERN.finditer(text):
            val = match.group(1)
            key = ("trusty_uri", val)
            if key not in seen:
                seen.add(key)
                checks.append(cls.verify_trusty_uri(val))
        return tuple(checks)


def compute_sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def compute_sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def format_posix_mode(path: Path) -> str:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        return f"0o{mode:03o}"
    except OSError:
        return "0o000"


def snapshot_input_tree(input_root: Path) -> dict[str, dict[str, Any]]:
    """Capture immutable SHA-256 manifest of every file under /input before any work begins."""
    records: dict[str, dict[str, Any]] = {}
    if not input_root.is_dir():
        return records
    for candidate in sorted(input_root.rglob("*")):
        if not candidate.is_file() or candidate.is_symlink():
            continue
        rel = candidate.relative_to(input_root).as_posix()
        records[rel] = {
            "sha256": compute_sha256_file(candidate),
            "size_bytes": candidate.stat().st_size,
            "posix_mode": format_posix_mode(candidate),
        }
    return records


def verify_input_immutability(input_root: Path, baseline: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare current /input tree against baseline SHA-256 snapshot."""
    current = snapshot_input_tree(input_root)
    mutated: list[str] = []
    added = sorted(set(current) - set(baseline))
    deleted = sorted(set(baseline) - set(current))
    for rel in sorted(set(current) & set(baseline)):
        if current[rel]["sha256"] != baseline[rel]["sha256"]:
            mutated.append(rel)
    unchanged = not mutated and not added and not deleted
    return {
        "source_mutation": "none" if unchanged else "detected",
        "baseline_file_count": len(baseline),
        "current_file_count": len(current),
        "mutated_files": mutated,
        "added_files": added,
        "deleted_files": deleted,
    }


def _decode_utf8_safe(raw: bytes) -> tuple[str | None, str]:
    if b"\x00" in raw:
        return None, "binary_null_bytes_detected"
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return None, "undecodable_bytes"


def _infer_version_from_name(rel_path: str) -> ProvenanceField:
    stem = Path(rel_path).stem
    match = VERSION_STEM_RE.search(stem)
    if match:
        return ProvenanceField(match.group(1).lower(), "filename_cue", "medium")
    low = stem.lower()
    for token in ("preprint", "prelim", "draft", "published", "final"):
        if token in low:
            return ProvenanceField(token, "filename_cue", "low")
    return ProvenanceField.missing()


def _parse_kv_and_frontmatter(lines: list[str]) -> tuple[dict[str, tuple[str, str]], list[str], str | None]:
    """Extract YAML frontmatter, leading Key: Value headers, and first H1 title."""
    kv: dict[str, tuple[str, str]] = {}
    supersedes: list[str] = []
    first_h1: str | None = None
    idx = 0
    total = len(lines)

    if total >= 3 and lines[0].strip() == "---":
        end_fm = next((i for i in range(1, min(total, 80)) if lines[i].strip() == "---"), None)
        if end_fm is not None:
            for fm_line in lines[1:end_fm]:
                m = HEADER_KV_RE.match(fm_line.strip())
                if m:
                    k = m.group(1).strip().lower().replace(" ", "_")
                    v = m.group(2).strip().strip("'\"")
                    kv[k] = (v, "frontmatter")
                    if k in {"supersedes", "replaces"} and v:
                        supersedes.extend(part.strip() for part in re.split(r"[,;]", v) if part.strip())
            idx = end_fm + 1

    header_window = min(total, idx + 25)
    for line_i in range(idx, header_window):
        stripped = lines[line_i].strip()
        if not stripped:
            continue
        hm = HEADING_RE.match(stripped)
        if hm:
            if len(hm.group(1)) == 1 and first_h1 is None:
                first_h1 = hm.group(2).strip()
            continue
        kvm = HEADER_KV_RE.match(stripped)
        if kvm:
            k = kvm.group(1).strip().lower().replace(" ", "_")
            v = kvm.group(2).strip()
            kv.setdefault(k, (v, "header_kv"))
            if k in {"supersedes", "replaces"} and v:
                supersedes.extend(part.strip() for part in re.split(r"[,;]", v) if part.strip())
        elif line_i > idx + 3:
            break

    return kv, supersedes, first_h1


def _build_metadata_from_kv(
    kv: dict[str, tuple[str, str]],
    first_h1: str | None,
    supersedes: list[str],
    rel_path: str,
    full_text: str,
) -> DocMetadata:
    def _pick(keys: tuple[str, ...], fallback: ProvenanceField | None = None) -> ProvenanceField:
        for k in keys:
            if k in kv and kv[k][0]:
                src = kv[k][1]
                conf = "high" if src in {"frontmatter", "header_kv", "bibtex", "docx_core_xml", "sidecar_meta", "json_field"} else "medium"
                return ProvenanceField(kv[k][0], src, conf)
        return fallback if fallback is not None else ProvenanceField.missing()

    title_fb = ProvenanceField(first_h1, "markdown_h1", "high") if first_h1 else ProvenanceField.missing()
    title_pf = _pick(("title", "document_title", "paper_title"), fallback=title_fb)
    authors_pf = _pick(("authors", "author", "creator", "creators"))
    year_pf = _pick(("year", "publication_year", "date"))
    if year_pf.value:
        ym = YEAR_RE.search(year_pf.value)
        if ym:
            year_pf = ProvenanceField(ym.group(1), year_pf.source, year_pf.confidence)
    doi_pf = _pick(("doi", "digital_object_identifier"))
    if not doi_pf.value:
        dm = DOI_PATTERN.search(full_text)
        if dm:
            doi_pf = ProvenanceField(dm.group(1).rstrip(".,;)"), "body_regex", "medium")
    ver_pf = _pick(("version", "version_id", "revision"), fallback=_infer_version_from_name(rel_path))
    acc_pf = _pick(("access", "access_level", "permission", "permissions", "classification"), fallback=ProvenanceField("unspecified_local", "default_unchecked", "low"))

    identifiers = IdentifierAuditor.audit_text(full_text)
    dedup_sup = tuple(dict.fromkeys(supersedes))
    return DocMetadata(
        title=title_pf,
        authors=authors_pf,
        year=year_pf,
        doi=doi_pf,
        version_label=ver_pf,
        access_level=acc_pf,
        supersedes_targets=dedup_sup,
        identifiers=identifiers,
    )


class LibraryHarvester:
    """Walks /input read-only, decodes heterogeneous scientific formats, and preserves verified copies."""

    CONTROL_FILES = frozenset({"case.json", "task.md"})
    SIDECAR_SUFFIXES = (".meta.json", ".metadata.json")
    REFERENCE_EXTS = frozenset({".bib", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml"})

    def __init__(self, input_root: Path) -> None:
        self.input_root = input_root

    def iter_corpus_paths(self) -> Iterator[Path]:
        if not self.input_root.is_dir():
            return
        for path in sorted(self.input_root.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(self.input_root).as_posix()
            if rel in self.CONTROL_FILES:
                continue
            yield path

    def harvest_all(self) -> list[CorpusDocument]:
        paths = list(self.iter_corpus_paths())
        sidecar_map = self._index_sidecars(paths)
        docs: list[CorpusDocument] = []
        for idx, file_path in enumerate(paths, start=1):
            rel = file_path.relative_to(self.input_root).as_posix()
            doc_id = f"DOC-{idx:02d}"
            doc = self._extract_single(doc_id, file_path, rel, sidecar_map.get(rel))
            docs.append(doc)
        return docs

    def _index_sidecars(self, paths: list[Path]) -> dict[str, dict[str, Any]]:
        rel_set = {p.relative_to(self.input_root).as_posix() for p in paths}
        bound: dict[str, dict[str, Any]] = {}
        for p in paths:
            rel = p.relative_to(self.input_root).as_posix()
            low = rel.lower()
            matched_suffix = next((s for s in self.SIDECAR_SUFFIXES if low.endswith(s)), None)
            if not matched_suffix:
                continue
            try:
                payload = json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            stem_rel = rel[: -len(matched_suffix)]
            if stem_rel in rel_set:
                bound[stem_rel] = payload
                continue
            for candidate in rel_set:
                if candidate != rel and candidate.startswith(stem_rel + "."):
                    bound[candidate] = payload
                    break
        return bound

    def _apply_sidecar(self, meta: DocMetadata, sidecar: dict[str, Any] | None) -> DocMetadata:
        if not sidecar:
            return meta

        def _override(cur: ProvenanceField, keys: tuple[str, ...]) -> ProvenanceField:
            if cur.value and cur.source != "default_unchecked":
                return cur
            for k in keys:
                raw_v = sidecar.get(k)
                if raw_v is not None and str(raw_v).strip():
                    val = ", ".join(str(x) for x in raw_v) if isinstance(raw_v, list) else str(raw_v).strip()
                    return ProvenanceField(val, "sidecar_meta", "high")
            return cur

        sup_extra: list[str] = list(meta.supersedes_targets)
        raw_sup = sidecar.get("supersedes") or sidecar.get("replaces")
        if isinstance(raw_sup, str) and raw_sup.strip():
            sup_extra.append(raw_sup.strip())
        elif isinstance(raw_sup, list):
            sup_extra.extend(str(item).strip() for item in raw_sup if str(item).strip())

        return DocMetadata(
            title=_override(meta.title, ("title", "document_title")),
            authors=_override(meta.authors, ("authors", "author")),
            year=_override(meta.year, ("year", "publication_year")),
            doi=_override(meta.doi, ("doi",)),
            version_label=_override(meta.version_label, ("version", "version_id")),
            access_level=_override(meta.access_level, ("access", "access_level", "permissions")),
            supersedes_targets=tuple(dict.fromkeys(sup_extra)),
            identifiers=meta.identifiers,
        )

    def _extract_single(
        self,
        doc_id: str,
        file_path: Path,
        rel_path: str,
        sidecar_data: dict[str, Any] | None,
    ) -> CorpusDocument:
        raw = file_path.read_bytes()
        size_bytes = len(raw)
        sha256 = compute_sha256_bytes(raw)
        posix_mode = format_posix_mode(file_path)
        ext = file_path.suffix.lower()
        file_type = ext.lstrip(".") or "unknown"
        is_sidecar = any(rel_path.lower().endswith(s) for s in self.SIDECAR_SUFFIXES)

        if size_bytes == 0:
            empty_meta = self._apply_sidecar(self._empty_metadata(rel_path), sidecar_data)
            return CorpusDocument(
                doc_id=doc_id,
                rel_path=rel_path,
                file_type=file_type,
                size_bytes=0,
                sha256=sha256,
                posix_mode=posix_mode,
                health=DocHealth.EMPTY,
                health_detail="zero_byte_file_contains_no_content",
                metadata=empty_meta,
                spans=(),
                full_text="",
                is_sidecar=is_sidecar,
            )

        match ext:
            case ".md" | ".markdown" | ".txt" | ".rst" | ".tex":
                health, detail, meta, spans, full_text = self._decode_markdown_or_text(raw, rel_path)
            case ".bib":
                health, detail, meta, spans, full_text = self._decode_bibtex(raw, rel_path)
            case ".csv" | ".tsv":
                health, detail, meta, spans, full_text = self._decode_delimited(raw, rel_path, "\t" if ext == ".tsv" else ",")
            case ".json" | ".jsonl":
                health, detail, meta, spans, full_text = self._decode_json(raw, rel_path, ext == ".jsonl")
            case ".yaml" | ".yml":
                health, detail, meta, spans, full_text = self._decode_yaml(raw, rel_path)
            case ".html" | ".htm":
                health, detail, meta, spans, full_text = self._decode_html(raw, rel_path)
            case ".docx":
                health, detail, meta, spans, full_text = self._decode_docx(raw, rel_path)
            case ".pdf":
                health, detail, meta, spans, full_text = self._decode_pdf(file_path, raw, rel_path)
            case _:
                decoded, enc = _decode_utf8_safe(raw)
                if decoded is not None:
                    health, detail, meta, spans, full_text = self._decode_markdown_or_text(raw, rel_path)
                else:
                    health = DocHealth.BINARY_UNSUPPORTED
                    detail = f"unsupported_binary_format:{enc}"
                    meta = self._empty_metadata(rel_path)
                    spans = ()
                    full_text = ""

        merged_meta = self._apply_sidecar(meta, sidecar_data)
        return CorpusDocument(
            doc_id=doc_id,
            rel_path=rel_path,
            file_type=file_type,
            size_bytes=size_bytes,
            sha256=sha256,
            posix_mode=posix_mode,
            health=health,
            health_detail=detail,
            metadata=merged_meta,
            spans=tuple(spans),
            full_text=full_text,
            is_sidecar=is_sidecar,
        )

    @staticmethod
    def _empty_metadata(rel_path: str) -> DocMetadata:
        return DocMetadata(
            title=ProvenanceField.missing(),
            authors=ProvenanceField.missing(),
            year=ProvenanceField.missing(),
            doi=ProvenanceField.missing(),
            version_label=_infer_version_from_name(rel_path),
            access_level=ProvenanceField("unspecified_local", "default_unchecked", "low"),
        )

    def _decode_markdown_or_text(
        self, raw: bytes, rel_path: str
    ) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        text, enc = _decode_utf8_safe(raw)
        if text is None:
            return DocHealth.CORRUPT, f"text_decode_failed:{enc}", self._empty_metadata(rel_path), [], ""
        lines = text.splitlines()
        kv, supersedes, first_h1 = _parse_kv_and_frontmatter(lines)
        meta = _build_metadata_from_kv(kv, first_h1, supersedes, rel_path, text)

        active_sec = first_h1 or "header"
        spans: list[TextSpan] = []
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            hm = HEADING_RE.match(stripped)
            if hm:
                active_sec = hm.group(2).strip()
                continue
            spans.append(TextSpan(locator=f"L{lineno} | §{active_sec}", section=active_sec, line_no=lineno, page_no=None, text=stripped))
        return DocHealth.HEALTHY, f"decoded_{enc}", meta, spans, text

    def _decode_bibtex(self, raw: bytes, rel_path: str) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        text, enc = _decode_utf8_safe(raw)
        if text is None:
            return DocHealth.CORRUPT, f"bibtex_decode_failed:{enc}", self._empty_metadata(rel_path), [], ""
        entries = list(BIB_ENTRY_RE.finditer(text))
        if not entries and "@" not in text:
            return DocHealth.PARSE_ERROR, "no_bibtex_entries_found", self._empty_metadata(rel_path), [], text

        kv: dict[str, tuple[str, str]] = {}
        spans: list[TextSpan] = []
        for match in entries:
            cite_key = match.group(2).strip()
            body = match.group(3)
            fields: dict[str, str] = {}
            for fm in BIB_FIELD_RE.finditer(body):
                fk = fm.group(1).strip().lower()
                fv = next((g for g in fm.groups()[1:] if g is not None), "").strip()
                fields[fk] = " ".join(fv.split())
            for target_k in ("title", "author", "year", "doi"):
                if target_k in fields and target_k not in kv:
                    kv[target_k] = (fields[target_k], "bibtex")
            line_no = text[: match.start()].count("\n") + 1
            raw_entry_lines = match.group(0).splitlines()
            for offset, raw_ln in enumerate(raw_entry_lines):
                cleaned = raw_ln.strip()
                if cleaned and ("=" in cleaned or cleaned.startswith("@")):
                    spans.append(TextSpan(locator=f"entry:{cite_key} L{line_no + offset}", section=f"bib:{cite_key}", line_no=line_no + offset, page_no=None, text=cleaned))

        meta = _build_metadata_from_kv(kv, None, [], rel_path, text)
        return DocHealth.HEALTHY, f"bibtex_entries:{len(entries)}", meta, spans, text

    def _decode_delimited(
        self, raw: bytes, rel_path: str, delimiter: str
    ) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        text, enc = _decode_utf8_safe(raw)
        if text is None:
            return DocHealth.CORRUPT, f"csv_decode_failed:{enc}", self._empty_metadata(rel_path), [], ""
        try:
            rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        except csv.Error as exc:
            return DocHealth.PARSE_ERROR, f"csv_error:{exc}", self._empty_metadata(rel_path), [], text
        if not rows:
            return DocHealth.EMPTY, "csv_no_rows", self._empty_metadata(rel_path), [], text

        header = [cell.strip() for cell in rows[0]]
        spans: list[TextSpan] = [
            TextSpan(locator="row:1 (header)", section="table_header", line_no=1, page_no=None, text=", ".join(header))
        ]
        for r_idx, row in enumerate(rows[1:], start=2):
            if not any(cell.strip() for cell in row):
                continue
            paired = "; ".join(
                f"{header[c] if c < len(header) and header[c] else f'col{c+1}'}={val.strip()}"
                for c, val in enumerate(row)
                if val.strip()
            )
            raw_line = delimiter.join(row).strip()
            spans.append(TextSpan(locator=f"row:{r_idx}", section="table_data", line_no=r_idx, page_no=None, text=paired or raw_line))
        meta = DocMetadata(
            title=ProvenanceField(Path(rel_path).stem, "filename_cue", "low"),
            authors=ProvenanceField.missing(),
            year=ProvenanceField.missing(),
            doi=ProvenanceField.missing(),
            version_label=_infer_version_from_name(rel_path),
            access_level=ProvenanceField("unspecified_local", "default_unchecked", "low"),
            identifiers=IdentifierAuditor.audit_text(text),
        )
        return DocHealth.HEALTHY, f"table_rows:{max(len(rows) - 1, 0)}", meta, spans, text

    def _decode_json(
        self, raw: bytes, rel_path: str, is_jsonl: bool
    ) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        text, enc = _decode_utf8_safe(raw)
        if text is None:
            return DocHealth.CORRUPT, f"json_decode_failed:{enc}", self._empty_metadata(rel_path), [], ""
        records: list[Any] = []
        try:
            if is_jsonl:
                for line in text.splitlines():
                    if line.strip():
                        records.append(json.loads(line))
            else:
                records.append(json.loads(text))
        except json.JSONDecodeError as exc:
            return DocHealth.CORRUPT, f"malformed_json_line_{exc.lineno}", self._empty_metadata(rel_path), [], ""

        kv: dict[str, tuple[str, str]] = {}
        supersedes: list[str] = []
        spans: list[TextSpan] = []
        for idx, obj in enumerate(records, start=1):
            if isinstance(obj, dict):
                for key_alias in ("title", "authors", "author", "year", "doi", "version", "access", "access_level"):
                    val = obj.get(key_alias)
                    if val is not None and str(val).strip():
                        flat = ", ".join(str(x) for x in val) if isinstance(val, list) else str(val).strip()
                        kv.setdefault(key_alias, (flat, "json_field"))
                sup = obj.get("supersedes")
                if isinstance(sup, str) and sup.strip():
                    supersedes.append(sup.strip())
                for k, v in obj.items():
                    rendered = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                    spans.append(TextSpan(locator=f"json:{k}" if not is_jsonl else f"jsonl:{idx}.{k}", section="json_fields", line_no=idx, page_no=None, text=f"{k}: {rendered}"))
            else:
                spans.append(TextSpan(locator=f"json:{idx}", section="json_values", line_no=idx, page_no=None, text=json.dumps(obj, ensure_ascii=False)))

        meta = _build_metadata_from_kv(kv, None, supersedes, rel_path, text)
        return DocHealth.HEALTHY, f"json_records:{len(records)}", meta, spans, text

    def _decode_yaml(self, raw: bytes, rel_path: str) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        text, enc = _decode_utf8_safe(raw)
        if text is None:
            return DocHealth.CORRUPT, f"yaml_decode_failed:{enc}", self._empty_metadata(rel_path), [], ""
        parsed: Any = None
        try:
            import yaml  # type: ignore

            parsed = yaml.safe_load(text)
        except ImportError:
            parsed = None
        except Exception as exc:
            return DocHealth.PARSE_ERROR, f"yaml_parse_error:{exc}", self._empty_metadata(rel_path), [], text

        lines = text.splitlines()
        kv, supersedes, first_h1 = _parse_kv_and_frontmatter(lines)
        if isinstance(parsed, dict):
            for key_alias in ("title", "authors", "author", "year", "doi", "version", "access", "access_level"):
                if parsed.get(key_alias) is not None:
                    kv.setdefault(key_alias, (str(parsed[key_alias]), "yaml_field"))
        meta = _build_metadata_from_kv(kv, first_h1, supersedes, rel_path, text)
        spans = [
            TextSpan(locator=f"L{ln}", section="yaml", line_no=ln, page_no=None, text=line.strip())
            for ln, line in enumerate(lines, start=1)
            if line.strip() and not line.strip().startswith("#")
        ]
        return DocHealth.HEALTHY, "yaml_decoded", meta, spans, text

    def _decode_html(self, raw: bytes, rel_path: str) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        text, enc = _decode_utf8_safe(raw)
        if text is None:
            return DocHealth.CORRUPT, f"html_decode_failed:{enc}", self._empty_metadata(rel_path), [], ""
        parser = _PlainHtmlCollector()
        parser.feed(text)
        blocks = parser.finalize()
        full_plain = "\n".join(chunk for _, chunk in blocks)
        spans = [
            TextSpan(locator=f"block:{i} | §{sec}", section=sec, line_no=i, page_no=None, text=chunk)
            for i, (sec, chunk) in enumerate(blocks, start=1)
        ]
        kv, supersedes, first_h1 = _parse_kv_and_frontmatter(full_plain.splitlines())
        meta = _build_metadata_from_kv(kv, first_h1, supersedes, rel_path, full_plain)
        return DocHealth.HEALTHY, f"html_blocks:{len(blocks)}", meta, spans, full_plain

    def _decode_docx(self, raw: bytes, rel_path: str) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        """Pure-stdlib OOXML DOCX reader using zipfile + xml.etree.ElementTree."""
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            return DocHealth.CORRUPT, "invalid_docx_zip_container", self._empty_metadata(rel_path), [], ""

        with archive:
            if "word/document.xml" not in archive.namelist():
                return DocHealth.CORRUPT, "missing_word_document_xml", self._empty_metadata(rel_path), [], ""

            kv: dict[str, tuple[str, str]] = {}
            if "docProps/core.xml" in archive.namelist():
                try:
                    core_root = ET.fromstring(archive.read("docProps/core.xml"))
                    for elem in core_root.iter():
                        local = elem.tag.split("}")[-1].lower()
                        val = (elem.text or "").strip()
                        if not val:
                            continue
                        if local == "title":
                            kv["title"] = (val, "docx_core_xml")
                        elif local == "creator":
                            kv["authors"] = (val, "docx_core_xml")
                        elif local in {"created", "modified"}:
                            ym = YEAR_RE.search(val)
                            if ym:
                                kv.setdefault("year", (ym.group(1), "docx_core_xml"))
                except ET.ParseError:
                    pass

            spans: list[TextSpan] = []
            lines_out: list[str] = []
            try:
                doc_root = ET.fromstring(archive.read("word/document.xml"))
            except ET.ParseError:
                return DocHealth.CORRUPT, "malformed_word_document_xml", self._empty_metadata(rel_path), [], ""

            p_idx = 0
            for elem in doc_root.iter():
                if elem.tag.split("}")[-1] == "p":
                    parts = [node.text for node in elem.iter() if node.tag.split("}")[-1] == "t" and node.text]
                    joined = " ".join("".join(parts).split())
                    if joined:
                        p_idx += 1
                        lines_out.append(joined)
                        spans.append(TextSpan(locator=f"p:{p_idx}", section="docx_body", line_no=p_idx, page_no=None, text=joined))

            if "word/comments.xml" in archive.namelist():
                try:
                    c_root = ET.fromstring(archive.read("word/comments.xml"))
                    for c_idx, c_el in enumerate(c_root, start=1):
                        cid = c_el.attrib.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}id", str(c_idx))
                        c_parts = [n.text for n in c_el.iter() if n.tag.split("}")[-1] == "t" and n.text]
                        c_text = " ".join("".join(c_parts).split())
                        if c_text:
                            lines_out.append(c_text)
                            spans.append(TextSpan(locator=f"comment:{cid}", section="docx_comments", line_no=None, page_no=None, text=c_text))
                except ET.ParseError:
                    pass

        full_text = "\n".join(lines_out)
        if not full_text.strip():
            return DocHealth.EMPTY, "docx_contains_no_text", self._empty_metadata(rel_path), [], ""

        body_kv, supersedes, first_h1 = _parse_kv_and_frontmatter(lines_out)
        for k, v in body_kv.items():
            kv.setdefault(k, v)
        meta = _build_metadata_from_kv(kv, first_h1, supersedes, rel_path, full_text)
        return DocHealth.HEALTHY, f"docx_paragraphs:{p_idx}", meta, spans, full_text

    def _decode_pdf(
        self, file_path: Path, raw: bytes, rel_path: str
    ) -> tuple[DocHealth, str, DocMetadata, list[TextSpan], str]:
        """Guarded PDF extraction (PyMuPDF -> pypdf -> stdlib probe) with strict quarantine diagnostics."""
        if b"%PDF-" not in raw[:1024]:
            return DocHealth.CORRUPT, "missing_%PDF_magic_header", self._empty_metadata(rel_path), [], ""

        pages_text: list[tuple[int, str]] = []
        pdf_meta_kv: dict[str, tuple[str, str]] = {}
        page_count = 0
        encrypted = False
        parser_used = ""
        parse_failed = False

        # Layer 1: guarded PyMuPDF (fitz)
        try:
            import fitz  # type: ignore

            try:
                doc = fitz.open(stream=raw, filetype="pdf")
                try:
                    if getattr(doc, "needs_pass", False):
                        encrypted = True
                    else:
                        page_count = len(doc)
                        raw_meta = doc.metadata or {}
                        for mk, target in (("title", "title"), ("author", "authors"), ("creationDate", "year")):
                            mv = str(raw_meta.get(mk) or "").strip()
                            if mv:
                                pdf_meta_kv[target] = (mv, "pdf_info")
                        for pno in range(page_count):
                            txt = doc[pno].get_text("text") or ""
                            pages_text.append((pno + 1, txt))
                        parser_used = "pymupdf"
                finally:
                    doc.close()
            except Exception:
                parse_failed = True
        except ImportError:
            pass

        # Layer 2: guarded pypdf fallback
        if not parser_used and not encrypted:
            try:
                import pypdf  # type: ignore

                try:
                    reader = pypdf.PdfReader(io.BytesIO(raw))
                    if getattr(reader, "is_encrypted", False):
                        encrypted = True
                    else:
                        page_count = len(reader.pages)
                        info = reader.metadata or {}
                        for attr, target in (("/Title", "title"), ("/Author", "authors"), ("/CreationDate", "year")):
                            mv = str(info.get(attr) or "").strip()
                            if mv:
                                pdf_meta_kv[target] = (mv, "pdf_info")
                        for pno, page in enumerate(reader.pages, start=1):
                            pages_text.append((pno, page.extract_text() or ""))
                        parser_used = "pypdf"
                        parse_failed = False
                except Exception:
                    parse_failed = True
            except ImportError:
                pass

        # Layer 3: pure-stdlib PDF structure & literal text-operator fallback
        if not parser_used and not encrypted:
            if b"/Encrypt" in raw:
                encrypted = True
            else:
                has_page_obj = b"/Type /Page" in raw or b"/Type/Page" in raw
                has_eof = b"%%EOF" in raw or b"endobj" in raw
                if not has_page_obj and not has_eof:
                    parse_failed = True
                else:
                    page_count = max(1, raw.count(b"/Type /Page") - raw.count(b"/Type /Pages"))
                    extracted_chunks: list[str] = []
                    for m in PDF_TEXT_OP_RE.finditer(raw):
                        chunk = m.group(1).replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\")
                        txt = chunk.decode("latin-1", errors="ignore").strip()
                        if txt:
                            extracted_chunks.append(txt)
                    pages_text.append((1, "\n".join(extracted_chunks)))
                    parser_used = "stdlib_pdf_probe"
                    parse_failed = False

        if encrypted:
            return DocHealth.ENCRYPTED, "encrypted_pdf_requires_authorized_password", self._empty_metadata(rel_path), [], ""

        combined_lines: list[str] = []
        spans: list[TextSpan] = []
        for pno, ptxt in pages_text:
            for ln_i, raw_ln in enumerate(ptxt.splitlines(), start=1):
                cleaned = " ".join(raw_ln.split())
                if cleaned:
                    combined_lines.append(cleaned)
                    spans.append(TextSpan(locator=f"p.{pno} L{ln_i}", section=f"page_{pno}", line_no=ln_i, page_no=pno, text=cleaned))

        full_text = "\n".join(combined_lines)
        if not full_text.strip():
            has_image_marker = b"/Subtype /Image" in raw or b"/Subtype/Image" in raw or b"/XObject" in raw
            if parse_failed and not has_image_marker and page_count == 0:
                return DocHealth.CORRUPT, "corrupt_pdf_unreadable_xref_or_stream", self._empty_metadata(rel_path), [], ""
            if page_count > 0 or has_image_marker:
                return DocHealth.SCANNED_NO_TEXT, f"scanned_pdf_no_text_layer_pages_{max(page_count, 1)}", self._empty_metadata(rel_path), [], ""
            return DocHealth.CORRUPT, "corrupt_pdf_no_extractable_pages", self._empty_metadata(rel_path), [], ""

        body_kv, supersedes, first_h1 = _parse_kv_and_frontmatter(combined_lines)
        merged_kv = dict(pdf_meta_kv)
        for k, v in body_kv.items():
            merged_kv[k] = v
        meta = _build_metadata_from_kv(merged_kv, first_h1, supersedes, rel_path, full_text)
        return DocHealth.HEALTHY, f"pdf_{parser_used}_pages:{page_count}", meta, spans, full_text

    def copy_preserved_library(
        self,
        documents: list[CorpusDocument],
        roles_by_path: dict[str, VersionRole],
        output_root: Path,
    ) -> dict[str, dict[str, Any]]:
        """Copy every corpus document byte-for-byte into organized logical buckets and verify SHA-256."""
        base_dir = output_root / "preserved_library"
        base_dir.mkdir(parents=True, exist_ok=True)
        used_targets: set[str] = set()
        manifest: dict[str, dict[str, Any]] = {}

        for doc in documents:
            role = roles_by_path.get(doc.rel_path, VersionRole.STANDALONE)
            bucket = self._assign_bucket(doc, role)
            bucket_dir = base_dir / bucket.value
            bucket_dir.mkdir(parents=True, exist_ok=True)

            base_name = Path(doc.rel_path).name
            candidate_rel = f"preserved_library/{bucket.value}/{base_name}"
            if candidate_rel in used_targets:
                parent_slug = Path(doc.rel_path).parent.as_posix().replace("/", "__").strip("_.") or "root"
                candidate_rel = f"preserved_library/{bucket.value}/{parent_slug}__{base_name}"
            used_targets.add(candidate_rel)

            src = self.input_root / doc.rel_path
            dst = output_root / candidate_rel
            shutil.copy2(src, dst)
            dst_sha = compute_sha256_file(dst)
            manifest[doc.rel_path] = {
                "doc_id": doc.doc_id,
                "bucket": bucket.value,
                "copied_path": candidate_rel,
                "source_sha256": doc.sha256,
                "copied_sha256": dst_sha,
                "sha256_verified": dst_sha == doc.sha256,
            }
        return manifest

    def _assign_bucket(self, doc: CorpusDocument, role: VersionRole) -> BucketName:
        if not doc.health.is_readable or role is VersionRole.QUARANTINED:
            return BucketName.QUARANTINE
        if role is VersionRole.SUPERSEDED:
            return BucketName.SUPERSEDED
        if Path(doc.rel_path).suffix.lower() in self.REFERENCE_EXTS or doc.is_sidecar:
            return BucketName.REFERENCE_DATA
        return BucketName.AUTHORITATIVE
