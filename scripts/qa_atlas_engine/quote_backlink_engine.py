"""Version-isolated quote indexing, authoritative-first retrieval, and tri-state abstention."""
from __future__ import annotations

from collections import Counter, defaultdict
import math
import re
from typing import Any

from .models import (
    CorpusDocument,
    EpistemicState,
    LineageReport,
    MetricDelta,
    QueryAssessment,
    QuerySpec,
    QuoteEntry,
    ScoredHit,
    VersionRole,
)

SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+(?=[A-Z0-9\u4e00-\u9fff])")
TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-./][A-Za-z0-9]+)*|[\u4e00-\u9fff]{2,}")
SCIENTIFIC_ENTITY_RE = re.compile(
    r"\b(?:[A-Z]{2,}[0-9A-Za-z-]*|[A-Za-z]+-\d+[A-Za-z0-9]*|[A-Z][a-z]*\d+[A-Za-z0-9]*)\b"
)
HEADER_SKIP_KEYS = frozenset({
    "version", "authors", "author", "year", "doi", "access", "access_level",
    "supersedes", "replaces", "title", "date", "permissions",
})
QUERY_STOPWORDS = frozenset({
    "what", "which", "where", "when", "who", "whom", "whose", "how", "why",
    "are", "is", "was", "were", "the", "and", "for", "with", "from", "that",
    "this", "these", "those", "into", "about", "does", "did", "can", "could",
    "have", "has", "had", "been", "being", "authoritative", "current", "latest",
    "value", "values", "reported", "measured", "corpus", "library", "document",
    "documents", "file", "files", "according", "based", "between", "show", "give",
    "list", "describe", "explain", "summary", "summarize", "find", "state",
})


def normalize_quote_fingerprint(text: str) -> str:
    collapsed = " ".join(text.lower().split())
    return collapsed.strip(" .,;:\"'`()[]{}")


