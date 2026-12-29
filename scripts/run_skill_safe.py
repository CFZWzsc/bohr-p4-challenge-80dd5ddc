#!/usr/bin/env python3
"""CLI entrypoint for Source-Linked Research Library QA Atlas."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

sys.dont_write_bytecode = True
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from qa_atlas_engine.answer_verifier import (  # noqa: E402
    DossierAndAuditCoordinator,
    format_compact_stdout,
)
from qa_atlas_engine.corpus_harvester import IdentifierAuditor  # noqa: E402
from qa_atlas_engine.models import CorpusDocument, DocHealth, DocMetadata, ProvenanceField  # noqa: E402
from qa_atlas_engine.version_dag_guard import VersionLineageGuard  # noqa: E402


def _run_offline_selftest() -> int:
    """Verify full harvest -> compile -> finalize -> immutability -> cycle & ORCID checks in isolation."""
    # 1. Identifier unit checks (ORCID ISO 7064 mod 11-2, DOI, Trusty URI)
    assert IdentifierAuditor.verify_orcid("0000-0002-1825-0097").valid is True
    assert IdentifierAuditor.verify_orcid("0000-0002-1825-0098").valid is False
    assert IdentifierAuditor.verify_doi("10.1038/s41586-023-05902-2").valid is True
    assert IdentifierAuditor.verify_doi("10.0000/fake").valid is False
    assert IdentifierAuditor.verify_trusty_uri("RA" + "A" * 43).valid is True

    # 2. Cycle detection unit test (3-color DFS + Kahn)
    stub_meta = DocMetadata(
        ProvenanceField.missing(), ProvenanceField.missing(), ProvenanceField.missing(),
        ProvenanceField.missing(), ProvenanceField.missing(), ProvenanceField.missing(),
    )
    cyc_docs = [
        CorpusDocument("DOC-01", "a.md", "md", 10, "a" * 64, "0o644", DocHealth.HEALTHY, "ok", stub_meta, (), "A"),
        CorpusDocument("DOC-02", "b.md", "md", 10, "b" * 64, "0o644", DocHealth.HEALTHY, "ok", stub_meta, (), "B"),
    ]
    cyc_rep = VersionLineageGuard(
        cyc_docs,
        [
            {"source": "a.md", "target": "b.md", "relation": "superseded_by"},
            {"source": "b.md", "target": "a.md", "relation": "superseded_by"},
        ],
    ).analyze()
    assert cyc_rep.dag_acyclic is False and len(cyc_rep.dfs_cycles) == 1 and len(cyc_rep.kahn_blocked) == 2

    # 3. End-to-end synthetic corpus test (v1->v2 supersession, alias mirror, corrupt/empty/scanned PDF, BibTeX, Q1/Q2)
    with tempfile.TemporaryDirectory(prefix="qa_atlas_selftest_") as td:
        root = Path(td)
        in_dir = root / "input"
        work_dir = root / "work"
        out_dir = root / "output"
        (in_dir / "docs").mkdir(parents=True, exist_ok=True)

        v2_txt = (
            "# Cryo-EM Catalyst Kinetics Final\n"
            "Version: v2\nAuthors: Lin, Patel\nYear: 2025\nDOI: 10.1016/j.jcat.2025.104210\n"
            "Access: public_open\nSupersedes: docs/catalyst_v1_draft.md\n\n"
            "## Measurements\nFinal cryo-EM refinement achieved 2.15 angstroms resolution and turnover rate 18.4 s.\n"
        )
        (in_dir / "docs" / "catalyst_v1_draft.md").write_text(
            "# Cryo-EM Catalyst Kinetics Draft\n"
            "Version: v1\nAuthors: Lin\nYear: 2024\nAccess: internal_lab_only\n\n"
            "## Measurements\nPreliminary refinement reached 3.10 angstroms resolution and turnover rate 12.1 s.\n",
            encoding="utf-8",
        )
        (in_dir / "docs" / "catalyst_v2_final.md").write_text(v2_txt, encoding="utf-8")
        (in_dir / "docs" / "catalyst_v2_alias.md").write_text(v2_txt, encoding="utf-8")
        (in_dir / "docs" / "corrupt_suppl.pdf").write_bytes(b"NOT_A_VALID_PDF_STREAM")
        (in_dir / "docs" / "empty_notes.pdf").write_bytes(b"")
        (in_dir / "docs" / "scanned_gel.pdf").write_bytes(b"%PDF-1.4\n1 0 obj<< /Type /Page /Subtype /Image >>endobj\n%%EOF\n")
        (in_dir / "case.json").write_text(
            json.dumps(
                {
                    "case_id": "selftest-catalyst-01",
                    "administrative_notes": [
                        {"source": "docs/catalyst_v2_alias.md", "target": "docs/catalyst_v2_final.md", "relation": "alias_of"},
                    ],
                    "queries": [
                        {"query_id": "Q1", "question": "What are the authoritative cryo-EM resolution and turnover rate?"},
                        {"query_id": "Q2", "question": "What palladium Pd4S3 XPS binding energy was recorded on beamline BL14W?"},
                    ],
                    "output_contract": {
                        "case_id": "string",
                        "status": "string",
                        "corpus_inventory": "array[object]",
                        "version_lineage": "object",
                        "qa_answers": "array[object]",
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        coord = DossierAndAuditCoordinator(in_dir, work_dir, out_dir)
        res = coord.run_direct_compile(in_dir / "case.json", out_dir / "result.json")
        result_obj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        assert res["ok"] is True
        assert res["source_mutation"] == "none"
        assert result_obj["status"] == "complete"
        assert len(result_obj["corpus_inventory"]) == 6
        assert result_obj["version_lineage"]["dag_acyclic"] is True
        q1, q2 = result_obj["qa_answers"][0], result_obj["qa_answers"][1]
        assert q1["epistemic_status"] == "supported" and len(q1["citations"]) >= 1
        assert q2["epistemic_status"] == "insufficient_evidence" and q2["citations"] == []

    print(format_compact_stdout({"ok": True, "selftest": "passed", "checks": 5}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Source-Linked Research Library QA Atlas CLI")
    parser.add_argument("--case", type=Path, default=None, help="Direct case.json path (single-shot mode)")
    parser.add_argument("--output", type=Path, default=None, help="Output result.json path or output directory")
    parser.add_argument("--input", type=Path, default=None, help="Input directory (when using --input)")
    parser.add_argument("--work", type=Path, default=None, help="Work directory")
    parser.add_argument("--selftest", action="store_true", help="Run built-in offline verification suite")

    sub = parser.add_subparsers(dest="command")
    p_harv = sub.add_parser("harvest", help="Read-only corpus scan, SHA-256 copy, DAG audit, and dossier build")
    p_harv.add_argument("--input", type=Path, required=True)
    p_harv.add_argument("--work", type=Path, required=True)
    p_harv.add_argument("--output", type=Path, required=True)

    p_fin = sub.add_parser("finalize", help="Verify immutability, contract keys, verbatim quotes, and <=19.5KB budget")
    p_fin.add_argument("--input", type=Path, required=True)
    p_fin.add_argument("--work", type=Path, required=True)
    p_fin.add_argument("--output", type=Path, required=True)
    p_fin.add_argument("--autofix", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.selftest:
        return _run_offline_selftest()

    match args.command:
        case "harvest":
            coord = DossierAndAuditCoordinator(args.input, args.work, args.output)
            summary = coord.run_harvest()
            print(format_compact_stdout(summary))
            return 0
        case "finalize":
            coord = DossierAndAuditCoordinator(args.input, args.work, args.output)
            summary = coord.run_finalize(autofix=bool(args.autofix))
            print(format_compact_stdout(summary))
            return 0 if summary.get("ok") else 1
        case _:
            if args.case is not None or args.output is not None:
                out_path = args.output if args.output is not None else Path("result.json")
                if out_path.is_dir() or out_path.suffix.lower() != ".json":
                    out_json = out_path / "result.json"
                else:
                    out_json = out_path
                work_dir = args.work or (out_json.parent / "_atlas_work")
                in_dir = args.case.parent if (args.case is not None) else (args.input or Path("."))
                coord = DossierAndAuditCoordinator(in_dir, work_dir, out_json.parent)
                summary = coord.run_direct_compile(args.case, out_json)
                print(format_compact_stdout(summary))
                return 0
            parser.print_help()
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
