"""Duplicate/alias clustering, 3-color DFS + Kahn DAG cycle auditing, and version delta analysis."""
from __future__ import annotations

from collections import defaultdict, deque
from pathlib import Path
import re
from typing import Any

from .models import (
    CorpusDocument,
    DuplicateCluster,
    LineageEdge,
    LineageReport,
    MetricDelta,
    VersionRole,
)

ALIAS_RELATIONS = frozenset({"alias_of", "mirror_of", "duplicate_of", "copy_of", "same_as"})
SUPERSEDED_BY_RELATIONS = frozenset({"superseded_by", "replaced_by", "obsoleted_by"})
SUPERSEDES_RELATIONS = frozenset({"supersedes", "replaces", "updates", "newer_than"})

ALIAS_NAME_HINTS = ("alias", "mirror", "copy", "dup", "backup", "clone")
ARCHIVE_DIR_HINTS = ("archive", "old", "legacy", "superseded", "draft", "deprecated")

STEM_SUFFIX_RE = re.compile(
    r"(?:[_\-.](?:v\d+(?:\.\d+)?|rev\d+|r\d+|preprint|prelim|preliminary|draft|published|final|accepted|alias|copy|mirror))+$",
    re.IGNORECASE,
)
VERSION_NUM_RE = re.compile(r"(?:^|[_\-.])(?:v|rev|r)(\d+(?:\.\d+)?)(?:$|[_\-.])", re.IGNORECASE)
MEASUREMENT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(\d+(?:\.\d+)?)\s*(sigma|σ|ppm|ppb|ppt|microns?|µm|um|nm|Å|angstroms?|uM|µM|nM|mM|pM|mbar|bar|kPa|MPa|GPa|K|°C|%|ms|sec|s|Hz|kHz|MHz|GHz|eV|keV|MeV|GeV|mg|g|kg|mol|mL|L)\b",
    re.IGNORECASE,
)
WORD_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,}|[\u4e00-\u9fff]{2,}")
STOP_TOKENS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "near", "into", "were", "was", "are",
    "have", "has", "been", "initial", "preliminary", "authoritative", "full", "analysis",
    "model", "models", "estimated", "detected", "confirms", "constrain", "measured", "version",
})