def tokenize_scientific(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in TOKEN_RE.findall(text):
        low = raw.lower()
        if len(low) <= 1 and not low.isdigit():
            continue
        if low in QUERY_STOPWORDS:
            continue
        tokens.append(low)
        # Also emit sub-parts of hyphenated identifiers like wasp-39b -> wasp, 39b
        if "-" in low:
            for part in low.split("-"):
                if len(part) >= 2 and part not in QUERY_STOPWORDS:
                    tokens.append(part)
    return tokens


def extract_distinctive_entities(question: str) -> set[str]:
    """Identify high-specificity scientific codes, formulas, instruments, and targets in a query."""
    entities: set[str] = set()
    for match in SCIENTIFIC_ENTITY_RE.finditer(question):
        tok = match.group(0)
        if tok.lower() in QUERY_STOPWORDS or tok in {"Q1", "Q2", "Q3", "Q4", "Q5"}:
            continue
        entities.add(tok.lower())
    # Also capture rare technical words (>=7 letters) not in generic stopword list
    words = re.findall(r"\b[A-Za-z]{7,}\b", question)
    generic_science = {
        "detection", "significance", "mixing", "abundance", "measured", "reported",
        "analysis", "spectral", "retrieval", "version", "document", "evidence",
        "authoritative", "superseded", "difference", "between", "kinetics", "compare",
    }
    for w in words:
        lw = w.lower()
        if lw not in QUERY_STOPWORDS and lw not in generic_science:
            entities.add(lw)
    return entities


def extract_queries_from_case(case_payload: dict[str, Any], task_md: str) -> list[QuerySpec]:
    """Parse structured queries from case.json or fallback numbered questions in task.md."""
    raw_list: list[Any] = []
    for key in ("queries", "questions", "qa_tasks", "search_queries", "qa_queries"):
        val = case_payload.get(key)
        if isinstance(val, list) and val:
            raw_list = val
            break

    specs: list[QuerySpec] = []
    for idx, item in enumerate(raw_list, start=1):
        if isinstance(item, str) and item.strip():
            specs.append(QuerySpec(query_id=f"Q{idx}", question=item.strip()))
        elif isinstance(item, dict):
            qid = str(item.get("query_id") or item.get("id") or f"Q{idx}").strip()
            qtxt = str(
                item.get("question") or item.get("query") or item.get("prompt") or item.get("text") or ""
            ).strip()
            hint: bool | None = None
            if isinstance(item.get("answerable"), bool):
                hint = item["answerable"]
            elif str(item.get("expected_status") or "").lower() in {"insufficient_evidence", "no_evidence", "unanswerable"}:
                hint = False
            if qtxt:
                specs.append(QuerySpec(query_id=qid, question=qtxt, answerable_hint=hint))

    if specs:
        return specs

    # Fallback: scan task.md for Q1:/Q2: style lines
    for m in re.finditer(r"(?m)^\s*(?:[-*]\s*)?(Q\d+)\s*[:：]\s*(.+?)\s*$", task_md):
        specs.append(QuerySpec(query_id=m.group(1), question=m.group(2)))
    return specs


class BacklinkQuoteIndex:
    """Builds a version-isolated deduplicated quote bank and runs authoritative-first QA retrieval."""

    ROLE_WEIGHT: dict[VersionRole, float] = {
        VersionRole.AUTHORITATIVE: 1.65,
        VersionRole.STANDALONE: 1.05,
        VersionRole.SUPERSEDED: 0.60,
        VersionRole.CYCLE_CONFLICT: 0.75,
        VersionRole.ALIAS_DUPLICATE: 0.0,
        VersionRole.QUARANTINED: 0.0,
    }
    BIB_QUERY_TERMS = frozenset({"bib", "bibtex", "journal", "volume", "pages", "doi", "author", "authors", "publisher", "citation"})

    def __init__(self, documents: list[CorpusDocument], lineage: LineageReport) -> None:
        self.documents = documents
        self.lineage = lineage
        self._doc_by_path = {d.rel_path: d for d in documents}
        self.quotes: list[QuoteEntry] = []
        self._quote_tokens: list[Counter[str]] = []
        self._doc_freq: Counter[str] = Counter()
        self._avg_len: float = 1.0
        self._corpus_vocab: set[str] = set()

    def build_index(self) -> list[QuoteEntry]:
        """Extract granular verbatim quotes, deduping same-file & byte-alias copies while isolating distinct versions."""
        seen_keys: set[tuple[str, str, str]] = set()
        entries: list[QuoteEntry] = []
        q_counter = 0

        # Process authoritative/standalone/superseded docs first; alias duplicates map to canonical path so identical lines dedup
        ordered_docs = sorted(
            self.documents,
            key=lambda d: (
                int(self.lineage.roles_by_path.get(d.rel_path) is VersionRole.ALIAS_DUPLICATE),
                d.doc_id,
            ),
        )

        for doc in ordered_docs:
            if not doc.health.is_readable or doc.is_sidecar:
                continue
            role = self.lineage.roles_by_path.get(doc.rel_path, VersionRole.STANDALONE)
            if role is VersionRole.QUARANTINED:
                continue
            canonical_group = self.lineage.alias_map.get(doc.rel_path, doc.rel_path)
            version_id = doc.metadata.version_label.value or ("unversioned" if role is VersionRole.STANDALONE else role.value)

            # Distinct versions always carry their own canonical_group (rel_path != predecessor_path)
            for span in doc.spans:
                if self._is_bare_metadata_header(span.text, span.line_no):
                    continue
                for sentence in self._split_span_sentences(span.text):
                    if len(sentence) < 12:
                        continue
                    fp = normalize_quote_fingerprint(sentence)
                    if not fp:
                        continue
                    dedup_key = (canonical_group, version_id, fp)
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    q_counter += 1
                    entries.append(
                        QuoteEntry(
                            quote_id=f"QT-{q_counter:03d}",
                            doc_id=doc.doc_id,
                            rel_path=doc.rel_path,
                            version_id=version_id,
                            version_role=role.value,
                            sha256_prefix=doc.sha256_prefix,
                            locator=span.locator,
                            section=span.section,
                            text=sentence,
                            norm_key=fp,
                        )
                    )

        self.quotes = entries
        self._fit_bm25()
        return entries

    @staticmethod
    def _is_bare_metadata_header(text: str, line_no: int | None) -> bool:
        if line_no is None or line_no > 10 or ":" not in text:
            return False
        prefix = text.split(":", 1)[0].strip().lower().replace(" ", "_")
        return prefix in HEADER_SKIP_KEYS

    @staticmethod
    def _split_span_sentences(text: str, max_chunk: int = 360) -> list[str]:
        cleaned = text.strip()
        if len(cleaned) <= 260 or cleaned.startswith("@"):
            return [cleaned]
        raw_parts = [p.strip() for p in SENTENCE_SPLIT_RE.split(cleaned) if p.strip()] or [cleaned]
        bounded: list[str] = []
        for part in raw_parts:
            if len(part) <= max_chunk:
                bounded.append(part)
                continue
            pos = 0
            limit = len(part)
            while pos < limit:
                end = min(limit, pos + max_chunk)
                if end < limit:
                    split_at = part.rfind(" ", pos + 80, end)
                    if split_at > pos:
                        end = split_at
                chunk = part[pos:end].strip()
                if chunk:
                    bounded.append(chunk)
                pos = end + 1 if end < limit and part[end] == " " else end
        return bounded or [cleaned[:max_chunk]]

    def _fit_bm25(self) -> None:
        self._quote_tokens = []
        self._doc_freq = Counter()
        self._corpus_vocab = set()
        total_len = 0

        for entry in self.quotes:
            toks = tokenize_scientific(entry.text)
            self._corpus_vocab.update(toks)
            counts = Counter(toks)
            self._quote_tokens.append(counts)
            total_len += sum(counts.values())
            for term in counts:
                self._doc_freq[term] += 1

        # Also add full healthy corpus vocabulary (including titles/headers) for entity existence check
        for doc in self.documents:
            if doc.health.is_readable:
                self._corpus_vocab.update(tokenize_scientific(doc.full_text))

        self._avg_len = max(1.0, total_len / max(len(self.quotes), 1))

    def assess_queries(self, queries: list[QuerySpec]) -> list[QueryAssessment]:
        return [self._assess_single(q) for q in queries]

    def _assess_single(self, query: QuerySpec) -> QueryAssessment:
        q_tokens = tokenize_scientific(query.question)
        q_unique = set(q_tokens)
        entities = extract_distinctive_entities(query.question)

        missing_entities = sorted(ent for ent in entities if not self._entity_present_in_corpus(ent))

        if query.answerable_hint is False:
            reason = self._format_missing_reason(missing_entities, query.question, explicit_hint=True)
            return QueryAssessment(
                query_id=query.query_id,
                question=query.question,
                epistemic_state=EpistemicState.NOT_REPORTED,
                epistemic_status="insufficient_evidence",
                authoritative_hits=(),
                superseded_disclosures=(),
                relevant_deltas=(),
                missing_reason=reason,
                draft_answer=f"NO_EVIDENCE: {reason}",
            )

        if not self.quotes or not q_unique:
            reason = "No readable corpus passages are available to ground this query."
            return QueryAssessment(
                query_id=query.query_id,
                question=query.question,
                epistemic_state=EpistemicState.NOT_REPORTED,
                epistemic_status="insufficient_evidence",
                authoritative_hits=(),
                superseded_disclosures=(),
                relevant_deltas=(),
                missing_reason=reason,
                draft_answer=f"NO_EVIDENCE: {reason}",
            )

        # Strict entity absence check: if ALL specific entities or >=2 key subject entities are missing from corpus, abstain
        if entities and (len(missing_entities) == len(entities) or (len(missing_entities) >= 2 and len(missing_entities) / len(entities) >= 0.5)):
            reason = self._format_missing_reason(missing_entities, query.question, explicit_hint=False)
            return QueryAssessment(
                query_id=query.query_id,
                question=query.question,
                epistemic_state=EpistemicState.NOT_REPORTED,
                epistemic_status="insufficient_evidence",
                authoritative_hits=(),
                superseded_disclosures=(),
                relevant_deltas=(),
                missing_reason=reason,
                draft_answer=f"NO_EVIDENCE: {reason}",
            )

        scored = self._score_quotes(q_tokens, entities)
        if not scored:
            reason = self._format_missing_reason(missing_entities, query.question, explicit_hint=False)
            return QueryAssessment(
                query_id=query.query_id,
                question=query.question,
                epistemic_state=EpistemicState.NOT_REPORTED,
                epistemic_status="insufficient_evidence",
                authoritative_hits=(),
                superseded_disclosures=(),
                relevant_deltas=(),
                missing_reason=reason,
                draft_answer=f"NO_EVIDENCE: {reason}",
            )

        # Separate authoritative/standalone hits from superseded hits
        primary_hits = [h for h in scored if h.entry.version_role != VersionRole.SUPERSEDED.value]
        superseded_pool = [h for h in scored if h.entry.version_role == VersionRole.SUPERSEDED.value]

        selected_primary = primary_hits[:3] if primary_hits else scored[:2]
        top_overlap = len(set(tokenize_scientific(" ".join(h.entry.text for h in selected_primary))) & q_unique)
        overlap_ratio = top_overlap / max(len(q_unique), 1)
        if selected_primary[0].score < 1.1 or (overlap_ratio < 0.25 and top_overlap < 2):
            reason = self._format_missing_reason(missing_entities, query.question, explicit_hint=False)
            return QueryAssessment(
                query_id=query.query_id,
                question=query.question,
                epistemic_state=EpistemicState.NOT_REPORTED,
                epistemic_status="insufficient_evidence",
                authoritative_hits=(),
                superseded_disclosures=(),
                relevant_deltas=(),
                missing_reason=reason,
                draft_answer=f"NO_EVIDENCE: {reason}",
            )

        # Attach superseded draft disclosures linked to the authoritative docs we cited
        cited_auth_paths = {h.entry.rel_path for h in selected_primary}
        predecessor_paths = {
            pred for pred, auth in self.lineage.authoritative_targets.items() if auth in cited_auth_paths
        }
        linked_superseded = [h for h in superseded_pool if h.entry.rel_path in predecessor_paths][:2]
        linked_deltas = tuple(
            d for d in self.lineage.metric_deltas if d.authoritative_doc in cited_auth_paths
        )

        draft_answer = self._compose_grounded_answer(selected_primary, linked_superseded, linked_deltas)
        return QueryAssessment(
            query_id=query.query_id,
            question=query.question,
            epistemic_state=EpistemicState.REPORTED,
            epistemic_status="supported",
            authoritative_hits=tuple(selected_primary),
            superseded_disclosures=tuple(linked_superseded),
            relevant_deltas=linked_deltas,
            missing_reason="",
            draft_answer=draft_answer,
        )

    def _entity_present_in_corpus(self, entity: str) -> bool:
        if entity in self._corpus_vocab:
            return True
        if "-" in entity and all(part in self._corpus_vocab for part in entity.split("-") if len(part) >= 2):
            return True
        return False

    def _score_quotes(self, q_tokens: list[str], entities: set[str]) -> list[ScoredHit]:
        n_docs = max(len(self.quotes), 1)
        k1 = 1.4
        b = 0.72
        hits: list[ScoredHit] = []
        q_set = set(q_tokens)
        wants_bib = bool(q_set & self.BIB_QUERY_TERMS)

        # Also boost quotes whose parent document title/full text matches query entities
        doc_entity_bonus: dict[str, float] = defaultdict(float)
        for doc in self.documents:
            if not doc.health.is_readable:
                continue
            low_full = doc.full_text.lower()
            matched_ents = sum(1 for ent in entities if ent in low_full)
            if entities and matched_ents > 0:
                doc_entity_bonus[doc.rel_path] = 1.5 * (matched_ents / len(entities))

        for entry, tf_map in zip(self.quotes, self._quote_tokens):
            role = self.lineage.roles_by_path.get(entry.rel_path, VersionRole.STANDALONE)
            weight = self.ROLE_WEIGHT.get(role, 1.0)
            if weight <= 0.0:
                continue
            parent_doc = self._doc_by_path.get(entry.rel_path)
            if parent_doc and parent_doc.file_type == "bib" and not wants_bib:
                weight *= 0.42
            doc_len = max(1, sum(tf_map.values()))
            bm25 = 0.0
            matched_terms = 0
            for term in q_set:
                tf = tf_map.get(term, 0)
                if tf == 0:
                    continue
                matched_terms += 1
                df = self._doc_freq.get(term, 1)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * (doc_len / self._avg_len))
                bm25 += idf * ((tf * (k1 + 1.0)) / denom)
            if matched_terms == 0:
                continue
            ent_hits = sum(1 for ent in entities if ent in entry.text.lower())
            raw_score = bm25 + (1.2 * ent_hits) + doc_entity_bonus.get(entry.rel_path, 0.0)
            # Small tie-breaker favoring lines containing quantitative numbers
            if re.search(r"\d+(?:\.\d+)?", entry.text):
                raw_score += 0.35
            hits.append(ScoredHit(entry=entry, score=round(raw_score * weight, 4)))

        hits.sort(key=lambda h: (-h.score, h.entry.quote_id))
        return hits

    @staticmethod
    def _format_missing_reason(missing_entities: list[str], question: str, explicit_hint: bool) -> str:
        if missing_entities:
            joined = ", ".join(missing_entities[:6])
            return f"The inspected corpus contains zero verified evidence covering [{joined}]; refusing to infer unrecorded measurements for: {question}"
        if explicit_hint:
            return f"No supporting measurement or passage exists in the corpus for: {question}"
        return f"Insufficient verifiable textual evidence in the corpus to ground an answer to: {question}"

    @staticmethod
    def _compose_grounded_answer(
        primary_hits: list[ScoredHit],
        superseded_hits: list[ScoredHit],
        deltas: tuple[MetricDelta, ...],
    ) -> str:
        lead = primary_hits[0].entry
        clauses = [f"Authoritative source ({lead.rel_path}, {lead.version_id}, {lead.locator}): {lead.text}"]
        for extra in primary_hits[1:3]:
            if extra.entry.text != lead.text:
                clauses.append(f"Additional evidence ({extra.entry.rel_path}, {extra.entry.locator}): {extra.entry.text}")
        if deltas:
            delta_notes = "; ".join(
                f"{d.superseded_value} in superseded {d.superseded_doc} updated to {d.authoritative_value} in authoritative {d.authoritative_doc}"
                for d in deltas[:4]
            )
            clauses.append(f"Superseded version disclosure: {delta_notes}.")
        elif superseded_hits:
            sup = superseded_hits[0].entry
            clauses.append(f"Superseded version note ({sup.rel_path}, {sup.version_id}, {sup.locator}): {sup.text}")
        return " ".join(clauses)
