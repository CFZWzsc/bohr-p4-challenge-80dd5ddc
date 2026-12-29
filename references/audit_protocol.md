# Research Library QA Atlas — Audit & Governance Protocol

## 1. Six-Dimension Inventory Contract
Every non-control file under `/input` (excluding `case.json` and `task.md`) is inventoried and copied byte-for-byte into `/app/output/preserved_library/<bucket>/` with post-copy SHA-256 verification:
1. **File Type**: extension classification (`.md`, `.txt`, `.bib`, `.csv`, `.tsv`, `.json`, `.jsonl`, `.yaml`, `.html`, `.docx`, `.pdf`).
2. **Metadata Provenance & Confidence**: every `title`, `authors`, `year`, `doi`, `version_label`, and `access_level` carries `(value, source, confidence)` from `frontmatter`, `header_kv`, `bibtex`, `docx_core_xml`, `json_field`, `pdf_info`, `sidecar_meta`, `filename_cue`, or `unverified_missing`.
3. **Directory Buckets**: `authoritative_active/`, `superseded_archive/`, `reference_and_metadata/` (preserving `.bib` verbatim), and `quarantine_recovery/`.
4. **Duplicates & Aliases**: exact SHA-256 clusters retain every member while designating one canonical active path; alias mirrors never serve as independent corroborating citations.
5. **Version Lineage DAG**: directed `predecessor -> successor` edges collected from `administrative_notes`, explicit `Supersedes:` headers, and same-stem version ranks; audited jointly by 3-color DFS and Kahn's topological sort (`dag_acyclic`).
6. **Permissions & Input Immutability**: POSIX mode + declared `Access:` level; `/input` SHA-256 snapshot compared before and after execution (`source_mutation: "none"`).

## 2. Persistent Identifier & Anti-Fabrication Checks
- **ORCID**: validated via ISO 7064 MOD 11-2 checksum digit.
- **DOI**: validated against `10.\d{4,9}/\S+` syntax, placeholder prefixes rejected, and every DOI in `result.json` audited against corpus-observed DOIs.
- **Trusty URI**: validated against `RA[A-Za-z0-9_-]{43}` structure when encountered.
- **Forbidden Outputs**: never emit private `zotero://` URIs, never fabricate metadata/text for quarantined files without a genuine sidecar `.meta.json`, and never insert diagnostic quarantine strings into `verbatim_quote`.

## 3. Tri-State Evidence & Quarantine Playbook
- `reported`: grounded claim backed by verbatim quote(s) from authoritative/standalone files, with explicit disclosure of any superseded predecessor values and quantitative deltas.
- `not_reported`: corpus lacks verifiable evidence for the query entities -> `epistemic_status: "insufficient_evidence"`, `citations: []`, explicit `missing_evidence` explanation.
- `not_applicable`: dimension or query outside scope of the supplied workorder.
- Quarantined states (`corrupt_file`, `empty_zero_byte`, `encrypted_locked`, `scanned_no_text_layer`) retain raw bytes under `preserved_library/quarantine_recovery/` with concrete offline recovery actions.