class VersionLineageGuard:
    """Resolves byte-identical duplicates, aliases, Supersedes DAGs, and superseded-vs-authoritative deltas."""

    def __init__(self, documents: list[CorpusDocument], admin_notes: list[Any]) -> None:
        self.documents = documents
        self.admin_notes = admin_notes
        self._doc_by_path: dict[str, CorpusDocument] = {d.rel_path: d for d in documents}
        self._all_paths: tuple[str, ...] = tuple(sorted(self._doc_by_path))

    def analyze(self) -> LineageReport:
        dup_clusters, byte_alias_map = self._cluster_duplicates()
        edges, note_alias_map = self._collect_relations()

        # Merge byte-identical alias mapping with administrative alias notes
        alias_map = dict(byte_alias_map)
        for alias_src, canonical_tgt in note_alias_map.items():
            if alias_src != canonical_tgt and alias_src in self._doc_by_path and canonical_tgt in self._doc_by_path:
                alias_map[alias_src] = canonical_tgt

        # Deduplicate directed supersession edges while preserving priority order
        dedup_edges = self._dedupe_edges(edges)

        # Run dual cycle detection: 3-color DFS + Kahn's topological sort
        dfs_cycles = self._detect_cycles_three_color_dfs(dedup_edges)
        kahn_order, kahn_blocked = self._toposort_kahn(dedup_edges)
        dag_acyclic = (not dfs_cycles) and (not kahn_blocked)

        cycle_nodes = {node for cyc in dfs_cycles for node in cyc} | set(kahn_blocked)
        roles, auth_targets = self._assign_roles(dedup_edges, alias_map, cycle_nodes)
        deltas = self._extract_metric_deltas(auth_targets)

        return LineageReport(
            dag_acyclic=dag_acyclic,
            dfs_cycles=dfs_cycles,
            kahn_order=kahn_order,
            kahn_blocked=kahn_blocked,
            edges=dedup_edges,
            roles_by_path=roles,
            authoritative_targets=auth_targets,
            duplicate_clusters=dup_clusters,
            alias_map=alias_map,
            metric_deltas=deltas,
        )

    def _canonical_rank(self, rel_path: str) -> tuple[int, int, int, str]:
        low = rel_path.lower()
        name = Path(rel_path).name.lower()
        parts = [p.lower() for p in Path(rel_path).parts[:-1]]
        is_alias_name = int(any(h in name for h in ALIAS_NAME_HINTS))
        is_archive_dir = int(any(h in p for p in parts for h in ARCHIVE_DIR_HINTS))
        doc = self._doc_by_path[rel_path]
        is_quarantined = int(not doc.health.is_readable)
        return (is_quarantined, is_alias_name, is_archive_dir, low)

    def _cluster_duplicates(self) -> tuple[tuple[DuplicateCluster, ...], dict[str, str]]:
        by_hash: dict[str, list[CorpusDocument]] = defaultdict(list)
        for doc in self.documents:
            by_hash[doc.sha256].append(doc)

        clusters: list[DuplicateCluster] = []
        alias_map: dict[str, str] = {}
        c_idx = 0
        for sha, members in sorted(by_hash.items()):
            if len(members) < 2:
                continue
            c_idx += 1
            ordered = sorted((m.rel_path for m in members), key=self._canonical_rank)
            canonical = ordered[0]
            all_empty = all(m.size_bytes == 0 for m in members)
            kind = "empty_zero_byte_group" if all_empty else "exact_sha256_duplicate"
            clusters.append(
                DuplicateCluster(
                    cluster_id=f"DUP-{c_idx:02d}",
                    sha256=sha,
                    canonical_rel=canonical,
                    members=tuple(ordered),
                    relation_kind=kind,
                )
            )
            if not all_empty:
                for member_rel in ordered[1:]:
                    alias_map[member_rel] = canonical
        return tuple(clusters), alias_map

    def _resolve_path_ref(self, raw_ref: str) -> str | None:
        cleaned = raw_ref.strip().replace("\\", "/").lstrip("./")
        if not cleaned:
            return None
        if cleaned in self._doc_by_path:
            return cleaned
        low = cleaned.lower()
        for rel in self._all_paths:
            if rel.lower() == low:
                return rel
        base = Path(cleaned).name.lower()
        matches = [rel for rel in self._all_paths if Path(rel).name.lower() == base]
        if len(matches) == 1:
            return matches[0]
        suffix_matches = [rel for rel in self._all_paths if rel.lower().endswith("/" + low)]
        if len(suffix_matches) == 1:
            return suffix_matches[0]
        return None

    def _collect_relations(self) -> tuple[list[LineageEdge], dict[str, str]]:
        edges: list[LineageEdge] = []
        alias_map: dict[str, str] = {}

        # Priority 1: administrative_notes from case.json
        for item in self.admin_notes:
            if isinstance(item, dict):
                src_raw = str(item.get("source") or item.get("from") or item.get("file") or "")
                tgt_raw = str(item.get("target") or item.get("to") or item.get("canonical") or "")
                rel_kind = str(item.get("relation") or item.get("type") or "").strip().lower().replace(" ", "_")
                note_txt = str(item.get("note") or item.get("reason") or "").strip()
                src = self._resolve_path_ref(src_raw)
                tgt = self._resolve_path_ref(tgt_raw)
                if not src or not tgt or src == tgt:
                    continue
                if rel_kind in ALIAS_RELATIONS:
                    alias_map[src] = tgt
                elif rel_kind in SUPERSEDED_BY_RELATIONS:
                    edges.append(LineageEdge(src, tgt, "superseded_by", "admin_note", note_txt))
                elif rel_kind in SUPERSEDES_RELATIONS:
                    edges.append(LineageEdge(tgt, src, "supersedes", "admin_note", note_txt))
            elif isinstance(item, str) and item.strip():
                self._parse_freeform_note(item.strip(), edges, alias_map)

        # Priority 2: explicit Supersedes / Replaces headers inside documents
        for doc in self.documents:
            if not doc.health.is_readable:
                continue
            for raw_target in doc.metadata.supersedes_targets:
                pred = self._resolve_path_ref(raw_target)
                if pred and pred != doc.rel_path:
                    edges.append(
                        LineageEdge(
                            predecessor=pred,
                            successor=doc.rel_path,
                            relation="supersedes",
                            provenance="explicit_header",
                            note=f"{doc.rel_path} declares Supersedes: {raw_target}",
                        )
                    )

        # Priority 3: inferred same-stem version chain when no explicit edge already links the pair
        existing_pairs = {(e.predecessor, e.successor) for e in edges} | {(e.successor, e.predecessor) for e in edges}
        stem_groups: dict[str, list[tuple[tuple[float, int], str]]] = defaultdict(list)
        for doc in self.documents:
            if not doc.health.is_readable or doc.rel_path in alias_map:
                continue
            stem_key = self._normalized_stem(doc.rel_path)
            vrank = self._version_rank(doc)
            if vrank is not None:
                stem_groups[stem_key].append((vrank, doc.rel_path))

        for _, group in sorted(stem_groups.items()):
            if len(group) < 2:
                continue
            group.sort(key=lambda pair: (pair[0], pair[1]))
            for left, right in zip(group, group[1:]):
                if left[0] < right[0] and (left[1], right[1]) not in existing_pairs:
                    edges.append(
                        LineageEdge(
                            predecessor=left[1],
                            successor=right[1],
                            relation="inferred_version_progression",
                            provenance="inferred_filename",
                            note=f"Version rank {left[0]} -> {right[0]}",
                        )
                    )
                    existing_pairs.add((left[1], right[1]))

        return edges, alias_map

    def _parse_freeform_note(
        self, note: str, edges: list[LineageEdge], alias_map: dict[str, str]
    ) -> None:
        m_sup_by = re.search(r"(\S+)\s+(?:is\s+)?superseded\s+by\s+(\S+)", note, re.IGNORECASE)
        if m_sup_by:
            src = self._resolve_path_ref(m_sup_by.group(1).strip("`'\".,;"))
            tgt = self._resolve_path_ref(m_sup_by.group(2).strip("`'\".,;"))
            if src and tgt and src != tgt:
                edges.append(LineageEdge(src, tgt, "superseded_by", "admin_note_text", note))
            return
        m_sup = re.search(r"(\S+)\s+supersedes\s+(\S+)", note, re.IGNORECASE)
        if m_sup:
            succ = self._resolve_path_ref(m_sup.group(1).strip("`'\".,;"))
            pred = self._resolve_path_ref(m_sup.group(2).strip("`'\".,;"))
            if pred and succ and pred != succ:
                edges.append(LineageEdge(pred, succ, "supersedes", "admin_note_text", note))
            return
        m_alias = re.search(r"(\S+)\s+(?:is\s+(?:an?\s+)?)?(?:alias|mirror|duplicate)\s+of\s+(\S+)", note, re.IGNORECASE)
        if m_alias:
            src = self._resolve_path_ref(m_alias.group(1).strip("`'\".,;"))
            tgt = self._resolve_path_ref(m_alias.group(2).strip("`'\".,;"))
            if src and tgt and src != tgt:
                alias_map[src] = tgt

    @staticmethod
    def _normalized_stem(rel_path: str) -> str:
        stem = Path(rel_path).stem.lower()
        stripped = STEM_SUFFIX_RE.sub("", stem).strip("_-.")
        return stripped or stem

    @staticmethod
    def _version_rank(doc: CorpusDocument) -> tuple[float, int] | None:
        low_name = Path(doc.rel_path).stem.lower()
        vlabel = (doc.metadata.version_label.value or "").lower()
        num = -1.0
        for candidate in (vlabel, low_name):
            m = VERSION_NUM_RE.search(candidate)
            if m:
                try:
                    num = float(m.group(1))
                    break
                except ValueError:
                    pass
        stage = 0
        if any(tok in low_name or tok in vlabel for tok in ("published", "final", "accepted")):
            stage = 2
        elif any(tok in low_name or tok in vlabel for tok in ("preprint", "prelim", "draft")):
            stage = -1
        if num < 0.0 and stage == 0:
            return None
        return (num if num >= 0.0 else 0.0, stage)

    @staticmethod
    def _dedupe_edges(edges: list[LineageEdge]) -> tuple[LineageEdge, ...]:
        seen: set[tuple[str, str]] = set()
        kept: list[LineageEdge] = []
        for edge in edges:
            pair = (edge.predecessor, edge.successor)
            if pair not in seen:
                seen.add(pair)
                kept.append(edge)
        return tuple(kept)

    def _detect_cycles_three_color_dfs(self, edges: tuple[LineageEdge, ...]) -> tuple[tuple[str, ...], ...]:
        """Standard 3-color DFS (0=WHITE, 1=GRAY, 2=BLACK) returning exact directed cycles."""
        adj: dict[str, list[str]] = defaultdict(list)
        nodes: set[str] = set()
        for e in edges:
            adj[e.predecessor].append(e.successor)
            nodes.add(e.predecessor)
            nodes.add(e.successor)

        color: dict[str, int] = {n: 0 for n in nodes}
        stack: list[str] = []
        stack_pos: dict[str, int] = {}
        cycles: list[tuple[str, ...]] = []
        seen_signatures: set[tuple[str, ...]] = set()

        def _visit(node: str) -> None:
            color[node] = 1
            stack_pos[node] = len(stack)
            stack.append(node)
            for nxt in sorted(adj.get(node, ())):
                nxt_color = color.get(nxt, 0)
                if nxt_color == 1:
                    start_i = stack_pos[nxt]
                    cycle_path = tuple(stack[start_i:] + [nxt])
                    sig = tuple(sorted(set(cycle_path)))
                    if sig not in seen_signatures:
                        seen_signatures.add(sig)
                        cycles.append(cycle_path)
                elif nxt_color == 0:
                    _visit(nxt)
            stack.pop()
            del stack_pos[node]
            color[node] = 2

        for start in sorted(nodes):
            if color[start] == 0:
                _visit(start)
        return tuple(cycles)

    def _toposort_kahn(self, edges: tuple[LineageEdge, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Kahn's BFS topological sort verifying DAG acyclicity independently of DFS."""
        adj: dict[str, list[str]] = defaultdict(list)
        indegree: dict[str, int] = {}
        for e in edges:
            indegree.setdefault(e.predecessor, 0)
            indegree.setdefault(e.successor, 0)
            adj[e.predecessor].append(e.successor)
            indegree[e.successor] += 1

        queue: deque[str] = deque(sorted(n for n, deg in indegree.items() if deg == 0))
        order: list[str] = []
        while queue:
            cur = queue.popleft()
            order.append(cur)
            for nxt in sorted(adj.get(cur, ())):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)

        blocked = tuple(sorted(n for n, deg in indegree.items() if deg > 0))
        return tuple(order), blocked

    def _assign_roles(
        self,
        edges: tuple[LineageEdge, ...],
        alias_map: dict[str, str],
        cycle_nodes: set[str],
    ) -> tuple[dict[str, VersionRole], dict[str, str]]:
        outgoing: dict[str, list[str]] = defaultdict(list)
        incoming: dict[str, list[str]] = defaultdict(list)
        for e in edges:
            outgoing[e.predecessor].append(e.successor)
            incoming[e.successor].append(e.predecessor)

        roles: dict[str, VersionRole] = {}
        auth_targets: dict[str, str] = {}

        for doc in self.documents:
            rel = doc.rel_path
            if not doc.health.is_readable:
                roles[rel] = VersionRole.QUARANTINED
            elif rel in cycle_nodes:
                roles[rel] = VersionRole.CYCLE_CONFLICT
            elif rel in alias_map:
                roles[rel] = VersionRole.ALIAS_DUPLICATE
            elif rel in outgoing:
                roles[rel] = VersionRole.SUPERSEDED
                leaf = self._follow_to_authoritative_leaf(rel, outgoing, cycle_nodes)
                if leaf:
                    auth_targets[rel] = leaf
            elif rel in incoming:
                roles[rel] = VersionRole.AUTHORITATIVE
            else:
                roles[rel] = VersionRole.STANDALONE
        return roles, auth_targets

    @staticmethod
    def _follow_to_authoritative_leaf(
        start: str, outgoing: dict[str, list[str]], cycle_nodes: set[str]
    ) -> str | None:
        visited: set[str] = {start}
        cur = start
        while cur in outgoing and outgoing[cur]:
            nxt = sorted(outgoing[cur])[0]
            if nxt in visited or nxt in cycle_nodes:
                return None
            visited.add(nxt)
            cur = nxt
        return cur if cur != start else None

    def _extract_metric_deltas(self, auth_targets: dict[str, str]) -> tuple[MetricDelta, ...]:
        """Compare quantitative measurements between superseded drafts and authoritative successors."""
        deltas: list[MetricDelta] = []
        seen_keys: set[tuple[str, str, str, str]] = set()

        for sup_path, auth_path in sorted(auth_targets.items()):
            sup_doc = self._doc_by_path.get(sup_path)
            auth_doc = self._doc_by_path.get(auth_path)
            if not sup_doc or not auth_doc or not sup_doc.health.is_readable or not auth_doc.health.is_readable:
                continue
            sup_meas = self._scan_measurements(sup_doc)
            auth_meas = self._scan_measurements(auth_doc)

            for s_unit, s_num, s_ctx, s_quote in sup_meas:
                best_match: tuple[int, str, str, str] | None = None
                for a_unit, a_num, a_ctx, a_quote in auth_meas:
                    if a_unit != s_unit:
                        continue
                    overlap = len(s_ctx & a_ctx)
                    if overlap == 0 and len(sup_meas) > 1:
                        continue
                    if best_match is None or overlap > best_match[0]:
                        best_match = (overlap, a_num, a_quote, " ".join(sorted(s_ctx & a_ctx)[:4]))
                if best_match is None:
                    continue
                _, a_num, a_quote, ctx_hint = best_match
                if s_num == a_num:
                    continue
                dedup_k = (sup_path, auth_path, s_unit, f"{s_num}->{a_num}")
                if dedup_k in seen_keys:
                    continue
                seen_keys.add(dedup_k)
                deltas.append(
                    MetricDelta(
                        metric_unit=s_unit,
                        context_hint=ctx_hint or s_unit,
                        superseded_doc=sup_path,
                        superseded_value=f"{s_num} {s_unit}",
                        authoritative_doc=auth_path,
                        authoritative_value=f"{a_num} {s_unit}",
                        superseded_quote=s_quote,
                        authoritative_quote=a_quote,
                    )
                )
        return tuple(deltas)

    @staticmethod
    def _extract_bounded_window(text: str, start: int, end: int, max_chars: int = 220) -> str:
        """Return an exact verbatim substring (<= max_chars) framing the matched measurement."""
        if len(text) <= max_chars:
            return text.strip()
        # Locate enclosing sentence boundaries if compact enough
        left_bound = max(
            text.rfind(". ", 0, start),
            text.rfind("! ", 0, start),
            text.rfind("? ", 0, start),
            text.rfind("。", 0, start),
            text.rfind("\n", 0, start),
        )
        sent_start = 0 if left_bound < 0 else left_bound + (1 if text[left_bound] in "。\n" else 2)
        right_candidates = [
            pos + 1
            for sep in (". ", "! ", "? ", "。", "\n")
            if (pos := text.find(sep, end)) != -1
        ]
        sent_end = min(right_candidates) if right_candidates else len(text)
        sentence = text[sent_start:sent_end].strip()
        if sentence and len(sentence) <= max_chars:
            return sentence

        # Fall back to clean word-boundary verbatim window centered on [start, end]
        half = max(20, (max_chars - (end - start)) // 2)
        win_l = max(0, start - half)
        win_r = min(len(text), win_l + max_chars)
        if win_r == len(text):
            win_l = max(0, win_r - max_chars)
        if win_l > 0 and text[win_l] != " " and text[win_l - 1] != " ":
            next_sp = text.find(" ", win_l, start)
            if next_sp != -1:
                win_l = next_sp + 1
        if win_r < len(text) and text[win_r - 1] != " " and text[win_r] != " ":
            prev_sp = text.rfind(" ", end, win_r)
            if prev_sp != -1:
                win_r = prev_sp
        return text[win_l:win_r].strip()

    @classmethod
    def _scan_measurements(cls, doc: CorpusDocument) -> list[tuple[str, str, set[str], str]]:
        found: list[tuple[str, str, set[str], str]] = []
        unit_norm = {
            "σ": "sigma",
            "µm": "um",
            "micron": "microns",
            "angstrom": "Å",
            "angstroms": "Å",
            "µM": "uM",
        }
        for span in doc.spans:
            if ":" in span.text[:20] and span.line_no is not None and span.line_no <= 8:
                continue
            for m in MEASUREMENT_RE.finditer(span.text):
                num = m.group(1)
                raw_u = m.group(2)
                norm_u = unit_norm.get(raw_u, unit_norm.get(raw_u.lower(), raw_u))
                snippet = cls._extract_bounded_window(span.text, m.start(), m.end(), max_chars=220)
                tokens = {
                    t.lower()
                    for t in WORD_TOKEN_RE.findall(snippet)
                    if t.lower() not in STOP_TOKENS and len(t) >= 2
                }
                found.append((norm_u, num, tokens, snippet))
        return found
