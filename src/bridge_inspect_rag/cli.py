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

    repeal_p = sub.add_parser("repeal", help="Back-fill a repeal order (废止单) idempotently by order id")
    repeal_p.add_argument("--order-id", required=True, help="废止单号 (stable idempotency key)")
    repeal_p.add_argument("--clause-id", action="append", default=[], help="Target clause id (repeatable)")
    repeal_p.add_argument("--clause-ids", default="", help="Comma-separated target clause ids")
    repeal_p.add_argument("--invalidated-at", required=True, help="Back-dated invalidation instant (ISO-8601)")
    repeal_p.add_argument("--actor", default="cli_safety_director")
    repeal_p.add_argument("--reason", default="cli_repeal_order")
    repeal_p.add_argument("--expected-version", type=int, default=None)

    repeal_w_p = sub.add_parser("repeal-withdraw", help="Withdraw a repeal order and refresh the review queue")
    repeal_w_p.add_argument("--order-id", required=True)
    repeal_w_p.add_argument("--actor", default="cli_safety_director")
    repeal_w_p.add_argument("--reason", default="cli_repeal_withdraw")
    repeal_w_p.add_argument("--expected-version", type=int, default=None)

    sub.add_parser("repeal-list", help="List recorded repeal orders and their lifecycle status")
    sub.add_parser("review", help="Adjudicate and print the prior-work-order review queue")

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
                "review_queue": pipeline.review_queue().to_dict(),
            }
        elif args.command == "review":
            result = pipeline.review_queue().to_dict()
        elif args.command == "repeal-list":
            result = {
                "repeal_orders": [order.to_dict() for order in pipeline.list_repeal_orders()],
                "count": len(pipeline.list_repeal_orders()),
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
        elif args.command == "repeal":
            clause_ids = list(args.clause_id or [])
            if args.clause_ids:
                clause_ids.extend(
                    part.strip() for part in args.clause_ids.replace(";", ",").split(",") if part.strip()
                )
            mut = pipeline.record_repeal_order(
                {
                    "order_id": args.order_id,
                    "clause_ids": clause_ids,
                    "invalidated_at": args.invalidated_at,
                    "actor": args.actor,
                    "reason": args.reason,
                },
                expected_version=args.expected_version,
            )
            result = mut.to_dict()
        elif args.command == "repeal-withdraw":
            mut = pipeline.withdraw_repeal_order(
                args.order_id,
                actor=args.actor,
                reason=args.reason,
                expected_version=args.expected_version,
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
