"""Command-line interface for bridge inspection conversational RAG."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from bridge_inspect_rag.core import BridgeRagError
from bridge_inspect_rag.pipeline import BridgeInspectionPipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridge-inspect-rag",
        description="Sea-crossing bridge inspection conversational RAG CLI",
    )
    parser.add_argument("--db-path", default=None, help="SQLite WAL path")
    parser.add_argument("--config", default=None, help="Policy JSON config path")
    parser.add_argument("--data-dir", default=None, help="Sample data directory")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run realistic multi-turn bridge inspection demo cases")
    sub.add_parser("degraded", help="Run degraded boundary, stale-lock, OOD, and invalidation checks")
    sub.add_parser("inspect", help="Inspect current ledger epoch state, caches, and receipts")

    ask_p = sub.add_parser("ask", help="Query bridge inspection manuals across dialogue turns")
    ask_p.add_argument("--engineer-id", required=True)
    ask_p.add_argument("--role", default="section_inspector")
    ask_p.add_argument("--sections", nargs="+", required=True)
    ask_p.add_argument("--lots", nargs="+", required=True)
    ask_p.add_argument("--as-of", required=True, help="ISO-8601 UTC or offset timestamp")
    ask_p.add_argument("--turn", action="append", required=True, help="Dialogue turn text (repeatable)")

    pub_p = sub.add_parser("publish", help="Publish manual clauses from a JSON file")
    pub_p.add_argument("--expected-version", type=int, required=True)
    pub_p.add_argument("--file", required=True)
    pub_p.add_argument("--actor", default="cli_editor")

    rev_p = sub.add_parser("revoke", help="Revoke/abolish an existing manual clause")
    rev_p.add_argument("--expected-version", type=int, required=True)
    rev_p.add_argument("--clause-id", required=True)
    rev_p.add_argument("--effective-to", required=True)
    rev_p.add_argument("--actor", default="cli_safety_director")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = BridgeInspectionPipeline(
        db_path=args.db_path,
        config_path=args.config,
        data_dir=args.data_dir,
    )

    try:
        if args.command == "demo":
            result = pipeline.run_demo_suite()
        elif args.command == "degraded":
            result = pipeline.run_degraded_suite()
        elif args.command == "inspect":
            result = {
                "state": pipeline.ledger.snapshot_state().to_dict(),
                "caches": {
                    "acl": pipeline.acl.cache_stats(),
                    "pruner": pipeline.pruner.cache_stats(),
                    "retriever": pipeline.retriever.cache_stats(),
                },
                "reconcile": pipeline.receipts.reconcile_receipts().to_dict(),
            }
        elif args.command == "ask":
            receipt = pipeline.ask_inspection(
                turns=args.turn,
                engineer={
                    "engineer_id": args.engineer_id,
                    "role": args.role,
                    "assigned_sections": args.sections,
                    "assigned_lots": args.lots,
                },
                as_of_iso=args.as_of,
            )
            result = receipt.to_dict()
        elif args.command == "publish":
            raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
            clauses = raw.get("clauses", raw if isinstance(raw, list) else [raw])
            mut = pipeline.publish_clauses(
                expected_version=args.expected_version,
                clauses=clauses,
                actor=args.actor,
            )
            result = mut.to_dict()
        elif args.command == "revoke":
            mut = pipeline.revoke_clause(
                expected_version=args.expected_version,
                clause_id=args.clause_id,
                effective_to=args.effective_to,
                actor=args.actor,
            )
            result = mut.to_dict()
        else:
            parser.print_help()
            return 2
    except BridgeRagError as exc:
        print(json.dumps({"error": exc.code, "message": exc.message, "details": exc.details}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
